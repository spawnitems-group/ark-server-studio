"""Check explicit ASA IPv4 bindings without changing network settings."""
import ipaddress
import os
import re
import subprocess

from .instance import split_windows_cmdline


def active_addresses():
    if os.name != "nt":
        return None
    # Binding a socket alone can succeed on a disconnected Windows adapter.
    script = """
    $ErrorActionPreference='Stop'
    $up = @(Get-NetIPInterface -AddressFamily IPv4 -ConnectionState Connected |
        Select-Object -ExpandProperty InterfaceIndex)
    Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
        $_.InterfaceIndex -in $up -and $_.AddressState -eq 'Preferred'
    } | Select-Object -ExpandProperty IPAddress
    """
    try:
        exe = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        out = subprocess.check_output([exe, "-NoProfile", "-NonInteractive", "-Command", script],
                                      timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
                                      stderr=subprocess.DEVNULL)
        return {str(ipaddress.IPv4Address(x)) for x in out.decode("ascii").split()} or None
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        return None


def inspect_binding(extra):
    """Return status, display address and optionally a lossless repair."""
    args = split_windows_cmdline(extra)
    opts = [a for a in args if a.partition("=")[0].lower() == "-multihome"]
    if not opts:
        return "auto", "", None
    if len(opts) != 1:
        return "duplicate", "", None
    value = opts[0].partition("=")[2]
    try:
        ip = ipaddress.IPv4Address(value)
        if ip.is_multicast or ip.is_reserved or (value.startswith("0.") and not ip.is_unspecified):
            raise ValueError
    except ValueError:
        return "invalid", "", None
    if ip.is_unspecified:
        return "auto", "", None
    if ip.is_loopback or ip.is_link_local:
        return "limited", value, None
    active = active_addresses()
    if active is None:
        return "unknown", value, None
    if value in active:
        return "ok", value, None
    pattern = r'(?i)(?<!\S)(?:"-multihome=[\d.]+"|-multihome=(?:"[\d.]+"|[\d.]+))(?!\S)'
    cleaned, count = re.subn(pattern, "", extra)
    cleaned = cleaned.strip()
    if count != 1 or split_windows_cmdline(cleaned) != [a for a in args if a != opts[0]]:
        cleaned = None
    return "stale", value, cleaned
