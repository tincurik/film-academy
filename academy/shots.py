"""Typed shot-list validator: decide every shot's type before rendering.

    REAL-UI  real product capture / screen recording. All product UI, crisp text and numbers live here.
    MOTION   drawn in HTML/CSS/SVG (cards, charts, maps, kinetic typography): exact text and eased motion.
    OMNI     generated cinematic B-roll (3-10 s per shot): scenes HTML cannot draw. No words, numbers or UI in frame.
    HYBRID   generated B-roll plate with a REAL-UI or MOTION `layer` composited on top (words come from the layer, never the plate).

    python film.py shots <shots.json>    exit 0 on pass, exit 10 on schema/grammar error
"""
import json
import re
from pathlib import Path

TYPES = ("REAL-UI", "MOTION", "OMNI", "HYBRID")
ALIAS = {
    "ui": "REAL-UI", "real-ui": "REAL-UI", "realui": "REAL-UI", "app": "REAL-UI",
    "motion": "MOTION", "html": "MOTION", "html3d": "MOTION", "card": "MOTION",
    "omni": "OMNI", "broll": "OMNI", "ai-broll": "OMNI", "gen": "OMNI",
    "hybrid": "HYBRID",
}
OMNI_S = (3.0, 10.0)
MAX_GENERATED = 0.40
NUMBER = re.compile(r"\d")
QUOTED = re.compile(r"[\"“”'‘’][^\"“”'‘’]{2,}[\"“”'‘’]")


def type_of(v):
    t = ALIAS.get(str(v or "").strip().lower(), str(v or "").strip().upper())
    return t if t in TYPES else None


def span(s):
    a, b = s.get("a"), s.get("b")
    if a is not None and b is not None:
        return float(a), float(b)
    if s.get("dur") is not None:
        a = float(a or 0.0)
        return a, a + float(s["dur"])
    return None


def load(path):
    """Load a shot list from JSON (either a list of shot dicts or {"shots": [...]})."""
    j = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = j.get("shots", []) if isinstance(j, dict) else j
    out = []
    for i, r in enumerate(rows):
        r = dict(r)
        r.setdefault("id", f"s{i + 1:02d}")
        out.append(r)
    return out


def check(shots):
    """Return (errors, warnings) for a shot list."""
    errs, warns = [], []
    last_b, total, gen = None, 0.0, 0.0
    for s in shots:
        sid = s.get("id", "?")
        t = type_of(s.get("type"))
        if t is None:
            errs.append(f"{sid}: type {s.get('type')!r} is none of {', '.join(TYPES)}")
            continue
        sp = span(s)
        if sp is None or sp[1] <= sp[0]:
            errs.append(f"{sid}: missing or non-positive length (give a and b, or dur)")
            continue
        a, b = sp
        dur = b - a
        total += dur
        if last_b is not None:
            if a < last_b - 0.01:
                errs.append(f"{sid}: starts at {a:.2f} s, before the previous shot ends ({last_b:.2f} s)")
            elif a > last_b + 0.01:
                warns.append(f"{sid}: {a - last_b:.2f} s gap before it")
        last_b = b
        words = str(s.get("words") or "").strip()
        om = s.get("omni") or {}
        prompt = str(om.get("prompt") or "")
        if t == "OMNI":
            gen += dur
            if words:
                errs.append(f"{sid}: OMNI shot asks for words on screen ({words[:40]!r}): put product text in REAL-UI or MOTION, or make it HYBRID with words on `layer`")
            if prompt and (QUOTED.search(prompt) or NUMBER.search(prompt)):
                errs.append(f"{sid}: OMNI prompt contains quoted text or numbers ({prompt[:60]!r}): generated video frames should not draw product text")
            if not OMNI_S[0] <= dur <= OMNI_S[1]:
                errs.append(f"{sid}: OMNI shot is {dur:.1f} s (must be {OMNI_S[0]:g}-{OMNI_S[1]:g} s; split longer beats into two shots)")
            if not prompt:
                warns.append(f"{sid}: OMNI shot has no omni.prompt yet")
        elif t == "HYBRID":
            gen += dur
            if not s.get("layer"):
                errs.append(f"{sid}: HYBRID shot missing `layer` (the REAL-UI or MOTION overlay composited on the plate)")
            if prompt and (QUOTED.search(prompt) or NUMBER.search(prompt)):
                errs.append(f"{sid}: HYBRID plate prompt contains quoted text or numbers: text belongs on `layer`, not the generated plate")
            if not prompt:
                warns.append(f"{sid}: HYBRID shot has no omni.prompt (plate) yet")
        elif om:
            errs.append(f"{sid}: {t} shot carries an `omni` block: only OMNI and HYBRID shots are generated")
    if total and gen / total > MAX_GENERATED:
        warns.append(f"{gen / total:.0%} of the film is generated (OMNI+HYBRID): above {MAX_GENERATED:.0%}, the real product leaves the screen")
    return errs, warns


def summary(shots):
    by = {}
    for s in shots:
        t = type_of(s.get("type")) or "?"
        sp = span(s) or (0.0, 0.0)
        by[t] = by.get(t, 0.0) + (sp[1] - sp[0])
    return ", ".join(f"{k} {v:.1f} s" for k, v in sorted(by.items()))
