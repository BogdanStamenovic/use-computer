"""Control handoff end to end: page, screenshot, tap, type, key, Done, closed link, stop.

usage: python tests/e2e/control_handoff.py DESKTOP HARNESS_LOG

Needs tests/e2e/harness.py running (and focused) on DESKTOP, logging to HARNESS_LOG.
Plays the user's phone with urllib: taps the harness's "Press me" button through the
page, types into its text entry, presses Tab, then Done. The harness log is the ground
truth for what arrived. Prints a JSON summary with timings and sizes.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import anyio

desktop, hlog = sys.argv[1], sys.argv[2]
os.environ["USE_COMPUTER_DESKTOP"] = desktop

from use_computer import mcp_server as m


def text_of(result) -> str:
    return "\n".join(b.text for b in result.content if hasattr(b, "text"))


def req(url: str, data: dict | None = None) -> tuple[int, bytes, float]:
    t = time.monotonic()
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    try:
        with urllib.request.urlopen(url, body, timeout=60) as r:
            return r.status, r.read(), time.monotonic() - t
    except urllib.error.HTTPError as e:
        return e.code, e.read(), time.monotonic() - t


def closed(url: str) -> str:
    """How a dead link answers: 410 while shutting down, then nothing listens at all."""
    try:
        return str(req(url)[0])
    except urllib.error.URLError as exc:
        return f"refused ({exc.reason})"


def events(kind: str) -> list[dict]:
    with open(hlog) as f:
        return [e for ln in f if (e := json.loads(ln))["ev"] == kind]


async def harness_active() -> None:
    # Window positions are only right outside the overview: leave it first.
    for _ in range(8):
        act = [w for w in (await m._call("windows"))["windows"] if w["active"]]
        if act and act[0]["title"] == "uc-harness":
            return
        await m._call("key", text="Escape", takeover=True)
        await anyio.sleep(1)
    raise SystemExit("could not get the harness window focused")


async def main() -> None:
    m._enter_desktop(desktop)
    await harness_active()
    find = m._call
    hits = (await find("find", query="Press me", scope="uc-harness", takeover=True))["matches"]
    button = next(h["box"] for h in hits if h["role"] == "button")
    hits = (await find("find", query="text", scope="uc-harness"))["matches"]
    entry = next(h["box"] for h in hits if h["role"] == "text")
    out: dict = {}
    r = await m.handoff(action="start", mode="control", prompt="e2e control test")
    url = re.search(r"http://\S+", text_of(r)).group(0)
    code, page, t = await anyio.to_thread.run_sync(req, url)
    out["page"] = {"status": code, "bytes": len(page), "s": round(t, 3)}
    code, shot, t = await anyio.to_thread.run_sync(req, url + "/shot")
    out["shot"] = {"status": code, "bytes": len(shot), "s": round(t, 3), "jpeg": shot[:2] == b"\xff\xd8"}
    out["wrong_token"] = (await anyio.to_thread.run_sync(req, re.sub(r"/[^/]+$", "/nope", url)))[0]

    n_btn, n_txt = len(events("button")), len(events("text"))
    cx, cy = button[0] + button[2] / 2, button[1] + button[3] / 2
    code, msg, t = await anyio.to_thread.run_sync(req, url + "/click", {"x": cx, "y": cy})
    out["tap_button"] = {"status": code, "msg": msg.decode(), "s": round(t, 3)}
    ex, ey = entry[0] + entry[2] / 2, entry[1] + entry[3] / 2
    await anyio.to_thread.run_sync(req, url + "/click", {"x": ex, "y": ey})
    code, msg, t = await anyio.to_thread.run_sync(req, url + "/type", {"text": "tapped-in"})
    out["type"] = {"status": code, "msg": msg.decode(), "s": round(t, 3)}
    code, msg, _ = await anyio.to_thread.run_sync(req, url + "/key", {"key": "Tab"})
    out["key"] = {"status": code, "msg": msg.decode()}
    out["bad_key"] = (await anyio.to_thread.run_sync(req, url + "/key", {"key": "super"}))[0]
    await anyio.sleep(0.5)
    out["status_before_done"] = text_of(await m.handoff(action="status")).splitlines()[0]
    code, msg, _ = await anyio.to_thread.run_sync(req, url + "/done", {})
    out["done"] = {"status": code, "msg": msg.decode()}
    await anyio.sleep(1.5)
    out["status_after_done"] = text_of(await m.handoff(action="status")).splitlines()[0]
    out["after_done_get"] = await anyio.to_thread.run_sync(closed, url)
    out["harness"] = {"button_presses": len(events("button")) - n_btn,
                      "text": events("text")[-1]["value"] if len(events("text")) > n_txt else None}

    # stop from the agent's side
    r = await m.handoff(action="start", mode="control")
    url2 = re.search(r"http://\S+", text_of(r)).group(0)
    t = time.monotonic()
    out["stop_status"] = text_of(await m.handoff(action="stop")).splitlines()[0]
    out["stop_s"] = round(time.monotonic() - t, 2)
    out["after_stop_get"] = await anyio.to_thread.run_sync(closed, url2)
    print(json.dumps(out, indent=2))


anyio.run(main)
