"""Plugin-level tests with stubbed OctoPrint services (no server, no printer)."""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

import flask

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import octoprint_crashresume as m
from octoprint_crashresume import core

GC = "G90\nM83\nM104 S200\nG1 X10 Y10 Z0.2 F3000\nG1 X20 Y10 E1.5\nG1 X20 Y20 E1.5\nM106 S255\n"
GOOD = ["X:20.00 Y:20.00 Z:0.20 E:3.00 Count X:0", "ok T:199.5 /200.0 B:0.0 /0.0 @:0"]


class Printer:
    def __init__(self, ready=True, starts=True, replies=None):
        self.ready, self.starts, self.replies = ready, starts, list(replies or [])
        self.printing = False
        self.cmds = []
        self.plugin = None
        self.set_job_calls = []
        self.set_job_error = None
        self.events = []

    def is_ready(self):
        return self.ready

    def is_operational(self):
        return self.ready

    def is_printing(self):
        return self.printing

    def commands(self, cmds, **kw):
        self.cmds += cmds
        self.events.append(("commands", list(cmds)))
        if "M114" in cmds and self.plugin:
            for r in self.replies:
                self.plugin.hook_received(None, r)

    def set_job(self, job, print_after_select=False, pos=None, **kw):
        if self.set_job_error:
            raise self.set_job_error
        self.set_job_calls.append((job, pos))
        self.events.append(("set_job", pos))
        if self.starts:
            self.printing = True

    def get_current_job(self):
        return {"file": {"origin": "local", "path": "a.gcode", "name": "a.gcode"}}


class Settings:
    def __init__(self, **over):
        self.v = dict(
            stepper_timeout_s=600,
            restore_timeout_s=120,
            gap_margin_s=60,
            window=64,
            keep_days=7,
            probe_on_startup=False,
            auto_confirm=False,
            confirm_ttl_s=60,
            probe_bauds="250000,115200",
            assisted_resume=False,
            lift_mm=15.0,
            purge_mm=20.0,
            purge_feed=150.0,
            retract_mm=0.8,
            park_margin=10.0,
            purge_line=True,
        )
        self.v.update(over)
        self.autoconnect = False

    def get_int(self, k):
        return self.v[k[0]]

    def get_float(self, k):
        return float(self.v[k[0]])

    def get(self, k):
        return self.v[k[0]]

    def get_boolean(self, k):
        return bool(self.v[k[0]])

    def global_get_boolean(self, k):
        return self.autoconnect


class Comm:
    """Stand-in for the serial comm object as seen by the sent hook."""

    def __init__(self, current_line, numbered=True):
        self._current_line, self.numbered = current_line, numbered

    def _needs_checksum(self, gcode):
        return self.numbered


def build(tmp, printer, **settings):
    pl = m.CrashResumePlugin()
    pl._settings = Settings(**settings)
    pl._printer = printer
    printer.plugin = pl
    pl._logger = mock.Mock()
    pl._plugin_manager = mock.Mock()
    pl._identifier = "crashresume"
    pl._file_manager = mock.Mock()
    pl._file_manager.create_job.return_value = "JOB"
    pl.get_plugin_data_folder = lambda: tmp
    pl._start_script = lambda: None
    pl._bed = lambda: (220.0, 220.0, 250.0)
    return pl


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.gc = os.path.join(self.tmp, "a.gcode")
        with open(self.gc, "w") as fh:
            fh.write(GC)
        self.ends, p = [], 0
        for l in GC.splitlines(True):
            p += len(l.encode())
            self.ends.append(p)

    def plugin(self, printer=None, **kw):
        pl = build(self.tmp, printer or Printer(replies=GOOD), **kw)
        pl._file_manager.path_on_disk.return_value = self.gc
        return pl

    def make_journal(self, pl, name="1.jsonl", upto=6, with_n=False, n0=100):
        j = core.Journal(os.path.join(pl._jdir(), name))
        j.write(
            t="h",
            name="a.gcode",
            rel="a.gcode",
            path=self.gc,
            size=os.path.getsize(self.gc),
            mtime=os.path.getmtime(self.gc),
            port="/dev/x",
            baud=115200,
        )
        j.write(t="sha", sha256=core.file_fingerprint(self.gc)[0])
        for i in range(upto):
            kw = dict(n=n0 + i + (1 if i > 3 else 0)) if with_n else {}
            j.write(t="s", l=i + 1, p=self.ends[i], **kw)
        j.close()
        return os.path.join(pl._jdir(), name)

    def go(self, pl, confirm=True):
        pl._refresh_pending()
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._prepare)
        if confirm and pl._plan:
            self.assertTrue(pl._resume_lock.acquire(blocking=False))
            pl._guarded(pl._execute, pl._plan["token"])

    def fake_clock(self):
        base = time.time()
        it = iter(base + 0.5 * i for i in range(10**6))
        return mock.patch.object(m.time, "time", side_effect=lambda: next(it)), mock.patch.object(
            m.time, "sleep", lambda s: None
        )


class Resume(Base):
    def test_successful_resume_and_late_end_record(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, "old.jsonl")
        self.go(pl)
        self.assertTrue(pl._last_result["ok"], pl._last_result)
        self.assertEqual(pr.set_job_calls, [("JOB", self.ends[5])])
        self.assertIsNotNone(core.find_unfinished(pl._jdir()))
        pl._ensure_journal("local", "a.gcode", "a.gcode")
        self.assertIsNotNone(core.find_unfinished(pl._jdir(), exclude=pl._live_path()))
        pl.hook_sent(
            Comm(1), "sent", "M106", None, "M106", tags={"source:file", "filepos:%d" % self.ends[6], "fileline:1"}
        )
        self.assertIsNone(core.find_unfinished(pl._jdir(), exclude=pl._live_path()))
        old = core.read_journal(os.path.join(pl._jdir(), "old.jsonl"))["end"]
        self.assertEqual((old["why"], old["resume_pos"], old["method"]), ("resumed", self.ends[5], "position"))
        new = [f for f in os.listdir(pl._jdir()) if f != "old.jsonl"][0]
        lk = core.read_journal(os.path.join(pl._jdir(), new))["link"]
        self.assertEqual((lk["prev"], lk["resume_pos"]), ("old.jsonl", self.ends[5]))
        self.assertIsNone(pl._link)

    def test_start_failure_keeps_job_pending_and_link_is_rel_scoped(self):
        pr = Printer(starts=False, replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, "old.jsonl")
        t, sl = self.fake_clock()
        with t, sl:
            self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("did not start the job", pl._last_result["reason"])
        self.assertIsNotNone(core.find_unfinished(pl._jdir()))
        self.assertEqual(pl._status, "pending")
        pl._ensure_journal("local", "other.gcode", "other.gcode")
        self.assertIsNone(pl._journal_link)
        pl._close_journal("done", final=True)
        pl._ensure_journal("local", "a.gcode", "a.gcode")
        self.assertIsNotNone(pl._journal_link)

    def test_set_job_raising_clears_state(self):
        pr = Printer(replies=GOOD)
        pr.set_job_error = RuntimeError("boom")
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIsNone(pl._link)
        self.assertFalse(pl._resume_lock.locked())
        self.assertEqual(pl._status, "pending")

    def test_not_ready_refuses_without_sending(self):
        pr = Printer(ready=False)
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertEqual(pr.cmds, [])

    def test_no_temperature_reply_refuses(self):
        pr = Printer(replies=GOOD[:1])
        pl = self.plugin(pr)
        self.make_journal(pl)
        t, sl = self.fake_clock()
        with t, sl, mock.patch.object(m.queue.Queue, "get", side_effect=[GOOD[0]] + [m.queue.Empty()] * 100):
            self.go(pl)
        self.assertFalse(pl._last_result["ok"])


class Confirmation(Base):
    def test_nothing_starts_before_confirmation(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl, confirm=False)
        self.assertEqual(pr.set_job_calls, [])
        self.assertIsNotNone(pl._plan)
        self.assertEqual(pl._status, "awaiting_confirmation")
        self.assertTrue(pl._last_result["awaiting_confirmation"])
        self.assertNotIn("token", pl._last_result)
        _, message = pl._plugin_manager.send_plugin_message.call_args[0]
        self.assertNotIn("token", message)
        self.assertNotIn("preamble", message)

    def test_expired_plan_refused_and_status_recovers(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl, confirm=False)
        token = pl._plan["token"]
        pl._plan["expires"] = time.time() - 1
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, token)
        self.assertFalse(pl._last_result["ok"])
        self.assertEqual(pr.set_job_calls, [])
        self.assertEqual(pl._status, "pending")
        self.assertIsNone(pl._plan)

    def test_expiry_without_any_action(self):
        pl = self.plugin()
        self.make_journal(pl)
        self.go(pl, confirm=False)
        pl._plan["expires"] = time.time() - 1
        pl._recompute_status()
        self.assertEqual(pl._status, "pending")
        self.assertIsNone(pl._plan)

    def test_wrong_token_refused(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl, confirm=False)
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, "nope")
        self.assertFalse(pl._last_result["ok"])
        self.assertEqual(pr.set_job_calls, [])

    def test_printer_moved_between_plan_and_confirm(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl, confirm=False)
        pr.replies = ["X:25.00 Y:20.00 Z:0.20 E:3.00 Count X:0", GOOD[1]]
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, pl._plan["token"])
        self.assertIn("moved", pl._last_result["reason"])
        self.assertEqual(pr.set_job_calls, [])

    def test_heaters_changed_between_plan_and_confirm(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl, confirm=False)
        pr.replies = [GOOD[0], "ok T:90.0 /0.0 B:0.0 /0.0 @:0"]
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, pl._plan["token"])
        self.assertIn("heaters changed", pl._last_result["reason"])
        self.assertEqual(pr.set_job_calls, [])

    def test_file_replaced_between_plan_and_confirm(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl, confirm=False)
        with open(self.gc, "a") as fh:
            fh.write("G1 X1\n")
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, pl._plan["token"])
        self.assertIn("changed", pl._last_result["reason"])
        self.assertEqual(pr.set_job_calls, [])

    def test_auto_confirm(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr, auto_confirm=True)
        self.make_journal(pl)
        self.go(pl, confirm=False)
        self.assertEqual(len(pr.set_job_calls), 1)
        self.assertTrue(pl._last_result["ok"])


class Probe(Base):
    def jpath(self, pl):
        return os.path.join(pl._jdir(), "1.jsonl")

    def test_exact_line(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, with_n=True)
        pl._startup_probe_result = dict(n=106, reset=False, journal=self.jpath(pl))
        self.go(pl)
        self.assertEqual(pl._last_result["method"], "probe")
        self.assertEqual(pr.set_job_calls[0][1], self.ends[5])

    def test_probe_disagreeing_with_m114_refuses(self):
        pl = self.plugin()
        self.make_journal(pl, with_n=True)
        pl._startup_probe_result = dict(n=104, reset=False, journal=self.jpath(pl))
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("M114 does not match", pl._last_result["reason"])

    def test_reset_refuses(self):
        pl = self.plugin()
        self.make_journal(pl, with_n=True)
        pl._startup_probe_result = dict(n=0, reset=True, journal=self.jpath(pl))
        self.go(pl)
        self.assertIn("rebooted", pl._last_result["reason"])

    def test_stale_or_implausible_probe_falls_back(self):
        for res in (dict(n=104, reset=False, journal="/other.jsonl"), dict(n=3, reset=False, journal=None)):
            pl = self.plugin()
            self.make_journal(pl, with_n=True)
            res = dict(res)
            res["journal"] = res["journal"] or self.jpath(pl)
            pl._startup_probe_result = res
            self.go(pl)
            self.assertTrue(pl._last_result["ok"], (res, pl._last_result))
            self.assertEqual(pl._last_result["method"], "position")
            for f in os.listdir(pl._jdir()):
                os.remove(os.path.join(pl._jdir(), f))

    def test_probe_far_ahead_of_journal_refuses_instead_of_guessing(self):
        pl = self.plugin()
        self.make_journal(pl, with_n=True)
        pl._startup_probe_result = dict(n=500, reset=False, journal=self.jpath(pl))
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("journal is behind", pl._last_result["reason"])

    def test_journal_one_line_behind_printer(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, with_n=True, upto=5)
        pl._startup_probe_result = dict(n=106, reset=False, journal=self.jpath(pl))
        self.go(pl)
        self.assertTrue(pl._last_result["ok"], pl._last_result)
        self.assertEqual(pr.set_job_calls[0][1], self.ends[5])

    def test_journal_behind_across_barrier_refuses(self):
        text = "G90\nM83\nM104 S200\nG1 X10 Y10 Z0.2 F3000\nG1 X20 Y10 E1.5\nM600\nG1 X20 Y20 E1.5\n"
        with open(self.gc, "w") as fh:
            fh.write(text)
        self.ends, p = [], 0
        for l in text.splitlines(True):
            p += len(l.encode())
            self.ends.append(p)
        pr = Printer(replies=["X:20.00 Y:10.00 Z:0.20 E:1.50 Count", GOOD[1]])
        pl = self.plugin(pr)
        self.make_journal(pl, with_n=True, upto=5)
        pl._startup_probe_result = dict(n=106, reset=False, journal=self.jpath(pl))
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("one line behind", pl._last_result["reason"])
        self.assertEqual(pr.set_job_calls, [])

    def test_startup_probe_uses_header_port_and_waits_for_full_reply(self):
        pl = self.plugin(probe_on_startup=True)
        self.make_journal(pl, with_n=True)
        pl._refresh_pending()

        class Ser:
            def __init__(s):
                s.wrote = False
                s.closed = False
                s.chunks = [b"Error:Line Number is not Last Line Number+1, Last Line: 10", b"6\nResend: 107\nok\n"]

            def reset_input_buffer(s):
                pass

            def write(s, b):
                s.wrote = True

            def read(s, n):
                return (s.chunks.pop(0) if s.chunks else b"") if s.wrote else b""

            def close(s):
                s.closed = True

        ser = Ser()
        with mock.patch.object(m, "serial", mock.Mock(Serial=mock.Mock(return_value=ser))):
            pl._startup_probe()
        self.assertEqual(pl._startup_probe_result["n"], 106)
        self.assertTrue(ser.closed)
        self.assertEqual(pl._probe_state, "done")

    def test_startup_probe_skipped_with_autoconnect(self):
        pl = self.plugin(probe_on_startup=True)
        pl._settings.autoconnect = True
        self.make_journal(pl, with_n=True)
        pl.on_after_startup()
        self.assertTrue(pl._probe_state.startswith("skipped"))
        self.assertIsNone(pl._startup_probe_result)


class StatusAndApi(Base):
    def api(self, pl, command, data=None, allowed=True):
        app = flask.Flask("t")
        with app.test_request_context(), mock.patch.object(m, "Permissions") as perm:
            perm.PRINT.can.return_value = allowed
            with mock.patch.object(m.threading, "Thread") as th:
                r = pl.on_api_command(command, data or {})
            return r, th

    def test_permission_denied(self):
        pl = self.plugin()
        self.make_journal(pl)
        pl._refresh_pending()
        r, _ = self.api(pl, "resume", allowed=False)
        self.assertEqual(r.status_code, 403)

    def test_resume_409_when_busy_404_when_nothing(self):
        pl = self.plugin()
        r, _ = self.api(pl, "resume")
        self.assertEqual(r.status_code, 404)
        self.assertFalse(pl._resume_lock.locked())
        self.make_journal(pl)
        pl._refresh_pending()
        pl._resume_lock.acquire()
        r, _ = self.api(pl, "resume")
        self.assertEqual(r.status_code, 409)

    def test_resume_starts_thread_and_holds_lock(self):
        pl = self.plugin()
        self.make_journal(pl)
        pl._refresh_pending()
        r, th = self.api(pl, "resume")
        th.assert_called()
        self.assertTrue(pl._resume_lock.locked())

    def test_confirm_token_checked_under_lock(self):
        pl = self.plugin()
        self.make_journal(pl)
        self.go(pl, confirm=False)
        r, _ = self.api(pl, "confirm", {"token": "wrong"})
        self.assertEqual(r.status_code, 404)
        self.assertFalse(pl._resume_lock.locked())
        r, th = self.api(pl, "confirm", {"token": pl._plan["token"]})
        th.assert_called()
        self.assertTrue(pl._resume_lock.locked())

    def test_discard_while_awaiting_confirmation_resets_status(self):
        pl = self.plugin()
        self.make_journal(pl)
        self.go(pl, confirm=False)
        r, _ = self.api(pl, "discard")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(pl._plan)
        self.assertIsNone(pl._pending)
        self.assertEqual(pl._status, "idle")
        self.assertIsNone(core.find_unfinished(pl._jdir()))

    def test_unknown_command_releases_lock(self):
        pl = self.plugin()
        r, _ = self.api(pl, "frobnicate")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(pl._resume_lock.locked())


class Journalling(Base):
    def plugin(self, printer=None, **kw):
        pr = printer or Printer(replies=GOOD)
        pr.printing = True
        return super().plugin(pr, **kw)

    def test_hook_records_n_and_ignores_non_file_lines(self):
        pl = self.plugin()
        pl.hook_sent(Comm(50), "sent", "M105", None, "M105", tags={"source:host"})
        self.assertIsNone(pl._journal)
        pl.hook_sent(Comm(8), "sent", "G90", None, "G90", tags={"source:file", "filepos:5", "fileline:1"})
        pl.hook_sent(Comm(9, numbered=False), "sent", "G1", None, "G1", tags={"source:file", "filepos:9", "fileline:2"})
        pl._close_journal("done", final=True)
        r = core.read_journal(os.path.join(pl._jdir(), os.listdir(pl._jdir())[0]))
        self.assertEqual(r["sent_n"], [(7, 1, 5), (None, 2, 9)])

    def test_journal_failure_does_not_stick_or_spam(self):
        pl = self.plugin()
        pl._file_manager.path_on_disk.return_value = "/nonexistent/x.gcode"
        pl._ensure_journal("local", "x.gcode", "x")
        self.assertTrue(pl._journal_failed)
        pl._ensure_journal("local", "x.gcode", "x")
        self.assertEqual(pl._logger.exception.call_count, 1)
        pl.on_event("PrintStarted", dict(origin="local", path="x.gcode", name="x"))
        self.assertEqual(pl._logger.exception.call_count, 2)

    def test_write_error_disables_journal_for_that_job_only(self):
        pl = self.plugin()
        bad = mock.Mock()
        bad.write.side_effect = OSError("disk full")
        bad.path = os.path.join(self.tmp, "bad.jsonl")
        pl._journal = bad
        pl.hook_sent(Comm(3), "sent", "G1", None, "G1", tags={"source:file", "filepos:5", "fileline:1"})
        self.assertIsNone(pl._journal)
        self.assertTrue(pl._journal_failed)
        pl.hook_sent(Comm(4), "sent", "G1", None, "G1", tags={"source:file", "filepos:9", "fileline:2"})
        self.assertIsNone(pl._journal)
        pl.on_event("PrintDone", {})
        self.assertFalse(pl._journal_failed)

    def test_printfailed_makes_job_recoverable_without_restart(self):
        pl = self.plugin()
        pl.hook_sent(Comm(2), "sent", "G90", None, "G90", tags={"source:file", "filepos:5", "fileline:1"})
        pl.on_event("PrintFailed", {})
        self.assertIsNotNone(pl._pending)
        self.assertEqual(pl._status, "pending")

    def test_live_journal_is_never_pending(self):
        pl = self.plugin()
        pl.hook_sent(Comm(2), "sent", "G90", None, "G90", tags={"source:file", "filepos:5", "fileline:1"})
        pl._refresh_pending()
        self.assertIsNone(pl._pending)


class Round3(Base):
    def printing_plugin(self, **kw):
        pr = Printer(replies=GOOD)
        pr.printing = True
        return self.plugin(pr, **kw)

    def test_plan_is_bound_to_its_journal(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, "1.jsonl")
        self.go(pl, confirm=False)
        token = pl._plan["token"]
        self.make_journal(pl, "2.jsonl")
        pl._refresh_pending()
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, token)
        self.assertFalse(pl._last_result["ok"])
        self.assertEqual(pr.set_job_calls, [])

    def test_new_job_or_close_discards_plan(self):
        pl = self.plugin()
        self.make_journal(pl)
        self.go(pl, confirm=False)
        self.assertIsNotNone(pl._plan)
        pl.on_event("PrintStarted", dict(origin="local", path="a.gcode", name="a.gcode"))
        self.assertIsNone(pl._plan)
        self.assertEqual(pl._status, "recording")

    def test_gap_uses_journalled_stepper_timeout(self):
        pl = self.printing_plugin()
        pl.hook_sent(Comm(1), "sent", "G90", None, "G90", tags={"source:file", "filepos:5", "fileline:1"})
        self.assertEqual(pl._max_gap({"stepper": None}), 60)
        pl.hook_sent(Comm(2), "sent", "M84 S600", None, "M84", tags={"plugin:crashresume"})
        pl.hook_sent(Comm(3), "sent", "G90", None, "G90", tags={"source:file", "filepos:9", "fileline:2"})
        path = pl._journal.path
        pl._close_journal("failed", final=False)
        j = core.read_journal(path)
        self.assertEqual(j["stepper"], 600)
        self.assertEqual(pl._max_gap(j), 540)
        self.assertEqual(pl._max_gap(None), 60)

    def test_gap_refusal_when_m84_never_sent(self):
        pl = self.plugin()
        path = self.make_journal(pl)
        core.append_record(path, t="s", l=7, p=self.ends[5])
        self.assertEqual(pl._max_gap(core.read_journal(path)), 60)

    def test_journal_error_then_done_finishes_the_journal(self):
        pl = self.printing_plugin()
        pl.hook_sent(Comm(2), "sent", "G90", None, "G90", tags={"source:file", "filepos:5", "fileline:1"})
        path = pl._journal.path
        pl._journal.write = mock.Mock(side_effect=OSError("disk full"))
        pl.hook_sent(Comm(3), "sent", "G90", None, "G90", tags={"source:file", "filepos:9", "fileline:2"})
        self.assertIsNone(core.find_unfinished(pl._jdir()))
        pl.on_event("PrintDone", {})
        self.assertIsNone(core.find_unfinished(pl._jdir()))
        self.assertEqual(pl._status, "idle")

    def test_straggler_after_close_does_not_open_a_journal(self):
        pl = self.printing_plugin()
        pl.hook_sent(Comm(2), "sent", "G90", None, "G90", tags={"source:file", "filepos:5", "fileline:1"})
        pl.on_event("PrintCancelled", {})
        pl.hook_sent(Comm(3), "sent", "G90", None, "G90", tags={"source:file", "filepos:9", "fileline:2"})
        self.assertIsNone(pl._journal)
        self.assertEqual(len(os.listdir(pl._jdir())), 1)
        pr = Printer()
        pr.printing = False
        pl2 = self.plugin(pr)
        pl2.hook_sent(Comm(1), "sent", "G90", None, "G90", tags={"source:file", "filepos:5", "fileline:1"})
        self.assertIsNone(pl2._journal)

    def test_restart_from_scratch_is_not_linked(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, "old.jsonl")
        self.go(pl)
        pr.printing = True
        pl._ensure_journal("local", "a.gcode", "a.gcode")
        pl.hook_sent(Comm(1), "sent", "G90", None, "G90", tags={"source:file", "filepos:5", "fileline:1"})
        self.assertIsNone(core.read_journal(pl._journal.path)["link"])
        self.assertIsNone(core.read_journal(os.path.join(pl._jdir(), "old.jsonl"))["end"])

    def test_probe_without_reply_is_reported_honestly(self):
        pl = self.plugin(probe_on_startup=True)
        self.make_journal(pl, with_n=True)
        pl._refresh_pending()

        class Ser:
            def reset_input_buffer(s):
                pass

            def write(s, b):
                pass

            def read(s, n):
                return b""

            def close(s):
                pass

        t = iter(x * 0.4 for x in range(1000))
        with (
            mock.patch.object(m, "serial", mock.Mock(Serial=mock.Mock(return_value=Ser()))),
            mock.patch.object(core.time, "monotonic", side_effect=lambda: next(t)),
        ):
            pl._startup_probe()
        self.assertIsNone(pl._startup_probe_result["n"])
        self.assertIn("no reply", pl._probe_state)

    def test_startup_probe_opens_the_journalled_port(self):
        pl = self.plugin(probe_on_startup=True)
        self.make_journal(pl, with_n=True)
        pl._refresh_pending()
        ser = mock.Mock()
        ser.read.side_effect = lambda n: b"Last Line: 106\nResend: 107\nok\n" if ser.write.called else b"T:20.0 /0.0\n"
        serial = mock.Mock(Serial=mock.Mock(return_value=ser))
        with mock.patch.object(m, "serial", serial):
            pl._startup_probe()
        args, kw = serial.Serial.call_args
        self.assertEqual(args, ("/dev/x", 115200))
        self.assertTrue(kw["exclusive"])
        self.assertEqual(pl._startup_probe_result["n"], 106)

    def test_no_temperature_reply_reason(self):
        pl = self.plugin(Printer(replies=GOOD[:1]))
        self.make_journal(pl)
        t, sl = self.fake_clock()
        with t, sl, mock.patch.object(m.queue.Queue, "get", side_effect=[GOOD[0]] + [m.queue.Empty()] * 100):
            self.go(pl)
        self.assertIn("M105", pl._last_result["reason"])

    def test_invalid_utf8_file_refused(self):
        with open(self.gc, "wb") as fh:
            fh.write(b"G1 X1 ; caf\xe9\nG1 X2\n")
        pl = self.plugin()
        path = self.make_journal(pl)
        core.append_record(path, t="sha", sha256=core.file_fingerprint(self.gc)[0], utf8=False)
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("UTF-8", pl._last_result["reason"])

    def test_get_hides_token_without_print_permission(self):
        pl = self.plugin()
        self.make_journal(pl)
        self.go(pl, confirm=False)
        app = flask.Flask("t")
        for allowed in (True, False):
            with app.test_request_context(), mock.patch.object(m, "Permissions") as perm:
                perm.PRINT.can.return_value = allowed
                data = pl.on_api_get(None).get_json()
            self.assertEqual(bool(data["awaiting_confirmation"]["token"]), allowed)

    def test_thread_start_failure_releases_lock(self):
        pl = self.plugin()
        self.make_journal(pl)
        pl._refresh_pending()
        app = flask.Flask("t")
        with (
            app.test_request_context(),
            mock.patch.object(m, "Permissions") as perm,
            mock.patch.object(m.threading, "Thread", side_effect=RuntimeError("no threads")),
        ):
            perm.PRINT.can.return_value = True
            with self.assertRaises(RuntimeError):
                pl.on_api_command("resume", {})
        self.assertFalse(pl._resume_lock.locked())


class Sidebar(Base):
    def test_panel_files_exist(self):
        pl = self.plugin()
        root = os.path.dirname(m.__file__)
        self.assertEqual([c["type"] for c in pl.get_template_configs()], ["sidebar", "settings"])
        for name in ("sidebar", "settings"):
            self.assertTrue(os.path.isfile(os.path.join(root, "templates", f"crashresume_{name}.jinja2")))
        for js in pl.get_assets()["js"]:
            self.assertTrue(os.path.isfile(os.path.join(root, "static", js)))

    def test_get_reports_busy_while_a_step_runs(self):
        pl = self.plugin()
        app = flask.Flask("t")
        for busy in (True, False):
            if busy:
                pl._resume_lock.acquire()
            with app.test_request_context(), mock.patch.object(m, "Permissions"):
                self.assertEqual(pl.on_api_get(None).get_json()["busy"], busy)
            if busy:
                pl._resume_lock.release()


class SettingsPage(Base):
    def saved(self, **data):
        with mock.patch.object(m.octoprint.plugin.SettingsPlugin, "on_settings_save", side_effect=lambda d: d):
            return self.plugin().on_settings_save(data)

    def test_numbers_are_converted_and_limited(self):
        self.assertEqual(
            self.saved(lift_mm="12.5", keep_days="3", retract_mm=50, purge_feed="-1", auto_confirm=True),
            dict(lift_mm=12.5, keep_days=3, retract_mm=8.0, purge_feed=10.0, auto_confirm=True),
        )
        self.assertIsInstance(self.saved(keep_days="3")["keep_days"], int)

    def test_empty_or_invalid_numbers_keep_the_old_value(self):
        self.assertEqual(self.saved(lift_mm="", purge_mm=None, keep_days="abc"), {})

    def test_defaults_are_within_the_limits(self):
        defaults = self.plugin().get_settings_defaults()
        for key, (low, high) in m.SETTING_LIMITS.items():
            self.assertTrue(low <= defaults[key] <= high, key)


class Round4(Base):
    def printing_plugin(self, **kw):
        pr = Printer(replies=GOOD)
        pr.printing = True
        return self.plugin(pr, **kw)

    def line(self, pl, i, pos=None, gcode="G90"):
        pl.hook_sent(
            Comm(i + 1),
            "sent",
            gcode,
            None,
            gcode,
            tags={"source:file", "filepos:%d" % (pos or i * 5), "fileline:%d" % i},
        )

    def test_no_sha_refuses_to_resume(self):
        pl = self.plugin()
        path = self.make_journal(pl)
        text = open(path).read().replace('"t":"sha"', '"t":"zzz"')
        open(path, "w").write(text)
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("fingerprint", pl._last_result["reason"])

    def test_meta_keeps_sha_and_stepper_inside_the_tail_window(self):
        pl = self.printing_plugin()
        with mock.patch.object(m.threading, "Thread"):
            for i in range(1, 1000):
                self.line(pl, i)
        pl._write_sha(self.gc, pl._journal)
        pl.hook_sent(Comm(2), "sent", "M84 S30", None, "M84", tags={"plugin:crashresume"})
        for i in range(1000, 9000):
            self.line(pl, i)
        path = pl._journal.path
        pl._close_journal("failed", final=False)
        self.assertGreater(os.path.getsize(path), 300_000)
        j = core.read_journal(path)
        self.assertTrue(j["sha"])
        self.assertEqual(j["stepper"], 30)
        text = "".join(l for l in open(path) if '"t":"meta"' not in l)
        open(path, "w").write(text)
        j = core.read_journal(path)
        self.assertIsNone(j["sha"])
        self.assertIsNone(j["stepper"])

    def test_broken_journal_is_not_resumable(self):
        pl = self.printing_plugin()
        self.line(pl, 1)
        pl._journal.write = mock.Mock(side_effect=OSError("disk full"))
        self.line(pl, 2)
        self.assertIsNone(core.find_unfinished(pl._jdir()))
        self.assertIsNone(pl._pending)

    def rebooted(self, **kw):
        pr = kw.pop("pr", None) or Printer(replies=GOOD)
        pl = self.plugin(pr, **kw)
        path = self.make_journal(pl, with_n=True)
        text = open(path).read().replace('"port":"/dev/x"', '"boot_id":"old-boot","port":"/dev/x"', 1)
        open(path, "w").write(text)
        return pr, pl, path

    def test_reboot_since_print_prefers_the_probe(self):
        pr, pl, path = self.rebooted()
        pl._startup_probe_result = dict(n=106, reset=False, journal=path)
        self.go(pl)
        self.assertTrue(pl._last_result["ok"], pl._last_result)
        self.assertEqual(pl._last_result["method"], "probe")

    def test_reboot_without_probe_searches_the_gcode_and_needs_ack(self):
        pr, pl, path = self.rebooted(auto_confirm=True)
        self.go(pl, confirm=False)
        self.assertIsNotNone(pl._plan, pl._last_result)
        self.assertEqual(pl._plan["method"], "scan")
        self.assertTrue(pl._last_result["needs_ack"])
        self.assertEqual(pr.set_job_calls, [])
        self.assertTrue(pl._plan["strict_gap"])

    def test_reboot_search_refuses_a_printer_that_lost_its_position(self):
        pr = Printer(replies=["X:0.00 Y:0.00 Z:0.00 E:0.00 Count X:0", GOOD[1]])
        pr, pl, path = self.rebooted(pr=pr)
        self.go(pl, confirm=False)
        self.assertFalse(pl._last_result["ok"])
        self.assertIsNone(pl._plan)

    def test_unsimulatable_journal_offset_refuses(self):
        pl = self.plugin()
        path = self.make_journal(pl)
        core.append_record(path, t="s", l=7, p=self.ends[5] + 1)
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("line boundaries", pl._last_result["reason"])

    def test_discard_restores_stepper_timeout(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        pl._refresh_pending()
        app = flask.Flask("t")
        with app.test_request_context(), mock.patch.object(m, "Permissions") as perm:
            perm.PRINT.can.return_value = True
            pl.on_api_command("discard", {})
        self.assertIn("M84 S120", pr.cmds)

    def test_link_failure_does_not_kill_the_new_journal(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, "old.jsonl")
        self.go(pl)
        pr.printing = True
        pl._ensure_journal("local", "a.gcode", "a.gcode")
        with mock.patch.object(core, "append_record", side_effect=OSError("read-only fs")):
            pl.hook_sent(
                Comm(1), "sent", "M106", None, "M106", tags={"source:file", "filepos:%d" % self.ends[6], "fileline:1"}
            )
        self.assertIsNotNone(pl._journal)
        self.assertFalse(pl._journal_failed)
        self.assertIsNone(pl._link)

    def test_resumed_job_gets_verified_sha_immediately(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, "old.jsonl")
        self.go(pl)
        pr.printing = True
        pl._ensure_journal("local", "a.gcode", "a.gcode")
        self.assertTrue(core.read_journal(pl._journal.path)["sha"])

    def test_stepper_timeout_restored_even_after_journal_failure(self):
        pr = Printer(replies=GOOD)
        pr.printing = True
        pl = self.plugin(pr)
        self.line(pl, 1)
        self.assertIn("M84 S600", pr.cmds)
        pl._journal.write = mock.Mock(side_effect=OSError("disk full"))
        self.line(pl, 2)
        pl.on_event("PrintDone", {})
        self.assertIn("M84 S120", pr.cmds)

    def test_m84_from_any_source_is_journalled(self):
        pl = self.printing_plugin()
        self.line(pl, 1)
        pl.hook_sent(Comm(3), "sent", "M84 S30", None, "M84", tags={"source:file", "filepos:99", "fileline:9"})
        path = pl._journal.path
        pl._close_journal("failed", final=False)
        self.assertEqual(core.read_journal(path)["stepper"], 30)

    def test_first_lines_kept_when_resume_follows_a_close_immediately(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl, "old.jsonl")
        self.go(pl)
        pr.printing = True
        pl._closed_at = time.time()
        self.line(pl, 1, pos=self.ends[6])
        self.assertIsNotNone(pl._journal)
        self.assertEqual(core.read_journal(pl._journal.path)["link"]["prev"], "old.jsonl")

    def test_sha_thread_never_writes_into_a_later_job(self):
        pl = self.printing_plugin()
        with mock.patch.object(m.threading, "Thread"):
            self.line(pl, 1)
            first = pl._journal
            pl.on_event("PrintCancelled", {})
            pl._closed_at = 0
            self.line(pl, 1)
            second = pl._journal
        pl._write_sha(self.gc, first)
        self.assertFalse(core.read_journal(second.path)["sha"])

    def test_pending_prev_comes_from_the_link_record(self):
        pl = self.plugin()
        path = self.make_journal(pl, "new.jsonl")
        core.append_record(path, t="link", prev="old.jsonl", resume_pos=1, method="position")
        pl._refresh_pending()
        app = flask.Flask("t")
        with app.test_request_context(), mock.patch.object(m, "Permissions") as perm:
            perm.PRINT.can.return_value = True
            data = pl.on_api_get(None).get_json()
        self.assertEqual(data["pending"]["prev"], "old.jsonl")


COLD = ["X:20.00 Y:20.00 Z:0.20 E:3.00 Count X:0", "ok T:24.0 /0.0 B:24.0 /0.0 @:0"]


class AssistedResume(Base):
    def aged(self, path, secs=3600):
        import re

        t = open(path).read()
        open(path, "w").write(re.sub(r'"ts":(\d+\.?\d*)', lambda mo: '"ts":%s' % (float(mo.group(1)) - secs), t))

    def setup_cold(self, assisted=True, **kw):
        pr = Printer(replies=COLD)
        pl = self.plugin(pr, assisted_resume=assisted, **kw)
        self.aged(self.make_journal(pl))
        return pr, pl

    def test_default_still_refuses_cold_heaters_and_long_standstill(self):
        pr, pl = self.setup_cold(assisted=False)
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertEqual(pr.set_job_calls, [])
        self.assertIsNone(pl._plan)

    def test_assisted_plan_has_warnings_preamble_and_needs_ack(self):
        pr, pl = self.setup_cold()
        self.go(pl, confirm=False)
        plan = pl._plan
        self.assertIsNotNone(plan, pl._last_result)
        self.assertTrue(plan["reheat"])
        self.assertGreaterEqual(len(plan["warnings"]), 2)
        self.assertIn("M109 S200", plan["preamble"])
        self.assertFalse(any(l.startswith("G28") for l in plan["preamble"]))
        self.assertTrue(pl._last_result["needs_ack"])
        self.assertEqual(pr.set_job_calls, [])

    def test_preamble_queued_but_job_never_starts_sends_safe_stop(self):
        pr, pl = self.setup_cold()
        pr.starts = False
        pl._refresh_pending()
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._prepare)
        self.assertTrue(pl._plan and pl._plan.get("preamble"))
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        c1, c2 = self.fake_clock()
        with c1, c2:
            pl._guarded(pl._execute, pl._plan["token"], True)
        last = pr.events[-1][1]
        self.assertIn("M104 S0", last)
        self.assertIn("M140 S0", last)

    def test_set_job_raising_after_preamble_queued_sends_safe_stop(self):
        pr, pl = self.setup_cold()
        pr.set_job_error = RuntimeError("boom")
        pl._refresh_pending()
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._prepare)
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, pl._plan["token"], True)
        flat = [c for ev in pr.events for c in ev[1] if ev[0] == "commands"]
        self.assertIn("M109 S200", flat)
        self.assertEqual(pr.events[-1][1][-3:], ["M104 S0", "M140 S0", "M107"])

    def test_unreadable_start_script_and_bed_fail_closed(self):
        for name in ("_start_script", "_bed"):
            pr, pl = self.setup_cold()
            setattr(pl, name, mock.Mock(side_effect=RuntimeError("x")))
            self.go(pl)
            self.assertFalse(pl._last_result["ok"])
            self.assertIsNone(pl._plan)
            self.assertEqual(pr.set_job_calls, [])
            self.assertFalse(pl._resume_lock.locked())

    def test_assisted_plan_is_never_auto_confirmed(self):
        pr, pl = self.setup_cold(auto_confirm=True)
        self.go(pl, confirm=False)
        self.assertEqual(pr.set_job_calls, [])
        self.assertIsNotNone(pl._plan)

    def test_confirm_without_acknowledge_is_refused_and_plan_survives(self):
        pr, pl = self.setup_cold()
        self.go(pl, confirm=False)
        tok = pl._plan["token"]
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, tok)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("acknowledge", pl._last_result["reason"])
        self.assertEqual(pr.set_job_calls, [])
        self.assertIsNotNone(pl._plan)

    def test_api_confirm_needs_acknowledge_true(self):
        pr, pl = self.setup_cold()
        self.go(pl, confirm=False)
        tok = pl._plan["token"]
        app = flask.Flask("t")

        def call(data):
            with (
                app.test_request_context(),
                mock.patch.object(m, "Permissions") as perm,
                mock.patch.object(m.threading, "Thread") as th,
            ):
                perm.PRINT.can.return_value = True
                r = pl.on_api_command("confirm", data)
                return r, th

        r, th = call({"token": tok})
        self.assertEqual(r.status_code, 400)
        th.assert_not_called()
        self.assertFalse(pl._resume_lock.locked())
        r, th = call({"token": tok, "acknowledge": "yes"})
        self.assertEqual(r.status_code, 400)
        pl._resume_lock.release() if pl._resume_lock.locked() else None
        r, th = call({"token": tok, "acknowledge": True})
        th.assert_called()
        self.assertTrue(pl._resume_lock.locked())

    def test_acknowledged_resume_queues_preamble_before_the_job_starts(self):
        pr, pl = self.setup_cold()
        self.go(pl, confirm=False)
        tok = pl._plan["token"]
        pre = list(pl._plan["preamble"])
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, tok, True)
        self.assertTrue(pl._last_result["ok"], pl._last_result)
        kinds = [k for k, _ in pr.events if k in ("commands", "set_job")]
        self.assertEqual(kinds[-2:], ["commands", "set_job"])
        sent = [v for k, v in pr.events if k == "commands" and "M109 S200" in v][0]
        self.assertEqual(sent, pre)
        self.assertEqual(pr.set_job_calls[-1][1], pl._last_result["pos"])

    def test_plain_resume_has_no_preamble(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr, assisted_resume=True)
        self.make_journal(pl)
        self.go(pl)
        self.assertTrue(pl._last_result["ok"])
        self.assertFalse(any(k == "commands" and "M109 S200" in v for k, v in pr.events))

    def test_heaters_may_not_change_under_a_non_reheat_plan_but_cold_is_fine_for_reheat(self):
        pr, pl = self.setup_cold()
        self.go(pl, confirm=False)
        pr.replies = ["X:20.00 Y:20.00 Z:0.20 E:3.00 Count X:0", "ok T:150.0 /0.0 B:20.0 /0.0 @:0"]
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, pl._plan["token"], True)
        self.assertTrue(pl._last_result["ok"], pl._last_result)

    def check_purge(self, on):
        pr, pl = self.setup_cold(purge_line=on)
        self.go(pl, confirm=False)
        self.assertIsNotNone(pl._plan, pl._last_result)
        L = pl._plan["preamble"]
        self.assertEqual("G1 Z0.40 F240" in L, on)
        self.assertEqual("G4 P3000" in L, not on)

    def test_purge_line_on_the_bed_when_there_is_room(self):
        self.check_purge(True)

    def test_purge_line_off_purges_in_the_air(self):
        self.check_purge(False)

    def test_assisted_refuses_when_there_is_no_free_spot_to_purge(self):
        pr, pl = self.setup_cold(park_margin=500.0, purge_line=False)
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("assisted resume impossible", pl._last_result["reason"])
        self.assertEqual(pr.set_job_calls, [])

    def test_assisted_refuses_non_lowerleft_bed(self):
        pr, pl = self.setup_cold()
        pl._bed = lambda: None
        self.go(pl)
        self.assertIn("lower-left", pl._last_result["reason"])
        self.assertEqual(pr.set_job_calls, [])

    def test_assisted_still_refuses_a_moved_printer(self):
        pr = Printer(replies=["X:99.00 Y:20.00 Z:0.20 E:3.00 Count X:0", COLD[1]])
        pl = self.plugin(pr, assisted_resume=True)
        self.aged(self.make_journal(pl))
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertEqual(pr.set_job_calls, [])

    def test_before_print_started_script_blocks_resume(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        pl._start_script = lambda: "G28\n"
        self.go(pl)
        self.assertFalse(pl._last_result["ok"])
        self.assertIn("beforePrintStarted", pl._last_result["reason"])
        self.assertEqual(pr.set_job_calls, [])
        self.assertIsNone(pl._plan)
        self.assertNotIn("appeared", pl._last_result["reason"])

    def test_script_appearing_between_plan_and_confirm_blocks_start(self):
        pr = Printer(replies=GOOD)
        pl = self.plugin(pr)
        self.make_journal(pl)
        self.go(pl, confirm=False)
        pl._start_script = lambda: "G28"
        self.assertTrue(pl._resume_lock.acquire(blocking=False))
        pl._guarded(pl._execute, pl._plan["token"] if pl._plan else "x")
        self.assertFalse(pl._last_result["ok"])
        self.assertEqual(pr.set_job_calls, [])

    def test_start_script_detection_ignores_comments_and_blank_lines(self):
        pl = self.plugin()
        load = mock.Mock()
        pl._settings.settings = mock.Mock(loadScript=load)
        for script, blocks in (("; just a note\n\n   \n", False), ("; note\nG28 ; home\n", True), (None, False)):
            load.return_value = script
            self.assertEqual(bool(m.CrashResumePlugin._start_script(pl)), blocks)

    def test_startup_probe_falls_back_to_250000_when_recorded_baud_is_garbage(self):
        pl = self.plugin(probe_on_startup=True)
        self.make_journal(pl, with_n=True)
        pl._refresh_pending()
        opened = []

        def serial_factory(port, baud, **kw):
            opened.append(baud)

            class Ser:
                def __init__(s):
                    s.w = False

                def reset_input_buffer(s):
                    pass

                def write(s, b):
                    s.w = True

                def read(s, n):
                    if baud != 250000:
                        return b"\x80\xa8" if not s.w else b""
                    return (
                        b"Error:Line Number is not Last Line Number+1, Last Line: 106\nResend: 107\nok\n"
                        if s.w
                        else b""
                    )

                def close(s):
                    pass

            return Ser()

        with mock.patch.object(m, "serial", mock.Mock(Serial=serial_factory)):
            pl._startup_probe()
        self.assertEqual(opened, [115200, 250000])
        self.assertEqual(pl._startup_probe_result["baud"], 250000)
        self.assertEqual(pl._startup_probe_result["n"], 106)
        self.assertEqual(pl._probe_state, "done")


if __name__ == "__main__":
    unittest.main()
