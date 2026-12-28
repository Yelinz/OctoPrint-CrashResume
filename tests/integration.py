"""Real OctoPrint 2.0.3 + fake Marlin: kill OctoPrint mid-print, restart, resume, verify no skipped/duplicated line.
Run: <octovenv>/bin/python tests/integration.py <gcode> """
import os, sys, time, json, signal, subprocess, shutil, tempfile, urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(__file__))
from fake_marlin import FakeMarlin
KEY = "TESTKEY0123456789TESTKEY0123456789"; PORT = 5057; BASE = f"http://127.0.0.1:{PORT}"
VENV = os.path.dirname(sys.executable)
gcode = sys.argv[1]
work = tempfile.mkdtemp(prefix="crtest-")
basedir = os.path.join(work, "op"); os.makedirs(basedir)
open(os.path.join(basedir, "config.yaml"), "w").write(f"""
api: {{key: {KEY}}}
server: {{firstRun: false, onlineCheck: {{enabled: false}}, connectivityCheck: {{enabled: false}}, pluginBlacklist: {{enabled: false}}, seenWizards: {{}}}}
plugins:
  _disabled: [softwareupdate, announcements, tracking, errortracking, backup, pluginmanager, virtual_printer]
  serial_connector: {{additionalPorts: ['{work}/ttyFAKE']}}
  crashresume: {{probe_on_startup: {'true' if os.environ.get('PROBE') else 'false'}, assisted_resume: {'true' if os.environ.get('ASSIST') else 'false'}, stepper_timeout_s: {8 if os.environ.get('ASSIST') else 600}, gap_margin_s: {2 if os.environ.get('ASSIST') else 60}}}
""")
log = open(os.path.join(work, "octo.log"), "ab")

def req(path, method="GET", data=None, files=None):
    h = {"X-Api-Key": KEY}; body = None
    if files:
        b = "----x"; h["Content-Type"] = "multipart/form-data; boundary=" + b
        body = (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="t.gcode"\r\nContent-Type: application/octet-stream\r\n\r\n').encode() + files + f"\r\n--{b}--\r\n".encode()
    elif data is not None:
        h["Content-Type"] = "application/json"; body = json.dumps(data).encode()
    r = urllib.request.Request(BASE + path, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as f:
            t = f.read(); return json.loads(t) if t else {}
    except urllib.error.HTTPError as e:
        return {"http": e.code, "body": e.read().decode()[:300]}

def start():
    p = subprocess.Popen([os.path.join(VENV, "octoprint"), "serve", "--basedir", basedir, "--port", str(PORT), "--iknowwhatimdoing"], stdout=log, stderr=log)
    for _ in range(120):
        try:
            req("/api/version"); return p
        except Exception: time.sleep(0.5)
    raise SystemExit("octoprint did not start; see " + log.name)

def connect():
    req("/api/connection", "POST", {"command": "connect", "port": f"{work}/ttyFAKE", "baudrate": 115200})
    for _ in range(60):
        s = req("/api/connection")
        if s.get("current", {}).get("state", "").startswith("Operational"): return
        time.sleep(0.5)
    raise SystemExit("not operational: %s" % req("/api/connection"))

printer = FakeMarlin(os.path.join(work, "ttyFAKE"), rate=float(os.environ.get("RATE", 200)), idle_timeout=2.0 if os.environ.get("ASSIST") else None)
file_cmds = [l.split(";")[0].strip() for l in open(gcode, errors="replace") if l.split(";")[0].strip()]
p = start(); connect()
req("/api/files/local", "POST", files=open(gcode, "rb").read())
print("select/print:", req("/api/files/local/t.gcode", "POST", {"command": "select", "print": True}))
time.sleep(float(os.environ.get("RUN", 6)))
n_before = len(printer.executed)
print("executed before kill:", n_before, "stepper_timeout:", printer.stepper_timeout)
p.send_signal(signal.SIGKILL); p.wait()
time.sleep(float(os.environ.get("GAP", 3)))     # printer drains its ring, then stands still
n_idle = len(printer.executed)
print("executed after drain:", n_idle, "(ring drained %d)" % (n_idle - n_before))
p = start()          # restarted but NOT connected yet: the startup probe needs the port free
time.sleep(float(os.environ.get("PROBE_WAIT", 4)))
st = req("/api/plugin/crashresume"); print("plugin status:", st)
connect()
print("resume:", req("/api/plugin/crashresume", "POST", {"command": "resume"}))
plan = None
for _ in range(60):
    st = req("/api/plugin/crashresume")
    if st.get("awaiting_confirmation"): plan = st["awaiting_confirmation"]; break
    if st.get("last_result") and not st["last_result"].get("ok", True): break
    time.sleep(0.5)
print("plan:", plan or st.get("last_result"))
assert len(printer.executed) <= n_idle + printer.depth + 2, "plugin must not start the print before confirm (only the ring may still drain)"
if os.environ.get("PROBE"): assert plan and plan["method"] == "probe", "probe variant did not use the probe: %s" % (plan,)
preamble = []
if os.environ.get("ASSIST"):
    # heaters were switched off by the printer's idle timeout and the standstill was longer than the steppers' timeout
    assert printer.heaters_timed_out >= 1 and printer.hot == 0 and printer.bed == 0, "fake did not cool down"
    assert plan and plan.get("reheat") and len(plan.get("warnings", [])) >= 2 and plan.get("preamble"), "no assisted plan: %s" % (plan or st.get("last_result"),)
    preamble = plan["preamble"]
    refused = req("/api/plugin/crashresume", "POST", {"command": "confirm", "token": plan["token"]})
    assert refused.get("http") == 400, "confirm without acknowledge must be refused: %s" % refused
    assert len(printer.executed) <= n_idle + printer.depth + 2, "nothing may start before the acknowledgement"
    print("confirm:", req("/api/plugin/crashresume", "POST", {"command": "confirm", "token": plan["token"], "acknowledge": True}))
elif plan: print("confirm:", req("/api/plugin/crashresume", "POST", {"command": "confirm", "token": plan["token"]}))
time.sleep(14 if os.environ.get("ASSIST") else 8)
ex = list(printer.executed)
if preamble:     # the preamble must appear as one contiguous block, before the resumed stream; then verify the file lines alone
    k = next((i for i in range(n_idle, len(ex) - len(preamble) + 1) if ex[i:i + len(preamble)] == preamble), None)
    assert k is not None, "preamble was not executed as one block after the crash"
    assert printer.hot > 0 and printer.bed > 0, "heaters were not reheated: %s/%s" % (printer.hot, printer.bed)
    print("preamble executed at position %d of %d (%d lines), heaters now %.0f/%.0f" % (k, len(ex), len(preamble), printer.hot, printer.bed))
    del ex[k:k + len(preamble)]
# verify: every executed command so far is a prefix of file_cmds with at most a replayed overlap, never a skip
i = 0; skips = 0; dup = 0
for c in ex:
    if i < len(file_cmds) and c == file_cmds[i]: i += 1
    else:
        # allow replay: search back a few lines
        for back in range(1, 40):
            if i - back >= 0 and c == file_cmds[i - back]:
                dup += 1; i = i - back + 1; break
        else:
            skips += 1
print(f"executed {len(ex)}, reached file cmd {i}/{len(file_cmds)}, replayed-overlap events {dup}, MISMATCH {skips}")
print("log tail:"); print(subprocess.run(["grep", "-i", "crashresume\\|resume result\\|Interrupted", log.name], capture_output=True, text=True).stdout[-1500:])
p.send_signal(signal.SIGTERM)
try: p.wait(10)
except Exception: p.kill()
import glob
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from octoprint_crashresume import core
jf = sorted(glob.glob(os.path.join(basedir, "data", "crashresume", "journals", "*.jsonl")))
chain_ok = False
if len(jf) >= 2:
    old, new = core.read_journal(jf[0]), core.read_journal(jf[-1])
    chain_ok = bool(old["end"]) and old["end"].get("why") == "resumed" and (new["link"] or {}).get("prev") == os.path.basename(jf[0])
    print("journal chain:", os.path.basename(jf[0]), "->", os.path.basename(jf[-1]), "old end:", old["end"], "new link:", new["link"])
print("journals:", len(jf), "chain ok:", chain_ok)
print("RESULT:", "PASS" if skips == 0 and dup == 0 and len(ex) > n_idle + 100 and chain_ok else "FAIL")
