"""An in-memory Blueforge One Cloud that follows the real server's rules
(read from its database on 2026-11-30, ported from the sister desk-sync app's
tests on 2026-12-09):

* a file row's storage key can never change (files_guard_keys): a new
  version is a new row;
* a folder is renamed/moved/trashed as a whole (cloud_move_folder,
  cloud_trash_folder), with the same refusals;
* deletes are soft (deleted_at), so everything stays restorable;
* two rows may share a name in one folder (the walk gives the name to the
  row the engine prefers, else the oldest, like SupabaseClient.walk_tree).

It speaks the same calls the engine makes on bfsync.api.SupabaseClient.
"""

from __future__ import annotations

import itertools
import shutil
import uuid
from pathlib import Path
from typing import Dict, Iterable, Optional

import requests

from bfsync.api import ApiError, CloudFull, RpcError, file_meta

_clock = itertools.count(1)


def _stamp() -> str:
    return f"2026-11-30T00:00:{next(_clock):09d}"


def _under(path: str, root: str) -> bool:
    return not root or path == root or path.startswith(root + "/")


class FakeCloud:
    def __init__(self, account="acct"):
        self.account = account
        self.files: Dict[str, dict] = {}      # id -> row (+ data)
        self.folders: Dict[str, dict] = {}    # id -> row
        self.hidden_duplicates = 0
        self.doubles = {}                     # rel -> [meta of the other rows]
        self.picked = {}                      # rel -> row id the last walk chose
        self.calls = []                       # (op, detail)
        self.fail_after: Optional[int] = None  # network drops after N more calls
        self.fail_with = None                 # what a drop raises (default ConnectionError)
        self.truncate_downloads = False
        self.hide_from_walk: set = set()      # rels a walk "misses"
        self.full = False
        self.walk_args = []                   # (excluded, root) of each walk

    # ---- helpers for tests ------------------------------------------------
    def _tick(self, op, detail=""):
        self.calls.append((op, detail))
        if self.fail_after is not None:
            if self.fail_after <= 0:
                if self.fail_with is not None:
                    raise self.fail_with("network is down")
                raise requests.ConnectionError("network is down")
            self.fail_after -= 1

    def count(self, op):
        return sum(1 for o, _ in self.calls if o == op)

    def live(self):
        return {self.rel(r): r for r in sorted(self.files.values(),
                key=lambda r: r["created_at"]) if not r["deleted_at"]}

    @staticmethod
    def rel(r):
        return f"{r['parent']}/{r['name']}" if r["parent"] else r["name"]

    def folder_paths(self):
        return {f["path"] for f in self.folders.values() if not f["deleted_at"]}

    def ensure(self, path):
        cur = ""
        for part in [p for p in path.split("/") if p]:
            cur = f"{cur}/{part}" if cur else part
            if cur not in self.folder_paths():
                fid = uuid.uuid4().hex
                self.folders[fid] = {"id": fid, "path": cur, "name": part,
                                     "parent": cur.rsplit("/", 1)[0] if "/" in cur else "",
                                     "deleted_at": None, "created_at": _stamp()}

    def put(self, rel, data: bytes):
        """A file added in the web app."""
        parent, name = (rel.rsplit("/", 1) if "/" in rel else ("", rel))
        if parent:
            self.ensure(parent)
        fid = uuid.uuid4().hex
        self.files[fid] = {"id": fid, "name": name, "parent": parent,
                           "path": f"{self.account}/{uuid.uuid4().hex}-{name}",
                           "size": len(data), "data": data, "deleted_at": None,
                           "created_at": _stamp()}
        return fid

    def web_replace(self, rel, data: bytes):
        old = self.live()[rel]
        fid = self.put(rel, data)
        old["deleted_at"] = _stamp()
        return fid

    def web_rename(self, rel, new_rel):
        row = self.live()[rel]
        parent, name = (new_rel.rsplit("/", 1) if "/" in new_rel else ("", new_rel))
        if parent:
            self.ensure(parent)
        row["parent"], row["name"] = parent, name

    def web_trash(self, rel):
        self.live()[rel]["deleted_at"] = _stamp()

    def folder_by_path(self, path):
        for f in self.folders.values():
            if f["path"] == path and not f["deleted_at"]:
                return f
        return None

    def data(self, rel):
        return self.live()[rel]["data"]

    # ---- the client interface the engine uses -------------------------------
    def walk_tree(self, account_id, excluded: Iterable[str] = (), prefer=None, root=""):
        self._tick("walk")
        excluded = set(excluded)
        self.walk_args.append((excluded, root))
        prefer = prefer or {}
        groups = {}
        for r in sorted(self.files.values(), key=lambda r: (r["created_at"], r["id"])):
            if r["deleted_at"]:
                continue
            rel = self.rel(r)
            if rel in self.hide_from_walk or not _under(r["parent"], root):
                continue
            if any(_under(r["parent"], ex) for ex in excluded):
                continue        # the server leaves out unticked folders
            groups.setdefault(rel, []).append(r)
        files, dup, self.doubles, self.picked = {}, 0, {}, {}
        for rel, group in groups.items():
            keep = next((r for r in group if r["id"] == prefer.get(rel)), group[0])
            files[rel] = file_meta(keep)
            self.picked[rel] = keep["id"]
            if len(group) > 1:
                dup += len(group) - 1
                self.doubles[rel] = [file_meta(r) for r in group if r is not keep]
        folders = {}
        for f in sorted(self.folders.values(), key=lambda f: f["created_at"]):
            if f["deleted_at"] or f["path"] in folders or not _under(f["path"], root):
                continue
            if any(_under(f["path"], ex) for ex in excluded):
                continue
            folders[f["path"]] = {"id": f["id"]}
        self.hidden_duplicates = dup
        return files, folders

    def files_state(self, ids):
        self._tick("files_state")
        return {i: dict(self.files[i]) for i in ids
                if i in self.files and not self.files[i]["deleted_at"]}

    def _row_for(self, rel):
        """The row a path means: the one the last walk chose (the real
        client's index), else the newest."""
        row = self.files.get(self.picked.get(rel))
        if row and not row["deleted_at"] and self.rel(row) == rel:
            return row
        return self.live().get(rel)

    def download(self, full_path, dest):
        self._tick("download", full_path)
        rel = full_path.split("/", 1)[1]
        row = self._row_for(rel)
        if not row:
            raise ApiError(f"download: no such remote file: {full_path}")
        data = row["data"]
        if self.truncate_downloads:
            data = data[: len(data) // 2]
        Path(dest).write_bytes(data)

    def upload(self, src, full_path, content_type="application/octet-stream"):
        self._tick("upload", full_path)
        if self.full:
            raise CloudFull("Storage is full")
        rel = full_path.split("/", 1)[1]
        data = Path(src).read_bytes()
        old = self._row_for(rel)
        fid = self.put(rel, data)
        self.picked[rel] = fid
        if old:
            old["deleted_at"] = _stamp()
        return file_meta(self.files[fid])

    def trash_file(self, file_id):
        self._tick("trash_file", file_id)
        self.files[file_id]["deleted_at"] = _stamp()

    def rename_file(self, account_id, file_id, new_rel):
        self._tick("rename_file", new_rel)
        row = self.files[file_id]
        parent, name = (new_rel.rsplit("/", 1) if "/" in new_rel else ("", new_rel))
        if parent:
            self.ensure(parent)
        row["parent"], row["name"] = parent, name

    def create_folder(self, account_id, path):
        self._tick("create_folder", path)
        self.ensure(path)

    def move_folder(self, folder_id, new_parent, new_name):
        self._tick("move_folder", f"{new_parent}/{new_name}")
        f = self.folders[folder_id]
        newp = f"{new_parent}/{new_name}" if new_parent else new_name
        if newp in self.folder_paths():
            raise RpcError("exists", "23505")
        if new_parent and new_parent not in self.folder_paths():
            raise RpcError("no destination", "P0002")
        old = f["path"]
        for g in self.folders.values():
            if g["path"] == old or g["path"].startswith(old + "/"):
                g["path"] = newp + g["path"][len(old):]
                g["parent"] = g["path"].rsplit("/", 1)[0] if "/" in g["path"] else ""
                g["name"] = g["path"].rsplit("/", 1)[-1]
        for r in self.files.values():
            if r["parent"] == old or r["parent"].startswith(old + "/"):
                r["parent"] = newp + r["parent"][len(old):]
        return {"path": newp}

    def trash_folder(self, folder_id):
        self._tick("trash_folder", folder_id)
        f = self.folders[folder_id]
        old = f["path"]
        ts = _stamp()
        for g in self.folders.values():
            if (g["path"] == old or g["path"].startswith(old + "/")) and not g["deleted_at"]:
                g["deleted_at"] = ts
        for r in self.files.values():
            if (r["parent"] == old or r["parent"].startswith(old + "/")) and not r["deleted_at"]:
                r["deleted_at"] = ts
        return {}


class FakeTrash:
    """Stands in for the computer's Trash: keeps what was sent there."""

    def __init__(self, where: Path):
        self.where = where
        self.items = []

    def __call__(self, path: Path):
        dest = self.where / f"{len(self.items)}-{path.name}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(dest))
        self.items.append((path, dest))
