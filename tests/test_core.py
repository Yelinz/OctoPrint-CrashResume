import hashlib
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from octoprint_crashresume import core

GC = """G90
M83
M104 S200
M140 S60
G1 X10 Y10 Z0.2 F3000
G1 X20 Y10 E1.5
G1 X20 Y20 E1.5
M106 S255
G1 X10 Y20 E1.5
G1 X10 Y10 E1.5
G1 Z0.4
G1 X30 Y30 E2
"""
TEMPS_OK = (199.5, 200.0, 59.8, 60.0)


def write(path, text):
    with open(path, "w") as fh:
        fh.write(text)


class Parser(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(core.parse_command("G1X10E5"), ("G1", {"X": 10.0, "E": 5.0}))
        self.assertEqual(core.parse_command("G00 X5"), ("G0", {"X": 5.0}))
        self.assertEqual(core.parse_command("G1 X+5 Y-.5 ; c"), ("G1", {"X": 5.0, "Y": -0.5}))
        self.assertEqual(core.parse_command("g1 x1")[0], "G1")
        self.assertEqual(core.parse_command("   ; only comment"), (None, {}))
        self.assertTrue(core.parse_command("G")[0].startswith("?"))
        self.assertEqual(core.parse_command("T0")[0], "T0")

    def test_sim_modes(self):
        s = core.Sim()
        for l in ["G1 X10 E1", "M83", "G1 X20 E1", "G1 X30 E1", "G91", "G1 X-5", "G90", "G92 E0"]:
            s.apply(l)
        self.assertEqual(s.state()["xyze"], (25.0, 0.0, 0.0, 0.0))

    def test_sim_relative_e_accumulates(self):
        s = core.Sim()
        for l in GC.splitlines():
            s.apply(l)
        self.assertAlmostEqual(s.pos["E"], 8.0)
        self.assertEqual((s.fan, s.hotend, s.bed), (255, 200, 60))

    def test_parse_replies(self):
        self.assertEqual(core.parse_m114("X:20.00 Y:10.00 Z:0.20 E:3.00 Count X: 1"), (20, 10, 0.2, 3))
        self.assertEqual(core.parse_temps("ok T:199.8 /200.0 B:59.9 /60.0 @:1"), (199.8, 200.0, 59.9, 60.0))
        self.assertEqual(core.parse_temps("T0:199.8 /200.0 B:59.9 /60.0")[1], 200.0)

    def test_barriers_and_unknown(self):
        s = core.Sim()
        for l in ["M600", "G28", "G10", "M486 S1", 'M486 A"x"', "M486 P1", "G99", "M9999", "G21"]:
            s.apply(l)
        self.assertEqual(s.barriers, 4)
        self.assertEqual(s.unknown, {"G99", "M9999"})


class Decide(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.gc = os.path.join(self.d, "a.gcode")
        write(self.gc, GC)
        self.ends, p = [], 0
        for l in GC.splitlines(True):
            p += len(l.encode())
            self.ends.append(p)

    def journal(self, upto, gcfile=None):
        jp = os.path.join(self.d, "j.jsonl")
        if os.path.exists(jp):
            os.remove(jp)
        j = core.Journal(jp)
        j.write(t="h", file=self.gc)
        for i in range(upto):
            j.write(t="s", l=i + 1, p=self.ends[i])
        j.close()
        jr = core.read_journal(jp)
        st, unk = core.simulate_candidates(gcfile or self.gc, [p for _, p in jr["sent"]])
        return jr, st, unk

    def test_picks_executed_line(self):
        jr, st, unk = self.journal(8)
        r = core.decide(jr, (20, 20, 0.2, 3.0), TEMPS_OK, st, unknown=unk)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["lineno"], 7)
        self.assertEqual(r["pos"], self.ends[6])

    def test_earliest_match_blocked_by_mode_change(self):
        text = GC.replace("M106 S255\n", "G91\nG90\n")
        write(self.gc, text)
        self.ends, p = [], 0
        for l in text.splitlines(True):
            p += len(l.encode())
            self.ends.append(p)
        jr, st, unk = self.journal(9)
        r = core.decide(jr, (20, 20, 0.2, 3.0), TEMPS_OK, st, unknown=unk)
        self.assertFalse(r["ok"])
        self.assertIn("positioning mode", r["reason"])

    def test_barrier_between_refuses_but_earlier_barrier_does_not(self):
        text = GC.replace("M106 S255\n", "M600\n")
        write(self.gc, text)
        self.ends, p = [], 0
        for l in text.splitlines(True):
            p += len(l.encode())
            self.ends.append(p)
        jr, st, unk = self.journal(8)
        r = core.decide(jr, (20, 20, 0.2, 3.0), TEMPS_OK, st, unknown=unk)
        self.assertFalse(r["ok"])
        self.assertIn("must not be replayed", r["reason"])
        jr, st, unk = self.journal(12)
        r = core.decide(jr, (30, 30, 0.4, 8.0), TEMPS_OK, st, unknown=unk)
        self.assertTrue(r["ok"], r)

    def test_refusals(self):
        jr, st, unk = self.journal(8)
        pos = (20, 20, 0.2, 3.0)
        self.assertFalse(core.decide(jr, (99, 99, 9, 9), TEMPS_OK, st)["ok"])
        self.assertFalse(core.decide(jr, pos, None, st)["ok"])
        self.assertFalse(core.decide(jr, None, TEMPS_OK, st)["ok"])
        self.assertFalse(core.decide(jr, pos, (199, 0, 59, 60), st)["ok"])
        self.assertFalse(core.decide(jr, pos, (199, 200, 59, 0), st)["ok"])
        self.assertFalse(core.decide(jr, pos, (120, 200, 59, 60), st)["ok"])
        self.assertFalse(core.decide(jr, pos, (199.5, 200, 20, 60), st)["ok"])
        self.assertFalse(core.decide(jr, pos, TEMPS_OK, st, unknown={"G99"})["ok"])
        r = core.decide(jr, pos, TEMPS_OK, st, max_gap=10, now=jr["last_ts"] + 60)
        self.assertFalse(r["ok"])
        self.assertIn("stood still", r["reason"])


class JournalFiles(unittest.TestCase):
    def test_torn_record_then_append_end(self):
        d = tempfile.mkdtemp()
        jp = os.path.join(d, "1.jsonl")
        j = core.Journal(jp)
        j.write(t="h", name="x")
        j.write(t="s", l=1, p=5)
        j.close()
        with open(jp, "a") as fh:
            fh.write('{"t":"s","l":2,"p"')
        self.assertEqual(core.read_journal(jp)["sent"], [(1, 5)])
        self.assertIsNotNone(core.find_unfinished(d))
        core.append_record(jp, t="e", why="discarded")
        self.assertIsNone(core.find_unfinished(d))

    def test_tail_read_of_large_journal(self):
        d = tempfile.mkdtemp()
        jp = os.path.join(d, "1.jsonl")
        j = core.Journal(jp)
        j.write(t="h", name="big")
        j.write(t="sha", sha256="ab")
        for i in range(1, 200001):
            j.write(t="s", l=i, p=i * 10)
        j.close()
        self.assertGreater(os.path.getsize(jp), 5_000_000)
        r = core.read_journal(jp)
        self.assertEqual(r["header"]["name"], "big")
        self.assertEqual(r["sha"], "ab")
        self.assertEqual(r["sent"][-1], (200000, 2000000))
        self.assertLess(len(r["sent"]), 10000)

    def test_failed_marker_is_not_final(self):
        d = tempfile.mkdtemp()
        jp = os.path.join(d, "1.jsonl")
        j = core.Journal(jp)
        j.write(t="h", name="x")
        j.write(t="s", l=1, p=5)
        j.write(t="x", why="failed")
        j.close()
        self.assertIsNotNone(core.find_unfinished(d))


class ProbeMapping(unittest.TestCase):
    def long_journal(self, lines=20000, n0=1):
        d = tempfile.mkdtemp()
        jp = os.path.join(d, "1.jsonl")
        j = core.Journal(jp)
        j.write(t="h", name="big")
        for i in range(lines):
            j.write(t="s", l=i + 1, p=(i + 1) * 10, n=n0 + i)
        j.close()
        return core.read_journal(jp)

    def test_stale_small_n_does_not_map_into_the_start_gcode(self):
        jr = self.long_journal()
        self.assertGreater(len(jr["sent_n"]), 100)
        self.assertLess(len(jr["sent_n"]), 20000)
        self.assertIsNone(core.probe_target(jr, 37))
        self.assertIsNone(core.probe_target(jr, 5000))
        self.assertEqual(core.probe_target(jr, 20000)[0], 20000)
        self.assertEqual(core.probe_target(jr, 20002)[0], 20000)
        self.assertIsNone(core.probe_target(jr, 20010))

    def test_restarted_n_or_unnumbered_lines_disable_probe(self):
        base = dict(sent_n=[(5, 1, 10), (6, 2, 20), (3, 3, 30)])
        self.assertIsNone(core.probe_target(base, 3))
        base = dict(sent_n=[(5, 1, 10), (None, 2, 20)])
        self.assertIsNone(core.probe_target(base, 5))

    def test_last_line_needs_full_line_and_ignores_text_before_write(self):
        self.assertIsNone(core.parse_last_line("Last Line: 12"))
        self.assertEqual(core.parse_last_line("Last Line: 1234\n"), 1234)
        chunks = [
            b"Error:x, Last Line: 777\n",
            b"",
            b"Error:Line Number is not Last Line Number+1, Last Line: 12",
            b"34\nResend: 1235\nok\n",
        ]

        class Ser:
            def __init__(s):
                s.w = False

            def reset_input_buffer(s):
                pass

            def write(s, b):
                s.w = True

            def read(s, n):
                return chunks.pop(0) if chunks and (s.w or len(chunks) == 4) else b""

            def close(s):
                pass

        r = core.probe_serial(lambda: Ser(), timeout=3)
        self.assertEqual(r["n"], 1234)

    def test_reset_banner_variants(self):
        for banner in (b"start\n", b"\x00\xffstart\n"):
            chunks = [banner, b"Last Line: 0\nResend: 1\nok\n"]
            ser = mock.Mock()
            ser.read.side_effect = lambda n: chunks.pop(0) if chunks else b""
            self.assertTrue(core.probe_serial(lambda: ser, timeout=2)["reset"], banner)

    def test_next_line_end_skips_blank_and_comment_lines(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "a.gcode")
        write(p, "G1 X1\n\n; c\n   \nG1 X2 ; z\nG1 X3\n")
        self.assertEqual(core.next_line_end(p, 6), len("G1 X1\n\n; c\n   \nG1 X2 ; z\n"))
        self.assertIsNone(core.next_line_end(p, os.path.getsize(p)))

    def test_check_temps(self):
        st = dict(hotend=200.0, bed=60.0)
        self.assertIsNone(core.check_temps((199, 200, 59, 60), st))
        self.assertIn("cooled", core.check_temps((150, 200, 59, 60), st))
        self.assertIn("bed target", core.check_temps((199, 200, 59, 0), st))


class Round3Core(unittest.TestCase):
    def test_sim_details(self):
        s = core.Sim()
        for l in ["M109 R190", "M190 R50", "\ufeffG1 X5", "M84 S600", "M18", "M83", "G1 E1", "G1 E-0.5", "G1 E0.5"]:
            s.apply(l)
        self.assertEqual((s.hotend, s.bed, s.pos["X"]), (190, 50, 5))
        self.assertEqual(s.barriers, 2)
        self.assertAlmostEqual(s.ext, 1.5)

    def test_fingerprint_detects_invalid_utf8(self):
        d = tempfile.mkdtemp()
        a, b = os.path.join(d, "a"), os.path.join(d, "b")
        open(a, "wb").write("G1 X1 ; ä\n".encode())
        open(b, "wb").write(b"G1 X1 ; \xe4\n")
        self.assertTrue(core.file_fingerprint(a)[1])
        self.assertFalse(core.file_fingerprint(b)[1])
        self.assertEqual(core.file_fingerprint(a)[0], hashlib.sha256(open(a, "rb").read()).hexdigest())

    def _run(self, text, upto_lines, observed, next_pos=False):
        d = tempfile.mkdtemp()
        gc = os.path.join(d, "a.gcode")
        write(gc, text)
        ends, p = [], 0
        for l in text.splitlines(True):
            p += len(l.encode())
            ends.append(p)
        jp = os.path.join(d, "j.jsonl")
        j = core.Journal(jp)
        j.write(t="h")
        for i in range(upto_lines):
            j.write(t="s", l=i + 1, p=ends[i])
        j.close()
        jr = core.read_journal(jp)
        if next_pos:
            jr["next_pos"] = ends[upto_lines]
        offs = [p for _, p in jr["sent"]] + ([jr["next_pos"]] if next_pos else [])
        st, unk = core.simulate_candidates(gc, offs)
        return core.decide(jr, observed, TEMPS_OK, st, unknown=unk), ends

    def test_extrusion_loop_back_to_start_is_refused(self):
        text = "G90\nM83\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2\nG1 X20 Y10 E1\nG1 X20 Y20 E1\nG1 X10 Y20 E1\nG1 X10 Y10 E-3\n"
        r, _ = self._run(text, 9, (10, 10, 0.2, 0.0))
        self.assertFalse(r["ok"])
        self.assertIn("extrusion happens", r["reason"])

    START = "M140 S60\nM104 S200\nG28\nG90\nM83\nM190 S60\nM109 S200\n"
    BODY = "G1 X10 Y10 Z0.2\nG1 X20 Y10 E1\nG1 X20 Y20 E1\nG1 X10 Y20 E1\n"
    END = "G1 X0 Y0 Z10\nM84\n"

    def test_m84_in_the_end_gcode_does_not_block_a_crash_during_the_print(self):
        for upto, observed in ((9, (20, 10, 0.2, 1.0)), (10, (20, 20, 0.2, 2.0)), (11, (10, 20, 0.2, 3.0))):
            r, ends = self._run(self.START + self.BODY + self.END, upto, observed)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["pos"], ends[upto - 1])

    def test_crash_after_the_end_gcode_names_the_command_and_line(self):
        r, _ = self._run(self.START + self.BODY + self.END, 13, (0, 0, 10, 3.0))
        self.assertFalse(r["ok"])
        self.assertIn("M84 (line 13)", r["reason"])

    def test_crash_while_heating_says_nothing_was_printed(self):
        for observed in ((0, 0, 0, 0), (0, 0, 10, 0)):
            r, _ = self._run(self.START + self.BODY + self.END, 7, observed)
            self.assertFalse(r["ok"])
            self.assertIn("nothing had been printed yet", r["reason"])

    def test_restarted_printer_is_named_instead_of_a_command(self):
        for body in (self.BODY, self.BODY * 30):
            text = self.START + body + self.END
            r, _ = self._run(text, len(text.splitlines()) - 2, (0, 0, 0, 0))
            self.assertFalse(r["ok"])
            self.assertIn("lost its position", r["reason"])

    def test_next_unjournalled_line_is_a_position_candidate(self):
        text = "G90\nM83\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2\nG1 X20 Y10 E1\nM600\nG1 X30 Y10 E1\n"
        r, _ = self._run(text, 6, (20, 10, 0.2, 1.0), next_pos=True)
        self.assertFalse(r["ok"])
        self.assertIn("must not be replayed", r["reason"])
        r, ends = self._run(text, 6, (30, 10, 0.2, 2.0), next_pos=False)
        self.assertFalse(r["ok"])
        r, ends = self._run(text.replace("M600\n", "M106 S255\n"), 6, (20, 10, 0.2, 1.0), next_pos=True)
        self.assertTrue(r["ok"], r)
        text2 = "G90\nM83\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2\nG1 X20 Y10 E1\nG1 X30 Y10 E1\n"
        r, _ = self._run(text2, 6, (20, 10, 0.2, 1.0), next_pos=True)
        self.assertTrue(r["ok"], r)


class Round4Core(unittest.TestCase):
    def test_last_ts_is_the_last_sent_line_not_the_x_marker(self):
        d = tempfile.mkdtemp()
        jp = os.path.join(d, "1.jsonl")
        with open(jp, "w") as fh:
            fh.write(
                json.dumps(dict(t="h", ts=900))
                + "\n"
                + json.dumps(dict(t="s", l=1, p=5, ts=1000))
                + "\n"
                + json.dumps(dict(t="x", why="failed", ts=1150))
                + "\n"
            )
        self.assertEqual(core.read_journal(jp)["last_ts"], 1000)

    def test_probe_path_with_two_candidates_refuses_on_extrusion_difference(self):
        text = "G90\nM83\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2\nG1 X20 Y10 E1\nG1 X20 Y10 E0.02\n"
        d = tempfile.mkdtemp()
        gc = os.path.join(d, "a.gcode")
        write(gc, text)
        ends, p = [], 0
        for l in text.splitlines(True):
            p += len(l.encode())
            ends.append(p)
        jr = dict(
            header={},
            sent=[(i + 1, e) for i, e in enumerate(ends[:6])],
            sent_n=[(100 + i, i + 1, e) for i, e in enumerate(ends[:6])],
            last_ts=time.time(),
            next_pos=ends[6],
        )
        st, _ = core.simulate_candidates(gc, ends)
        r = core.decide(jr, (20, 10, 0.2, 1.02), TEMPS_OK, st, probe=dict(n=106, reset=False))
        self.assertFalse(r["ok"])
        self.assertIn("one line behind", r["reason"])


class Assisted(unittest.TestCase):
    """Learnings from the real rescue: heaters time out (10 min), steppers release, baud was 250000."""

    def sim(self, text):
        sm = core.Sim()
        for l in text.splitlines():
            sm.apply(l)
        return sm

    def test_retraction_tracking(self):
        sm = self.sim("M83\nG1 X10 Y10 E1")
        self.assertEqual(sm.ret, 0.0)
        sm.apply("G1 E-.8")
        self.assertAlmostEqual(sm.ret, -0.8)
        sm.apply("G1 X20 Y20")
        self.assertAlmostEqual(sm.ret, -0.8)
        sm.apply("G1 E.8")
        self.assertAlmostEqual(sm.ret, 0.0)
        sm.apply("G1 E-.8")
        sm.apply("G1 X30 E1")
        self.assertEqual(sm.ret, 0.0)
        sm.apply("G1 X40 E-.5")
        self.assertAlmostEqual(sm.ret, -0.5)

    def test_accel_and_jerk_keep_last_line_per_signature(self):
        sm = self.sim("M204 P500 R1000 T500\nM204 S300\nM204 S500 ; c\nM205 X8 Y8\nM205 X5 Y5\nM73 P5 R9")
        st = sm.state()
        self.assertEqual(st["accel"], ["M204 P500 R1000 T500", "M204 S500"])
        self.assertEqual(st["jerk"], ["M205 X5 Y5"])
        self.assertEqual(st["m73"], "M73 P5 R9")

    def scan(self, lines, last, obs, **kw):
        gc = os.path.join(tempfile.mkdtemp(), "a.gcode")
        write(gc, "\n".join(lines) + "\n")
        ends, n = [], 0
        for l in lines:
            n += len(l) + 1
            ends.append(n)
        sent = [(i + 1, ends[i]) for i in range(last + 1)]
        s = core.scan_position(gc, sent, obs, **kw)
        j = dict(sent=sent, sent_n=[], last_ts=None)
        states, _ = core.simulate_candidates(gc, [p for _, p in sent])
        return ends, s, core.decide(j, obs, (200, 200, 0, 0), states, require_probe=True, scan=s)

    WALK = ["G90", "M83", "M104 S200"] + ["G1 X%d Y10 Z1 E1" % x for x in range(10, 60)]

    def test_scan_finds_lines_the_journal_lost(self):
        ends, s, d = self.scan(self.WALK, 10, (40.0, 10.0, 1.0, 31.0))
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["pos"], ends[33])
        self.assertEqual(d["lineno"], 34)
        self.assertTrue(d["warnings"])

    def test_scan_refuses_out_of_range_ambiguous_and_barriers(self):
        obs = (40.0, 10.0, 1.0, 31.0)
        self.assertIn("fits no line", self.scan(self.WALK, 10, obs, ahead=5)[2]["reason"])
        twice = self.WALK[:34] + ["G1 X80", "G1 X40"] + self.WALK[34:]
        self.assertIn("more than one", self.scan(twice, 10, obs)[2]["reason"])
        close = self.WALK[:34] + ["G1 X80 E0.1", "G1 X40"] + self.WALK[34:]
        self.assertIn("more than one", self.scan(close, 10, obs)[2]["reason"])
        for at in (20, 34):
            w = self.WALK[:at] + ["M600"] + self.WALK[at:]
            self.assertIn("must not be replayed", self.scan(w, 10, obs)[2]["reason"])
        self.assertIn("does not know", self.scan(self.WALK[:20] + ["G5 X1"] + self.WALK[20:], 10, obs)[2]["reason"])

    def test_scan_starts_at_the_first_line_of_a_still_stretch(self):
        w = self.WALK[:34] + ["M106 S128", "M73 P5 R9"] + self.WALK[34:]
        ends, s, d = self.scan(w, 10, (40.0, 10.0, 1.0, 31.0))
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["pos"], ends[33])

    def area(self, *boxes, tall=None):
        cells = {(x, y) for a, b, c, d in boxes for x in range(a, b) for y in range(c, d)}
        return dict(
            xmin=min(b[0] for b in boxes),
            xmax=max(b[1] for b in boxes),
            ymin=min(b[2] for b in boxes),
            ymax=max(b[3] for b in boxes),
            zmax=30.0,
            cells=cells,
            tall=tall,
        )

    def test_survey_follows_arcs_and_separates_tall_from_low(self):
        gc = os.path.join(tempfile.mkdtemp(), "a.gcode")
        head = "G90\nM83\nG1 X2 Y10 Z0.28\nG1 X2 Y190 E15\nG1 X100 Y100 Z5\n"
        write(gc, head + "G3 X120 Y100 I10 J0 E1\n" + "G1 X150 Y100 E1\n")
        a = core.survey(gc, len(head) + len("G3 X120 Y100 I10 J0 E1\n"))
        self.assertAlmostEqual(a["ymin"], 10, places=3)
        self.assertAlmostEqual(a["tall"][2], 90, delta=0.1)
        self.assertAlmostEqual(a["tall"][1], 120, places=3)
        self.assertIn((140, 100), a["cells"])
        self.assertIn((2, 100), a["cells"])
        self.assertGreater(a["tall"][0], 90)

    def test_choose_strip_keeps_head_and_file_clear(self):
        bed = (220.0, 220.0, 250.0)
        part = (90, 150, 60, 160)
        a = self.area(part, (2, 3, 10, 190), tall=part)
        s = core.choose_strip(a, bed, 10.0, 20.0)
        self.assertEqual(s[0][0], 7.0)
        for h, area, why in (
            (25.1, a, "beam"),
            (10.0, self.area((40, 180, 40, 180), tall=(40, 180, 40, 180)), "shroud"),
            (10.0, self.area((0, 220, 0, 220)), "no free bed"),
            (10.0, dict(xmin=1, xmax=2), "no survey"),
        ):
            self.assertIsNone(core.choose_strip(area, bed, h, 20.0), why)

    def test_choose_strip_random_geometry(self):
        import random

        rnd, found = random.Random(3), 0
        for _ in range(300):
            x, y = rnd.randint(5, 180), rnd.randint(5, 180)
            part = (x, rnd.randint(x + 5, 215), y, rnd.randint(y + 5, 215))
            a = self.area(part, (2, 3, 10, 190), tall=part)
            s = core.choose_strip(a, (220.0, 220.0, 250.0), 10.0, 20.0)
            if not s:
                continue
            found += 1
            for t in range(101):
                for off in (0, 1):
                    px = s[0][0] + (s[1][0] - s[0][0]) * t / 100 + s[2][0] * off
                    py = s[0][1] + (s[1][1] - s[0][1]) * t / 100 + s[2][1] * off
                    self.assertTrue(5 <= px <= 215 and 5 <= py <= 215)
                    dx, dy = max(part[0] - px, px - part[1], 0), max(part[2] - py, py - part[3], 0)
                    self.assertGreaterEqual((dx * dx + dy * dy) ** 0.5, 50 - 1e-6)
                    self.assertFalse(2 <= px <= 3 and 10 <= py <= 190)
        self.assertGreater(found, 50)

    def test_preamble_prints_a_purge_line_and_ends_in_the_same_state(self):
        part = (90, 150, 60, 160)
        a = self.area(part, (2, 3, 10, 190), tall=part)
        st = self.state(xyze=(100.0, 100.0, 10.0, 12.0), zext=10.0)
        r = core.build_preamble(st, (100.0, 100.0, 10.0, 12.0), a, purge=20, purge_feed=50)
        self.assertTrue(r["strip"])
        sim = core.Sim()
        sim.pos.update(X=100.0, Y=100.0, Z=10.0, E=0.0)
        sim.abs_e = False
        e, low = 0.0, []
        for l in r["lines"]:
            before = dict(sim.pos)
            sim.apply(l)
            cmd, p = core.parse_command(l)
            if cmd == "G1":
                d = sim.pos["E"] - before["E"]
                e += d
                moved = ((sim.pos["X"] - before["X"]) ** 2 + (sim.pos["Y"] - before["Y"]) ** 2) ** 0.5
                if min(sim.pos["Z"], before["Z"]) < 10.0:
                    low.append((sim.pos["X"], sim.pos["Y"]))
                if d > 0 and moved > 0:
                    self.assertLessEqual(d / (moved / p["F"]), 50 + 0.01)
        self.assertAlmostEqual(e, 20.0, places=3)
        self.assertTrue(low and all(x < 40 for x, _ in low))
        self.assertEqual([round(sim.pos[k], 3) for k in "XYZ"], [100.0, 100.0, 10.0])
        off = core.build_preamble(st, (100.0, 100.0, 10.0, 12.0), a, purge_line=False)
        self.assertIsNone(off["strip"])
        self.assertIn("G4 P3000", off["lines"])

    def test_survey_uses_only_extruding_moves(self):
        d = tempfile.mkdtemp()
        gc = os.path.join(d, "a.gcode")
        write(gc, "M83\nG1 X200 Y200\nG1 X20 Y30 Z.2\nG1 X50 Y30 E1\nG1 X50 Y80 E1\nG1 X5 Y5\n")
        e = core.survey(gc)
        self.assertEqual((e["xmin"], e["xmax"], e["ymin"], e["ymax"]), (20, 50, 30, 80))
        write(gc, "G1 X5 Y5\n")
        self.assertIsNone(core.survey(gc))

    def test_park_prefers_right_then_other_sides_and_can_fail(self):
        bed = (220, 220, 250)
        self.assertEqual(core.choose_park(dict(xmin=20, xmax=100, ymin=20, ymax=100), bed)[:2], (110, 60))
        self.assertEqual(core.choose_park(dict(xmin=30, xmax=214, ymin=20, ymax=100), bed)[:2], (20, 60))
        self.assertEqual(core.choose_park(dict(xmin=10, xmax=214, ymin=30, ymax=100), bed)[:2], (112, 20))
        self.assertIsNone(core.choose_park(dict(xmin=6, xmax=214, ymin=6, ymax=214), bed))

    def state(self, **kw):
        st = dict(
            xyze=(50.0, 60.0, 33.0, 12.0),
            abs_xyz=True,
            abs_e=False,
            hotend=210.0,
            bed=50.0,
            fan=255.0,
            flow=100.0,
            speed=100.0,
            feed=1200.0,
            barriers=0,
            ext=0.0,
            ret=0.0,
            accel=["M204 S300"],
            jerk=["M205 X5 Y5"],
            m73="M73 P77 R214",
        )
        st.update(kw)
        return st

    EXT = dict(xmin=20, xmax=100, ymin=20, ymax=100, zmax=42)

    def test_preamble_order_and_contents(self):
        r = core.build_preamble(self.state(), (50.0, 60.0, 33.0, 12.0), self.EXT)
        L = r["lines"]
        self.assertEqual(L[0], "M73 P77 R214")
        self.assertLess(L.index("G1 Z15.00 F240"), L.index("M140 S50"))
        self.assertLess(L.index("G1 X110.000 Y60.000 F6000"), L.index("M140 S50"))
        self.assertLess(L.index("M190 S50"), L.index("M104 S210"))
        self.assertGreater(L.index("M140 S50", L.index("M109 S210")), L.index("M109 S210"))
        self.assertLess(L.index("M109 S210"), L.index("G1 E20 F150"))
        self.assertLess(L.index("G1 E20 F150"), L.index("G1 Z33.000 F240"))
        self.assertEqual(L[L.index("G1 Z33.000 F240") + 1], "G1 E0.8 F1200")
        self.assertTrue(any(l.startswith("G1 X110.000 Y60.000") for l in L))
        self.assertIn("M106 S255", L)
        self.assertIn("M204 S300", L)
        self.assertIn("G1 F1200", L)
        self.assertFalse(any(l.startswith(("G28", "G29")) for l in L))
        self.assertEqual(r["park"][:2], (110.0, 60.0))

    def test_preamble_respects_a_retracted_file_state(self):
        L = core.build_preamble(self.state(ret=-1.2), (50, 60, 33, 12), self.EXT)["lines"]
        self.assertIn("G1 E-1.2 F1200", L)
        self.assertNotIn("G1 E1.2 F1200", L)

    def test_preamble_restores_absolute_extruder_and_relative_xyz(self):
        L = core.build_preamble(self.state(abs_e=True, abs_xyz=False), (50, 60, 33, 12), self.EXT)["lines"]
        self.assertEqual(L[-3:], ["G91", "M82", "G92 E12.00000"])

    def test_preamble_cold_target_skips_heat_and_purge(self):
        L = core.build_preamble(self.state(hotend=0.0, bed=0.0, fan=0.0), (50, 60, 33, 12), None)["lines"]
        self.assertFalse(any(l.startswith(("M104", "M109", "M190", "M140")) for l in L))
        self.assertFalse(any(l.startswith("G1 E") for l in L))
        self.assertIn("M107", L)

    def test_preamble_refuses_when_unsafe(self):
        with self.assertRaises(ValueError):
            core.build_preamble(self.state(), (50, 60, 33, 12), dict(xmin=6, xmax=214, ymin=6, ymax=214, zmax=9))
        with self.assertRaises(ValueError):
            core.build_preamble(self.state(), (50, 60, 33, 12), None)
        with self.assertRaises(ValueError):
            core.build_preamble(self.state(), (50, 60, 249.5, 12), self.EXT)
        with self.assertRaises(ValueError):
            core.build_preamble(self.state(), (50, 60, 240.0, 12), self.EXT)

    class Marlin:
        def __init__(self, rel_xyz, rel_e, e):
            self.rel_xyz, self.rel_e, self.e, self.pushed = rel_xyz, rel_e, e, []

        def run(self, line):
            w = line.split(";")[0].split()
            if not w:
                return
            c = w[0]
            v = {t[0]: float(t[1:]) for t in w[1:] if len(t) > 1 and t[0] in "XYZEFSP"}
            if c == "G90":
                self.rel_xyz = self.rel_e = False
            elif c == "G91":
                self.rel_xyz = self.rel_e = True
            elif c == "M82":
                self.rel_e = False
            elif c == "M83":
                self.rel_e = True
            elif c == "G92" and "E" in v:
                self.e = v["E"]
            elif c in ("G0", "G1") and "E" in v:
                d = v["E"] if self.rel_e else v["E"] - self.e
                self.e = self.e + v["E"] if self.rel_e else v["E"]
                self.pushed.append(d)

    def test_preamble_leaves_the_machine_in_exactly_the_files_modes_and_never_makes_wild_e_moves(self):
        import itertools

        for abs_e, abs_xyz, start_rel, ret in itertools.product(
            (False, True), (True, False), (False, True), (0.0, -1.2)
        ):
            st = self.state(abs_e=abs_e, abs_xyz=abs_xyz, ret=ret, retract_len=0.8, xyze=(50.0, 60.0, 33.0, 12.0))
            r = core.build_preamble(st, (50, 60, 33.0, 12.0), self.EXT)
            m = self.Marlin(start_rel, start_rel, 163.18)
            for l in r["lines"]:
                m.run(l)
            tag = (abs_e, abs_xyz, start_rel, ret)
            self.assertEqual(m.rel_e, not abs_e, tag)
            self.assertEqual(m.rel_xyz, not abs_xyz, tag)
            if abs_e:
                self.assertAlmostEqual(m.e, 12.0, msg=str(tag))
            self.assertLessEqual(max(abs(d) for d in m.pushed), 20.0 + 1e-9, tag)
            want = 20.0 - (1.2 if ret < 0 else 0.0)
            self.assertAlmostEqual(sum(m.pushed), want, msg=str(tag))

    def test_g92_e_keeps_precision_and_big_retraction_refuses_and_zero_purge_still_parks(self):
        r = core.build_preamble(
            self.state(abs_e=True, xyze=(50.0, 60.0, 33.0, 12345.67891)), (50, 60, 33.0, 12), self.EXT
        )
        self.assertIn("G92 E12345.67891", r["lines"])
        with self.assertRaises(ValueError):
            core.build_preamble(self.state(ret=-9.0), (50, 60, 33.0, 12), self.EXT)
        r = core.build_preamble(self.state(), (50, 60, 33.0, 12), self.EXT, purge=0)
        L = r["lines"]
        self.assertLess(L.index("G1 X110.000 Y60.000 F6000"), L.index("M104 S210"))
        self.assertFalse(any(l.startswith("G1 E") for l in L))

    def test_preamble_unretract_uses_the_files_retract_length_and_aux_fan_off_is_ignored(self):
        r = core.build_preamble(self.state(retract_len=1.5), (50, 60, 33.0, 12), self.EXT)
        self.assertIn("G1 E-1.5 F1200", r["lines"])
        self.assertIn("G1 E1.5 F1200", r["lines"])
        sm = self.sim("M106 S200\nM107 P1")
        self.assertEqual(sm.state()["fan"], 200.0)

    def test_lift_clears_the_tallest_thing_printed_not_just_the_nozzle(self):
        r = core.build_preamble(self.state(zext=60.0), (50, 60, 10.0, 12), self.EXT)
        self.assertIn("G1 Z65.00 F240", r["lines"])
        self.assertAlmostEqual(r["lift"], 65.0)
        with self.assertRaises(ValueError):
            core.build_preamble(self.state(zext=240.0), (50, 60, 10.0, 12), self.EXT)

    def test_sim_tracks_tallest_extrusion_retract_length_and_ignores_aux_fans(self):
        sm = self.sim(
            "M83\nM106 S255\nM106 P3 S200\nG1 X5 Y5 Z0.2\nG1 X10 Y5 E1\nG1 E-1.5\nG1 Z5\nG1 X20 Y5\nG1 X30 Y5 Z2.0 E1\nG1 E-.8"
        )
        st = sm.state()
        self.assertEqual(st["fan"], 255.0)
        self.assertAlmostEqual(st["zext"], 2.0)
        self.assertAlmostEqual(st["retract_len"], 1.5)

    def _decide(self, observed_temps, assist, gap=1000, observed=None, probe=None):
        text = "G90\nM83\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2\nG1 X20 Y10 E1\nG1 X30 Y10 E1\n"
        d = tempfile.mkdtemp()
        gc = os.path.join(d, "a.gcode")
        write(gc, text)
        ends, p = [], 0
        for l in text.splitlines(True):
            p += len(l.encode())
            ends.append(p)
        jp = os.path.join(d, "j.jsonl")
        j = core.Journal(jp)
        j.write(t="h")
        for i in range(7):
            j.write(t="s", l=i + 1, p=ends[i])
        j.close()
        jr = core.read_journal(jp)
        jr["last_ts"] = time.time() - gap
        st, unk = core.simulate_candidates(gc, [p for _, p in jr["sent"]])
        return core.decide(
            jr, observed or (30, 10, 0.2, 2.0), observed_temps, st, unknown=unk, max_gap=540, assist=assist, probe=probe
        )

    def test_long_standstill_refused_unless_assisted_then_warns(self):
        self.assertFalse(self._decide(TEMPS_OK, False)["ok"])
        r = self._decide(TEMPS_OK, True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("stood still", r["warnings"][0])
        self.assertFalse(r["reheat"])

    def test_cold_heaters_refused_unless_assisted_then_reheat(self):
        cold = (24.0, 0.0, 24.0, 0.0)
        self.assertFalse(self._decide(cold, False, gap=5)["ok"])
        r = self._decide(cold, True, gap=5)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["reheat"])
        self.assertIn("reheated to 200 C nozzle / 60 C bed", r["warnings"][0])
        self.assertIn("come loose", r["warnings"][0])

    def test_assisted_still_refuses_wrong_position_missing_temps_and_reset(self):
        self.assertFalse(self._decide((24, 0, 24, 0), True, observed=(99, 99, 0.2, 2.0))["ok"])
        self.assertFalse(self._decide(None, True)["ok"])
        self.assertFalse(self._decide((24, 0, 24, 0), True, probe=dict(n=None, reset=True))["ok"])

    def test_probe_liveness_and_baud_search(self):
        def ser_factory(talks_at):
            class Ser:
                def __init__(s, baud):
                    s.baud, s.w, s.buf = baud, False, [b" T:23.7 /0.00 B:24.2 /0.00 @:0 B@:0\n"]

                def reset_input_buffer(s):
                    pass

                def write(s, b):
                    s.w = True

                def read(s, n):
                    if s.baud != talks_at:
                        return b"\x80\xa8\x9a" if not s.w else b""
                    if s.buf:
                        return s.buf.pop(0)
                    return (
                        b"Error:Line Number is not Last Line Number+1, Last Line: 4321\nResend: 4322\nok\n"
                        if s.w
                        else b""
                    )

                def close(s):
                    pass

            return Ser

        Ser = ser_factory(250000)
        r = core.probe_bauds(lambda b: Ser(b), [115200, 250000, 115200], timeout=2)
        self.assertEqual((r["baud"], r["n"], r["alive"], r["reset"]), (250000, 4321, True, False))
        self.assertEqual(r["tried"], [115200, 250000])
        Ser = ser_factory(57600)
        r = core.probe_bauds(lambda b: Ser(b), [115200, 250000], timeout=1)
        self.assertIsNone(r["baud"])
        self.assertIsNone(r["n"])

    def test_autoreport_proves_no_reset_even_if_a_banner_like_line_ends_with_start(self):
        chunks = [b"T:23.7 /0.00 B:24.2 /0.00 @:0 B@:0\n", b"warm start\n", b"Last Line: 9\nResend: 10\nok\n"]
        ser = mock.Mock()
        ser.read.side_effect = lambda n: chunks.pop(0) if chunks else b""
        r = core.probe_serial(lambda: ser, timeout=2)
        self.assertTrue(r["alive"])
        self.assertFalse(r["reset"])


import time
from unittest import mock

if __name__ == "__main__":
    unittest.main()
