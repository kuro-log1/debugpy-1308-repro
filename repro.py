"""Reproduces https://github.com/microsoft/debugpy/issues/1308.

For each probe kind, starts a fresh `python -m debugpy --listen` program, makes
one probe connection to the debug port, and then attaches twice with a minimal
DAP client (initialize, attach, configurationDone, disconnect). A run counts as
"ok" only if both attaches get all their responses.

usage:
  python repro.py [--debugpy-src DIR] [--runs N] [--expect {wedge,ok}]

  --debugpy-src  a debugpy checkout; its src/ directory is put first on
                 PYTHONPATH. Without it, the installed debugpy is used.
  --expect       exit with status 1 unless the result matches: "wedge" means at
                 least one run failed, "ok" means every run succeeded.

Probe kinds:
  none     no probe
  close    connect, close at once (what `nc -z HOST PORT` does)
  reset    connect, close with SO_LINGER 0, so that the close sends RST
  read     connect, read the adapter's first bytes, close
  wait     connect, wait 200 ms, close
"""

import argparse
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

import psutil

HERE = os.path.dirname(os.path.abspath(__file__))
KINDS = ["none", "close", "reset", "read", "wait"]
ATTACH_TIMEOUT = 5.0


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def probe(kind, port):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    if kind == "reset":
        fmt = "HH" if sys.platform == "win32" else "ii"
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(fmt, 1, 0))
    elif kind == "read":
        sock.recv(65536)
    elif kind == "wait":
        time.sleep(0.2)
    sock.close()


class Dap:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.deadline = time.monotonic() + ATTACH_TIMEOUT
        self.buf = b""
        self.seq = 0
        self.responses = {}

    def close(self):
        self.sock.close()

    def send(self, command, arguments=None):
        self.seq += 1
        msg = {"seq": self.seq, "type": "request", "command": command}
        if arguments is not None:
            msg["arguments"] = arguments
        body = json.dumps(msg).encode("utf-8")
        self.sock.sendall(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        return self.seq

    def _fill(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError
        self.buf += chunk

    def read(self):
        while b"\r\n\r\n" not in self.buf:
            self._fill()
        head, _ = self.buf.split(b"\r\n\r\n", 1)
        length = None
        for line in head.split(b"\r\n"):
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value)
        start = len(head) + 4
        while len(self.buf) < start + length:
            self._fill()
        body = self.buf[start : start + length]
        self.buf = self.buf[start + length :]
        return json.loads(body)

    def next_message(self):
        msg = self.read()
        if msg.get("type") == "response":
            self.responses[msg["request_seq"]] = msg
        return msg

    def response(self, seq):
        # Responses can arrive in any order, e.g. "attach" before or after
        # "configurationDone", so keep every one that arrives.
        while seq not in self.responses:
            self.next_message()
        msg = self.responses.pop(seq)
        if not msg["success"]:
            raise RuntimeError(msg.get("message"))
        return msg

    def attach(self):
        self.response(
            self.send(
                "initialize",
                {
                    "clientID": "repro",
                    "adapterID": "debugpy",
                    "pathFormat": "path",
                    "linesStartAt1": True,
                    "columnsStartAt1": True,
                },
            )
        )
        attach = self.send("attach", {"justMyCode": True})
        while self.next_message().get("event") != "initialized":
            pass
        self.response(self.send("configurationDone"))
        self.response(attach)
        self.response(self.send("disconnect", {"terminateDebuggee": False}))


def attach(port):
    try:
        dap = Dap(port)
    except ConnectionRefusedError:
        return "refused"
    try:
        dap.attach()
        return "ok"
    except (TimeoutError, socket.timeout):
        return "timeout"
    except (EOFError, ConnectionError):
        return "eof"
    finally:
        dap.close()


def kill_adapter(port):
    # The adapter is not a child of the program (it double-forks on POSIX), so
    # find it by the port on its command line.
    for proc in psutil.process_iter(["cmdline"]):
        cmdline = proc.info["cmdline"] or []
        if any("adapter" in arg for arg in cmdline) and str(port) in cmdline:
            try:
                proc.kill()
            except psutil.Error:
                pass


def run_once(kind, env):
    port = free_port()
    tmp = tempfile.mkdtemp()
    ready = os.path.join(tmp, "ready")
    program = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "debugpy",
            "--listen",
            "127.0.0.1:%d" % port,
            os.path.join(HERE, "target.py"),
            ready,
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while not os.path.exists(ready):
            if program.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("the program did not start")
            time.sleep(0.05)
        if kind != "none":
            probe(kind, port)
            time.sleep(0.3)
        first = attach(port)
        second = attach(port) if first == "ok" else "-"
        return first, second
    finally:
        program.kill()
        program.wait()
        kill_adapter(port)
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--debugpy-src")
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--expect", choices=["wedge", "ok"])
    args = parser.parse_args()

    env = dict(os.environ)
    if args.debugpy_src:
        src = os.path.join(os.path.abspath(args.debugpy_src), "src")
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in [src, env.get("PYTHONPATH")] if p
        )
    version = subprocess.run(
        [sys.executable, "-c", "import debugpy; print(debugpy.__version__, debugpy.__file__)"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    lines = [
        "debugpy %s" % version,
        "Python %s on %s" % (sys.version.split()[0], sys.platform),
        "",
        "| probe before the attach | ok | failed | outcomes (1st/2nd attach) |",
        "|---|---|---|---|",
    ]
    print("\n".join(lines[:2]), flush=True)
    failed_total = 0
    for kind in KINDS:
        outcomes = [run_once(kind, env) for _ in range(args.runs)]
        ok = sum(o == ("ok", "ok") for o in outcomes)
        failed_total += args.runs - ok
        detail = ", ".join("%s/%s" % o for o in outcomes)
        lines.append("| %s | %d | %d | %s |" % (kind, ok, args.runs - ok, detail))
        print("%-6s ok %d/%d" % (kind, ok, args.runs), flush=True)

    report = "\n".join(lines)
    print()
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(report + "\n")

    if args.expect == "wedge" and failed_total == 0:
        print("\nexpected at least one failed run, but every run succeeded")
        return 1
    if args.expect == "ok" and failed_total:
        print("\nexpected every run to succeed, but %d failed" % failed_total)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
