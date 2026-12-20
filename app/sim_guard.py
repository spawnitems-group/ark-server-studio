"""Keep the simulator out of real Studio profiles and ASA installations.

Only the two helpers and the main application import this module. Keep it
stdlib-only so the checks also run in a frozen --run-tool process.
"""
from __future__ import annotations

import json
import stat
from pathlib import Path

# Existing 2.1 installations have this exact placeholder, before markers existed.
FAKE_EXE = b"MZ fake ArkAscendedServer.exe placeholder (simulation)\n"
EXE = Path("ShooterGame/Binaries/Win64/ArkAscendedServer.exe")
MANIFEST = Path("steamapps/appmanifest_2430930.acf")
PROFILE = ".studio-simulation"
INSTALL = ".studio-sim-install"
_MARK = b"ARK Server Studio simulation only\n"
_WRONG = ("Simulation und echte Server brauchen getrennte Ordner. "
          "Wähle einen leeren Ordner oder ein passendes Profil.\n"
          "Simulation and live servers need separate folders. Choose an empty folder or a matching profile.")


class ModeError(RuntimeError):
    def __init__(self):
        super().__init__(_WRONG)


def _matches(path, content):
    try:
        # Never read an actual game binary.
        if path.stat().st_size != len(content):
            return False
        with path.open("rb") as stream:
            return stream.read(len(content) + 1) == content
    except OSError:
        return False


def plain(root: Path, *destinations: Path) -> None:
    """Check all segments of simulator write destinations, including junctions."""
    seen = set()
    for path in (root, *destinations):
        if not path.is_relative_to(root) or ".." in path.parts:
            raise ModeError()
        current = root
        for part in ("", *path.relative_to(root).parts):
            current = current / part
            if current in seen:
                continue
            seen.add(current)
            try:
                entry = current.lstat()
            except FileNotFoundError:
                break
            except OSError as exc:
                raise ModeError() from exc
            if (stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & 0x400
                    or (stat.S_ISREG(entry.st_mode) and entry.st_nlink > 1)):
                raise ModeError()


def _mark(path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(_MARK)
    except FileExistsError:
        if not _matches(path, _MARK):
            raise ModeError() from None
    except OSError as exc:
        raise ModeError() from exc


def simulated_install(root):
    return _matches(root / EXE, FAKE_EXE) or _matches(root / INSTALL, _MARK)


def _game_subfolder(path):
    """A fresh, empty directory inside another server's Saved tree is not a blank install."""
    for folder in (path, *path.parents):
        if folder.name.casefold() == "shootergame" and (folder / "Saved").is_dir():
            return True
        if folder.name.casefold() == "steamapps" and (folder / MANIFEST.name).exists():
            return True
    return False


def check_install(root: Path, sim: bool, *, claim=False):
    """Only take ownership of an empty directory or a recognised simulation."""
    if not sim:
        if simulated_install(root) or _matches(root / PROFILE, _MARK):
            raise ModeError()
        return
    if not root.is_absolute() or root == Path(root.anchor) or _game_subfolder(root):
        raise ModeError()
    saved = root / "ShooterGame/Saved"
    ini = saved / "Config/WindowsServer"
    plain(root, root / INSTALL, root / EXE, root / MANIFEST, ini / "GameUserSettings.ini", ini / "Game.ini",
          saved / "Logs", saved / "SavedArks", root / "steamapps/appmanifest_2430930.acf.tmp")
    try:
        exe = root / EXE
        if exe.exists():
            if not _matches(exe, FAKE_EXE):
                raise ModeError()
        elif (root / MANIFEST).exists() or (
                not _matches(root / INSTALL, _MARK) and root.exists() and any(root.iterdir())):
            raise ModeError()
        if claim and not _matches(root / INSTALL, _MARK):
            _mark(root / INSTALL)
    except OSError as exc:
        raise ModeError() from exc


def check_steam(root: Path):
    plain(root, root / "selfupdated")
    if (not root.is_absolute() or root == Path(root.anchor) or _game_subfolder(root)
            or (root / "steamcmd.exe").exists() or (root / "steam.exe").exists()
            or (root / MANIFEST).exists() or (root / EXE).exists()):
        raise ModeError()


def check_config(cfg, sim):
    for install in cfg.get("installs") or []:
        if isinstance(install, dict) and isinstance(install.get("path"), str) and install["path"].strip():
            check_install(Path(install["path"]), sim)
        elif sim:
            raise ModeError()
    if sim:
        app = cfg.get("app") or {}
        if not isinstance(app, dict):
            raise ModeError()
        steam = app.get("steamcmd_dir")
        if steam and not isinstance(steam, str):
            raise ModeError()
        if steam:
            check_steam(Path(steam))


def check_profile(folder: Path, sim: bool, *, claim=False):
    """Before any Studio write, recognise live vs. simulated profiles, including 2.1."""
    marker = folder / PROFILE
    known = _matches(marker, _MARK)
    if not sim and (known or simulated_install(folder)):
        raise ModeError()
    if sim:
        plain(folder, marker, folder / "config.json", folder / "config.json.bak", folder / "state",
              folder / "logs", folder / "backups", folder / "sim_servers", folder / "sim_steam")
        if (folder == Path(folder.anchor) or _game_subfolder(folder) or (folder / "fleet.dat").exists()
                or any((folder / f).exists() for f in (EXE, MANIFEST, "GameUserSettings.ini", "steamcmd.exe",
                                                        "ShooterGame/Saved", INSTALL))
                or marker.exists() and not known):
            raise ModeError()
    # Read the same primary/fallback order as ConfigStore, but do not repair,
    # import or rename anything before the profile mode has been established.
    for name in ("config.json", "config.json.bak"):
        path = folder / name
        try:
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            if sim and not known:
                raise ModeError() from None
            continue
        if not isinstance(cfg, dict) or cfg.get("schema") != 2 or not isinstance(cfg.get("installs"), list):
            if sim:
                raise ModeError()
            break
        check_config(cfg, sim)
        if sim and not known:
            roots = [Path(i["path"]) for i in cfg["installs"] if isinstance(i, dict) and i.get("path")]
            # Empty 2.1 default profiles predate their first fake install.
            if not (any(simulated_install(p) for p in roots)
                    or (not roots and folder.name.lower() in (".simdata", "simdata"))
                    or (folder / "sim_steam/selfupdated").is_file()
                    or roots and all(p.is_relative_to(folder / "sim_servers") for p in roots)):
                raise ModeError()
        break
    if sim and claim and not known:
        _mark(marker)

