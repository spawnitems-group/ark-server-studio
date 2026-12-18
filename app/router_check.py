"""Read-only IPv4 game port diagnostics for FRITZ!Box IGD."""
import http.client
import ipaddress
import json
import os
import subprocess
from xml.etree import ElementTree as ET


def route():
    cmd = """
    $ErrorActionPreference='Stop'
    $i=Find-NetRoute -RemoteIPAddress 1.1.1.1
    [pscustomobject]@{hostip=($i | Where-Object IPAddress).IPAddress;
    gateway=($i | Where-Object NextHop).NextHop} | ConvertTo-Json -Compress
    """
    shell = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    data = json.loads(subprocess.check_output([shell, "-NoProfile", "-NonInteractive", "-Command", cmd],
                                             stderr=subprocess.DEVNULL, timeout=9,
                                             creationflags=subprocess.CREATE_NO_WINDOW))
    return str(ipaddress.IPv4Address(data["hostip"])), str(ipaddress.IPv4Address(data["gateway"]))


def query(gateway, action, params=""):
    urn = "urn:schemas-upnp-org:service:WANIPConnection:1"
    body = ('<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{urn}">{params}</u:{action}></s:Body></s:Envelope>')
    conn = http.client.HTTPConnection(gateway, 49000, timeout=2)
    try:
        conn.request("POST", "/igdupnp/control/WANIPConn1", body,
                     {"Content-Type": "text/xml", "SOAPAction": f'"{urn}#{action}"'})
        root = ET.fromstring(conn.getresponse().read(32768))
        return {e.tag.split("}")[-1]: (e.text or "").strip() for e in root.iter()}
    finally:
        conn.close()


def inspect_port(port, binding=None):
    info = {"port": int(port), "host": "?", "wan_empty": False}
    try:
        host, gateway = route()
        info["host"] = binding or host
        if not any(ipaddress.IPv4Address(gateway) in ipaddress.ip_network(n)
                   for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            return "unknown", info
        wan = query(gateway, "GetExternalIPAddress").get("NewExternalIPAddress")
        info["wan_empty"] = wan in ("", "0.0.0.0")
        result = query(gateway, "GetSpecificPortMappingEntry",
                       f"<NewRemoteHost/><NewExternalPort>{int(port)}</NewExternalPort><NewProtocol>UDP</NewProtocol>")
        if result.get("errorCode") == "714":
            return "missing", info
        if "NewInternalClient" in result:
            if (result["NewInternalClient"] != info["host"] or result.get("NewInternalPort") != str(port)
                    or result.get("NewEnabled") not in ("1", "true")):
                return "mismatch", info
            return ("no_wan" if info["wan_empty"] else "mapped"), info
    except (OSError, KeyError, ValueError, TypeError, ET.ParseError, http.client.HTTPException, subprocess.SubprocessError):
        pass
    return "unknown", info
