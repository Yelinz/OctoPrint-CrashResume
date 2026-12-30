# OctoPrint Crash Resume (v0.4, experimental)

Resumes a **streamed** print at the matching gcode line after OctoPrint (or its container) dies while the printer keeps power and position. Not for SD prints, and not a power-loss recovery (heat and position are assumed intact).

Developed and tested on one printer: an Ender 3 V2 Neo with MRiscoC Marlin 2.1.4. Stay next to the printer for a resume.

## Install
In OctoPrint: Settings > Plugin Manager > Get More > "... from URL":

    https://github.com/Yelinz/OctoPrint-CrashResume/archive/0.4.0.zip

Needs OctoPrint 2.0 or newer on Python 3.10 or newer. Then read [Requirements and cautions](#requirements-and-cautions), above all the part about the start script.

## Use
After a crash, connect the printer. A **Crash Resume** panel appears in the sidebar, below the files. It is hidden while there is nothing to resume.

![The panel with a plan](docs/panel.png) ![The same after a long outage, with warnings to accept](docs/panel_warnings.png)

1. **Check if it can resume** compares the printer with the file. Nothing moves.
2. **Resume print** starts from the line shown. If there are warnings, tick the box first. The check is valid for 60 s; after that, check again.
3. **Discard** drops the interrupted print. The file is kept.

The same steps through the API:

    curl -H "X-Api-Key: $KEY" -H "Content-Type: application/json" -d '{"command":"resume"}' http://localhost:5000/api/plugin/crashresume
    curl -H "X-Api-Key: $KEY" http://localhost:5000/api/plugin/crashresume      # shows the plan and its token
    curl -H "X-Api-Key: $KEY" -H "Content-Type: application/json" -d '{"command":"confirm","token":"<token>"}' http://localhost:5000/api/plugin/crashresume

## How it works
1. **Journal.** While a local file streams, each sent line is recorded as `(line number, byte offset)` using the `filepos`/`fileline` tags OctoPrint puts on file commands (`octoprint.comm.protocol.gcode.sent` hook). Journals live in the plugin data folder (`journals/*.jsonl`), are flushed per record and fsynced about once a second from a separate thread, and are pruned after 7 days. A SHA-256 of the gcode is recorded too.
2. **Stepper timeout.** At job start the plugin sends `M84 S600` (Marlin's stepper idle timeout; firmware default 120 s) and restores `M84 S120` when the job ends normally. Set `stepper_timeout_s: 0` to leave it alone. This is **not** `M85`, which is a kill-the-printer inactivity timer.
3. **Resume, two steps** (both need the PRINT permission; connect the printer first, **except** when using the probe, see below):
   - `POST /api/plugin/crashresume {"command":"resume"}` **verifies and plans, and starts nothing.** It checks size, mtime and SHA-256 of the gcode against the journal; sends `M114` and `M105` (refuses if either gets no reply); then locates the line:
     - *probe method* (opt-in: `probe_on_startup: true`, OctoPrint **autoconnect off**; wait until `GET` shows `probe.state: done` before connecting the printer, otherwise connecting fails as "port busy"): at OctoPrint startup, before any connection, the plugin opens the serial port once and sends a deliberately out-of-sequence numbered line. The port is tried at the baud OctoPrint recorded, then at `probe_bauds` (default `250000,115200`; this firmware talks 250000, and a wrong rate only produces garbage and no answer). The probe result says which baud answered and whether the board is `alive`: a temperature autoreport line right after the port opened proves it did not reboot (autoreport lives in RAM). The probe is skipped (and says why in `probe.state`) if autoconnect is on or the printer is already connected, because OctoPrint's connect handshake (`M110 N0`) wipes the printer's last line number. Marlin answers `Last Line: <n>`, the last line it accepted. The journal records each sent line's `N`, so this gives the exact line, provided `n` is plausible (within a few of the newest journalled N; otherwise the probe is treated as stale and the position method is used). If the journal is one line behind the printer, both candidate lines are checked against `M114`, and it refuses if a command that must not be replayed makes them ambiguous. It must agree with `M114`, else refuse. A `start` line (best-effort reboot detection: the MRiscoC firmware prints `start` on boot) also refuses.
     - *position method* (default, and fallback): simulate the gcode up to each of the last 64 sent lines and take the earliest whose X/Y/Z/E matches the printer (±0.02 mm on X/Y/Z, ±0.03 on E; M114 prints two decimals).
     - Refuses if nothing matches; if the printer stood still longer than the stepper timeout it actually had minus `gap_margin_s` (the plugin journals every `M84/M18 S` that is actually sent, from any source; 540 s with the default 600 s setting; 60 s if none was journalled, i.e. the firmware's 120 s). The clock starts at the last line sent (not at a later failure marker), and is re-checked after the simulation and again at confirm; if the gcode has a command the simulator does not know; (position method only) if `M600/M0/M1/M25/M84/M18/G28/G29/G10/G11/M486 P|C|U|R` lies between the matched and the last sent line, or G90/G91/M82/M83 change in that span, or any extrusion at all happens in that span while the head returned to the same place (compared exactly in the simulator); if hotend or bed targets differ from the journal by more than 8 °C, or either has cooled by more than 25 °C.
     - On success it answers with a plan (method, observed position, percent of the file, token) valid for `confirm_ttl_s` (60 s) and bound to that interrupted print. Line numbers in a plan are counted from the last seek, so they are only absolute for a job that was never resumed; the byte offset is authoritative.
   - `POST ... {"command":"confirm","token":"<token>"}` re-checks readiness, the time gap and that `M114` still equals the planned position (refuses if the printer moved), then calls `set_job(..., print_after_select=True, pos=...)`. The old journal is marked finished only when the new job has journalled its first streamed line **at the planned offset** (OctoPrint reports "printing" while still starting, so that is not proof; a restart from the beginning is not linked). If the job does not start it stays pending; a late start within 90 s is still linked. `auto_confirm: true` skips this step (off by default; never for an assisted plan). A plan with `warnings` (below) also needs `"acknowledge": true` in the confirm call; without it the call is refused with HTTP 400 and the plan stays valid.
4. `GET /api/plugin/crashresume` shows status, the last result, the plan awaiting confirmation and the pending job; `{"command":"discard"}` drops it. After a `PrintFailed` (USB glitch, firmware error, graceful shutdown) the job is also offered for resume without a restart.
5. **Linking.** The resumed job's journal gets a `link` record (`prev` = the interrupted journal's file name, `resume_pos`, `method`) when it journals its first line; the old journal then ends with `why: resumed, resume_pos, method`. Set the printer port to a stable `/dev/serial/by-id/...` path: the probe reuses the port recorded in the journal.

A normal resume does not re-home, re-heat or lift (assisted resume, below, reheats and lifts).

## Assisted resume (long outages): `assisted_resume: true` (default off)
This firmware (MRiscoC) switches the heaters off after 10 minutes without extruder movement (`HOTEND_IDLE_TIMEOUT`) and releases the steppers after the stepper timeout, so a host that was down for longer than that finds a cold printer that still remembers its position (Marlin keeps reporting it; nothing in Marlin verifies it is still true). The normal rules refuse that. With `assisted_resume`:
- the standstill limit and the "heaters cooled / differ" check become **warnings** in the plan, which you must acknowledge (`confirm` with `"acknowledge": true`); an assisted plan is never auto-confirmed. Everything else still refuses: position must match `M114` (within the usual window), a reboot, a changed file, unknown commands, barriers or extrusion in the replay span, no `M105` reply.
- the plan carries a **preamble** (shown in `GET` as `awaiting_confirmation.preamble`, and queued ahead of the resumed stream: `printer.commands()` goes into OctoPrint's send queue straight away, while the job's start marker waits in the job queue, so the whole preamble is sent first): restore the progress marker, park cold beside the part, lift Z by `lift_mm` (15) above the tallest extrusion so far, heat the bed first, then the nozzle (see below), to the targets the *file* had at the resume line (not the start-of-file values), purge `purge_mm` (20 mm at `purge_feed` 150 mm/min) at a spot `park_margin` (10 mm) beside the printed footprint (computed from everything the file extrudes; refuses if the bed has no free spot or does not have a lower-left origin), retract as the file expects, return above the resume point, lower to the planned Z, un-retract only if the file state is primed, then restore acceleration, jerk, flow, speed, fan, feed rate and the positioning/extruder modes. It **never homes**.
- what no code can check: the gantry, bed and Z may have moved while the steppers were free, the nozzle may have melted the surface where it stood hot for up to ten minutes (trim it), and new layers bond to a cold part (visible seam). Check the machine before acknowledging.

If `startPrint` fails inside OctoPrint (connection goes to ERROR), the queued safe-stop is dropped; the heaters still switch off through the firmware's 10-minute idle timeout. The safe-stop runs after the whole preamble, not in the middle of it.

Marlin facts the preamble depends on (found by review and checked in the firmware source): `G90`/`G91` also switch the extruder between absolute and relative, so the preamble re-sends `M83`/`M82` after each of them and ends with the file's own extruder mode; the firmware's idle timeout switches BOTH heaters off after 10 minutes without extruder movement once the actual nozzle temperature is 170 C or more, so the bed is heated first, the nozzle last, the purge follows at once and the bed target is re-asserted. The lift also clears the tallest extrusion so far (sequential/by-object prints). A hook that injects lines into `beforePrintStarted` from another plugin is not detectable here.

**Expect a visible layer line at the resume point.** The nozzle comes back to a part that has stood still and cooled (an hour, in the manual rescue of a TPU part on 2026-12-19), which shrank and now bonds weakly to the new layer; the photo showed a sharp horizontal line and a small ledge there. TPU shrinks and flexes more than PLA, so it shows more; the short, still-hot resumes in the hardware tests (3 s) printed clean squares, while the 11-minute assisted test collapsed into a loose cage. The shorter the outage, the better the result. If the part is a fit-critical or load-bearing one, treat a resumed print as cosmetic.

## Tuning a resume to a filament
There is no settings page yet: set these under `plugins: crashresume:` in OctoPrint's `config.yaml` and restart. They shape the assisted-resume preamble only; a normal resume sends no preamble.

| Setting | Default | What to change it for |
|---|---|---|
| `purge_mm` | 20 | Filament pushed out at the park spot to refill the nozzle after the heat soak. Stringy or soft filaments (TPU) usually need more; raise it if the first lines after a resume are thin. `0` skips the purge but still parks first. |
| `purge_feed` | 150 | Purge speed in mm/min. Keep it low for flexible filament on a bowden tube, or the purge just compresses the tube. |
| `purge_line` | true | Purge as a line on the bed, then wipe along it, instead of a blob in the air. Used only when a free strip exists (see below); otherwise it purges in the air and flicks the string off. |
| `retract_mm` | 0.8 | Retraction used after the purge when the file itself never retracted; if the file retracts, its own longest retraction (up to 8 mm) is used instead. |
| `lift_mm` | 15 | Clearance above the tallest thing printed so far while travelling to the park spot and back. |
| `park_margin` | 10 | Gap in mm between the printed footprint and the purge spot. |
| `stepper_timeout_s` / `gap_margin_s` | 600 / 60 | How long a standstill is accepted without the assisted path. |

The temperatures and fan speed of the resumed layer come from the gcode itself (the state at the resume line), so they follow the filament profile automatically. What the plugin cannot do is warm a part that has already cooled: the shorter the outage, the better the bond at the resume layer.

### Purge line on the bed (v0.3)
With `purge_line: true` the nozzle goes down to Z0.4 on a free strip, prints two passes side by side (0.1 mm filament per mm; 20 mm of filament = 2 x 100 mm; the first quarter at half speed), retracts, wipes 20 mm back along the line and lifts before it travels to the part. Conditions, else air purge: nothing printed so far is taller than 25 mm (X beam), everything above 0.6 mm is at least 50 mm away from the strip (fan shroud), and the strip stays 3 mm off everything the file prints anywhere, the original purge line included. The limits are for an Ender 3 V2 Neo (Orca: 34 mm rod height, 47 mm radius); a wider print head needs `purge_line: false`. Bed clips are not known to the plugin. If Z sagged while the steppers were free, the nozzle meets the bed here first: watch it.

## OctoPrint start script
OctoPrint runs the `beforePrintStarted` GCODE script for every started job, a resume included (typically `G28` or a mesh load). The plugin refuses to plan or start a resume while that script contains anything but comments, and tells you where to empty it.

## Requirements and cautions
- OctoPrint 2.0 or newer (uses `set_job`).
- Connect OctoPrint to the printer first (autoconnect is off by default). Reconnecting must not reset the board.
- Check the "Before print job starts" gcode script does nothing that assumes a fresh start (it runs again on resume).
- A normal resume needs the heaters still at temperature (assisted resume reheats). A resume always leaves a stall mark on the part.
- Network: none. It writes to the printer `M84 S600`/`S120` (stepper timeout), `M114`/`M105`, if enabled the probe line at startup, and, for an acknowledged assisted resume, the preamble (heaters, purge, Z/XY moves). If the job does not start after the preamble was queued, it queues a lift and heaters-off. Cancelling during the preamble does NOT discard the rest of the queued preamble (OctoPrint keeps its send queue): watch the first minutes; and to its own journal folder. It starts a print only after your confirmation (unless `auto_confirm`). Software updates use OctoPrint's `github_release` check against `Yelinz/OctoPrint-CrashResume`.

## Tests
- `tests/test_core.py`, `tests/test_plugin.py`: parser, simulator, decision rules, probe parsing and mapping, journal files, API commands and permissions, status transitions, resume failure paths, with stubbed OctoPrint services. Run with the OctoPrint venv's Python: `python -m unittest discover -s tests`.
- `tests/real_printer_motion.py`: moving and heating variants (`SCEN=air|air_probe|hot|hot_pos|assisted`) on the real printer, bed must be clear, same `docker exec -i -e SCEN=... <container> python3 - < ...` form.
- `tests/real_printer.py`: the same crash test on the real serial port (no motion, no heat), run with `docker exec -i <container> python3 - < tests/real_printer.py`.
- `tests/integration.py <gcode>`: real OctoPrint plus `tests/fake_marlin.py`, an external pty fake printer (N/checksum/resend, `ok N P B`, 16-deep command ring draining after the host dies, M114/M105/M84) with its own position tracking, independent of the plugin's simulator. It starts a print, `SIGKILL`s OctoPrint, restarts it, resumes with the two-step flow, and requires zero skipped lines, zero replayed lines, progress after the resume and a correct journal chain; with `PROBE=1` it also asserts the plan used the probe method. The fake does not model resets, split replies, ring flushing after errors or autoreport noise, so the probe protocol itself is only checked against a model of Marlin.

## Known limits
- The plugin reads private OctoPrint attributes (`comm._current_line`, `comm._needs_checksum`) for the probe; tested only on OctoPrint 2.0.2 and 2.0.3. Without them it silently uses the position method.
- `setuptools>=77` is required to build (SPDX license fields).
- A resume needs the file's SHA-256 in the journal (recomputed and re-stated every 500 lines so it is always in the readable tail; a resumed job inherits the verified value). Without it the plugin refuses.
- Files that are not valid UTF-8 refuse to resume (offsets could drift); `M109/M190 R` are handled; long layers of relative extrusion without `G92 E0` may drift past the 0.02 mm (X/Y/Z) / 0.03 (E) tolerance (Marlin uses float32) and refuse.

## Offline accuracy check (not a hardware test)
Monte-Carlo over four real gcode files (1500 random crash points each; the printer position is simulated as the line actually executed, M114 rounded to two decimals). Results for the current rules:
- Journal holds the executed line: the position method refused 0.1-1.1 % (genuine ambiguity: the head came back to the same spot after extruding) and never skipped a line. The probe method was exact in 100 %.
- Journal one line behind the printer: the probe method refused 0-0.3 %. The position method replayed at most 0.0012 mm of filament in a handful of cases.
- Journal AHEAD of the printer (last journalled line never arrived: resend pending, USB drop): the position method refuses a majority of cases (69-87 %). Safe, but a lost job is then more likely than one would hope; the probe method also refuses when interleaved numbered polls put the probe outside its plausibility window.
- Journal far behind the printer (PC crash lost the last fsync interval): the plugin refuses when the probe shows lines the journal lacks, and after a PC reboot (kernel boot id differs) it uses the search below.

### After a PC crash (v0.3)
Works with autoconnect on. If the PC rebooted and there is no probe result, the plugin searches the gcode for the position `M114` reports, from `window` lines before the last journalled line to 5000 lines after it (a hanging PC can lose minutes of journal). It accepts exactly one match on X/Y/Z/E. It refuses if there is none or more than one, if the same X/Y/Z occurs with an E less than 0.3 mm away, or if a command that must not be replayed lies in between. The plan always carries a warning, so it needs `"acknowledge": true` and is never auto-confirmed; without `assisted_resume` the standstill limit still applies.
Offline simulation (4000 crashes for each of 3 loss ranges on each of 3 real files, M114 rounded to 2 decimals): with up to 3000 lines lost, 96-99 % found, 0.6-3.8 % refused, never more than 0.0008 mm of filament repeated; with the true line out of range (5001-20000 lines lost) all 12000 refused.
This tests the decision logic against the plugin's own simulator, not Marlin.
