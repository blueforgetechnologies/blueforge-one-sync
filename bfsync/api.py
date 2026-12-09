"""Direct HTTPS client for the Blueforge One Cloud backend.

Blueforge One stores each file as:
  - an object in the `files` STORAGE bucket under an opaque key
    "<account_id>/<uuid>-<cleaned filename>" (no folder tree in storage), and
  - a row in the `files` TABLE that carries the real tree position:
    name + parent ("Folder/Sub") + path (the storage key) + size + mime.
Folders are rows in the `folders` table (path/name/parent).

The tree comes from the database, so the server's permission rules (who may
see which company's files) apply automatically: each person's sync folder
only ever contains what their access allows.

The cloud's own rules this client follows (read from its database):
  * A row's storage key can never change ("A file's storage location can't
    be changed"). So a new version of a file is a NEW row, and the old row
    goes to the cloud's Trash, where it stays restorable. 1.2.x tried to
    change the key in place, was refused, and no edit ever reached the cloud.
  * The storage key only takes plain characters; "#", "%", accents and the
    like are answered "InvalidKey". Only the hidden key is cleaned: the name
    people see keeps every character.
  * Lists are paged by row id (keyset). Paging by offset with no order can
    skip a row between pages, and a skipped row looks like a deleted file.
  * Renames and folder moves use the web app's own calls, so a renamed file
    keeps its row (and its history) instead of being sent again.

No SDK, just `requests`. Handles:
  - email/password login and refresh_token grant (rotated tokens handed to
    on_rotate the moment they change)
  - automatic access-token refresh on 401
  - retry-with-backoff on transient network / 5xx errors; when the network
    stays down the error is a NetworkError (an ApiError), never a raw one
  - streaming upload from disk and streaming download to disk
"""

from __future__ import annotations

import os
import re
import time
import urllib.parse
import uuid as _uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import requests


# ---- Baked-in backend facts (the publishable key is public, same as the web app) --
SUPABASE_URL = "https://hopclmsqndpjhojywxxq.supabase.co"
# Replaced the legacy anon JWT on 2026-10-15 when the old keys were retired.
PUBLISHABLE_KEY = "sb_publishable_UiT-I3UqeoMMwkFa4g4AMw_jvAU4-55"
BUCKET = "files"

# Names we never sync (kept for older callers; ignore.py has the full rule).
SYSTEM_NAMES = {".keep", ".trash", ".versions"}

DEFAULT_TIMEOUT = 60
DOWNLOAD_CHUNK = 1024 * 1024  # 1 MiB
PAGE = 1000

FILE_COLS = "id,name,parent,path,size,created_at"
# LIKE wildcards: a folder name holding one is never filtered on the server.
_UNSAFE_LIKE = set('%_*\\')
# The cloud's file store only takes these characters in a storage name.
_KEY_UNSAFE = re.compile(r"[^A-Za-z0-9 ._()-]")
_KEY_NAME_MAX = 120


class AuthError(Exception):
    pass


class SessionExpired(AuthError):
    """The server rejected the stored sign-in (refresh token revoked, expired
    or already used). Retrying can never fix it: the person must sign in
    again. Transient failures (5xx, 429, network) are ApiError instead."""


class ApiError(Exception):
    pass


class NetworkError(ApiError):
    """The cloud could not be reached (or stopped answering) after retries."""


class ServerBusy(ApiError):
    """The cloud kept answering 429 or 5xx after retries."""


class CloudFull(ApiError):
    """The workspace reached its storage limit."""


class RpcError(ApiError):
    def __init__(self, msg: str, code: str = ""):
        super().__init__(msg)
        self.code = code


def storage_safe(name: str) -> str:
    """The file name as it may appear inside a storage key."""
    safe = _KEY_UNSAFE.sub("_", name).strip(" .") or "file"
    if len(safe) > _KEY_NAME_MAX:
        stem, dot, ext = safe.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            safe = stem[: _KEY_NAME_MAX - len(ext) - 1] + "." + ext
        else:
            safe = safe[:_KEY_NAME_MAX]
    return safe


def _encode_path(path: str) -> str:
    """URL-encode each segment of a storage path but keep the slashes."""
    return "/".join(urllib.parse.quote(seg, safe="") for seg in path.split("/"))


def _split_full(full_path: str):
    """'<account_id>/<rel...>' -> (account_id, rel)."""
    parts = full_path.split("/", 1)
    return parts[0], (parts[1] if len(parts) > 1 else "")


def _rel_parent_name(rel: str):
    if "/" in rel:
        parent, name = rel.rsplit("/", 1)
    else:
        parent, name = "", rel
    return parent, name


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _q(value: str) -> str:
    """A PostgREST value inside a logic tree, double-quoted."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _eq(value: str) -> str:
    """A PostgREST eq. value, URL-encoded (names may hold &, #, + ...)."""
    return urllib.parse.quote(value, safe="")


def exclude_filter(col: str, excluded: Iterable[str]) -> str:
    """Server-side filter that leaves out whole folders (and what is inside).

    Only a saving: the engine filters again on its side. A folder name with
    a LIKE wildcard in it is not filtered here, because a wildcard could also
    leave out a folder this computer DOES sync, and a missing file looks like
    a deleted one.
    """
    parts: List[str] = []
    for ex in sorted(set(excluded)):
        if not ex or _UNSAFE_LIKE & set(ex):
            continue
        parts.append(f"{col}.neq.{_q(ex)}")
        parts.append(f"{col}.not.like.{_q(ex + '/*')}")
    if not parts:
        return ""
    return "&and=" + urllib.parse.quote("(" + ",".join(parts) + ")", safe="")


def only_filter(col: str, root: str, *, include_root: bool) -> str:
    """Server-side filter that keeps only one folder's subtree ("" = all)."""
    if not root or _UNSAFE_LIKE & set(root):
        return ""
    parts = [f"{col}.like.{_q(root + '/*')}"]
    if include_root:
        parts.insert(0, f"{col}.eq.{_q(root)}")
    return "&or=" + urllib.parse.quote("(" + ",".join(parts) + ")", safe="")


def file_meta(row: Dict[str, Any]) -> Dict[str, Any]:
    """The engine's view of one cloud file. updated_at is the version mark:
    the storage key, which changes with every new version and never on a
    rename."""
    return {
        "id": row["id"],
        "size": int(row.get("size") or 0),
        "updated_at": row.get("path") or "",
        "created_at": row.get("created_at") or "",
        "name": row.get("name") or "",
        "parent": row.get("parent") or "",
    }


class SupabaseClient:
    def __init__(self, access_token: Optional[str] = None,
                 refresh_token: Optional[str] = None):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.user_id: Optional[str] = None
        # Called with the new refresh token each time the server rotates it,
        # so it is saved at once (a crash mid-sync must not leave the old,
        # already-used token on disk: the server ends the session for that).
        self.on_rotate: Optional[Callable[[str], None]] = None
        self._session = requests.Session()
        # rel -> files-table row, per walked account. Lets download/upload
        # find the storage key + row id for a tree path.
        self._index: Dict[str, Dict[str, Any]] = {}
        self._index_account: Optional[str] = None
        # folder paths that exist remotely (per indexed account)
        self._folders: Set[str] = set()
        self._prefer: Dict[str, str] = {}
        # Rows that share a name with another row in one folder:
        # {rel: [file meta, oldest first]} (all but the one in the index).
        self.doubles: Dict[str, List[Dict[str, Any]]] = {}
        self.hidden_duplicates = 0

    # ---- auth ---------------------------------------------------------------
    def login(self, email: str, password: str) -> Dict[str, Any]:
        url = f"{SUPABASE_URL}/auth/v1/token?grant_type=password"
        r = self._session.post(
            url,
            headers={"apikey": PUBLISHABLE_KEY, "Content-Type": "application/json"},
            json={"email": email, "password": password},
            timeout=DEFAULT_TIMEOUT,
        )
        if r.status_code != 200:
            raise AuthError(f"Login failed ({r.status_code}): {r.text}")
        data = r.json()
        self.access_token = data["access_token"]
        self.refresh_token = data["refresh_token"]
        self.user_id = data.get("user", {}).get("id")
        return data

    def refresh(self) -> None:
        if not self.refresh_token:
            raise SessionExpired("No refresh token available; sign in again.")
        url = f"{SUPABASE_URL}/auth/v1/token?grant_type=refresh_token"
        try:
            r = self._session.post(
                url,
                headers={"apikey": PUBLISHABLE_KEY, "Content-Type": "application/json"},
                json={"refresh_token": self.refresh_token},
                timeout=DEFAULT_TIMEOUT,
            )
        except (requests.ConnectionError, requests.Timeout) as e:
            raise NetworkError(f"Token refresh could not reach the cloud: {e}") from e
        if r.status_code in (400, 401, 403):
            raise SessionExpired(f"Sign-in rejected ({r.status_code}): {r.text[:200]}")
        if r.status_code != 200:
            raise ApiError(f"Token refresh failed ({r.status_code}): {r.text[:200]}")
        data = r.json()
        before = self.refresh_token
        self.access_token = data["access_token"]
        # Supabase rotates the refresh token on each use.
        self.refresh_token = data.get("refresh_token", self.refresh_token)
        self.user_id = data.get("user", {}).get("id") or self.user_id
        if self.on_rotate and self.refresh_token and self.refresh_token != before:
            try:
                self.on_rotate(self.refresh_token)
            except Exception:
                pass

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        h = {"apikey": PUBLISHABLE_KEY, "Authorization": f"Bearer {self.access_token}"}
        if extra:
            h.update(extra)
        return h

    # ---- request wrapper with auto-refresh + backoff ------------------------
    def _request(self, method: str, url: str, *, retries: int = 4,
                 stream: bool = False, **kwargs) -> requests.Response:
        headers = kwargs.pop("headers", {})
        timeout = kwargs.pop("timeout", DEFAULT_TIMEOUT)
        last_exc: Optional[Exception] = None
        for attempt in range(retries):
            merged = self._headers(headers)
            try:
                r = self._session.request(
                    method, url, headers=merged, stream=stream,
                    timeout=timeout, **kwargs
                )
            except (requests.ConnectionError, requests.Timeout) as e:
                last_exc = NetworkError(f"The cloud could not be reached: {e}")
                time.sleep(min(2 ** attempt, 30))
                continue

            if r.status_code == 401 and self.refresh_token:
                try:
                    self.refresh()
                    continue
                except AuthError:
                    return r
            if r.status_code in (429, 500, 502, 503, 504):
                last_exc = ServerBusy(f"{r.status_code}: {r.text[:200]}")
                time.sleep(min(2 ** attempt, 30))
                continue
            return r
        if last_exc:
            raise last_exc
        raise ApiError("Request failed after retries")

    # ---- small PostgREST helpers --------------------------------------------
    def _rest_get_all(self, table: str, query: str, key: str = "id") -> List[Dict[str, Any]]:
        """All rows for a query, paged by `key` (unique, selected) so no row is
        ever skipped or repeated between pages."""
        out: List[Dict[str, Any]] = []
        last: Optional[str] = None
        while True:
            after = f"&{key}=gt.{_eq(str(last))}" if last is not None else ""
            url = (f"{SUPABASE_URL}/rest/v1/{table}?{query}{after}"
                   f"&order={key}.asc&limit={PAGE}")
            r = self._request("GET", url)
            if r.status_code != 200:
                raise ApiError(f"{table} query failed ({r.status_code}): {r.text[:200]}")
            batch = r.json()
            if not batch:
                # Stop only on an empty page: the server may hand out fewer
                # rows per page than asked (its own cap), and a short page
                # taken for the last one would drop every row after it.
                return out
            out.extend(batch)
            last = batch[-1][key]

    def _rest_insert(self, table: str, row: Dict[str, Any]) -> None:
        """INSERT with return=minimal.

        Important: we deliberately do NOT ask PostgREST to return the new row.
        The SELECT policy (can_see_file) runs as a STABLE function against the
        statement's starting snapshot, where the just-inserted row does not
        exist yet, so INSERT..RETURNING is denied even for owners. A follow-up
        GET in a fresh statement sees the row fine.
        """
        url = f"{SUPABASE_URL}/rest/v1/{table}"
        r = self._request(
            "POST", url,
            headers={"Content-Type": "application/json",
                     "Prefer": "return=minimal"},
            json=row,
        )
        if r.status_code not in (200, 201, 204):
            raise ApiError(f"{table} insert failed ({r.status_code}): {r.text[:200]}")

    def _patch_one(self, table: str, row_id: str, patch: Dict[str, Any]) -> None:
        """Change one row; an update the server quietly skipped (no right to
        change it) is an error, never a silent success."""
        url = f"{SUPABASE_URL}/rest/v1/{table}?id=eq.{row_id}&select=id"
        r = self._request("PATCH", url, headers={
            "Content-Type": "application/json",
            "Prefer": "return=representation"}, json=patch)
        if r.status_code not in (200, 204):
            raise ApiError(f"{table} update failed ({r.status_code}): {r.text[:200]}")
        if r.status_code == 200 and not r.json():
            raise ApiError(f"{table} update changed nothing (no permission?)")

    def _rpc(self, fn: str, args: Dict[str, Any]) -> Any:
        url = f"{SUPABASE_URL}/rest/v1/rpc/{fn}"
        r = self._request("POST", url, headers={"Content-Type": "application/json"},
                          json=args)
        if r.status_code != 200:
            code = ""
            try:
                code = r.json().get("code", "")
            except ValueError:
                pass
            raise RpcError(f"{fn} failed ({r.status_code}): {r.text[:200]}", code)
        return r.json()

    # ---- workspace discovery -------------------------------------------------
    def list_memberships(self) -> List[Dict[str, Any]]:
        rows = self._rest_get_all(
            "account_members",
            f"select=account_id,role&user_id=eq.{self.user_id}",
            key="account_id",
        )
        # Keep the tenant_id key the rest of the app expects.
        return [{"tenant_id": r["account_id"], "role": r["role"]} for r in rows]

    def tenant_names(self, tenant_ids: List[str]) -> Dict[str, str]:
        if not tenant_ids:
            return {}
        ids = ",".join(tenant_ids)
        rows = self._rest_get_all("accounts", f"select=id,name&id=in.({ids})")
        return {row["id"]: row["name"] for row in rows}

    # ---- the walk --------------------------------------------------------------
    def walk_tree(self, account_id: str, excluded: Iterable[str] = (),
                  prefer: Optional[Dict[str, str]] = None, root: str = "",
                  ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        """({rel: file meta}, {folder path: {"id"}}) for the workspace, paths
        from the workspace's top. `excluded` folders are left out on the
        server where that is safe; `root` keeps only one folder's subtree.
        Also fills the index the download and folder helpers use.

        Two live rows can share one name in one folder (the web app adds a
        second row when a name is uploaded again; two devices can file one
        name at the same moment). A folder on disk holds only one, so the name
        goes to the row this computer already syncs there (prefer: {rel: row
        id}), else to the oldest; every other row is left in self.doubles for
        the engine to rename, never hidden for good. The choice no longer
        depends on the order the server happens to return rows in."""
        excluded = list(excluded)
        if prefer is None:
            prefer = self._prefer
        self._prefer = dict(prefer)
        rows = self._rest_get_all(
            "files",
            f"select={FILE_COLS}&account_id=eq.{account_id}&deleted_at=is.null"
            + exclude_filter("parent", excluded)
            + only_filter("parent", root, include_root=True))
        rows.sort(key=lambda r: (r.get("created_at") or "", r["id"]))
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            parent = row.get("parent") or ""
            rel = f"{parent}/{row['name']}" if parent else row["name"]
            groups.setdefault(rel, []).append(row)
        index: Dict[str, Dict[str, Any]] = {}
        doubles: Dict[str, List[Dict[str, Any]]] = {}
        dup = 0
        for rel, group in groups.items():
            keep = next((r for r in group if r["id"] == prefer.get(rel)), group[0])
            index[rel] = keep
            if len(group) > 1:
                dup += len(group) - 1
                doubles[rel] = [file_meta(r) for r in group if r is not keep]
        frows = self._rest_get_all(
            "folders",
            f"select=id,path,created_at&account_id=eq.{account_id}"
            "&deleted_at=is.null" + exclude_filter("path", excluded)
            # The root folder itself is listed too, so the folder helpers
            # know it exists and never add a second row for it.
            + only_filter("path", root, include_root=True))
        frows.sort(key=lambda r: (r.get("created_at") or "", r["id"]))
        folders: Dict[str, Dict[str, Any]] = {}
        for f in frows:
            p = f.get("path") or ""
            if p and p not in folders:   # the oldest row of a doubled folder
                folders[p] = {"id": f["id"]}
        self._index = index
        self._index_account = account_id
        self._folders = set(folders)
        self.hidden_duplicates = dup
        self.doubles = doubles
        return {rel: file_meta(row) for rel, row in index.items()}, folders

    def _load_index(self, account_id: str) -> None:
        self.walk_tree(account_id, ())

    def _ensure_index(self, account_id: str) -> None:
        if self._index_account != account_id:
            self._load_index(account_id)

    def files_state(self, ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """{id: row} for rows that still exist and are not in the Trash.

        Used before a local delete: a file is only deleted on this computer
        when the cloud confirms, row by row, that it is gone."""
        ids = [i for i in ids if i]
        out: Dict[str, Dict[str, Any]] = {}
        for i in range(0, len(ids), 100):
            chunk = ",".join(ids[i:i + 100])
            url = (f"{SUPABASE_URL}/rest/v1/files?select={FILE_COLS},deleted_at"
                   f"&id=in.({chunk})")
            r = self._request("GET", url)
            if r.status_code != 200:
                raise ApiError(f"files check failed ({r.status_code})")
            for row in r.json():
                if not row.get("deleted_at"):
                    out[row["id"]] = row
        return out

    # ---- folders ---------------------------------------------------------------
    def _ensure_folders(self, account_id: str, parent: str) -> None:
        """Create any missing folder rows for the ancestor chain of `parent`,
        so the web app's tree shows synced files in their real folders."""
        if not parent:
            return
        self._ensure_index(account_id)
        parts = parent.split("/")
        cur = ""
        for p in parts:
            prev = cur
            cur = f"{cur}/{p}" if cur else p
            if cur in self._folders:
                continue
            try:
                self._rest_insert("folders", {
                    "account_id": account_id,
                    "path": cur,
                    "name": p,
                    "parent": prev,
                })
            except ApiError as e:
                # A parallel device may have created it; duplicates are fine.
                if "duplicate" not in str(e).lower() and "23505" not in str(e):
                    raise
            self._folders.add(cur)

    def create_folder(self, account_id: str, path: str) -> None:
        self._ensure_index(account_id)
        self._ensure_folders(account_id, path)

    def folder_id(self, account_id: str, path: str) -> Optional[str]:
        url = (f"{SUPABASE_URL}/rest/v1/folders?select=id&account_id=eq.{account_id}"
               f"&path=eq.{_eq(path)}&deleted_at=is.null"
               "&order=created_at.asc&limit=1")
        r = self._request("GET", url)
        if r.status_code != 200:
            raise ApiError(f"folders lookup failed ({r.status_code})")
        rows = r.json()
        return rows[0]["id"] if rows else None

    def move_folder(self, folder_id: str, new_parent: str, new_name: str) -> Any:
        """Rename/move a whole cloud folder in one step (the web app's call)."""
        return self._rpc("cloud_move_folder", {
            "fid": folder_id, "new_parent": new_parent, "new_name": new_name})

    def trash_folder(self, folder_id: str) -> Any:
        """Move a whole cloud folder (and everything in it) to the Trash."""
        return self._rpc("cloud_trash_folder", {"fid": folder_id})

    # ---- for the folder chooser ---------------------------------------------
    def list_folder(self, prefix: str) -> List[Dict[str, Any]]:
        """One folder level, storage-listing shaped: folders have id=None.

        `prefix` is '<account_id>/' or '<account_id>/<sub>/'.
        """
        account_id, sub = _split_full(prefix.rstrip("/") + "/")
        sub = sub.rstrip("/")
        self._ensure_index(account_id)
        entries: List[Dict[str, Any]] = []
        seen_folders = set()
        for fpath in self._folders:
            parent, name = _rel_parent_name(fpath)
            if parent == sub and name not in seen_folders:
                seen_folders.add(name)
                entries.append({"name": name, "id": None})
        for rel, row in self._index.items():
            parent, name = _rel_parent_name(rel)
            if parent == sub:
                entries.append({
                    "name": name,
                    "id": row["id"],
                    "updated_at": row.get("created_at", ""),
                    "metadata": {"size": row.get("size") or 0},
                })
        entries.sort(key=lambda e: (e["id"] is not None, e["name"].lower()))
        return entries

    # ---- files -----------------------------------------------------------------
    def _row_for_full(self, full_path: str) -> Optional[Dict[str, Any]]:
        account_id, rel = _split_full(full_path)
        self._ensure_index(account_id)
        return self._index.get(rel)

    def download(self, full_path: str, dest_path) -> None:
        """Stream a file to disk (looked up through the tree index). The
        caller writes to a side file and checks the size before using it."""
        row = self._row_for_full(full_path)
        if not row:
            raise ApiError(f"download: no such remote file: {full_path}")
        key = row["path"]
        url = f"{SUPABASE_URL}/storage/v1/object/{BUCKET}/{_encode_path(key)}"
        r = self._request("GET", url, stream=True)
        if r.status_code != 200:
            raise ApiError(f"download failed ({r.status_code}) {full_path}: {r.text[:200]}")
        try:
            with open(dest_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=DOWNLOAD_CHUNK):
                    if chunk:
                        f.write(chunk)
        except (requests.ConnectionError, requests.Timeout,
                requests.exceptions.ChunkedEncodingError) as e:
            raise NetworkError(f"download of {full_path} was cut off: {e}") from e

    def _storage_put(self, src_path, key: str, content_type: str) -> None:
        url = f"{SUPABASE_URL}/storage/v1/object/{BUCKET}/{_encode_path(key)}"
        size = os.path.getsize(src_path)
        headers = {
            "x-upsert": "true",
            "Content-Type": content_type,
            "Content-Length": str(size),
        }
        last_exc: Optional[Exception] = None
        for attempt in range(4):
            try:
                with open(src_path, "rb") as body:
                    r = self._session.request(
                        "POST", url,
                        headers=self._headers(headers),
                        data=body,
                        timeout=max(DEFAULT_TIMEOUT, size // (256 * 1024) + DEFAULT_TIMEOUT),
                    )
            except (requests.ConnectionError, requests.Timeout) as e:
                last_exc = NetworkError(f"upload could not reach the cloud: {e}")
                time.sleep(min(2 ** attempt, 30))
                continue
            if r.status_code == 401 and self.refresh_token:
                self.refresh()
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last_exc = ServerBusy(f"{r.status_code}: {r.text[:200]}")
                time.sleep(min(2 ** attempt, 30))
                continue
            if r.status_code not in (200, 201):
                text = r.text[:200]
                if r.status_code == 413:
                    raise ApiError(f"too big for the cloud's per-file limit "
                                   f"({size:,} bytes): {text}")
                raise ApiError(f"upload failed ({r.status_code}) {key}: {text}")
            return
        if last_exc:
            raise last_exc
        raise ApiError(f"upload failed after retries: {key}")

    def _storage_delete(self, key: str) -> None:
        url = f"{SUPABASE_URL}/storage/v1/object/{BUCKET}/{_encode_path(key)}"
        r = self._request("DELETE", url)
        if r.status_code not in (200, 204, 404):
            raise ApiError(f"storage delete failed ({r.status_code}) {key}")

    def _row_by_key(self, key: str) -> Optional[Dict[str, Any]]:
        url = (f"{SUPABASE_URL}/rest/v1/files?select={FILE_COLS}"
               f"&path=eq.{_eq(key)}")
        r = self._request("GET", url)
        if r.status_code != 200:
            raise ApiError(f"files lookup failed ({r.status_code})")
        rows = r.json()
        return rows[0] if rows else None

    def upload(self, src_path, full_path: str,
               content_type: str = "application/octet-stream") -> Dict[str, Any]:
        """Upload a file to its tree path and return the new row's meta.

        A file already at that path is replaced by a NEW row (the cloud never
        lets a row's storage key change) and the old row goes to the cloud's
        Trash, where the old version stays restorable."""
        account_id, rel = _split_full(full_path)
        parent, name = _rel_parent_name(rel)
        self._ensure_index(account_id)
        self._ensure_folders(account_id, parent)
        size = os.path.getsize(src_path)
        key = f"{account_id}/{_uuid.uuid4().hex}-{storage_safe(name)}"
        self._storage_put(src_path, key, content_type)
        old = self._index.get(rel)
        try:
            self._rest_insert("files", {
                "account_id": account_id, "name": name, "path": key,
                "size": size, "mime": content_type, "parent": parent,
            })
        except ApiError as e:
            try:
                self._storage_delete(key)   # never leave an orphan object
            except ApiError:
                pass
            if "storage is full" in str(e).lower() or "quota" in str(e).lower():
                raise CloudFull(str(e)) from e
            raise
        row = self._row_by_key(key)
        if not row:
            raise ApiError(f"upload: the new row for {rel} is not visible")
        self._index[rel] = row
        if old and old.get("id") != row["id"]:
            try:
                self._patch_one("files", old["id"], {"deleted_at": _now_iso()})
            except ApiError:
                pass   # two rows, one name: the next walk keeps ours by id
        return file_meta(row)

    def trash_file(self, file_id: str) -> None:
        """Move one cloud file to the Trash, as the web app does."""
        self._patch_one("files", file_id, {"deleted_at": _now_iso()})
        for rel, row in list(self._index.items()):
            if row.get("id") == file_id:
                self._index.pop(rel, None)

    def rename_file(self, account_id: str, file_id: str, new_rel: str) -> None:
        """Rename and/or move a cloud file (same row, same content)."""
        parent, name = _rel_parent_name(new_rel)
        self._ensure_index(account_id)
        self._ensure_folders(account_id, parent)
        self._patch_one("files", file_id, {"name": name, "parent": parent})
        for rel, row in list(self._index.items()):
            if row.get("id") == file_id:
                self._index.pop(rel, None)
                row.update({"name": name, "parent": parent})
                self._index[new_rel] = row

    # ---- older interface, kept for scripts --------------------------------------
    def walk(self, root_prefix: str) -> Dict[str, Dict[str, Any]]:
        """{relpath -> file meta} under '<account_id>[/<sub>]'."""
        account_id, sub = _split_full(root_prefix.rstrip("/"))
        files, _ = self.walk_tree(account_id, (), root=sub)
        if not sub:
            return files
        return {rel[len(sub) + 1:]: m for rel, m in files.items()
                if rel.startswith(sub + "/")}

    def delete(self, full_path: str) -> None:
        """Move the cloud file at a tree path to the Trash (restorable)."""
        row = self._row_for_full(full_path)
        if row:
            self.trash_file(row["id"])

    def stat_remote(self, root_prefix: str, relpath: str) -> Optional[Dict[str, Any]]:
        """File meta for one cloud file, or None (the oldest of a doubled name)."""
        account_id, sub = _split_full(root_prefix.rstrip("/"))
        rel = f"{sub}/{relpath}" if sub else relpath
        parent, name = _rel_parent_name(rel)
        rows = self._rest_get_all(
            "files",
            f"select={FILE_COLS}&account_id=eq.{account_id}"
            f"&parent=eq.{_eq(parent)}&name=eq.{_eq(name)}&deleted_at=is.null",
        )
        if not rows:
            return None
        rows.sort(key=lambda r: (r.get("created_at") or "", r["id"]))
        return file_meta(rows[0])
