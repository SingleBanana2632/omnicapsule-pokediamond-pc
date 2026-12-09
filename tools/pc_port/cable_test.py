#!/usr/bin/env python3
"""Two games linked by the launcher's network cable, on one PC (no launcher
needed): a local relay plays the launcher's part (launcher/docs/cable.md),
both games run hidden and muted, each from its own save, and go where the
radio is used (default: the Union Room counter of a Pokemon Center 2F).

    python tools/pc_port/cable_test.py --save-a A.bin --save-b B.bin --out DIR
        [--exe-a EXE] [--exe-b EXE] [--rom-a ROM] [--rom-b ROM] [--frames N]
        [--keys-a KEYS] [--keys-b KEYS] [--no-cable-b]

The relay answers each game's connection with "POKEPC-CABLE PRET <name>" once
both are connected, then copies the bytes both ways. Every connection the
games open is paired with the other game's next one (a game that switches its
radio off and on again reconnects). Logs: DIR/a/log.txt, DIR/b/log.txt,
DIR/relay.txt (bytes and packets each way); screenshots in DIR/a, DIR/b.
"""
import argparse
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "pc_port"))
import story_run  # noqa: E402

TITLE_KEYS = story_run.TITLE_KEYS
WARP_AT = story_run.WARP_AT


class Relay:
    def __init__(self, log):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.log = log
        self.lock = threading.Lock()
        self.waiting = None
        self.count = {"a->b": 0, "b->a": 0}
        threading.Thread(target=self.accept_loop, daemon=True).start()

    def note(self, msg):
        with self.lock:
            self.log.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
            self.log.flush()

    def accept_loop(self):
        while True:
            try:
                c, addr = self.sock.accept()
            except OSError:
                return
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.note(f"connection from port {addr[1]}")
            with self.lock:
                if self.waiting is not None and not self.alive(self.waiting):
                    self.note("dropped a waiting connection the game had closed")
                    self.waiting = None
                other, self.waiting = self.waiting, (None if self.waiting else c)
            if other is not None:
                other.sendall(b"POKEPC-CABLE PRET Ami-B\n")
                c.sendall(b"POKEPC-CABLE PRET Ami-A\n")
                self.note("paired: PRET sent to both")
                threading.Thread(target=self.pipe, args=(other, c, "a->b"), daemon=True).start()
                threading.Thread(target=self.pipe, args=(c, other, "b->a"), daemon=True).start()

    @staticmethod
    def alive(c):
        """False if the game already closed this connection."""
        import select
        r, _, _ = select.select([c], [], [], 0)
        if not r:
            return True
        try:
            return c.recv(1, socket.MSG_PEEK) != b""
        except OSError:
            return False

    def pipe(self, src, dst, name):
        while True:
            try:
                d = src.recv(65536)
            except OSError:
                d = b""
            if not d:
                self.note(f"{name}: closed after {self.count[name]} bytes")
                try:
                    dst.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            self.count[name] += len(d)
            try:
                dst.sendall(d)
            except OSError:
                return


def start_game(exe, workdir, save, rom, env_extra, frames, dumps, port):
    workdir.mkdir(parents=True, exist_ok=True)
    for f in workdir.glob("frame_*.png"):
        f.unlink()
    shutil.copyfile(save, workdir / "save.bin")
    env = dict(os.environ)
    env.update({"PDP_TURBO": "0", "PDP_MUTE": "1", "PDP_HIDDEN": "1", "PDP_EXIT_AFTER": str(frames),
                "PDP_DUMP_FRAMES": ",".join(str(d) for d in dumps), "PDP_AUDIO_DUMP": ""})
    if port:
        env["POKEPC_CABLE"] = f"127.0.0.1:{port}"
    if rom:
        env["PDP_ROM"] = rom
    env.update(env_extra)
    log = open(workdir / "log.txt", "w", encoding="utf-8", errors="replace")
    return subprocess.Popen([str(pathlib.Path(exe).resolve()), "--save", str(workdir / "save.bin")],
                            cwd=workdir, env=env, stdout=log, stderr=subprocess.STDOUT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--save-a", required=True)
    ap.add_argument("--save-b", required=True)
    ap.add_argument("--exe-a", default=story_run.default_exe())
    ap.add_argument("--exe-b", default=story_run.default_exe())
    ap.add_argument("--rom-a")
    ap.add_argument("--rom-b")
    ap.add_argument("--out", required=True)
    ap.add_argument("--frames", type=int, default=6000)
    ap.add_argument("--warp", default="7:7:5", help="MAP:X:Z where both go (default: Jubilife Pokemon Center 2F, Union Room counter)")
    ap.add_argument("--keys-a", default="", help="extra PDP_TEST_KEYS for game A")
    ap.add_argument("--keys-b", default="", help="extra PDP_TEST_KEYS for game B")
    ap.add_argument("--mash", default="20", help="PDP_TEST_MASH period (A while the field is busy)")
    ap.add_argument("--env-a", default="", help="more variables for game A: NAME=VALUE;NAME=VALUE")
    ap.add_argument("--env-b", default="", help="more variables for game B")
    ap.add_argument("--no-cable-b", action="store_true", help="game B without the cable (control run)")
    a = ap.parse_args()

    out = pathlib.Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    # A freshly built exe can be held back for a while by the antivirus on
    # its first start: start each one once, alone, so that both games then
    # start together.
    for exe in {a.exe_a, a.exe_b}:
        env = dict(os.environ, PDP_EXIT_AFTER="2", PDP_MUTE="1", PDP_HIDDEN="1")
        env.pop("POKEPC_CABLE", None)
        subprocess.run([str(pathlib.Path(exe).resolve()), "--save", str(out / "warmup.bin")], cwd=out, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
    relay = Relay(open(out / "relay.txt", "w", encoding="utf-8"))
    dumps = list(range(WARP_AT + 600, a.frames, 600)) + [a.frames - 10]
    procs = []
    for name, exe, save, rom, keys, cable, more in (
            ("a", a.exe_a, a.save_a, a.rom_a, a.keys_a, True, a.env_a),
            ("b", a.exe_b, a.save_b, a.rom_b, a.keys_b, not a.no_cable_b, a.env_b)):
        env = {"PDP_TEST_KEYS": TITLE_KEYS + ("," + keys if keys else ""),
               "PDP_TEST_WARP": f"{a.warp}:{WARP_AT}",
               "PDP_TEST_TALK": str(WARP_AT + 100),
               "PDP_TEST_MASH": f"{a.mash}:{WARP_AT}",
               "PDP_TEST_POS": "600", "PDP_TEST_MAP": os.environ.get("CABLE_TEST_MAP", "")}
        for kv in filter(None, more.split(";")):
            k, _, v = kv.partition("=")
            env[k] = v
        procs.append(start_game(exe, out / name, save, rom, env, a.frames, dumps, relay.port if cable else 0))
    rcs = [p.wait(timeout=3600) for p in procs]
    print(f"relay port {relay.port}, bytes a->b {relay.count['a->b']}, b->a {relay.count['b->a']}, exit codes {rcs}")
    for name in ("a", "b"):
        log = (out / name / "log.txt").read_text(encoding="utf-8", errors="replace")
        lines = [l for l in log.splitlines() if "cable:" in l or "wm:" in l or "crash" in l]
        print(f"--- {name}:")
        for l in lines[:40]:
            print("  " + l)
    return 0


if __name__ == "__main__":
    sys.exit(main())
