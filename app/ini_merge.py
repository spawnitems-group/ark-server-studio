"""Conservative three-way INI edits. Keep the disk layout and unrelated edits."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter

from .ue_ini import IniDocument


def target(install, which):
    state = (install["id"], install["path"], which)
    return hashlib.sha256(json.dumps(state).encode()).hexdigest()


def revision(install, which, data):
    """The preview is also invalid after a catalog edit or a move to another install."""
    state = [install["id"], install["path"], which, install.get("settings"), data is not None]
    digest = hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode())
    digest.update(data or b"")
    return digest.hexdigest()


def _layout(doc):
    shape, keyed = [], {}
    counts = Counter(section.lname for section in doc._sections)
    occurrences = Counter((section.lname, line.nkey) for section in doc._sections
                          for line in section.lines if line.kind == "kv")
    for section in doc._sections:
        if section.name is not None:
            shape.append(("section", section.header_raw))
        for line in section.lines:
            if line.kind != "kv" or not section.name:
                shape.append((line.kind, line.raw))
                continue
            identity = (section.lname, line.nkey)
            # Duplicate sections and UE array operators cannot be matched by key.
            if occurrences[identity] > 1 or line.op or counts[section.lname] > 1:
                keyed[identity] = None
                shape.append(("opaque", line.raw))
            else:
                keyed[identity] = (line, len(shape) + 1)
                shape.append(("key", identity))
    return shape, keyed


def _normal(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def merge(base, draft, current, choices=None):
    """Return candidate and preview metadata. Never include raw values in conflicts."""
    base, draft, current = map(_normal, (base, draft, current))
    choices = choices or {}
    meta = {"external": current != base, "merged": 0, "conflicts": [], "manual": False}
    if base == current:
        return draft, meta
    if base == draft or current == draft:
        return current, meta
    original_shape, original = _layout(IniDocument.parse(base))
    shape, local = _layout(IniDocument.parse(draft))
    disk = IniDocument.parse(current)
    _, remote = _layout(disk)

    def ambiguous():
        return None, {**meta, "manual": True, "conflicts": []}

    if shape != original_shape or base.endswith("\n") != draft.endswith("\n"):
        return ambiguous()
    for ident, old in original.items():
        new = local.get(ident)
        if old is None or new is None:
            if old != new:
                return ambiguous()
            continue
        if new[0].raw == old[0].raw:
            continue
        actual = remote.get(ident)
        if actual is None:
            return ambiguous()
        if actual[0].raw == new[0].raw:
            continue
        if actual[0].raw != old[0].raw:
            choice = choices.get(str(old[1]))
            if choice == "disk":
                continue
            if choice != "draft":
                if len(meta["conflicts"]) >= 64:
                    return ambiguous()
                label = old[0].key
                meta["conflicts"].append({"line": old[1], "disk_line": actual[1],
                                          "key": label if re.fullmatch(r"[a-zA-Z0-9._-]{1,96}", label) else ""})
                continue
        actual[0].raw = new[0].raw
        meta["merged"] += 1
    return (None if meta["conflicts"] else disk.to_text()), meta
