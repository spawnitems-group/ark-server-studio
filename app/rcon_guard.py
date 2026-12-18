"""Windows firewall guard for the configured ARK executable and RCON TCP port."""
import os
import re
import subprocess
from pathlib import PureWindowsPath

RANGES = "'0.0.0.1-126.255.255.255','128.0.0.0-255.255.255.254','::2-ffff:ffff:ffff:ffff:ffff:ffff:ffff:fffe'"


def guard(net, sid, port, repair=False):
    exe = net.server_exe(sid)
    if not exe or not re.fullmatch(r"[a-zA-Z0-9_-]+", sid) or not 1024 <= int(port) <= 65535:
        return "unknown"
    path = PureWindowsPath(exe)
    if (path.name.lower() != "arkascendedserver.exe" or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or not path.is_absolute() or any(x in exe for x in '"\r\n\x00*?[]') or not os.path.isfile(exe)):
        return "unknown"
    shell = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    name = f"SpawnItems-RCON-{int(port)}-{sid}"
    # A single quoted literal with doubled apostrophes. Reject PowerShell smart quotes.
    if any(c in exe for c in "‘’‚‛“”„‟"):
        return "unknown"
    prefix = ("$ErrorActionPreference='Stop'; $exe='" + exe.replace("'", "''") + "'; "
              f"$name='{name}'; $port={int(port)}; $ranges=@({RANGES}); ")
    check = prefix + """
    $profiles=@(Get-NetFirewallProfile -PolicyStore ActiveStore)
    if ($profiles.Count -ne 3 -or @($profiles | Where-Object Enabled -ne True).Count) { 'disabled'; exit }
    $r=Get-NetFirewallRule -Name $name -PolicyStore ActiveStore -ErrorAction SilentlyContinue
    if (!$r) { 'missing'; exit }
    $p=$r | Get-NetFirewallPortFilter
    $a=$r | Get-NetFirewallAddressFilter
    $app=$r | Get-NetFirewallApplicationFilter
    if ($r.Enabled -eq 'True' -and $r.PrimaryStatus -eq 'OK' -and $r.Profile -eq 'Any' -and
        $r.Direction -eq 'Inbound' -and $r.Action -eq 'Block' -and $p.Protocol -eq 'TCP' -and
        ($p.LocalPort -join ',') -eq "$port" -and $p.RemotePort -eq 'Any' -and $app.Program -eq $exe -and
        $a.LocalAddress -eq 'Any' -and !(Compare-Object $ranges $a.RemoteAddress)) { 'protected' }
    else { 'different' }
    """
    try:
        if repair:
            state = guard(net, sid, port)
            if state not in ("missing", "different"):
                return state
            script = prefix + (
                "$opts=@{Name=$name;Direction='Inbound';Action='Block';Enabled='True';Profile='Any';"
                "Protocol='TCP';LocalPort=$port;RemotePort='Any';Program=$exe;RemoteAddress=$ranges;LocalAddress='Any'}; "
                "if (Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue) {Set-NetFirewallRule @opts} "
                "else {New-NetFirewallRule @opts -DisplayName ('SpawnItems ARK RCON local only '+$port)}")
            if net._run_elevated(shell, '-NoProfile -NonInteractive -Command "' + script + '"') != 0:
                return "unknown"
        out = subprocess.check_output([shell, "-NoProfile", "-NonInteractive", "-Command", check],
                                      timeout=18, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        return out.decode("ascii").strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"
