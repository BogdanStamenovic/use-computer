"""Password handoff: the remembered field gets the secret even after focus moved away.

usage: python tests/e2e/handoff_refocus.py DESKTOP HARNESS_LOG

Needs tests/e2e/harness.py running on DESKTOP, logging to HARNESS_LOG. Drives the MCP
server's tool functions in-process. Types only dummy test strings.

1. start refused when the focused field is not a password field
2. focus the password field, start, move focus to the plain entry (a popup stealing
   focus, as Chrome's passkey prompt did on 2026-12-03), submit: the secret must land
   in the password field and nowhere else
3. same, but another app's window takes focus: either focus comes back to the field and
   the secret lands there, or the submit is refused; it must never reach the other app
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

import anyio

desktop, hlog = sys.argv[1], sys.argv[2]
os.environ["USE_COMPUTER_DESKTOP"] = desktop

from use_computer import mcp_server as m


def text_of(result) -> str:
    return "\n".join(b.text for b in result.content if hasattr(b, "text"))


def url_of(result) -> str:
    found = re.search(r"http://\S+", text_of(result))
    if found is None:
        raise SystemExit(f"handoff did not start: {text_of(result)}")
    return found.group(0)


def post(url: str, data: dict) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, urllib.parse.urlencode(data).encode(), timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def events(kind: str) -> list[dict]:
    with open(hlog) as f:
        return [e for ln in f if (e := json.loads(ln))["ev"] == kind]


async def harness_active() -> None:
    # While the overview (or the calendar) is up, window positions resolve to the scaled
    # thumbnail and a click by box lands somewhere else entirely: leave it first.
    for _ in range(8):
        act = [w for w in (await m._call("windows"))["windows"] if w["active"]]
        if act and act[0]["title"] == "uc-harness":
            return
        await m._call("key", text="Escape", takeover=True)
        await anyio.sleep(1)
    raise SystemExit("could not get the harness window focused")


async def boxes() -> dict[str, list[float]]:
    await harness_active()
    hits = (await m._call("find", query="text", scope="uc-harness", takeover=True))["matches"]
    return {h["role"]: h["box"] for h in hits if h.get("box")}


async def click_center(box: list[float]) -> None:
    x, y, w, h = box
    await m._call("click", coordinate=[x + w / 2, y + h / 2], button="left", count=1)
    await anyio.sleep(0.3)


async def clear(box: list[float]) -> None:
    await click_center(box)
    await m._call("key", text="ctrl+a")
    await m._call("key", text="BackSpace")


async def main() -> None:
    m._enter_desktop(desktop)
    b = await boxes()
    await clear(b["password text"])
    await clear(b["text"])
    results: dict = {}

    # 1. refused at start when focus is the plain entry
    r = await m.handoff(action="start", prompt="refocus test")
    results["start_on_plain_entry_refused"] = bool(r.is_error) and "cannot start" in text_of(r)

    # 2. focus moves to the plain entry after start
    await click_center(b["password text"])
    r = await m.handoff(action="start", prompt="refocus test", enter=False)
    url = url_of(r)
    await click_center(b["text"])
    n_text = len(events("text"))
    code, _ = await anyio.to_thread.run_sync(post, url, {"secret": "dummy-pass-1"})
    await anyio.sleep(0.5)
    pw = events("password")
    results["same_window_steal"] = {
        "post_status": code,
        "password_field_length": pw[-1]["length"] if pw else 0,
        "plain_entry_got_text": len(events("text")) > n_text,
        "status": text_of(await m.handoff(action="status")).splitlines()[0],
    }

    # 3. another app takes focus
    b = await boxes()
    await clear(b["password text"])
    r = await m.handoff(action="start", prompt="refocus test", enter=False)
    url = url_of(r)
    await m._call("launch", argv=["gnome-text-editor", "--new-window"])
    for _ in range(40):
        await anyio.sleep(0.5)
        act = [w for w in (await m._call("windows"))["windows"] if w["active"]]
        if act and act[0]["app"] != "python":
            break
    results["other_app_active_before_submit"] = act[0]["app"] if act else None
    code, body = await anyio.to_thread.run_sync(post, url, {"secret": "dummy-pass-2"})
    await anyio.sleep(0.5)
    pw = events("password")
    editor_text = ""
    try:
        hits = (await m._call("find", query="dummy", scope="all"))["matches"]
        editor_text = json.dumps(hits)
    except Exception as exc:  # noqa: BLE001
        editor_text = f"find failed: {exc}"
    results["other_app_steal"] = {
        "post_status": code,
        "message": re.sub(r"<[^>]+>", " ", body)[-200:].strip() if code != 200 else "typed",
        "password_field_length": pw[-1]["length"] if pw else 0,
        "secret_visible_elsewhere": "dummy-pass-2" in editor_text,
    }
    await m.handoff(action="stop")
    print(json.dumps(results, indent=2))


anyio.run(main)
