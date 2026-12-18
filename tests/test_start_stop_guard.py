import unittest
from unittest.mock import Mock, patch
from threading import RLock
from app.manager import Manager, JobFailed


class StartupStop(unittest.TestCase):
    def setUp(self):
        self.m = Mock()
        self.rt = self.m._rt.return_value
        self.rt.lock = RLock()
        self.rt.state = "starting"
        self.rt.online_at = None
        self.rt.graceful_stop.return_value = {"saved": True}
        self.job = Mock(kind="stop")

    def stop(self):
        return Manager._do_stop(self.m, self.job, "test", 0, "user", None)

    @patch("app.manager.log_event")
    def test_wait_then_save(self, log):
        def ready(delay):
            self.rt.graceful_stop.assert_not_called()
            self.rt.online_at = 1
        with patch("app.manager.time.sleep", side_effect=ready):
            self.assertTrue(self.stop()["saved"])
        self.assertTrue(self.rt.graceful_stop.call_args.kwargs["strict"])
        self.assertEqual(self.job.update.call_args.kwargs["step"], "job.step.waiting_ready_stop")

    @patch("app.manager.ONLINE_TIMEOUT_S", 0)
    def test_timeout_without_kill(self):
        with self.assertRaises(JobFailed):
            self.stop()
        self.rt.graceful_stop.assert_not_called()
        self.rt.kill.assert_not_called()
