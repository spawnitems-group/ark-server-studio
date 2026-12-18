import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.__main__ import open_store, run_tool


class FirstRunIsolation(unittest.TestCase):
    def test_sensitive_flags_require_json_boolean(self):
        from app.api_servers import _flag
        from app.web.router import ApiError
        for key in ("delete_files", "force", "allow_kill"):
            self.assertTrue(_flag({key: True}, key))
            self.assertFalse(_flag({key: False}, key))
            self.assertFalse(_flag({}, key))
            for value in ("false", "true", 1, None):
                with self.assertRaises(ApiError):
                    _flag({key: value}, key)

    def test_only_bundled_simulators_are_accepted(self):
        with patch("runpy.run_path") as run:
            self.assertEqual(run_tool([__file__]), 2)
            run.assert_not_called()
            self.assertEqual(run_tool(["tools/fake_asa.py"]), 0)
            run.assert_called_once()

    def test_sim_never_searches_real_v1_folders(self):
        with tempfile.TemporaryDirectory() as tmp, patch("app.paths.v1_config_candidates") as search:
            self.assertFalse(open_store(Path(tmp), True).servers())
            search.assert_not_called()

    def test_live_first_run_still_checks_migration(self):
        with tempfile.TemporaryDirectory() as tmp, patch("app.paths.v1_config_candidates", return_value=[]) as search:
            open_store(Path(tmp), False)
            search.assert_called_once_with()
