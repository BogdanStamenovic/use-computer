"""Measure how fast a handoff page answers while the same agent runs a long wait_for.

usage: python tests/e2e/handoff_latency.py DESKTOP [WAIT_SECONDS]

This is the 2026-12-03 failure: an agent started a handoff, then called
wait_for(timeout=120); the page's GET and POST queued behind it. The script drives the
MCP server's own tool functions in-process (so the MCP server's locking is exercised
too, not just the daemon's), against a virtual desktop running tests/e2e/harness.py.
It types a dummy non-secret ("latency-probe") with visible=true into the harness's
plain text entry. Prints one JSON line of timings in seconds.

Works against old and new code alike: only arguments both versions accept are used.
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import anyio

desktop = sys.argv[1]
wait_s = float(sys.argv[2]) if len(sys.argv) > 2 else 40.0
os.environ["USE_COMPUTER_DESKTOP"] = desktop

from use_computer import mcp_server as m


def text_of(result) -> str:
    return "\n".join(b.text for b in result.content if hasattr(b, "text"))


def timed_get(url: str) -> tuple[float, int, int]:
    t = time.monotonic()
    with urllib.request.urlopen(url, timeout=180) as r:
        body = r.read()
        return time.monotonic() - t, r.status, len(body)


def timed_post(url: str, data: dict) -> tuple[float, int]:
    t = time.monotonic()
    body = urllib.parse.urlencode(data).encode()
    try:
        with urllib.request.urlopen(url, body, timeout=180) as r:
            r.read()
            return time.monotonic() - t, r.status
    except urllib.error.HTTPError as e:
        return time.monotonic() - t, e.code


async def main() -> None:
    m._enter_desktop(desktop)
    # A fresh virtual desktop starts in the overview; leave it so the harness has focus.
    if not any(w["active"] for w in (await m._call("windows"))["windows"]):
        await m._call("key", text="Escape", takeover=True)
        await anyio.sleep(1)
    hits = (await m._call("find", query="text", scope="uc-harness", takeover=True))["matches"]
    ref = next(h["ref"] for h in hits if h.get("role") == "text")
    await m._call("click", ref=ref, button="left", count=1)
    out: dict = {"desktop": desktop, "wait_for_timeout": wait_s}
    wait_result: dict = {}

    async def waiter() -> None:
        t = time.monotonic()
        r = await m.wait_for(text="zzq never on screen qqz", timeout=wait_s)
        wait_result["took"] = round(time.monotonic() - t, 2)
        wait_result["text"] = text_of(r)

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await anyio.sleep(1.5)  # wait_for is now in flight, as it was on 12-03
        t = time.monotonic()
        r = await m.handoff(action="start", prompt="latency probe", visible=True, enter=False)
        out["handoff_start"] = round(time.monotonic() - t, 2)
        url = re.search(r"http://\S+", text_of(r)).group(0)
        # GET, the screenshot and the POST all go out at once, as a user who already has
        # the page open would do; each is timed on its own.
        async def get() -> None:
            g, status, size = await anyio.to_thread.run_sync(timed_get, url)
            out.update(get=round(g, 2), get_status=status, get_bytes=size)

        async def shot() -> None:
            try:
                g2, st2, sz2 = await anyio.to_thread.run_sync(timed_get, url + "/shot")
                out.update(shot=round(g2, 2), shot_status=st2, shot_bytes=sz2)
            except Exception as exc:  # noqa: BLE001 -- old code has no /shot route
                out["shot"] = f"n/a ({exc.__class__.__name__})"

        async def post() -> None:
            await anyio.sleep(0.5)
            p, pstatus = await anyio.to_thread.run_sync(
                timed_post, url, {"secret": "latency-probe"})
            out.update(post=round(p, 2), post_status=pstatus)
            out["wait_for_running_when_post_returned"] = "took" not in wait_result

        async with anyio.create_task_group() as inner:
            inner.start_soon(get)
            inner.start_soon(shot)
            inner.start_soon(post)
    out["wait_for"] = wait_result
    print(json.dumps(out))


anyio.run(main)
