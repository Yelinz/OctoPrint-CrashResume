"""Resume a streamed print after OctoPrint crashed while the printer kept its position."""
import os
import queue
import threading
import time
import uuid

import flask
import octoprint.plugin
import serial
from octoprint.access.permissions import Permissions
from octoprint.events import Events

from . import core

GITHUB_USER = "Yelinz"
GITHUB_REPO = "OctoPrint-CrashResume"
FIRMWARE_DEFAULT_STEPPER_TIMEOUT = 120
LINK_TTL = 90
LATE_LINES_S = 5
META_EVERY = 500
SETTING_LIMITS = dict(
    stepper_timeout_s=(0, 7200),
    restore_timeout_s=(1, 7200),
    gap_margin_s=(0, 600),
    keep_days=(1, 365),
    confirm_ttl_s=(10, 600),
    lift_mm=(1, 100),
    purge_mm=(0, 200),
    purge_feed=(10, 1000),
    retract_mm=(0, 8),
    park_margin=(5, 100),
)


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
        self._resume_lock = threading.Lock()
        self._pending = None
        self._probe = None
        self._status = "idle"
        self._last_result = None
        self._journal_failed = False
        self._conn = None
        self._startup_probe_result = None
        self._probe_state = "disabled"
        self._plan = None
        self._link = None
        self._journal_link = None
        self._failed_path = None
        self._closed_at = 0.0
        self._meta = {}
        self._since_meta = 0
        self._stepper_changed = False

    def get_settings_defaults(self):
        return dict(
            stepper_timeout_s=600,
            restore_timeout_s=FIRMWARE_DEFAULT_STEPPER_TIMEOUT,
            gap_margin_s=60,
            window=64,
            keep_days=7,
            probe_on_startup=False,
            auto_confirm=False,
            confirm_ttl_s=60,
            probe_bauds="250000,115200",
            assisted_resume=False,
            lift_mm=15.0, purge_mm=20.0, purge_feed=150.0, retract_mm=0.8, park_margin=10.0,
            purge_line=True,
        )

    def on_settings_save(self, data):
        defaults = self.get_settings_defaults()
        for key, (low, high) in SETTING_LIMITS.items():
            if key not in data:
                continue
            try:
                data[key] = type(defaults[key])(max(low, min(high, float(data[key]))))
            except (TypeError, ValueError):
                del data[key]
        return super().on_settings_save(data)

    def _max_gap(self, journal=None):
        timeout = (journal or {}).get("stepper") or FIRMWARE_DEFAULT_STEPPER_TIMEOUT
        return max(0, timeout - self._settings.get_int(["gap_margin_s"]))

    def _bed(self):
        volume = self._printer_profile_manager.get_current_or_default()["volume"]
        if volume.get("origin", "lowerleft") != "lowerleft":
            return None
        return float(volume["width"]), float(volume["depth"]), float(volume["height"])

    def _start_script(self):
        text = self._settings.settings.loadScript("gcode", "beforePrintStarted", source=True)
        lines = [line.strip() for line in (text or "").splitlines()]
        return text if any(line and not line.startswith(";") for line in lines) else None

    def _jdir(self):
        path = os.path.join(self.get_plugin_data_folder(), "journals")
        os.makedirs(path, exist_ok=True)
        return path

    def _prune(self):
        cutoff = time.time() - self._settings.get_int(["keep_days"]) * 86400
        directory = self._jdir()
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass

    def _live_path(self):
        journal = self._journal
        return journal.path if journal else None

    def _plan_valid(self):
        if self._plan and time.time() > self._plan["expires"]:
            self._plan = None
        return self._plan

    def _refresh_pending(self):
        self._pending = core.find_unfinished(self._jdir(), exclude=self._live_path())

    def _recompute_status(self):
        if self._plan_valid():
            self._status = "awaiting_confirmation"
        elif self._journal is not None:
            self._status = "recording"
        elif self._pending:
            self._status = "pending"
        else:
            self._status = "idle"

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
        autoconnect = self._settings.global_get_boolean(["printerConnection", "autoconnect"])
        if autoconnect or self._printer.is_operational():
            # OctoPrint's connect handshake (M110 N0) has already reset Marlin's line number
            self._probe_state = "skipped: autoconnect is on or the printer is already connected"
            self._logger.info("startup probe %s", self._probe_state)
            return
        self._probe_state = "running"
        threading.Thread(target=self._startup_probe, daemon=True, name="crashresume-probe").start()

    def _startup_probe(self):
        pending = self._pending
        header = pending["header"]
        port, baud = header.get("port"), header.get("baud")
        if not port:
            self._probe_state = "skipped: journal has no port"
            return
        try:
            bauds = [baud] if isinstance(baud, int) and baud > 0 else []
            bauds += [int(rate) for rate in str(self._settings.get(["probe_bauds"]) or "").replace(";", ",").split(",")
                      if rate.strip().isdigit()]
            result = core.probe_bauds(lambda rate: serial.Serial(port, rate, timeout=0.3, exclusive=True), bauds)
            result.update(journal=pending["path"], ts=time.time())
            self._startup_probe_result = result
            self._probe_state = "done" if result["n"] is not None and not result["reset"] else (
                "board reset when the port opened" if result["reset"] else
                "no reply (printer busy or silent); do not rely on the probe")
            self._logger.info("startup probe: last accepted line N=%s reset=%s alive=%s baud=%s tried=%s",
                              result["n"], result["reset"], result.get("alive"), result.get("baud"),
                              result.get("tried"))
        except (OSError, ValueError):
            self._probe_state = "failed (port busy or unavailable)"
            self._logger.exception("startup probe failed; falling back to position matching")

    def on_event(self, event, payload):
        if event == Events.CONNECTED:
            self._conn = (payload.get("port"), payload.get("baudrate"))
        elif event == Events.PRINT_STARTED:
            self._plan = None
            self._journal_failed = False
            self._ensure_journal(payload.get("origin"), payload.get("path"), payload.get("name"))
        elif event in (Events.PRINT_DONE, Events.PRINT_CANCELLED):
            self._close_journal("done" if event == Events.PRINT_DONE else "cancelled", final=True)
        elif event == Events.PRINT_FAILED:
            self._close_journal("failed", final=False)

    def _ensure_journal(self, origin, rel, name):
        with self._jlock:
            if self._journal is not None or self._journal_failed or origin != "local" or not rel:
                return
            try:
                path = self._file_manager.path_on_disk("local", rel)
                size, mtime = os.path.getsize(path), os.path.getmtime(path)
                self._plan = None
                link = self._link
                if link and (time.time() > link["expires"] or link["rel"] != rel):
                    link = None
                stamp = int(time.time() * 1000)
                while os.path.exists(os.path.join(self._jdir(), f"{stamp:013d}.jsonl")):
                    stamp += 1
                journal = core.Journal(os.path.join(self._jdir(), f"{stamp:013d}.jsonl"))
                port, baud = self._conn or (None, None)
                journal.write(t="h", name=name or rel, rel=rel, path=path, size=size, mtime=mtime,
                              port=port, baud=baud, boot_id=core.boot_id())
                self._journal = journal
                self._journal_link = link
                self._meta, self._since_meta = {}, 0
                if link and link.get("sha"):
                    self._meta = dict(sha256=link["sha"], utf8=True)
                    journal.write(t="sha", **self._meta)
                need_sha = "sha256" not in self._meta
            except Exception:
                self._logger.exception("cannot open journal; this job will not be resumable")
                self._journal_failed = True
                return
        if need_sha:
            threading.Thread(target=self._write_sha, args=(path, self._journal), daemon=True).start()
        timeout = self._settings.get_int(["stepper_timeout_s"])
        if timeout > 0:
            self._stepper_changed = True
            self._printer.commands([f"M84 S{timeout}"], tags={"plugin:crashresume"})
        self._pending = None
        self._recompute_status()

    def _write_sha(self, path, journal):
        try:
            sha, utf8 = core.file_fingerprint(path)
            with self._jlock:
                if self._journal is journal and journal is not None:
                    self._meta.update(sha256=sha, utf8=utf8)
                    journal.write(t="sha", sha256=sha, utf8=utf8)
        except (OSError, ValueError):
            self._logger.exception("sha256 of job file failed")

    def _close_journal(self, reason, final, failed=False):
        with self._jlock:
            journal, self._journal = self._journal, None
            self._journal_link = None
            self._plan = None
            self._closed_at = time.time()
            if not failed:
                self._journal_failed = False
            if journal is None:
                if final:
                    self._restore_stepper()
                if final and self._failed_path:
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
                self._failed_path = journal.path
            try:
                journal.write(t="e" if (final or failed) else "x", why=reason)
            except (OSError, ValueError):
                self._logger.exception("cannot write journal end record")
                try:
                    core.append_record(journal.path, t="e" if (final or failed) else "x", why=reason)
                except OSError:
                    self._logger.exception("cannot write journal end record (fallback); a full disk? "
                                           "the journal may stay pending")
            finally:
                try:
                    journal.close()
                except (OSError, ValueError):
                    self._logger.exception("cannot close journal")
        if final:
            self._restore_stepper()
        self._refresh_pending()
        if not self._resume_lock.locked():
            self._recompute_status()

    def _restore_stepper(self):
        if self._stepper_changed and self._printer.is_operational():
            self._stepper_changed = False
            self._printer.commands([f"M84 S{self._settings.get_int(['restore_timeout_s'])}"],
                                   tags={"plugin:crashresume"})

    def hook_sent(self, comm_instance, phase, cmd, cmd_type, gcode, subcode=None, tags=None, *args, **kwargs):
        if cmd and cmd[:3] in ("M84", "M18"):
            try:
                name, params = core.parse_command(cmd)
                if name in ("M84", "M18") and "S" in params:
                    with self._jlock:
                        if self._journal:
                            self._meta["s"] = int(params["S"])
                            self._journal.write(t="m84", s=int(params["S"]))
            except (OSError, ValueError):
                self._logger.exception("cannot journal stepper timeout")
        if not tags or "source:file" not in tags:
            return
        try:
            pos = line = None
            for tag in tags:
                if tag.startswith("filepos:"):
                    pos = int(tag.removeprefix("filepos:"))
                elif tag.startswith("fileline:"):
                    line = int(tag.removeprefix("fileline:"))
            if pos is None:
                return
            if self._journal is None:
                pending_link = self._link
                resuming = pending_link is not None and time.time() < pending_link["expires"]
                just_closed = time.time() - self._closed_at < LATE_LINES_S
                if not self._printer.is_printing() or (just_closed and not resuming):
                    return
                job = self._printer.get_current_job() or {}
                file = job.get("file") or {}
                self._ensure_journal(file.get("origin"), file.get("path"), file.get("name"))
            try:
                number = comm_instance._current_line - 1 if comm_instance._needs_checksum(gcode) else None
            except AttributeError:
                number = None
            link = None
            with self._jlock:
                if self._journal:
                    self._journal.write(t="s", l=line, p=pos, n=number)
                    link, self._journal_link = self._journal_link, None
                    self._since_meta += 1
                    if self._since_meta >= META_EVERY and self._meta:
                        self._journal.write(t="meta", **self._meta)
                        self._since_meta = 0
            if link:
                try:
                    if pos == link["first_pos"]:
                        with self._jlock:
                            if self._journal:
                                self._journal.write(t="link", prev=os.path.basename(link["prev_path"]),
                                                    resume_pos=link["pos"], method=link["method"])
                        core.append_record(link["prev_path"], t="e", why="resumed", resume_pos=link["pos"],
                                           method=link["method"])
                    else:
                        self._logger.warning("job restarted from another position; "
                                             "not linking to the interrupted print")
                except (OSError, ValueError):
                    self._logger.exception("cannot link the resumed job to the interrupted one")
                finally:
                    if self._link is link:
                        self._link = None
        except Exception:
            self._logger.exception("journalling failed; disabling for this job")
            self._close_journal("journal-error", final=False, failed=True)
            self._journal_failed = True

    def hook_received(self, comm_instance, line, *args, **kwargs):
        replies = self._probe
        if replies is not None:
            replies.put(line)
        return line

    def get_template_configs(self):
        return [dict(type="sidebar", name="Crash Resume", icon="fas fa-redo", custom_bindings=True,
                     data_bind="visible: panelVisible", styles_wrapper=["display: none;"]),
                dict(type="settings", name="Crash Resume", custom_bindings=False)]

    def get_template_vars(self):
        return dict(limits=SETTING_LIMITS)

    def is_template_autoescaped(self):
        return True

    def get_assets(self):
        return dict(js=["js/crashresume.js"])

    def is_api_protected(self):
        return True

    def get_api_commands(self):
        return dict(resume=[], confirm=["token"], discard=[])

    def on_api_get(self, request):
        if not self._resume_lock.locked():
            self._recompute_status()
        pending, plan = self._pending, self._plan_valid()
        probe = self._startup_probe_result
        return flask.jsonify(
            status=self._status,
            busy=self._resume_lock.locked(),
            last_result=self._last_result,
            probe=dict(state=self._probe_state, n=probe and probe.get("n"), reset=probe and probe.get("reset")),
            awaiting_confirmation=None if not plan else dict(
                token=plan["token"] if Permissions.PRINT.can() else None,
                expires_in=round(plan["expires"] - time.time(), 1), percent=plan.get("percent"),
                lineno=plan["lineno"], method=plan["method"], observed=plan["observed"],
                warnings=plan.get("warnings", []), reheat=plan.get("reheat", False),
                preamble=plan.get("preamble", []) if Permissions.PRINT.can() else None),
            pending=None if not pending else dict(
                name=pending["header"].get("name"), recent_lines=len(pending["sent"]), last_ts=pending["last_ts"],
                age_s=round(time.time() - (pending["last_ts"] or 0), 1), prev=(pending.get("link") or {}).get("prev")),
            max_gap_s=self._max_gap(pending))

    def on_api_command(self, command, data):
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
                    if self._settings.get_int(["stepper_timeout_s"]) > 0:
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
            if not plan or plan["token"] != data.get("token"):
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
        internal = ("state", "tstate", "token", "preamble")
        self._last_result = {k: v for k, v in kw.items() if k not in internal}
        self._plugin_manager.send_plugin_message(self._identifier, self._last_result)
        self._logger.info("resume result: %s", self._last_result)

    def _guarded(self, fn, *args):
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
        replies = self._probe = queue.Queue()
        self._printer.commands(["M114", "M105"], tags={"plugin:crashresume"})
        pos = temps = None
        deadline = time.time() + timeout
        while time.time() < deadline and (pos is None or temps is None):
            try:
                line = replies.get(timeout=1)
            except queue.Empty:
                continue
            pos = pos or core.parse_m114(line)
            temps = temps or core.parse_temps(line)
        self._probe = None
        return pos, temps

    @staticmethod
    def _file_matches(header, path):
        return os.path.exists(path) and os.path.getsize(path) == header["size"] and \
            abs(os.path.getmtime(path) - header["mtime"]) <= 1

    def _prepare(self):
        self._status = "probing"
        pending = self._pending
        header = pending["header"]
        path = header["path"]
        if not self._ready():
            return self._result(ok=False, reason="printer not connected, or not idle")
        if self._start_script():
            return self._result(ok=False, reason="OctoPrint's 'beforePrintStarted' GCODE script is not empty and "
                                                 "would run (e.g. homing) before the resumed stream: empty it "
                                                 "(Settings > GCODE Scripts) and run resume again")
        if not self._file_matches(header, path):
            return self._result(ok=False, reason="gcode file changed or missing since the print")
        if not pending.get("sha"):
            return self._result(ok=False, reason="no file fingerprint (SHA-256) was journalled for that print "
                                                 "(too short, or hashing had not finished): cannot verify the file")
        if not pending.get("utf8", True):
            return self._result(ok=False, reason="gcode is not valid UTF-8: byte offsets cannot be trusted")
        if core.file_fingerprint(path)[0] != pending["sha"]:
            return self._result(ok=False, reason="gcode file content differs from the printed one")

        pos_obs, temps = self._ask_printer()
        window = self._settings.get_int(["window"])
        offsets = [offset for _, offset in pending["sent"][-window:]]
        probe = self._startup_probe_result
        if probe and probe.get("journal") != pending["path"]:
            probe = None
        pending["next_pos"] = core.next_line_end(path, pending["sent"][-1][1]) if pending["sent"] else None
        if pending["next_pos"]:
            offsets.append(pending["next_pos"])
        if probe and probe.get("n") is not None:
            target = core.probe_target(pending, probe["n"])
            if target:
                offsets.append(target[2])
                if probe["n"] > target[0] and pending["next_pos"] and target[0] == pending["sent_n"][-1][0]:
                    offsets.append(pending["next_pos"])
        states, unknown = core.simulate_candidates(path, offsets)
        rebooted = bool(header.get("boot_id")) and core.boot_id() is not None and header["boot_id"] != core.boot_id()
        assist = self._settings.get_boolean(["assisted_resume"])
        scan = None
        if rebooted and pos_obs and pending["sent"] and not (probe and probe.get("n") is not None):
            scan = core.scan_position(path, pending["sent"], pos_obs, window=window)
        decision = core.decide(pending, pos_obs, temps, states, probe=probe, unknown=unknown, window=window,
                               max_gap=self._max_gap(pending), require_probe=rebooted, assist=assist, scan=scan)
        decision["strict_gap"] = not assist
        decision["observed"] = pos_obs
        decision["temps"] = temps
        if decision["ok"] and not assist and time.time() - pending["last_ts"] > self._max_gap(pending):
            decision.update(ok=False, reason="too much time passed while verifying; position no longer trusted")
        if not decision["ok"]:
            return self._result(**decision)
        decision.setdefault("warnings", [])
        decision.setdefault("reheat", False)
        decision["preamble"] = []
        if decision["reheat"]:
            bed = self._bed()
            try:
                if bed is None:
                    raise ValueError("only printers with a lower-left bed origin are supported")
                setting = self._settings.get_float
                preamble = core.build_preamble(
                    decision["state"], pos_obs, core.survey(path, decision["pos"]), bed=bed, lift=setting(["lift_mm"]),
                    purge=setting(["purge_mm"]), purge_feed=setting(["purge_feed"]), retract=setting(["retract_mm"]),
                    margin=setting(["park_margin"]), purge_line=self._settings.get_boolean(["purge_line"]))
            except ValueError as ex:
                decision.update(ok=False, reason=f"assisted resume impossible: {ex}")
                return self._result(**decision)
            decision["preamble"] = preamble["lines"]
            decision["park"] = preamble["park"]

        ttl = self._settings.get_int(["confirm_ttl_s"])
        token = uuid.uuid4().hex
        self._plan = dict(decision, token=token, expires=time.time() + ttl, journal=pending["path"],
                          size=header["size"], percent=round(100.0 * decision["pos"] / max(1, header["size"]), 1))
        self._result(awaiting_confirmation=True, needs_ack=bool(decision["warnings"]), expires_in=ttl, **decision)
        if self._settings.get_boolean(["auto_confirm"]) and not decision["warnings"]:
            self._execute(token)

    def _safe_stop(self):
        self._printer.commands(["G91", "G1 Z5 F240", "G90", "M104 S0", "M140 S0", "M107"],
                               tags={"plugin:crashresume"})

    def _execute(self, token, ack=False):
        plan, pending = self._plan_valid(), self._pending
        if not plan or not pending or plan["token"] != token:
            return self._result(ok=False, reason="plan expired or replaced; run resume again")
        if pending["path"] != plan["journal"]:
            self._plan = None
            return self._result(ok=False, reason="the interrupted print changed since the plan was made; "
                                                 "run resume again")
        if plan.get("warnings") and not ack:
            return self._result(ok=False, reason="the plan has warnings that must be acknowledged; confirm again "
                                                 "with acknowledge=true: " + "; ".join(plan["warnings"]))
        self._plan = None
        header = pending["header"]
        path = header["path"]
        if self._printer.is_printing() or not self._ready():
            return self._result(ok=False, reason="printer no longer ready")
        if self._start_script():
            return self._result(ok=False, reason="a 'beforePrintStarted' GCODE script appeared since the plan was made")
        position_must_hold = plan.get("strict_gap") or not plan.get("warnings")
        if position_must_hold and time.time() - pending["last_ts"] > self._max_gap(pending):
            return self._result(ok=False, reason="too much time passed; position no longer trusted")
        if not self._file_matches(header, path):
            return self._result(ok=False, reason="gcode file changed since the plan was made")
        self._status = "probing"
        pos_now, temps_now = self._ask_printer(timeout=10)
        if pos_now is None or any(abs(a - b) > 0.01 for a, b in zip(pos_now, plan["observed"])):
            return self._result(ok=False, reason="printer moved since the plan was made "
                                                 f"({plan['observed']} -> {pos_now})")
        if not temps_now or temps_now[1] is None:
            why = "no M105 reply"
        else:
            why = None if plan.get("reheat") else core.check_temps(temps_now, plan["tstate"])
        if why:
            return self._result(ok=False, reason="heaters changed since the plan was made: " + why)
        self._status = "resuming"
        rel = header.get("rel") or header["name"]
        self._link = dict(prev_path=pending["path"], rel=rel, pos=plan["pos"], method=plan["method"],
                          first_pos=core.next_line_end(path, plan["pos"]), sha=pending.get("sha"),
                          expires=time.time() + LINK_TTL)
        job = self._file_manager.create_job("local", rel)
        queued = False
        try:
            if plan.get("preamble"):
                # commands() is sent before the job's start marker, so the preamble runs first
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
            self._safe_stop()      # set_job fails silently: do not leave a hot nozzle on the part
        if not self._printer.is_printing():
            preamble_note = ("The preamble was already queued: it runs in full, then a lift and heaters-off follow. "
                             if queued else "")
            return self._result(ok=False, reason="OctoPrint did not start the job (printer busy or job unsupported). "
                                                 f"{preamble_note}The interrupted print is still pending")
        self._result(ok=True, awaiting_first_line=True, **{k: v for k, v in plan.items() if k not in ("token", "ok")})

    def get_update_information(self):
        return dict(
            crashresume=dict(
                displayName=self._plugin_name,
                displayVersion=self._plugin_version,
                type="github_release",
                user=GITHUB_USER,
                repo=GITHUB_REPO,
                current=self._plugin_version,
                pip=f"https://github.com/{GITHUB_USER}/{GITHUB_REPO}/archive/{{target_version}}.zip",
            )
        )


__plugin_name__ = "Crash Resume"
__plugin_author__ = "Yelinz"
__plugin_pythoncompat__ = ">=3.10,<4"


def __plugin_load__():
    global __plugin_implementation__, __plugin_hooks__
    __plugin_implementation__ = CrashResumePlugin()
    __plugin_hooks__ = {
        "octoprint.comm.protocol.gcode.sent": __plugin_implementation__.hook_sent,
        "octoprint.comm.protocol.gcode.received": __plugin_implementation__.hook_received,
        "octoprint.plugin.softwareupdate.check_config": __plugin_implementation__.get_update_information,
    }
