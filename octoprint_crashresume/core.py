"""Gcode simulator, journal and resume decision. No OctoPrint imports."""
import codecs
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

BARRIERS = {"M84", "M18", "G10", "G11", "G12", "G27", "G28", "G29", "G60", "G61", "M0", "M1", "M25", "M600",
            "M601", "M702", "M701"}
KNOWN = {"G0", "G1", "G2", "G3", "G4", "G20", "G21", "G90", "G91", "G92", "M82", "M83", "M104",
         "M109", "M140", "M190", "M106", "M107", "M220", "M221", "M204", "M205",
         "M201", "M203", "M900", "M420", "M117", "M73", "M118", "M105", "M110", "M400", "M500",
         "M413", "M290", "T0", "M141", "M191", "M108", "M155", "M115", "M114"}

LASTLINE_RE = re.compile(r"Last Line:\s*(\d+)[ \t]*\r?\n")


def probe_line(n=99999999):
    """An out-of-sequence line: Marlin rejects it and reports the last line number it accepted."""
    body = f"N{n} M105".encode()
    checksum = 0
    for char in body:
        checksum ^= char
    return body + b"*" + str(checksum).encode() + b"\n"


def parse_last_line(text):
    m = LASTLINE_RE.search(text)
    return int(m.group(1)) if m else None


def probe_serial(open_serial, timeout=6.0, clock=time.monotonic, listen=2.6):
    ser = open_serial()
    raw, mark = "", None
    try:
        try:
            ser.reset_input_buffer()
        except OSError:
            pass
        started = clock()
        deadline = started + timeout
        while clock() < deadline:
            chunk = ser.read(256)
            if chunk:
                raw += chunk.decode("utf-8", "replace")
            if mark is None:
                done = raw[:raw.rfind("\n")] if "\n" in raw else ""
                saw_report = any(line.strip().startswith(("T:", "ok T:")) for line in done.splitlines())
            if mark is None and (saw_report or clock() - started > listen):
                ser.write(b"\n" + probe_line())
                mark = len(raw)
                continue
            if mark is not None:
                after = raw[mark:]
                if parse_last_line(after) is not None and "\nok" in "\n" + after:
                    break
        lines = [line.strip() for line in raw.splitlines()]
        before = [line.strip() for line in raw[:mark].splitlines()] if mark is not None else lines
        # autoreport is lost on a reboot, so seeing it proves the board kept running
        alive = any(line.startswith(("T:", "ok T:")) for line in before)
        reset = any(line.endswith("start") for line in lines) and not alive
        return dict(n=parse_last_line(raw[mark:]) if mark is not None else None, reset=reset, alive=alive,
                    raw=raw[-400:])
    finally:
        ser.close()


def probe_bauds(open_for_baud, bauds, timeout=6.0, clock=time.monotonic):
    tried, last = [], None
    for baud in dict.fromkeys(x for x in bauds if x):
        tried.append(baud)
        last = probe_serial(lambda baud=baud: open_for_baud(baud), timeout=timeout, clock=clock)
        if last["n"] is not None or last.get("alive"):
            last.update(baud=baud, tried=tried)
            return last
    last = last or dict(n=None, reset=False, alive=False, raw="")
    last.update(baud=None, tried=tried)
    return last


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as fh:
            return fh.read().strip()
    except OSError:
        return None


def probe_ahead(journal, probe_n, ahead=3):
    recs = journal.get("sent_n", [])
    if not recs or any(n is None for n, _, _ in recs):
        return False
    return probe_n > recs[-1][0] + ahead


def probe_target(journal, probe_n, back=2, ahead=3):
    """(N, lineno, offset) of the last journalled line with N <= probe_n, or None if implausible."""
    recs = journal.get("sent_n", [])
    if not recs or any(n is None for n, _, _ in recs):
        return None
    numbers = [n for n, _, _ in recs]
    if any(b <= a for a, b in zip(numbers, numbers[1:])):
        return None
    if not (numbers[-1] - back <= probe_n <= numbers[-1] + ahead):
        return None
    mapped = [line for line in recs if line[0] <= probe_n]
    return mapped[-1] if mapped else None


def next_line_end(path, pos):
    with open(path, "rb") as fh:
        fh.seek(pos)
        end = pos
        for raw in fh:
            end += len(raw)
            if raw.decode("utf-8", "replace").split(";", 1)[0].strip():
                return end
    return None


def check_temps(observed, expected, tol_temp=8.0, cold_margin=25.0):
    hotend, hotend_target, bed, bed_target = observed
    if abs(hotend_target - expected["hotend"]) > tol_temp:
        return f"hotend target {hotend_target} != journalled {expected['hotend']}"
    if bed_target is not None and abs(bed_target - expected["bed"]) > tol_temp:
        return f"bed target {bed_target} != journalled {expected['bed']}"
    if expected["hotend"] > 0 and (hotend is None or hotend < expected["hotend"] - cold_margin):
        return f"hotend has cooled to {hotend} (target {expected['hotend']})"
    if bed_target is not None and expected["bed"] > 0 and (bed is None or bed < expected["bed"] - cold_margin):
        return f"bed has cooled to {bed} (target {expected['bed']})"
    return None


def parse_m114(text):
    m = M114_RE.search(text)
    return tuple(float(v) for v in m.groups()) if m else None


def parse_temps(text):
    """Returns (hotend_actual, hotend_target, bed_actual, bed_target)."""
    m = TEMP_RE.search(text)
    if not m:
        return None
    return tuple(float(v) if v is not None else None for v in m.groups())


def parse_command(line):
    line = line.lstrip("\ufeff").split(";", 1)[0].strip()
    m = CMD_RE.match(line)
    if not m:
        return (None, {}) if not line else ("?" + line[:12], {})
    cmd = m.group(1).upper() + str(int(m.group(2)))
    params = {k.upper(): float(v) for k, v in PARAM_RE.findall(line[m.end():])}
    return cmd, params


class Sim:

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
        self.barriers = 0
        self.last_barrier = None
        self.ext = 0.0
        self.ret = 0.0
        self.retract_len = 0.0
        self.zext = 0.0
        self.accel = {}
        self.jerk = {}
        self.m73 = None

    def apply(self, line):
        cmd, args = parse_command(line)
        if cmd is None:
            return
        if cmd in ("G0", "G1", "G2", "G3"):
            for axis in "XYZ":
                if axis in args:
                    self.pos[axis] = args[axis] if self.abs_xyz else self.pos[axis] + args[axis]
            if "E" in args:
                target = args["E"] if self.abs_e else self.pos["E"] + args["E"]
                amount = target - self.pos["E"]
                if amount > 0:
                    self.ext += amount
                    if any(axis in args for axis in "XYZ"):
                        self.zext = max(self.zext, self.pos["Z"])
                if amount > 1e-9 and any(axis in args for axis in "XYZ"):
                    self.ret = 0.0
                else:
                    self.ret = min(0.0, self.ret + amount)
                    if -8.0 < amount < 0 and not any(axis in args for axis in "XYZ"):
                        self.retract_len = max(self.retract_len, -amount)
                self.pos["E"] = target
            if "F" in args:
                self.feed = args["F"]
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
            for axis in "XYZE":
                if axis in args:
                    self.pos[axis] = args[axis]
        elif cmd in ("M104", "M109"):
            if "S" in args or "R" in args:
                self.hotend = args.get("S", args.get("R"))
        elif cmd in ("M140", "M190"):
            if "S" in args or "R" in args:
                self.bed = args.get("S", args.get("R"))
        elif cmd in ("M204", "M205"):
            clean = line.lstrip("\ufeff").split(";", 1)[0].strip()
            signature = tuple(sorted(k for k in args if k in "PRTSXYZEJ"))
            if signature:
                table = self.accel if cmd == "M204" else self.jerk
                table.pop(signature, None)
                table[signature] = clean
        elif cmd == "M73":
            self.m73 = line.lstrip("\ufeff").split(";", 1)[0].strip()
        elif cmd == "M106":
            if args.get("P", 0) == 0:
                self.fan = args.get("S", 255.0)
        elif cmd == "M107":
            if args.get("P", 0) == 0:
                self.fan = 0.0
        elif cmd == "M220" and "S" in args:
            self.speed = args["S"]
        elif cmd == "M221" and "S" in args:
            self.flow = args["S"]
        elif cmd == "M486":
            if set(args) & set("PCUR"):
                self.barriers += 1
                self.last_barrier = cmd
        elif cmd in BARRIERS:
            self.barriers += 1
            self.last_barrier = cmd
        elif cmd not in KNOWN:
            self.unknown.add(cmd)

    def state(self):
        return dict(xyze=tuple(self.pos[k] for k in "XYZE"), abs_xyz=self.abs_xyz,
                    abs_e=self.abs_e, hotend=self.hotend, bed=self.bed, fan=self.fan,
                    flow=self.flow, speed=self.speed, feed=self.feed, barriers=self.barriers,
                    last_barrier=self.last_barrier, ext=self.ext,
                    ret=self.ret, retract_len=self.retract_len, zext=self.zext, accel=list(self.accel.values()),
                    jerk=list(self.jerk.values()), m73=self.m73)


def simulate_candidates(path, offsets):
    """Returns ({end_offset: state}, unknown_commands)."""
    wanted = sorted(set(offsets))
    states = {}
    if not wanted:
        return states, set()
    sim = Sim()
    pos = 0
    next_index = 0
    with open(path, "rb") as fh:
        for raw in fh:
            pos += len(raw)
            sim.apply(raw.decode("utf-8", "replace"))
            while next_index < len(wanted) and wanted[next_index] == pos:
                states[wanted[next_index]] = sim.state()
                next_index += 1
            if next_index >= len(wanted):
                break
    return states, sim.unknown


def _path_points(x0, y0, x1, y1, cmd, args, step=1.0):
    if cmd in ("G2", "G3") and ("I" in args or "J" in args):
        cx, cy = x0 + args.get("I", 0.0), y0 + args.get("J", 0.0)
        radius = math.hypot(x0 - cx, y0 - cy)
        start_angle, end_angle = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
        sweep = ((end_angle - start_angle) % (2 * math.pi) if cmd == "G3"
                 else -((start_angle - end_angle) % (2 * math.pi)))
        if abs(sweep) < 1e-9:
            sweep = 2 * math.pi if cmd == "G3" else -2 * math.pi
        steps = max(1, int(math.ceil(abs(sweep) * radius / step)))
        return [(cx + radius * math.cos(start_angle + sweep * i / steps),
                 cy + radius * math.sin(start_angle + sweep * i / steps))
                for i in range(1, steps)] + [(x1, y1)]
    steps = max(1, int(math.ceil(math.hypot(x1 - x0, y1 - y0) / step)))
    return [(x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps) for i in range(1, steps + 1)]


LOW_Z = 0.6


def survey(path, upto=None):
    sim = Sim()
    box, tall, cells = [1e9, -1e9, 1e9, -1e9], [1e9, -1e9, 1e9, -1e9], set()
    zmax = last_ext = 0.0
    pos = 0

    def grow(bounds, x, y):
        bounds[0], bounds[1], bounds[2], bounds[3] = (
            min(bounds[0], x), max(bounds[1], x), min(bounds[2], y), max(bounds[3], y))

    with open(path, "rb") as fh:
        for raw in fh:
            pos += len(raw)
            line = raw.decode("utf-8", "replace")
            x0, y0 = sim.pos["X"], sim.pos["Y"]
            sim.apply(line)
            if sim.ext <= last_ext + 1e-9:
                continue
            last_ext = sim.ext
            cmd, args = parse_command(line)
            z = sim.pos["Z"]
            zmax = max(zmax, z)
            printed = z > LOW_Z and (upto is None or pos <= upto)
            points = _path_points(x0, y0, sim.pos["X"], sim.pos["Y"], cmd, args)
            if "X" in args or "Y" in args:
                points.append((x0, y0))
            for x, y in points:
                grow(box, x, y)
                cells.add((math.floor(x), math.floor(y)))
                if printed:
                    grow(tall, x, y)
    if box[0] > box[1]:
        return None
    return dict(xmin=box[0], xmax=box[1], ymin=box[2], ymax=box[3], zmax=zmax, cells=cells,
                tall=tuple(tall) if tall[0] <= tall[1] else None)


PURGE_E_PER_MM = 0.1
PURGE_Z = 0.4
PURGE_GAP = 0.6


def choose_strip(area, bed, height, purge, head=50.0, max_height=25.0, edge=7.0, keep=3.0):
    """A free strip on the bed for the purge line, or None."""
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
                rect = (lo, hi, start, start + length) if along_y else (start, start + length, lo, hi)
                dist = 1e9
                if tall:
                    dist = math.hypot(max(tall[0] - rect[1], rect[0] - tall[1], 0.0),
                                      max(tall[2] - rect[3], rect[2] - tall[3], 0.0))
                if dist >= head and (best is None or dist > best[0] + 1e-9) and free(*rect):
                    best = (dist, ((across, start), (across, start + length), (side, 0.0)) if along_y
                            else ((start, across), (start + length, across), (0.0, side)))
                start += 10.0
    return best and best[1]


def choose_park(extent, bed, margin=10.0, edge=5.0):
    bx, by = bed[0], bed[1]
    cx = min(max((extent["xmin"] + extent["xmax"]) / 2, edge), bx - edge)
    cy = min(max((extent["ymin"] + extent["ymax"]) / 2, edge), by - edge)
    wipe = min(5.0, margin / 2)
    candidates = [
        (extent["xmax"] + margin, cy, -wipe, 0.0),
        (extent["xmin"] - margin, cy, wipe, 0.0),
        (cx, extent["ymin"] - margin, 0.0, wipe),
        (cx, extent["ymax"] + margin, 0.0, -wipe),
    ]
    for x, y, dx, dy in candidates:
        if edge <= x <= bx - edge and edge <= y <= by - edge:
            return (round(x, 3), round(y, 3), round(x + dx, 3), round(y + dy, 3))
    return None


def purge_line_moves(strip, purge, purge_feed, retract, travel_z):
    (x0, y0), (x1, y1), (side_x, side_y) = strip
    extrude = purge / 2.0
    feed = purge_feed / PURGE_E_PER_MM
    quarter_x, quarter_y = x0 + (x1 - x0) / 4.0, y0 + (y1 - y0) / 4.0
    wipe_x, wipe_y = x0 + side_x + (x1 - x0) / 5.0, y0 + side_y + (y1 - y0) / 5.0
    return [f"G1 Z{PURGE_Z:.2f} F240",
            f"G1 X{quarter_x:.3f} Y{quarter_y:.3f} E{extrude / 4.0:.4f} F{feed / 2.0:g}",
            f"G1 X{x1:.3f} Y{y1:.3f} E{extrude * 0.75:.4f} F{feed:g}",
            f"G1 X{x1 + side_x:.3f} Y{y1 + side_y:.3f} F{feed:g}",
            f"G1 X{x0 + side_x:.3f} Y{y0 + side_y:.3f} E{extrude:.4f} F{feed:g}",
            f"G1 E-{retract:g} F1200",
            f"G1 X{wipe_x:.3f} Y{wipe_y:.3f} F9000",
            f"G1 Z{travel_z:.2f} F600"]


def build_preamble(state, observed, extent, *, bed=(220.0, 220.0, 250.0), lift=15.0, purge=20.0,
                   purge_feed=150.0, retract=0.8, margin=10.0, edge=5.0, purge_line=True):
    """Gcode that lifts, parks beside the part, reheats, purges and returns to `state`."""
    x, y, z, extruder = state["xyze"]
    observed_z = observed[2]
    hotend, bed_target = state["hotend"], state["bed"]
    purge_on = hotend > 0
    do_purge = purge_on and purge > 0
    travel_z = max(observed_z, state.get("zext", 0.0)) + lift
    if travel_z > bed[2] - 1.0:
        raise ValueError(f"not enough Z travel left to lift the nozzle {lift:.0f} mm clear of the printed part "
                         f"({travel_z:.1f} mm needed, {bed[2] - 1.0:.1f} available)")
    lift_by = travel_z - observed_z
    park = strip = None
    if do_purge and purge_line and extent is not None:
        strip = choose_strip(extent, bed, max(observed_z, state.get("zext", 0.0)), purge)
    if purge_on and not strip:
        if extent is None:
            raise ValueError("cannot tell where the part is, so there is no safe place to purge")
        park = choose_park(extent, bed, margin, edge)
        if park is None:
            raise ValueError("no free area beside the part to purge on this bed")
    lines = []
    if state.get("m73"):
        lines.append(state["m73"])
    lines += ["G91", f"G1 Z{lift_by:.2f} F240", "G90", "M83"]       # G90 also resets the extruder mode
    if purge_on:
        start_x, start_y = strip[0] if strip else park[:2]
        lines.append(f"G1 X{start_x:.3f} Y{start_y:.3f} F6000")
    if bed_target > 0:
        lines += [f"M140 S{bed_target:g}", f"M190 S{bed_target:g}"]
    if hotend > 0:
        lines += [f"M104 S{hotend:g}", f"M109 S{hotend:g}"]
    if bed_target > 0:
        lines.append(f"M140 S{bed_target:g}")
    retracted = state.get("ret", 0.0) < -0.1
    retraction = abs(state["ret"]) if retracted else (state.get("retract_len") or retract)
    if retraction > 8.0:
        raise ValueError(f"the file expects {retraction:.1f} mm of filament to be retracted at this point: more than "
                         "the 8 mm the preamble can restore")
    if strip:
        lines += purge_line_moves(strip, purge, purge_feed, retraction, travel_z)
    elif purge_on:
        wipe_x, wipe_y = park[2:]
        if do_purge:
            lines += [f"G1 E{purge:g} F{purge_feed:g}", "G4 P3000", f"G1 E-{retraction:g} F1200"]
            lines += [f"G1 X{wipe_x:.3f} Y{wipe_y:.3f} F9000", f"G1 X{start_x:.3f} Y{start_y:.3f} F9000"]
        lines.append(f"G1 X{wipe_x:.3f} Y{wipe_y:.3f} F6000")
    lines += [f"G1 X{x:.3f} Y{y:.3f} F9000", f"G1 Z{z:.3f} F240"]
    if do_purge and not retracted:
        lines.append(f"G1 E{retraction:g} F1200")
    lines += [f"M220 S{state['speed']:g}", f"M221 S{state['flow']:g}"]
    lines += list(state.get("accel", [])) + list(state.get("jerk", []))
    lines.append(f"M106 S{state['fan']:g}" if state["fan"] > 0 else "M107")
    if state.get("feed"):
        lines.append(f"G1 F{state['feed']:g}")
    if not state["abs_xyz"]:
        lines.append("G91")
    lines += ["M82", f"G92 E{extruder:.5f}"] if state["abs_e"] else ["M83"]
    return dict(lines=lines, park=park or strip[0] if purge_on else None, lift=lift_by, strip=strip)


def file_fingerprint(path):
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    valid = True
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
            if valid:
                try:
                    decoder.decode(chunk)
                except UnicodeDecodeError:
                    valid = False
    return digest.hexdigest(), valid


def append_record(path, **record):
    record.setdefault("ts", round(time.time(), 3))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n" + json.dumps(record, separators=(",", ":")) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


class Journal:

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

    def write(self, **record):
        record.setdefault("ts", round(time.time(), 3))
        self._fh.write(json.dumps(record, separators=(",", ":")) + "\n")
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
            record = json.loads(raw)
        except ValueError:
            continue
        if isinstance(record, dict):
            into.append(record)


def read_journal(path, head_bytes=16384, tail_bytes=262144):
    """Reads only the start and end of the file, which can be very large."""
    recs_head, recs_tail = [], []
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        _parse(fh.read(head_bytes).decode("utf-8", "replace"), recs_head)
        if size > head_bytes:
            fh.seek(max(head_bytes, size - tail_bytes))
            text = fh.read().decode("utf-8", "replace")
            if size - tail_bytes > head_bytes:
                text = text.split("\n", 1)[-1]  # first line may be cut in half
            _parse(text, recs_tail)
    header = sha = end = stepper = link = None
    utf8 = True
    sent, sent_n, last_ts = [], [], None
    tail_recs = recs_tail if size > head_bytes else recs_head
    for record in recs_head + recs_tail:
        kind = record.get("t")
        if kind in ("s", "h"):
            last_ts = record.get("ts", last_ts)
        if kind == "h" and header is None:
            header = record
        elif kind in ("sha", "meta"):
            if record.get("sha256"):
                sha, utf8 = record["sha256"], record.get("utf8", True)
            if kind == "meta" and record.get("s") is not None:
                stepper = record["s"]
        elif kind == "m84":
            stepper = record.get("s")
        elif kind == "link":
            link = record
        elif kind == "e":
            end = record
    for record in tail_recs:
        if record.get("t") == "s":
            sent.append((record["l"], record["p"]))
            sent_n.append((record.get("n"), record["l"], record["p"]))
    return dict(header=header, sha=sha, utf8=utf8, stepper=stepper, link=link, sent=sent, sent_n=sent_n,
                end=end, last_ts=last_ts)


def find_unfinished(directory, exclude=None):
    try:
        names = sorted(entry for entry in os.listdir(directory) if entry.endswith(".jsonl"))
    except OSError:
        return None
    for name in reversed(names[-5:]):
        path = os.path.join(directory, name)
        if exclude and os.path.abspath(path) == os.path.abspath(exclude):
            continue
        try:
            journal = read_journal(path)
        except OSError:
            continue
        if journal["end"]:
            return None
        if journal["header"] and journal["sent"]:
            journal["path"] = path
            return journal
    return None


SCAN_AHEAD = 5000


def scan_position(path, sent, observed, *, window=64, ahead=SCAN_AHEAD, tol_xyz=0.02, tol_e=0.03, near_e=0.3):
    """Search the gcode around the last journalled line for the position the printer reports."""
    ox, oy, oz, oe = observed
    first, last = sent[-window:][0][1], sent[-1][1]
    sim, pos, line_number, after = Sim(), 0, 0, None
    hits, near, found_last, barriers, inside = [], 0, False, None, False
    base = None
    with open(path, "rb") as fh:
        for raw in fh:
            pos += len(raw)
            line_number += 1
            sim.apply(raw.decode("utf-8", "replace"))
            if pos == last:
                found_last, barriers, after = True, sim.barriers, 0
                base = line_number
            elif after is not None:
                after += 1
                if after > ahead:
                    break
            if pos < first:
                continue
            position = sim.pos
            if max(abs(position["X"] - ox), abs(position["Y"] - oy), abs(position["Z"] - oz)) > tol_xyz:
                inside = False
                continue
            distance_e = abs(position["E"] - oe)
            if distance_e <= tol_e:
                if not inside:
                    hits.append([pos, line_number, sim.state()])
                hits[-1][2]["run_barriers"] = sim.barriers
                inside = True
            else:
                inside = False
                near += distance_e <= near_e
    if base is not None:
        hits = [(offset, sent[-1][0] + number - base, state) for offset, number, state in hits]
    return dict(hits=hits, near=near, unknown=sim.unknown, barriers=barriers, found_last=found_last)


def decide(journal, observed_xyze, observed_temps, sim_states, *, probe=None, unknown=(), tol_xyz=0.02,
           tol_e=0.03, tol_temp=8.0, cold_margin=25.0, window=64, now=None, max_gap=None, require_probe=False,
           assist=False, scan=None):
    """Pick the line to resume at. Returns ok=False on any doubt."""
    warnings = []
    reheat = False

    def refuse(reason, **kw):
        return dict(ok=False, reason=reason, **kw)

    sent = journal["sent"]
    if not sent:
        return refuse("journal has no sent file lines")
    if unknown:
        return refuse("gcode contains commands the simulator does not know: " + ", ".join(sorted(unknown)))
    if max_gap is not None and journal["last_ts"] is not None:
        gap = (now if now is not None else time.time()) - journal["last_ts"]
        if gap > max_gap:
            if not assist:
                return refuse(f"printer stood still {gap:.0f}s > {max_gap:.0f}s: position cannot be trusted")
            warnings.append(f"the printer stood still {gap:.0f}s (steppers release after {max_gap:.0f}s+): Marlin "
                            "still reports its position, but nobody has verified the head, bed and Z did not move")
    if observed_xyze is None:
        return refuse("no M114 reading")
    if not observed_temps or observed_temps[1] is None:
        return refuse("no M105 temperature reading")

    if probe and probe.get("reset"):
        return refuse("the printer rebooted when its serial port was opened; its position is gone")

    def match(state):
        sx, sy, sz, se = state["xyze"]
        return abs(sx - ox) <= tol_xyz and abs(sy - oy) <= tol_xyz and abs(sz - oz) <= tol_xyz \
            and abs(se - oe) <= tol_e

    ox, oy, oz, oe = observed_xyze

    def temps_ok(state, base, heat=None):
        nonlocal reheat
        why = check_temps(observed_temps, state, tol_temp, cold_margin)
        if why and assist:
            reheat = True
            target_state = heat or state
            warnings.append(f"heaters differ from the print ({why}): they will be reheated to "
                            f"{target_state['hotend']:g} C nozzle / {target_state['bed']:g} C bed "
                            "and the nozzle purged beside the part. "
                            "The bed has cooled, so the part may have come loose or warped: check it first")
            return None
        return refuse(why, **base) if why else None

    if probe and probe.get("n") is not None and probe_ahead(journal, probe["n"]):
        return refuse(f"the printer accepted lines (N{probe['n']}) that the journal does not have: the journal is "
                      "behind (PC crash, lost records); resuming from the position alone could replay or skip work")
    missing = [offset for _, offset in sent[-window:] if sim_states.get(offset) is None]
    if missing:
        return refuse(f"{len(missing)} journalled line offsets are not line boundaries of the gcode as simulated "
                      "(newline handling differs from OctoPrint's); offsets cannot be trusted")

    if probe and probe.get("n") is not None:
        target = probe_target(journal, probe["n"])
        if target:
            number, lineno, pos = target
            base = dict(pos=pos, lineno=lineno, matches=1, checked=1, method="probe", probe_n=probe["n"], line_n=number)
            options = [(pos, lineno)]
            if probe["n"] > number and journal.get("next_pos") and number == journal["sent_n"][-1][0]:
                options.append((journal["next_pos"], lineno + 1))
            simulated = [(pos, lineno, sim_states.get(pos)) for pos, lineno in options]
            if any(state is None for _, _, state in simulated):
                return refuse("probe line could not be simulated", **base)
            fitting = [candidate for candidate in simulated if match(candidate[2])]
            if not fitting:
                return refuse(f"the printer says line N{probe['n']} was its last, but M114 does not match the "
                              "gcode there", **base)
            if len(fitting) == 2 and (fitting[0][2]["barriers"] != fitting[1][2]["barriers"]
                                      or abs(fitting[0][2]["ext"] - fitting[1][2]["ext"]) > 1e-6):
                return refuse("cannot tell whether the printer executed a command that must not be replayed "
                              "(M600/M0/G28/...): the journal is one line behind the printer", **base)
            pos, lineno, state = fitting[0]
            base.update(pos=pos, lineno=lineno)
            problem = temps_ok(state, base)
            return problem or dict(ok=True, reason="probe and position agree", state=state, tstate=state,
                                   warnings=warnings, reheat=reheat, **base)

    if require_probe:
        why = "the PC rebooted since the print, so the end of the journal may be missing"
        if scan is None:
            return refuse(why + ", and the gcode was not searched for the printer's position")
        if scan["unknown"]:
            return refuse("gcode contains commands the simulator does not know: " + ", ".join(sorted(scan["unknown"])))
        base = dict(matches=len(scan["hits"]), checked=window + SCAN_AHEAD, method="scan")
        if not scan["found_last"]:
            return refuse(why + ", and its last line is not a line boundary of the gcode", **base)
        if not scan["hits"]:
            return refuse(why + ", and the printer's position fits no line near the last journalled one", **base)
        if len(scan["hits"]) > 1 or scan["near"]:
            return refuse(why + ", and the printer's position fits more than one place in the gcode: find the line "
                          "by hand", **base)
        pos, lineno, state = scan["hits"][0]
        base.update(pos=pos, lineno=lineno)
        if not scan["barriers"] == state["barriers"] == state["run_barriers"]:
            return refuse("a command that must not be replayed or skipped (M600/M0/G28/...) lies between the matched "
                          "line and the last journalled one", **base)
        warnings.append(f"{why}: the resume line was found from the printer's position alone (one match, "
                        f"{lineno - sent[-1][0]:+d} lines from the last journalled line). Check that the nozzle "
                        "is still where the print stopped")
        problem = temps_ok(state, base)
        return problem or dict(ok=True, reason="position found in the gcode after a PC crash", state=state,
                               tstate=state, warnings=warnings, reheat=reheat, **base)
    candidates = [(lineno, pos, sim_states.get(pos)) for lineno, pos in sent[-window:]]
    unjournalled = sim_states.get(journal["next_pos"]) if journal.get("next_pos") else None
    if unjournalled is not None and match(unjournalled):
        candidates.append((sent[-1][0] + 1, journal["next_pos"], unjournalled))
    candidates = [candidate for candidate in candidates if candidate[2] is not None]
    if not candidates:
        return refuse("no candidate line could be simulated")
    matching = [i for i, candidate in enumerate(candidates) if match(candidate[2])]
    last_sent = sim_states[sent[-1][1]]
    not_resumable = None
    if last_sent["ext"] == 0:
        not_resumable = "nothing had been printed yet: start the print again from the beginning"
    elif all(abs(v) <= tol_xyz for v in observed_xyze) and not match(last_sent):
        not_resumable = ("the printer reports position 0, 0, 0: it has restarted and lost its position "
                         "(OctoPrint's virtual printer always restarts together with OctoPrint)")
    if not matching:
        return refuse(not_resumable or f"printer position matches none of the last {len(candidates)} sent lines",
                      checked=len(candidates), matches=0)
    journalled_count = len([candidate for candidate in candidates if candidate[1] != journal.get("next_pos")])
    first = matching[0]      # earliest match: repeating a line is safe, skipping one is not
    lineno, pos, state = candidates[first]
    tail = [candidate[2] for candidate in candidates[first:journalled_count]] or [state]
    base = dict(pos=pos, lineno=lineno, matches=len(matching), checked=len(candidates), method="position")
    if tail[-1]["barriers"] != state["barriers"]:
        line, _, blocked = next(candidate for candidate in candidates[first:journalled_count]
                                if candidate[2]["barriers"] != state["barriers"])
        return refuse(not_resumable or f"cannot tell whether the printer already ran {blocked['last_barrier']} "
                      f"(line {line}), which must not be replayed", **base)
    if abs(tail[-1]["ext"] - state["ext"]) > 1e-6:
        return refuse("extrusion happens between the matched line and the last sent line (the head returned to the "
                      "same place): replaying could extrude twice", **base)
    if any((later["abs_xyz"], later["abs_e"]) != (state["abs_xyz"], state["abs_e"]) for later in tail):
        return refuse("positioning mode (G90/G91/M82/M83) changes between the matched line and the last sent line",
                      **base)
    unjournalled_match = [i for i in matching if i >= journalled_count]
    if unjournalled_match and (candidates[unjournalled_match[0]][2]["barriers"] != tail[-1]["barriers"]
                               or abs(candidates[unjournalled_match[0]][2]["ext"] - tail[-1]["ext"]) > 1e-6):
        return refuse("a command that must not be replayed (M600/M0/G28/...) may have been executed without being "
                      "journalled", **base)
    last = tail[-1]
    problem = temps_ok(last, base, heat=state)
    if problem:
        return problem
    return dict(ok=True, reason="position matches", state=state, tstate=last, warnings=warnings,
                reheat=reheat, **base)
