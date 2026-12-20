"""Source and PyInstaller must agree on every local application module."""
from pathlib import Path
import tempfile
import unittest

from tools.publish_files import bundled_modules, verify_bundle_modules


class BundlePolicyTest(unittest.TestCase):
    def test_only_allowlisted_python_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            names = {"app": "app/__init__.py", "app.__main__": "app/__main__.py",
                     "app.web": "app/web/__init__.py", "app.web.router": "app/web/router.py"}
            files = {Path(p) for p in names.values()} | {Path("tools/fake_asa.py")}
            self.assertEqual(bundled_modules(files), set(names))
            pure = [(key, str(root / p), "PYMODULE") for key, p in names.items()]
            verify_bundle_modules(pure, files, root)
            for bad in (pure[1:], pure + [("app.private", str(root / "app/private.py"), "PYMODULE")],
                        pure + [("secret", str(root / "secret.py"), "PYMODULE")],
                        pure + [("app.web", str(root.parent / "app/web/__init__.py"), "PYMODULE")]):
                with self.assertRaises(SystemExit):
                    verify_bundle_modules(bad, files, root)
