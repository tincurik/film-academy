"""Watching critic: scans every frame and every 50 ms of audio for timecoded defects before anyone watches the cut.

    python film.py watch <film.mp4> [--out DIR]

Detects:
  - still:           picture holds unmoved (>1.5 s minor, >2.0 s material)
  - stray-frame:     a split-second flash (<=0.25 s) between two matching frames
  - short-shot:      shots under 0.6 s (3+ in a row is a material burst)
  - too-fast-to-read: picture never settles long enough to read (<15% settled across 8 s for >=4 s)
  - jagged-motion:   repeated frames during motion (stutter)
  - cheap-look:      flat grey desaturated frame held >=3 s
  - audio-gap:       sound drops below -50 dBFS for >=0.3 s between loud regions
  - level-jump:      abrupt >9 dB jump between adjacent 0.5 s audio windows
  - music-seam:      abrupt spectral shift across 1 s each side (edit splice)
  - clipping:        samples hitting digital full scale (>=0.999)
"""
import json
import subprocess
from pathlib import Path

from .util import NO_WINDOW

SR = 16000
W, H = 64, 36
STILL_DIFF = 0.6
STILL_S = 1.5
STILL_MATERIAL_S = 2.0
SHORT_S = 0.6
STRAY_S = 0.25
CUT_DIFF = 14.0
GAP_DB, LOUD_DB = -50.0, -35.0
JUMP_DB = 9.0
SEAM = 0.05
GREY_SAT, GREY_LUMA, GREY_S = 0.10, (0.08, 0.60), 3.0
SETTLE_DIFF, BUSY_SHARE, BUSY_W, BUSY_S = 2.0, 0.15, 8.0, 4.0
JUDDER_LAG, JUDDER_DUP = 3.0, 0.4


def _np():
    try:
        import numpy as np
        return np
    except ImportError as exc:
        raise SystemExit("watch requires numpy: pip install numpy") from exc


def _ffmpeg(args):
    return subprocess.run(["ffmpeg", "-v", "error"] + [str(a) for a in args], capture_output=True, creationflags=NO_WINDOW)


def _probe_stream(film):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,avg_frame_rate", "-of", "json", str(film)],
        capture_output=True, text=True, creationflags=NO_WINDOW,
    )
    j = json.loads(r.stdout or "{}")
    fps = 25.0
    for s in j.get("streams", []):
        if s.get("codec_type") == "video" and s.get("avg_frame_rate", "0/0") != "0/0":
            a, b = s["avg_frame_rate"].split("/")
            fps = float(a) / float(b or 1)
    has_audio = any(s.get("codec_type") == "audio" for s in j.get("streams", []))
    return float(j.get("format", {}).get("duration") or 0), min(fps, 30.0), has_audio


def _d(t0, t1, kind, severity, what, fix):
    return {"t0": round(float(t0), 2), "t1": round(float(t1), 2), "kind": kind, "severity": severity, "what": what, "fix": fix}


def _spans(mask, step, min_s):
    out, s0 = [], None
    for i, m in enumerate(list(mask) + [False]):
        if m and s0 is None:
            s0 = i
        elif not m and s0 is not None:
            if (i - s0) * step >= min_s:
                out.append((s0 * step, i * step))
            s0 = None
    return out


def _frames(film, fps):
    np = _np()
    out = _ffmpeg(["-i", film, "-an", "-vf", f"fps={fps},scale={W}:{H},format=gray", "-f", "rawvideo", "-"]).stdout
    n = len(out) // (W * H)
    return np.frombuffer(out[:n * W * H], np.uint8).reshape(n, H, W).astype(np.float32)


def _colour(film, fps=2):
    np = _np()
    out = _ffmpeg(["-i", film, "-an", "-vf", f"fps={fps},scale=32:18", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]).stdout
    n = len(out) // (18 * 32 * 3)
    return np.frombuffer(out[:n * 18 * 32 * 3], np.uint8).reshape(n, 18, 32, 3).astype(np.float32) / 255.0


def _audio(film):
    np = _np()
    out = _ffmpeg(["-i", film, "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]).stdout
    n = len(out) // 2
    return np.frombuffer(out[:n * 2], np.int16).astype(np.float32) / 32768.0


def picture_defects(f, fps):
    """Held stills, stray-frame flashes, and short-shot bursts from a (n, H, W) grey stack."""
    np = _np()
    out = []
    if len(f) < 3:
        return out, []
    diff = np.abs(np.diff(f, axis=0)).mean(axis=(1, 2))
    k = max(3, int(fps))
    cuts = []
    for i, v in enumerate(diff):
        lo, hi = max(0, i - k), min(len(diff), i + k + 1)
        local = np.median(np.r_[diff[lo:i], diff[i + 1:hi]]) if hi - lo > 1 else 0
        if v > CUT_DIFF and v > 3 * max(local, 1.0):
            cuts.append(i + 1)
    run = 0
    for i, v in enumerate(np.r_[diff, CUT_DIFF]):
        if v < STILL_DIFF:
            run += 1
            continue
        if run / fps >= STILL_S:
            t1 = (i + 1) / fps
            t0 = t1 - (run + 1) / fps
            sev = "material" if run / fps >= STILL_MATERIAL_S else "minor"
            out.append(_d(t0, t1, "still", sev, f"picture holds still for {run / fps:.1f} s",
                          "add eased motion or cut shorter; avoid dead holds"))
        run = 0
    bounds = [0] + cuts + [len(f)]
    i = 1
    while i < len(bounds) - 1:
        a = bounds[i]
        end = None
        for j in range(i + 1, len(bounds) - 1):
            if (bounds[j] - a) / fps > STRAY_S:
                break
            gap = np.abs(f[a - 1] - f[bounds[j]]).mean()
            if gap < CUT_DIFF / 2 or gap < 0.35 * min(diff[a - 1], diff[bounds[j] - 1]):
                end = j
        if end is not None:
            dur = (bounds[end] - a) / fps
            out.append(_d(a / fps, bounds[end] / fps, "stray-frame", "material",
                          f"{dur * 1000:.0f} ms flash between two matching frames",
                          "remove the stray frame(s) or edit leftover"))
            i = end
            continue
        b = bounds[i + 1]
        dur = (b - a) / fps
        if b < len(f) and dur < SHORT_S:
            out.append(_d(a / fps, b / fps, "short-shot", "minor", f"short {dur:.2f} s shot",
                          "hold to at least 0.6 s or merge into a neighbour"))
        i += 1
    shorts = [x for x in out if x["kind"] == "short-shot"]
    i = 0
    while i < len(shorts):
        j = i
        while j + 1 < len(shorts) and shorts[j + 1]["t0"] - shorts[j]["t1"] < 0.05:
            j += 1
        if j - i >= 2:
            out.append(_d(shorts[i]["t0"], shorts[j]["t1"], "short-shot", "material",
                          f"burst of {j - i + 1} shots under {SHORT_S} s",
                          "cut on phrases rather than every beat; lengthen shots"))
        i = j + 1
    return sorted(out, key=lambda x: x["t0"]), [c / fps for c in cuts]


def pace_defects(f, fps):
    """Flags segments that never settle long enough to read, and stuttering motion."""
    np = _np()
    step = max(1, int(round(fps / 2)))
    if len(f) < step * 4:
        return []
    diff = np.abs(np.diff(f, axis=0)).mean(axis=(1, 2))
    idx = list(range(0, len(f) - step, step))
    lag = np.array([np.abs(f[i + step] - f[i]).mean() for i in idx])
    dup = np.array([(diff[i:i + step] < 0.2).mean() for i in idx])
    w = max(1, int(BUSY_W * 2))
    share = np.convolve((lag < SETTLE_DIFF).astype(float), np.ones(w) / w, "same")
    out = [
        _d(a, b, "too-fast-to-read", "material",
           f"picture never settles for {b - a:.1f} s ({share[int(a * 2):int(b * 2)].mean():.0%} settled)",
           "hold each card/idea long enough to read (~1 s + 0.3 s/word)")
        for a, b in _spans(share < BUSY_SHARE, 0.5, BUSY_S)
    ]
    out += [
        _d(a, b, "jagged-motion", "minor",
           f"stuttering motion for {b - a:.1f} s (repeated frames during movement)",
           "render motion smoothly at full frame rate with easing")
        for a, b in _spans((lag > JUDDER_LAG) & (dup > JUDDER_DUP), 0.5, 1.0)
    ]
    return out


def look_defects(rgb, fps=2):
    """Flags flat grey, desaturated frames held >=3 s (white UI screens stay exempt via luma ceiling)."""
    np = _np()
    if len(rgb) < 2:
        return []
    mx, mn = rgb.max(-1), rgb.min(-1)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-6), 0).mean(axis=(1, 2))
    luma = (rgb @ np.array([0.299, 0.587, 0.114], np.float32)).mean(axis=(1, 2))
    k = max(1, int(fps * 2))
    sat = np.convolve(sat, np.ones(k) / k, "same")
    grey = (sat < GREY_SAT) & (luma > GREY_LUMA[0]) & (luma < GREY_LUMA[1])
    return [
        _d(a, b, "cheap-look", "material",
           f"flat grey picture for {b - a:.1f} s (saturation {sat[int(a * fps):int(b * fps)].mean():.2f})",
           "use deliberate brand colour/contrast instead of flat mid-grey")
        for a, b in _spans(grey, 1 / fps, GREY_S)
    ]


def sound_defects(a, dur):
    """Flags audio dropouts, abrupt level jumps, spectral edit seams, and digital clipping."""
    np = _np()
    out = []
    if len(a) < SR:
        return out
    hop = SR // 20  # 50 ms
    n = len(a) // hop
    rms = np.array([np.sqrt(np.mean(a[i * hop:(i + 1) * hop] ** 2)) for i in range(n)])
    db = np.maximum(20 * np.log10(rms + 1e-9), -90.0)
    ts_of = lambda i: i * hop / SR
    run0 = None
    for i in range(n + 1):
        quiet = i < n and db[i] < GAP_DB
        if quiet and run0 is None:
            run0 = i
        elif not quiet and run0 is not None:
            if (i - run0) * 0.05 >= 0.3 and run0 > 20 and i < n - 20 and db[max(0, run0 - 20):run0].mean() > LOUD_DB and db[i:i + 20].mean() > LOUD_DB:
                out.append(_d(ts_of(run0), ts_of(i), "audio-gap", "material",
                              f"sound drops out for {(i - run0) * 0.05:.1f} s",
                              "bridge the gap with a crossfade or J/L cut"))
            run0 = None
    w = 10  # 0.5 s each side
    for i in range(w, n - w, 2):
        b, c = db[i - w:i].mean(), db[i:i + w].mean()
        if min(db[i - w:i + w].min(), b, c) > GAP_DB and max(b, c) > LOUD_DB and abs(c - b) > JUMP_DB and 1 < ts_of(i) < dur - 1.5:
            near_gap = any(x["kind"] == "audio-gap" and x["t0"] - 0.6 <= ts_of(i) <= x["t1"] + 0.6 for x in out)
            if not near_gap and (not out or out[-1]["kind"] != "level-jump" or ts_of(i) - out[-1]["t1"] > 1):
                out.append(_d(ts_of(i) - 0.25, ts_of(i) + 0.25, "level-jump", "minor",
                              f"audio level jumps {c - b:+.0f} dB", "smooth the level or add a short fade"))
    nfft, step = 1024, SR // 10
    spec = [np.log1p(np.abs(np.fft.rfft(a[i:i + nfft] * np.hanning(nfft)))[:256]) for i in range(0, len(a) - nfft, step)]
    spec = np.array(spec)
    if len(spec) > 40:
        dist = np.zeros(len(spec))
        for i in range(10, len(spec) - 10):
            u, v = spec[i - 10:i].mean(0), spec[i:i + 10].mean(0)
            dist[i] = 1.0 - float(u @ v / (np.linalg.norm(u) * np.linalg.norm(v) + 1e-9))
        core = dist[10:-10]
        med = float(np.median(core))
        thr = max(SEAM, med + 8 * float(np.median(np.abs(core - med))))
        peaks = [i for i in range(1, len(dist) - 1) if dist[i] > thr and dist[i] >= dist[i - 1] and dist[i] >= dist[i + 1]]
        for i in sorted(peaks, key=lambda idx: -dist[idx])[:6]:
            t_seam = i * step / SR
            if 1 < t_seam < dur - 2:
                out.append(_d(t_seam - 0.5, t_seam + 0.5, "music-seam", "minor",
                              f"abrupt timbre change (spectral distance {dist[i]:.3f})",
                              "align music edits to bar lines and crossfade"))
    peak = float(np.abs(a).max())
    if peak >= 0.999:
        idx = np.where(np.abs(a) >= 0.999)[0]
        out.append(_d(idx[0] / SR, idx[-1] / SR, "clipping", "minor",
                      f"{len(idx)} clipped audio samples", "normalise to -1 dBTP"))
    return sorted(out, key=lambda x: x["t0"])


def watch(film, out_dir=None):
    """Scan film and return report dict; optionally write <stem>.watch.md and <stem>.watch.json into out_dir."""
    film = Path(film)
    if not film.exists():
        raise SystemExit(f"film not found: {film}")
    dur, fps, has_audio = _probe_stream(film)
    fps = min(fps, 25.0)
    g = _frames(film, fps)
    pic, cuts = picture_defects(g, fps)
    pic += pace_defects(g, fps) + look_defects(_colour(film))
    snd = sound_defects(_audio(film), dur) if has_audio else []
    defects = sorted(pic, key=lambda x: x["t0"]) + snd
    rep = {
        "film": str(film),
        "seconds": round(dur, 2),
        "fps": round(fps, 2),
        "has_audio": has_audio,
        "cuts": [round(c, 2) for c in cuts],
        "material": sum(1 for x in defects if x["severity"] == "material"),
        "minor": sum(1 for x in defects if x["severity"] == "minor"),
        "defects": defects,
    }
    if out_dir:
        od = Path(out_dir)
        od.mkdir(parents=True, exist_ok=True)
        (od / f"{film.stem}.watch.json").write_text(json.dumps(rep, indent=2), encoding="utf-8")
        (od / f"{film.stem}.watch.md").write_text(format_report(rep), encoding="utf-8")
    return rep


def _fmt_t(t):
    m, s = divmod(max(0.0, float(t)), 60.0)
    return f"{int(m)}:{s:04.1f}"


def format_report(rep):
    lines = [
        f"# Watch report: {Path(rep['film']).name}",
        f"Length: {rep['seconds']} s ({rep['fps']} fps) · {rep['material']} material, {rep['minor']} minor defect(s)",
        "",
    ]
    if not rep["defects"]:
        lines.append("No measured frame or audio defects found.")
    for x in rep["defects"]:
        tag = x["severity"].upper()
        lines.append(f"- `{_fmt_t(x['t0'])}–{_fmt_t(x['t1'])}` **[{tag}] {x['kind']}**: {x['what']} -> {x['fix']}")
    return "\n".join(lines) + "\n"
