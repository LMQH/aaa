"""工作模式状态存储：实例隔离、授权与阻塞分离、生命周期与分叉复制。"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from aaa.sessions import work_modes as store
from aaa.sessions.work_modes import (
    STATUS_ACTIVE,
    STATUS_COMPLETED,
    STATUS_PAUSED,
    STATUS_STOPPED,
    WorkModeState,
)


class WorkModeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = tmp / "sessions.db"

    def _state(self, **overrides) -> WorkModeState:
        values = dict(
            session_id="session-a",
            mode_id="goal",
            agent_id="main",
            data={"contract": "测试通过", "turns": 3},
            elapsed_ms=1200,
        )
        values.update(overrides)
        return store.save(WorkModeState(**values), self.db)

    def test_roundtrip_and_instance_isolation(self) -> None:
        saved = self._state()
        loaded = store.load("session-a", "goal", self.db)
        self.assertEqual(loaded.mode_id, "goal")
        self.assertEqual(loaded.data, saved.data)
        self.assertEqual(loaded.elapsed_ms, 1200)
        self.assertEqual(loaded.status, STATUS_ACTIVE)

        store.save(WorkModeState(
            session_id="session-a", mode_id="goal", agent_id="other", data={"contract": "别的"},
        ), self.db)
        self.assertEqual(store.load("session-a", "goal", self.db).agent_id, "main")
        self.assertEqual(store.load("session-a", "goal", self.db, agent_id="other").data,
                         {"contract": "别的"})
        self.assertEqual(len(store.list_for_session("session-a", self.db)), 1)
        self.assertEqual(len(store.list_for_session("session-a", self.db, agent_id="other")), 1)

    def test_current_mode_tracks_per_agent_session(self) -> None:
        store.set_current("session-a", "goal", self.db)
        self.assertEqual(store.current("session-a", self.db), "goal")
        store.set_current("session-a", "research", self.db)
        self.assertEqual(store.current("session-a", self.db), "research")
        self.assertIsNone(store.current("session-a", self.db, agent_id="other"))
        store.clear_current("session-a", self.db)
        self.assertIsNone(store.current("session-a", self.db))

    def test_pause_revokes_authorization_and_resume_checks_blockers(self) -> None:
        active = self._state()
        paused = store.pause(active, "user", self.db)
        self.assertEqual(paused.status, STATUS_PAUSED)
        self.assertFalse(paused.run_authorized)
        self.assertIsNone(store.pause(paused, "user", self.db))

        blocked = store.save(store.add_blocker(paused, "等待选择数据库"), self.db)
        with self.assertRaises(ValueError):
            store.resume(blocked, self.db)
        unblocked = store.save(store.remove_blocker(blocked, "等待选择数据库"), self.db)
        resumed = store.resume(unblocked, self.db)
        self.assertEqual(resumed.status, STATUS_ACTIVE)
        self.assertTrue(resumed.run_authorized)
        self.assertEqual(resumed.pause_reason, "")
        self.assertEqual(resumed.elapsed_ms, 1200)

    def test_resume_requires_grant_and_stop_is_terminal_but_kept(self) -> None:
        paused = store.pause(self._state(), "switch", self.db)
        with self.assertRaises(ValueError):
            store.resume(paused, self.db, grant_authorization=False)

        stopped = store.stop(paused, "用户停止", self.db)
        self.assertEqual(stopped.status, STATUS_STOPPED)
        self.assertFalse(stopped.run_authorized)
        self.assertEqual(stopped.pause_reason, "用户停止")
        self.assertIsNotNone(store.load("session-a", "goal", self.db))
        with self.assertRaises(ValueError):
            store.resume(stopped, self.db)

        store.clear(stopped, self.db)
        self.assertIsNone(store.load("session-a", "goal", self.db))
        self.assertIsNone(store.current("session-a", self.db))

    def test_unavailable_mode_cannot_resume_and_record_survives(self) -> None:
        paused = store.pause(self._state(), "restore", self.db)
        unavailable = store.save(replace(paused, available=False), self.db)
        with self.assertRaises(ValueError):
            store.resume(unavailable, self.db)
        self.assertIsNotNone(store.load("session-a", "goal", self.db))

    def test_copy_session_pauses_running_but_preserves_completed(self) -> None:
        active = self._state()
        store.set_current("session-a", "goal", self.db)
        store.save(WorkModeState(
            session_id="session-a", mode_id="review", agent_id="main",
            status=STATUS_COMPLETED, data={"done": True}, elapsed_ms=50,
        ), self.db)

        copied = store.copy_session("session-a", "session-b", self.db)
        self.assertEqual([s.mode_id for s in copied], ["goal", "review"])
        goal = store.load("session-b", "goal", self.db)
        self.assertEqual((goal.status, goal.run_authorized, goal.pause_reason),
                         (STATUS_PAUSED, False, "restore"))
        self.assertEqual(goal.data, active.data)
        self.assertEqual(store.load("session-b", "review", self.db).status, STATUS_COMPLETED)
        self.assertEqual(store.current("session-b", self.db), "goal")
        store.delete_session("session-a", self.db)
        self.assertEqual(store.list_for_session("session-a", self.db), [])
        self.assertEqual(len(store.list_for_session("session-b", self.db)), 2)


if __name__ == "__main__":
    unittest.main()
