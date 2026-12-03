"""The daemon interleaves clients while an op waits (no desktop needed: fake controller)."""

import json
import socket
import threading
import time

import pytest

from use_computer import daemon


class FakeController:
    """`slow` waits like wait_for does (a generator); `fast` returns at once."""

    session = None

    def __init__(self) -> None:
        self.log: list[str] = []

    def idle_tick(self, _idle: float) -> None:
        pass

    def dispatch(self, op, args, client="anon"):
        if op == "slow":
            return self._slow(float(args["seconds"]))
        if op == "fast":
            self.log.append(f"fast {client}")
            return {"done": "fast"}
        if op == "boom":
            raise RuntimeError("boom")
        raise daemon.UseComputerError(f"unknown operation {op!r}")

    def _slow(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(0.05)
            yield
        self.log.append("slow done")
        return {"done": "slow"}


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={tmp_path}/fake-bus")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("USE_COMPUTER_DESKTOP", raising=False)  # never reap a real desktop
    ctl = FakeController()
    t = threading.Thread(target=daemon.serve, args=(ctl,), daemon=True)
    t.start()
    for _ in range(200):
        if daemon.socket_path().exists():
            break
        time.sleep(0.01)
    yield ctl
    _rpc(_connect(), "shutdown")
    t.join(5)


def _connect() -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(str(daemon.socket_path()))
    return s


def _send(s, op, client="a", **args):
    s.sendall((json.dumps({"op": op, "args": args, "client": client}) + "\n").encode())


_bufs: dict = {}


def _recv(s):
    buf = _bufs.setdefault(s, bytearray())
    while b"\n" not in buf:
        buf += s.recv(65536)
    line, _, rest = bytes(buf).partition(b"\n")
    buf[:] = rest
    return json.loads(line)


def _rpc(s, op, **args):
    _send(s, op, **args)
    return _recv(s)


def test_fast_op_is_served_while_another_connection_waits(server):
    waiter = _connect()
    _send(waiter, "slow", seconds=2.0)
    time.sleep(0.2)
    t = time.monotonic()
    assert _rpc(_connect(), "fast")["result"] == {"done": "fast"}
    took = time.monotonic() - t
    assert took < 0.5, f"fast op waited {took:.2f}s behind the slow one"
    assert _recv(waiter)["result"] == {"done": "slow"}
    assert server.log == ["fast a", "slow done"]


def test_one_connection_keeps_its_order(server):
    s = _connect()
    _send(s, "slow", seconds=0.3)
    _send(s, "fast")
    assert _recv(s)["result"] == {"done": "slow"}
    assert _recv(s)["result"] == {"done": "fast"}
    assert server.log == ["slow done", "fast a"]


def test_errors_are_replies_not_crashes(server):
    s = _connect()
    r = _rpc(s, "boom")
    assert r["ok"] is False and r["kind"] == "internal"
    r = _rpc(s, "nope")
    assert r["ok"] is False and "unknown operation" in r["error"]
    assert _rpc(s, "fast")["ok"] is True


def test_handle_runs_generators_to_completion():
    ctl = FakeController()
    r = daemon.handle(ctl, json.dumps({"op": "slow", "args": {"seconds": 0.1}}).encode())
    assert r == {"ok": True, "result": {"done": "slow"}}
