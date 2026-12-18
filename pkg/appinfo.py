"""appinfo.py - read product name/version from app/__init__.py without importing the app.

Single source of truth for the product identity (APP_NAME, APP_SHORT, EXE_NAME, APP_ID,
APP_USER_MODEL_ID, __version__). Used by the PyInstaller spec and by build.bat:

    python pkg/appinfo.py --cmd > build/appinfo.cmd     (build.bat then runs: call build\\appinfo.cmd)
    python pkg/appinfo.py                               (prints KEY=VALUE lines)

Env ARKSTUDIO_VERSION overrides the version (CI: tag v2.1.0 -> 2.1.0).
"""
from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEYS = ("__version__", "APP_NAME", "APP_SHORT", "EXE_NAME", "APP_ID", "APP_USER_MODEL_ID")
DEFAULTS = {"__version__": "0.0.0", "APP_NAME": "SpawnItems ARK Server Studio", "APP_SHORT": "ARK Server Studio",
            "EXE_NAME": "ARK_Server_Studio", "APP_ID": "SpawnItemsArkServerStudio",
            "APP_USER_MODEL_ID": "SpawnItems.ArkServerStudio"}


def read_app_info(root: Path | str = ROOT) -> dict:
    init = Path(root) / "app" / "__init__.py"
    info = dict(DEFAULTS)
    tree = ast.parse(init.read_text("utf-8"), str(init))
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in KEYS and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                info[name] = node.value.value
    file_ver = info["__version__"].lstrip("vV")
    # release ZIP (same naming as Make_Release_Zip.bat / tools/release_project.json): release/ARK-Server-Studio-v2.0.0-windows.zip
    info["RELEASE_ZIP"] = "release/%s-v%s-windows.zip" % (info["APP_SHORT"].replace(" ", "-"), file_ver)
    env_ver = os.environ.get("ARKSTUDIO_VERSION", "").strip().lstrip("vV")
    if env_ver:
        info["__version__"] = env_ver
    info["VERSION"] = info.pop("__version__")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", info["EXE_NAME"]):
        raise ValueError(f"EXE_NAME {info['EXE_NAME']!r} must be a plain file name")
    return info


def _cmd_safe(v: str) -> str:
    # cmd.exe: no quotes/percent/redirection characters inside set "K=V"
    return re.sub(r'["%&|<>^!]', "", v)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    info = read_app_info()
    for k, v in info.items():
        if "--cmd" in argv:
            print(f'set "{k}={_cmd_safe(v)}"')
        else:
            print(f"{k}={v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
