"""Hand a desktop to the user through a web page: a login secret, or tap-to-click control.

Password mode: the agent gets the desktop to a login form and focuses the password (or
2FA) field, then starts a handoff (`use-computer handoff`, or the MCP `handoff` tool).
The field is remembered right then. The page shows a screenshot so the user can see
which field their text goes into; on submit, focus is put back on the remembered field
and the text is typed with `type(secret=True, target=...)`, which refuses unless that
very field has focus, never leaves the secret in the clipboard, and reports nothing
about the content. The agent's own context never holds the secret.

Control mode (`--control`): the user sees the screen and taps to click, can type
non-secret text, and presses Done when finished, e.g. after solving a CAPTCHA the
agent must not solve itself. See controlpage.py.

`call` is the caller's way of reaching the daemon, so the handoff runs under the
caller's control lease (the CLI's client id, or the MCP server's) instead of
competing with it as a second driver. It must be its own connection: on 2026-12-03 the
MCP server's single shared socket made the page wait for the agent's own wait_for.
"""

from __future__ import annotations

import base64
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import UseComputerError, controlpage, secretpage

Call = Callable[..., dict[str, Any]]

# Light enough for a phone on a ~100 ms relayed tailnet path: a 1280x720 JPEG at q60
# measured ~26 KB on a quiet desktop (busy web pages run larger).
SHOT_ARGS = {"format": "jpeg", "quality": 60, "settle": False}


def screenshot_bytes(call: Call) -> tuple[bytes, str]:
    shot = call("screenshot", **SHOT_ARGS)
    return base64.b64decode(shot["image"]), shot["mime"]


def page(prompt: str, desktop_label: str, call: Call, enter: bool = True,
         visible: bool = False) -> secretpage.Page:
    try:
        target = call("secret_target", visible=visible)
    except UseComputerError as exc:
        raise UseComputerError(f"cannot start the handoff: {exc}") from None
    where = target.get("window") or target.get("app") or "the focused window"

    def submit(secret: str, flags: dict[str, bool]) -> tuple[bool, str]:
        r = call("type", text=secret, secret=True, visible=visible, target=target["target"])
        if r.get("landed") is False:
            return False, "The keystrokes did not reach the field. Try again."
        if flags.get("enter"):
            call("key", text="Return")
        return True, "Typed into the desktop. You can close this page."

    return secretpage.Page(
        title="Log in on the agent's desktop", where=f"archserver - {desktop_label}",
        prompt=f"{prompt} (goes into: {where})", on_submit=submit,
        image=lambda: screenshot_bytes(call),
        input_type="text" if visible else "password",
        placeholder="Code" if visible else "Password",
        options={"enter": ("Press Enter afterwards", enter)})


def serve(prompt: str, desktop_label: str, call: Call, host: str | None = None,
          timeout: float = 600.0, enter: bool = True, visible: bool = False,
          qr_path: Path | None = None, stop: threading.Event | None = None) -> bool:
    p = page(prompt, desktop_label, call, enter=enter, visible=visible)
    return secretpage.serve(p, host=host, timeout=timeout, qr_path=qr_path, stop=stop)


def serve_control(prompt: str, desktop_label: str, call: Call, host: str | None = None,
                  timeout: float = 900.0, qr_path: Path | None = None,
                  stop: threading.Event | None = None) -> str:
    return controlpage.serve(prompt, desktop_label, call, host=host, timeout=timeout,
                             qr_path=qr_path, stop=stop)
