"""The desktop app's background worker with the 1.3 engine: a held big
delete reaches the menu and the person's answer is applied; a network drop
is "Waiting for connection"; a missing sync folder is told once."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from bfsync import runtime  # noqa: E402
from bfsync.worker import SyncWorker  # noqa: E402

from test_engine import Base  # noqa: E402


class WorkerFlow(Base):
    def setUp(self):
        super().setUp()
        self.state = runtime.AppState()
        self.told = []
        self.worker = SyncWorker(self.state, notify=lambda t, m: self.told.append(m))
        self.guard = self.worker._guard          # the worker owns the guard

    def bind(self):
        e = self.engine(fresh=True)
        e.log = self.worker._log
        e.should_stop = lambda: self.worker._stopev.is_set() or self.worker._paused.is_set()
        self.worker._engine = e
        return e

    def test_held_deletes_reach_the_menu_and_the_answer_is_applied(self):
        for i in range(61):
            self.cloud.put(f"Big/f{i:03}.txt", b"x")
        self.bind()
        self.worker._run_one_pass()
        self.assertEqual(self.state.status, runtime.IDLE)
        for i in range(60):
            (self.root / f"Big/f{i:03}.txt").unlink()
        self.bind()
        self.worker._run_one_pass()
        snap = self.state.snapshot()
        self.assertEqual((snap["held_local"], snap["held_remote"]), (0, 60))
        self.assertEqual(snap["status"], runtime.ERROR)
        self.assertEqual(len(self.cloud.live()), 61)
        self.assertEqual(sum("held" in m for m in self.told), 1)
        self.bind()
        self.worker._run_one_pass()               # asked once, not every pass
        self.assertEqual(sum("held" in m for m in self.told), 1)
        self.worker.answer_held(True)
        self.worker._run_one_pass()
        self.assertEqual(len(self.cloud.live()), 1)
        snap = self.state.snapshot()
        self.assertEqual((snap["held_local"], snap["held_remote"]), (0, 0))
        self.assertEqual(snap["status"], runtime.IDLE)

    def test_keep_them_puts_every_file_back(self):
        for i in range(61):
            self.cloud.put(f"Big/f{i:03}.txt", b"x")
        self.bind()
        self.worker._run_one_pass()
        for i in range(60):
            self.cloud.web_trash(f"Big/f{i:03}.txt")
        self.worker._run_one_pass()
        self.assertEqual(self.state.snapshot()["held_local"], 60)
        self.worker.answer_held(False)
        self.worker._run_one_pass()
        self.assertEqual(len(self.cloud.live()), 61)
        self.assertEqual(len(list((self.root / "Big").iterdir())), 61)

    def test_network_drop_is_waiting_for_connection(self):
        self.cloud.put("a.txt", b"a")
        self.bind()
        self.cloud.fail_after = 0
        self.worker._run_one_pass()
        self.assertEqual(self.state.status, runtime.OFFLINE)
        self.assertIsNone(self.worker._engine)    # rebuilt with a fresh sign-in next time

    def test_missing_folder_is_told_once_and_clears(self):
        self.cloud.put("a.txt", b"a")
        self.bind()
        self.worker._run_one_pass()
        os.rename(self.root, self.tmp / "unplugged")
        self.worker._run_one_pass()
        self.worker._run_one_pass()
        self.assertIn("missing", self.state.snapshot()["needs_you"])
        self.assertEqual(sum("missing" in m for m in self.told), 1)
        self.assertEqual(len(self.cloud.live()), 1)
        os.rename(self.tmp / "unplugged", self.root)
        self.worker._run_one_pass()
        self.assertEqual(self.state.snapshot()["needs_you"], "")
        self.assertEqual(self.state.status, runtime.IDLE)

    def test_pause_stops_a_pass_between_files(self):
        for i in range(10):
            self.cloud.put(f"f{i}.txt", b"x")
        e = self.bind()
        real = e._act
        n = {"acts": 0}

        def counting(*a, **k):
            n["acts"] += 1
            if n["acts"] == 3:
                self.worker._paused.set()
            return real(*a, **k)
        e._act = counting
        self.worker._run_one_pass()
        self.assertEqual(self.state.status, runtime.PAUSED)
        self.assertEqual(len(self.local_files()), 3)


if __name__ == "__main__":
    unittest.main()
