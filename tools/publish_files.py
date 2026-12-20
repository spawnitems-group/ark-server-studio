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
import hashlib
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


def source_digest(root=ROOT):
    digest = hashlib.sha256()
    for path in public_files(root):
        digest.update(path.as_posix().encode() + b"\0")
        digest.update(hashlib.sha256((root / path).read_bytes()).digest())
    return digest.hexdigest()


def check_target(target):
    raw = Path(target).absolute()
    for path in (raw, raw / ".git"):
        if path.is_symlink() or path.is_junction() or path.resolve() != path:
            raise SystemExit("Unexpected link in release destination")
    return raw


def verify_index(root=ROOT):
    """Match the actual staged Git objects, including allowed LF normalization."""
    expected = os.environ.get("ARKSTUDIO_APPROVED_SOURCE")
    if expected and source_digest(root) != expected:
        raise SystemExit("Approved sources changed after testing")
    git = ["git", "-C", str(root / "Portable_Release")]
    raw = subprocess.check_output(git + ["ls-files", "-s", "-z"])
    objects = {}
    for entry in raw.decode("utf8").strip("\0").split("\0"):
        meta, name = entry.split("\t", 1)
        mode, oid, stage = meta.split()
        if stage != "0" or mode not in ("100644", "100755") or name in objects:
            raise SystemExit("Unexpected index entry: " + name)
        objects[name] = oid
    files = public_files(root)
    if set(objects) != {p.as_posix() for p in files}:
        raise SystemExit("Unexpected files in release index")
    # Read staged bytes in a single batch so filters and prior index entries
    # cannot smuggle a different file into an otherwise correct path list.
    stream = subprocess.check_output(git + ["cat-file", "--batch"],
                                     input="".join(oid + "\n" for oid in objects.values()).encode())
    pos = 0
    for name, oid in objects.items():
        end = stream.index(b"\n", pos)
        actual, kind, length = stream[pos:end].decode().split()
        pos = end + 1
        data = stream[pos:pos + int(length)]
        pos += int(length) + 1
        original = (root / name).read_bytes()
        normalized = original if b"\0" in original or name.endswith(".ini") else original.replace(b"\r\n", b"\n")
        if kind != "blob" or actual != oid or data not in (original, normalized):
            raise SystemExit("Index differs from reviewed source: " + name)
    if expected and source_digest(root) != expected:
        raise SystemExit("Source changed during index validation")


def push_index(repo, version):
    """Create exactly one public commit without moving HEAD until the push succeeds."""
    directory = check_target(ROOT / "Portable_Release")
    if not re.fullmatch(r"v[0-9][0-9A-Za-z.\-]*", version):
        raise SystemExit("Unexpected version")
    git = ["git", "-C", str(directory)]

    def read(*args):
        return subprocess.check_output(git + list(args), text=True, timeout=90).strip()

    if read("symbolic-ref", "HEAD") != "refs/heads/main":
        raise SystemExit("Expected release branch main")
    remote = read("ls-remote", "--heads", repo, "refs/heads/main").split()
    parent = remote[0] if remote else ""
    local = subprocess.run(git + ["rev-parse", "-q", "--verify", "HEAD"], capture_output=True, text=True)
    if local.returncode not in (0, 1) or local.stdout.strip() != parent:
        raise SystemExit("Unexpected local history. Review main before publishing.")
    tree = read("write-tree")
    verify_index()
    if read("write-tree") != tree:
        raise SystemExit("Release index changed")
    if parent and read("rev-parse", parent + "^{tree}") == tree:
        print("Reviewed tree already on main")
        return
    parents = ["-p", parent] if parent else []
    commit = read("commit-tree", tree, *parents, "-m", version + ": see CHANGELOG.md")
    subprocess.run(git + ["push", "--no-follow-tags", repo, commit + ":refs/heads/main"],
                   check=True, timeout=300)
    read("update-ref", "refs/heads/main", commit, parent or "0" * len(commit))


def bundled_modules(approved):
    """Runpy and the API loader need explicit imports. Only approved app sources qualify."""
    modules = set()
    for path in approved:
        if path.parts[0] != "app" or path.suffix != ".py":
            continue
        parts = path.with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        modules.add(".".join(parts))
    return modules


def verify_bundle_modules(pure, approved, root=ROOT):
    """Also check implicit PyInstaller imports before creating the Python archive."""
    allowed = bundled_modules(approved)
    included = set()
    for name, source, _ in pure:
        path = Path(source).resolve()
        if name == "app" or name.startswith("app."):
            if name not in allowed or not path.is_relative_to(root) or path.relative_to(root) not in approved:
                raise SystemExit(f"Unapproved application module: {name}")
            included.add(name)
        elif path.is_relative_to(root) and not path.is_relative_to(root / ".venv"):
            # A build environment can be nested under the workspace.
            if "site-packages" not in path.parts and path.relative_to(root) not in approved:
                raise SystemExit(f"Unapproved local Python module: {name}")
    if allowed - included:
        raise SystemExit("Missing application modules: " + ", ".join(sorted(allowed - included)))


def mirror(target: Path, root: Path = ROOT) -> list[Path]:
    """Makes `target` (except its .git) contain exactly the public files. -> list of published files."""
    root, target = Path(root).resolve(), check_target(target)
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
    if sys.argv[1:] == ["--check-target"]:
        check_target(ROOT / "Portable_Release")
        return 0
    if len(sys.argv) == 4 and sys.argv[1] == "--push-index":
        push_index(*sys.argv[2:])
        return 0
    if sys.argv[1:] == ["--verify-index"]:
        verify_index()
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
