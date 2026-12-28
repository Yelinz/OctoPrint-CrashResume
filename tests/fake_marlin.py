"""External fake Marlin on a pty. Survives OctoPrint restarts (that is the point).

Models what matters for crash-resume: N<line>*chk sequencing with Resend, `ok N<n> P B`,
a 16-deep command ring that drains at `rate` lines/s after the host disappears, M110/M114/M105/M84 S.
"""
import os, pty, threading, time, queue, tty, termios, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import re


class FakeMarlin:
    def __init__(self, link, rate=300.0, depth=16, idle_timeout=None):
        self.master, slave = pty.openpty()
        tty.setraw(slave)
        self.slave_name = os.ttyname(slave)
        self.link = link
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(self.slave_name, link)
        self._slave = slave
        self.rate, self.depth = rate, depth
        self.q = queue.Queue()
        self.slots = threading.Semaphore(depth)
        self.pos = dict(X=0.0, Y=0.0, Z=0.0, E=0.0)
        self.rel_xyz = False
        self.rel_e = False
        self.hot = 0.0
        self.bed = 0.0
        self.last_n = 0
        self.executed = []          # every non-host-injected command, in execution order
        self.stepper_timeout = 120
        self.alive = True
        self.idle_timeout = idle_timeout      # models HOTEND_IDLE_TIMEOUT: heaters off after this long without motion
        self.last_motion = time.time()
        self.heaters_timed_out = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._exec, daemon=True).start()
        threading.Thread(target=self._idle_watch, daemon=True).start()

    def _idle_watch(self):
        while self.alive:
            time.sleep(0.1)
            with self.lock:
                if self.idle_timeout and (self.hot or self.bed) and time.time() - self.last_motion > self.idle_timeout:
                    self.hot = self.bed = 0.0
                    self.heaters_timed_out += 1

    def _send(self, s):
        try:
            os.write(self.master, (s + "\n").encode())
        except OSError:
            pass

    def _reader(self):
        buf = b""
        while self.alive:
            try:
                data = os.read(self.master, 4096)
            except OSError:
                time.sleep(0.05); continue
            buf += data
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self._line(raw.decode("utf-8", "replace").strip())

    def _line(self, line):
        if not line:
            return
        n = None
        if line.startswith("N"):
            head, _, chk = line.partition("*")
            sp = head.split(" ", 1)
            n = int(sp[0][1:]); body = sp[1] if len(sp) > 1 else ""
            if chk:
                c = 0
                for ch in head: c ^= ord(ch)
                if c != int(chk):
                    self._send("Error:checksum mismatch, Last Line: %d" % self.last_n)
                    self._send("Resend: %d" % (self.last_n + 1)); self._send("ok"); return
            if not body.startswith("M110") and n != self.last_n + 1:
                self._send("Error:Line Number is not Last Line Number+1, Last Line: %d" % self.last_n)
                self._send("Resend: %d" % (self.last_n + 1)); self._send("ok"); return
            self.last_n = n
        else:
            body = line
        body = body.split(";", 1)[0].strip()
        self.slots.acquire()          # ring full -> stop reading (host stalls, like Marlin)
        self.q.put((n, body))
        # ack once queued
        self._send("ok N%d P%d B%d" % (n if n is not None else self.last_n, 15, 3) if n is not None else "ok")

    def _exec(self):
        while self.alive:
            n, body = self.q.get()
            time.sleep(1.0 / self.rate)
            self._run(body)
            self.slots.release()

    def _run(self, body):
        word = body.split(" ", 1)[0].upper()
        with self.lock:
            if word == "M114":
                x, y, z, e = (self.pos[k] for k in "XYZE")
                self._send("X:%.2f Y:%.2f Z:%.2f E:%.2f Count X:0 Y:0 Z:0" % (x, y, z, e))
            elif word == "M105":
                self._send("T:%.1f /%.1f B:%.1f /%.1f @:0 B@:0" % (self.hot, self.hot, self.bed, self.bed))
            elif word == "M115":
                self._send("FIRMWARE_NAME:Marlin 2.1.4 (fake) PROTOCOL_VERSION:1.0")
            elif word in ("M84", "M18") and "S" in body:
                self.stepper_timeout = int(body.split("S")[1]) if "S" in body else self.stepper_timeout
            elif word in ("M110", "M21", "M20", "M27", "M400", "M155"):
                pass
            else:
                self._physics(body)
                self.executed.append(body)

    def _physics(self, body):
        """Deliberately independent of core.Sim: simple token scan."""
        toks = body.upper().split()
        if not toks:
            return
        w = toks[0]
        val = {t[0]: float(t[1:]) for t in toks[1:] if len(t) > 1 and t[0] in "XYZEFS"}
        if w in ("G0", "G1", "G2", "G3"):
            self.last_motion = time.time()
            for ax in "XYZ":
                if ax in val:
                    self.pos[ax] = self.pos[ax] + val[ax] if self.rel_xyz else val[ax]
            if "E" in val:
                self.pos["E"] = self.pos["E"] + val["E"] if self.rel_e else val["E"]
        elif w == "G90":
            self.rel_xyz = self.rel_e = False
        elif w == "G91":
            self.rel_xyz = self.rel_e = True
        elif w == "M82":
            self.rel_e = False
        elif w == "M83":
            self.rel_e = True
        elif w == "G92":
            for ax in "XYZE":
                if ax in val:
                    self.pos[ax] = val[ax]
        elif w in ("M104", "M109") and "S" in val:
            self.hot = val["S"]
        elif w in ("M140", "M190") and "S" in val:
            self.bed = val["S"]
