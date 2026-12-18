# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for SpawnItems ARK Server Studio  (PyInstaller 6.22.x, onedir, windowed)
Product name, exe name and version come from app/__init__.py (via pkg/appinfo.py) - never hard-code them here.

Repository layout (this spec lives in <root>/pkg/; the root is detected automatically):

    <root>/
      app/            python package, entry `python -m app` (app/__main__.py, relative imports)
      app/__init__.py __version__ = "2.0.0"
      web/            static UI (index.html, css, js, i18n)          -> _internal/web
      assets/         maps/*.webp, maps/thumb/*.webp, app.ico/png, brand/ -> _internal/assets
      data/           bundled read-only JSON (catalog, presets, maps)  -> _internal/data
      tools/          fake_asa.py / fake_steamcmd.py (only for --sim)  -> _internal/tools
      pkg/            this spec, appinfo.py, build.bat, make_icon.py, version_info.txt, requirements-build.txt

Result:  dist/<EXE_NAME>/<EXE_NAME>.exe  +  dist/<EXE_NAME>/_internal/{web,assets,data,tools,...}
         (EXE_NAME = "ARK_Server_Studio")

Frozen launcher contract (see CONTRACT_CHANGES.md):
    <EXE_NAME>.exe [app args]                       -> runpy.run_module("app")  (same as `python -m app`)
    <EXE_NAME>.exe --run-tool <script.py> [args]    -> runs a bundled helper script (tools/fake_asa.py ...)
                                                       because sys.executable is the exe, not python.exe

Env switches (all optional):
    ARKSTUDIO_VERSION=2.1.0   override version (else app/__init__.py __version__)
    ARKSTUDIO_CONSOLE=1       build a console exe (debugging) instead of windowed
    ARKSTUDIO_ICON=path.ico   use this icon instead of assets/app.ico (SpawnItems logo; fallback build/app.ico)

Run:  pyinstaller --noconfirm --clean --distpath dist --workpath build/pyi pkg/ArkServerStudio.spec
"""
import ast
import importlib.util
import os
import re
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

# --------------------------------------------------------------------------- paths
SPEC_DIR = Path(SPECPATH).resolve()          # noqa: F821  (injected by PyInstaller)
ROOT = SPEC_DIR if (SPEC_DIR / "app").is_dir() else SPEC_DIR.parent
if not (ROOT / "app" / "__main__.py").is_file():
    raise SystemExit(f"[spec] app/__main__.py not found below {ROOT}")
BUILD_DIR = Path(workpath).resolve()          # noqa: F821  (= <--workpath>/<spec name>, PyInstaller temp)
BUILD_DIR.mkdir(parents=True, exist_ok=True)
OUT_DIR = ROOT / "build"                      # build.bat reads version.txt from here
OUT_DIR.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))                 # so collect_submodules("app") can import the package


# --------------------------------------------------------------------------- identity / version
# Single source of truth: app/__init__.py (APP_NAME, EXE_NAME, __version__ ...), read via pkg/appinfo.py.
import runpy as _runpy
INFO = _runpy.run_path(str(SPEC_DIR / "appinfo.py"))["read_app_info"](ROOT)
VERSION = INFO["VERSION"]
APP_TITLE = INFO["APP_NAME"]
EXE_NAME = INFO["EXE_NAME"]
_m = re.match(r"\d+(?:\.\d+){0,3}", VERSION)          # "2.1.0-beta1" -> 2.1.0
_nums = [int(x) for x in (_m.group(0) if _m else "0").split(".")]
_nums += [0] * (4 - len(_nums))
VER_TUPLE = "(%d, %d, %d, %d)" % tuple(_nums)
VER_DOTTED = "%d.%d.%d.%d" % tuple(_nums)

template = (SPEC_DIR / "version_info.txt").read_text("utf-8")
rendered = (template
            .replace("(2, 0, 0, 0)", VER_TUPLE)
            .replace("u'2.0.0.0'", "u'%s'" % VER_DOTTED)
            .replace("__APP_NAME__", APP_TITLE.replace("'", ""))
            .replace("__EXE_NAME__", EXE_NAME))
# Show the human version (e.g. 2.1.0-beta1) in ProductVersion.
rendered = re.sub(r"(StringStruct\(u'ProductVersion', u')[^']*(')", r"\g<1>%s\g<2>" % VERSION, rendered)
VERSION_FILE = BUILD_DIR / "version_info.rendered.txt"
VERSION_FILE.write_text(rendered, "utf-8")
(OUT_DIR / "version.txt").write_text(VERSION, "utf-8")     # build.bat names the zip with this
print(f"[spec] root={ROOT}  name={APP_TITLE}  exe={EXE_NAME}.exe  version={VERSION} ({VER_DOTTED})")

# --------------------------------------------------------------------------- icon
icon_path = os.environ.get("ARKSTUDIO_ICON") or ""
if not icon_path:
    for cand in (ROOT / "assets" / "app.ico", OUT_DIR / "app.ico"):
        if cand.is_file():
            icon_path = str(cand)
            break
if not icon_path:
    # Last resort: convert the SpawnItems logo PNG now (needs Pillow in the build venv).
    try:
        import runpy
        mk = runpy.run_path(str(SPEC_DIR / "make_icon.py"))
        icon_path = str(mk["build_ico"](None, OUT_DIR / "app.ico"))
    except Exception as exc:  # noqa: BLE001
        print(f"[spec] no icon ({exc}); building with default PyInstaller icon")
        icon_path = None
print(f"[spec] icon={icon_path}")

# --------------------------------------------------------------------------- entry
# A tiny launcher outside the package: running app/__main__.py directly as the top-level
# script would break its relative imports (__package__ would be None).
ENTRY = BUILD_DIR / "arkstudio_entry.py"
ENTRY.write_text(
    "import multiprocessing, runpy\n"
    "if __name__ == '__main__':\n"
    "    multiprocessing.freeze_support()\n"
    "    runpy.run_module('app', run_name='__main__', alter_sys=True)\n",
    "utf-8",
)

# --------------------------------------------------------------------------- data
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache"}
SKIP_SUFFIX = {".pyc", ".pyo", ".orig", ".bak", ".tmp"}
SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}


def _tree(folder: str, skip_md: bool = False) -> list:
    """(src_file, dest_dir) pairs for every shippable file below ROOT/folder."""
    base = ROOT / folder
    out = []
    if not base.is_dir():
        print(f"[spec] WARNING: {folder}/ missing - not bundled")
        return out
    for p in sorted(base.rglob("*")):
        if not p.is_file() or SKIP_DIRS.intersection(p.relative_to(base).parts):
            continue
        if p.suffix.lower() in SKIP_SUFFIX or p.name in SKIP_NAMES:
            continue
        if skip_md and p.suffix.lower() == ".md":          # developer notes (e.g. FRONTEND_CONTRACT.md)
            continue
        out.append((str(p), str(Path(folder) / p.parent.relative_to(base))))
    return out


datas = []
datas += _tree("web", skip_md=True)
datas += _tree("assets")
catalog_files = {"catalog_meta.json", "dinos.json", "known_errors.json", "maps.json", "presets.json", "settings_catalog.json"}
datas += [item for item in _tree("data") if Path(item[0]).name in catalog_files and item[1] == "data"]
datas += [item for item in _tree("tools") if Path(item[0]).name in {"fake_asa.py", "fake_steamcmd.py"} and item[1] == "tools"]
if icon_path and not (ROOT / "assets" / "app.ico").is_file():
    datas.append((icon_path, "assets"))                 # tray icon at runtime: assets/app.ico
for doc in ("README.md", "CHANGELOG.md", "LICENSE"):
    if (ROOT / doc).is_file():
        datas.append((str(ROOT / doc), "."))
print(f"[spec] {len(datas)} data files")

# --------------------------------------------------------------------------- hidden imports
# runpy hides the package from PyInstaller's import scanner, and API modules are loaded via
# importlib (web/router.py API_MODULES) -> collect every app module explicitly. The file walk
# is a safety net for modules whose import fails on the build machine (collect_submodules
# silently skips those).
hiddenimports = set(collect_submodules("app"))
for p in (ROOT / "app").rglob("*.py"):
    if SKIP_DIRS.intersection(p.parts):
        continue
    rel = p.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if parts[-1] != "__main__":
        hiddenimports.add(".".join(parts))

# tools/*.py are shipped as data (run via --run-tool), so their stdlib imports (e.g. sqlite3)
# must be bundled explicitly.
_tool_mods = set()
for p in sorted((ROOT / "tools").glob("*.py")) if (ROOT / "tools").is_dir() else []:
    try:
        tree = ast.parse(p.read_text("utf-8"), str(p))
    except (SyntaxError, UnicodeDecodeError) as exc:
        print(f"[spec] WARNING: cannot parse {p.name}: {exc}")
        continue
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            _tool_mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            _tool_mods.add(node.module)
for mod in sorted(_tool_mods):
    top = mod.split(".")[0]
    if top == "app" or top in getattr(sys, "stdlib_module_names", ()):
        try:
            if importlib.util.find_spec(top) is not None:
                hiddenimports.add(mod)
        except (ImportError, ValueError):
            pass
hiddenimports = sorted(hiddenimports)
print(f"[spec] {len(hiddenimports)} hidden imports")

# Never needed by a stdlib http.server app; keeps the bundle small.
excludes = ["tkinter", "_tkinter", "test", "idlelib", "turtledemo", "lib2to3", "pydoc_data"]

CONSOLE = os.environ.get("ARKSTUDIO_CONSOLE", "") == "1"

a = Analysis(  # noqa: F821
    [str(ENTRY)],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,          # keep asserts/docstrings
)
pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,          # onedir
    name=EXE_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,                      # UPX: more AV false positives, slower start, no real gain
    console=CONSOLE,                # windowed: no black console window for friends
    hide_console=None,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_path,
    version=str(VERSION_FILE),
    uac_admin=False,                # NEVER run the whole manager elevated; elevate per action
    contents_directory="_internal",
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=EXE_NAME,
)
