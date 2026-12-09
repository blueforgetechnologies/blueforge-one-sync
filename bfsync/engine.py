"""Two-way sync engine.

Reconciles a local folder against a Blueforge One Cloud workspace using a
last-known-state manifest to classify each path as new / changed / deleted on
each side. Conservative and correct over clever.

Decision table per path (L=here, R=in the cloud, M=in the manifest):

  L  R  M   action
  1  0  0   new here            -> upload
  0  1  0   new in the cloud    -> download
  1  1  0   appeared on both    -> compare contents; same = adopt, else keep both
  1  0  1   gone from the cloud -> to this computer's Trash (an edit made
                                   here since wins: it is sent back up)
  0  1  1   gone from here      -> to the cloud's Trash (an edit made in the
                                   cloud since wins: it comes back down)
  1  1  1   both present:
                - changed here only     -> upload (new version; the old one
                                           goes to the cloud's Trash)
                - changed there only    -> download
                - changed on both sides -> compare; differ = keep both
                - neither changed       -> skip
  0  0  1   gone from both      -> drop from the manifest

What 1.3 adds around that table, each for a real way 1.2 could lose or mangle
a file (found 2026-11-30 while a sister desk-sync app was built on this engine):

  1. An edit reaches the cloud: a new version is a new cloud row and the old
     row goes to the cloud's Trash (the cloud never lets a row change its
     storage key, so 1.2 could not save any edit at all).
  2. The cloud list is complete: it is paged by row id, so no row is skipped,
     and a file is only removed here when the cloud confirms, row by row,
     that it is really gone.
  3. Big deletes wait for the person: when the deletes of the last ten
     minutes would pass 50, however big the workspace, or one side
     suddenly looks empty, nothing more is deleted until they answer.
  4. Downloads land in a private folder first and are moved into place only
     when complete and the right size; a cut connection never leaves a
     half file that would then be sent over the good one.
  5. Files removed here go to the Trash / Recycle Bin, never straight away.
  6. Half-written and lock files (ignore.py) never travel, and a file still
     being written waits for the next pass.
  7. Losing the connection stops the pass at once (Offline) instead of
     failing every file.
  8. Renames and moves are followed, files and whole folders, both ways,
     instead of a delete plus a full new copy.
  9. "Same" means the same content (SHA-256), not only the same size.
 10. Two cloud files with one name in one folder are both kept: the one this
     computer already has keeps the name, the other is renamed the way
     Blueforge One names a second copy ("Invoice-2.pdf") and comes down.
 11. Folders are mirrored too, empty ones included.
 12. The sync folder missing (a drive unplugged) or swapped for another
     folder never deletes anything in the cloud.
"""

from __future__ import annotations

import errno
import hashlib
import json
import mimetypes
import os
import shutil
import stat as _stat
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import ignore
from .api import (ApiError, CloudFull, NetworkError, RpcError, ServerBusy,
                  SupabaseClient)
from .config import Config, StateManifest, _atomic_write, app_dir

import requests

LogFn = Callable[[str], None]
TrashFn = Callable[[Path], None]

SETTLE_SECONDS = 3.0           # a file changed this recently is still being written
FUTURE_GRACE = 600.0           # stamped after the scan began (up to this far ahead): also busy
MASS_DELETE_MIN = 50           # more deletes than this in ten minutes wait for the person
MASS_DELETE_WINDOW = 600       # deletes this close together (seconds) count as one
EMPTY_SIDE_MIN = 5             # a side that suddenly looks empty with this many synced files
HASH_MAX = 2 * 1024 ** 3       # compare contents up to 2 GB; bigger = keep both
SNAPSHOT_MAX = 64 * 1024 ** 2  # upload small files from a frozen copy
CLOUD_FILE_LIMIT = 5 * 1024 ** 3  # the cloud's own limit for one file


class NeedsYou(Exception):
    """Sync stopped for something only the person can decide."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


class Offline(Exception):
    """The cloud cannot be reached; the pass stopped early and carries on
    from where it was next time."""


class Stopped(Exception):
    """The pass was asked to stop (pause or quit); what was done is saved."""


@dataclass
class SyncStats:
    uploaded: int = 0
    downloaded: int = 0
    deleted_local: int = 0
    deleted_remote: int = 0
    conflicts: int = 0
    skipped: int = 0
    errors: List[str] = field(default_factory=list)
    renamed: int = 0
    deferred: int = 0
    held_deletes: int = 0
    folders_created: int = 0
    folders_removed: int = 0
    notes: List[str] = field(default_factory=list)
    clashes: List[str] = field(default_factory=list)

    def summary(self) -> str:
        return (f"up={self.uploaded} down={self.downloaded} "
                f"del_local={self.deleted_local} del_remote={self.deleted_remote} "
                f"conflicts={self.conflicts} skipped={self.skipped} "
                f"errors={len(self.errors)} renamed={self.renamed} "
                f"deferred={self.deferred} held={self.held_deletes} "
                f"folders+={self.folders_created} folders-={self.folders_removed}")


class DeleteGuard:
    """The big-delete memory. It outlives one engine (the app rebuilds the
    engine after a network drop), so a delete that runs on while the
    connection comes and goes is still added up.

    held: {"local": [rel...], "remote": [rel...]} waiting for the person.
    allow_once: their "Delete them" for the batch they were shown.
    """

    def __init__(self) -> None:
        self.recent: List[Tuple[float, int]] = []
        self.held: Dict[str, List[str]] = {"local": [], "remote": []}
        self.allow_once = False
        self.keep: Set[str] = set()      # "Keep them": put these back next pass

    def count(self) -> int:
        return len(self.held.get("local", [])) + len(self.held.get("remote", []))


# ---- small helpers ---------------------------------------------------------------
def _content_type(path: str) -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def system_trash(path: Path) -> None:
    """Send a file or folder to the Recycle Bin / Trash (restorable)."""
    from send2trash import send2trash
    send2trash(str(path))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _parent(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def _name(rel: str) -> str:
    return rel.rsplit("/", 1)[-1]


def _under(rel: str, folder: str) -> bool:
    return rel == folder or rel.startswith(folder + "/")


def _transient(e: BaseException) -> bool:
    """Network trouble or the cloud not answering: stop the pass, retry later."""
    if isinstance(e, (requests.ConnectionError, requests.Timeout,
                      requests.exceptions.ChunkedEncodingError,
                      NetworkError, ServerBusy, Offline)):
        return True
    if isinstance(e, ApiError) and not isinstance(e, (CloudFull, RpcError)):
        return str(e)[:3] in ("429", "500", "502", "503", "504")
    return False


def _split_name(name: str) -> Tuple[str, str]:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:          # no extension, or a dot-file
        return name, ""
    return stem, ext


def conflict_name(rel: str, when: Optional[datetime] = None, n: int = 1) -> str:
    """'Folder/Report.pdf' -> 'Folder/Report (conflict 2026-11-30 0815).pdf'.

    Only the file name is split (1.2 split the whole path, so 'v1.2/notes'
    became 'v1 (conflict ...).2/notes'). n > 1 adds a number when that name
    is taken."""
    stamp = (when or datetime.now()).strftime("%Y-%m-%d %H%M")
    if n > 1:
        stamp += f" {n}"
    stem, ext = _split_name(_name(rel))
    new = f"{stem} (conflict {stamp})" + (f".{ext}" if ext else "")
    parent = _parent(rel)
    return f"{parent}/{new}" if parent else new


def numbered_name(rel: str, n: int) -> str:
    """'Folder/Invoice.pdf', 2 -> 'Folder/Invoice-2.pdf': how Blueforge One
    already names a second file of one name."""
    stem, ext = _split_name(_name(rel))
    new = f"{stem}-{n}" + (f".{ext}" if ext else "")
    parent = _parent(rel)
    return f"{parent}/{new}" if parent else new


_WIN_BAD = set('<>:"\\|?*') | {chr(i) for i in range(32)}
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                 *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def unsafe_on_windows(rel: str) -> bool:
    """A cloud name Windows cannot hold on disk (it would fail every pass)."""
    for part in rel.split("/"):
        if _WIN_BAD & set(part) or part.endswith((" ", ".")):
            return True
        if part.split(".", 1)[0].upper() in _WIN_RESERVED:
            return True
    return False


def work_dir() -> Path:
    """Where downloads land until they are complete, and small files are
    frozen before they are sent."""
    d = app_dir() / "partial"
    d.mkdir(parents=True, exist_ok=True)
    return d


class FolderManifest:
    """Folders known on both sides at the end of the last pass:
    {path: {"id": cloud folder id, "ino": local folder id}}."""

    def __init__(self, tenant_id: str):
        self.path = app_dir() / f"folders-{tenant_id}.json"
        self.entries: Dict[str, Dict[str, object]] = {}
        if self.path.exists():
            try:
                self.entries = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.entries = {}

    def save(self) -> None:
        _atomic_write(self.path, json.dumps(self.entries, indent=1, sort_keys=True))


class SyncEngine:
    def __init__(self, cfg: Config, client: SupabaseClient,
                 log: Optional[LogFn] = None,
                 on_progress: Optional[Callable[[str, int, int], None]] = None,
                 *, trash: Optional[TrashFn] = None,
                 guard: Optional[DeleteGuard] = None,
                 clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.client = client
        self.log: LogFn = log or (lambda m: print(m, flush=True))
        # on_progress(phase, done, total): "Syncing 1,200 of 11,042..."
        self.on_progress = on_progress or (lambda phase, done, total: None)
        self.local_root = Path(cfg.local_folder).expanduser().resolve()
        self.root = (cfg.remote_root or "").strip("/")
        self.remote_prefix = f"{cfg.tenant_id}/{self.root}" if self.root else cfg.tenant_id
        self.manifest = StateManifest(cfg.tenant_id)
        self.folders = FolderManifest(cfg.tenant_id)
        self.trash: TrashFn = trash or system_trash
        self.guard = guard or DeleteGuard()
        self.clock = clock
        # Asked between files; True stops the pass cleanly (Stopped).
        self.should_stop: Callable[[], bool] = lambda: False
        self._windows = sys.platform.startswith("win")

    # ---- older names, kept for callers -------------------------------------
    @property
    def held(self) -> Dict[str, List[str]]:
        return self.guard.held

    @property
    def allow_mass_delete(self) -> bool:
        return self.guard.allow_once

    # ---- paths --------------------------------------------------------------
    def _c(self, rel: str) -> str:
        """This computer's path -> the cloud's path from the workspace top."""
        return f"{self.root}/{rel}" if self.root else rel

    def _from_cloud(self, crel: str) -> Optional[str]:
        if not self.root:
            return crel
        if crel.startswith(self.root + "/"):
            return crel[len(self.root) + 1:]
        return None

    def _remote_full(self, rel: str) -> str:
        return f"{self.cfg.tenant_id}/{self._c(rel)}"

    def _local_full(self, rel: str) -> Path:
        return self.local_root / rel

    # ---- what this computer syncs ---------------------------------------------
    def wanted(self, rel: str) -> bool:
        if ignore.ignored(rel) or not self.cfg.path_included(rel):
            return False
        return not (self._windows and unsafe_on_windows(rel))

    def wanted_dir(self, rel: str) -> bool:
        if ignore.ignored_folder(rel) or not self.cfg.path_included(rel):
            return False
        return not (self._windows and unsafe_on_windows(rel))

    def excluded(self) -> Set[str]:
        if self.cfg.sync_all:
            return set()
        return set(self.cfg.sync_candidates) - set(self.cfg.sync_folders)

    # ---- local scan ---------------------------------------------------------------
    def _scan(self) -> Tuple[Dict[str, Dict[str, float]], Dict[str, int], Set[str]]:
        """({rel: {size, mtime, ino}}, {dir rel: ino}, {rel still being written})."""
        files: Dict[str, Dict[str, float]] = {}
        dirs: Dict[str, int] = {}
        busy: Set[str] = set()
        now = self.clock()
        root = self.local_root
        for dirpath, dirnames, filenames in os.walk(root):
            base = Path(dirpath)
            keep = []
            for d in dirnames:
                full = base / d
                rel = full.relative_to(root).as_posix()
                try:
                    s = os.lstat(full)
                except OSError:
                    continue
                if _stat.S_ISLNK(s.st_mode) or not self.wanted_dir(rel):
                    continue
                if getattr(s, "st_file_attributes", 0) & 0x400:   # Windows junction
                    continue
                dirs[rel] = s.st_ino or None
                keep.append(d)
            dirnames[:] = keep
            for fn in filenames:
                full = base / fn
                rel = full.relative_to(root).as_posix()
                if not self.wanted(rel):
                    continue
                try:
                    s = os.lstat(full)
                except OSError:
                    continue
                if not _stat.S_ISREG(s.st_mode):
                    continue        # links, sockets, devices never travel
                files[rel] = {"size": s.st_size, "mtime": s.st_mtime,
                              "ino": s.st_ino or None}
                touched = max(s.st_mtime, s.st_ctime)
                # Changed in the last few seconds, or stamped after this scan
                # began (written while a big folder was being read, or a file
                # clock a moment ahead, as on Windows and FAT drives): still
                # being written. A stamp far in the future (a wrong clock) is
                # not held forever.
                if -FUTURE_GRACE < now - touched < SETTLE_SECONDS:
                    busy.add(rel)
        return files, dirs, busy

    def _stat(self, rel: str) -> Optional[Dict[str, float]]:
        try:
            s = os.lstat(self._local_full(rel))
        except OSError:
            return None
        if not _stat.S_ISREG(s.st_mode):
            return None
        return {"size": s.st_size, "mtime": s.st_mtime, "ino": s.st_ino or None}

    @staticmethod
    def _same_stat(a: Optional[Dict[str, float]], b: Optional[Dict[str, float]]) -> bool:
        return bool(a and b and a["size"] == b["size"]
                    and abs(a["mtime"] - b["mtime"]) <= 1e-6)

    # ---- manifest helpers -----------------------------------------------------------
    def _mset(self, rel: str, lst: Dict[str, float], rmeta: Dict[str, object]) -> None:
        self.manifest.entries[rel] = {
            "size": lst["size"], "mtime": lst["mtime"], "ino": lst.get("ino"),
            "remote_updated_at": rmeta.get("updated_at", ""),
            "id": rmeta.get("id"),
        }

    def _rekey(self, old: str, new: str) -> None:
        """A folder moved: carry what we knew to its new path."""
        def move(d: Dict[str, dict]) -> None:
            for k in [k for k in d if _under(k, old)]:
                d[new + k[len(old):]] = d.pop(k)
        move(self.manifest.entries)
        move(self.folders.entries)

    def _save(self) -> None:
        self.manifest.save()
        self.folders.save()

    @staticmethod
    def _local_changed(lmeta, man) -> bool:
        if not man:
            return True
        return (abs(lmeta["mtime"] - man.get("mtime", 0)) > 1e-6
                or lmeta["size"] != man.get("size"))

    @staticmethod
    def _remote_changed(rmeta, man) -> bool:
        if not man:
            return True
        if man.get("id"):
            if rmeta.get("id") and man["id"] != rmeta["id"]:
                return True
            mark = rmeta.get("updated_at", "")
        else:
            # Written by 1.2.x, whose version mark was the row's created_at:
            # read it the same way once, so an upgrade does not fetch
            # every file again. The next save writes the new mark.
            mark = rmeta.get("created_at", "")
        return (mark != man.get("remote_updated_at", "")
                or rmeta.get("size") != man.get("size"))

    # ---- one pass ------------------------------------------------------------------
    def sync_once(self) -> SyncStats:
        stats = SyncStats()
        self._check_root()
        self.log(f"[scan] local={self.local_root} remote={self.remote_prefix}/")

        remote, rfolders = self._walk()
        if self._settle_doubles(remote, stats):
            remote, rfolders = self._walk()
        local, ldirs, busy = self._scan()
        self._unsync_deselected(local, stats)
        self._put_back_kept()

        # Whole folders renamed or moved on either side, then single files.
        if self._folder_renames(ldirs, rfolders, stats):
            remote, rfolders = self._walk()
            local, ldirs, busy = self._scan()
        self._file_renames(local, remote, busy, stats)

        known = {r for r in self.manifest.known_paths() if self.wanted(r)}
        all_paths = sorted(set(local) | set(remote) | known)
        self.log(f"[scan] local={len(local)} remote={len(remote)} "
                 f"manifest={len(known)} folders={len(rfolders)} "
                 f"same_name_rows={self.client.hidden_duplicates}")

        # A file renamed a moment ago is "busy" at its new name; its old name
        # must wait too, or the rename would turn into a delete plus a new copy.
        busy_inos = {local[b]["ino"] for b in busy if b in local and local[b]["ino"]}
        plan: List[Tuple[str, str]] = []
        for rel in all_paths:
            L, R, M = rel in local, rel in remote, rel in known
            man = self.manifest.get(rel) or {}
            if (L and rel in busy) or (not L and M and man.get("ino")
                                       and man.get("ino") in busy_inos):
                stats.deferred += 1
                continue
            plan.append((rel, self._decide(rel, L, R, M, local.get(rel),
                                           remote.get(rel), self.manifest.get(rel))))

        plan = self._guard_deletes(plan, local, remote, known, stats)
        plan = self._whole_folder_deletes(plan, local, remote, ldirs, rfolders, stats)

        total = len(plan)
        self.on_progress("start", 0, total)
        for i, (rel, action) in enumerate(plan, 1):
            if self.should_stop():
                self._save()
                self.log(f"[stop] stopped after {i - 1} of {total}")
                raise Stopped()
            try:
                self._act(rel, action, local, remote, stats)
            except Exception as e:
                if _transient(e):
                    self._save()
                    raise Offline(str(e)) from e
                if isinstance(e, CloudFull):
                    self._save()
                    raise NeedsYou("full", "Blueforge One is full. Empty its Trash or "
                                   "remove files to keep syncing.") from e
                msg = f"[error] {rel}: {e}"
                self.log(msg)
                stats.errors.append(msg)
            if i % 20 == 0 or i == total:
                self.on_progress("sync", i, total)
            if i % 250 == 0:
                self.manifest.save()

        if self.should_stop():
            self._save()
            raise Stopped()
        try:
            self._folders_pass(local, remote, rfolders, stats)
        except Exception as e:
            if _transient(e):
                self._save()
                raise Offline(str(e)) from e
            stats.errors.append(f"[error] folders: {e}")
            self.log(f"[error] folders: {e}")

        self._save()
        self.on_progress("done", total, total)
        self.log(f"[done] {stats.summary()}")
        return stats

    # ---- guards ----------------------------------------------------------------------
    def _root_marker(self) -> Path:
        return app_dir() / f"sync-{self.cfg.tenant_id}.json"

    def _check_root(self) -> None:
        """The sync folder must be the one this computer synced last time, and
        must be there. A folder that is missing (a drive unplugged) or that
        is a different one would otherwise look like every file was deleted
        here, and those deletes would go to the cloud."""
        root = self.local_root
        home = Path.home().resolve()
        if root == home or root == Path(root.anchor) or _under(
                app_dir().resolve().as_posix(), root.as_posix()):
            raise NeedsYou("folder", "The sync folder can't be your home folder, a "
                           "whole drive, or the app's own folder. Choose another in "
                           "Status & settings.")
        marker = self._root_marker()
        last = None
        if marker.exists():
            try:
                last = json.loads(marker.read_text(encoding="utf-8")).get("local_root")
            except (ValueError, OSError):
                last = None
        if last and last != str(root):
            # Another folder was chosen: start it fresh. Nothing is deleted on
            # either side; both are compared file by file as on a first sync.
            self.log(f"[folder] the sync folder changed from {last} to {root}; "
                     "starting it fresh (nothing is deleted)")
            self.manifest.entries = {}
            self.folders.entries = {}
            self.guard.held = {"local": [], "remote": []}
            self.guard.keep = set()
            self._save()
        if not root.exists():
            if self.manifest.entries:
                raise NeedsYou("folder", f"The sync folder {root} is missing (a drive "
                               "unplugged or the folder moved). Nothing was deleted in "
                               "the cloud. Put it back, or choose another folder.")
            root.mkdir(parents=True, exist_ok=True)
        elif not root.is_dir():
            raise NeedsYou("folder", f"The sync folder {root} is not a folder.")
        if last != str(root):
            _atomic_write(marker, json.dumps({"local_root": str(root)}))

    def _walk(self):
        """The cloud side of what this computer syncs. The server already
        leaves out unticked folders where it safely can; wanted() is the rule
        that counts, applied to every path."""
        prefer = {self._c(r): e["id"] for r, e in self.manifest.entries.items()
                  if e.get("id")}
        try:
            files, folders = self.client.walk_tree(
                self.cfg.tenant_id, {self._c(x) for x in self.excluded()}, prefer,
                root=self.root)
        except Exception as e:
            if _transient(e):
                raise Offline(str(e)) from e
            raise
        out_files: Dict[str, Dict[str, object]] = {}
        unseen: Set[str] = set(self.excluded())
        for crel, m in files.items():
            rel = self._from_cloud(crel)
            if rel and self.wanted(rel):
                out_files[rel] = m
            elif rel:
                unseen.add(rel)
        out_folders: Dict[str, Dict[str, object]] = {}
        for cp, v in folders.items():
            p = self._from_cloud(cp)
            if p and self.wanted_dir(p):
                out_folders[p] = v
            elif p:
                unseen.add(p)
        # Cloud files and folders this computer does not sync (unticked,
        # temp names, names Windows cannot hold): a folder deleted here is
        # never trashed as a whole in the cloud while it holds one of them.
        self._unseen = unseen
        return out_files, out_folders

    def _holds_unseen(self, folder: str) -> bool:
        return any(_under(u, folder) for u in getattr(self, "_unseen", ()))

    def _guard_deletes(self, plan, local, remote, known, stats):
        """Hold back deletes the person should confirm; verify the rest."""
        g = self.guard
        dl = [r for r, a in plan if a == "delete_local"]
        dr = [r for r, a in plan if a == "delete_remote"]
        # A file is only deleted here when the cloud confirms, by row id, that
        # it is gone (a row missing from one listing is not proof).
        if dl:
            ids = {r: self.manifest.get(r).get("id") for r in dl
                   if (self.manifest.get(r) or {}).get("id")}
            try:
                alive = self.client.files_state(ids.values())
            except Exception as e:
                if _transient(e):
                    raise Offline(str(e)) from e
                raise
            keep = set()
            for rel, fid in ids.items():
                row = alive.get(fid)
                if not row:
                    continue
                parent = row.get("parent") or ""
                crel = f"{parent}/{row['name']}" if parent else row["name"]
                now_rel = self._from_cloud(crel)
                if now_rel and self.wanted(now_rel):   # still synced here: the listing missed it
                    keep.add(rel)
            if keep:
                self.log(f"[guard] {len(keep)} cloud file(s) missing from the "
                         "listing but still there; not deleting them here")
                plan = [(r, a) for r, a in plan if r not in keep]
                dl = [r for r in dl if r not in keep]

        # A flat limit: in a big workspace 60 files gone at once is still
        # worth one question (a share of the workspace would let hundreds go).
        limit = MASS_DELETE_MIN
        now = self.clock()
        g.recent = [(t, n) for t, n in g.recent if 0 <= now - t < MASS_DELETE_WINDOW]
        recent = sum(n for _, n in g.recent)
        empty_remote = len(known) >= EMPTY_SIDE_MIN and not remote and dl
        empty_local = len(known) >= EMPTY_SIDE_MIN and not local and dr
        if g.allow_once or not (len(dl) + len(dr) + recent > limit
                                or empty_remote or empty_local):
            # The person's yes covers the deletes they were shown, in this
            # pass only: a later big delete asks again.
            if g.allow_once:
                g.recent = []
            elif dl or dr:
                g.recent.append((now, len(dl) + len(dr)))
            g.allow_once = False
            g.held = {"local": [], "remote": []}
            return plan
        g.held = {"local": dl, "remote": dr}
        stats.held_deletes = len(dl) + len(dr)
        self.log(f"[guard] holding {len(dl)} delete(s) here and {len(dr)} in "
                 f"the cloud for the person's answer (limit {limit}, {recent} "
                 "deleted in the last minutes)")
        held = set(dl) | set(dr)
        return [(r, a) for r, a in plan if r not in held]

    def release_held(self, remove: bool) -> None:
        """The person answered the big-delete question. remove=True: the next
        pass deletes them. remove=False: they come back (sent again from the
        side that still has them)."""
        g = self.guard
        g.recent = []          # they have looked: the count starts again
        if remove:
            g.allow_once = True
            return
        g.keep |= set(g.held.get("local", [])) | set(g.held.get("remote", []))
        g.held = {"local": [], "remote": []}
        self._put_back_kept()
        self.manifest.save()

    def _put_back_kept(self) -> None:
        """Forget what we knew about files the person chose to keep, so each
        is sent again from the side that still has it."""
        if self.guard.keep:
            for rel in self.guard.keep:
                self.manifest.remove(rel)
            self.guard.keep = set()

    # ---- decide ----------------------------------------------------------------------
    def _decide(self, rel, L, R, M, lm, rm, man) -> str:
        if L and not R and not M:
            return "upload_new"
        if R and not L and not M:
            return "download"
        if L and R and not M:
            return "compare"
        if L and not R and M:
            # gone from the cloud; an edit made here since wins over that delete
            return "upload_new" if self._local_changed(lm, man) else "delete_local"
        if R and not L and M:
            # gone from here; an edit made in the cloud since wins over that delete
            return "download" if self._remote_changed(rm, man) else "delete_remote"
        if L and R and M:
            lc = self._local_changed(lm, man)
            rc = self._remote_changed(rm, man)
            if lc and not rc:
                return "upload_replace"
            if rc and not lc:
                return "download"
            if lc and rc:
                return "compare"
            if (man.get("ino") != lm.get("ino") or man.get("id") != rm.get("id")
                    or man.get("remote_updated_at") != rm.get("updated_at")):
                return "refresh"
            return "skip"
        return "forget"

    # ---- act ---------------------------------------------------------------------------
    def _act(self, rel, action, local, remote, stats: SyncStats) -> None:
        if action == "skip":
            stats.skipped += 1
        elif action == "refresh":
            self._mset(rel, local[rel], remote[rel])
            stats.skipped += 1
        elif action == "forget":
            self.manifest.remove(rel)
        elif action in ("upload_new", "upload_replace"):
            self._upload_safe(rel, local, remote, stats, action)
        elif action == "download":
            self._download_safe(rel, local, remote, stats)
        elif action == "compare":
            self._compare(rel, local, remote, stats)
        elif action == "delete_local":
            self._trash_local(rel, local, stats)
        elif action == "delete_remote":
            man = self.manifest.get(rel) or {}
            self.log(f"[delete-remote] {rel} (to the cloud's Trash)")
            self.client.trash_file(man.get("id") or remote[rel]["id"])
            remote.pop(rel, None)
            self.manifest.remove(rel)
            stats.deleted_remote += 1
        elif action == "done":
            pass
        else:
            raise ValueError(f"unknown action {action}")

    def _upload_safe(self, rel, local, remote, stats, why) -> None:
        before = self._stat(rel)
        if not before or not self._same_stat(before, local[rel]):
            stats.deferred += 1      # changed since the scan: next pass
            return
        if before["size"] > CLOUD_FILE_LIMIT:
            # The cloud refuses it; sending it would only waste the
            # connection every pass. It stays here untouched.
            msg = (f"[too big] {rel}: {before['size']:,} bytes is over the cloud's "
                   f"limit of {CLOUD_FILE_LIMIT:,} bytes for one file; kept on this "
                   "computer only")
            self.log(msg)
            stats.errors.append(msg)
            return
        src = self._local_full(rel)
        snap = None
        if before["size"] <= SNAPSHOT_MAX:
            snap = work_dir() / f"up-{uuid.uuid4().hex}"
            try:
                shutil.copy2(src, snap)
            except OSError:
                snap.unlink(missing_ok=True)
                raise
            if not self._same_stat(self._stat(rel), before):
                snap.unlink(missing_ok=True)
                stats.deferred += 1
                return
        self.log(f"[upload] {rel} ({before['size']} bytes) [{why}]")
        try:
            meta = self.client.upload(snap or src, self._remote_full(rel),
                                      _content_type(rel))
        finally:
            if snap:
                snap.unlink(missing_ok=True)
        after = self._stat(rel)
        remote[rel] = meta
        self._mset(rel, before, meta)
        if not snap and not self._same_stat(after, before):
            # Changed while it was being sent: the next pass sends the
            # finished file.
            self.manifest.entries[rel]["mtime"] = -1.0
        stats.uploaded += 1

    def _fetch(self, rel: str, rmeta) -> Path:
        """Download a cloud file into the private work folder and check it is
        complete. Returns the staged path."""
        staged = work_dir() / f"dl-{uuid.uuid4().hex}"
        try:
            self.client.download(self._remote_full(rel), staged)
            got = staged.stat().st_size
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        if got != int(rmeta.get("size") or 0):
            staged.unlink(missing_ok=True)
            raise ApiError(f"download of {rel} came back incomplete "
                           f"({got} of {rmeta.get('size')} bytes)")
        return staged

    def _place(self, staged: Path, rel: str) -> Dict[str, float]:
        dest = self._local_full(rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(staged, dest)
        except OSError as e:
            if e.errno != errno.EXDEV and getattr(e, "winerror", None) != 17:
                staged.unlink(missing_ok=True)
                raise
            # The sync folder is on another drive: copy next to it first, so
            # the file still appears in one step.
            tmp = dest.parent / f".bfsync-{uuid.uuid4().hex}"
            try:
                shutil.move(str(staged), str(tmp))
                os.replace(tmp, dest)
            except BaseException:
                tmp.unlink(missing_ok=True)
                staged.unlink(missing_ok=True)
                raise
        st = self._stat(rel)
        if st is None:
            raise OSError(f"{rel} vanished right after it was placed")
        return st

    def _download_safe(self, rel, local, remote, stats) -> None:
        rmeta = remote[rel]
        self.log(f"[download] {rel} ({rmeta.get('size')} bytes)")
        staged = self._fetch(rel, rmeta)
        now = self._stat(rel)
        if rel in local and not self._same_stat(now, local[rel]):
            # Edited here while the new cloud version was on its way.
            self._conflict_keep_both(rel, local, remote, stats, staged)
            return
        if rel not in local and now is not None:
            # A file appeared here meanwhile: never write over it.
            self._conflict_keep_both(rel, local, remote, stats, staged)
            return
        st = self._place(staged, rel)
        local[rel] = st
        self._mset(rel, st, rmeta)
        stats.downloaded += 1

    def _compare(self, rel, local, remote, stats) -> None:
        """On both sides and not known to match: same content = adopt,
        different = keep both."""
        lm, rm = local[rel], remote[rel]
        if lm["size"] != rm["size"] or lm["size"] > HASH_MAX:
            self._conflict_keep_both(rel, local, remote, stats, None)
            return
        staged = self._fetch(rel, rm)
        try:
            same = sha256_file(staged) == sha256_file(self._local_full(rel))
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        if same:
            staged.unlink(missing_ok=True)
            self._mset(rel, lm, rm)
            stats.skipped += 1
            self.log(f"[same] {rel} (same content on both sides)")
            return
        self._conflict_keep_both(rel, local, remote, stats, staged)

    def _conflict_keep_both(self, rel, local, remote, stats,
                            staged: Optional[Path]) -> None:
        """Keep both versions. The cloud's version is kept under a conflict
        name on both sides; the version here keeps the name."""
        rm = remote[rel]
        when = datetime.now()
        n = 1
        crel = conflict_name(rel, when, n)
        while crel in remote or crel in local or self._local_full(crel).exists():
            n += 1
            crel = conflict_name(rel, when, n)
        self.log(f"[conflict] {rel} -> the cloud's version kept as {crel}")
        if staged is None:
            staged = self._fetch(rel, rm)
        try:
            # The cloud's row is renamed (no second upload), then its content
            # is placed here under the same conflict name.
            self.client.rename_file(self.cfg.tenant_id, rm["id"], self._c(crel))
            crm = {**rm, "name": _name(crel), "parent": _parent(self._c(crel))}
        except ApiError as e:
            if _transient(e):
                staged.unlink(missing_ok=True)
                raise
            crm = None
        cst = self._place(staged, crel)
        local[crel] = cst
        if crm is None:
            crm = self.client.upload(self._local_full(crel), self._remote_full(crel),
                                     _content_type(crel))
        remote[crel] = crm
        self._mset(crel, cst, crm)
        remote.pop(rel, None)
        if rel in local and self._stat(rel):
            meta = self.client.upload(self._local_full(rel), self._remote_full(rel),
                                      _content_type(rel))
            remote[rel] = meta
            self._mset(rel, self._stat(rel) or local[rel], meta)
        else:
            self.manifest.remove(rel)
        stats.conflicts += 1
        stats.clashes.append(f"Kept both copies of “{_name(rel)}”: the cloud's "
                             f"version is “{_name(crel)}”.")

    def _trash_local(self, rel, local, stats) -> None:
        now = self._stat(rel)
        if not self._same_stat(now, local.get(rel)):
            stats.deferred += 1       # touched since the scan: decide next pass
            return
        self.log(f"[delete-local] {rel} (to the Trash)")
        self._to_trash(self._local_full(rel))
        local.pop(rel, None)
        self.manifest.remove(rel)
        stats.deleted_local += 1

    def _to_trash(self, path: Path) -> None:
        try:
            self.trash(path)
        except Exception as e:
            # No Trash for this drive: keep it in a dated folder of the app's
            # own instead. Never deleted outright.
            keep = (app_dir() / "removed" / datetime.now().strftime("%Y-%m-%d")
                    / path.relative_to(self.local_root))
            keep.parent.mkdir(parents=True, exist_ok=True)
            n = 2
            while keep.exists():
                stem, ext = _split_name(path.name)
                keep = keep.with_name(f"{stem}-{n}" + (f".{ext}" if ext else ""))
                n += 1
            shutil.move(str(path), str(keep))
            self.log(f"[delete-local] Trash not available ({e}); kept in {keep}")

    # ---- selective sync -----------------------------------------------------------------
    def _unsync_deselected(self, local, stats) -> None:
        """Folders the person unticked: drop them from this computer. Copies
        that match the cloud are removed (they are safe there, checked row by
        row); anything changed or new here is kept and they are told."""
        gone = [r for r in self.manifest.known_paths() if not self.cfg.path_included(r)]
        if not gone:
            return
        ids = [(self.manifest.get(r) or {}).get("id") for r in gone]
        try:
            alive = self.client.files_state([i for i in ids if i])
        except Exception as e:
            if _transient(e):
                raise Offline(str(e)) from e
            raise
        kept = 0
        for rel in gone:
            man = self.manifest.get(rel) or {}
            st = self._stat(rel)
            if st is None:
                self.manifest.remove(rel)
                continue
            if man.get("id") in alive and self._same_stat(st, man):
                try:
                    self._local_full(rel).unlink()
                except OSError:
                    kept += 1
            else:
                kept += 1
            self.manifest.remove(rel)
        for p in [p for p in self.folders.entries if not self.cfg.path_included(p)]:
            self.folders.entries.pop(p, None)
        # remove the emptied folders, deepest first
        for ex in self.excluded():
            top = self.local_root / ex
            if top.is_dir():
                for d in sorted((p for p in top.rglob("*") if p.is_dir()),
                                key=lambda p: -len(p.parts)):
                    try:
                        d.rmdir()
                    except OSError:
                        pass
                try:
                    top.rmdir()
                except OSError:
                    pass
        if kept:
            stats.notes.append("1 file in a folder you stopped syncing was changed on this "
                               "computer, so it was kept." if kept == 1 else
                               f"{kept:,} files in folders you stopped syncing were changed "
                               "on this computer, so they were kept.")
        self.log(f"[selective] {len(gone)} file(s) left this computer, {kept} kept")

    # ---- renames -------------------------------------------------------------------------
    def _folder_renames(self, ldirs, rfolders, stats) -> bool:
        fm = self.folders.entries
        if not fm:
            return False
        by_id = {v["id"]: p for p, v in rfolders.items()}
        by_ino: Dict[int, List[str]] = {}
        for p, ino in ldirs.items():
            if ino:
                by_ino.setdefault(ino, []).append(p)
        changed = False
        for p in sorted(list(fm), key=lambda x: (x.count("/"), x)):
            ent = fm.get(p)
            if ent is None:
                continue
            here, there = p in ldirs, p in rfolders
            # Renamed or moved in the cloud: same folder id, new path.
            if here and not there and ent.get("id") in by_id:
                q = by_id[ent["id"]]
                if (q != p and q not in ldirs and not _under(q, p)
                        and self.wanted_dir(q) and not self._local_full(q).exists()):
                    self.log(f"[rename-local] folder {p} -> {q}")
                    self._local_full(q).parent.mkdir(parents=True, exist_ok=True)
                    os.rename(self._local_full(p), self._local_full(q))
                    self._rekey(p, q)
                    stats.renamed += 1
                    changed = True
                    continue
            # Renamed or moved here: same folder id on disk, new path.
            if there and not here and ent.get("ino"):
                cands = [q for q in by_ino.get(ent["ino"], [])
                         if q not in fm and q not in rfolders]
                if len(cands) == 1 and self.wanted_dir(cands[0]):
                    q = cands[0]
                    try:
                        if _parent(q):
                            self.client.create_folder(self.cfg.tenant_id,
                                                      self._c(_parent(q)))
                        new_parent = self._c(_parent(q)) if _parent(q) else self.root
                        self.client.move_folder(rfolders[p]["id"], new_parent, _name(q))
                    except ApiError as e:
                        if _transient(e):
                            raise Offline(str(e)) from e
                        self.log(f"[rename-remote] folder {p} -> {q} refused ({e}); "
                                 "syncing it file by file")
                        continue
                    self.log(f"[rename-remote] folder {p} -> {q}")
                    self._rekey(p, q)
                    stats.renamed += 1
                    changed = True
        return changed

    def _file_renames(self, local, remote, busy, stats) -> None:
        by_id = {m["id"]: r for r, m in remote.items()}
        by_ino: Dict[int, List[str]] = {}
        for r, m in local.items():
            if m.get("ino"):
                by_ino.setdefault(m["ino"], []).append(r)
        for rel in sorted(self.manifest.known_paths()):
            man = self.manifest.get(rel)
            if not man or not self.wanted(rel):
                continue
            # Cloud rename: same row id at a new path, file unchanged here.
            if rel in local and rel not in remote and rel not in busy \
                    and man.get("id") and man.get("id") in by_id:
                q = by_id[man["id"]]
                if (q != rel and q not in local and q not in self.manifest.entries
                        and self.wanted(q) and not self._local_full(q).exists()):
                    self.log(f"[rename-local] {rel} -> {q}")
                    self._local_full(q).parent.mkdir(parents=True, exist_ok=True)
                    os.rename(self._local_full(rel), self._local_full(q))
                    local[q] = local.pop(rel)
                    self.manifest.entries[q] = self.manifest.entries.pop(rel)
                    stats.renamed += 1
                    continue
            # Renamed on both sides, to different names, file unchanged: the
            # cloud's name wins and the copy here follows it (one file, not
            # two copies of it).
            if rel not in local and rel not in remote and man.get("ino") \
                    and man.get("id") and man.get("id") in by_id:
                q = by_id[man["id"]]
                cands = [c for c in by_ino.get(man["ino"], [])
                         if c not in self.manifest.entries and c not in remote
                         and c not in busy and self._same_stat(local[c], man)]
                if (len(cands) == 1 and q not in local and q not in self.manifest.entries
                        and self.wanted(q) and not self._local_full(q).exists()):
                    c = cands[0]
                    self.log(f"[rename-local] {c} -> {q} (renamed on both sides; "
                             "the cloud's name kept)")
                    self._local_full(q).parent.mkdir(parents=True, exist_ok=True)
                    os.rename(self._local_full(c), self._local_full(q))
                    local[q] = local.pop(c)
                    self.manifest.entries[q] = self.manifest.entries.pop(rel)
                    stats.renamed += 1
                    continue
            # Rename here: same file id on disk, same size and time, new path.
            if rel not in local and rel in remote and man.get("ino") \
                    and man.get("id") and man.get("id") == remote[rel]["id"]:
                cands = [q for q in by_ino.get(man["ino"], [])
                         if q not in self.manifest.entries and q not in remote
                         and q not in busy and self._same_stat(local[q], man)]
                if len(cands) == 1 and self.wanted(cands[0]):
                    q = cands[0]
                    try:
                        self.client.rename_file(self.cfg.tenant_id, man["id"], self._c(q))
                    except ApiError as e:
                        if _transient(e):
                            raise Offline(str(e)) from e
                        self.log(f"[rename-remote] {rel} -> {q} refused ({e}); "
                                 "sending it as a new file")
                        continue
                    self.log(f"[rename-remote] {rel} -> {q}")
                    rm = remote.pop(rel)
                    remote[q] = {**rm, "name": _name(q), "parent": _parent(self._c(q))}
                    self.manifest.entries[q] = self.manifest.entries.pop(rel)
                    stats.renamed += 1

    # ---- two cloud files, one name ---------------------------------------------------
    def _settle_doubles(self, remote, stats: SyncStats) -> bool:
        """Two cloud files with one name in one folder. A folder on disk holds
        only one, so the walk gave the name to the file this computer already
        syncs (else the oldest); each other one is renamed in the cloud the
        way Blueforge One names a second copy ("Invoice-2.pdf"), so it comes
        down too. Nothing is hidden, written over or deleted. True when
        something was renamed (the caller walks again)."""
        doubles = getattr(self.client, "doubles", None) or {}
        if not doubles:
            return False
        known = set(self.manifest.known_paths())
        taken = {r.lower() for r in remote} | {r.lower() for r in known}
        changed = False
        for crel in sorted(doubles):
            rel = self._from_cloud(crel)
            if not rel or not self.wanted(rel):
                continue
            for meta in doubles[crel]:
                new = None
                for n in range(2, 1000):
                    cand = numbered_name(rel, n)
                    if cand.lower() not in taken and not self._local_full(cand).exists():
                        new = cand
                        break
                if new is None:
                    continue
                try:
                    self.client.rename_file(self.cfg.tenant_id, meta["id"], self._c(new))
                except Exception as e:
                    if _transient(e):
                        raise Offline(str(e)) from e
                    # Not allowed to rename it (another person's file in a
                    # folder this person may only view): it stays in the
                    # cloud as it is, and is tried again next time.
                    self.log(f"[double] {rel}: a second cloud file of this name "
                             f"could not be renamed ({e}); left as it is in the cloud")
                    continue
                taken.add(new.lower())
                changed = True
                stats.renamed += 1
                self.log(f"[double] {rel}: a second cloud file of this name is now {new}")
                stats.notes.append(f"Two files named “{_name(rel)}” were in one "
                                   f"folder of Blueforge One; the second is now "
                                   f"“{_name(new)}”, so both are on this computer.")
        return changed

    # ---- whole folders deleted ------------------------------------------------------------
    def _whole_folder_deletes(self, plan, local, remote, ldirs, rfolders, stats):
        """A folder deleted as a whole goes to the Trash as one folder (one
        restore), here or in the cloud, instead of file by file."""
        acts = dict(plan)
        fm = self.folders.entries
        done_prefix: List[str] = []

        def files_under(d, p):
            return [r for r in d if _under(r, p) and r != p]

        held = set(self.guard.held.get("local", [])) | set(self.guard.held.get("remote", []))
        for p in sorted(fm, key=lambda x: (x.count("/"), x)):
            if any(_under(p, q) for q in done_prefix):
                continue
            if any(_under(h, p) for h in held):
                continue          # waits with the deletes the person is asked about
            # Deleted in the cloud, still here: trash the local folder.
            if p in ldirs and p not in rfolders and not files_under(remote, p):
                mine = files_under(local, p)
                if all(acts.get(r) == "delete_local" for r in mine):
                    self.log(f"[delete-local] folder {p} (to the Trash, {len(mine)} file(s))")
                    self._to_trash(self._local_full(p))
                    for r in mine:
                        acts[r] = "done"
                        local.pop(r, None)
                        self.manifest.remove(r)
                    stats.deleted_local += len(mine)
                    stats.folders_removed += 1
                    for q in [q for q in fm if _under(q, p)]:
                        fm.pop(q, None)
                    done_prefix.append(p)
                    continue
            # Deleted here, still in the cloud: trash the cloud folder.
            if p in rfolders and p not in ldirs and not files_under(local, p) \
                    and not self._local_full(p).exists() and not self._holds_unseen(p):
                theirs = files_under(remote, p)
                if all(acts.get(r) == "delete_remote" for r in theirs):
                    try:
                        self.client.trash_folder(rfolders[p]["id"])
                    except ApiError as e:
                        if _transient(e):
                            raise Offline(str(e)) from e
                        self.log(f"[delete-remote] folder {p} refused ({e}); "
                                 "file by file")
                        continue
                    self.log(f"[delete-remote] folder {p} (to the cloud's Trash, "
                             f"{len(theirs)} file(s))")
                    for r in theirs:
                        acts[r] = "done"
                        remote.pop(r, None)
                        self.manifest.remove(r)
                    for q in [q for q in rfolders if _under(q, p)]:
                        rfolders.pop(q, None)
                    stats.deleted_remote += len(theirs)
                    stats.folders_removed += 1
                    for q in [q for q in fm if _under(q, p)]:
                        fm.pop(q, None)
                    done_prefix.append(p)
        return [(r, acts[r]) for r, _ in plan]

    # ---- folders ----------------------------------------------------------------------------
    def _folders_pass(self, local, remote, rfolders, stats) -> None:
        """Mirror folders themselves (empty ones too) and remember them."""
        fm = self.folders.entries
        _, ldirs, _ = self._scan()
        acct = self.cfg.tenant_id
        held = set(self.guard.held.get("local", [])) | set(self.guard.held.get("remote", []))
        union = sorted(set(ldirs) | set(rfolders) | set(fm),
                       key=lambda x: (x.count("/"), x))
        trashed: List[str] = []
        for p in union:
            if not self.wanted_dir(p) or any(_under(p, t) for t in trashed):
                fm.pop(p, None)
                continue
            here, there, known = p in ldirs, p in rfolders, p in fm
            if (here != there) and known and any(_under(h, p) for h in held):
                continue                # waits with the deletes the person is asked about
            if here and there:
                fm[p] = {"id": rfolders[p]["id"], "ino": ldirs[p]}
            elif here and not there:
                has_files = any(_under(r, p) for r in local)
                if known and not has_files:
                    continue            # removed below, deepest first
                self.log(f"[folder] create in the cloud: {p}")
                self.client.create_folder(acct, self._c(p))
                fm[p] = {"id": None, "ino": ldirs[p]}
                stats.folders_created += 1
            elif there and not here:
                has_files = any(_under(r, p) for r in remote) or self._holds_unseen(p)
                if known and not has_files:
                    try:
                        self.client.trash_folder(rfolders[p]["id"])
                        self.log(f"[folder] to the cloud's Trash: {p}")
                        stats.folders_removed += 1
                        trashed.append(p)
                    except ApiError as e:
                        if _transient(e):
                            raise
                        self.log(f"[folder] could not trash {p} in the cloud ({e})")
                    fm.pop(p, None)
                    continue
                self.log(f"[folder] create here: {p}")
                self._local_full(p).mkdir(parents=True, exist_ok=True)
                fm[p] = {"id": rfolders[p]["id"],
                         "ino": self._local_full(p).stat().st_ino or None}
                stats.folders_created += 1
            else:
                fm.pop(p, None)
        # Folders deleted in the cloud and now empty here: remove, deepest first.
        for p in sorted(set(ldirs) - set(rfolders), key=lambda x: -x.count("/")):
            if p not in fm or fm[p].get("id") is None:
                continue                # unknown, or just created in the cloud
            if any(_under(r, p) for r in local) or any(_under(h, p) for h in held):
                continue
            try:
                self._local_full(p).rmdir()   # only ever an empty folder
                self.log(f"[folder] removed here (gone from the cloud): {p}")
                stats.folders_removed += 1
                fm.pop(p, None)
            except OSError:
                pass                     # something unsynced is inside: keep it
