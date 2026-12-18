"""Build and validate the portable archive using only the Python standard library."""
import hashlib
import os
import tempfile
import zipfile
from pathlib import Path

from appinfo import ROOT, read_app_info


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def package(root=ROOT):
    info = read_app_info(root)
    dist = root / 'dist' / info['EXE_NAME']
    exe = dist / (info['EXE_NAME'] + '.exe')
    target = root / info['RELEASE_ZIP']
    shortcut = root / 'CREATE_DESKTOP_SHORTCUT.bat'
    if not exe.is_file() or not (dist / '_internal/web/index.html').is_file():
        raise SystemExit('Missing EXE or web assets. Run pkg/build.bat first.')
    manifest = root / "tools/public-files.txt"
    if root == ROOT and (root / "tools").exists():
        approved = set(manifest.read_text(encoding="utf-8").splitlines())
        for folder in ("web", "data", "assets", "tools"):
            for item in (dist / "_internal" / folder).rglob("*"):
                if item.is_file() and item.relative_to(dist / "_internal").as_posix() not in approved:
                    raise ValueError(f"Unapproved release file: {item.name}")
    stamp = exe.stat().st_mtime_ns
    for folder in ('app', 'web', 'data', 'assets'):
        for src in (root / folder).rglob('*'):
            if src.is_file() and src.suffix != '.pyc' and src.stat().st_mtime_ns > stamp:
                raise SystemExit(f'Source newer than EXE: {src}. Rebuild first.')
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        archive = Path(tmp) / target.name
        sums = Path(tmp) / 'SHA256SUMS.txt'
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            for f in sorted(dist.rglob('*')):
                rel = f.relative_to(dist)
                if f.is_symlink() or f.is_junction():
                    raise ValueError(f'Unexpected link in build: {rel}')
                if f.is_file() and (rel.parts[0] == '_internal' or rel.as_posix() in
                                    (exe.name, 'README.md', 'CHANGELOG.md', 'LICENSE.txt')):
                    z.write(f, rel.as_posix())
            z.write(shortcut, shortcut.name)
        with zipfile.ZipFile(archive) as z:
            if z.testzip() is not None:
                raise ValueError('ZIP integrity check failed')
        sums.write_text(''.join(f'{digest(f)}  {f.name}\n' for f in (exe, archive)), encoding='ascii')
        os.replace(archive, target)
        os.replace(sums, target.parent / sums.name)
    print(target)


if __name__ == '__main__':
    package()
