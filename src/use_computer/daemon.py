"""The daemon: owns the Mutter session and runs every client's ops on one thread.

Why a daemon: a Mutter session dies with the D-Bus connection that created it and
takes ~100 ms to set up, CLI calls are separate processes, and several agents
(MCP servers in different Claude sessions) must not fight over one pointer.

One thread, but not one op at a time. Ops that wait (wait_for, wait, open_app,
batch) are generators: each `yield` hands the thread back to the loop, which then
serves other connections before resuming them. Before this, a 120 s wait_for held
every other client, and on 2026-12-03 a user's login page queued behind one for
the whole wait (measured: 38 s for a GET behind a 40 s wait_for). Ops on one
connection still run in order; only different connections interleave.

Protocol: newline-delimited JSON over a unix socket.
  request  {"op": str, "args": {...}, "client": str}
  response {"ok": true, "result": {...}} | {"ok": false, "error": str, "kind": str}

The socket name includes a hash of DBUS_SESSION_BUS_ADDRESS, so a daemon started
against one GNOME session is never reused by a client of another (tests run a
headless shell on its own bus).
"""

from __future__ import annotations

import fcntl
import hashlib
import inspect
import json
import os
import selectors
import signal
import socket
import sys
import threading
import time
import traceback
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import UseComputerError

SESSION_IDLE = float(os.environ.get("USE_COMPUTER_SESSION_IDLE", "90"))
DAEMON_IDLE = float(os.environ.get("USE_COMPUTER_DAEMON_IDLE", "1800"))


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    d = Path(base) / "use-computer"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def socket_path() -> Path:
    bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    tag = hashlib.sha1(bus.encode()).hexdigest()[:10]
    return runtime_dir() / f"daemon-{tag}.sock"


def log_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    d = Path(base) / "use-computer"
    d.mkdir(parents=True, exist_ok=True)
    return d / "daemon.log"


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def serve(ctl: Any = None) -> int:
    """Serve until shutdown or idle. `ctl` is for tests; normally the real Controller."""
    if ctl is None:
        from .controller import Controller  # heavy gi imports only in the daemon
        ctl = Controller()

    path = socket_path()
    lock = open(str(path) + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another daemon already serves this session")
        return 0
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    os.chmod(path, 0o600)
    listener.listen(16)
    listener.setblocking(False)

    sel = selectors.DefaultSelector()
    sel.register(listener, selectors.EVENT_READ, None)
    buffers: dict[socket.socket, bytearray] = {}
    last_request = time.monotonic()
    running = True

    def stop(*_: object) -> None:
        nonlocal running
        running = False

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
    log(f"listening on {path}")

    # conn -> the op it is in the middle of. While a connection has one, its further
    # lines stay buffered so its own ops keep their order.
    active: dict[socket.socket, Pending] = {}

    def drain(conn: socket.socket) -> None:
        nonlocal running, last_request
        buf = buffers.get(conn)
        while buf is not None and conn not in active and (nl := buf.find(b"\n")) != -1:
            line = bytes(buf[:nl])
            del buf[: nl + 1]
            last_request = time.monotonic()
            reply = begin(ctl, line)
            if isinstance(reply, Pending):
                active[conn] = reply
                continue
            if reply.get("result", {}).get("_shutdown"):
                running = False
            send(conn, reply)

    def drop(conn: socket.socket) -> None:
        sel.unregister(conn)
        buffers.pop(conn, None)
        pending = active.pop(conn, None)
        if pending is not None:
            pending.gen.close()
        conn.close()

    try:
        while running:
            for key, _ in sel.select(timeout=0 if active else 0.02):
                if key.data is None:
                    try:
                        conn, _addr = listener.accept()
                    except BlockingIOError:
                        continue
                    conn.setblocking(False)
                    buffers[conn] = bytearray()
                    sel.register(conn, selectors.EVENT_READ, "client")
                    continue
                conn = key.fileobj  # type: ignore[assignment]
                try:
                    chunk = conn.recv(1 << 20)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    drop(conn)
                    continue
                buffers[conn].extend(chunk)
                drain(conn)
            for conn, pending in list(active.items()):
                reply = advance(pending)
                if reply is None:
                    continue
                del active[conn]
                last_request = time.monotonic()
                send(conn, reply)
                drain(conn)
            try:
                ctl.idle_tick(SESSION_IDLE)
            except Exception:
                log("idle tick failed:\n" + traceback.format_exc())
            if time.monotonic() - last_request > DAEMON_IDLE and ctl.session is None:
                log("idle, exiting")
                break
    finally:
        if ctl.session is not None:
            ctl.session.stop()
        path.unlink(missing_ok=True)
        listener.close()
        _reap_desktop()
    return 0


def _reap_desktop() -> None:
    """Stop the virtual desktop this daemon was started for, if any.

    The daemon inherits USE_COMPUTER_DESKTOP from whichever client spawned it, so
    a virtual desktop's lifetime is tied to the daemon that drives it: when the
    daemon idles out, the shell goes too instead of holding ~300 MB forever.

    Except when its keyring is unlocked: that took the user typing their password,
    and reaping would silently re-lock it and kill every logged-in app. Such a
    desktop outlives the daemon (the next client's daemon reattaches to it) and
    ends only on an explicit `vd stop`.
    """
    name = os.environ.get("USE_COMPUTER_DESKTOP", "")
    try:
        from .vd import REAL_NAMES, load, stop
        if name and name.casefold() not in REAL_NAMES:
            d = load(name)
            if d is not None and d.alive:
                from .keyring import status
                if status(d).get("locked") is False:
                    log(f"keeping virtual desktop {name!r}: its keyring is unlocked")
                    return
            log(f"reaping virtual desktop {name!r}")
            stop(name, quiet=True)
    except Exception:
        log("could not reap the virtual desktop:\n" + traceback.format_exc())


@dataclass
class Pending:
    """An op that yielded: resumed by `advance` on later loop turns."""
    op: str
    gen: Generator[None, None, dict[str, Any]]
    started: float


def _error_reply(op: str, exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, UseComputerError):
        return {"ok": False, "error": str(exc), "kind": type(exc).__name__}
    # keep serving; report the bug loudly
    log(f"op {op} crashed:\n" + "".join(traceback.format_exception(exc)))
    return {"ok": False, "error": f"internal error in {op}: {exc!r} (see {log_path()})",
            "kind": "internal"}


def _timed(op: str, started: float) -> None:
    took = time.monotonic() - started
    if took > 2:
        log(f"op {op} took {took:.1f}s")


def begin(ctl: Any, line: bytes) -> dict[str, Any] | Pending:
    """Start one request. Returns the reply, or a Pending for an op that yields."""
    try:
        req = json.loads(line)
        op = req["op"]
        args = req.get("args") or {}
        client = str(req.get("client") or "anon")
    except (ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "error": f"bad request: {exc}", "kind": "protocol"}
    if op == "shutdown":
        return {"ok": True, "result": {"done": "daemon exiting", "_shutdown": True}}
    started = time.monotonic()
    try:
        if op == "batch":
            args = {**args, "_client": client}
        result = ctl.dispatch(op, args, client)
    except Exception as exc:
        _timed(op, started)
        return _error_reply(op, exc)
    if inspect.isgenerator(result):
        pending = Pending(op, result, started)  # type: ignore[arg-type]
        reply = advance(pending)  # run up to the first yield right away
        return pending if reply is None else reply
    _timed(op, started)
    return {"ok": True, "result": result}


def advance(pending: Pending) -> dict[str, Any] | None:
    """Run a pending op to its next yield. Returns the reply once it has finished."""
    try:
        next(pending.gen)
        return None
    except StopIteration as stop:
        _timed(pending.op, pending.started)
        return {"ok": True, "result": stop.value}
    except Exception as exc:
        _timed(pending.op, pending.started)
        return _error_reply(pending.op, exc)


def handle(ctl: Any, line: bytes) -> dict[str, Any]:
    """Run one request to completion (tests, and callers without a loop)."""
    reply = begin(ctl, line)
    while isinstance(reply, Pending):
        reply = advance(reply) or reply
    return reply


def send(conn: socket.socket, reply: dict[str, Any]) -> None:
    data = (json.dumps(reply, ensure_ascii=False) + "\n").encode()
    conn.setblocking(True)
    try:
        conn.sendall(data)
    except OSError:
        pass
    finally:
        try:
            conn.setblocking(False)
        except OSError:
            pass


def main() -> int:
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
