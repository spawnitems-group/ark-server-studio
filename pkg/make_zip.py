"""Build the portable ZIP and attest to every shipped file before any upload."""
import hashlib
import json
import os
import re
import stat
import tempfile
import zipfile
import zlib
from pathlib import Path

if __package__:
    from .appinfo import ROOT, read_app_info
else:
    from appinfo import ROOT, read_app_info

DOCS = {"README.md": "README.md", "CHANGELOG.md": "CHANGELOG.md", "LICENSE.txt": "LICENSE"}
SHORTCUT = "CREATE_DESKTOP_SHORTCUT.bat"
INVENTORY = "build/studio-runtime.json"
SIM_TOOLS = {"tools/fake_asa.py", "tools/fake_steamcmd.py"}


def digest(path):
    if path.is_symlink() or path.is_junction() or path.resolve() != path.absolute() or not path.is_file():
        raise ValueError(f"Missing file or unexpected link: {path.name}")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sources(root):
    manifest = root / "tools/public-files.txt"
    approved = set(manifest.read_text("utf8").splitlines())
    if not approved or any(not name or "\\" in name or ":" in name or Path(name).is_absolute()
                           or ".." in Path(name).parts for name in approved):
        raise ValueError("Invalid public file list.")
    # Bind the release to the reviewed sources, including both simulator tools.
    return {name: digest(root / name) for name in sorted(approved | {"tools/public-files.txt"})}


def _entry(path):
    return [path.stat().st_size, digest(path)]


def _files(root, dist, *, collecting=False):
    internal = dist / "_internal"
    if any(not p.is_dir() or p.is_symlink() or p.is_junction() for p in (dist, internal)):
        raise ValueError("Missing or linked build directory.")
    exe = dist.name + ".exe"
    files = {exe: _entry(dist / exe), SHORTCUT: _entry(root / SHORTCUT)}
    for dest, name in DOCS.items():
        files[dest] = _entry(root / name if collecting else dist / dest)
    for item in internal.rglob("*"):
        if item.is_symlink() or item.is_junction():
            raise ValueError(f"Unexpected link in runtime: {item.name}")
        if item.is_file():
            files[item.relative_to(dist).as_posix()] = _entry(item)
    return files


def _write(root, inventory):
    destination = root / INVENTORY
    destination.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        pending = Path(tmp) / destination.name
        pending.write_text(json.dumps(inventory, sort_keys=True), encoding="utf-8")
        os.replace(pending, destination)


def record_build(root, dist, sources):
    """Called by the spec immediately after COLLECT, before build.bat copies docs."""
    if sources != _sources(root):
        raise ValueError("Source changed during build.")
    files = _files(root, dist, collecting=True)
    _validate_files(root, files, sources)
    _write(root, {"files": files, "sources": sources})


def _validate_files(root, files, sources):
    info = read_app_info(root)
    if not info["RELEASE_ZIP"].endswith("-v" + info["VERSION"] + "-windows.zip"):
        raise ValueError("Build version differs from the application version.")
    expected = {info["EXE_NAME"] + ".exe", SHORTCUT, *DOCS}
    if not isinstance(files, dict) or {n for n in files if not n.startswith("_internal/")} != expected:
        raise ValueError("Incomplete or unexpected top-level release files.")
    required = expected | {"_internal/" + path for path in SIM_TOOLS | {"web/index.html"}}
    if not required.issubset(files) or not any(re.fullmatch(r"_internal/python3\d+t?\.dll", n, re.I) for n in files):
        raise ValueError("Incomplete runtime.")
    for name, entry in files.items():
        if (not isinstance(entry, list) or len(entry) != 2 or type(entry[0]) is not int
                or entry[0] < 0 or (name in required and not entry[0]) or not isinstance(entry[1], str)
                or not re.fullmatch(r"[a-f0-9]{64}", entry[1])
                or any(part in {"", ".", ".."} for part in name.split("/")) or ":" in name or "\\" in name):
            raise ValueError("Invalid build inventory entry.")
        relative = name.removeprefix("_internal/")
        if relative.startswith(("web/", "data/", "assets/", "tools/")) and relative not in sources:
            raise ValueError(f"Unapproved release file: {relative}")
    for name, fingerprint in sources.items():
        if (name.startswith(("web/", "assets/", "data/")) and not name.endswith(".md")
                or name in SIM_TOOLS):
            if files.get("_internal/" + name, [None, None])[1] != fingerprint:
                raise ValueError(f"Missing or different bundled resource: {name}")
    for dest, name in {**DOCS, SHORTCUT: SHORTCUT}.items():
        if files[dest][1] != sources.get(name):
            raise ValueError(f"Unapproved top-level release file: {name}")


def _read(root):
    inventory = json.loads((root / INVENTORY).read_text("utf8"))
    if not isinstance(inventory, dict) or inventory.get("sources") != _sources(root):
        raise ValueError("Missing or stale build inventory. Rebuild before publishing.")
    _validate_files(root, inventory.get("files"), inventory["sources"])
    return inventory


def _verify(root, archive, sums, inventory):
    files = inventory["files"]
    info = read_app_info(root)
    exe = info["EXE_NAME"] + ".exe"
    if archive.name != Path(info["RELEASE_ZIP"]).name or sums.name != "SHA256SUMS.txt":
        raise ValueError("Unexpected archive or checksum filename.")
    if sums.stat().st_size > 2048:
        raise ValueError("Unexpected checksum file size.")
    hashes = (digest(archive), digest(sums))
    if sums.read_text(encoding="ascii").splitlines() != [
            f"{files[exe][1]}  {exe}", f"{hashes[0]}  {archive.name}"]:
        raise ValueError("Incorrect or incomplete checksums.")
    with zipfile.ZipFile(archive) as z:
        if len(z.infolist()) != len(files) or set(z.namelist()) != files.keys():
            raise ValueError("Missing, additional or duplicate archive entries.")
        for item in z.infolist():
            size, fingerprint = files[item.filename]
            if (item.file_size != size or item.orig_filename != item.filename or item.flag_bits & 1
                    or stat.S_ISLNK(item.external_attr >> 16)):
                raise ValueError("Unexpected archive metadata.")
            with z.open(item) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != fingerprint:
                    raise ValueError(f"Unexpected archive bytes: {item.filename}")
    return hashes


def verify_candidate(zip_path, sums_path):
    """Fail closed on stale sources, replacement ZIPs and incomplete release data."""
    try:
        inventory = _read(ROOT)
        hashes = _verify(ROOT, Path(zip_path), Path(sums_path), inventory)
        if list(hashes) != inventory.get("approved"):
            raise ValueError("Not the archive produced by this build.")
        return hashes
    except (OSError, KeyError, TypeError, IndexError, RuntimeError, zipfile.BadZipFile,
            zlib.error, EOFError, SyntaxError, zipfile.LargeZipFile) as exc:
        raise ValueError("Cannot verify release files. Rebuild before publishing.") from exc


def package(root=ROOT):
    info = read_app_info(root)
    dist = root / "dist" / info["EXE_NAME"]
    target = root / info["RELEASE_ZIP"]
    inventory = _read(root)
    if _files(root, dist) != inventory["files"]:
        raise ValueError("Build output changed. Rebuild before publishing.")
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        archive = Path(tmp) / target.name
        sums = Path(tmp) / "SHA256SUMS.txt"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name in sorted(inventory["files"]):
                z.write((root if name == SHORTCUT else dist) / name, name)
        sums.write_text("".join(f"{digest(f)}  {f.name}\n" for f in (dist / (dist.name + ".exe"), archive)),
                        encoding="ascii")
        inventory["approved"] = _verify(root, archive, sums, inventory)
        if inventory["sources"] != _sources(root):
            raise ValueError("Source changed while packaging.")
        os.replace(archive, target)
        os.replace(sums, target.parent / sums.name)
        _write(root, inventory)
    print(target)


if __name__ == "__main__":
    package()
