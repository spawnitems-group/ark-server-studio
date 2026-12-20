"""One-click release of a SpawnItems tool (Windows): tests -> build -> source upload -> VirusTotal ->
GitLab release + GitHub mirror & release with download, checksums and VirusTotal link. Started by Release_OneClick.bat.

The same file is used by every SpawnItems tool; what differs (GitLab project, GitHub repo, build/publish scripts, ZIP name,
tests, version source) is in tools/release_project.json. Reuses the project's own Build_Windows.bat and Publish_GitLab.bat (never force-pushes).
Only the Python standard library is used.
Keys (GitLab token, VirusTotal API key, GitHub token) are shared by all tuners and stored ENCRYPTED for the Windows user
(DPAPI) in %APPDATA%\\SpawnItems\\Release\\keys.dat - outside every project folder, never in a repository. They are asked
once, or taken over once from GitLab_Token.txt / Virustotal_Token.txt / GitHub_Token.txt in the folder ABOVE the project
(those plain text files can be deleted afterwards). SWEETSPOT_GITLAB_TOKEN / SWEETSPOT_VT_KEY / SWEETSPOT_GITHUB_TOKEN
override the stored keys.

    python tools/release_oneclick.py                full release of the app version (GitLab + GitHub); the version
                                                    comes from release_project.json "version_file"/"version_regex"
                                                    (default: APP_VERSION in app_ui.py)
    python tools/release_oneclick.py --setup        enter / replace the keys and test them
    python tools/release_oneclick.py --dry-run      tests + checks only, nothing is built, pushed or uploaded
    python tools/release_oneclick.py --github-sync  mirror Portable_Release/ + current release assets to GitHub only
"""
import argparse
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GITLAB = os.environ.get("SWEETSPOT_GITLAB_URL", "https://gitlab.com")
VT = os.environ.get("SWEETSPOT_VT_URL", "https://www.virustotal.com")
GITHUB_API = os.environ.get("SWEETSPOT_GITHUB_API", "https://api.github.com")
GITHUB_UPLOAD = os.environ.get("SWEETSPOT_GITHUB_UPLOAD", "https://uploads.github.com")
GITHUB_WEB = os.environ.get("SWEETSPOT_GITHUB_WEB", "https://github.com")
_APPDATA = os.environ.get("APPDATA") or os.path.expanduser("~")
KEY_FILE = os.path.join(_APPDATA, "SpawnItems", "Release", "keys.dat")                 # shared by all tuners
OLD_KEY_FILE = os.path.join(_APPDATA, "SpawnItems", "SweetSpot-Release", "keys.dat")   # first v3.5.33 draft
TOKEN_FILES = {
    "gitlab": ("GitLab_Token.txt",),
    "virustotal": ("Virustotal_Token.txt", "VirusTotal_Token.txt"),
    "github": ("GitHub_Token.txt", "Github_Token.txt"),
}
DEFAULT_CONFIG = {                                     # RDNA 4 Sweet-Spot Tuner (GPU); other tuners: release_project.json
    "product": "RDNA 4 Sweet-Spot Tuner",
    "project": "spawnitems-group/sweetspot-tuner",
    "github_repo": "spawnitems-group/rdna4-sweetspot-tuner",
    "package": "sweetspot-tuner",
    "tests": [["{py}", "-m", "unittest", "discover", "-s", "tests"]],
    "build": ["Build_Windows.bat"],
    "build_output": "RX9070XT_SweetSpot_Tuner.exe",  # must be newer after the build (Build_Windows.bat always exits 0)
    "publish": ["Publish_GitLab.bat"],
    "zip": "release/SweetSpot-Tuner-{ver}-windows.zip",
    "sums": "release/SHA256SUMS.txt",
    "notes": "docs/release_notes/RELEASE_NOTES_{ver}.md",
    "reddit": "docs/reddit/posts/REDDIT_POST_{ver}.md",
    "vt_extra": [],
    "version_file": "app_ui.py",                       # where the version lives ...
    "version_regex": r'^APP_VERSION\s*=\s*"(v[\w.\-]+)"',   # ... group 1 = version
    "version_prefix": "",                              # e.g. "v" when the file holds "2.0.0"
}
VT_STOP_AT = 3          # this many engines flagging the ZIP -> no release (check it first); 1-2 = usual false positives


def say(msg=""):
    print(msg, flush=True)


# ------------------------------------------------------------------ keys (DPAPI on Windows)
def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = BLOB(len(data), buf), BLOB()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)):   # 0x1 = UI_FORBIDDEN
        raise OSError("Windows could not " + ("encrypt" if protect else "decrypt") + " the keys")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def save_keys(keys, path=None):
    path = path or KEY_FILE
    raw = json.dumps(keys).encode()
    blob = b"DPAPI" + _dpapi(raw, True) if os.name == "nt" else b"PLAIN" + base64.b64encode(raw)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(blob)


def load_keys(path=None):
    path = path or (KEY_FILE if os.path.exists(KEY_FILE) or not os.path.exists(OLD_KEY_FILE) else OLD_KEY_FILE)
    keys = {}
    if os.path.exists(path):
        with open(path, "rb") as f:
            blob = f.read()
        raw = _dpapi(blob[5:], False) if blob.startswith(b"DPAPI") else base64.b64decode(blob[5:])
        keys = json.loads(raw.decode())
    if os.environ.get("SWEETSPOT_GITLAB_TOKEN"):
        keys["gitlab"] = os.environ["SWEETSPOT_GITLAB_TOKEN"]
    if os.environ.get("SWEETSPOT_VT_KEY"):
        keys["virustotal"] = os.environ["SWEETSPOT_VT_KEY"]
    if os.environ.get("SWEETSPOT_GITHUB_TOKEN"):
        keys["github"] = os.environ["SWEETSPOT_GITHUB_TOKEN"]
    return keys


def token_files(root=None):
    """GitLab_Token.txt / Virustotal_Token.txt in the folder ABOVE the project -> {kind: path}.
    Files inside the project folder are ignored on purpose (they could end up in the repository)."""
    parent = os.path.dirname(os.path.abspath(root or ROOT))
    found = {}
    for kind, names in TOKEN_FILES.items():
        for n in names:
            if os.path.isfile(os.path.join(parent, n)):
                found[kind] = os.path.join(parent, n)
                break
    return found


def read_token_file(path):
    """First non-empty line, without BOM, quotes or spaces. The value is never printed."""
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            line = line.strip().strip('"').strip("'").strip()
            if line:
                return line
    return ""


def import_token_files(keys, root=None):
    """Fills missing keys from the .txt files. -> (keys, names of the files used)."""
    used = []
    for kind, path in token_files(root).items():
        if not keys.get(kind):
            value = read_token_file(path)
            if value:
                keys[kind] = value
                used.append(os.path.basename(path))
    return keys, used


# ------------------------------------------------------------------ HTTP
def http(method, url, headers=None, data=None, timeout=120):
    """-> (status, parsed JSON or text). Never raises for HTTP errors."""
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        with e:
            body, status = e.read(), e.code
    try:
        return status, json.loads(body.decode() or "null")
    except ValueError:
        return status, body.decode(errors="replace")


class GitLab:
    def __init__(self, token, base=None, project=None, package=None):
        self.base = (base or GITLAB).rstrip("/")
        self.pid = urllib.parse.quote(project or DEFAULT_CONFIG["project"], safe="")
        self.pkg = package or DEFAULT_CONFIG["package"]
        self.h = {"PRIVATE-TOKEN": token}

    def api(self, method, path, payload=None, raw=None, ctype=None):
        h = dict(self.h)
        data = raw
        if payload is not None:
            data, h["Content-Type"] = json.dumps(payload).encode(), "application/json"
        elif ctype:
            h["Content-Type"] = ctype
        return http(method, f"{self.base}/api/v4/projects/{self.pid}{path}", h, data, timeout=900)

    def check(self):
        st, js = self.api("GET", "")
        if st != 200:
            return f"GitLab token rejected (HTTP {st}): {js.get('message') if isinstance(js, dict) else js}"
        level = max(((js.get("permissions") or {}).get(k) or {}).get("access_level") or 0
                    for k in ("project_access", "group_access"))
        return None if level >= 30 else "the token's user has no Developer/Maintainer rights in the project (needed for releases)"

    def package_url(self, version, filename):
        return f"{self.base}/api/v4/projects/{self.pid}/packages/generic/{self.pkg}/{version.lstrip('v')}/{filename}"

    def upload_package(self, version, path):
        name = os.path.basename(path)
        st, js = self.api("PUT", f"/packages/generic/{self.pkg}/{version.lstrip('v')}/{name}",
                          raw=upload_bytes(self, path), ctype="application/octet-stream")
        if st not in (200, 201):
            raise RuntimeError(f"upload of {name} failed (HTTP {st}): {js}")
        return self.package_url(version, name)

    def release(self, tag, name, description, links, commit=None):
        payload = {"tag_name": tag, "ref": commit or "main", "name": name, "description": description,
                   "assets": {"links": links}}
        st, js = self.api("POST", "/releases", payload)
        if st in (200, 201):
            return js
        if st == 409 and commit:
            raise RuntimeError("GitLab release already exists. Verify it before retrying the mirror.")
        if st == 409:                                   # release exists (e.g. second run): update text + add links
            st, js = self.api("PUT", f"/releases/{urllib.parse.quote(tag, safe='')}", {"name": name, "description": description})
            if st != 200:
                raise RuntimeError(f"release update failed (HTTP {st}): {js}")
            for ln in links:
                self.api("POST", f"/releases/{urllib.parse.quote(tag, safe='')}/assets/links", ln)
            return js
        raise RuntimeError(f"release failed (HTTP {st}): {js}")


class GitHub:
    """Official GitHub mirror + release publisher (stdlib only). Uses fine-grained PAT (Contents: Read & Write)."""
    def __init__(self, token, repo, api_base=None, upload_base=None, web_base=None):
        self.token = token
        self.repo = repo.strip("/")
        self.api_base = (api_base or GITHUB_API).rstrip("/")
        self.upload_base = (upload_base or GITHUB_UPLOAD).rstrip("/")
        self.web_base = (web_base or GITHUB_WEB).rstrip("/")
        self.h = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "SpawnItems-ReleaseOneClick",
        }

    def api(self, method, path, payload=None):
        h = dict(self.h)
        data = None
        if payload is not None:
            data, h["Content-Type"] = json.dumps(payload).encode(), "application/json"
        return http(method, f"{self.api_base}/repos/{self.repo}{path}", h, data, timeout=300)

    def check(self):
        st, js = self.api("GET", "")
        if st != 200:
            msg = js.get("message") if isinstance(js, dict) else js
            return f"GitHub token rejected for {self.repo} (HTTP {st}): {msg}"
        perms = (js or {}).get("permissions") or {}
        if not (perms.get("push") or perms.get("admin")):
            return f"GitHub token has no push/Contents write access to {self.repo}"
        return None

    def download_url(self, tag, filename):
        return f"{self.web_base}/{self.repo}/releases/download/{urllib.parse.quote(tag, safe='')}/{urllib.parse.quote(filename, safe='')}"

    def push_mirror(self, portable_dir, version=None, commit=None):
        """Pushes Portable_Release/ (main + tags) to GitHub without force-pushing and without writing tokens to .git/config."""
        if not os.path.isdir(os.path.join(portable_dir, ".git")):
            raise RuntimeError(f"Portable_Release git repo missing at {portable_dir}")
        b64 = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        remote_url = f"{self.web_base}/{self.repo}.git"
        hdr_cfg = f"http.{self.web_base}/.extraheader=AUTHORIZATION: basic {b64}"
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="1",
                   GIT_CONFIG_KEY_0=hdr_cfg.split("=", 1)[0], GIT_CONFIG_VALUE_0=hdr_cfg.split("=", 1)[1])
        refs = [("main", ["HEAD:refs/heads/main"]), ("tags", ["--tags"])]
        if version:
            if not re.fullmatch(r"v\d+\.\d+\.\d+", version) or not re.fullmatch(r"[a-f0-9]{40}", commit or ""):
                raise ValueError("Invalid reviewed version or commit")
            refs = [(version, ["--atomic", "--no-follow-tags", f"{commit}:refs/heads/main",
                              f"{commit}:refs/tags/{version}"])]
        for ref_desc, ref_args in refs:
            say(f"   > git push GitHub ({self.repo}, {ref_desc}) ...")
            p = subprocess.run(
                ["git", "-C", portable_dir, "push", remote_url] + ref_args,
                capture_output=True, text=True, errors="replace", env=env, stdin=subprocess.DEVNULL, timeout=300,
            )
            if p.returncode != 0:
                err = (p.stderr or p.stdout or "").replace(self.token, "***").replace(b64, "***").strip()
                raise RuntimeError(f"GitHub git push ({ref_desc}) failed (exit {p.returncode}): {err}")

    def release(self, tag, name, body, prerelease=False):
        qtag = urllib.parse.quote(tag, safe="")
        st, js = self.api("GET", f"/releases/tags/{qtag}")
        if st == 200 and isinstance(js, dict) and js.get("id"):
            if getattr(self, "immutable", False):
                if js.get("draft") or js.get("prerelease") or js.get("tag_name") != tag:
                    raise RuntimeError("Unexpected GitHub release state")
                return js
            st2, js2 = self.api("PATCH", f"/releases/{js['id']}", {"name": name, "body": body, "prerelease": bool(prerelease)})
            if st2 != 200:
                raise RuntimeError(f"GitHub release update failed (HTTP {st2}): {js2}")
            # preserve existing assets list for deduplication on upload
            if "assets" not in js2 and "assets" in js:
                js2["assets"] = js["assets"]
            return js2
        payload = {"tag_name": tag, "target_commitish": "main", "name": name, "body": body,
                   "draft": False, "prerelease": bool(prerelease)}
        st, js = self.api("POST", "/releases", payload)
        if st not in (200, 201):
            raise RuntimeError(f"GitHub release creation failed (HTTP {st}): {js}")
        return js

    def upload_asset(self, rel_obj, path):
        name = os.path.basename(path)
        for existing in (rel_obj.get("assets") or []):
            if existing.get("name") == name and existing.get("id"):
                if getattr(self, "immutable", False):
                    if existing.get("state") != "uploaded" or existing.get("digest") != "sha256:" + sha256(path):
                        raise RuntimeError(f"Existing GitHub asset {name} has no matching digest")
                    return self.download_url(rel_obj["tag_name"], name)
                self.api("DELETE", f"/releases/assets/{existing['id']}")
        ctype = "application/zip" if name.lower().endswith(".zip") else (
            "text/plain; charset=utf-8" if name.lower().endswith(".txt") else "application/octet-stream"
        )
        h = dict(self.h, **{"Content-Type": ctype})
        url = f"{self.upload_base}/repos/{self.repo}/releases/{rel_obj['id']}/assets?name={urllib.parse.quote(name, safe='')}"
        st, js = http("POST", url, h, upload_bytes(self, path), timeout=900)
        if st not in (200, 201):
            raise RuntimeError(f"GitHub asset upload of {name} failed (HTTP {st}): {js}")
        return (js or {}).get("browser_download_url") or self.download_url(rel_obj.get("tag_name", ""), name)


class VirusTotal:
    def __init__(self, key, base=None):
        self.base = (base or VT).rstrip("/")
        self.h = {"x-apikey": key}

    def check(self):
        st, js = http("GET", f"{self.base}/api/v3/users/{urllib.parse.quote(self.h['x-apikey'])}", self.h)
        return None if st == 200 else f"VirusTotal key rejected (HTTP {st})"

    def upload(self, path):
        """-> analysis id. Files over 32 MB go through a one-time upload URL (VirusTotal API rule)."""
        url = f"{self.base}/api/v3/files"
        if os.path.getsize(path) > 32 * 1024 * 1024:
            st, js = http("GET", f"{self.base}/api/v3/files/upload_url", self.h)
            if st != 200:
                raise RuntimeError(f"VirusTotal upload URL failed (HTTP {st})")
            url = js["data"]
        bnd = uuid.uuid4().hex
        body = (f"--{bnd}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{os.path.basename(path)}\"\r\n"
                    f"Content-Type: application/zip\r\n\r\n").encode() + upload_bytes(self, path) + f"\r\n--{bnd}--\r\n".encode()
        st, js = http("POST", url, dict(self.h, **{"Content-Type": f"multipart/form-data; boundary={bnd}"}), body, timeout=900)
        if st != 200:
            raise RuntimeError(f"VirusTotal upload failed (HTTP {st}): {js}")
        return js["data"]["id"]

    def wait(self, analysis_id, max_s=900, every_s=20, sleep=None):
        """Polls the analysis (free API: 4 requests/minute) -> stats dict or None after max_s."""
        waited = 0
        while waited <= max_s:
            st, js = http("GET", f"{self.base}/api/v3/analyses/{analysis_id}", self.h)
            attr = (js or {}).get("data", {}).get("attributes", {}) if st == 200 else {}
            if attr.get("status") == "completed":
                return attr.get("stats") or {}
            (sleep or time.sleep)(every_s)
            waited += every_s
            say(f"   VirusTotal scan running ... {waited} s")
        return None

    @staticmethod
    def gui_link(sha256):
        return f"https://www.virustotal.com/gui/file/{sha256}"


# ------------------------------------------------------------------ release text
def app_version(root=None, cfg=None):
    """Version tag of the app, e.g. v2.0.0 (version_file / version_regex / version_prefix from release_project.json)."""
    root = root or ROOT
    cfg = cfg or load_config(root)
    with open(os.path.join(root, cfg.get("version_file") or DEFAULT_CONFIG["version_file"]), encoding="utf-8") as f:
        m = re.search(cfg.get("version_regex") or DEFAULT_CONFIG["version_regex"], f.read(), re.M)
    if not m:
        raise SystemExit(f"version not found in {cfg.get('version_file')} (version_regex in tools/release_project.json)")
    ver = m.group(1)
    prefix = cfg.get("version_prefix") or ""
    return ver if ver.startswith(prefix) else prefix + ver


def release_description(notes, download_url, zip_name, sums, vt_line):
    """Fills the placeholders of the release notes (the same the manual flow filled by hand). Notes without
    placeholders get a "Download & checksums" block at the end, so the release always has all three."""
    dl = f"[{zip_name}]({download_url})"
    text, missing = notes, []
    text, n = re.subn(r"`?<add download link>`?", lambda m: dl, text)
    if not n:
        missing.append(f"- **Download:** {dl}")
    text, n = re.subn(r"`?<add VirusTotal link>`?", lambda m: vt_line, text)
    if not n:
        missing.append(f"- **VirusTotal:** {vt_line}")
    # `<paste ...>` in backticks -> own code block; bare (already inside a ``` block) -> just the lines
    text, n1 = re.subn(r"`<paste release/SHA256SUMS[^>]*>`", lambda m: "\n```\n" + sums.strip() + "\n```", text)
    text, n2 = re.subn(r"<paste release/SHA256SUMS[^>]*>", lambda m: sums.strip(), text)
    if not (n1 or n2):
        missing.append("- **SHA-256:**\n\n```\n" + sums.strip() + "\n```")
    if missing:
        text = text.rstrip() + "\n\n### Download & checksums\n" + "\n".join(missing) + "\n"
    return text


def upload_bytes(service, path):
    with open(path, "rb") as f:
        data = f.read()
    approved = getattr(service, "approved", None)
    if approved is not None and hashlib.sha256(data).hexdigest() != approved.get(os.path.basename(path)):
        raise ValueError("File changed before upload")
    return data


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ steps
def load_config(root=None):
    cfg = dict(DEFAULT_CONFIG)
    path = os.path.join(root or ROOT, "tools", "release_project.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def fill(template, ver):
    """{ver} = APP_VERSION (v1.1.5-alpha), {notesver} = without -alpha/-beta (v1.1.5), {py} = this Python."""
    notesver = re.sub(r"-(alpha|beta)$", "", ver)
    return template.replace("{ver}", ver).replace("{notesver}", notesver).replace("{py}", sys.executable)


def run(cmd, env=None):
    say("   > " + " ".join(cmd))
    return subprocess.run(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL).returncode


def setup_keys():
    keys = load_keys()
    say("Keys are stored encrypted for your Windows user in:\n   " + KEY_FILE +
        "\n(outside every project folder, never uploaded; shared by all tuners)\n")
    t = getpass.getpass("GitLab token (glpat-..., input hidden, Enter = keep): ").strip()
    if t:
        keys["gitlab"] = t
    v = getpass.getpass("VirusTotal API key (input hidden, Enter = keep): ").strip()
    if v:
        keys["virustotal"] = v
    g = getpass.getpass("GitHub token (github_pat_..., optional, input hidden, Enter = keep): ").strip()
    if g:
        keys["github"] = g
    return keys


def check_keys(keys, cfg=None, github_only=False):
    cfg = cfg or DEFAULT_CONFIG
    ok = True
    if not github_only:
        if not keys.get("gitlab"):
            say("[X] No GitLab token - run Release_OneClick.bat --setup"); ok = False
        else:
            err = GitLab(keys["gitlab"], project=cfg["project"]).check()
            say(f"[{'X' if err else 'OK'}] GitLab token{': ' + err if err else ''}"); ok = ok and not err
        if not keys.get("virustotal"):
            say("[X] No VirusTotal key - run Release_OneClick.bat --setup"); ok = False
        else:
            err = VirusTotal(keys["virustotal"]).check()
            say(f"[{'X' if err else 'OK'}] VirusTotal key{': ' + err if err else ''}"); ok = ok and not err
    gh_repo = cfg.get("github_repo")
    if gh_repo:
        if keys.get("github"):
            err = GitHub(keys["github"], gh_repo).check()
            say(f"[{'X' if err else 'OK'}] GitHub token ({gh_repo}){': ' + err if err else ''}"); ok = ok and not err
        elif github_only:
            say("[X] No GitHub token - run Release_OneClick.bat --setup (or place GitHub_Token.txt above the project folder)"); ok = False
        else:
            say("[i] No GitHub token stored - GitHub mirror skipped (run Release_OneClick.bat --setup to enable).")
    elif github_only:
        say("[X] No github_repo configured in tools/release_project.json."); ok = False
    return ok


def get_keys(cfg, force_setup=False, github_only=False):
    """Stored keys -> missing ones from the .txt files -> asked. New keys are saved only after they worked.
    -> keys or None."""
    stored = load_keys()
    keys, used = import_token_files(dict(stored))
    changed = bool(used)
    if used:
        say(f"Taking over the keys from {' + '.join(used)} (folder above the project) ...")
    need = (not keys.get("github")) if github_only else not (keys.get("gitlab") and keys.get("virustotal"))
    if force_setup or need:
        keys = setup_keys()
        changed = True
    if changed:
        if not check_keys(keys, cfg, github_only=github_only):
            say("[X] Keys not saved - fix them and run again.")
            return None
        save_keys({k: v for k, v in keys.items() if k in ("gitlab", "virustotal", "github")})
        say("[OK] Keys saved encrypted in " + KEY_FILE)
    left = sorted(os.path.basename(p) for p in token_files().values())
    if left and os.path.exists(KEY_FILE):
        say(f"[!] The keys are stored encrypted now - you can delete {' and '.join(left)} (plain text).")
    return keys


def scan(vt, path):
    """VirusTotal: upload + wait -> (bad, total) or None if not finished / not possible."""
    try:
        stats = vt.wait(vt.upload(path))
    except Exception as e:
        say(f"[!] VirusTotal did not work for {os.path.basename(path)} ({e}) - the release gets the link by checksum.")
        return None
    if stats is None:
        say(f"[!] Scan of {os.path.basename(path)} not finished yet - the link shows the result when it is done.")
        return None
    bad = int(stats.get("malicious", 0)) + int(stats.get("suspicious", 0))
    total = sum(int(v) for k, v in stats.items() if k in ("malicious", "suspicious", "undetected", "harmless"))
    if total < 1:
        say("[!] No completed engine verdicts.")
        return None
    say(f"   {os.path.basename(path)}: {bad} of {total} engines flag it.")
    return bad, total


STUDIO = "spawnitems-group/arkserver-studio"


def studio_modules():
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    from pkg.make_zip import verify_candidate
    from tools.publish_files import source_digest
    return verify_candidate, source_digest


def reviewed_commit():
    return subprocess.check_output(
        ["git", "-C", os.path.join(ROOT, "Portable_Release"), "rev-parse", "--verify", "HEAD"],
        text=True, timeout=30).strip()


def verify_published(gl, cfg, ver, paths):
    """Only mirror the exact GitLab release, even on a manual retry."""
    commit = reviewed_commit()
    for endpoint in ("/releases/", "/repository/tags/"):
        status, data = gl.api("GET", endpoint + urllib.parse.quote(ver, safe=""))
        if status != 200 or (data.get("commit") or {}).get("id") != commit:
            raise RuntimeError("GitLab tag, release and local commit must match")
    base = f"{GITLAB}/{cfg['project']}/-/releases/{ver}/downloads/"
    approved = {}
    for path in paths:
        with urllib.request.urlopen(base + os.path.basename(path), timeout=120) as response:
            data = response.read(os.path.getsize(path) + 1)
            approved[os.path.basename(path)] = hashlib.sha256(data).hexdigest()
            if data != Path(path).read_bytes():
                raise RuntimeError("GitLab and local release files differ")
    gl.approved = approved
    return commit


def publish_github(gh, ver, product, notes, zip_path, sums_path, vt_line, commit=None):
    """Pushes Portable_Release/ to GitHub and creates/updates the GitHub Release with ZIP + SHA256SUMS assets."""
    portable = os.path.join(ROOT, "Portable_Release")
    if commit:
        gh.immutable = True
        gh.push_mirror(portable, ver, commit)
    else:
        gh.push_mirror(portable)
    zip_name = os.path.basename(zip_path)
    gh_dl = gh.download_url(ver, zip_name)
    sums = upload_bytes(gh, sums_path).decode("utf-8", errors="replace")
    gh_desc = release_description(notes, gh_dl, zip_name, sums, vt_line)
    prerelease = bool(re.search(r"-(alpha|beta|rc)\b", ver, re.I))
    rel = gh.release(ver, f"{product} {ver}", gh_desc, prerelease=prerelease)
    gh.upload_asset(rel, zip_path)
    gh.upload_asset(rel, sums_path)
    return f"{gh.web_base}/{gh.repo}/releases/tag/{urllib.parse.quote(ver, safe='')}"


def main(argv=None):
    cfg = load_config()
    product = cfg["product"]
    ap = argparse.ArgumentParser(description=f"One-click release of the {product}")
    ap.add_argument("--setup", action="store_true", help="enter / replace the GitLab, VirusTotal and GitHub keys, then test them")
    ap.add_argument("--dry-run", action="store_true", help="tests and checks only - nothing is built, pushed or uploaded")
    ap.add_argument("--skip-build", action="store_true", help="use the exes that are already built")
    ap.add_argument("--github-sync", action="store_true", help="mirror Portable_Release/ + current release assets to GitHub only")
    args = ap.parse_args(argv)
    studio = cfg["project"] == STUDIO
    if sum((args.setup, args.dry_run, args.github_sync, args.skip_build)) > 1:
        say("[X] Choose only one release mode.")
        return 1
    if studio and (args.skip_build or not cfg.get("require_scan") or not cfg.get("publish_after_scan")):
        say("[X] Studio requires a fresh build and a completed scan before publishing.")
        return 1

    ver = app_version(cfg=cfg)
    say("=" * 72 + f"\n {product} {ver} - one-click release\n" + "=" * 72)
    say("\n[1/7] Checking the keys ...")
    keys = get_keys(cfg, force_setup=args.setup, github_only=args.github_sync)
    if keys is None:
        return 1
    if args.setup:
        say("\nKeys saved and working. Next time just double-click Release_OneClick.bat.")
        return 0
    if cfg.get("require_github") and not keys.get("github"):
        say("[X] GitHub credentials required. Run --setup.")
        return 1
    if not check_keys(keys, cfg, github_only=args.github_sync):
        return 1

    notes_path = os.path.join(ROOT, fill(cfg["notes"], ver))
    zip_path = os.path.join(ROOT, fill(cfg["zip"], ver))
    sums_path = os.path.join(ROOT, fill(cfg["sums"], ver))

    if args.github_sync:
        gh = GitHub(keys["github"], cfg["github_repo"])
        portable = os.path.join(ROOT, "Portable_Release")
        say(f"\n[GitHub Sync] Pushing source + tags to {gh.web_base}/{gh.repo} ...")
        try:
            commit = None
            if studio:
                gl = GitLab(keys["gitlab"], project=cfg["project"], package=cfg["package"])
                commit = verify_published(gl, cfg, ver, (zip_path, sums_path))
                gh.approved = gl.approved
                raw = subprocess.check_output(["git", "-C", portable, "show", commit + ":" + fill(cfg["notes"], ver)])
                if raw.replace(b"\r\n", b"\n") != Path(notes_path).read_bytes().replace(b"\r\n", b"\n"):
                    raise RuntimeError("Release notes do not match the reviewed commit")
            if os.path.exists(zip_path) and os.path.exists(sums_path) and os.path.exists(notes_path):
                notes = raw.decode("utf-8") if studio else Path(notes_path).read_text(encoding="utf-8")
                checksum = gh.approved[os.path.basename(zip_path)] if studio else sha256(zip_path)
                vt_parts = [f"[VirusTotal scan]({VirusTotal.gui_link(checksum)})"]
                for x in cfg.get("vt_extra", []):
                    xp = os.path.join(ROOT, x)
                    if os.path.exists(xp):
                        vt_parts.append(f"[VirusTotal: {os.path.basename(xp)}]({VirusTotal.gui_link(sha256(xp))})")
                gh_page = publish_github(gh, ver, product, notes, zip_path, sums_path, " · ".join(vt_parts), commit)
                say("\n" + "=" * 72 + f"\n GITHUB DONE: {gh_page}\n" + "=" * 72)
            elif studio:
                raise RuntimeError("Incomplete local release")
            else:
                gh.push_mirror(portable)
                say(f"\n[OK] Source & tags mirrored to {gh.web_base}/{gh.repo} (no local ZIP/notes for {ver} found – skipped release assets).")
        except Exception as e:
            say(f"[X] GitHub sync failed: {e}")
            return 1
        return 0

    reddit_path = os.path.join(ROOT, fill(cfg["reddit"], ver)) if cfg.get("reddit") else None   # "" = no Reddit post
    if not os.path.exists(notes_path):
        say(f"[X] {os.path.relpath(notes_path, ROOT)} is missing - write the release notes first."); return 1
    if reddit_path and not os.path.exists(reddit_path):
        say(f"[!] {os.path.relpath(reddit_path, ROOT)} is missing (the release still works).")
    gl, vt = GitLab(keys["gitlab"], project=cfg["project"], package=cfg["package"]), VirusTotal(keys["virustotal"])
    st, _js = gl.api("GET", f"/releases/{urllib.parse.quote(ver, safe='')}")
    if st not in (200, 404):
        say(f"[X] Cannot verify release status (HTTP {st}).")
        return 1
    if st == 200:                                       # published versions stay as they are: new changes = new patch version
        say(f"[X] {ver} is already published on GitLab. Raise the version in {cfg.get('version_file')} (new patch version,")
        say("    with CHANGELOG + release notes) and run this again. Nothing was changed.")
        return 1

    def tests(step):
        say(f"\n[{step}/7] Tests ...")
        for cmd in cfg["tests"]:
            if run([fill(c, ver) for c in cmd]) != 0:
                say("[X] Tests failed - nothing was published."); return False
        return True

    def build(step):
        say(f"\n[{step}/7] Build ({cfg['build'][0]}) ...")
        started = time.time() - 2
        rc = run(["cmd", "/c"] + [fill(c, ver) for c in cfg["build"]])
        exe = os.path.join(ROOT, cfg["build_output"]) if cfg.get("build_output") else None
        if rc != 0 or (exe and (not os.path.exists(exe) or os.path.getmtime(exe) < started)):
            say("[X] Build failed (see above) - nothing was published."); return False
        return True

    if studio:
        verify_candidate, source_digest = studio_modules()
        reviewed = source_digest()
    do_build = not args.dry_run and not args.skip_build and bool(cfg.get("build"))
    if cfg.get("build_before_tests") and do_build:     # the tests also run the freshly built native exes
        if not (build(2) and tests(3)):
            return 1
    else:
        if not tests(2):
            return 1
        if args.dry_run:
            say("\nDry run finished: keys and tests OK. Nothing was built, pushed or uploaded."); return 0
        if do_build and not build(3):
            return 1

    # Studio builds its ZIP during the build step. Other projects may still
    # produce theirs as part of the publish script.
    after_scan = cfg.get("publish_after_scan", False)
    say("\n[4/7] Verifying release files ..." if after_scan else
        f"\n[4/7] Source upload + ZIP ({cfg['publish'][0]}, no force-push) ...")
    env = dict(os.environ, SWEETSPOT_AUTO="1", GIT_TERMINAL_PROMPT="0")
    if studio:
        env["ARKSTUDIO_APPROVED_SOURCE"] = reviewed
        auth = base64.b64encode(("oauth2:" + keys["gitlab"]).encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://gitlab.com/.extraheader",
                   GIT_CONFIG_VALUE_0="Authorization: Basic " + auth)
    def publish_source():
        if run(["cmd", "/c"] + [fill(c, ver) for c in cfg["publish"]], env=env) != 0:
            say(f"[X] {cfg['publish'][0]} stopped (see above) - no release was created.")
            return False
        return True

    if not after_scan and not publish_source():
        return 1
    zip_name, sums_name = os.path.basename(zip_path), os.path.basename(sums_path)
    if not (os.path.exists(zip_path) and os.path.exists(sums_path)):
        say(f"[X] {zip_name} or {sums_name} is missing - no release was created."); return 1

    def release_bytes():
        return sha256(zip_path), sha256(sums_path)

    approved = release_bytes()
    if studio and (reviewed != source_digest() or verify_candidate(zip_path, sums_path) != approved):
        say("[X] Release files or approved sources changed after testing.")
        return 1
    if studio:
        vt.approved = gl.approved = {zip_name: approved[0], sums_name: approved[1]}
        status, _ = gl.api("GET", "/repository/tags/" + urllib.parse.quote(ver, safe=""))
        if status != 404:
            say("[X] Unexpected GitLab tag or tag lookup error. Check before publishing.")
            return 1
    say("\n[5/7] VirusTotal scan (takes a few minutes) ...")
    parts = []
    for path in [zip_path] + [os.path.join(ROOT, x) for x in cfg.get("vt_extra", [])]:
        if not os.path.exists(path):
            if path == zip_path:
                say("[X] Release ZIP missing before scan.")
                return 1
            continue
        link = vt.gui_link(approved[0] if path == zip_path else sha256(path))
        res = scan(vt, path)
        name = "VirusTotal scan" if path == zip_path else f"VirusTotal: {os.path.basename(path)}"
        if res is None:
            if cfg.get("require_scan"):
                say("[X] Missing scan verdict. Retry after checking VirusTotal.")
                return 1
            parts.append(f"[{name}]({link})")
            continue
        bad, total = res
        if bad >= VT_STOP_AT:
            say(f"[X] {bad} detections - release stopped. Check {link} first "
                "(false positive? report it, e.g. https://forums.malwarebytes.com), then run this again.")
            webbrowser.open(link)
            return 1
        line = f"[{name}]({link}) – {bad} / {total} engines flag it"
        if bad:
            line += " (unsigned build, review the scan details before installing)"
            say("[!] Please report the detection as a false positive (exe + SHA-256), e.g. https://forums.malwarebytes.com")
        parts.append(line)
    vt_line = " · ".join(parts)

    if approved != release_bytes():
        say("[X] Release files changed during the scan.")
        return 1
    if after_scan:
        say("[6/7] Publishing reviewed source without force-push ...")
        env["ARKSTUDIO_APPROVED_ZIP"] = approved[0]
        if not publish_source():
            return 1
        if approved != release_bytes():
            say("[X] Release files changed after the scan.")
            return 1
    say("\n[6/7] GitLab release ...")
    if studio:
        status, _ = gl.api("GET", "/repository/tags/" + urllib.parse.quote(ver, safe=""))
        if status != 404:
            say("[X] Version tag changed before release.")
            return 1
    url_zip = gl.upload_package(ver, zip_path)
    url_sums = gl.upload_package(ver, sums_path)
    if studio:
        notes = subprocess.check_output(["git", "-C", os.path.join(ROOT, "Portable_Release"),
                                         "show", reviewed_commit() + ":" + fill(cfg["notes"], ver)]).decode("utf-8")
    else:
        notes = Path(notes_path).read_text(encoding="utf-8")
    sums = upload_bytes(gl, sums_path).decode("utf-8", errors="replace")
    desc = release_description(notes, url_zip, zip_name, sums, vt_line)
    links = [{"name": zip_name, "url": url_zip, "link_type": "package", "direct_asset_path": "/" + zip_name},
             {"name": sums_name, "url": url_sums, "link_type": "other", "direct_asset_path": "/" + sums_name}]
    commit = reviewed_commit() if studio else None
    gl.release(ver, f"{product} {ver}", desc, links, commit)
    page = f"{GITLAB}/{cfg['project']}/-/releases/{urllib.parse.quote(ver)}"

    gh_page = None
    if cfg.get("github_repo") and keys.get("github"):
        say(f"\n[7/7] GitHub mirror + release ({cfg['github_repo']}) ...")
        try:
            gh = GitHub(keys["github"], cfg["github_repo"])
            if studio and verify_published(gl, cfg, ver, (zip_path, sums_path)) != commit:
                raise RuntimeError("Reviewed commit changed during publish")
            if studio:
                gh.approved = gl.approved
            gh_page = publish_github(gh, ver, product, notes, zip_path, sums_path, vt_line, commit)
        except Exception as e:
            say(f"[!] GitHub mirror failed ({e}). GitLab release is live; retry GitHub with: Release_OneClick.bat --github-sync")
            return 1
    else:
        say("\n[7/7] GitHub mirror skipped (no GitHub token or github_repo configured).")

    say("\n" + "=" * 72 + f"\n DONE (GitLab): {page}\n Download: {GITLAB}/{cfg['project']}/-/releases/permalink/latest/downloads/{zip_name}"
        + (f"\n DONE (GitHub): {gh_page}" if gh_page else "") + "\n" + "=" * 72)
    say("Still yours: " + ("post the Reddit text (opens now) and " if reddit_path else "") + "update the website if you want.")
    webbrowser.open(page)
    if gh_page:
        webbrowser.open(gh_page)
    if reddit_path and os.path.exists(reddit_path) and os.name == "nt":
        subprocess.Popen(["notepad.exe", reddit_path])
    return 0


if __name__ == "__main__":
    sys.exit(main())
