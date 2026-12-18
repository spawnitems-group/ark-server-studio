"""Crash / log analyzer driven by data/known_errors.json (OPS).

Rule (known_errors.json "rules"): {id, pattern, severity info|warning|error|critical, kind, scope,
title_de/en, explain_de/en, fix_de/en, auto_fix (action id, may contain {param}), source}.
`scope` says where a pattern applies (may be "a|b"): log, crashcallstack, steamcmd, process_exit, asaapi_log,
manager, launch_args, ini:GameUserSettings, ini_preamble:GameUserSettings.  Named regex groups become params
for the texts and the auto_fix id (e.g. "disable_mod:{mod}").

Finding (lang-neutral, stored in analysis.json): {id, severity, kind, problem, title_de/en, explain_de/en, fix_de/en,
auto_fix, params, evidence:[lines], matches, scope}. localize(f, lang) gives the API shape
{id, title, explain, fix, auto_fix, evidence, severity, kind, problem, params}.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

from . import opsutil as U
from .opsutil import msg

_log = logging.getLogger(__name__)

SEVERITY_ORDER = {"critical": 0, "error": 1, "warning": 2, "info": 3}
MAX_LINES_PER_SCOPE = 20000
MAX_EVIDENCE = 5
SCOPES = ("log", "crashcallstack", "steamcmd", "process_exit", "asaapi_log", "manager", "launch_args",
          "ini:GameUserSettings", "ini_preamble:GameUserSettings")

K_CRASH_ON_START = msg("analyzer.crash_on_start_mods.title", "The server crashes while starting - possibly a mod",
                       "Der Server stürzt beim Starten ab - möglicherweise ein Mod")
K_CRASH_ON_START_EXPLAIN = msg("analyzer.crash_on_start_mods.explain",
                               "It crashed {n} time(s) within the first minutes and uses {mods} mod(s). Mods are the most "
                               "common cause after an ARK patch or a mod update.",
                               "Er ist {n}-mal in den ersten Minuten abgestürzt und nutzt {mods} Mod(s). Nach einem ARK-Patch "
                               "oder Mod-Update sind Mods die häufigste Ursache.")
K_CRASH_ON_START_FIX = msg("analyzer.crash_on_start_mods.fix",
                           "Let the manager find the broken mod: it starts the server with half of the mods at a time "
                           "until it knows the culprit, then disables only that mod.",
                           "Lass den Manager den kaputten Mod finden: er startet den Server mit jeweils der Hälfte der Mods, "
                           "bis der Schuldige feststeht, und deaktiviert nur diesen.")
K_UNKNOWN_EXIT = msg("analyzer.exit_unknown.title", "The server stopped unexpectedly (exit code {code})",
                     "Der Server wurde unerwartet beendet (Exit-Code {code})")
K_UNKNOWN_EXIT_EXPLAIN = msg("analyzer.exit_unknown.explain",
                             "This exit code is not in our list. The log lines below usually show what happened.",
                             "Dieser Exit-Code ist nicht in unserer Liste. Die Logzeilen unten zeigen meist, was passiert ist.")
K_UNKNOWN_EXIT_FIX = msg("analyzer.exit_unknown.fix", "Copy the diagnostic report and check the log for errors.",
                         "Diagnosebericht kopieren und das Log auf Fehler prüfen.")
K_NOTHING = msg("analyzer.nothing_found", "No known problem found in the recent logs.",
                "In den letzten Logs wurde kein bekanntes Problem gefunden.")


def _bundled_rules_path() -> Path:
    try:
        from . import paths
        p = paths.bundled_data("known_errors.json")
        if p.exists():
            return p
    except Exception:  # noqa: BLE001
        pass
    return Path(__file__).resolve().parent.parent / "data" / "known_errors.json"


def exit_hex(code: Optional[int]) -> Optional[str]:
    if code is None:
        return None
    try:
        return f"0x{int(code) & 0xFFFFFFFF:08X}"
    except (TypeError, ValueError):
        return None


class _SafeDict(dict):
    def __missing__(self, k):
        return "?"


def _fmt(s: Optional[str], params: dict) -> str:
    if not s:
        return ""
    try:
        return s.format_map(_SafeDict(params))
    except (ValueError, IndexError):
        return s


class Rule:
    __slots__ = ("raw", "id", "rx", "scopes", "severity", "kind", "order", "auto_fix")

    def __init__(self, raw: dict, order: int):
        self.raw = raw
        self.id = str(raw.get("id") or f"rule_{order}")
        pat = raw.get("pattern") or raw.get("regex")
        self.rx = re.compile(pat)
        self.scopes = {s.strip() for s in str(raw.get("scope") or "log").split("|") if s.strip()}
        sev = str(raw.get("severity") or "error").lower()
        self.severity = "warning" if sev == "warn" else (sev if sev in SEVERITY_ORDER else "error")
        self.kind = raw.get("kind") or "other"
        self.order = order
        self.auto_fix = raw.get("auto_fix") or None


def normalize_rule(r: dict) -> Optional[dict]:
    """Accept slightly different schemas (regex/pattern, missing ids, explanation vs explain)."""
    if not isinstance(r, dict):
        return None
    out = dict(r)
    if "pattern" not in out and "regex" in out:
        out["pattern"] = out.pop("regex")
    for lang in ("de", "en"):
        for a, b in (("explain", "explanation"), ("fix", "solution"), ("title", "name")):
            if f"{a}_{lang}" not in out and f"{b}_{lang}" in out:
                out[f"{a}_{lang}"] = out[f"{b}_{lang}"]
    if not out.get("pattern"):
        return None
    try:
        re.compile(out["pattern"])
    except re.error:
        return None
    if not out.get("id"):
        out["id"] = re.sub(r"[^a-z0-9_]+", "_", str(out.get("title_en") or out["pattern"]).lower())[:40].strip("_")
    return out


def merge_rules(base: dict, extra: Iterable[dict]) -> dict:
    """Merge rule lists by id. New ids are inserted before the generic catch-alls; existing ids keep ours
    but gain missing fields from `extra`."""
    rules = [normalize_rule(r) for r in base.get("rules", [])]
    rules = [r for r in rules if r]
    by_id = {r["id"]: r for r in rules}
    generic = [r for r in rules if r["id"] in ("fatal_access_violation", "fatal_generic", "steamcmd_generic_state")]
    specific = [r for r in rules if r not in generic]
    for r in extra or []:
        r = normalize_rule(r)
        if not r:
            continue
        if r["id"] in by_id:
            for k, v in r.items():
                by_id[r["id"]].setdefault(k, v)
        else:
            specific.append(r)
            by_id[r["id"]] = r
    out = dict(base)
    out["rules"] = specific + generic
    return out


class Analyzer:
    def __init__(self, data_dir: Optional[Path] = None, rules_path: Optional[Path] = None):
        self.data_dir = Path(data_dir) if data_dir else None
        self.rules_path = Path(rules_path) if rules_path else _bundled_rules_path()
        self._lock = threading.RLock()
        self.rules: list[Rule] = []
        self.exit_codes: dict[int, dict] = {}
        self.load()

    # ------------------------------------------------------------------ rules
    def load(self) -> None:
        data = U.read_json(self.rules_path, default=None)
        if isinstance(data, list):
            data = {"rules": data}
        if not isinstance(data, dict):
            _log.error("known_errors.json missing or invalid at %s", self.rules_path)
            data = {"rules": []}
        if self.data_dir:                                   # optional user/community additions
            user = U.read_json(self.data_dir / "known_errors.user.json", default=None)
            if isinstance(user, list):
                data = merge_rules(data, user)
            elif isinstance(user, dict):
                data = merge_rules(data, user.get("rules", []))
        rules = []
        for i, r in enumerate(data.get("rules", [])):
            r = normalize_rule(r)
            if not r:
                continue
            try:
                rules.append(Rule(r, i))
            except re.error as e:
                _log.warning("bad rule %s: %s", r.get("id"), e)
        codes = {}
        for e in data.get("exit_codes", []) or []:
            try:
                codes[int(e.get("unsigned", int(str(e.get("hex")), 16))) & 0xFFFFFFFF] = e
            except (TypeError, ValueError):
                continue
        with self._lock:
            self.rules, self.exit_codes = rules, codes

    def rule_count(self) -> int:
        return len(self.rules)

    # ------------------------------------------------------------------ core
    def analyze(self, sources: dict, exit_code: Optional[int] = None, context: Optional[dict] = None) -> list:
        """sources: {scope: [lines]} ('log' lines are also matched by 'asaapi_log' rules and vice versa).
        context: {"uptime_s", "mods": [ids], "crashes_on_start": n} for synthetic findings."""
        src = {k: list(v)[-MAX_LINES_PER_SCOPE:] for k, v in (sources or {}).items() if v}
        if exit_code is not None:
            src.setdefault("process_exit", []).append(
                f"Process exited with code {int(exit_code)} ({exit_hex(exit_code)})")
        found: dict[str, dict] = {}
        with self._lock:
            rules = list(self.rules)
        for rule in rules:
            scopes = set(rule.scopes)
            if "asaapi_log" in scopes:
                scopes.add("log")
            for scope in scopes:
                lines = src.get(scope)
                if not lines:
                    continue
                for line in lines:
                    m = rule.rx.search(line)
                    if not m:
                        continue
                    f = found.get(rule.id)
                    if f is None:
                        params = {k: v for k, v in m.groupdict().items() if v is not None}
                        f = found[rule.id] = self._finding(rule, params, scope)
                    f["matches"] += 1
                    ev = U.redact(line.strip())[:300]
                    if len(f["evidence"]) < MAX_EVIDENCE and ev not in f["evidence"]:
                        f["evidence"].append(ev)
        out = list(found.values())
        if exit_code is not None and not any("process_exit" in f["scope"] for f in out) and int(exit_code) != 0:
            out.append(self._exit_finding(int(exit_code)))
        ctx = context or {}
        if ctx.get("crashes_on_start") and ctx.get("mods"):
            out.append(self._synthetic("crash_on_start_mods", "critical", "mods", K_CRASH_ON_START, K_CRASH_ON_START_EXPLAIN,
                                       K_CRASH_ON_START_FIX, "find_broken_mod",
                                       {"n": ctx["crashes_on_start"], "mods": len(ctx["mods"])}))
        mod_hits = [f for f in out if f["id"] == "mod_in_callstack"]
        if mod_hits and ctx.get("mods"):                    # only blame mods the server actually uses
            mod = str(mod_hits[0]["params"].get("mod", ""))
            if mod and mod not in {str(m) for m in ctx["mods"]}:
                out.remove(mod_hits[0])
        out.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), f["_order"]))
        for f in out:
            f.pop("_order", None)
        return out

    def _finding(self, rule: Rule, params: dict, scope: str) -> dict:
        r = rule.raw
        af = _fmt(rule.auto_fix, params) if rule.auto_fix else None
        if af and "?" in af:
            af = None
        return {"id": rule.id, "severity": rule.severity, "kind": rule.kind, "problem": rule.severity != "info",
                "scope": scope, "params": params, "auto_fix": af, "evidence": [], "matches": 0, "_order": rule.order,
                **{f"{k}_{lang}": _fmt(r.get(f"{k}_{lang}"), params) for k in ("title", "explain", "fix")
                   for lang in ("de", "en")}, "source": r.get("source")}

    def _synthetic(self, fid, severity, kind, tkey, ekey, fkey, auto_fix, params) -> dict:
        return {"id": fid, "severity": severity, "kind": kind, "problem": True, "scope": "manager", "params": params,
                "auto_fix": auto_fix, "evidence": [], "matches": 1, "_order": -1, "title_key": tkey,
                **{f"{k}_{lang}": U.text(key, lang, **params) for k, key in (("title", tkey), ("explain", ekey),
                                                                             ("fix", fkey)) for lang in ("de", "en")}}

    def exit_info(self, code: Optional[int]) -> Optional[dict]:
        if code is None:
            return None
        e = self.exit_codes.get(int(code) & 0xFFFFFFFF)
        base = {"code": int(code), "hex": exit_hex(code)}
        if not e:
            return {**base, "known": False}
        return {**base, "known": True, "name": e.get("name"), "auto_fix": e.get("auto_fix"),
                **{f"{k}_{lang}": e.get(f"{k}_{lang}", "") for k in ("title", "explain", "fix") for lang in ("de", "en")}}

    def _exit_finding(self, code: int) -> dict:
        info = self.exit_info(code)
        params = {"code": code, "hex": info["hex"]}
        if info.get("known"):
            sev = "info" if info.get("name") in ("EXIT_SUCCESS", "CONTROL_C_EXIT") else "critical"
            return {"id": f"exit_{info['hex']}", "severity": sev, "kind": "crash", "problem": sev != "info",
                    "scope": "process_exit", "params": params, "auto_fix": info.get("auto_fix"),
                    "evidence": [f"exit code {code} ({info['hex']}) {info.get('name', '')}"], "matches": 1, "_order": 10_000,
                    **{f"{k}_{lang}": info.get(f"{k}_{lang}", "") for k in ("title", "explain", "fix") for lang in ("de", "en")}}
        f = self._synthetic(f"exit_{info['hex']}", "error", "crash", K_UNKNOWN_EXIT, K_UNKNOWN_EXIT_EXPLAIN,
                            K_UNKNOWN_EXIT_FIX, None, {"code": f"{code} ({info['hex']})"})
        f["_order"] = 10_001
        f["evidence"] = [f"exit code {code} ({info['hex']})"]
        return f

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def localize(f: dict, lang: str = "en") -> dict:
        lang = "de" if lang == "de" else "en"
        return {"id": f.get("id"), "title": f.get(f"title_{lang}") or f.get("title_en", ""),
                "explain": f.get(f"explain_{lang}") or f.get("explain_en", ""),
                "fix": f.get(f"fix_{lang}") or f.get("fix_en", ""), "auto_fix": f.get("auto_fix"),
                "evidence": f.get("evidence", []), "severity": f.get("severity"), "kind": f.get("kind"),
                "problem": f.get("problem", True), "params": f.get("params", {}), "matches": f.get("matches", 1),
                "title_key": f.get("title_key")}

    def analyze_lines(self, lines: Iterable[str], scope: str = "log", lang: Optional[str] = None) -> list:
        res = self.analyze({scope: list(lines)})
        return [self.localize(f, lang) for f in res] if lang else res

    @staticmethod
    def ini_sources(gus_text: str) -> dict:
        lines = gus_text.replace("\r\n", "\n").split("\n")
        pre = []
        for ln in lines:
            if ln.strip().startswith("["):
                break
            pre.append(ln)
        return {"ini:GameUserSettings": lines, "ini_preamble:GameUserSettings": pre}

    # ------------------------------------------------------------------ crash reports
    def analyze_report(self, report_dir: Path, context: Optional[dict] = None) -> dict:
        """Analyse a crash report folder written by the watchdog and store analysis.json in it."""
        d = Path(report_dir)
        info = U.read_json(d / "info.json", default={}) or {}
        sources: dict = {"log": [], "crashcallstack": []}
        for name in ("log_tail.txt", "stdout_tail.txt"):
            sources["log"] += U.tail_file(d / name, 5000)
        for p in sorted(d.glob("crash/**/*")) + [d / "crashcallstack.txt"]:
            if not p.is_file() or p.stat().st_size > 20 * 1024 ** 2:
                continue
            suf = p.suffix.lower()
            if suf in (".txt", ".log", ".xml", ".json", ".runtime-xml", ".ini") or p.name.lower().startswith("crash"):
                lines = U.tail_file(p, 5000, max_bytes=4 * 1024 ** 2)
                (sources["log"] if suf == ".log" else sources["crashcallstack"]).extend(lines)
        if (d / "steamcmd_tail.txt").exists():
            sources["steamcmd"] = U.tail_file(d / "steamcmd_tail.txt", 2000)
        ctx = dict(context or {})
        ctx.setdefault("mods", info.get("mods") or [])
        if info.get("crash_on_start"):
            ctx.setdefault("crashes_on_start", info.get("crashes_on_start", 1))
        findings = self.analyze(sources, info.get("exit_code"), ctx)
        res = {"id": d.name, "server_id": info.get("server_id"), "at": info.get("at", time.time()),
               "exit": self.exit_info(info.get("exit_code")), "kind": info.get("kind"), "findings": findings,
               "analyzed_at": time.time(), "rules": self.rule_count()}
        try:
            U.atomic_write_json(d / "analysis.json", res)
        except OSError:
            _log.exception("could not write analysis.json")
        return res

    @staticmethod
    def top(res: dict) -> Optional[dict]:
        probs = [f for f in (res or {}).get("findings", []) if f.get("problem", True)]
        return probs[0] if probs else None
