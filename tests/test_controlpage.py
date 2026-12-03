"""The control page: routes, token, closing, and what it sends to the daemon."""

import base64
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from use_computer import controlpage

JPEG = b"\xff\xd8fake-jpeg"


def _fake_call(calls):
    def call(op, **args):
        calls.append((op, args))
        if op == "screenshot":
            return {"image": base64.b64encode(JPEG).decode(), "mime": "image/jpeg"}
        if op == "type" and args.get("text") == "fail":
            raise RuntimeError("refusing to type: test")
        return {"done": op}
    return call


def _run(**kw):
    lines: list[str] = []
    calls: list = []
    result: dict = {}
    stop = threading.Event()
    t = threading.Thread(target=lambda: result.setdefault("end", controlpage.serve(
        "p", "w", _fake_call(calls), host="127.0.0.1", log=lines.append, stop=stop, **kw)),
        daemon=True)
    t.start()
    for _ in range(100):
        if lines and lines[0].startswith("open: "):
            break
        time.sleep(0.02)
    return lines[0][6:], t, result, lines, calls, stop


def _req(url, data=None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    try:
        with urllib.request.urlopen(url, body, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_tap_type_key_done():
    url, t, result, lines, calls, _ = _run(timeout=20)
    assert _req(re.sub(r"/[^/]+$", "/guess", url))[0] == 404
    assert _req(re.sub(r"/[^/]+$", "/guess", url) + "/shot")[0] == 404
    code, page = _req(url)
    assert code == 200 and b"Done" in page
    assert _req(url + "/shot") == (200, JPEG)
    assert _req(url + "/click", {"x": "10", "y": "20"})[0] == 200
    assert _req(url + "/type", {"text": "hello", "enter": "1"})[0] == 200
    assert _req(url + "/key", {"key": "Tab"})[0] == 200
    assert _req(url + "/key", {"key": "super"})[0] == 400  # only the listed keys
    code, body = _req(url + "/type", {"text": "fail"})
    assert code == 409 and b"refusing" in body  # daemon refusals reach the user
    assert _req(url + "/done", {})[0] == 200
    t.join(5)
    assert result["end"] == "done"
    ops = [(op, a) for op, a in calls if op != "screenshot"]
    assert ops[0] == ("click", {"coordinate": [10.0, 20.0], "button": "left", "count": 1})
    assert ("type", {"text": "hello"}) in ops and ("key", {"text": "Return"}) in ops
    assert ("key", {"text": "Tab"}) in ops
    assert not any("hello" in ln for ln in lines), "typed text must not be logged"


def test_stop_and_timeout_close_it():
    _, t, result, _, _, stop = _run(timeout=20)
    stop.set()
    t.join(5)
    assert result["end"] == "stopped"
    _, t, result, _, _, _ = _run(timeout=0.5)
    t.join(5)
    assert result["end"] == "timeout"
