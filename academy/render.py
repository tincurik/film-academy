"""Render an HTML film frame by frame.

The page is the film. It must define:
    window.seek(t)       draw the page at time t seconds (a pure function of t: no timers, no CSS animations that run by themselves)
    window.duration()    length in seconds
  optional:
    window.ready         a promise (fonts, images loaded)
    window.timeline()    cut times in seconds (the scene list); window.cards() the text on each card: the gate uses them instead of guessing
    window.cues()        [{"t": 2.0, "sfx": "impact", "db": -6}, ...]: sounds that belong on a frame; the mixer reads them
    window.MISSING       [names] of assets the page could not load: any entry fails the render

N headless Chromium workers each film a slice of the frames, JPEG frames go to ffmpeg (GPU h264_nvenc when available, else libx264),
slices are joined without re-encoding, and output duration is verified so a truncated render never passes silently.
"""
import base64
import json
import shutil
import subprocess
import sys
import tempfile
from multiprocessing import Process
from pathlib import Path

from .util import NO_WINDOW, duration

LAUNCH = ["--mute-audio", "--allow-file-access-from-files", "--disable-dev-shm-usage", "--force-color-profile=srgb"]


def encoder(crf=18, force_cpu=False):
    """Use h264_nvenc if available and healthy, else libx264."""
    if not force_cpu:
        enc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=320x180",
             "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", "-"],
            capture_output=True, creationflags=NO_WINDOW,
        )
        if enc.returncode == 0:
            return ["-c:v", "h264_nvenc", "-preset", "p5", "-cq", str(crf), "-b:v", "0"]
    return ["-c:v", "libx264", "-preset", "fast", "-crf", str(crf)]


def check_length(path, expected, tol=1.0):
    """Fail if the rendered video is missing or truncated by more than `tol` seconds."""
    got = duration(path)
    if got <= 0 or abs(got - expected) > tol:
        raise SystemExit(f"RENDER FAILED: {path} is {got:.2f} s, expected {expected:.2f} s")
    return got


def open_page(p, html, size):
    b = p.chromium.launch(headless=True, args=LAUNCH)
    pg = b.new_page(viewport={"width": size[0], "height": size[1]}, device_scale_factor=1)
    pg.on("pageerror", lambda e: print("pageerror", e, file=sys.stderr, flush=True))
    pg.goto(Path(html).resolve().as_uri())
    pg.evaluate("window.ready || null")
    pg.evaluate("document.fonts.ready.then(() => 1)")
    return b, pg, pg.context.new_cdp_session(pg)


def _worker(html, a, z, out, fps, size, enc):
    from playwright.sync_api import sync_playwright
    ff = subprocess.Popen(
        ["ffmpeg", "-y", "-v", "error", "-f", "image2pipe", "-c:v", "mjpeg", "-framerate", str(fps), "-i", "-",
         "-vf", "format=yuv420p", *enc, str(out)],
        stdin=subprocess.PIPE, creationflags=NO_WINDOW,
    )
    missing = []
    try:
        with sync_playwright() as p:
            b, pg, cdp = open_page(p, html, size)
            for f in range(a, z):
                pg.evaluate("t => window.seek(t)", f / fps)
                r = cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 94})
                ff.stdin.write(base64.b64decode(r["data"]))
            missing = pg.evaluate("window.MISSING || []")
            b.close()
    finally:
        if ff.stdin:
            try:
                ff.stdin.close()
            except OSError:
                pass
        rc = ff.wait()
    if missing:
        print(f"MISSING assets in {Path(out).name}: {missing[:5]}", file=sys.stderr, flush=True)
        sys.exit(5)
    if rc != 0:
        print(f"ffmpeg failed in {Path(out).name} with exit code {rc}", file=sys.stderr, flush=True)
        sys.exit(rc)


def stills(html, out_dir, times, size=(1280, 720)):
    """PNG frames at the given times, for looking at (a model cannot play a video: look at stills)."""
    from playwright.sync_api import sync_playwright
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    with sync_playwright() as p:
        b, pg, _ = open_page(p, html, size)
        for t in times:
            pg.evaluate("t => window.seek(t)", float(t))
            paths.append(out_dir / f"still_{float(t):06.2f}.png")
            pg.screenshot(path=str(paths[-1]))
        b.close()
    return paths


def render(html, out, fps=30, workers=2, size=(1280, 720), crf=18, force_cpu=False):
    """Film html -> out (mp4, picture only). Also writes <out>.cues.json when the page has window.cues()."""
    from playwright.sync_api import sync_playwright
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        b, pg, _ = open_page(p, html, size)
        dur = float(pg.evaluate("window.duration()"))
        cues = pg.evaluate("window.cues ? window.cues() : []")
        timeline = pg.evaluate("window.timeline ? window.timeline() : null")
        cards = pg.evaluate("window.cards ? window.cards() : null")
        b.close()
    n = round(dur * fps)
    workers = max(1, min(workers, n))
    cut = [round(n * i / workers) for i in range(workers + 1)]
    ranges = [(cut[i], cut[i + 1]) for i in range(workers) if cut[i + 1] > cut[i]]
    enc = encoder(crf=crf, force_cpu=force_cpu)
    tmp = Path(tempfile.mkdtemp(prefix="film-"))
    try:
        parts = [tmp / f"part{i}.mp4" for i in range(len(ranges))]
        ps = [Process(target=_worker, args=(str(html), r0, r1, parts[i], fps, size, enc)) for i, (r0, r1) in enumerate(ranges)]
        [x.start() for x in ps]
        [x.join() for x in ps]
        # NVENC can reject concurrent sessions on consumer GPUs: retry failed non-missing parts on CPU libx264
        x264 = encoder(crf=crf, force_cpu=True)
        for i, (pr, seg) in enumerate(zip(ps, parts)):
            if pr.exitcode == 5:
                raise SystemExit("render failed: missing page assets (window.MISSING non-empty)")
            if pr.exitcode != 0 or duration(seg) <= 0:
                if enc != x264:
                    print(f"part {i} failed on GPU, retrying with libx264", flush=True)
                    retry = Process(target=_worker, args=(str(html), ranges[i][0], ranges[i][1], seg, fps, size, x264))
                    retry.start()
                    retry.join()
                    if retry.exitcode != 0 or duration(seg) <= 0:
                        raise SystemExit(f"render failed: part {i} exited {retry.exitcode} on CPU fallback")
                else:
                    raise SystemExit(f"render failed: worker {i} exited {pr.exitcode}")
        lst = tmp / "parts.txt"
        lst.write_text("".join(f"file '{q.as_posix()}'\n" for q in parts), encoding="utf-8")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out)],
            check=True, creationflags=NO_WINDOW,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    check_length(out, dur)
    if cues:
        out.with_suffix(".cues.json").write_text(json.dumps(cues, indent=1), encoding="utf-8")
    if timeline is not None:
        out.with_suffix(".timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
    if cards is not None:
        out.with_suffix(".cards.json").write_text(json.dumps(cards), encoding="utf-8")
    print(f"film {out} {dur:.2f} s, {n} frames at {fps} fps, {len(cues)} cues ({enc[1]})")
    return dur
