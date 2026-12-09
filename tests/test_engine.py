"""Break-it tests for the Blueforge One Sync engine (1.3).

Run: python -m unittest discover -s tests -v
Each test is a way a real computer can lose, double or mangle a file.
Ported from the sister desk-sync app's tests (which run this engine's design),
plus the cases only this app has: an upgrade from 1.2, a sync folder that
changes or goes missing, a sync limited to one cloud folder, the real Trash,
and a cloud list longer than one page.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from bfsync import engine as E  # noqa: E402
from bfsync.api import NetworkError  # noqa: E402
from bfsync.config import Config  # noqa: E402
from bfsync.engine import NeedsYou, Offline, SyncEngine, conflict_name  # noqa: E402

from fakecloud import FakeCloud, FakeTrash  # noqa: E402

HOME_VARS = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="bfsync-test-")
        self.tmp = Path(self._td.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self._env = {k: os.environ.get(k) for k in HOME_VARS}
        os.environ["HOME"] = str(self.home)
        os.environ["USERPROFILE"] = str(self.home)      # Path.home() on Windows
        self.root = self.home / "Blueforge One" / "QA"
        self.cloud = FakeCloud()
        self.trash = FakeTrash(self.tmp / "trash")
        self.now = [time.time() + 1000]   # everything on disk is "settled"
        self.logs = []
        self.cfg_extra = {}
        self._engine = None
        self.guard = E.DeleteGuard()

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    @property
    def app_dir(self):
        return self.home / ".blueforge-one-sync"

    def engine(self, fresh=False, **kw):
        if self._engine is None or fresh:
            cfg = Config({"email": "qa@example.invalid", "refresh_token": "x",
                          "tenant_id": "acct", "local_folder": str(self.root),
                          **self.cfg_extra})
            kw.setdefault("trash", self.trash)
            self._engine = SyncEngine(cfg, self.cloud, log=self.logs.append,
                                      guard=self.guard, clock=lambda: self.now[0], **kw)
        return self._engine

    def sync(self, fresh=True):
        return self.engine(fresh=fresh).sync_once()

    def write(self, rel, data: bytes, age=0.0):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        t = time.time() - 50 - age
        os.utime(p, (t, t))
        return p

    def read(self, rel):
        return (self.root / rel).read_bytes()

    def local_files(self):
        return sorted(p.relative_to(self.root).as_posix()
                      for p in self.root.rglob("*") if p.is_file())

    def assertQuiet(self):
        """A pass right after a full sync must move nothing."""
        before = len(self.cloud.calls)
        st = self.sync()
        moved = (st.uploaded, st.downloaded, st.deleted_local, st.deleted_remote,
                 st.conflicts, st.renamed)
        self.assertEqual(moved, (0, 0, 0, 0, 0, 0), self.logs[-12:])
        self.assertEqual(st.errors, [])
        ops = {o for o, _ in self.cloud.calls[before:]}
        self.assertTrue(ops <= {"walk", "files_state"}, ops)


class FirstSync(Base):
    def test_both_ways_and_quiet_after(self):
        self.cloud.put("Bank statements/WF_2026-10.pdf", b"bank")
        self.cloud.put("loose.txt", b"loose")
        self.write("Notes/todo.txt", b"todo")
        st = self.sync()
        self.assertEqual((st.uploaded, st.downloaded), (1, 2))
        self.assertEqual(self.read("Bank statements/WF_2026-10.pdf"), b"bank")
        self.assertEqual(self.cloud.data("Notes/todo.txt"), b"todo")
        self.assertQuiet()

    def test_same_name_same_content_is_adopted_not_doubled(self):
        self.cloud.put("a/report.pdf", b"same bytes")
        self.write("a/report.pdf", b"same bytes")
        st = self.sync()
        self.assertEqual((st.uploaded, st.conflicts), (0, 0))
        self.assertEqual(len(self.cloud.live()), 1)
        self.assertQuiet()

    def test_same_size_different_content_keeps_both(self):
        """1.2 took two files of one size as the same file (bug 12)."""
        self.cloud.put("a/report.pdf", b"cloud vers")
        self.write("a/report.pdf", b"local vers")
        st = self.sync()
        self.assertEqual(st.conflicts, 1)
        names = self.local_files()
        self.assertEqual(len(names), 2, names)
        conflict = [n for n in names if "(conflict" in n][0]
        self.assertEqual(self.read("a/report.pdf"), b"local vers")
        self.assertEqual(self.read(conflict), b"cloud vers")
        self.assertEqual(self.cloud.data("a/report.pdf"), b"local vers")
        self.assertEqual(self.cloud.data(conflict), b"cloud vers")
        self.assertEqual(st.clashes, [f"Kept both copies of “report.pdf”: the cloud's "
                                      f"version is “{conflict.rsplit('/', 1)[-1]}”."])
        self.assertQuiet()


class Edits(Base):
    def setUp(self):
        super().setUp()
        self.cloud.put("doc.txt", b"v1")
        self.sync()

    def test_edit_here_goes_up_and_old_version_is_in_cloud_trash(self):
        """1.2 could not save any edit: the cloud refuses a new storage key
        on an existing row (bug 1)."""
        old_id = self.cloud.live()["doc.txt"]["id"]
        self.write("doc.txt", b"version two", age=-10)
        st = self.sync()
        self.assertEqual(st.uploaded, 1)
        self.assertEqual(st.errors, [])
        self.assertEqual(self.cloud.data("doc.txt"), b"version two")
        self.assertNotEqual(self.cloud.live()["doc.txt"]["id"], old_id)
        self.assertIsNotNone(self.cloud.files[old_id]["deleted_at"])  # restorable
        self.assertQuiet()

    def test_two_edits_in_a_row(self):
        for n, data in enumerate((b"second", b"third!!", b"fourth"), 1):
            self.write("doc.txt", data, age=-10 * n)
            self.assertEqual(self.sync().uploaded, 1)
            self.assertEqual(self.cloud.data("doc.txt"), data)
        self.assertEqual(sum(1 for r in self.cloud.files.values() if r["deleted_at"]), 3)
        self.assertQuiet()

    def test_edit_in_cloud_comes_down(self):
        self.cloud.web_replace("doc.txt", b"from the web")
        st = self.sync()
        self.assertEqual(st.downloaded, 1)
        self.assertEqual(self.read("doc.txt"), b"from the web")
        self.assertQuiet()

    def test_same_size_edit_in_cloud_is_seen(self):
        self.cloud.web_replace("doc.txt", b"v2")      # same size as v1
        self.sync()
        self.assertEqual(self.read("doc.txt"), b"v2")

    def test_edit_on_both_sides_keeps_both(self):
        self.cloud.web_replace("doc.txt", b"web edit")
        self.write("doc.txt", b"desk edit!", age=-10)
        st = self.sync()
        self.assertEqual(st.conflicts, 1)
        self.assertEqual(self.read("doc.txt"), b"desk edit!")
        conflict = [n for n in self.local_files() if "(conflict" in n][0]
        self.assertEqual(self.read(conflict), b"web edit")
        self.assertEqual(self.cloud.data(conflict), b"web edit")
        self.assertEqual(self.cloud.data("doc.txt"), b"desk edit!")
        self.assertQuiet()


class Deletes(Base):
    def setUp(self):
        super().setUp()
        self.cloud.put("keep.txt", b"keep")
        self.cloud.put("gone.txt", b"gone")
        self.sync()

    def test_delete_here_goes_to_cloud_trash(self):
        (self.root / "gone.txt").unlink()
        st = self.sync()
        self.assertEqual(st.deleted_remote, 1)
        self.assertNotIn("gone.txt", self.cloud.live())
        self.assertQuiet()

    def test_delete_in_cloud_goes_to_this_computers_trash(self):
        """1.2 deleted the file for good (bug 10)."""
        self.cloud.web_trash("gone.txt")
        st = self.sync()
        self.assertEqual(st.deleted_local, 1)
        self.assertFalse((self.root / "gone.txt").exists())
        self.assertEqual(len(self.trash.items), 1)
        self.assertEqual(self.trash.items[0][1].read_bytes(), b"gone")
        self.assertQuiet()

    def test_edit_here_beats_delete_in_cloud(self):
        self.cloud.web_trash("gone.txt")
        self.write("gone.txt", b"edited meanwhile", age=-10)
        self.sync()
        self.assertEqual(self.cloud.data("gone.txt"), b"edited meanwhile")
        self.assertEqual(self.trash.items, [])

    def test_edit_in_cloud_beats_delete_here(self):
        (self.root / "gone.txt").unlink()
        self.cloud.web_replace("gone.txt", b"edited on the web")
        self.sync()
        self.assertEqual(self.read("gone.txt"), b"edited on the web")
        self.assertIn("gone.txt", self.cloud.live())

    def test_walk_that_misses_a_file_deletes_nothing(self):
        """A cloud list that skipped a row (1.2's unordered pages, bug 2)
        must never delete that file here."""
        self.cloud.hide_from_walk = {"keep.txt"}
        st = self.sync()
        self.assertEqual(st.deleted_local, 0)
        self.assertTrue((self.root / "keep.txt").exists())
        self.assertEqual(self.trash.items, [])


class MassDelete(Base):
    def setUp(self):
        super().setUp()
        for i in range(80):
            self.cloud.put(f"Big/f{i:03}.txt", b"x%d" % i)
        self.cloud.put("other.txt", b"o")
        self.sync()

    def test_sixty_deletes_at_once_are_held(self):
        """The job's own check: 60 deletes at once are held, not done (bug 3)."""
        for i in range(60):
            (self.root / f"Big/f{i:03}.txt").unlink()
        st = self.sync()
        self.assertEqual(st.held_deletes, 60)
        self.assertEqual(st.deleted_remote, 0)
        self.assertEqual(len(self.cloud.live()), 81)
        self.assertEqual(len(self.guard.held["remote"]), 60)

    def test_sixty_deletes_are_held_in_a_big_workspace_too(self):
        """The limit is flat: 60 of 2,600 files gone at once still asks."""
        for i in range(2520):
            self.cloud.put(f"Archive/a{i:04}.txt", b"a")
        self.assertEqual(self.sync().downloaded, 2520)
        for i in range(60):
            (self.root / f"Archive/a{i:04}.txt").unlink()
        st = self.sync()
        self.assertEqual((st.held_deletes, st.deleted_remote), (60, 0))
        self.assertEqual(len(self.cloud.live()), 2601)

    def test_many_cloud_deletes_wait_then_put_back(self):
        e = self.engine(fresh=True)
        for i in range(70):
            self.cloud.web_trash(f"Big/f{i:03}.txt")
        st = e.sync_once()
        self.assertEqual(st.held_deletes, 70)
        self.assertEqual(st.deleted_local, 0)
        self.assertEqual(len(list((self.root / "Big").iterdir())), 80)
        e.release_held(remove=False)
        e.sync_once()
        self.assertEqual(len([r for r in self.cloud.live() if r.startswith("Big/")]), 80)
        self.assertEqual(self.trash.items, [])

    def test_many_deletes_here_then_the_person_says_delete(self):
        e = self.engine(fresh=True)
        for i in range(70):
            (self.root / f"Big/f{i:03}.txt").unlink()
        st = e.sync_once()
        self.assertEqual(st.held_deletes, 70)
        self.assertEqual(len(self.cloud.live()), 81)
        e.release_held(remove=True)
        st = e.sync_once()
        self.assertEqual(st.deleted_remote, 70)
        self.assertEqual(len(self.cloud.live()), 11)

    def test_the_yes_covers_one_batch_only(self):
        e = self.engine(fresh=True)
        for i in range(70):
            (self.root / f"Big/f{i:03}.txt").unlink()
        e.sync_once()
        e.release_held(remove=True)
        e.sync_once()
        self.assertFalse(e.allow_mass_delete)
        for i in range(70, 80):                       # the rest of Big
            (self.root / f"Big/f{i:03}.txt").unlink()
        for i in range(60):                           # and a second big batch
            self.cloud.put(f"More/m{i:03}.txt", b"m")
        e.sync_once()
        for i in range(60):
            (self.root / f"More/m{i:03}.txt").unlink()
        st = e.sync_once()
        self.assertGreater(st.held_deletes, 0)        # asked again
        self.assertEqual(len([r for r in self.cloud.live() if r.startswith("More/")]), 60)

    def test_a_big_delete_split_over_two_passes_still_waits(self):
        e = self.engine(fresh=True)
        for i in range(30):
            (self.root / f"Big/f{i:03}.txt").unlink()
        st = e.sync_once()
        self.assertEqual(st.deleted_remote, 30)        # 30 alone is an ordinary clean-up
        for i in range(30, 70):
            (self.root / f"Big/f{i:03}.txt").unlink()
        self.now[0] += 5
        st = e.sync_once()
        self.assertEqual(st.held_deletes, 40)          # 70 in a few seconds: asked
        self.assertEqual(st.deleted_remote, 0)
        self.assertEqual(len([r for r in self.cloud.live() if r.startswith("Big/")]), 50)
        e.release_held(remove=False)                   # keep them
        e.sync_once()
        self.assertEqual(len(list((self.root / "Big").iterdir())), 50)
        for i in range(70, 75):                        # the answer starts the count again
            (self.root / f"Big/f{i:03}.txt").unlink()
        st = e.sync_once()
        self.assertEqual((st.deleted_remote, st.held_deletes), (5, 0))

    def test_the_count_outlives_a_rebuilt_engine(self):
        """The app rebuilds the engine after a network drop; deletes spread
        over the drop still add up (the guard is the worker's)."""
        for i in range(30):
            (self.root / f"Big/f{i:03}.txt").unlink()
        self.assertEqual(self.sync().deleted_remote, 30)
        for i in range(30, 70):
            (self.root / f"Big/f{i:03}.txt").unlink()
        self.now[0] += 5
        st = self.sync(fresh=True)
        self.assertEqual(st.held_deletes, 40)

    def test_deletes_far_apart_are_not_added_up(self):
        e = self.engine(fresh=True)
        for i in range(30):
            (self.root / f"Big/f{i:03}.txt").unlink()
        self.assertEqual(e.sync_once().deleted_remote, 30)
        self.now[0] += 11 * 60
        for i in range(30, 70):
            (self.root / f"Big/f{i:03}.txt").unlink()
        st = e.sync_once()
        self.assertEqual((st.deleted_remote, st.held_deletes), (40, 0))

    def test_sync_folder_gone_deletes_nothing_in_cloud(self):
        """A drive unplugged or the folder moved: 1.2 made a new empty folder
        and sent every file to the cloud's Trash."""
        os.rename(self.root, self.tmp / "moved-away")
        with self.assertRaises(NeedsYou) as cm:
            self.sync()
        self.assertEqual(cm.exception.kind, "folder")
        self.assertEqual(len(self.cloud.live()), 81)
        self.assertFalse(self.root.exists())
        os.rename(self.tmp / "moved-away", self.root)  # plugged back in
        self.assertQuiet()

    def test_sync_folder_emptied_deletes_nothing_in_cloud(self):
        os.rename(self.root, self.tmp / "moved-away")
        self.root.mkdir()
        st = self.sync()
        self.assertEqual(st.deleted_remote, 0)
        self.assertEqual(st.held_deletes, 81)
        self.assertEqual(len(self.cloud.live()), 81)

    def test_cloud_suddenly_empty_deletes_nothing_here(self):
        self.cloud.hide_from_walk = set(self.cloud.live())
        for row in self.cloud.files.values():       # and the check agrees
            row["deleted_at"] = "x"
        st = self.sync()
        self.assertEqual(st.deleted_local, 0)
        self.assertGreater(st.held_deletes, 0)
        self.assertEqual(len(self.local_files()), 81)


class SyncFolderChanged(Base):
    def test_a_new_sync_folder_starts_fresh_and_deletes_nothing(self):
        """1.2 kept the old file list when the folder changed, so the new,
        empty folder looked like every file was deleted here."""
        for i in range(8):
            self.cloud.put(f"d/f{i}.txt", b"%d" % i)
        self.sync()
        self.root = self.home / "Elsewhere"
        st = self.sync()
        self.assertEqual((st.deleted_remote, st.held_deletes), (0, 0))
        self.assertEqual(st.downloaded, 8)
        self.assertEqual(len(self.cloud.live()), 8)
        self.assertQuiet()

    def test_home_folder_as_sync_folder_is_refused(self):
        self.root = self.home
        with self.assertRaises(NeedsYou):
            self.sync()

    def test_a_folder_never_synced_is_made(self):
        self.cloud.put("a.txt", b"a")
        self.assertFalse(self.root.exists())
        self.sync()
        self.assertEqual(self.read("a.txt"), b"a")


class UpgradeFrom12(Base):
    def test_a_12_file_list_is_read_without_moving_anything(self):
        """1.2 marked each file with its cloud row's created_at. The first
        1.3 pass must not fetch or send everything again."""
        rows = {}
        for i in range(5):
            fid = self.cloud.put(f"Docs/f{i}.txt", b"same %d" % i)
            rows[f"Docs/f{i}.txt"] = self.cloud.files[fid]
        entries = {}
        for rel, row in rows.items():
            p = self.write(rel, row["data"])
            s = p.stat()
            entries[rel] = {"size": s.st_size, "mtime": s.st_mtime,
                            "remote_updated_at": row["created_at"]}
        self.app_dir.mkdir(parents=True, exist_ok=True)
        (self.app_dir / "state-acct.json").write_text(json.dumps(entries))
        st = self.sync()
        self.assertEqual((st.uploaded, st.downloaded, st.conflicts), (0, 0, 0))
        saved = json.loads((self.app_dir / "state-acct.json").read_text())
        for rel, row in rows.items():
            self.assertEqual(saved[rel]["id"], row["id"])
            self.assertEqual(saved[rel]["remote_updated_at"], row["path"])
        self.assertQuiet()
        self.write("Docs/f0.txt", b"edited after the upgrade", age=-10)
        self.assertEqual(self.sync().uploaded, 1)
        self.assertEqual(self.cloud.data("Docs/f0.txt"), b"edited after the upgrade")


class Renames(Base):
    def setUp(self):
        super().setUp()
        self.cloud.put("Taxes/2025/return.pdf", b"return")
        self.cloud.put("Taxes/2025/w2.pdf", b"w2")
        self.cloud.put("photo.jpg", b"jpg")
        self.sync()
        self.cloud.calls.clear()

    def test_rename_in_cloud_moves_file_here_without_download(self):
        self.cloud.web_rename("photo.jpg", "Pictures/truck.jpg")
        st = self.sync()
        self.assertEqual(st.renamed, 1)
        self.assertEqual(self.cloud.count("download"), 0)
        self.assertEqual(self.read("Pictures/truck.jpg"), b"jpg")
        self.assertFalse((self.root / "photo.jpg").exists())
        self.assertQuiet()

    def test_rename_here_renames_in_cloud_without_upload(self):
        """1.2 sent a renamed file again as a new one (bug 11)."""
        (self.root / "Pictures").mkdir()
        os.rename(self.root / "photo.jpg", self.root / "Pictures/truck.jpg")
        st = self.sync()
        self.assertEqual(st.renamed, 1)
        self.assertEqual(self.cloud.count("upload"), 0)
        self.assertIn("Pictures/truck.jpg", self.cloud.live())
        self.assertNotIn("photo.jpg", self.cloud.live())
        self.assertQuiet()

    def test_folder_rename_here_is_one_cloud_move(self):
        os.rename(self.root / "Taxes", self.root / "Tax papers")
        st = self.sync()
        self.assertEqual(self.cloud.count("move_folder"), 1)
        self.assertEqual(self.cloud.count("upload"), 0)
        self.assertEqual(self.cloud.data("Tax papers/2025/w2.pdf"), b"w2")
        self.assertIsNone(self.cloud.folder_by_path("Taxes"))
        self.assertGreaterEqual(st.renamed, 1)
        self.assertQuiet()

    def test_folder_rename_in_cloud_is_one_move_here(self):
        f = self.cloud.folder_by_path("Taxes")
        self.cloud.move_folder(f["id"], "", "Tax papers")
        self.cloud.calls.clear()
        self.sync()
        self.assertEqual(self.cloud.count("download"), 0)
        self.assertEqual(self.read("Tax papers/2025/return.pdf"), b"return")
        self.assertFalse((self.root / "Taxes").exists())
        self.assertQuiet()

    def test_file_renamed_a_moment_ago_is_never_a_delete_and_copy(self):
        os.rename(self.root / "photo.jpg", self.root / "new name.jpg")
        self.now[0] = time.time()            # the rename just happened
        st = self.sync()
        self.assertEqual(st.deleted_remote, 0)
        self.assertEqual(self.cloud.count("upload"), 0)
        self.now[0] = time.time() + 1000
        self.sync()
        self.assertIn("new name.jpg", self.cloud.live())
        self.assertNotIn("photo.jpg", self.cloud.live())
        self.assertEqual(self.cloud.count("upload"), 0)
        self.assertQuiet()


class Mixed(Renames):
    def test_cloud_rename_plus_edit_here_keeps_the_edit(self):
        self.cloud.web_rename("photo.jpg", "Pictures/truck.jpg")
        self.write("photo.jpg", b"edited jpg", age=-10)
        self.sync()
        self.assertEqual(self.read("Pictures/truck.jpg"), b"edited jpg")
        self.assertEqual(self.cloud.data("Pictures/truck.jpg"), b"edited jpg")
        self.assertQuiet()

    def test_renamed_differently_on_both_sides_loses_nothing(self):
        os.rename(self.root / "photo.jpg", self.root / "mine.jpg")
        self.cloud.web_rename("photo.jpg", "theirs.jpg")
        self.sync()
        self.assertEqual(self.read("theirs.jpg"), b"jpg")
        self.assertFalse((self.root / "mine.jpg").exists())
        self.assertEqual([r for r in self.cloud.live() if r.endswith(".jpg")], ["theirs.jpg"])
        self.assertQuiet()

    def test_renamed_differently_and_edited_keeps_both(self):
        os.rename(self.root / "photo.jpg", self.root / "mine.jpg")
        self.write("mine.jpg", b"edited here", age=-10)
        self.cloud.web_rename("photo.jpg", "theirs.jpg")
        self.sync()
        self.assertEqual(self.read("mine.jpg"), b"edited here")
        self.assertEqual(self.read("theirs.jpg"), b"jpg")
        self.assertEqual(self.cloud.data("mine.jpg"), b"edited here")
        self.assertQuiet()

    def test_rename_plus_edit_here_loses_nothing(self):
        os.rename(self.root / "photo.jpg", self.root / "edited.jpg")
        self.write("edited.jpg", b"new pixels", age=-10)
        self.sync()
        self.assertEqual(self.cloud.data("edited.jpg"), b"new pixels")
        self.assertNotIn("photo.jpg", self.cloud.live())
        self.assertQuiet()

    def test_conflict_when_the_cloud_refuses_the_rename(self):
        from bfsync.api import ApiError

        def refuse(*a, **k):
            raise ApiError("update changed nothing (no permission?)")
        self.cloud.web_replace("photo.jpg", b"web pixels")
        self.write("photo.jpg", b"desk pixels!", age=-10)
        self.cloud.rename_file = refuse
        st = self.sync()
        self.assertEqual(st.conflicts, 1)
        live = self.cloud.live()
        conflict = [r for r in live if "(conflict" in r][0]
        self.assertEqual(self.cloud.data(conflict), b"web pixels")
        self.assertEqual(self.cloud.data("photo.jpg"), b"desk pixels!")
        self.assertEqual(self.read(conflict), b"web pixels")


class Folders(Base):
    def setUp(self):
        super().setUp()
        self.cloud.put("keep.txt", b"k")      # the cloud never looks empty here

    def test_empty_folders_both_ways_and_removal(self):
        self.cloud.ensure("Empty in cloud")
        (self.root / "Empty here").mkdir(parents=True)
        self.sync()
        self.assertTrue((self.root / "Empty in cloud").is_dir())
        self.assertIsNotNone(self.cloud.folder_by_path("Empty here"))
        self.assertQuiet()
        self.cloud.trash_folder(self.cloud.folder_by_path("Empty in cloud")["id"])
        (self.root / "Empty here").rmdir()
        self.sync()
        self.assertFalse((self.root / "Empty in cloud").exists())
        self.assertIsNone(self.cloud.folder_by_path("Empty here"))

    def test_folder_deleted_here_is_one_cloud_trash(self):
        for i in range(5):
            self.cloud.put(f"Old/sub/f{i}.txt", b"x")
        self.sync()
        self.cloud.calls.clear()
        os.rename(self.root / "Old", self.tmp / "away")   # gone from the folder
        st = self.sync()
        self.assertEqual(self.cloud.count("trash_folder"), 1)
        self.assertEqual(self.cloud.count("trash_file"), 0)
        self.assertEqual(st.deleted_remote, 5)
        self.assertEqual(set(self.cloud.live()), {"keep.txt"})

    def test_folder_deleted_in_cloud_is_one_trash_item_here(self):
        for i in range(5):
            self.cloud.put(f"Old/f{i}.txt", b"x")
        self.sync()
        self.cloud.trash_folder(self.cloud.folder_by_path("Old")["id"])
        st = self.sync()
        self.assertEqual(st.deleted_local, 5)
        self.assertEqual(len(self.trash.items), 1)
        self.assertFalse((self.root / "Old").exists())

    def test_folder_deleted_here_never_takes_cloud_files_this_computer_never_had(self):
        for i in range(3):
            self.cloud.put(f"Old/f{i}.txt", b"x")
        self.cloud.put("Old/partial.crdownload", b"another device's download")
        self.sync()
        self.assertFalse((self.root / "Old/partial.crdownload").exists())
        os.rename(self.root / "Old", self.tmp / "away")
        st = self.sync()
        self.assertEqual(self.cloud.count("trash_folder"), 0)
        self.assertEqual(st.deleted_remote, 3)
        self.assertIn("Old/partial.crdownload", self.cloud.live())
        self.assertIsNotNone(self.cloud.folder_by_path("Old"))

    def test_only_folder_deleted_in_cloud_waits(self):
        """Everything synced vanishing at once is asked, never just done."""
        self.cloud.web_trash("keep.txt")
        for i in range(5):
            self.cloud.put(f"Only/f{i}.txt", b"x")
        self.sync()
        self.cloud.trash_folder(self.cloud.folder_by_path("Only")["id"])
        st = self.sync()
        self.assertEqual(st.held_deletes, 5)
        self.assertEqual(len(self.local_files()), 5)


class HalfWritten(Base):
    def test_temp_files_never_travel_either_way(self):
        """1.2 sent lock and half-written files up (bug 8)."""
        self.write(".goutputstream-ABC123", b"temp")
        self.write("~$report.docx", b"owner")
        self.write("big.iso.part", b"partial")
        self.write("Thumbs.db", b"thumbs")
        self.cloud.put("download.crdownload", b"cloud temp")
        self.sync()
        self.assertEqual(set(self.cloud.live()), {"download.crdownload"})
        self.assertFalse((self.root / "download.crdownload").exists())
        self.sync()
        self.assertIn("download.crdownload", self.cloud.live())   # never deleted

    def test_file_still_being_written_waits(self):
        self.write("video.mp4", b"growing")
        self.now[0] = time.time()          # it was written just now
        st = self.sync()
        self.assertEqual(st.uploaded, 0)
        self.assertEqual(st.deferred, 1)
        self.now[0] = time.time() + 1000
        st = self.sync()
        self.assertEqual(st.uploaded, 1)

    def test_a_file_stamped_after_the_scan_began_waits(self):
        """Written while a big folder was being read, or a file clock a moment
        ahead (Windows, FAT drives): still being written, not sent half done."""
        p = self.write("growing.mov", b"half")
        ahead = time.time() + 2
        os.utime(p, (ahead, ahead))
        self.now[0] = time.time()
        st = self.sync()
        self.assertEqual((st.uploaded, st.deferred), (0, 1))

    def test_a_file_from_a_wrong_clock_still_syncs(self):
        p = self.write("camera.jpg", b"jpg")
        far = time.time() + 3 * 24 * 3600          # a camera set three days ahead
        os.utime(p, (far, far))
        self.now[0] = time.time() + 30
        st = self.sync()
        self.assertEqual(st.uploaded, 1)

    def test_cut_download_never_leaves_a_broken_file(self):
        """1.2 wrote downloads straight into place; a cut one was then sent
        up over the good cloud copy (bug 4)."""
        self.cloud.put("scan.pdf", b"0123456789" * 100)
        self.cloud.truncate_downloads = True
        st = self.sync()
        self.assertEqual(st.downloaded, 0)
        self.assertEqual(len(st.errors), 1)
        self.assertFalse((self.root / "scan.pdf").exists())
        self.assertEqual(self.cloud.count("upload"), 0)
        self.cloud.truncate_downloads = False
        self.sync()
        self.assertEqual(self.read("scan.pdf"), b"0123456789" * 100)
        self.assertEqual(list((self.app_dir / "partial").iterdir()), [])

    def test_file_that_appears_here_during_a_download_is_kept(self):
        self.cloud.put("a.txt", b"cloud copy")
        e = self.engine(fresh=True)
        real = self.cloud.download

        def slow_download(full, dest):
            real(full, dest)
            self.write("a.txt", b"made here meanwhile")
        self.cloud.download = slow_download
        st = e.sync_once()
        del self.cloud.download
        self.assertEqual(st.conflicts, 1)
        self.assertEqual(self.read("a.txt"), b"made here meanwhile")
        conflict = [n for n in self.local_files() if "(conflict" in n][0]
        self.assertEqual(self.read(conflict), b"cloud copy")


class OfflineAndErrors(Base):
    def test_network_drop_stops_the_pass_and_catches_up(self):
        """1.2 failed every remaining file one by one (bug 9)."""
        for i in range(30):
            self.cloud.put(f"f{i:02}.txt", b"data")
        self.cloud.fail_after = 6
        with self.assertRaises(Offline):
            self.sync()
        got = len(self.local_files())
        self.assertLess(got, 30)
        self.cloud.fail_after = None
        self.sync()
        self.assertEqual(len(self.local_files()), 30)
        self.assertQuiet()

    def test_the_clients_own_network_error_is_offline_too(self):
        for i in range(10):
            self.cloud.put(f"f{i:02}.txt", b"data")
        self.cloud.fail_after = 3
        self.cloud.fail_with = NetworkError
        with self.assertRaises(Offline):
            self.sync()
        self.cloud.fail_after = None
        self.sync()
        self.assertEqual(len(self.local_files()), 10)

    def test_a_file_over_the_clouds_limit_is_not_sent_every_pass(self):
        self.cloud.put("keep.txt", b"k")
        self.write("huge.iso", b"0123456789" * 20)
        old = E.CLOUD_FILE_LIMIT
        E.CLOUD_FILE_LIMIT = 100
        try:
            st = self.sync()
        finally:
            E.CLOUD_FILE_LIMIT = old
        self.assertEqual(self.cloud.count("upload"), 0)
        self.assertEqual(len(st.errors), 1)
        self.assertIn("over the cloud's limit", st.errors[0])
        self.assertTrue((self.root / "huge.iso").exists())

    def test_cloud_full_asks_the_person(self):
        self.cloud.put("keep.txt", b"k")
        self.write("new.bin", b"data")
        self.cloud.full = True
        with self.assertRaises(NeedsYou) as cm:
            self.sync()
        self.assertEqual(cm.exception.kind, "full")
        self.assertTrue((self.root / "new.bin").exists())


class StopMidPass(Base):
    def test_stop_between_files_keeps_what_was_done(self):
        for i in range(30):
            self.cloud.put(f"Docs/d{i:02}.txt", b"d%d" % i)
        e = self.engine(fresh=True)
        n = {"acts": 0}
        real = e._act

        def counting(*a, **k):
            n["acts"] += 1
            return real(*a, **k)
        e._act = counting
        e.should_stop = lambda: n["acts"] >= 10
        with self.assertRaises(E.Stopped):
            e.sync_once()
        self.assertEqual(len(self.local_files()), 10)
        st = self.sync()                              # a fresh engine carries on
        self.assertEqual(st.downloaded, 20)
        self.assertEqual(st.uploaded, 0)
        self.assertEqual(len(self.local_files()), 30)
        self.assertQuiet()


class DoubleNames(Base):
    """Two cloud files with one name in one folder (bug 7): both must end up
    on this computer, the same way every time."""

    def test_web_upload_of_one_name_twice_keeps_both(self):
        self.cloud.put("dup.txt", b"older")
        self.cloud.put("dup.txt", b"newer")
        st = self.sync()
        self.assertEqual(st.renamed, 1)
        self.assertEqual(self.read("dup.txt"), b"older")
        self.assertEqual(self.read("dup-2.txt"), b"newer")
        self.assertEqual(self.cloud.data("dup.txt"), b"older")
        self.assertEqual(self.cloud.data("dup-2.txt"), b"newer")
        self.assertEqual(self.cloud.hidden_duplicates, 0)
        self.assertQuiet()

    def test_three_of_one_name_and_a_taken_number(self):
        self.cloud.put("a.txt", b"1")
        self.cloud.put("a-2.txt", b"already here")
        self.cloud.put("a.txt", b"2")
        self.cloud.put("a.txt", b"3")
        self.sync()
        self.assertEqual(self.local_files(), ["a-2.txt", "a-3.txt", "a-4.txt", "a.txt"])
        self.assertEqual(self.read("a.txt"), b"1")
        self.assertEqual(self.read("a-2.txt"), b"already here")
        self.assertEqual(self.read("a-3.txt"), b"2")
        self.assertEqual(self.read("a-4.txt"), b"3")
        self.assertQuiet()

    def test_another_device_files_a_name_this_computer_just_sent(self):
        self.write("Invoices/Invoice 1182.pdf", b"%PDF this computer's copy")
        self.sync()
        self.cloud.put("Invoices/Invoice 1182.pdf", b"%PDF another copy")
        st = self.sync()
        self.assertEqual(st.uploaded, 0)
        self.assertEqual(st.downloaded, 1)
        self.assertEqual(self.read("Invoices/Invoice 1182.pdf"), b"%PDF this computer's copy")
        self.assertEqual(self.read("Invoices/Invoice 1182-2.pdf"), b"%PDF another copy")
        self.assertEqual(self.trash.items, [])
        self.assertQuiet()

    def test_older_row_of_the_same_name_still_comes_down(self):
        self.write("Invoices/Invoice 1182.pdf", b"%PDF this computer's copy")
        self.sync()
        fid = self.cloud.put("Invoices/Invoice 1182.pdf", b"%PDF another copy")
        self.cloud.files[fid]["created_at"] = "2026-11-29T00:00:000000000"
        st = self.sync()
        self.assertEqual(st.uploaded, 0)
        self.assertEqual(self.read("Invoices/Invoice 1182.pdf"), b"%PDF this computer's copy")
        self.assertEqual(self.read("Invoices/Invoice 1182-2.pdf"), b"%PDF another copy")
        self.assertQuiet()

    def test_refused_rename_writes_over_nothing_and_tries_again(self):
        from bfsync.api import ApiError

        def refuse(*a, **k):
            raise ApiError("update changed nothing (no permission?)")
        self.write("r.txt", b"desk")
        self.sync()
        self.cloud.put("r.txt", b"other")
        self.cloud.rename_file = refuse
        st = self.sync()
        self.assertEqual(st.downloaded, 0)
        self.assertEqual(self.read("r.txt"), b"desk")
        self.assertEqual(self.local_files(), ["r.txt"])
        del self.cloud.rename_file            # the cloud takes it again
        self.sync()
        self.assertEqual(self.read("r.txt"), b"desk")
        self.assertEqual(self.read("r-2.txt"), b"other")
        self.assertQuiet()

    def test_edit_here_still_goes_up_over_the_kept_one(self):
        self.write("r.txt", b"desk")
        self.sync()
        self.cloud.put("r.txt", b"other")
        self.write("r.txt", b"desk, edited", age=-10)
        self.sync()
        self.assertEqual(self.cloud.data("r.txt"), b"desk, edited")
        self.assertEqual(self.cloud.data("r-2.txt"), b"other")
        self.assertEqual(self.read("r-2.txt"), b"other")
        self.assertQuiet()


class Selective(Base):
    def setUp(self):
        super().setUp()
        self.cloud.put("Dropbox/huge/a.bin", b"a")
        self.cloud.put("Taxes/t.pdf", b"t")
        self.cloud.put("root.txt", b"r")
        self.cfg_extra = {"sync_all": False,
                          "sync_candidates": ["Dropbox", "Taxes"],
                          "sync_folders": ["Taxes"]}

    def test_unticked_folder_is_left_out_by_the_server_too(self):
        """1.2 read the whole workspace every pass (bug 13)."""
        self.sync()
        self.assertEqual(self.cloud.walk_args[-1][0], {"Dropbox"})

    def test_unticked_folder_never_comes_down_and_is_never_deleted(self):
        self.sync()
        self.assertFalse((self.root / "Dropbox").exists())
        (self.root / "Dropbox").mkdir()      # a folder of that name made here
        self.sync()
        self.assertIn("Dropbox/huge/a.bin", self.cloud.live())
        self.assertEqual(sorted(self.local_files()), ["Taxes/t.pdf", "root.txt"])

    def test_unticking_removes_synced_copies_and_keeps_changed_ones(self):
        self.cloud.put("Taxes/edit.txt", b"e")
        self.sync()
        self.write("Taxes/edit.txt", b"changed here", age=-10)
        self.cfg_extra["sync_folders"] = []
        st = self.sync()
        self.assertFalse((self.root / "Taxes/t.pdf").exists())
        self.assertEqual(self.read("Taxes/edit.txt"), b"changed here")
        self.assertIn("Taxes/t.pdf", self.cloud.live())
        self.assertTrue(any("kept" in n for n in st.notes))

    def test_a_folder_made_after_setup_comes_down(self):
        self.sync()
        self.cloud.put("New stuff/Invoices/2026/Invoice 1182.pdf", b"%PDF m")
        self.cloud.put("Taxes/2026/w9.pdf", b"%PDF t")
        st = self.sync()
        self.assertEqual(st.downloaded, 2)
        self.assertEqual(self.read("New stuff/Invoices/2026/Invoice 1182.pdf"), b"%PDF m")
        self.assertQuiet()


class OneCloudFolder(Base):
    """remote_root: this computer syncs one cloud folder, not the workspace."""

    def setUp(self):
        super().setUp()
        self.cloud.put(".synctest/a.txt", b"a")
        self.cloud.put(".synctest/sub/b.txt", b"b")
        self.cloud.put("Other/c.txt", b"c")
        self.cloud.put("top.txt", b"t")
        self.cfg_extra = {"remote_root": ".synctest"}

    def test_only_that_folder_both_ways(self):
        self.sync()
        self.assertEqual(self.local_files(), ["a.txt", "sub/b.txt"])
        self.assertEqual(self.cloud.walk_args[-1][1], ".synctest")
        self.write("new/d.txt", b"d")
        self.sync()
        self.assertEqual(self.cloud.data(".synctest/new/d.txt"), b"d")
        self.write("a.txt", b"a, edited", age=-10)
        self.sync()
        self.assertEqual(self.cloud.data(".synctest/a.txt"), b"a, edited")
        (self.root / "sub" / "b.txt").unlink()
        self.sync()
        self.assertNotIn(".synctest/sub/b.txt", self.cloud.live())
        self.assertIn("Other/c.txt", self.cloud.live())
        self.assertIn("top.txt", self.cloud.live())
        self.assertQuiet()

    def test_folder_rename_inside_it(self):
        self.sync()
        os.rename(self.root / "sub", self.root / "renamed")
        self.sync()
        self.assertEqual(self.cloud.count("upload"), 0)
        self.assertEqual(self.cloud.data(".synctest/renamed/b.txt"), b"b")
        self.assertQuiet()


class WindowsNames(Base):
    def test_a_cloud_name_windows_cannot_hold_is_left_alone(self):
        self.cloud.put("Q&A: notes?.txt", b"x")
        self.cloud.put("fine.txt", b"y")
        e = self.engine(fresh=True)
        e._windows = True
        st = e.sync_once()
        self.assertEqual(st.errors, [])
        self.assertEqual(self.local_files(), ["fine.txt"])
        self.assertIn("Q&A: notes?.txt", self.cloud.live())
        self.assertTrue(E.unsafe_on_windows("a/CON.txt"))
        self.assertTrue(E.unsafe_on_windows("trailing dot."))
        self.assertFalse(E.unsafe_on_windows("Taxes/2025/w2 (final).pdf"))


class RealTrash(Base):
    def test_a_file_removed_by_sync_lands_in_the_systems_trash(self):
        """No stand-in: the real Recycle Bin / Trash (or, where a drive has
        none, the app's own dated folder). Never deleted outright."""
        self.cloud.put("keep.txt", b"keep")
        self.cloud.put("gone.txt", b"to the trash")
        self.engine(fresh=True, trash=None).sync_once()
        self.cloud.web_trash("gone.txt")
        st = self.engine(fresh=True, trash=None).sync_once()
        self.assertEqual((st.deleted_local, st.errors), (1, []))
        self.assertFalse((self.root / "gone.txt").exists())
        if sys.platform.startswith("linux"):
            places = [self.home / ".local/share/Trash/files", self.app_dir / "removed"]
            found = [p for d in places if d.exists() for p in d.rglob("gone.txt")]
            self.assertEqual(len(found), 1, places)
            self.assertEqual(found[0].read_bytes(), b"to the trash")


class Paging(unittest.TestCase):
    """The cloud list is read in pages by row id, so no row is ever skipped
    or read twice (1.2 paged by offset with no order, bug 2)."""

    def _serve(self, n, cap):
        from bfsync.api import SupabaseClient
        ids = sorted(f"{i:08x}-0000-4000-8000-{i:012x}" for i in range(n))
        rows = [{"id": i, "name": f"f{k}.txt", "parent": "", "path": f"acct/{i}",
                 "size": 1, "created_at": "2026-12-09"} for k, i in enumerate(ids)]
        c = SupabaseClient(access_token="x")
        seen = []

        class R:
            status_code = 200

            def __init__(self, data):
                self._d = data

            def json(self):
                return self._d

        def fake_request(method, url, **kw):
            q = parse_qs(urlparse(url).query)
            seen.append(url)
            if "/folders" in url:
                return R([])
            self.assertEqual(q["order"], ["id.asc"])
            limit = min(int(q["limit"][0]), cap)
            after = unquote(q["id"][0])[3:] if "id" in q else ""
            return R([r for r in rows if r["id"] > after][:limit])
        c._request = fake_request
        files, _ = c.walk_tree("acct")
        return files, rows, seen

    def test_2500_rows_all_read_once(self):
        files, rows, seen = self._serve(2500, cap=1000)
        self.assertEqual(len(files), 2500)
        self.assertEqual({m["id"] for m in files.values()}, {r["id"] for r in rows})

    def test_a_server_that_gives_fewer_rows_per_page_loses_none(self):
        files, rows, _ = self._serve(2500, cap=400)
        self.assertEqual(len(files), 2500)


class Names(unittest.TestCase):
    def test_conflict_name_keeps_folders_and_extension(self):
        """1.2 split the whole path at its last dot (bug 6)."""
        from datetime import datetime
        w = datetime(2026, 11, 30, 8, 15)
        self.assertEqual(conflict_name("v1.2/notes", w), "v1.2/notes (conflict 2026-11-30 0815)")
        self.assertEqual(conflict_name("a/Report.pdf", w), "a/Report (conflict 2026-11-30 0815).pdf")
        self.assertEqual(conflict_name(".env", w), ".env (conflict 2026-11-30 0815)")
        self.assertEqual(conflict_name("x.tar.gz", w, 2), "x.tar (conflict 2026-11-30 0815 2).gz")

    def test_numbered_name(self):
        self.assertEqual(E.numbered_name("Folder/Invoice.pdf", 2), "Folder/Invoice-2.pdf")
        self.assertEqual(E.numbered_name("v1.2/notes", 2), "v1.2/notes-2")
        self.assertEqual(E.numbered_name(".bashrc", 3), ".bashrc-3")
        self.assertEqual(E.numbered_name("a/b.tar.gz", 2), "a/b.tar-2.gz")

    def test_ignore_rules(self):
        from bfsync import ignore
        for bad in (".goutputstream-XYZ", "~$a.docx", ".~lock.a.odt#", "a.part",
                    "a.crdownload", "x~", ".DS_Store", ".Trash-1000/a", "a/.git/HEAD",
                    "Thumbs.db", "desktop.ini", "a.tmp"):
            self.assertTrue(ignore.ignored(bad), bad)
        for good in ("a.pdf", ".hidden-notes", "Taxes/2025/w2.pdf", "tmpfile.txt"):
            self.assertFalse(ignore.ignored(good), good)

    def test_storage_names_the_cloud_accepts(self):
        """The cloud's file store refuses "#", "%", accents (InvalidKey);
        1.2 used the raw name (bug 5). The hidden key is cleaned, the name
        people see is not."""
        import re
        from bfsync.api import storage_safe
        allowed = re.compile(r"^[A-Za-z0-9 ._()/!*'&$@=;:+,?-]*$")  # the store's own rule
        for name in ("W-2 #1 (final).pdf", "Statement 50% off éè — Nov.pdf",
                     "文件.txt", "...", " ", "a/b\\c.txt", "x" * 400 + ".pdf",
                     "y" * 400, "emoji \U0001F600.png"):
            safe = storage_safe(name)
            self.assertTrue(allowed.match(safe), (name, safe))
            self.assertTrue(0 < len(safe) <= 120, (name, len(safe)))
            self.assertNotIn("/", safe)
        self.assertEqual(storage_safe("W-2 #1 (final).pdf"), "W-2 _1 (final).pdf")
        self.assertTrue(storage_safe("x" * 400 + ".pdf").endswith(".pdf"))
        self.assertEqual(storage_safe("Plain name.pdf"), "Plain name.pdf")


if __name__ == "__main__":
    unittest.main()
