"""Crash-resume on the REAL printer with a job that cannot move or heat anything.

Runs a throwaway OctoPrint instance (own basedir and port, your real OctoPrint's config is untouched) against the
real serial port, prints a file of `M118 MSGnnnn` + `G4 P50` pairs, kills OctoPrint with SIGKILL mid-job,
restarts it, lets the plugin's startup probe ask the firmware for its last accepted line, resumes through the
plugin and then checks the printer's own M118 echoes (serial log) for gaps and repeats.

Run inside the container that owns the serial port (stdlib only; the container's python has OctoPrint):
    docker exec -i octoprint python3 - < tests/real_printer.py
Env: PORT_DEV (default /dev/ttyUSB0), BAUD (250000), RUN (seconds before the kill, 20), GAP (seconds standing
still, 3), PAIRS (job size, 1500), KEEP=1 keeps the temp dir.
Nothing is sent that moves an axis or heats anything: M118, G4, M110, M105, M114, M84 S<n> (the plugin's stepper
timeout), the plugin's out-of-sequence probe line, and OctoPrint's own handshake."""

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
RUN = float(os.environ.get("RUN", 20))
GAP = float(os.environ.get("GAP", 3))
PAIRS = int(os.environ.get("PAIRS", 1500))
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
  crashresume: {probe_on_startup: true}
"""
    % KEY
)
log = open(os.path.join(work, "octo.log"), "ab")
print("work dir:", work)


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
        with urllib.request.urlopen(r, timeout=15) as f:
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
    """OctoPrint rotates serial.log on every start: read the rotated files (oldest first), then the current one."""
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


p = None
try:
    p = start()
    time.sleep(3)
    print(
        "plugin status after first start:",
        {k: v for k, v in req("/api/plugin/crashresume").items() if k in ("probe", "pending", "status", "state")},
    )
    print("connected:", connect()["current"]["state"])
    req("/api/printer/command", "POST", {"command": "M114"})
    time.sleep(2)
    pos = re.findall(r"<<< X:(-?[\d.]+) Y:(-?[\d.]+) Z:(-?[\d.]+) E:(-?[\d.]+)", serial_log())
    if not pos:
        raise SystemExit("could not read the printer position from the serial log")
    x, y, z, e = pos[-1]
    print("printer is at X%s Y%s Z%s E%s (job starts there, no motion)" % (x, y, z, e))
    gcode = (
        "G90\nM82\nG1 F600 X%s Y%s Z%s\nG92 E%s\n" % (x, y, z, e)
        + "\n".join("M118 MSG%04d\nG4 P50" % i for i in range(PAIRS))
        + "\nM118 MSGDONE\n"
    )
    req("/api/files/local", "POST", files=gcode.encode())
    print("select/print:", req("/api/files/local/t.gcode", "POST", {"command": "select", "print": True}))
    time.sleep(RUN)
    sent_before = len(re.findall(r">>> N\d+ M118 MSG(\d{4})", serial_log()))
    print("M118 lines sent before kill:", sent_before)
    p.send_signal(signal.SIGKILL)
    p.wait()
    time.sleep(GAP)
    p = start()
    pst = {}
    for _ in range(40):
        pst = req("/api/plugin/crashresume")
        pr = pst.get("probe") or {}
        if str(pr.get("state", "")).startswith(("done", "skipped", "failed")):
            break
        time.sleep(0.5)
    print("probe after restart:", json.dumps(pst.get("probe")))
    connect()
    print("resume:", req("/api/plugin/crashresume", "POST", {"command": "resume"}))
    plan = None
    for _ in range(60):
        st = req("/api/plugin/crashresume")
        if st.get("awaiting_confirmation"):
            plan = st["awaiting_confirmation"]
            break
        if st.get("last_result") and not st["last_result"].get("ok", True):
            break
        time.sleep(0.5)
    print(
        "plan:",
        json.dumps(
            {
                k: plan[k]
                for k in ("method", "lineno", "percent", "observed", "temps", "warnings", "reheat")
                if plan and k in plan
            }
        )
        if plan
        else st.get("last_result"),
    )
    if plan:
        print("confirm:", req("/api/plugin/crashresume", "POST", {"command": "confirm", "token": plan["token"]}))
        for _ in range(240):
            if "MSGDONE" in serial_log():
                break
            time.sleep(1)
    time.sleep(2)
    sl = serial_log()
    sent = [int(m) for m in re.findall(r">>> N\d+ M118 MSG(\d{4})", sl)]
    echoed = [int(m) for m in re.findall(r"<<< MSG(\d{4})", sl)]
    done = "<<< MSGDONE" in sl
    exp = list(range(PAIRS))
    gaps = sorted(set(exp) - set(echoed))
    dups = len(echoed) - len(set(echoed))
    in_order = all(b - a == 1 for a, b in zip(echoed, echoed[1:]))
    print(
        "printer echoed %d of %d lines, finished: %s, missing %d %s, repeated %d, strictly consecutive: %s"
        % (len(set(echoed)), PAIRS, done, len(gaps), gaps[:10], dups, in_order)
    )
    print("sent by host (across both runs): %d" % len(sent))
    print("crashresume log lines:")
    print(subprocess.run(["grep", "-i", "crashresume", log.name], capture_output=True, text=True).stdout[-2500:])
    ok = bool(plan) and plan.get("method") == "probe" and done and not gaps and dups == 0 and in_order
    print("RESULT:", "PASS" if ok else "FAIL")
finally:
    if p and p.poll() is None:
        p.send_signal(signal.SIGTERM)
        try:
            p.wait(15)
        except Exception:
            p.kill()
    if not os.environ.get("KEEP"):
        shutil.rmtree(work, ignore_errors=True)
