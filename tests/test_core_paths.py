import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _core_helpers
from app import APP_ID, paths


class PathsTest(unittest.TestCase):
    def setUp(self):
        self._saved = paths._data_dir

    def tearDown(self):
        paths._data_dir = self._saved

    def test_source_layout(self):
        self.assertFalse(paths.is_frozen())
        self.assertEqual(paths.source_root(), _core_helpers.ROOT)
        self.assertEqual(paths.resource("web"), _core_helpers.ROOT / "web")
        self.assertEqual(paths.bundled_data("maps.json"), _core_helpers.ROOT / "data" / "maps.json")

    def test_explicit_data_dir_wins(self):
        d = Path(tempfile.mkdtemp()) / "x"
        with mock.patch.dict(os.environ, {"ARKMANAGER_DATA": str(Path(tempfile.mkdtemp()))}):
            got = paths.init_data_dir(d)
        self.assertEqual(got, d.resolve())
        for sub in ("state", "logs", "backups", "crash_reports"):
            self.assertTrue((got / sub).is_dir())
        self.assertEqual(paths.config_path(), got / "config.json")

    def test_sim_ignores_live_env_and_never_falls_back_to_userdata(self):
        env = Path(tempfile.mkdtemp())
        with mock.patch.dict(os.environ, {"ARKMANAGER_DATA": str(env)}):
            self.assertEqual(paths.data_dir_candidates(sim=False)[0], env)
            self.assertEqual(paths.data_dir_candidates(sim=True),
                             [paths.source_root() / ".simdata", paths.user_data_root() / "simdata"])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ARKMANAGER_DATA", None)
            c = paths.data_dir_candidates(sim=True)
            self.assertEqual(c[0], paths.source_root() / ".simdata")
            c = paths.data_dir_candidates(sim=False)
            self.assertEqual(c[0], paths.source_root() / "userdata")
            self.assertEqual(c[-1].name, APP_ID)

    def test_unwritable_explicit_raises(self):
        f = Path(tempfile.mkdtemp()) / "file"
        f.write_text("x")
        with self.assertRaises(RuntimeError):
            paths.init_data_dir(f / "sub")

    def test_frozen_portable(self):
        exe_dir = Path(tempfile.mkdtemp())
        (exe_dir / "portable.txt").write_text("")
        with mock.patch.object(paths, "is_frozen", return_value=True), \
                mock.patch.object(paths, "exe_dir", return_value=exe_dir), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ARKMANAGER_DATA", None)
            c = paths.data_dir_candidates()
        self.assertEqual(c[0], exe_dir / "data")


if __name__ == "__main__":
    unittest.main()
