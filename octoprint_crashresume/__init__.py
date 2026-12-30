"""OctoPrint Crash Resume.

Journals the byte offset of every gcode line streamed to the printer. After OctoPrint dies
(the printer keeps its position and heat), recovers by asking the printer where it is (M114,
M105, optionally the last accepted line number), matching that against a simulation of the
gcode, and restarting the stream at that line after a confirmation. No homing, no generated
file. Refuses whenever the evidence is not unambiguous.
"""
import os
import queue
import threading
import time
import uuid

import octoprint.plugin
from octoprint.access.permissions import Permissions

from . import core

__version__ = "0.4.0"
GITHUB_USER = "Yelinz"
GITHUB_REPO = "OctoPrint-CrashResume"
FIRMWARE_DEFAULT_STEPPER_TIMEOUT = 120
LINK_TTL = 90   # seconds a started resume may take to show its first journalled line


class CrashResumePlugin(
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.EventHandlerPlugin,
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.SimpleApiPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.AssetPlugin,
):
    def __init__(self):
        self._journal = None
        self._jlock = threading.Lock()
        self._resume_lock = threading.Lock()   # held while a resume phase runs
        self._pending = None
        self._probe = None                     # queue collecting M114/M105 replies
        self._status = "idle"
        self._last_result = None
        self._journal_failed = False
        self._conn = None                      # (port, baudrate) of the live serial connection
        self._startup_probe_result = None
        self._probe_state = "disabled"
        self._plan = None                      # verified resume plan waiting for confirmation
        self._link = None                      # dict(prev_path, rel, pos, first_pos, method, expires) of a started resume
        self._failed_path = None               # journal abandoned after a write error (finished by PrintDone/Cancelled)
        self._closed_at = 0.0
        self._meta = {}                        # sha/utf8/stepper of the live journal, re-stated periodically
        self._since_meta = 0
        self._stepper_changed = False

    # ---------------------------------------------------------------- settings
    def get_settings_defaults(self):
        return dict(
            stepper_timeout_s=600,  # M84 S<n> during prints (firmware default 120); 0 = don't touch
            restore_timeout_s=FIRMWARE_DEFAULT_STEPPER_TIMEOUT,
            gap_margin_s=60,        # refuse if the printer stood still longer than timeout - margin
            window=64,              # how many of the last sent lines are position candidates
            keep_days=7,
            probe_on_startup=False,  # open the serial port once at startup to ask Marlin for its last line number
            auto_confirm=False,      # start the resumed print without a confirm step
            confirm_ttl_s=60,        # a verified plan expires after this long
            probe_bauds="250000,115200",   # extra rates tried by the startup probe after the one OctoPrint recorded
            # Assisted resume: also resume when the firmware's idle timeout switched the heaters off and the
            # steppers released (host down > ~10 min). Reheats to the journalled targets, purges beside the
            # part, never homes. Needs an explicit acknowledgement of the risks, never auto-confirmed.
            assisted_resume=False,
            lift_mm=15.0, purge_mm=20.0, purge_feed=150.0, retract_mm=0.8, park_margin=10.0,
            purge_line=True,         # purge as a line on the bed when there is room; False = always in the air
        )

    def _max_gap(self, journal=None):
        """Longest tolerated standstill: the stepper timeout the printer ACTUALLY had (journalled when our
        M84 S was sent; firmware default if none was), minus a margin."""
        t = (journal or {}).get("stepper") or FIRMWARE_DEFAULT_STEPPER_TIMEOUT
        return max(0, t - self._settings.get_int(["gap_margin_s"]))

    def _bed(self):
        """(width, depth, height) of a lower-left-origin bed, else None (the park point maths needs it)."""
        try:
            v = self._printer_profile_manager.get_current_or_default()["volume"]
            if v.get("origin", "lowerleft") != "lowerleft":
                return None
            return float(v["width"]), float(v["depth"]), float(v["height"])
        except Exception:
            return None                      # unknown bed: the park-point maths cannot be trusted, so refuse

    def _start_script(self):
        """Text of OctoPrint's beforePrintStarted script if it would run something. OctoPrint runs it for EVERY
        started job, a resume included (typically G28 or a mesh load: fatal in the middle of a print)."""
        try:
            from octoprint.settings import settings as _settings
            text = _settings().loadScript("gcode", "beforePrintStarted", source=True)
        except Exception as ex:             # fail closed: if we cannot tell, assume it would run something
            return "(could not read the beforePrintStarted script: %s)" % ex
        lines = [l.strip() for l in (text or "").splitlines()]
        return text if any(l and not l.startswith(";") for l in lines) else None

    # ---------------------------------------------------------------- paths / state
    def _jdir(self):
        d = os.path.join(self.get_plugin_data_folder(), "journals")
        os.makedirs(d, exist_ok=True)
        return d

    def _prune(self):
        cutoff = time.time() - self._settings.get_int(["keep_days"]) * 86400
        d = self._jdir()
        for n in os.listdir(d):
            p = os.path.join(d, n)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except OSError:
                pass

    def _live_path(self):
        j = self._journal
        return j.path if j else None

    def _plan_valid(self):
        if self._plan and time.time() > self._plan["expires"]:
            self._plan = None
        return self._plan

    def _refresh_pending(self):
        self._pending = core.find_unfinished(self._jdir(), exclude=self._live_path())

    def _recompute_status(self):
        """One rule for the externally visible status (callers hold no transient phase)."""
        if self._plan_valid():
            self._status = "awaiting_confirmation"
        elif self._journal is not None:
            self._status = "recording"
        elif self._pending:
            self._status = "pending"
        else:
            self._status = "idle"

    # ---------------------------------------------------------------- lifecycle
    def on_after_startup(self):
        self._prune()
        self._refresh_pending()
        self._recompute_status()
        if self._pending:
            self._logger.warning(
                "Interrupted print found: %s (%d recent lines journalled). "
                "Resume it from the Crash Resume panel in the sidebar, or through the API.",
                self._pending["header"].get("name"), len(self._pending["sent"]))
            self._maybe_start_probe()

    def _maybe_start_probe(self):
        if not self._settings.get_boolean(["probe_on_startup"]):
            self._probe_state = "disabled"
            return
        try:
            autoconnect = self._settings.global_get_boolean(["printerConnection", "autoconnect"])
        except Exception:
            autoconnect = False
        if autoconnect or self._printer.is_operational():
            # OctoPrint connects (and sends M110 N0) before plugins start: Marlin's last line number is gone
            self._probe_state = "skipped: autoconnect is on or the printer is already connected"
            self._logger.info("startup probe %s", self._probe_state)
            return
        self._probe_state = "running"
        threading.Thread(target=self._startup_probe, daemon=True, name="crashresume-probe").start()

    def _startup_probe(self):
        """Before OctoPrint connects, open the port once and ask Marlin which numbered line it
        accepted last. Wait for state 'done' before connecting the printer."""
        p = self._pending
        h = p["header"]
        port, baud = h.get("port"), h.get("baud")
        if not port:
            self._probe_state = "skipped: journal has no port"
            return
        try:
            import serial
            bauds = [baud] if isinstance(baud, int) and baud > 0 else []
            bauds += [int(b) for b in str(self._settings.get(["probe_bauds"]) or "").replace(";", ",").split(",")
                      if b.strip().isdigit()]
            res = core.probe_bauds(lambda b: serial.Serial(port, b, timeout=0.3, exclusive=True), bauds)
            res.update(journal=p["path"], ts=time.time())
            self._startup_probe_result = res
            self._probe_state = "done" if res["n"] is not None and not res["reset"] else (
                "board reset when the port opened" if res["reset"] else
                "no reply (printer busy or silent); do not rely on the probe")
            self._logger.info("startup probe: last accepted line N=%s reset=%s alive=%s baud=%s tried=%s",
                              res["n"], res["reset"], res.get("alive"), res.get("baud"), res.get("tried"))
        except Exception:
            self._probe_state = "failed (port busy or unavailable)"
            self._logger.exception("startup probe failed; falling back to position matching")

    def on_event(self, event, payload):
        if event == "Connected":
            self._conn = (payload.get("port"), payload.get("baudrate"))
        elif event == "PrintStarted":
            self._plan = None
            self._journal_failed = False
            self._ensure_journal(payload.get("origin"), payload.get("path"), payload.get("name"))
        elif event in ("PrintDone", "PrintCancelled"):
            self._close_journal("done" if event == "PrintDone" else "cancelled", final=True)
        elif event == "PrintFailed":
            # Not final: a graceful shutdown or a USB glitch also lands here. The journal stays
            # recoverable; the position gate and the user decide.
            self._close_journal("failed", final=False)

    def _ensure_journal(self, origin, rel, name):
        """Open a journal for the running job (idempotent). Called from the first streamed file line
        as well as PrintStarted, so no line is missed."""
        with self._jlock:
            if self._journal is not None or self._journal_failed or origin != "local" or not rel:
                return
            try:
                path = self._file_manager.path_on_disk("local", rel)
                size, mtime = os.path.getsize(path), os.path.getmtime(path)
                self._plan = None
                link = self._link
                if link and (time.time() > link["expires"] or link["rel"] != rel):
                    link = None   # a resume that never happened, or an unrelated job
                stamp = int(time.time() * 1000)
                while os.path.exists(os.path.join(self._jdir(), "%013d.jsonl" % stamp)):
                    stamp += 1      # names sort chronologically and never collide
                j = core.Journal(os.path.join(self._jdir(), "%013d.jsonl" % stamp))
                port, baud = self._conn or (None, None)
                j.write(t="h", name=name or rel, rel=rel, path=path, size=size, mtime=mtime,
                        port=port, baud=baud, boot_id=core.boot_id())
                self._journal = j
                self._journal_link = link
                self._meta, self._since_meta = {}, 0
                if link and link.get("sha"):    # resumed job: the file was fingerprinted moments ago
                    self._meta = dict(sha256=link["sha"], utf8=True)
                    j.write(t="sha", **self._meta)
                need_sha = "sha256" not in self._meta
            except Exception:
                self._logger.exception("cannot open journal; this job will not be resumable")
                self._journal_failed = True
                return
        if need_sha:
            threading.Thread(target=self._write_sha, args=(path, self._journal), daemon=True).start()
        t = self._settings.get_int(["stepper_timeout_s"])
        if t > 0:
            self._stepper_changed = True
            self._printer.commands(["M84 S%d" % t], tags={"plugin:crashresume"})
        self._pending = None
        self._recompute_status()

    _journal_link = None

    def _write_sha(self, path, journal):
        try:
            sha, utf8 = core.file_fingerprint(path)
            with self._jlock:
                if self._journal is journal and journal is not None:   # not a later job's journal
                    self._meta.update(sha256=sha, utf8=utf8)
                    journal.write(t="sha", sha256=sha, utf8=utf8)
        except Exception:
            self._logger.exception("sha256 of job file failed")

    def _close_journal(self, reason, final, failed=False):
        with self._jlock:
            j, self._journal = self._journal, None
            self._journal_link = None
            self._plan = None
            self._closed_at = time.time()
            if not failed:
                self._journal_failed = False
            if j is None:
                if final:
                    self._restore_stepper()       # also after a job whose journalling broke
                if final and self._failed_path:   # the job whose journalling broke has now really ended
                    try:
                        core.append_record(self._failed_path, t="e", why=reason)
                    except OSError:
                        self._logger.exception("cannot finish abandoned journal")
                    self._failed_path = None
                    self._refresh_pending()
                    if not self._resume_lock.locked():
                        self._recompute_status()
                return
            if failed:
                self._failed_path = j.path
            try:
                # a job whose journalling broke can never be resumed safely: finish it ('e'), do not leave it pending
                j.write(t="e" if (final or failed) else "x", why=reason)
            except Exception:
                self._logger.exception("cannot write journal end record")
                try:   # the journal object may be what broke; try a fresh open so a broken journal is never left pending
                    core.append_record(j.path, t="e" if (final or failed) else "x", why=reason)
                except Exception:
                    self._logger.exception("cannot write journal end record (fallback); a full disk? the journal may stay pending")
            finally:
                try:
                    j.close()
                except Exception:
                    self._logger.exception("cannot close journal")
        if final:
            self._restore_stepper()
        self._refresh_pending()
        if not self._resume_lock.locked():
            self._recompute_status()

    def _restore_stepper(self):
        if self._stepper_changed and self._printer.is_operational():
            self._stepper_changed = False
            self._printer.commands(["M84 S%d" % self._settings.get_int(["restore_timeout_s"])],
                                   tags={"plugin:crashresume"})

    # ---------------------------------------------------------------- hooks
    def hook_sent(self, comm_instance, phase, cmd, cmd_type, gcode, subcode=None, tags=None, *a, **kw):
        if cmd and cmd[:3] in ("M84", "M18"):
            try:   # whatever its source (our own, the gcode file, a script, the terminal): the timeout the printer now has
                name, prm = core.parse_command(cmd)
                if name in ("M84", "M18") and "S" in prm:
                    with self._jlock:
                        if self._journal:
                            self._meta["s"] = int(prm["S"])
                            self._journal.write(t="m84", s=int(prm["S"]))
            except Exception:
                self._logger.exception("cannot journal stepper timeout")
        if not tags or "source:file" not in tags:
            return
        try:
            pos = line = None
            for t in tags:
                if t.startswith("filepos:"):
                    pos = int(t[8:])
                elif t.startswith("fileline:"):
                    line = int(t[9:])
            if pos is None:
                return
            if self._journal is None:
                lk = self._link
                resuming = lk is not None and time.time() < lk["expires"]
                if not self._printer.is_printing() or (time.time() - self._closed_at < 5 and not resuming):
                    return   # a straggler from a job that just ended
                job = self._printer.get_current_job() or {}
                f = job.get("file") or {}
                self._ensure_journal(f.get("origin"), f.get("path"), f.get("name"))
            n = None
            try:   # N of the line just written: this hook runs on the send thread right after the write
                if comm_instance._needs_checksum(gcode):
                    n = comm_instance._current_line - 1
            except Exception:
                pass
            link = None
            with self._jlock:
                if self._journal:
                    self._journal.write(t="s", l=line, p=pos, n=n)
                    link, self._journal_link = self._journal_link, None
                    self._since_meta += 1
                    if self._since_meta >= 500 and self._meta:   # keep sha/stepper inside the journal's tail window
                        self._journal.write(t="meta", **self._meta)
                        self._since_meta = 0
            if link:
                try:   # a problem with the OLD journal must not take down the healthy new one
                    if pos == link["first_pos"]:   # the stream really continues where the plan said
                        with self._jlock:
                            if self._journal:
                                self._journal.write(t="link", prev=os.path.basename(link["prev_path"]),
                                                    resume_pos=link["pos"], method=link["method"])
                        core.append_record(link["prev_path"], t="e", why="resumed", resume_pos=link["pos"],
                                           method=link["method"])
                    else:
                        self._logger.warning("job restarted from another position; not linking to the interrupted print")
                except Exception:
                    self._logger.exception("cannot link the resumed job to the interrupted one")
                finally:
                    if self._link is link:
                        self._link = None
        except Exception:
            self._logger.exception("journalling failed; disabling for this job")
            self._close_journal("journal-error", final=False, failed=True)
            self._journal_failed = True

    def hook_received(self, comm_instance, line, *a, **kw):
        q = self._probe
        if q is not None:
            q.put(line)
        return line

    # ---------------------------------------------------------------- UI (a sidebar panel on top of the API)
    def get_template_configs(self):
        return [dict(type="sidebar", name="Crash Resume", icon="fas fa-redo", custom_bindings=True,
                     data_bind="visible: panelVisible", styles_wrapper=["display: none;"])]

    def is_template_autoescaped(self):
        return True

    def get_assets(self):
        return dict(js=["js/crashresume.js"])

    # ---------------------------------------------------------------- API
    def is_api_protected(self):
        return True

    def get_api_commands(self):
        return dict(resume=[], confirm=["token"], discard=[])   # confirm also takes acknowledge (bool)

    def on_api_get(self, request):
        import flask
        if not self._resume_lock.locked():
            self._recompute_status()
        p, plan = self._pending, self._plan_valid()
        pr = self._startup_probe_result
        return flask.jsonify(
            status=self._status,
            busy=self._resume_lock.locked(),
            last_result=self._last_result,
            probe=dict(state=self._probe_state, n=pr and pr.get("n"), reset=pr and pr.get("reset")),
            awaiting_confirmation=None if not plan else dict(
                token=plan["token"] if Permissions.PRINT.can() else None,
                expires_in=round(plan["expires"] - time.time(), 1), percent=plan.get("percent"),
                lineno=plan["lineno"], method=plan["method"], observed=plan["observed"],
                warnings=plan.get("warnings", []), reheat=plan.get("reheat", False),
                preamble=plan.get("preamble", []) if Permissions.PRINT.can() else None),
            pending=None if not p else dict(
                name=p["header"].get("name"), recent_lines=len(p["sent"]), last_ts=p["last_ts"],
                age_s=round(time.time() - (p["last_ts"] or 0), 1), prev=(p.get("link") or {}).get("prev")),
            max_gap_s=self._max_gap(p))

    def on_api_command(self, command, data):
        import flask
        if not Permissions.PRINT.can():
            return flask.make_response("insufficient permissions", 403)
        if not self._resume_lock.acquire(blocking=False):
            return flask.make_response("a resume step is already running", 409)
        if command == "discard":
            try:
                self._plan = None
                if self._journal is not None and self._pending and self._pending["path"] == self._journal.path:
                    return flask.make_response("that journal belongs to the running job", 409)
                if self._pending:
                    core.append_record(self._pending["path"], t="e", why="discarded")
                    if self._settings.get_int(["stepper_timeout_s"]) > 0:   # the crashed job left the long timeout set
                        self._stepper_changed = True
                        self._restore_stepper()
                self._refresh_pending()
                self._recompute_status()
            finally:
                self._resume_lock.release()
            return flask.jsonify(ok=True)
        if command == "resume":
            if not self._pending or self._printer.is_printing():
                self._resume_lock.release()
                return flask.make_response("nothing to resume", 404)
            self._plan = None
            try:
                threading.Thread(target=self._guarded, args=(self._prepare,), daemon=True, name="crashresume").start()
            except Exception:
                self._resume_lock.release()
                raise
            return flask.jsonify(ok=True, started=True)
        if command == "confirm":
            plan = self._plan_valid()
            if not plan or plan["token"] != data.get("token"):   # checked under the lock
                self._resume_lock.release()
                return flask.make_response("no matching plan (expired or replaced); run resume again", 404)
            ack = data.get("acknowledge") is True
            if plan.get("warnings") and not ack:
                self._resume_lock.release()
                return flask.make_response("this plan has warnings (see warnings in the status): confirm with "
                                           "acknowledge=true once you checked them", 400)
            try:
                threading.Thread(target=self._guarded, args=(self._execute, plan["token"], ack), daemon=True,
                                 name="crashresume").start()
            except Exception:
                self._resume_lock.release()
                raise
            return flask.jsonify(ok=True, started=True)
        self._resume_lock.release()
        return flask.make_response("unknown command", 400)

    def _result(self, **kw):
        kw.pop("state", None)
        kw.pop("tstate", None)
        self._last_result = {k: v for k, v in kw.items() if k != "token"}
        self._plugin_manager.send_plugin_message(self._identifier, kw)
        self._logger.info("resume result: %s", self._last_result)

    def _guarded(self, fn, *args):
        """Run a resume phase. The caller already holds self._resume_lock; always release it."""
        try:
            fn(*args)
        except Exception:
            self._logger.exception("resume failed")
            self._plan = None
            self._link = None
            self._result(ok=False, reason="internal error, see log")
        finally:
            self._probe = None
            self._refresh_pending()
            self._recompute_status()
            self._resume_lock.release()

    def _ready(self):
        return self._printer.is_ready() and self._printer.is_operational()

    def _ask_printer(self, timeout=15):
        """M114 + M105 through OctoPrint's own connection -> (position tuple|None, temps|None)."""
        q = self._probe = queue.Queue()
        self._printer.commands(["M114", "M105"], tags={"plugin:crashresume"})
        pos = temps = None
        deadline = time.time() + timeout
        while time.time() < deadline and (pos is None or temps is None):
            try:
                line = q.get(timeout=1)
            except queue.Empty:
                continue
            pos = pos or core.parse_m114(line)
            temps = temps or core.parse_temps(line)
        self._probe = None
        return pos, temps

    @staticmethod
    def _file_matches(h, path):
        return os.path.exists(path) and os.path.getsize(path) == h["size"] and \
            abs(os.path.getmtime(path) - h["mtime"]) <= 1

    def _prepare(self):
        """Phase 1: verify everything and build a plan. Starts nothing."""
        self._status = "probing"
        p = self._pending
        h = p["header"]
        path = h["path"]
        if not self._ready():
            return self._result(ok=False, reason="printer not connected, or not idle")
        if self._start_script():
            return self._result(ok=False, reason="OctoPrint's 'beforePrintStarted' GCODE script is not empty and "
                                                 "would run (e.g. homing) before the resumed stream: empty it "
                                                 "(Settings > GCODE Scripts) and run resume again")
        if not self._file_matches(h, path):
            return self._result(ok=False, reason="gcode file changed or missing since the print")
        if not p.get("sha"):
            return self._result(ok=False, reason="no file fingerprint (SHA-256) was journalled for that print "
                                                 "(too short, or hashing had not finished): cannot verify the file")
        if not p.get("utf8", True):
            return self._result(ok=False, reason="gcode is not valid UTF-8: byte offsets cannot be trusted")
        if core.file_sha256(path) != p["sha"]:
            return self._result(ok=False, reason="gcode file content differs from the printed one")

        pos_obs, temps = self._ask_printer()
        window = self._settings.get_int(["window"])
        offsets = [pp for _, pp in p["sent"][-window:]]
        probe = self._startup_probe_result
        if probe and probe.get("journal") != p["path"]:
            probe = None
        p["next_pos"] = core.next_line_end(path, p["sent"][-1][1]) if p["sent"] else None
        if p["next_pos"]:
            offsets.append(p["next_pos"])
        if probe and probe.get("n") is not None:
            tgt = core.probe_target(p, probe["n"])
            if tgt:
                offsets.append(tgt[2])
                if probe["n"] > tgt[0] and p["next_pos"] and tgt[0] == p["sent_n"][-1][0]:
                    offsets.append(p["next_pos"])
        states, unknown = core.simulate_candidates(path, offsets)
        rebooted = bool(h.get("boot_id")) and core.boot_id() is not None and h["boot_id"] != core.boot_id()
        assist = self._settings.get_boolean(["assisted_resume"])
        scan = None
        if rebooted and pos_obs and p["sent"] and not (probe and probe.get("n") is not None):
            scan = core.scan_position(path, p["sent"], pos_obs, window=window)
        d = core.decide(p, pos_obs, temps, states, probe=probe, unknown=unknown, window=window,
                        max_gap=self._max_gap(p), require_probe=rebooted, assist=assist, scan=scan)
        d["strict_gap"] = not assist      # a warning must not switch the standstill limit off
        d["observed"] = pos_obs
        d["temps"] = temps
        if d["ok"] and not assist and time.time() - p["last_ts"] > self._max_gap(p):
            d.update(ok=False, reason="too much time passed while verifying; position no longer trusted")
        if not d["ok"]:
            return self._result(**d)
        d.setdefault("warnings", [])
        d.setdefault("reheat", False)
        d["preamble"] = []
        if d["reheat"]:
            bed = self._bed()
            try:
                if bed is None:
                    raise ValueError("only printers with a lower-left bed origin are supported")
                g = self._settings.get_float
                pre = core.build_preamble(
                    d["state"], pos_obs, core.survey(path, d["pos"]), bed=bed, lift=g(["lift_mm"]),
                    purge=g(["purge_mm"]), purge_feed=g(["purge_feed"]), retract=g(["retract_mm"]),
                    margin=g(["park_margin"]), purge_line=self._settings.get_boolean(["purge_line"]))
            except ValueError as ex:
                d.update(ok=False, reason="assisted resume impossible: %s" % ex)
                return self._result(**d)
            d["preamble"] = pre["lines"]
            d["park"] = pre["park"]

        ttl = self._settings.get_int(["confirm_ttl_s"])
        token = uuid.uuid4().hex
        self._plan = dict(d, token=token, expires=time.time() + ttl, journal=p["path"], size=h["size"],
                          percent=round(100.0 * d["pos"] / max(1, h["size"]), 1))
        self._result(awaiting_confirmation=True, needs_ack=bool(d["warnings"]), expires_in=ttl, **d)   # token: GET only
        if self._settings.get_boolean(["auto_confirm"]) and not d["warnings"]:   # risks are never auto-accepted
            self._execute(token)

    def _safe_stop(self):
        """The preamble was queued but the job did not start: lift clear and switch the heaters off."""
        try:
            self._printer.commands(["G91", "G1 Z5 F240", "G90", "M104 S0", "M140 S0", "M107"],
                                   tags={"plugin:crashresume"})
        except Exception:
            self._logger.exception("could not queue the safe-stop sequence")

    def _execute(self, token, ack=False):
        """Phase 2: re-verify, then start the stream at the planned offset (after the reheat preamble, if any)."""
        plan, p = self._plan_valid(), self._pending
        if not plan or not p or plan["token"] != token:
            return self._result(ok=False, reason="plan expired or replaced; run resume again")
        if p["path"] != plan["journal"]:
            self._plan = None
            return self._result(ok=False, reason="the interrupted print changed since the plan was made; run resume again")
        if plan.get("warnings") and not ack:
            return self._result(ok=False, reason="the plan has warnings that must be acknowledged; confirm again "
                                                 "with acknowledge=true: " + "; ".join(plan["warnings"]))
        self._plan = None
        h = p["header"]
        path = h["path"]
        if self._printer.is_printing() or not self._ready():
            return self._result(ok=False, reason="printer no longer ready")
        if self._start_script():
            return self._result(ok=False, reason="a 'beforePrintStarted' GCODE script appeared since the plan was made")
        if (plan.get("strict_gap") or not plan.get("warnings")) and time.time() - p["last_ts"] > self._max_gap(p):
            return self._result(ok=False, reason="too much time passed; position no longer trusted")
        if not self._file_matches(h, path):
            return self._result(ok=False, reason="gcode file changed since the plan was made")
        self._status = "probing"
        pos_now, temps_now = self._ask_printer(timeout=10)
        if pos_now is None or any(abs(a - b) > 0.01 for a, b in zip(pos_now, plan["observed"])):
            return self._result(ok=False, reason="printer moved since the plan was made (%s -> %s)"
                                % (plan["observed"], pos_now))
        if not temps_now or temps_now[1] is None:
            why = "no M105 reply"
        else:    # a reheat plan expects cold heaters; any other plan expects the journalled temperatures
            why = None if plan.get("reheat") else core.check_temps(temps_now, plan["tstate"])
        if why:
            return self._result(ok=False, reason="heaters changed since the plan was made: " + why)
        self._status = "resuming"
        rel = h.get("rel") or h["name"]
        self._link = dict(prev_path=p["path"], rel=rel, pos=plan["pos"], method=plan["method"],
                          first_pos=core.next_line_end(path, plan["pos"]), sha=p.get("sha"), expires=time.time() + LINK_TTL)
        job = self._file_manager.create_job("local", rel)
        queued = False
        try:
            if plan.get("preamble"):
                # printer.commands() goes straight into OctoPrint's send queue while the printer is operational,
                # whereas the job's start marker goes into the job queue, which is served only after it: the whole
                # preamble (lift, reheat, purge beside the part, return, lower, restore) precedes the resumed stream.
                if self._printer.is_printing() or not self._ready():
                    return self._result(ok=False, reason="printer no longer ready")
                self._printer.commands(plan["preamble"], tags={"plugin:crashresume"})
                queued = True
            self._printer.set_job(job, print_after_select=True, pos=plan["pos"])
        except Exception:
            if queued:
                self._safe_stop()
            raise
        deadline = time.time() + 30
        while time.time() < deadline and not self._printer.is_printing():
            time.sleep(0.2)
        if queued and not self._printer.is_printing():
            self._safe_stop()      # set_job returns silently if the printer is busy/unsupported: do not leave a hot nozzle on the part
        if not self._printer.is_printing():
            # keep self._link: if the job still starts within LINK_TTL it is linked correctly
            return self._result(ok=False, reason="OctoPrint did not start the job (printer busy or job unsupported). "
                                                 "%sThe interrupted print is still pending"
                                                 % ("The preamble was already queued: it runs in full, then a lift "
                                                    "and heaters-off follow. " if queued else ""))
        # The old journal is closed only when the new one has journalled its first streamed line (hook_sent).
        self._result(ok=True, awaiting_first_line=True, **{k: v for k, v in plan.items() if k not in ("token", "ok")})

    def get_update_information(self):
        return dict(
            crashresume=dict(
                displayName=__plugin_name__,
                displayVersion=self._plugin_version,
                type="github_release",
                user=GITHUB_USER,
                repo=GITHUB_REPO,
                current=self._plugin_version,
                pip="https://github.com/%s/%s/archive/{target_version}.zip" % (GITHUB_USER, GITHUB_REPO),
            )
        )


__plugin_name__ = "Crash Resume"
__plugin_version__ = __version__
__plugin_author__ = "Yelinz"
__plugin_url__ = "https://github.com/%s/%s" % (GITHUB_USER, GITHUB_REPO)
__plugin_license__ = "AGPLv3"
__plugin_pythoncompat__ = ">=3.10,<4"


def __plugin_load__():
    global __plugin_implementation__, __plugin_hooks__
    __plugin_implementation__ = CrashResumePlugin()
    __plugin_hooks__ = {
        "octoprint.comm.protocol.gcode.sent": __plugin_implementation__.hook_sent,
        "octoprint.comm.protocol.gcode.received": __plugin_implementation__.hook_received,
        "octoprint.plugin.softwareupdate.check_config": __plugin_implementation__.get_update_information,
    }
