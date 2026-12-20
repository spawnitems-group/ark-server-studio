#!/usr/bin/env python3
"""fake_steamcmd.py – SteamCMD stand-in for simulation mode (ARCHITECTURE.md §2).

Usage (as the manager runs it):
    <python> fake_steamcmd.py [-simstate=<dir>] +force_install_dir <dir> +login anonymous +app_update 2430930
                              [-beta <branch>] [validate] +quit
    <python> fake_steamcmd.py [-simstate=<dir>] +login anonymous +app_info_update 1 +app_info_print 2430930 +quit

Behaviour
  * first run (no marker in the sim state dir): prints SteamCMD's self-update lines ("[ 45%] Downloading update…")
  * app_update: realistic progress ("Update state (0x61) downloading, progress: 45.12 (5135000000 / 11380000000)"),
    then creates ShooterGame/Binaries/Win64/ArkAscendedServer.exe (placeholder) and
    steamapps/appmanifest_2430930.acf with the "latest" buildid, and prints "Success! App '2430930' fully installed."
    (or "… already up to date." when nothing changed and no validate)
  * app_info_print: VDF block with depots/branches/public/buildid = latest

Sim state dir files (all optional; the manager uses <data>/sim_steam):
    latest_buildid   the build Steam "publishes" (default 27369476) – write a new value to simulate patch day
    fail_next        one-shot failure: "0x202" / "0x602" / … → "Error! App '2430930' state is 0x… after update job."
                     "stale" → reports success but leaves the old build (silent SteamCMD non-update)
    selfupdated      marker written after the first run
Environment: FAKE_STEAMCMD_SECONDS (duration of a full download, default 6)
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

if __name__ == "__main__" and not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import sim_guard  # noqa: E402

APPID = "2430930"
DEFAULT_BUILD = "27369476"
TOTAL = 11_380_000_000


def out(line: str, end: str = "\n") -> None:
    if sys.stdout is not None:
        sys.stdout.write(line + end)
        sys.stdout.flush()


def read(p: Path, default: str = "") -> str:
    try:
        return p.read_text(encoding="utf-8").strip() or default
    except OSError:
        return default


def manifest_text(buildid: str, installdir: str) -> str:
    now = int(time.time())
    return ('"AppState"\n{\n'
            f'\t"appid"\t\t"{APPID}"\n\t"Universe"\t\t"1"\n'
            '\t"name"\t\t"ARK: Survival Ascended Dedicated Server"\n'
            '\t"StateFlags"\t\t"4"\n'
            f'\t"installdir"\t\t"{installdir}"\n'
            f'\t"LastUpdated"\t\t"{now}"\n'
            f'\t"SizeOnDisk"\t\t"{TOTAL}"\n'
            f'\t"buildid"\t\t"{buildid}"\n'
            '\t"BytesToDownload"\t\t"0"\n\t"BytesDownloaded"\t\t"0"\n'
            '\t"UserConfig"\n\t{\n\t}\n\t"MountedConfig"\n\t{\n\t}\n}\n')


def installed_build(install_dir: Path):
    p = install_dir / "steamapps" / f"appmanifest_{APPID}.acf"
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            parts = [x.strip('"') for x in line.split()]
            if len(parts) == 2 and parts[0].lower() == "buildid":
                return parts[1]
    except OSError:
        return None
    return None


def app_update(install_dir: Path, state: Path, validate: bool) -> int:
    sim_guard.check_install(install_dir, True, claim=True)
    latest = read(state / "latest_buildid", DEFAULT_BUILD)
    fail = read(state / "fail_next")
    if fail:
        try:
            (state / "fail_next").unlink()
        except OSError:
            pass
    secs = float(os.environ.get("FAKE_STEAMCMD_SECONDS", "6"))
    exe = install_dir / "ShooterGame" / "Binaries" / "Win64" / "ArkAscendedServer.exe"
    cur = installed_build(install_dir)
    out(" Update state (0x3) reconfiguring, progress: 0.00 (0 / 0)")
    if cur == latest and exe.exists() and not validate and not fail:
        time.sleep(min(0.5, secs / 10))
        out(f"Success! App '{APPID}' already up to date.")
        return 0
    if fail == "stale":
        time.sleep(min(0.5, secs / 10))
        out(f"Success! App '{APPID}' fully installed.")        # but nothing changed (SteamCMD lied)
        return 0
    total = TOTAL if cur is None or validate else TOTAL // 9
    steps = 12
    for i in range(3):
        out(f" Update state (0x11) preallocating, progress: {i * 40:.2f} ({i * total // 3} / {total})")
        time.sleep(secs * 0.05 / 3)
    for i in range(steps + 1):
        done = total * i // steps
        out(f" Update state (0x61) downloading, progress: {done * 100 / total:.2f} ({done} / {total})")
        if fail and fail.startswith("0x") and i == steps // 2:
            out(f"Error! App '{APPID}' state is {fail} after update job.")
            return 8
        time.sleep(secs * 0.8 / steps)
    if validate:
        for i in range(4):
            out(f" Update state (0x5) verifying install, progress: {i * 33.3:.2f} ({i * TOTAL // 3} / {TOTAL})")
            time.sleep(secs * 0.1 / 4)
    out(f" Update state (0x101) committing, progress: 100.00 ({total} / {total})")
    sim_guard.check_install(install_dir, True)
    exe.parent.mkdir(parents=True, exist_ok=True)
    if not exe.exists():
        with exe.open("xb") as stream:
            stream.write(sim_guard.FAKE_EXE)
    (install_dir / "ShooterGame" / "Content").mkdir(parents=True, exist_ok=True)
    sa = install_dir / "steamapps"
    sa.mkdir(parents=True, exist_ok=True)
    tmp = sa / f"appmanifest_{APPID}.acf.tmp"
    tmp.write_text(manifest_text(latest, install_dir.name), encoding="utf-8")
    os.replace(tmp, sa / f"appmanifest_{APPID}.acf")
    time.sleep(secs * 0.05)
    out(f"Success! App '{APPID}' fully installed.")
    return 0


def app_info_print(state: Path) -> int:
    latest = read(state / "latest_buildid", DEFAULT_BUILD)
    now = int(time.time())
    out(f'"{APPID}"\n{{\n\t"common"\n\t{{\n\t\t"name"\t\t"ARK: Survival Ascended Dedicated Server"\n\t}}\n'
        f'\t"depots"\n\t{{\n\t\t"branches"\n\t\t{{\n\t\t\t"public"\n\t\t\t{{\n'
        f'\t\t\t\t"buildid"\t\t"{latest}"\n\t\t\t\t"timeupdated"\t\t"{now}"\n\t\t\t}}\n\t\t}}\n\t}}\n}}')
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    state = Path(os.environ.get("FAKE_STEAMCMD_STATE", ".")).resolve()
    rest = []
    for a in argv:
        if a.startswith("-simstate="):
            state = Path(a.split("=", 1)[1]).resolve()
        else:
            rest.append(a)
    sim_guard.check_steam(state)
    for i, arg in enumerate(rest[:-1]):
        if arg == "+force_install_dir":
            sim_guard.check_install(Path(rest[i + 1]).absolute(), True)
    state.mkdir(parents=True, exist_ok=True)
    out("Redirecting stderr to 'logs\\stderr.txt'")
    if not (state / "selfupdated").exists():
        out("[  0%] Checking for available updates...")
        for pct in (5, 25, 45, 70, 95):
            out(f"[{pct:3d}%] Downloading update (fake, {pct * 400} of 40,000 KB)...")
            time.sleep(0.05)
        out("[----] Download complete.")
        out("[----] Extracting package...")
        out("[----] Installing update...")
        out("[----] Verifying installation...")
        (state / "selfupdated").write_text("1", encoding="utf-8")
    out("Steam Console Client (c) Valve Corporation - version 1765915000 (fake)")
    out("-- type 'quit' to exit --")
    out("Loading Steam API...OK")
    install_dir = None
    i, rc = 0, 0
    while i < len(rest):
        a = rest[i]
        if a == "+force_install_dir" and i + 1 < len(rest):
            install_dir = Path(rest[i + 1])
            i += 2
            continue
        if a == "+login":
            out("Connecting anonymously to Steam Public...OK")
            out("Waiting for client config...OK")
            out("Waiting for user info...OK")
            i += 2
            continue
        if a == "+app_update" and i + 1 < len(rest):
            validate = "validate" in rest[i + 2:i + 5]
            if install_dir is None:
                out("ERROR! Failed to install app '2430930' (Missing configuration)")
                return 8
            rc = app_update(install_dir.absolute(), state, validate)
            if rc:
                return rc
            i += 2
            continue
        if a == "+app_info_print":
            rc = app_info_print(state)
            i += 2
            continue
        if a == "+quit":
            break
        i += 1
    out("Unloading Steam API...OK")
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except sim_guard.ModeError:
        sys.exit(8)
