"""Pure-Python core of the crash-resume plugin: gcode simulator, journal, recovery decision.

No OctoPrint imports here, so everything is testable offline.
"""
import hashlib
import json
import math
import os
import re
import threading
import time

CMD_RE = re.compile(r"^\s*([GMTgmt])\s*0*(\d+)")
PARAM_RE = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")
M114_RE = re.compile(r"X:(-?[\d.]+)\s+Y:(-?[\d.]+)\s+Z:(-?[\d.]+)\s+E:(-?[\d.]+)")
TEMP_RE = re.compile(r"T\d*:\s*(-?[\d.]+)\s*/\s*(-?[\d.]+)(?:.*?B:\s*(-?[\d.]+)\s*/\s*(-?[\d.]+))?")

# Commands that change machine state in ways this simulator does not model, or that need an
# operator. A resume must never replay across one of these (see decide()).
BARRIERS = {"M84", "M18", "G10", "G11", "G12", "G27", "G28", "G29", "G60", "G61", "M0", "M1", "M25", "M600",
            "M601", "M702", "M701"}  # M486 is handled separately: only its cancel/undo forms
KNOWN = {"G0", "G1", "G2", "G3", "G4", "G20", "G21", "G90", "G91", "G92", "M82", "M83", "M104",
         "M109", "M140", "M190", "M106", "M107", "M220", "M221", "M204", "M205",
         "M201", "M203", "M900", "M420", "M117", "M73", "M118", "M105", "M110", "M400", "M500",
         "M413", "M290", "T0", "M141", "M191", "M108", "M155", "M115", "M114"}


LASTLINE_RE = re.compile(r"Last Line:\s*(\d+)[ \t]*\r?\n")


def probe_line(n=99999999):
    """A deliberately out-of-sequence numbered line with a valid checksum. Marlin rejects it with
    'Error:Line Number is not Last Line Number+1, Last Line: <n>' and does not execute it."""
    body = ("N%d M105" % n).encode()
    chk = 0
    for c in body:
        chk ^= c
    return body + b"*" + str(chk).encode() + b"\n"


def parse_last_line(text):
    m = LASTLINE_RE.search(text)
    return int(m.group(1)) if m else None


def probe_serial(open_serial, timeout=6.0, clock=time.monotonic, listen=2.6):
    """Ask a printer that nobody is talking to which numbered line it accepted last.

    open_serial() -> pyserial-like object (write/read/close, short read timeout).
    Only text received AFTER our write is parsed, and only once a full line arrived.
    Returns dict(n=<int|None>, reset=<bool>, raw=<str>). `reset` is best-effort: a start/Marlin
    banner was seen, i.e. the board probably rebooted when the port opened (position gone)."""
    ser = open_serial()
    raw, mark = "", None
    try:
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
        t0 = clock()
        deadline = t0 + timeout
        while clock() < deadline:
            chunk = ser.read(256)
            if chunk:
                raw += chunk.decode("utf-8", "replace")
            if mark is None:
                done = raw[:raw.rfind("\n")] if "\n" in raw else ""      # complete lines only
                saw_report = any(l.strip().startswith(("T:", "ok T:")) for l in done.splitlines())
            if mark is None and (saw_report or clock() - t0 > listen):    # autoreport (M155 S2) comes every ~2 s
                ser.write(b"\n" + probe_line())   # leading newline terminates any line noise from opening the port
                mark = len(raw)
                continue
            if mark is not None:
                after = raw[mark:]
                if parse_last_line(after) is not None and "\nok" in "\n" + after:
                    break
        lines = [l.strip() for l in raw.splitlines()]
        before = [l.strip() for l in raw[:mark].splitlines()] if mark is not None else lines
        # temperature autoreport (M155) lives in RAM: seeing it right after the port opened proves the board
        # did not reboot (a reset clears it), a stronger statement than "no banner seen"
        alive = any(l.startswith(("T:", "ok T:")) for l in before)
        reset = any(l.endswith("start") for l in lines) and not alive
        return dict(n=parse_last_line(raw[mark:]) if mark is not None else None, reset=reset, alive=alive,
                    raw=raw[-400:])
    finally:
        ser.close()


def probe_bauds(open_for_baud, bauds, timeout=6.0, clock=time.monotonic):
    """probe_serial at each candidate baud (OctoPrint's recorded value can be wrong: this firmware talks 250000);
    the first rate at which the printer answers (a last-line number, or live autoreport) wins.
    Returns the probe dict plus baud / tried."""
    tried, last = [], None
    for b in dict.fromkeys(x for x in bauds if x):
        tried.append(b)
        last = probe_serial(lambda b=b: open_for_baud(b), timeout=timeout, clock=clock)
        if last["n"] is not None or last.get("alive"):
            last.update(baud=b, tried=tried)
            return last
    last = last or dict(n=None, reset=False, alive=False, raw="")
    last.update(baud=None, tried=tried)
    return last


def boot_id():
    """Kernel boot id (identical inside a container); None if unavailable. A different value at resume
    time means the PC rebooted, so the journal may be missing its last fsync interval."""
    try:
        with open("/proc/sys/kernel/random/boot_id") as fh:
            return fh.read().strip()
    except OSError:
        return None


def probe_ahead(journal, probe_n, ahead=3):
    """True if the printer accepted more numbered lines than the journal knows of (positive evidence that
    the journal is behind: do not fall back to guessing from the position alone)."""
    recs = journal.get("sent_n", [])
    if not recs or any(n is None for n, _, _ in recs):
        return False
    return probe_n > recs[-1][0] + ahead


def probe_target(journal, probe_n, back=2, ahead=3):
    """(N, lineno, offset) of the last journalled file line with N <= probe_n, or None.

    The probe value must be plausible: with one line in flight the printer's last accepted N is
    the newest journalled N, or a few above it (numbered non-file commands, a record lost between
    the serial write and the journal write). Anything else is a stale probe (the connect
    handshake resets N, another host talked to the printer, ...)."""
    recs = journal.get("sent_n", [])
    if not recs or any(n is None for n, _, _ in recs):
        return None
    ns = [n for n, _, _ in recs]
    if any(b <= a for a, b in zip(ns, ns[1:])):   # N restarted inside the tail: not trustworthy
        return None
    if not (ns[-1] - back <= probe_n <= ns[-1] + ahead):
        return None
    mapped = [t for t in recs if t[0] <= probe_n]
    return mapped[-1] if mapped else None


def next_line_end(path, pos):
    """End offset of the next gcode line after byte `pos` that OctoPrint would actually send
    (non-empty after stripping comments), or None."""
    with open(path, "rb") as fh:
        fh.seek(pos)
        end = pos
        for raw in fh:
            end += len(raw)
            if raw.decode("utf-8", "replace").split(";", 1)[0].strip():
                return end
    return None


def check_temps(observed, st, tol_temp=8.0, cold_margin=25.0):
    """None if the printer's heaters agree with the journalled state `st`, else a reason."""
    ha, ht, ba, bt = observed
    if abs(ht - st["hotend"]) > tol_temp:
        return f"hotend target {ht} != journalled {st['hotend']}"
    if bt is not None and abs(bt - st["bed"]) > tol_temp:
        return f"bed target {bt} != journalled {st['bed']}"
    if st["hotend"] > 0 and (ha is None or ha < st["hotend"] - cold_margin):
        return f"hotend has cooled to {ha} (target {st['hotend']})"
    if bt is not None and st["bed"] > 0 and (ba is None or ba < st["bed"] - cold_margin):
        return f"bed has cooled to {ba} (target {st['bed']})"
    return None


def parse_m114(text):
    m = M114_RE.search(text)
    return tuple(float(v) for v in m.groups()) if m else None


def parse_temps(text):
    """-> (hotend_actual, hotend_target, bed_actual, bed_target); bed values None if absent."""
    m = TEMP_RE.search(text)
    if not m:
        return None
    return tuple(float(v) if v is not None else None for v in m.groups())


def parse_command(line):
    """-> (command like 'G1', {letter: float}) or (None, {}) for blank/unparseable lines."""
    line = line.lstrip("\ufeff").split(";", 1)[0].strip()
    m = CMD_RE.match(line)
    if not m:
        return (None, {}) if not line else ("?" + line[:12], {})
    cmd = m.group(1).upper() + str(int(m.group(2)))
    params = {k.upper(): float(v) for k, v in PARAM_RE.findall(line[m.end():])}
    return cmd, params


class Sim:
    """Machine state Marlin would hold after a gcode stream (the subset Orca emits)."""

    def __init__(self):
        self.pos = {"X": 0.0, "Y": 0.0, "Z": 0.0, "E": 0.0}
        self.abs_xyz = True
        self.abs_e = True
        self.feed = None
        self.hotend = 0.0
        self.bed = 0.0
        self.fan = 0.0
        self.flow = 100.0
        self.speed = 100.0
        self.unknown = set()
        self.barriers = 0       # count of barrier commands seen so far
        self.ext = 0.0          # cumulative positive extrusion (detects replayed extrusion loops)
        self.lines = 0
        self.ret = 0.0          # net retraction (negative = filament pulled back), reset by a printing move
        self.retract_len = 0.0  # longest ordinary retraction seen (a purge after a reheat must pull back as much)
        self.zext = 0.0         # highest Z at which anything was extruded so far (clearance for travel moves)
        self.accel = {}         # last M204 / M205 line per parameter-letter signature (replayed after a reheat)
        self.jerk = {}
        self.m73 = None         # last progress marker

    def apply(self, line):
        self.lines += 1
        cmd, a = parse_command(line)
        if cmd is None:
            return
        if cmd in ("G0", "G1", "G2", "G3"):
            for ax in "XYZ":
                if ax in a:
                    self.pos[ax] = a[ax] if self.abs_xyz else self.pos[ax] + a[ax]
            if "E" in a:
                new = a["E"] if self.abs_e else self.pos["E"] + a["E"]
                d = new - self.pos["E"]
                if d > 0:
                    self.ext += d
                    if any(ax in a for ax in "XYZ"):
                        self.zext = max(self.zext, self.pos["Z"])   # XYZ above were already applied
                if d > 1e-9 and any(ax in a for ax in "XYZ"):
                    self.ret = 0.0                       # printing move: nozzle is primed
                else:
                    self.ret = min(0.0, self.ret + d)    # retract / unretract / prime
                    if -8.0 < d < 0 and not any(ax in a for ax in "XYZ"):
                        self.retract_len = max(self.retract_len, -d)
                self.pos["E"] = new
            if "F" in a:
                self.feed = a["F"]
        elif cmd == "G90":
            self.abs_xyz = True
            self.abs_e = True
        elif cmd == "G91":
            self.abs_xyz = False
            self.abs_e = False
        elif cmd == "M82":
            self.abs_e = True
        elif cmd == "M83":
            self.abs_e = False
        elif cmd == "G92":
            for ax in "XYZE":
                if ax in a:
                    self.pos[ax] = a[ax]
        elif cmd in ("M104", "M109"):
            if "S" in a or "R" in a:
                self.hotend = a.get("S", a.get("R"))
        elif cmd in ("M140", "M190"):
            if "S" in a or "R" in a:
                self.bed = a.get("S", a.get("R"))
        elif cmd in ("M204", "M205"):
            clean = line.lstrip("\ufeff").split(";", 1)[0].strip()
            sig = tuple(sorted(k for k in a if k in "PRTSXYZEJ"))
            if sig:
                tbl = self.accel if cmd == "M204" else self.jerk
                tbl.pop(sig, None)
                tbl[sig] = clean                          # re-inserted last: replay order = update order
        elif cmd == "M73":
            self.m73 = line.lstrip("\ufeff").split(";", 1)[0].strip()
        elif cmd == "M106":
            if a.get("P", 0) == 0:                         # P1.. are auxiliary fans (e.g. the board fan)
                self.fan = a.get("S", 255.0)
        elif cmd == "M107":
            if a.get("P", 0) == 0:
                self.fan = 0.0
        elif cmd == "M220" and "S" in a:
            self.speed = a["S"]
        elif cmd == "M221" and "S" in a:
            self.flow = a["S"]
        elif cmd == "M486":
            if set(a) & set("PCUR"):   # cancel/undo object: changes what Marlin executes
                self.barriers += 1
        elif cmd in BARRIERS:
            self.barriers += 1
        elif cmd not in KNOWN:
            self.unknown.add(cmd)

    def state(self):
        return dict(xyze=tuple(self.pos[k] for k in "XYZE"), abs_xyz=self.abs_xyz,
                    abs_e=self.abs_e, hotend=self.hotend, bed=self.bed, fan=self.fan,
                    flow=self.flow, speed=self.speed, feed=self.feed, barriers=self.barriers, ext=self.ext,
                    ret=self.ret, retract_len=self.retract_len, zext=self.zext, accel=list(self.accel.values()), jerk=list(self.jerk.values()), m73=self.m73)


def simulate_candidates(path, offsets):
    """One pass over the gcode file. Returns ({end_offset: state}, unknown_commands_seen_up_to_last_offset)."""
    wanted = sorted(set(offsets))
    out = {}
    if not wanted:
        return out, set()
    sim = Sim()
    pos = 0
    i = 0
    with open(path, "rb") as fh:
        for raw in fh:
            pos += len(raw)
            sim.apply(raw.decode("utf-8", "replace"))
            while i < len(wanted) and wanted[i] == pos:
                out[wanted[i]] = sim.state()
                i += 1
            if i >= len(wanted):
                break
    return out, sim.unknown


def _path_points(x0, y0, x1, y1, cmd, a, step=1.0):
    """Points along a G0-G3 move about every `step` mm, end point included. Arcs in I/J form follow the arc
    (they can bulge well past their end points); R-form arcs are not emitted by Orca and are taken as a chord."""
    if cmd in ("G2", "G3") and ("I" in a or "J" in a):
        cx, cy = x0 + a.get("I", 0.0), y0 + a.get("J", 0.0)
        r = math.hypot(x0 - cx, y0 - cy)
        t0, t1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
        sweep = (t1 - t0) % (2 * math.pi) if cmd == "G3" else -((t0 - t1) % (2 * math.pi))
        if abs(sweep) < 1e-9:
            sweep = 2 * math.pi if cmd == "G3" else -2 * math.pi        # same start and end: a full circle
        n = max(1, int(math.ceil(abs(sweep) * r / step)))
        return [(cx + r * math.cos(t0 + sweep * i / n), cy + r * math.sin(t0 + sweep * i / n))
                for i in range(1, n)] + [(x1, y1)]
    n = max(1, int(math.ceil(math.hypot(x1 - x0, y1 - y0) / step)))
    return [(x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n) for i in range(1, n + 1)]


LOW_Z = 0.6         # extrusions up to here (purge lines, brim) cannot touch the print head, only the nozzle tip


def survey(path, upto=None):
    """What the file extrudes, for finding a safe purge spot. -> None if it extrudes nothing, else dict of
    xmin/xmax/ymin/ymax/zmax (whole file), cells (1 mm squares used anywhere in the whole file) and
    tall ((xmin, xmax, ymin, ymax) of what is above LOW_Z up to byte `upto`, i.e. standing there now; or None)."""
    sim = Sim()
    box, tall, cells = [1e9, -1e9, 1e9, -1e9], [1e9, -1e9, 1e9, -1e9], set()
    zmax = last_ext = 0.0
    pos = 0

    def grow(b, x, y):
        b[0], b[1], b[2], b[3] = min(b[0], x), max(b[1], x), min(b[2], y), max(b[3], y)

    with open(path, "rb") as fh:
        for raw in fh:
            pos += len(raw)
            line = raw.decode("utf-8", "replace")
            x0, y0 = sim.pos["X"], sim.pos["Y"]
            sim.apply(line)
            if sim.ext <= last_ext + 1e-9:
                continue
            last_ext = sim.ext
            cmd, a = parse_command(line)
            z = sim.pos["Z"]
            zmax = max(zmax, z)
            printed = z > LOW_Z and (upto is None or pos <= upto)
            pts = _path_points(x0, y0, sim.pos["X"], sim.pos["Y"], cmd, a)
            if "X" in a or "Y" in a:
                pts.append((x0, y0))
            for x, y in pts:
                grow(box, x, y)
                cells.add((math.floor(x), math.floor(y)))
                if printed:
                    grow(tall, x, y)
    if box[0] > box[1]:
        return None
    return dict(xmin=box[0], xmax=box[1], ymin=box[2], ymax=box[3], zmax=zmax, cells=cells,
                tall=tuple(tall) if tall[0] <= tall[1] else None)


def file_extent(path):
    """XY/Z extent of everything the file extrudes (skirt, brim and supports included).
    -> dict(xmin, xmax, ymin, ymax, zmax) or None if nothing is extruded."""
    e = survey(path)
    return e and {k: e[k] for k in ("xmin", "xmax", "ymin", "ymax", "zmax")}


PURGE_E_PER_MM = 0.1      # filament per mm of purge line: about 0.6 mm wide at PURGE_Z for 1.75 mm filament
PURGE_Z = 0.4             # higher than a first layer: Z may have shifted a little while the steppers were free
PURGE_GAP = 0.6           # the second pass runs next to the first


def choose_strip(area, bed, height, purge, head=50.0, max_height=25.0, edge=7.0, keep=3.0):
    """A free strip on the bed for a purge line of two passes: ((x0, y0), (x1, y1), (side_x, side_y)) or None.
    The nozzle goes down to the bed there, so everything taller than LOW_Z must be `head` mm away from it (fan
    shroud) and at most `max_height` high (X beam, which spans the whole bed). The strip also stays `keep` mm
    off everything the file prints on or above the bed, now or later. Prefers the spot farthest from the part."""
    if purge <= 0 or height > max_height or "cells" not in area:
        return None
    length = purge / PURGE_E_PER_MM / 2.0
    tall, cells, (bx, by) = area.get("tall"), area["cells"], bed[:2]
    best = None

    def free(x0, x1, y0, y1):
        return not any((i, j) in cells
                       for i in range(math.floor(x0 - keep), math.floor(x1 + keep) + 1)
                       for j in range(math.floor(y0 - keep), math.floor(y1 + keep) + 1))

    for along_y, width, depth in ((True, bx, by), (False, by, bx)):
        if length > depth - 2 * edge or width < 2 * edge + PURGE_GAP:
            continue
        for across, side in ((edge, PURGE_GAP), (width - edge, -PURGE_GAP)):
            start = edge
            while start + length <= depth - edge + 1e-9:
                lo, hi = min(across, across + side), max(across, across + side)
                r = (lo, hi, start, start + length) if along_y else (start, start + length, lo, hi)
                dist = 1e9
                if tall:
                    dist = math.hypot(max(tall[0] - r[1], r[0] - tall[1], 0.0), max(tall[2] - r[3], r[2] - tall[3], 0.0))
                if dist >= head and (best is None or dist > best[0] + 1e-9) and free(*r):
                    best = (dist, ((across, start), (across, start + length), (side, 0.0)) if along_y
                            else ((start, across), (start + length, across), (0.0, side)))
                start += 10.0
    return best and best[1]


def choose_park(extent, bed, margin=10.0, edge=5.0):
    """A purge spot beside the printed footprint, inside the bed: (x, y, wipe_x, wipe_y) or None."""
    bx, by = bed[0], bed[1]
    cx = min(max((extent["xmin"] + extent["xmax"]) / 2, edge), bx - edge)
    cy = min(max((extent["ymin"] + extent["ymax"]) / 2, edge), by - edge)
    wipe = min(5.0, margin / 2)
    cands = [
        (extent["xmax"] + margin, cy, -wipe, 0.0),
        (extent["xmin"] - margin, cy, wipe, 0.0),
        (cx, extent["ymin"] - margin, 0.0, wipe),
        (cx, extent["ymax"] + margin, 0.0, -wipe),
    ]
    for x, y, dx, dy in cands:
        if edge <= x <= bx - edge and edge <= y <= by - edge:
            return (round(x, 3), round(y, 3), round(x + dx, 3), round(y + dy, 3))
    return None


def purge_line_moves(strip, purge, purge_feed, retract, travel_z):
    """Down to the bed, two passes side by side, retract, wipe back over them, up again. `purge_feed` is the
    filament speed (mm/min); the first quarter of pass one runs at half of it, because filament that sat still
    under the extruder spring (TPU above all) folds at the gear when it is pushed hard at once."""
    (x0, y0), (x1, y1), (sx, sy) = strip
    e = purge / 2.0
    f = purge_feed / PURGE_E_PER_MM
    qx, qy = x0 + (x1 - x0) / 4.0, y0 + (y1 - y0) / 4.0
    wx, wy = x0 + sx + (x1 - x0) / 5.0, y0 + sy + (y1 - y0) / 5.0
    return ["G1 Z%.2f F240" % PURGE_Z,
            "G1 X%.3f Y%.3f E%.4f F%g" % (qx, qy, e / 4.0, f / 2.0),
            "G1 X%.3f Y%.3f E%.4f F%g" % (x1, y1, e * 0.75, f),
            "G1 X%.3f Y%.3f F%g" % (x1 + sx, y1 + sy, f),
            "G1 X%.3f Y%.3f E%.4f F%g" % (x0 + sx, y0 + sy, e, f),
            "G1 E-%g F1200" % retract,
            "G1 X%.3f Y%.3f F9000" % (wx, wy),                 # wipe along the line, breaks the string
            "G1 Z%.2f F600" % travel_z]


def build_preamble(st, observed, extent, *, bed=(220.0, 220.0, 250.0), lift=15.0, purge=20.0,
                   purge_feed=150.0, retract=0.8, margin=10.0, edge=5.0, purge_line=True):
    """Gcode that safely brings a cold, parked printer back to machine state `st` (a Sim.state() at the
    resume line): lift clear of everything printed so far, park beside the part, reheat to the journalled
    targets (bed first: see below), purge (a line on a free strip of the bed if `extent` comes from survey() and
    choose_strip() finds room, else in the air beside the part), return, lower, restore motion settings and modes. Never homes.
    Raises ValueError if it cannot be done safely. Returns dict(lines, park, lift, strip).

    Marlin facts this relies on (verified in the firmware source and on a real printer):
    * G90/G91 switch the EXTRUDER between absolute/relative too; only an M82/M83 AFTER them sets it explicitly.
      Every G90/G91 below is followed by the extruder mode it must leave behind.
    * HOTEND_IDLE_TIMEOUT: once the ACTUAL nozzle temperature is >= EXTRUDE_MINTEMP-10 (170 C here) and the
      extruder does not move for 10 min, the firmware sets BOTH targets to 0. So the bed is heated first with the nozzle off, the nozzle is heated
      last, the purge (extruder movement) follows at once, and the bed target is re-asserted after M109."""
    x, y, z, e = st["xyze"]
    oz = observed[2]
    hot, bedt = st["hotend"], st["bed"]
    purge_on = hot > 0            # a hot nozzle always parks beside the part first (no ooze on it)
    do_purge = purge_on and purge > 0
    # travel height: clear of the highest thing printed so far (several objects / sequential printing), not
    # just of where the nozzle happens to be
    travel_z = max(oz, st.get("zext", 0.0)) + lift
    if travel_z > bed[2] - 1.0:
        raise ValueError("not enough Z travel left to lift the nozzle %.0f mm clear of the printed part "
                         "(%.1f mm needed, %.1f available)" % (lift, travel_z, bed[2] - 1.0))
    lift_eff = travel_z - oz
    park = strip = None
    if purge_on and do_purge and purge_line and extent is not None:
        strip = choose_strip(extent, bed, max(oz, st.get("zext", 0.0)), purge)
    if purge_on and not strip:
        if extent is None:
            raise ValueError("cannot tell where the part is, so there is no safe place to purge")
        park = choose_park(extent, bed, margin, edge)
        if park is None:
            raise ValueError("no free area beside the part to purge on this bed")
    L = []
    if st.get("m73"):
        L.append(st["m73"])
    L += ["G91", "G1 Z%.2f F240" % lift_eff, "G90", "M83"]       # G90 resets the extruder mode: M83 right after
    if purge_on:
        px, py = strip[0] if strip else park[:2]
        L.append("G1 X%.3f Y%.3f F6000" % (px, py))            # park (cold, lifted) BEFORE heating: nothing oozes on the part
    if bedt > 0:
        L += ["M140 S%g" % bedt, "M190 S%g" % bedt]            # bed first, nozzle still cold
    if hot > 0:
        L += ["M104 S%g" % hot, "M109 S%g" % hot]
    if bedt > 0:
        L.append("M140 S%g" % bedt)                            # re-assert in case the idle timer fired
    retracted = st.get("ret", 0.0) < -0.1
    rr = abs(st["ret"]) if retracted else (st.get("retract_len") or retract)
    if rr > 8.0:
        raise ValueError("the file expects %.1f mm of filament to be retracted at this point: more than the 8 mm "
                         "the preamble can restore" % rr)
    if strip:
        L += purge_line_moves(strip, purge, purge_feed, rr, travel_z)
    elif purge_on:
        wx, wy = park[2:]
        if do_purge:
            L += ["G1 E%g F%g" % (purge, purge_feed), "G4 P3000", "G1 E-%g F1200" % rr]
            L += ["G1 X%.3f Y%.3f F9000" % (wx, wy), "G1 X%.3f Y%.3f F9000" % (px, py)]    # flick the string off
        L.append("G1 X%.3f Y%.3f F6000" % (wx, wy))
    L += ["G1 X%.3f Y%.3f F9000" % (x, y), "G1 Z%.3f F240" % z]
    if do_purge and not retracted:
        L.append("G1 E%g F1200" % rr)
    L += ["M220 S%g" % st["speed"], "M221 S%g" % st["flow"]]
    L += list(st.get("accel", [])) + list(st.get("jerk", []))
    L.append("M106 S%g" % st["fan"] if st["fan"] > 0 else "M107")
    if st.get("feed"):
        L.append("G1 F%g" % st["feed"])
    if not st["abs_xyz"]:
        L.append("G91")                                        # also switches the extruder to relative ...
    L += ["M82", "G92 E%.5f" % e] if st["abs_e"] else ["M83"]    # ... so set the file's extruder mode explicitly, last
    return dict(lines=L, park=park or strip[0] if purge_on else None, lift=lift_eff, strip=strip)


def file_fingerprint(path):
    """(sha256 hex, is_valid_utf8). Offsets are only trustworthy for valid UTF-8: OctoPrint counts
    len(line.encode()) after decoding with errors='replace'."""
    import codecs
    h = hashlib.sha256()
    dec = codecs.getincrementaldecoder("utf-8")("strict")
    ok = True
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            if ok:
                try:
                    dec.decode(chunk)
                except UnicodeDecodeError:
                    ok = False
    return h.hexdigest(), ok


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ journal
def append_record(path, **rec):
    """Append one record to an existing journal. Starts on a fresh line, so a torn last record
    cannot swallow it."""
    rec.setdefault("ts", round(time.time(), 3))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n" + json.dumps(rec, separators=(",", ":")) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


class Journal:
    """Append-only JSONL, one file per job. Every record is flushed to the OS (survives a
    process crash); a background thread fsyncs about once a second (limits loss on a PC crash)
    so the serial send thread never waits for the disk."""

    def __init__(self, path, fsync_every=1.0):
        self.path = path
        self._fh = open(path, "a", buffering=1, encoding="utf-8")
        self._dirty = False
        self._stop = threading.Event()
        self._every = fsync_every
        self._t = threading.Thread(target=self._syncer, daemon=True, name="crashresume-fsync")
        self._t.start()

    def _syncer(self):
        while not self._stop.wait(self._every):
            if self._dirty:
                self._dirty = False
                try:
                    os.fsync(self._fh.fileno())
                except (OSError, ValueError):
                    pass

    def write(self, **rec):
        rec.setdefault("ts", round(time.time(), 3))
        self._fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        self._dirty = True

    def close(self):
        self._stop.set()
        try:
            self._fh.flush()
            os.fsync(self._fh.fileno())
        finally:
            self._fh.close()


def _parse(chunk, into):
    for raw in chunk.splitlines():
        try:
            r = json.loads(raw)
        except ValueError:
            continue  # torn record
        if isinstance(r, dict):
            into.append(r)


def read_journal(path, head_bytes=16384, tail_bytes=262144):
    """-> dict(header, sha, sent, end, last_ts). Reads only the start and the end of the file, so
    a multi-hundred-MB journal is cheap. `sent` holds the tail's (lineno, pos) pairs."""
    recs_head, recs_tail = [], []
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        _parse(fh.read(head_bytes).decode("utf-8", "replace"), recs_head)
        if size > head_bytes:
            fh.seek(max(head_bytes, size - tail_bytes))
            raw = fh.read().decode("utf-8", "replace")
            if size - tail_bytes > head_bytes:
                raw = raw.split("\n", 1)[-1]  # first line may be cut in half
            _parse(raw, recs_tail)
    header = sha = end = stepper = link = None
    utf8 = True
    sent, sent_n, last_ts = [], [], None
    tail_recs = recs_tail if size > head_bytes else recs_head   # head records are far from the end
    for r in recs_head + recs_tail:
        t = r.get("t")
        if t in ("s", "h"):          # the last LINE sent starts the standstill clock, not a later 'x'/'e' marker
            last_ts = r.get("ts", last_ts)
        if t == "h" and header is None:
            header = r
        elif t in ("sha", "meta"):   # 'meta' re-states these every few hundred lines so the tail always has them
            if r.get("sha256"):
                sha, utf8 = r["sha256"], r.get("utf8", True)
            if t == "meta" and r.get("s") is not None:
                stepper = r["s"]
        elif t == "m84":
            stepper = r.get("s")
        elif t == "link":
            link = r
        elif t == "e":
            end = r
    for r in tail_recs:
        if r.get("t") == "s":
            sent.append((r["l"], r["p"]))
            sent_n.append((r.get("n"), r["l"], r["p"]))
    return dict(header=header, sha=sha, utf8=utf8, stepper=stepper, link=link, sent=sent, sent_n=sent_n,
                end=end, last_ts=last_ts)


def find_unfinished(directory, exclude=None):
    """Newest journal without an end record, or None."""
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".jsonl"))
    except OSError:
        return None
    for name in reversed(names[-5:]):
        p = os.path.join(directory, name)
        if exclude and os.path.abspath(p) == os.path.abspath(exclude):
            continue
        try:
            j = read_journal(p)
        except OSError:
            continue
        if j["end"]:
            return None  # newest finished job: nothing to recover
        if j["header"] and j["sent"]:
            j["path"] = p
            return j
    return None


# ------------------------------------------------------------------ recovery decision
SCAN_AHEAD = 5000        # lines searched after the last journalled one (about 15 minutes of a normal print)


def scan_position(path, sent, observed, *, window=64, ahead=SCAN_AHEAD, tol_xyz=0.02, tol_e=0.03, near_e=0.3):
    """After a PC crash the journal's end may be missing (a hanging PC can lose minutes, not just the last second).
    Search the gcode from `window` lines before the last journalled line to `ahead` lines after it for the
    position the printer reports. -> dict(hits, near, unknown, barriers, found_last):
      hits: one (pos, lineno, state) per separate stretch that fits; lines in a row without motion count as one
            stretch, and its first line is given (what follows it is harmless to repeat) with the barrier count
            at its end in state["run_barriers"];
      near: places with the same X/Y/Z whose E is too close to tell apart from a hit."""
    ox, oy, oz, oe = observed
    first, last = sent[-window:][0][1], sent[-1][1]
    sim, pos, n, after = Sim(), 0, 0, None
    hits, near, found_last, barriers, inside = [], 0, False, None, False
    base = None
    with open(path, "rb") as fh:
        for raw in fh:
            pos += len(raw)
            n += 1
            sim.apply(raw.decode("utf-8", "replace"))
            if pos == last:
                found_last, barriers, after = True, sim.barriers, 0
                base = n
            elif after is not None:
                after += 1
                if after > ahead:
                    break
            if pos < first:
                continue
            q = sim.pos
            if max(abs(q["X"] - ox), abs(q["Y"] - oy), abs(q["Z"] - oz)) > tol_xyz:
                inside = False
                continue
            de = abs(q["E"] - oe)
            if de <= tol_e:
                if not inside:
                    hits.append([pos, n, sim.state()])
                hits[-1][2]["run_barriers"] = sim.barriers
                inside = True
            else:
                inside = False
                near += de <= near_e
    if base is not None:
        hits = [(p, sent[-1][0] + ln - base, st) for p, ln, st in hits]
    return dict(hits=hits, near=near, unknown=sim.unknown, barriers=barriers, found_last=found_last)


def decide(journal, observed_xyze, observed_temps, sim_states, *, probe=None, unknown=(), tol_xyz=0.02,
           tol_e=0.03, tol_temp=8.0, cold_margin=25.0, window=64, now=None, max_gap=None, require_probe=False,
           assist=False, scan=None):
    """Pick where to resume. Returns dict(ok, reason, pos, lineno, matches, checked).

    Refuses (ok=False) on any doubt. sim_states: {end_offset: Sim.state()} for candidate offsets.
    """
    warnings = []          # assisted mode only: risks the user must acknowledge
    reheat = [False]

    def no(reason, **kw):
        return dict(ok=False, reason=reason, **kw)

    sent = journal["sent"]
    if not sent:
        return no("journal has no sent file lines")
    if unknown:
        return no("gcode contains commands the simulator does not know: %s" % ", ".join(sorted(unknown)))
    if max_gap is not None and journal["last_ts"] is not None:
        gap = (now if now is not None else time.time()) - journal["last_ts"]
        if gap > max_gap:
            if not assist:
                return no(f"printer stood still {gap:.0f}s > {max_gap:.0f}s: position cannot be trusted")
            warnings.append(f"the printer stood still {gap:.0f}s (steppers release after {max_gap:.0f}s+): Marlin "
                            "still reports its position, but nobody has verified the head, bed and Z did not move")
    if observed_xyze is None:
        return no("no M114 reading")
    if not observed_temps or observed_temps[1] is None:
        return no("no M105 temperature reading")

    if probe and probe.get("reset"):
        return no("the printer rebooted when its serial port was opened; its position is gone")

    def match(st):
        sx, sy, sz, se = st["xyze"]
        return abs(sx - ox) <= tol_xyz and abs(sy - oy) <= tol_xyz and abs(sz - oz) <= tol_xyz \
            and abs(se - oe) <= tol_e

    ox, oy, oz, oe = observed_xyze

    def temps_ok(st, base, heat=None):
        why = check_temps(observed_temps, st, tol_temp, cold_margin)
        if why and assist:       # the firmware's idle timeout switched the heaters off: reheat before resuming
            reheat[0] = True
            h = heat or st       # the preamble heats to the state AT THE RESUME LINE
            warnings.append("heaters differ from the print (%s): they will be reheated to %g C nozzle / %g C bed "
                            "and the nozzle purged beside the part. The bed has cooled, so the part may have "
                            "come loose or warped: check it first" % (why, h["hotend"], h["bed"]))
            return None
        return no(why, **base) if why else None

    if probe and probe.get("n") is not None and probe_ahead(journal, probe["n"]):
        return no("the printer accepted lines (N%d) that the journal does not have: the journal is behind "
                  "(PC crash, lost records); resuming from the position alone could replay or skip work"
                  % probe["n"])
    missing = [p for _, p in sent[-window:] if sim_states.get(p) is None]
    if missing:
        return no("%d journalled line offsets are not line boundaries of the gcode as simulated (newline "
                  "handling differs from OctoPrint's); offsets cannot be trusted" % len(missing))

    # Exact path: the printer itself told us the last numbered line it accepted.
    if probe and probe.get("n") is not None:
        target = probe_target(journal, probe["n"])
        if target:
            n, l, p = target
            base = dict(pos=p, lineno=l, matches=1, checked=1, method="probe", probe_n=probe["n"], line_n=n)
            cand = [(p, l)]
            if probe["n"] > n and journal.get("next_pos") and n == journal["sent_n"][-1][0]:
                cand.append((journal["next_pos"], l + 1))   # accepted by the printer, not yet journalled
            sts = [(pp, ll, sim_states.get(pp)) for pp, ll in cand]
            if any(st is None for _, _, st in sts):
                return no("probe line could not be simulated", **base)
            ok = [(pp, ll, st) for pp, ll, st in sts if match(st)]
            if not ok:
                return no("the printer says line N%d was its last, but M114 does not match the gcode there"
                          % probe["n"], **base)
            if len(ok) == 2 and (ok[0][2]["barriers"] != ok[1][2]["barriers"] or abs(ok[0][2]["ext"] - ok[1][2]["ext"]) > 1e-6):
                return no("cannot tell whether the printer executed a command that must not be replayed "
                          "(M600/M0/G28/...): the journal is one line behind the printer", **base)
            pp, ll, st = ok[0]   # both match and are equivalent: replaying the extra line is harmless
            if len(ok) == 1:
                pp, ll, st = ok[0]
            base.update(pos=pp, lineno=ll)
            bad = temps_ok(st, base)
            return bad or dict(ok=True, reason="probe and position agree", state=st, tstate=st,
                               warnings=warnings, reheat=reheat[0], **base)

    if require_probe:
        why = "the PC rebooted since the print, so the end of the journal may be missing"
        if scan is None:
            return no(why + ", and the gcode was not searched for the printer's position")
        if scan["unknown"]:
            return no("gcode contains commands the simulator does not know: %s" % ", ".join(sorted(scan["unknown"])))
        base = dict(matches=len(scan["hits"]), checked=window + SCAN_AHEAD, method="scan")
        if not scan["found_last"]:
            return no(why + ", and its last line is not a line boundary of the gcode", **base)
        if not scan["hits"]:
            return no(why + ", and the printer's position fits no line near the last journalled one", **base)
        if len(scan["hits"]) > 1 or scan["near"]:
            return no(why + ", and the printer's position fits more than one place in the gcode: find the line by "
                      "hand", **base)
        pos, lineno, st = scan["hits"][0]
        base.update(pos=pos, lineno=lineno)
        if not scan["barriers"] == st["barriers"] == st["run_barriers"]:
            return no("a command that must not be replayed or skipped (M600/M0/G28/...) lies between the matched "
                      "line and the last journalled one", **base)
        warnings.append(why + ": the resume line was found from the printer's position alone (one match, %+d lines "
                        "from the last journalled line). Check that the nozzle is still where the print stopped"
                        % (lineno - sent[-1][0]))
        bad = temps_ok(st, base)
        return bad or dict(ok=True, reason="position found in the gcode after a PC crash", state=st, tstate=st,
                           warnings=warnings, reheat=reheat[0], **base)
    cands = [(l, p, sim_states.get(p)) for l, p in sent[-window:]]
    nxt = sim_states.get(journal["next_pos"]) if journal.get("next_pos") else None
    if nxt is not None and match(nxt):   # a line the printer may have run but the journal missed (only if it fits M114)
        cands.append((sent[-1][0] + 1, journal["next_pos"], nxt))
    cands = [c for c in cands if c[2] is not None]
    if not cands:
        return no("no candidate line could be simulated")
    idx = [i for i, c in enumerate(cands) if match(c[2])]
    if not idx:
        return no("printer position matches none of the last %d sent lines" % len(cands),
                  checked=len(cands), matches=0)
    nj = len([c for c in cands if c[1] != journal.get("next_pos")])   # journalled candidates come first
    k = idx[0]      # earliest: replaying idempotent lines is safe, skipping one is not (the last lines sent may
    lineno, pos, st = cands[k]    # never have reached the printer, so a later match could skip them)
    tail = [c[2] for c in cands[k:nj]] or [st]    # journalled lines only: states k..m
    base = dict(pos=pos, lineno=lineno, matches=len(idx), checked=len(cands), method="position")
    # Simulator-vs-simulator comparisons are exact (the printer tolerance does not apply to them).
    if tail[-1]["barriers"] != st["barriers"]:
        return no("a command that must not be replayed (M600/M0/G28/G29/G10/M84/...) lies between the matched "
                  "line and the last sent line", **base)
    if abs(tail[-1]["ext"] - st["ext"]) > 1e-6:
        return no("extrusion happens between the matched line and the last sent line (the head returned to the "
                  "same place): replaying could extrude twice", **base)
    if any((t["abs_xyz"], t["abs_e"]) != (st["abs_xyz"], st["abs_e"]) for t in tail):
        return no("positioning mode (G90/G91/M82/M83) changes between the matched line and the last sent line",
                  **base)
    nxt_hit = [i for i in idx if i >= nj]     # the unjournalled next line also fits M114: did the printer run it?
    if nxt_hit and (cands[nxt_hit[0]][2]["barriers"] != tail[-1]["barriers"]
                    or abs(cands[nxt_hit[0]][2]["ext"] - tail[-1]["ext"]) > 1e-6):
        return no("a command that must not be replayed (M600/M0/G28/...) may have been executed without being "
                  "journalled", **base)
    last = tail[-1]  # what the printer actually holds after executing everything sent
    bad = temps_ok(last, base, heat=st)
    if bad:
        return bad
    return dict(ok=True, reason="position matches", state=st, tstate=last, warnings=warnings,
                reheat=reheat[0], **base)
