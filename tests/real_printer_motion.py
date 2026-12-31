"""Crash-resume on the REAL printer with moving and heating jobs (the bed must be CLEAR).

Scenarios (env SCEN):
  air       homes, then zig-zags the head at Z40 with no extrusion and no heat; killed mid-job; POSITION method only
  air_probe the same with the startup probe (probe + M114 must agree)
  hot       heats to 210/50, prints intro lines and a 12-layer 25 mm square (TPU speeds); killed mid-print;
            resumed within seconds through the probe + M114 (normal, non-assisted resume, heaters still hot)
  hot_pos   the same, POSITION method only (the plugin may legitimately refuse: it must never resume wrongly)
  assisted  the same, but the host stays down for GAP seconds (default 660): the firmware's idle timeout switches the
            heaters off, the plugin must offer an assisted plan (warnings + preamble), the test acknowledges it
Every move is followed by `M118 Snnnn`; the printer's own echoes (serial log) must come out strictly consecutive:
no gap (skipped line) and no repeat (replayed line).

Run inside the container that owns the serial port (stdlib; the container python has OctoPrint and pyserial):
    docker exec -i -e SCEN=air octoprint python3 - < tests/real_printer_motion.py
Env: PORT_DEV, BAUD (250000), SCEN, GAP, KILL (completion fraction, 0.4), LAYERS (12), SLOT (0..4 bed position / intro
line column so successive hot tests do not overlap), KEEP=1."""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

KEY = "REALTESTKEY0123456789REALTESTKEY01"
PORT = 5057
BASE = "http://127.0.0.1:%d" % PORT
DEV = os.environ.get("PORT_DEV", "/dev/ttyUSB0")
BAUD = int(os.environ.get("BAUD", 250000))
SCEN = os.environ.get("SCEN", "air")
assert SCEN in ("air", "air_probe", "hot", "hot_pos", "assisted")
GAP = float(os.environ.get("GAP", 660 if SCEN == "assisted" else 3))
KILL = float(os.environ.get("KILL", 0.4 if SCEN.startswith("air") else 0.5))
LAYERS = int(os.environ.get("LAYERS", 12))
SLOT = int(os.environ.get("SLOT", 0))
HOT, BED = 210, 50
PROBE = SCEN in ("air_probe", "hot", "assisted")
work = tempfile.mkdtemp(prefix="crreal-")
basedir = os.path.join(work, "op")
os.makedirs(basedir)
open(os.path.join(basedir, "config.yaml"), "w").write(
    """
api: {key: %s}
server: {firstRun: false, onlineCheck: {enabled: false}, connectivityCheck: {enabled: false}, pluginBlacklist: {enabled: false}, seenWizards: {}}
plugins:
  _disabled: [softwareupdate, announcements, tracking, errortracking, backup, pluginmanager, virtual_printer, discovery]
  serial_connector: {log: true}
  crashresume: {probe_on_startup: %s, assisted_resume: %s, purge_mm: 10}
"""
    % (KEY, "true" if PROBE else "false", "true" if SCEN == "assisted" else "false")
)
log = open(os.path.join(work, "octo.log"), "ab")
print("scenario:", SCEN, "| work dir:", work, flush=True)


def req(path, method="GET", data=None, files=None):
    h = {"X-Api-Key": KEY}
    body = None
    if files:
        b = "----x"
        h["Content-Type"] = "multipart/form-data; boundary=" + b
        body = (
            (
                '--%s\r\nContent-Disposition: form-data; name="file"; filename="t.gcode"\r\nContent-Type: application/octet-stream\r\n\r\n'
                % b
            ).encode()
            + files
            + ("\r\n--%s--\r\n" % b).encode()
        )
    elif data is not None:
        h["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    r = urllib.request.Request(BASE + path, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as f:
            t = f.read()
            return json.loads(t) if t else {}
    except urllib.error.HTTPError as e:
        return {"http": e.code, "body": e.read().decode()[:400]}


def start():
    p = subprocess.Popen(
        ["octoprint", "serve", "--basedir", basedir, "--port", str(PORT), "--iknowwhatimdoing"], stdout=log, stderr=log
    )
    for _ in range(180):
        try:
            req("/api/version")
            return p
        except Exception:
            time.sleep(0.5)
    p.kill()
    raise SystemExit("octoprint did not start; see " + log.name)


def connect():
    req("/api/connection", "POST", {"command": "connect", "port": DEV, "baudrate": BAUD})
    for _ in range(80):
        s = req("/api/connection")
        if s.get("current", {}).get("state", "").startswith("Operational"):
            return s
        time.sleep(0.5)
    raise SystemExit("not operational: %s" % req("/api/connection"))


def serial_log():
    import glob

    d = os.path.join(basedir, "logs")
    files = sorted(glob.glob(os.path.join(d, "serial.log.*")), key=os.path.getmtime) + [os.path.join(d, "serial.log")]
    out = ""
    for f in files:
        try:
            out += open(f, errors="replace").read()
        except OSError:
            pass
    return out


def make_gcode():
    L, n = [], [0]

    def mark():
        n[0] += 1
        L.append("M118 S%04d" % n[0])

    def mv(cmd):
        L.append(cmd)
        mark()

    if SCEN.startswith("air"):
        L += ["G90", "M83", "G92 E0", "G28", "G1 Z40 F600", "G1 X40 Y40 F3000"]
        mark()
        y, d = 40, 1
        while y <= 180:
            xs = list(range(40, 181, 20))
            xs = xs if d > 0 else xs[::-1]
            for x in xs:
                mv("G1 X%d Y%d F3000" % (x, y))
            y += 5
            d = -d
        L += ["G1 Z60 F600", "G1 X5 Y170 F3000", "M84", "M118 SDONE"]
        return "\n".join(L) + "\n"
    x0 = 2 + 8 * SLOT
    cx, cy, half = 100 + 35 * SLOT, 100, 12.5
    L += [
        "M201 X500.00 Y500.00 Z100.00 E5000.00",
        "M203 X500.00 Y500.00 Z20.00 E50.00",
        "M204 P500.00 R1000.00 T500.00",
        "M205 X8.00 Y8.00 Z0.40 E5.00",
        "M220 S100",
        "M221 S100",
        "G90",
        "M83",
        "M104 S%d" % HOT,
        "M140 S%d" % BED,
        "M190 S%d" % BED,
        "M109 S%d" % HOT,
        "G28",
        "M420 S1 Z2",
        "G1 Z2 F240",
        "G1 X%g Y10 F3000" % x0,
        "G1 Z0.28 F240",
        "G92 E0",
        "G1 Y190 E15 F1500",
        "G1 X%g F5000" % (x0 + 0.3),
        "G92 E0",
        "G1 Y10 E15 F1200",
        "G92 E0",
    ]
    mark()
    z = 0.28
    for k in range(LAYERS):
        if k == 1:
            L.append("M106 S255")
        if k:
            z = round(z + 0.2, 3)
        L += ["G1 E-0.8 F1800", "G1 Z%.3f F600" % z, "G1 X%.3f Y%.3f F6000" % (cx - half, cy - half), "G1 E0.8 F1800"]
        mark()
        w = 0.0512 if k == 0 else 0.0366
        f = 600 if k == 0 else 900
        pts = []
        for i in (1, 2, 3):
            pts.append((cx - half + i * 2 * half / 3, cy - half))
        for i in (1, 2, 3):
            pts.append((cx + half, cy - half + i * 2 * half / 3))
        for i in (1, 2, 3):
            pts.append((cx + half - i * 2 * half / 3, cy + half))
        for i in (1, 2, 3):
            pts.append((cx - half, cy + half - i * 2 * half / 3))
        px, py = cx - half, cy - half
        for x, y in pts:
            e = ((x - px) ** 2 + (y - py) ** 2) ** 0.5 * w
            mv("G1 X%.3f Y%.3f E%.4f F%d" % (x, y, e, f))
            px, py = x, y
    L += [
        "G1 E-0.8 F1800",
        "G1 Z%.3f F600" % (z + 2),
        "G1 X5 Y170 F6000",
        "G1 Z%.3f F600" % (z + 70),
        "M140 S0",
        "M104 S0",
        "M107",
        "M84",
        "M118 SDONE",
    ]
    return "\n".join(L) + "\n"


def cool_down():
    """Whatever happened: heaters and fan off."""
    try:
        req("/api/printer/command", "POST", {"commands": ["M104 S0", "M140 S0", "M107"]})
        time.sleep(1.5)
    except Exception:
        pass


p = None
ok = False
try:
    p = start()
    time.sleep(3)
    connect()
    gcode = make_gcode()
    open(os.path.join(work, "job.gcode"), "w").write(gcode)
    nlines = sum(1 for l in gcode.splitlines() if l.strip())
    nmarks = len(re.findall(r"M118 S\d{4}", gcode))
    print("job: %d lines, %d markers, est. file %d bytes" % (nlines, nmarks, len(gcode)), flush=True)
    req("/api/files/local", "POST", files=gcode.encode())
    print("start:", req("/api/files/local/t.gcode", "POST", {"command": "select", "print": True}), flush=True)
    t0 = time.time()
    last = -1
    while True:
        j = req("/api/job")
        c = (j.get("progress") or {}).get("completion")
        st = j.get("state", "")
        if c is not None and int(c) // 10 != last:
            last = int(c) // 10
            print("  %s %.0f%%  hotend/bed target seen in log" % (st, c), flush=True)
        if c is not None and c / 100.0 >= KILL:
            break
        if time.time() - t0 > 1500 or st.startswith(("Offline", "Error")):
            raise SystemExit("job did not reach %.0f%%: %s" % (KILL * 100, j))
        time.sleep(0.3)
    marks_before = len(re.findall(r">>> N\d+ M118 S\d{4}", serial_log()))
    print("KILL at %.1f%% with %d markers sent (%d in the printer's queue at most)" % (c, marks_before, 16), flush=True)
    p.send_signal(signal.SIGKILL)
    p.wait()
    print("host down for %.0f s" % GAP, flush=True)
    time.sleep(GAP)
    p = start()
    pst = {}
    if PROBE:
        for _ in range(40):
            pst = req("/api/plugin/crashresume")
            pr = pst.get("probe") or {}
            if str(pr.get("state", "")).startswith(("done", "skipped", "failed")):
                break
            time.sleep(0.5)
        print("probe after restart:", json.dumps(pst.get("probe")), flush=True)
    else:
        time.sleep(4)
    connect()
    print("resume:", req("/api/plugin/crashresume", "POST", {"command": "resume"}), flush=True)
    plan = None
    for _ in range(80):
        st = req("/api/plugin/crashresume")
        if st.get("awaiting_confirmation"):
            plan = st["awaiting_confirmation"]
            break
        if st.get("last_result") and not st["last_result"].get("ok", True):
            break
        time.sleep(0.5)
    if plan:
        print(
            "plan:",
            json.dumps({k: plan.get(k) for k in ("method", "lineno", "percent", "observed", "warnings", "reheat")}),
            flush=True,
        )
        if plan.get("preamble"):
            print("preamble:", " | ".join(plan["preamble"]), flush=True)
        body = {"command": "confirm", "token": plan["token"]}
        if plan.get("warnings"):
            refused = req("/api/plugin/crashresume", "POST", body)
            print("confirm without acknowledge ->", refused.get("http"), flush=True)
            body["acknowledge"] = True
        print("confirm:", req("/api/plugin/crashresume", "POST", body), flush=True)
        end = time.time() + 1500
        while time.time() < end and "<<< SDONE" not in serial_log():
            time.sleep(2)
    else:
        print("NO PLAN:", st.get("last_result"), flush=True)
    time.sleep(3)
    sl = serial_log()
    echoed = [int(m) for m in re.findall(r"<<< S(\d{4})", sl)]
    done = "<<< SDONE" in sl
    gaps = sorted(set(range(1, nmarks + 1)) - set(echoed))
    dups = len(echoed) - len(set(echoed))
    consec = all(b - a == 1 for a, b in zip(echoed, echoed[1:]))
    print(
        "printer echoed %d of %d markers, finished: %s, missing %d %s, repeated %d, strictly consecutive: %s"
        % (len(set(echoed)), nmarks, done, len(gaps), gaps[:10], dups, consec)
    )
    print("crashresume log:")
    print(
        subprocess.run(
            ["grep", "-i", "crashresume.*\\(probe\\|resume result\\|WARNING\\|ERROR\\)", log.name],
            capture_output=True,
            text=True,
        ).stdout[-3000:]
    )
    ok = bool(plan) and done and not gaps and dups == 0 and consec
    if PROBE:
        ok = ok and plan.get("method") == "probe"
    if SCEN == "assisted":
        ok = ok and bool(plan.get("reheat")) and bool(plan.get("preamble")) and len(plan.get("warnings", [])) >= 1
    if SCEN == "hot_pos" and not plan:
        print("(position-only refused the resume: safe, but the job is lost)")
    print("RESULT:", "PASS" if ok else "FAIL")
finally:
    if p and p.poll() is None:
        cool_down()
        p.send_signal(signal.SIGTERM)
        try:
            p.wait(15)
        except Exception:
            p.kill()
    if not os.environ.get("KEEP"):
        shutil.rmtree(work, ignore_errors=True)
