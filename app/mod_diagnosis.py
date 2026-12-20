"""Reproduce startup failures exclusively in verified, disposable world copies."""
from __future__ import annotations

import os

from . import backup_trial, instance, opsutil as U, services
from .jobs import JobFailed


class _Pass:
    """Map trial progress into a monotone subrange of the parent job."""

    def __init__(self, job, number, limit, label, params):
        self.parent = job
        self.check_cancel = job.check_cancel
        self.cancelled = job.cancelled
        self.index, self.limit = number - 1, limit
        self.label, self.params = label, params
        self.message = U.text(label, **params)
        self.update(0)

    def update(self, progress=None, **_):
        pct = None if progress is None else 98 * (self.index + progress / 100) / self.limit
        self.parent.update(progress=pct, step=self.label, message=self.message, params=self.params)


class ModBisect:
    def __init__(self, doctor, messages):
        self.d = doctor
        self.keys = messages

    def request(self, sid, confirm, token=None, *, safe=False):
        svc = self.d._svc("backups")
        sim = bool(services.sim or getattr(self.d.manager, "sim", False))
        srv = self.d.store.server(sid)
        active, passive = instance.mods_for(srv)
        required = instance.map_mod_id(instance.effective_map(srv))
        mods = [mid for mid in active + passive if mid != required]
        if not mods and not safe:
            raise U.OpsError(409, "no_mods", self.keys["no_mods"])
        row, archive = backup_trial.latest(svc, sid) if svc is not None else (None, None)
        if not row:
            return {"ok": False, "ui": "backups", "key": self.keys["backup"]}
        if not sim and os.name != "nt":
            raise U.OpsError(409, "trial_windows", "trial.error.install")
        stamp = backup_trial.fingerprint(svc, sid, archive)
        if not confirm:
            return {"ok": False, "needs_confirm": True, "key": self.keys["confirm"],
                    "params": {"created": row["created"].replace("T", " ")}, "token": stamp,
                    "trial": {"id": row["id"], "mods": len(mods), "single": safe}}
        if stamp != token:
            raise U.OpsError(409, "trial_changed", self.keys["changed"])

        def worker(job):
            def attempt(view, selected):
                return backup_trial._run(view, svc, sid, archive, sim, selection=selected, source=stamp)

            if safe:
                report = attempt(job, [])
                return {**report, "key": self.keys["safe"], "text": U.text(self.keys["safe"])}
            return self.diagnose(job, mods, attempt)

        kind = "backup_trial" if safe else "mod_bisect"
        return self.d._ok("started", job=backup_trial.submit(self.d.jobs, sid, kind, worker))

    def diagnose(self, job, mods, attempt):
        evidence = []
        limit = 2 * (len(mods) - 1).bit_length() + 4

        def test(subset, label):
            job.check_cancel()
            view = _Pass(job, len(evidence) + 1, limit, self.keys[label],
                         {"n": len(subset), "i": len(evidence) + 1})
            try:
                result = attempt(view, subset)
                ok = result["ready"]
            except JobFailed as exc:
                # A timeout, port conflict, memory limit or verification error
                # is never evidence against a mod.
                if exc.key != "trial.error.exit":
                    raise
                ok = False
            job.check_cancel()
            evidence.append({"count": len(subset), "ready": ok})
            return ok

        def outcome(key, culprit=None, combination=None, **params):
            label = self.keys[key]
            return {"key": label, "text": U.text(label, **params), "params": params,
                    "culprit": culprit, "combination": combination, "tests": len(evidence),
                    "evidence": evidence, "changed": False}

        if not test([], "step.vanilla"):
            raise JobFailed(U.text(self.keys["vanilla_fails"]), self.keys["vanilla_fails"])
        if test(mods, "step.full"):
            return outcome("not_reproduced")
        candidates = mods
        while len(candidates) > 1:
            cut = len(candidates) // 2
            left, right = candidates[:cut], candidates[cut:]
            if not test(left, "step.half"):
                candidates = left
            elif not test(right, "step.half"):
                candidates = right
            else:
                return outcome("combination", combination=candidates, mods=", ".join(candidates))
        mid = candidates[0]
        if test([mid], "step.finishing") or not test([x for x in mods if x != mid], "step.finishing"):
            return outcome("combination", combination=mods, mods=", ".join(mods))
        svc = self.d._svc("mods")
        info = (U.safe(svc.info, [mid], default=[]) or []) if svc else []
        name = (info[0].get("name") if info else None) or mid
        return outcome("found", culprit=mid, mod=mid, name=name)
