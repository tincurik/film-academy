import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from academy import gate, join, notes, project, render, shots, watch  # noqa: E402
from academy.util import duration  # noqa: E402


def lavfi(path, src, d=2):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"{src}{':' if '=' in src else '='}s=320x180:r=30:d={d}",
         "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
class Gate(unittest.TestCase):
    def test_static_film_measures_static_and_moving_film_does_not(self):
        with tempfile.TemporaryDirectory() as td:
            still, moving = Path(td) / "still.mp4", Path(td) / "moving.mp4"
            lavfi(still, "color=c=0x336699")
            lavfi(moving, "testsrc2", 3)
            s, m = gate.measure(still), gate.measure(moving)
            self.assertGreater(s["static_share"], 0.9)
            self.assertLess(m["static_share"], 0.5)

    def test_precheck_stops_a_more_static_cut(self):
        prev = {"mean_shot_s": 2.0, "cuts": 10, "cuts_how": "timeline", "static_share": 0.2, "words_per_card": 5}
        worse = dict(prev, static_share=0.5)
        fails, _ = gate.precheck(worse, prev)
        self.assertTrue(any("more static" in f for f in fails))
        self.assertEqual(gate.precheck(prev, prev)[0], [])

    def test_slower_is_a_stop_only_with_enough_cuts(self):
        prev = {"mean_shot_s": 2.0, "cuts": 10, "cuts_how": "timeline", "static_share": 0.2, "words_per_card": 5}
        slow = dict(prev, mean_shot_s=3.0)
        self.assertTrue(gate.precheck(slow, prev)[0])
        few = dict(slow, cuts=3, cuts_how="scene detector")
        self.assertFalse(gate.precheck(few, dict(prev, cuts=3, cuts_how="scene detector"))[0])

    def test_burst_of_tiny_shots_stops(self):
        t = [i * 0.4 for i in range(1, 14)]
        m = {"cuts": len(t), "cut_times": t, "seconds": 6.0}
        self.assertTrue(gate.cut_checks(m)[0])
        ok = {"cuts": 9, "cut_times": [i * 1.5 for i in range(1, 10)], "seconds": 15.0}
        self.assertEqual(gate.cut_checks(ok)[0], [])

    def test_ref_rank_summary(self):
        new = {"static_share": 0.10, "mean_shot_s": 1.8}
        refs = [{"static_share": 0.20, "mean_shot_s": 1.5}, {"static_share": 0.30, "mean_shot_s": 2.4}]
        txt = gate.ref_rank_summary(new, refs)
        self.assertIn("static rank #1/3", txt)
        self.assertIn("pace rank #2/3", txt)


class Notes(unittest.TestCase):
    def test_note_must_be_ticked_per_exact_file(self):
        with tempfile.TemporaryDirectory() as td:
            store, film = Path(td) / "n.json", Path(td) / "f.mp4"
            film.write_bytes(b"one")
            nid = notes.add(store, "the opening is too slow", "owner, today")
            self.assertEqual(len(notes.unticked(store, film)), 1)
            with self.assertRaises(SystemExit):
                notes.tick(store, nid, film, "somewhere")
            notes.tick(store, nid, film, "0:02")
            self.assertEqual(notes.unticked(store, film), [])
            film.write_bytes(b"two")
            self.assertEqual(len(notes.unticked(store, film)), 1)
            self.assertEqual(json.loads(store.read_text())["notes"][0]["words"], "the opening is too slow")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
class Join(unittest.TestCase):
    def test_join_overlaps_by_the_dissolve_and_moves_cues(self):
        with tempfile.TemporaryDirectory() as td:
            a, b, out = Path(td) / "a.mp4", Path(td) / "b.mp4", Path(td) / "o.mp4"
            lavfi(a, "testsrc2", 2)
            lavfi(b, "testsrc2", 2)
            b.with_suffix(".cues.json").write_text(json.dumps([{"t": 0.5, "sfx": "click"}]))
            join.join([a, b], out, 0.5)
            self.assertAlmostEqual(duration(out), 3.5, delta=0.1)
            self.assertAlmostEqual(json.loads(out.with_suffix(".cues.json").read_text())[0]["t"], 2.0, places=2)


class Shots(unittest.TestCase):
    def test_valid_typed_shot_list_passes(self):
        rows = [
            {"id": "s01", "type": "MOTION", "a": 0, "b": 4, "words": "Plan your week."},
            {"id": "s02", "type": "REAL-UI", "a": 4, "b": 10, "words": "One tap"},
            {"id": "s03", "type": "OMNI", "a": 10, "b": 14, "omni": {"prompt": "warm sunlit desk with ceramic mug"}},
            {"id": "s04", "type": "HYBRID", "a": 14, "b": 18, "layer": "REAL-UI modal", "omni": {"prompt": "soft rain on glass"}},
            {"id": "s05", "type": "MOTION", "a": 18, "b": 22, "words": "acme.example"},
        ]
        errs, warns = shots.check(rows)
        self.assertEqual(errs, [])
        self.assertEqual(warns, [])

    def test_omni_rejects_words_numbers_and_bad_duration(self):
        rows = [
            {"id": "s01", "type": "OMNI", "a": 0, "b": 2, "words": "Hello", "omni": {"prompt": "show 40% metric"}},
            {"id": "s02", "type": "HYBRID", "a": 2, "b": 6, "omni": {"prompt": "ocean waves"}},
        ]
        errs, _ = shots.check(rows)
        self.assertTrue(any("words on screen" in e for e in errs))
        self.assertTrue(any("quoted text or numbers" in e for e in errs))
        self.assertTrue(any("must be 3-10 s" in e for e in errs))
        self.assertTrue(any("missing `layer`" in e for e in errs))

    def test_warns_above_40_pct_generated(self):
        rows = [
            {"id": "s01", "type": "OMNI", "a": 0, "b": 6, "omni": {"prompt": "ocean horizon at dusk"}},
            {"id": "s02", "type": "MOTION", "a": 6, "b": 10, "words": "Acme"},
        ]
        errs, warns = shots.check(rows)
        self.assertEqual(errs, [])
        self.assertTrue(any("generated" in w for w in warns))


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
class WatchAndRender(unittest.TestCase):
    def test_watch_catches_held_still_and_writes_report(self):
        with tempfile.TemporaryDirectory() as td:
            still = Path(td) / "still.mp4"
            out_dir = Path(td) / "watch"
            lavfi(still, "color=c=0x225588", 3)
            rep = watch.watch(still, out_dir=out_dir)
            self.assertGreaterEqual(rep["material"], 1)
            self.assertTrue(any(d["kind"] == "still" for d in rep["defects"]))
            self.assertTrue((out_dir / "still.watch.md").exists())
            self.assertTrue((out_dir / "still.watch.json").exists())

    def test_watch_audio_gap_and_clipping(self):
        import numpy as np
        sr = watch.SR
        t = np.linspace(0, 5.0, sr * 5, endpoint=False, dtype=np.float32)
        sig = 0.25 * np.sin(2 * np.pi * 220 * t)
        sig[int(2.0 * sr):int(2.6 * sr)] = 0.0  # 0.6 s dropout
        sig[int(4.0 * sr):int(4.05 * sr)] = 1.0  # clipped samples
        defs = watch.sound_defects(sig, 5.0)
        kinds = {d["kind"] for d in defs}
        self.assertIn("audio-gap", kinds)
        self.assertIn("clipping", kinds)

    def test_render_check_length_fails_on_truncation(self):
        with tempfile.TemporaryDirectory() as td:
            clip = Path(td) / "clip.mp4"
            lavfi(clip, "testsrc2", 2)
            self.assertAlmostEqual(render.check_length(clip, 2.0), 2.0, delta=0.2)
            with self.assertRaises(SystemExit):
                render.check_length(clip, 8.0)

    def test_mix_sfx_only_preserves_full_video_duration(self):
        from academy import mix, placeholder_audio
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            clip, out, sfx = td / "clip.mp4", td / "out.mp4", td / "sfx"
            lavfi(clip, "testsrc2", 4)
            placeholder_audio.sfx(sfx)
            mix.mix(clip, out, {"bpm": 120, "beats_per_bar": 4, "music": [], "hits": []}, None, str(sfx), [{"t": 0.5, "sfx": "click", "db": -6}])
            self.assertAlmostEqual(duration(out), 4.0, delta=0.15)


class Project(unittest.TestCase):
    def test_new_writes_the_project_and_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "acme"
            a = Namespace(
                name="Acme", promise="Plan your week in one tap.", hook=None, tagline=None,
                points="Inbox=cleared|Calendar=synced", slam=None, number="40%", number_label="less email",
                action=None, url="acme.example", accent="#f5a524", dir=str(d), music=None, drop_bar=None,
                no_music=True, recording=None, rec_seconds=6,
            )
            project.new(a)
            cfg = json.loads((d / "film.json").read_text())
            plan = json.loads((d / "plan.json").read_text())
            self.assertEqual(cfg["hook"], ["Plan your week", "in one tap."])
            self.assertEqual(cfg["points"], [["Inbox", "cleared"], ["Calendar", "synced"]])
            self.assertEqual(cfg["number"]["value"], 40.0)
            self.assertEqual(plan["music_mode"], "none")
            self.assertTrue((d / "film.html").exists() and (d / "plan.json").exists())
            with self.assertRaises(SystemExit):
                project.new(a)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg needed")
    def test_import_recording_makes_frames_and_updates_the_config(self):
        with tempfile.TemporaryDirectory() as td:
            rec, d = Path(td) / "rec.mp4", Path(td) / "p"
            lavfi(rec, "testsrc2", 3)
            project.new(Namespace(
                name="A", promise="Do it fast.", hook=None, tagline=None, points=None, slam=None,
                number=None, number_label=None, action=None, url=None, accent="#f5a524", dir=str(d),
                music=None, drop_bar=None, no_music=False, recording=None, rec_seconds=6,
            ))
            project.import_recording(rec, d, seconds=2)
            r = json.loads((d / "film.json").read_text())["recording"]
            self.assertEqual(r["n"], 60)
            self.assertEqual(r["bars"], 1)
            self.assertTrue((d / "assets" / "app" / "00060.jpg").exists())


if __name__ == "__main__":
    unittest.main()
