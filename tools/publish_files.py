"""publish_files.py - copies the PUBLIC files of this project into the Portable_Release/ git working tree.

Used by Publish_GitLab.bat (and therefore by Release_OneClick.bat). Allow-list based: only the folders and
files listed below are ever published; internal notes, AI-assistant context, keys, user data and build output
never leave this PC. The target is mirrored (files deleted here disappear there too); its .git folder is kept.

    python tools/publish_files.py Portable_Release      mirror into Portable_Release/
    python tools/publish_files.py --list                 only print what would be published
Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import fnmatch
import re
import os
import shutil
import stat
import sys
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PUBLIC_DIRS = ["app", "web", "assets", "data", "tools", "tests", "pkg", "docs"]
PUBLIC_FILES = ["README.md", "CHANGELOG.md", "LICENSE", "pyproject.toml", ".gitlab-ci.yml", ".gitattributes",
                ".gitignore"]
PUBLIC_ROOT_GLOBS = ["*.bat"]

# never published, at any depth (matched against every path part and the file name)
NEVER = [
    # internal build-agent notes
    "CONTRACT_CHANGES.md", "FRONTEND_ISSUES.md", "FRONTEND_CONTRACT.md", "i18n_keys_*.txt",
    "screens", "config.json", "config.json.bak", "*.db", "*.sqlite", "*.sqlite3",
    # privacy guard (same list as the other SpawnItems tools)
    "*_llm_kontextdatei*", "*CLAUDE.md", "*AGENTS.md", "*GEMINI.md", ".cursorrules", ".vscode", ".idea",
    "*.local.*", ".env", "*Token*.txt", "*token*.txt", "keys.dat", "fleet.dat", "fleet-sim.dat",
    # user data / build output / caches
    "userdata", ".simdata", "dist", "build", "release", "Portable_Release", ".venv*", "__pycache__",
    "*.pyc", "*.pyo", ".pytest_cache", ".ruff_cache", ".mypy_cache", "*.log", ".git", "Thumbs.db", "desktop.ini",
    ".DS_Store",
]


def _blocked(rel: Path) -> bool:
    return any(fnmatch.fnmatch(part, pat) for part in rel.parts for pat in NEVER)


def check_content(rel, data):
    text = data.decode("utf-16" if data.startswith(b"\xff\xfe") else "utf-8", errors="ignore")
    if re.search(r"ASS1\|[\d.]+\|\d+\|(?:read|control)\|[a-f0-9]{16}\|[A-Za-z0-9_-]{43}", text):
        raise SystemExit(f"Fleet invitation detected in {rel}")
    if re.search(r"(?i)(?:glpat-|ghp_|github_pat_)[a-z0-9_-]{16,}|-----BEGIN (?:RSA |EC )?PRIVATE KEY-----"
                 r"|[a-z]:[\\/]+(?:users[\\/]|ai[\\/])|/home/[c]laude/|discord(?:app)?\.com/api/webhooks/\d{10,}/", text):
        raise SystemExit(f"Sensitive content detected in {rel}")


def public_files(root: Path = ROOT) -> list[Path]:
    """Relative paths of every file that is published."""
    root = Path(root)
    out: set[Path] = set()
    for d in PUBLIC_DIRS:
        base = root / d
        if base.is_dir():
            for p in base.rglob("*"):
                rel = p.relative_to(root)
                if p.is_file() and not _blocked(rel):
                    out.add(rel)
    for name in PUBLIC_FILES:
        if (root / name).is_file() and not _blocked(Path(name)):
            out.add(Path(name))
    for pat in PUBLIC_ROOT_GLOBS:
        for p in root.glob(pat):
            if p.is_file() and not _blocked(Path(p.name)):
                out.add(Path(p.name))
    manifest = root / "tools/public-files.txt"
    approved = {Path(x) for x in manifest.read_text(encoding="utf-8").splitlines() if x}
    if not approved.issubset(out):
        raise SystemExit("Missing or forbidden public paths: " + str(approved - out))
    for rel in approved:
        path = root / rel
        if path.is_symlink() or path.resolve() != path.absolute():
            raise SystemExit(f"Unexpected link: {rel}")
        check_content(rel, path.read_bytes())
    return sorted(approved)


def mirror(target: Path, root: Path = ROOT) -> list[Path]:
    """Makes `target` (except its .git) contain exactly the public files. -> list of published files."""
    root, target = Path(root).resolve(), Path(target).resolve()
    if target == root or target in root.parents or target.name != "Portable_Release":
        raise SystemExit(f"publish_files: refusing to mirror into {target}")
    files = public_files(root)
    target.mkdir(parents=True, exist_ok=True)
    for item in target.rglob("*"):
        if ".git" in item.relative_to(target).parts:
            continue
        if item.is_symlink() or item.resolve() != item.absolute():
            raise SystemExit(f"Unexpected link in release tree: {item}")
        if item.is_file() and not os.access(item, os.W_OK):
            item.chmod(stat.S_IWRITE | stat.S_IREAD)
    for child in target.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for rel in files:
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / rel, dst)
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("target", nargs="?", default="Portable_Release")
    ap.add_argument("--list", action="store_true", help="only print the public files")
    if sys.argv[1:] == ["--verify-index"]:
        expected = {p.as_posix() for p in public_files()}
        raw = subprocess.check_output(["git", "-C", str(ROOT / "Portable_Release"), "ls-files", "-z"])
        if set(raw.decode("utf8").strip("\0").split("\0")) != expected:
            raise SystemExit("Unexpected files in release index")
        return 0
    a = ap.parse_args(argv)
    if a.list:
        for rel in public_files():
            print(rel.as_posix())
        return 0
    target = Path(a.target)
    if not target.is_absolute():
        target = ROOT / target
    files = mirror(target)
    print(f"publish_files: {len(files)} public files -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
