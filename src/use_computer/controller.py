"""All operations, independent of transport. The daemon feeds requests in here.

Conventions for results: plain JSON-able dicts. Images are returned as
{"image": <base64>, "mime": ..., "width": ..., "height": ...} so both the MCP
server and the CLI can decode them.
"""

from __future__ import annotations

import base64
import contextlib
import inspect
import io
import os
import secrets
import subprocess
import time
from collections.abc import Callable, Generator
from typing import Any

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi
from PIL import Image

from . import UseComputerError, apps
from .a11y import A11y, FramePos, Node, _iter_showing, flatten, render
from .geometry import Rect, Screen
from .keys import MODIFIERS, char_keysym, parse_combo, parse_keys, segment_text
from .mutter import ControlRevoked, RemoteSession
from .ocr import find_text, ocr

LEASE_SECONDS = 30.0
# Longest a waiting op holds the daemon's thread before letting other clients in.
SLICE = 0.25
# Stand-alone password prompters (GNOME draws its own prompts inside gnome-shell).
PROMPT_APPS = {"gcr-prompter", "gcr4-prompter", "polkit-gnome-authentication-agent-1",
               "ssh-askpass", "pinentry-gnome3", "pinentry-gtk"}
TERMINAL_APPS = {"kgx", "gnome-terminal-server", "ptyxis", "console", "kitty", "alacritty",
                 "foot", "wezterm-gui", "konsole", "xterm", "tilix", "terminator", "blackbox"}


class Busy(UseComputerError):
    pass


# An op that waits is a generator: it yields whenever it can let the daemon serve
# someone else, and returns its result. See daemon.py for why.
Steps = Generator[None, None, dict[str, Any]]


def finish(result: dict[str, Any] | Steps) -> dict[str, Any]:
    """Run an op result to completion, for callers that cannot interleave."""
    if not inspect.isgenerator(result):
        return result  # type: ignore[return-value]
    while True:
        try:
            next(result)
        except StopIteration as stop:
            return stop.value


def _image_result(img: Image.Image, fmt: str, quality: int, **extra: Any) -> dict[str, Any]:
    buf = io.BytesIO()
    fmt = fmt.lower()
    if fmt in ("jpg", "jpeg"):
        img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
        mime = "image/jpeg"
    elif fmt == "png":
        img.save(buf, format="PNG", optimize=True)
        mime = "image/png"
    else:
        img.save(buf, format="WEBP", quality=quality, method=4)
        mime = "image/webp"
    data = buf.getvalue()
    return {"image": base64.b64encode(data).decode("ascii"), "mime": mime,
            "width": img.width, "height": img.height, "bytes": len(data), **extra}


class Controller:
    def __init__(self) -> None:
        self.session: RemoteSession | None = None
        self.a11y = A11y()
        self.revoked = False
        self.owner: str | None = None
        self.owner_seen = 0.0
        self._secret_targets: dict[str, tuple[Any, Any, bool]] = {}
        self.ops: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            name[3:]: getattr(self, name) for name in dir(self) if name.startswith("op_")
        }

    # ---- plumbing ------------------------------------------------------------

    def dispatch(self, op: str, args: dict[str, Any],
                 client: str = "anon") -> dict[str, Any] | Steps:
        fn = self.ops.get(op)
        if fn is None:
            raise UseComputerError(f"unknown operation {op!r}")
        if op not in ("status", "stop", "resume", "windows", "batch"):
            self._claim(client, bool(args.get("takeover")))
        result = fn(args)
        if inspect.isgenerator(result):
            return self._holding_lease(result, client)
        return result

    def _holding_lease(self, steps: Steps, client: str) -> Steps:
        # A long wait is still the owner's turn: keep the lease fresh while it runs, or
        # another agent could take over mid-wait once 30 s have passed.
        while True:
            try:
                next(steps)
            except StopIteration as stop:
                return stop.value
            if self.owner == client:
                self.owner_seen = time.monotonic()
            yield

    def _claim(self, client: str, takeover: bool) -> None:
        now = time.monotonic()
        if (self.owner not in (None, client) and now - self.owner_seen < LEASE_SECONDS
                and not takeover):
            raise Busy(f"another agent ({self.owner}) is controlling the computer; "
                       f"wait {LEASE_SECONDS:.0f}s after it goes idle or pass takeover")
        self.owner, self.owner_seen = client, now

    def ensure(self) -> RemoteSession:
        if self.revoked:
            raise ControlRevoked("control was revoked by the user (screen sharing stopped from "
                                 "the top bar). Ask them before calling resume.")
        s = self.session
        if s is not None and s.closed_by_user:
            self.revoked = True
            self.session = None
            return self.ensure()
        if s is None or not s.alive:
            s = RemoteSession(connector=os.environ.get("USE_COMPUTER_MONITOR", ""))
            s.start()
            self.session = s
        return s

    @property
    def screen(self) -> Screen:
        s = self.ensure()
        assert s.screen is not None
        return s.screen

    def idle_tick(self, session_idle: float) -> None:
        s = self.session
        if s is None:
            return
        if s.closed_by_user:
            self.revoked = True
            self.session = None
            return
        s.pump(0)
        if s.alive and time.monotonic() - s.last_used > session_idle:
            s.stop()
            self.session = None

    def _xy(self, args: dict[str, Any], key: str = "coordinate") -> tuple[float, float]:
        """Target point in stream coordinates from a coordinate or a ref."""
        if args.get("ref"):
            rect = self._ref_rect(args["ref"])
            return rect.center
        c = args.get(key)
        if not c or len(c) != 2:
            raise UseComputerError(f"{key} [x, y] or ref is required")
        return self.screen.to_stream(float(c[0]), float(c[1]), args.get("space", "shot"))

    def _ref_rect(self, ref: str) -> Rect:
        acc = self.a11y.resolve(ref)
        frame = self.a11y.frame_of(acc)
        if frame is None:
            raise UseComputerError(f"{ref} is not inside a window")
        pos = self._frame_pos(frame)
        rect = self.a11y.rect_of(acc, pos)
        if rect is None or rect.w <= 0 or rect.h <= 0:
            raise UseComputerError(
                f"screen position of {ref} is unknown ({pos.confidence}); use an accessibility "
                "action (click without mouse), or locate it on a screenshot")
        return rect

    def _frame_pos(self, frame: Any) -> FramePos:
        s = self.ensure()
        return self.a11y.frame_position(frame, self.screen, lambda: s.frame().pixels)

    def _settle(self, args: dict[str, Any]) -> None:
        if args.get("settle", True):
            self.ensure().wait_quiet(0.12, float(args.get("settle_timeout", 1.0)))

    # ---- screen --------------------------------------------------------------

    def op_status(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self.session
        out: dict[str, Any] = {
            "session": bool(s and s.alive), "revoked": self.revoked, "owner": self.owner,
            "pid": os.getpid(),
        }
        if s and s.alive and s.screen:
            sc = s.screen
            out.update(screen=[sc.stream_w, sc.stream_h], shot=list(sc.shot_size),
                       shot_scale=round(sc.shot_scale, 4))
        return out

    def op_screenshot(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self.ensure()
        self._settle(args)
        frame = s.frame()
        sc = self.screen
        img = Image.fromarray(frame.pixels)
        if (img.width, img.height) != sc.shot_size:
            img = img.resize(sc.shot_size, Image.LANCZOS)
        return _image_result(img, args.get("format", "webp"), int(args.get("quality", 82)),
                             scale=round(sc.shot_scale, 4), screen=[sc.stream_w, sc.stream_h])

    def op_zoom(self, args: dict[str, Any]) -> dict[str, Any]:
        region = args.get("region")
        if not region or len(region) != 4:
            raise UseComputerError("region [x0, y0, x1, y1] is required")
        s = self.ensure()
        self._settle(args)
        sc = self.screen
        x0, y0 = sc.to_stream(region[0], region[1], args.get("space", "shot"))
        x1, y1 = sc.to_stream(region[2], region[3], args.get("space", "shot"))
        if x1 <= x0 or y1 <= y0:
            raise UseComputerError("region must have x1 > x0 and y1 > y0")
        fx0, fy0, fx1, fy1 = sc.rect_stream_to_frame(Rect(x0, y0, x1 - x0, y1 - y0))
        crop = Image.fromarray(s.frame().pixels[fy0:fy1, fx0:fx1])
        fit = min(sc.max_w / crop.width, sc.max_h / crop.height, 3.0)
        if fit < 1.0 or fit >= 1.5:
            crop = crop.resize((max(1, round(crop.width * fit)), max(1, round(crop.height * fit))),
                               Image.LANCZOS)
        return _image_result(crop, args.get("format", "webp"), int(args.get("quality", 90)),
                             region_shot=region, note="zoomed view; click using coordinates "
                             "from the regular screenshot, not from this image")

    # ---- pointer -------------------------------------------------------------

    def _with_modifiers(self, modifiers: str | None, fn: Callable[[], None]) -> None:
        s = self.ensure()
        mods = parse_combo(modifiers) if modifiers else []
        bad = [m for m in mods if m not in MODIFIERS]
        if bad:
            raise UseComputerError(f"modifiers must be modifier keys, got {modifiers!r}")
        for m in mods:
            s.key(m, True)
        try:
            fn()
        finally:
            for m in reversed(mods):
                s.key(m, False)

    def op_click(self, args: dict[str, Any]) -> dict[str, Any]:
        button = args.get("button", "left")
        count = int(args.get("count", 1))
        if (args.get("ref") and button == "left" and count == 1 and not args.get("modifiers")
                and not args.get("mouse")):
            acc = self.a11y.resolve(args["ref"])
            used = self.a11y.do_click_action(acc)
            if used is not None:
                s = self.ensure()
                s.pump(0.05)
                return {"done": f"activated {args['ref']} via accessibility action '{used}'"}
        s = self.ensure()
        x, y = self._xy(args)

        def clicks() -> None:
            s.move(x, y)
            s.pump(0.04)
            for i in range(count):
                s.button(button, True)
                s.pump(0.02)
                s.button(button, False)
                if i + 1 < count:
                    s.pump(0.06)

        self._with_modifiers(args.get("modifiers"), clicks)
        s.pump(0.05)
        sx, sy = self.screen.stream_to_shot(x, y)
        return {"done": f"{button} click x{count} at ({round(sx)}, {round(sy)})"}

    def op_move(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self.ensure()
        x, y = self._xy(args)
        s.move(x, y)
        s.pump(0.05)
        return {"done": "pointer moved"}

    def op_button(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self.ensure()
        if args.get("coordinate") or args.get("ref"):
            s.move(*self._xy(args))
            s.pump(0.03)
        s.button(args.get("button", "left"), args.get("state", "down") == "down")
        return {"done": f"{args.get('button', 'left')} {args.get('state', 'down')}"}

    def op_drag(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self.ensure()
        if args.get("start_ref"):
            x0, y0 = self._ref_rect(args["start_ref"]).center
        else:
            x0, y0 = self._xy({"coordinate": args.get("start_coordinate"),
                               "space": args.get("space", "shot")}, "coordinate")
        x1, y1 = self._xy(args)
        button = args.get("button", "left")
        steps = int(args.get("steps", 12))

        def drag() -> None:
            s.move(x0, y0)
            s.pump(0.05)
            s.button(button, True)
            s.pump(0.08)
            for i in range(1, steps + 1):
                t = i / steps
                s.move(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
                s.pump(0.02)
            s.pump(0.08)
            s.button(button, False)

        self._with_modifiers(args.get("modifiers"), drag)
        s.pump(0.05)
        return {"done": "dragged"}

    def op_scroll(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self.ensure()
        direction = args.get("scroll_direction", args.get("direction", "down"))
        if direction not in ("up", "down", "left", "right"):
            raise UseComputerError("scroll_direction must be up, down, left or right")
        amount = int(args.get("scroll_amount", args.get("amount", 3)))
        if args.get("coordinate") or args.get("ref"):
            s.move(*self._xy(args))
            s.pump(0.04)
        self._with_modifiers(args.get("modifiers"), lambda: s.scroll(direction, amount))
        return {"done": f"scrolled {direction} {amount}"}

    # ---- keyboard ------------------------------------------------------------

    def op_key(self, args: dict[str, Any]) -> dict[str, Any]:
        s = self.ensure()
        spec = args.get("text") or args.get("keys")
        if not spec:
            raise UseComputerError("text with key names is required, e.g. 'ctrl+s' or 'Tab Return'")
        combos = parse_keys(spec)
        for _ in range(max(1, int(args.get("repeat", 1)))):
            for combo in combos:
                for ks in combo:
                    s.key(ks, True)
                    s.pump(0.008)
                for ks in reversed(combo):
                    s.key(ks, False)
                    s.pump(0.008)
                s.pump(0.03)
        return {"done": f"pressed {spec}"}

    def op_type(self, args: dict[str, Any]) -> dict[str, Any]:
        text = args.get("text")
        if text is None:
            raise UseComputerError("text is required")
        s = self.ensure()
        if args.get("ref"):
            x, y = self._ref_rect(args["ref"]).center
            s.move(x, y)
            s.pump(0.03)
            s.button("left", True)
            s.button("left", False)
            s.pump(0.15)
        delay = float(args.get("delay", 0.004))
        secret = bool(args.get("secret"))
        field = None
        if secret:
            if args.get("target"):
                field = self._focus_secret_target(str(args["target"]))
            else:
                field = self._secret_field(bool(args.get("visible")))[0]
        else:
            prompt = self._system_prompt_focus()
            if prompt is not None:
                raise UseComputerError(
                    f"refusing to type: focus is in {prompt}, which wants the user's password. "
                    "Your text would go into it as a password attempt. Ask the user to unlock "
                    "it (use-computer keyring unlock, or a handoff), or dismiss it with Escape")
        before = self._length(field)
        pasted = False
        for seg in segment_text(text):
            if seg.kind == "keys":
                for ch in seg.text:
                    ks = char_keysym(ch)
                    assert ks is not None
                    s.key(ks, True)
                    s.key(ks, False)
                    s.pump(delay)
            else:
                self._paste(seg.text, secret=secret)
                pasted = True
        s.pump(0.05)
        if secret:
            # Say nothing about the content: not even whether it matched what is in the
            # field, since a non-password field would then echo it via the a11y tree. The
            # field's length is fair game: it shows whether the keystrokes landed at all
            # (once they did not, and the old code still said "typed").
            s.pump(0.1)
            after = self._length(field)
            landed = None if before is None or after is None else (
                True if after == before + len(text) else False if after == before else None)
            return {"done": "typed the secret", "landed": landed}
        return {"done": f"typed {len(text)} characters" + (" (non-ASCII via clipboard paste)"
                                                          if pasted else ""),
                "verified": self._verify_typed(text)}

    def _length(self, acc: Any) -> int | None:
        if acc is None:
            return None
        try:
            ti = acc.get_text_iface()
            return None if ti is None else int(Atspi.Text.get_character_count(ti))
        except Exception:
            return None

    def _secret_field(self, visible: bool) -> tuple[Any, Any, Any]:
        """The focused field a secret may go into, as (field, frame, app); else refuse.

        Keystrokes go wherever focus is. In a fresh virtual desktop that is often the
        overview's search bar, which would show a password in plain text and search
        for it. A test handoff did exactly that before this check existed.
        """
        allowed = {"password text"} | ({"entry", "text"} if visible else set())
        prompt = self._system_prompt_focus()
        if prompt is not None:
            raise UseComputerError(f"refusing to type a secret: focus is in {prompt}")
        active = self.a11y.active_frame()
        if active is None:
            raise UseComputerError("refusing to type a secret: no application window has focus")
        app, frame = active
        if (app.get_name() or "") == "gnome-shell":
            raise UseComputerError("refusing to type a secret: focus is in the shell, not an app")
        focused = self.a11y.focused(frame)
        role = focused.get_role_name() if focused is not None else None
        if role not in allowed:
            raise UseComputerError(
                f"refusing to type a secret: the focused element is {role or 'nothing'!r}, "
                f"expected one of {sorted(allowed)}; click the field first")
        return focused, frame, app

    def op_secret_target(self, args: dict[str, Any]) -> dict[str, Any]:
        """Remember the focused secret field, so a handoff types into it and nothing else.

        A handoff can take minutes. On 2026-12-03 Chrome's "use a passkey from another
        device" popup took focus in that time, and the submit-time check (rightly)
        refused to type into what then had focus. Now the field is remembered when the
        handoff starts and focus is put back on it before typing.
        """
        visible = bool(args.get("visible"))
        field, frame, app = self._secret_field(visible)
        token = secrets.token_hex(8)
        self._secret_targets[token] = (field, frame, visible)
        while len(self._secret_targets) > 8:
            self._secret_targets.pop(next(iter(self._secret_targets)))
        return {"target": token, "role": field.get_role_name(), "app": app.get_name() or "",
                "window": frame.get_name() or "", "name": field.get_name() or ""}

    def _focus_secret_target(self, token: str) -> Any:
        """Put focus back on a remembered secret field; return it, or refuse.

        Every attempt is verified by the field's own FOCUSED state, its window's ACTIVE
        state and the absence of a system prompt, so a secret only ever goes into the
        field the handoff began on.
        """
        got = self._secret_targets.get(token)
        if got is None:
            raise UseComputerError("refusing to type a secret: unknown handoff target (the "
                                   "daemon restarted?); focus the field and start a new handoff")
        field, frame, _visible = got
        try:
            alive = field.get_role_name() is not None
        except Exception:
            alive = False
        if not alive:
            raise UseComputerError("refusing to type a secret: the field the handoff started on "
                                   "is gone (the page changed); focus it again and start a "
                                   "new handoff")
        s = self.ensure()

        def escape_then_grab() -> None:
            # Another window (a popup) is in front: dismiss it, then take focus again.
            if not self._has_state(frame, Atspi.StateType.ACTIVE):
                self.op_key({"text": "Escape"})
                s.pump(0.2)
            self._grab(field)

        steps: list[Callable[[], None]] = [
            lambda: None, lambda: self._grab(field), escape_then_grab,
            lambda: self._click_center(field, frame)]
        for act in steps:
            act()
            s.pump(0.25)
            if self._secret_target_focused(field, frame):
                return field
        where = self._active_app()
        raise UseComputerError(
            "refusing to type a secret: could not put focus back on the field the handoff "
            f"started on (the focused window is {where[1] if where else 'none'!r})")

    def _secret_target_focused(self, field: Any, frame: Any) -> bool:
        return (self._has_state(field, Atspi.StateType.FOCUSED)
                and self._has_state(frame, Atspi.StateType.ACTIVE)
                and self._system_prompt_focus() is None)

    @staticmethod
    def _has_state(acc: Any, state: Any) -> bool:
        try:
            st = acc.get_state_set()
            return bool(st is not None and st.contains(state))
        except Exception:
            return False

    @staticmethod
    def _grab(acc: Any) -> None:
        with contextlib.suppress(Exception):  # best effort; the caller verifies focus
            ci = acc.get_component_iface()
            if ci is not None:
                Atspi.Component.grab_focus(ci)

    def _click_center(self, acc: Any, frame: Any) -> None:
        pos = self._frame_pos(frame)
        if pos.confidence == "unresolved":
            return
        rect = self.a11y.rect_of(acc, pos)
        if rect is None or rect.w <= 0 or rect.h <= 0:
            return
        s = self.ensure()
        x, y = rect.center
        s.move(x, y)
        s.pump(0.03)
        s.button("left", True)
        s.button("left", False)

    def _system_prompt_focus(self) -> str | None:
        """Name of a system password prompt holding keyboard focus, if one does.

        On 2026-12-03 Chrome opened behind a GNOME keyring unlock dialog and an agent's
        typed URL went into the dialog's password field as a wrong password attempt.
        GNOME draws those prompts (keyring, polkit) inside gnome-shell; gcr-prompter and
        friends are the stand-alone fallbacks.
        """
        for app in self.a11y.apps():
            try:
                name = app.get_name() or ""
            except Exception:
                continue
            if name in PROMPT_APPS:
                n = app.get_child_count() or 0
                for i in range(min(n, 10)):
                    f = app.get_child_at_index(i)
                    if f is not None and self._has_state(f, Atspi.StateType.ACTIVE):
                        return f"the {name} password prompt"
            elif name == "gnome-shell" and self.a11y.shell_password_focused(app):
                return "a GNOME Shell password prompt (keyring or polkit)"
        return None

    def _paste(self, text: str, secret: bool = False) -> None:
        s = self.ensure()
        previous = s.clipboard_get()
        s.clipboard_set(text)
        s.pump(0.05)
        combo = "ctrl+shift+v" if self._terminal_focused() else "ctrl+v"
        keysyms = parse_combo(combo)
        for ks in keysyms:
            s.key(ks, True)
        for ks in reversed(keysyms):
            s.key(ks, False)
        s.pump(0.35)  # the target app requests the data asynchronously; serve it
        if previous is not None:
            s.clipboard_set(previous)
        elif secret:
            s.clipboard_set("")  # an empty clipboard would otherwise keep the secret

    def _terminal_focused(self) -> bool:
        active = self.a11y.active_frame()
        if active is None:
            return False
        app, frame = active
        name = (app.get_name() or "").lower()
        if name in TERMINAL_APPS:
            return True
        focused = self.a11y.focused(frame, 800)
        return bool(focused is not None and focused.get_role_name() == "terminal")

    def _verify_typed(self, text: str) -> bool | None:
        active = self.a11y.active_frame()
        if active is None:
            return None
        focused = self.a11y.focused(active[1], 1500)
        if focused is None:
            return None
        if focused.get_role_name() == "password text":
            return None
        content = self.a11y.text_of(focused)
        if content is None:
            return None
        tail = text.rstrip("\n")
        return tail in content if tail else None

    # ---- accessibility -------------------------------------------------------

    def _scope_frames(self, scope: str | None) -> list[Any]:
        frames = self.a11y.frames()
        if scope in (None, "", "focused", "active"):
            active = self.a11y.active_frame()
            if active is None:
                raise UseComputerError("no active window exposes accessibility; try scope='all' "
                                       "or take a screenshot")
            return [active[1]]
        if scope == "all":
            showing = []
            for _app, f in frames:
                st = f.get_state_set()
                if st is not None and st.contains(Atspi.StateType.SHOWING):
                    showing.append(f)
            return showing
        q = scope.casefold()
        hits = [f for app, f in frames
                if q in (app.get_name() or "").casefold() or q in (f.get_name() or "").casefold()]
        if not hits:
            names = sorted({f"{a.get_name()}: {f.get_name()}" for a, f in frames})
            raise UseComputerError(f"no window matches {scope!r}; windows: {names}")
        return hits

    def op_read_screen(self, args: dict[str, Any]) -> dict[str, Any]:
        interactive = args.get("filter", "interactive") != "all"
        max_chars = int(args.get("max_chars", 20000))
        depth = int(args.get("depth", 60))
        sc = self.screen
        chunks = []
        if args.get("ref_id"):
            acc = self.a11y.resolve(args["ref_id"])
            frame = self.a11y.frame_of(acc) or acc
            roots = [(acc, frame)]
        else:
            roots = [(f, f) for f in self._scope_frames(args.get("scope"))]
        for root, frame in roots:
            pos = self._frame_pos(frame)
            tree, stats = self.a11y.snapshot(root, pos, interactive_only=interactive,
                                             max_depth=depth)
            if tree is None:
                continue
            app = frame.get_application()
            header = (f"# window {_q(frame.get_name())} app={_q(app.get_name() if app else '')} "
                      f"positions={pos.confidence}")
            if pos.origin is None and pos.mode == "offset":
                header += " (no screen coordinates: use refs, or find things on a screenshot)"
            if stats["truncated"]:
                header += " (tree truncated)"
            chunks.append(header + "\n" + render(tree, sc, interactive_only=interactive,
                                                 max_chars=max_chars))
        text = "\n\n".join(chunks) if chunks else "(nothing accessible in scope)"
        return {"text": text, "coordinates": "screenshot space"}

    def op_find(self, args: dict[str, Any]) -> dict[str, Any]:
        query = (args.get("query") or "").strip()
        if not query:
            raise UseComputerError("query is required")
        q = query.casefold()
        sc = self.screen
        results = []
        try:
            frames = self._scope_frames(args.get("scope", "all"))
        except UseComputerError:
            frames = []
        for frame in frames:
            pos = self._frame_pos(frame)
            tree, _ = self.a11y.snapshot(frame, pos, interactive_only=False)
            if tree is None:
                continue
            for n in flatten(tree):
                hay = " ".join(filter(None, [n.name, n.value, n.role])).casefold()
                if q not in hay:
                    continue
                rank = 0 if n.name.casefold() == q else 1 if n.name.casefold().startswith(q) else 2
                rank += 0 if n.interactive else 3
                results.append((rank, n))
        results.sort(key=lambda r: r[0])
        out = [self._node_brief(n, sc) for _, n in results[: int(args.get("limit", 20))]]
        source = "accessibility"
        if not out and args.get("ocr", True):
            source = "ocr"
            for text, rect, conf in self._ocr_find(query):
                out.append({"text": text, "box": rect.as_list(), "confidence": round(conf),
                            "click_at": [round(rect.center[0]), round(rect.center[1])]})
        return {"source": source, "matches": out}

    @staticmethod
    def _node_brief(n: Node, sc: Screen) -> dict[str, Any]:
        d: dict[str, Any] = {"ref": n.ref, "role": n.role, "name": n.name}
        if n.value:
            d["value"] = n.value
        if n.states:
            d["states"] = n.states
        if n.actions:
            d["actions"] = n.actions
        if n.rect is not None:
            r = sc.rect_stream_to_shot(n.rect)
            d["box"] = r.as_list()
        return d

    def op_form_input(self, args: dict[str, Any]) -> dict[str, Any]:
        if "ref" not in args or "value" not in args:
            raise UseComputerError("ref and value are required")
        self.ensure()
        acc = self.a11y.resolve(args["ref"])
        return {"done": self.a11y.set_value(
            acc, args["value"], lambda: self.op_click({"ref": args["ref"], "mouse": True}))}

    def op_action(self, args: dict[str, Any]) -> dict[str, Any]:
        self.ensure()
        acc = self.a11y.resolve(args.get("ref", ""))
        self.a11y.do_named_action(acc, args.get("name", ""))
        return {"done": f"performed {args.get('name')}"}

    def op_windows(self, args: dict[str, Any]) -> dict[str, Any]:
        wins = self.a11y.windows()
        if args.get("positions") and wins:
            sc = self.screen
            for w in wins:
                if not w["showing"]:
                    continue
                acc = self.a11y.resolve(w["ref"])
                pos = self._frame_pos(acc)
                rect = self.a11y.rect_of(acc, pos)
                if rect is not None:
                    w["box"] = sc.rect_stream_to_shot(rect).as_list()
                w["positions"] = pos.confidence
        return {"windows": wins}

    def op_open_app(self, args: dict[str, Any]) -> Steps:
        name = (args.get("name") or "").strip()
        if not name:
            raise UseComputerError("name is required")
        preset = apps.preset_for(name)
        if preset is not None:
            return self._open_preset(name, preset)
        # Check GNOME's own app index first. Without this, a name with no installed app
        # behind it ran whatever the overview ranked first: open_app("Firefox") on a box
        # without Firefox opened Epiphany and reported success (2026-12-03).
        entry = apps.match(name)
        return self._open_via_overview(name, entry)

    def _open_via_overview(self, name: str, entry: apps.Entry) -> Steps:
        s = self.ensure()
        before = self._active_app()
        had = self._app_windows(entry)
        # Type only once the shell holds keyboard focus. A frame change alone is not
        # proof: on 2026-12-03 Chrome repainting counted as "the overview appeared", and
        # the app name was typed into Chrome's address bar and searched on Google.
        # Super toggles, and the overview's state can read wrong right after a window
        # appears (a fresh Chrome claims ACTIVE without focus), so press it at most twice
        # and type nothing unless the check passes.
        for _attempt in range(2):
            if self._overview_open():
                break
            seq = s.frame_seq
            self.op_key({"text": "super"})
            s.wait_change(seq, 3.0)
            end = time.monotonic() + 2.5
            while not self._overview_open() and time.monotonic() < end:
                s.pump(SLICE)
                yield
        if not self._overview_open():
            raise UseComputerError("the Activities overview did not open (an app still has "
                                   "focus), so nothing was typed; take a screenshot")
        s.wait_quiet(0.25, 1.5)
        # Search for the entry's own name, so the overview ranks that app first.
        self.op_type({"text": entry.name})
        s.pump(0.6)
        yield
        s.wait_quiet(0.25, 2.0)
        self.op_key({"text": "Return"})
        result = yield from self._which_opened(entry, before, 6.0, had)
        return result

    def _open_preset(self, name: str, preset: apps.Preset) -> Steps:
        before = self._active_app()
        entry = apps.Entry(preset.name, preset.desktop_id, preset.argv[0], preset.app_names)
        had = self._app_windows(entry)
        env = {**os.environ, **preset.env}
        subprocess.Popen(preset.argv, env=env, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        result = yield from self._which_opened(entry, before, preset.timeout, had)
        result["launched"] = " ".join(f"{k}={v}" for k, v in preset.env.items()) + " " + \
            " ".join(preset.argv)
        return result

    def _overview_open(self) -> bool:
        """The shell holds keyboard focus: its stage is ACTIVE and no app window is.

        gnome-shell does not mark its search entry FOCUSED, but its "Main stage" goes
        ACTIVE while the overview (or another shell grab) is up. Measured 2026-12-03.
        """
        shell = self.a11y.shell()
        if shell is None or self.a11y.active_frame() is not None:
            return False
        try:
            n = shell.get_child_count() or 0
            return any(self._has_state(shell.get_child_at_index(i), Atspi.StateType.ACTIVE)
                       for i in range(min(n, 10)))
        except Exception:
            return False

    def _active_app(self) -> tuple[str, str] | None:
        active = self.a11y.active_frame()
        if active is None:
            return None
        app, frame = active
        return (app.get_name() or "", frame.get_name() or "")

    def _app_windows(self, entry: apps.Entry) -> list[str]:
        return [w["title"] for w in self.a11y.windows() if entry.owns(w["app"])]

    def _which_opened(self, entry: apps.Entry, before: tuple[str, str] | None,
                      timeout: float, had: list[str] | None = None) -> Steps:
        """Wait until the entry's app has focus or a new window; say what actually opened.

        A window started without an activation token (a direct launch) can appear without
        getting focus on Wayland, so a new window of the app counts as opened too.
        """
        s = self.ensure()
        had = list(had or [])
        end = time.monotonic() + timeout
        now, new = None, []
        while time.monotonic() < end:
            s.pump(SLICE)
            yield
            now = self._active_app()
            if now is not None and entry.owns(now[0]):
                break
            new = [t for t in self._app_windows(entry) if t not in had]
            if new:
                break
        out: dict[str, Any] = {"app": entry.name, "desktop_id": entry.desktop_id,
                               "active": None if now is None else
                               {"app": now[0], "window": now[1]}}
        if now is not None and entry.owns(now[0]):
            out["done"] = f"opened {entry.name}: window {now[1]!r} (app {now[0]!r}) has focus"
        elif new:
            out["done"] = (f"opened {entry.name}: new window {new[0]!r}, but it does not have "
                           "focus; click it before typing")
        elif now is None:
            out["done"] = (f"launched {entry.name} ({entry.desktop_id}), but no window of it "
                           "appeared and nothing has focus; take a screenshot")
        else:
            out["done"] = (f"launched {entry.name} ({entry.desktop_id}), but the focused "
                           f"window belongs to {now[0]!r} ({now[1]!r}) and no window of "
                           f"{entry.name} appeared (it may expose no accessibility). "
                           "Take a screenshot")
        out["was_active"] = None if before is None else {"app": before[0], "window": before[1]}
        return out

    # ---- OCR -----------------------------------------------------------------

    def _ocr_image(self, region: list[float] | None, space: str) -> tuple[Image.Image, float,
                                                                          float, float]:
        """Crop at full resolution; returns image and the mapping back to shot space."""
        s = self.ensure()
        self._settle({})
        sc = self.screen
        pixels = s.frame().pixels
        if region:
            x0, y0 = sc.to_stream(region[0], region[1], space)
            x1, y1 = sc.to_stream(region[2], region[3], space)
        else:
            x0, y0, x1, y1 = 0.0, 0.0, float(sc.stream_w), float(sc.stream_h)
        fx0, fy0, fx1, fy1 = sc.rect_stream_to_frame(Rect(x0, y0, x1 - x0, y1 - y0))
        img = Image.fromarray(pixels[fy0:fy1, fx0:fx1])
        # frame px -> shot px
        k = sc.shot_scale / sc.frame_scale
        return img, k, x0 * sc.shot_scale, y0 * sc.shot_scale

    def _ocr_find(self, query: str, region: list[float] | None = None) -> list[tuple[str, Rect,
                                                                                   float]]:
        img, k, ox, oy = self._ocr_image(region, "shot")
        lines = ocr(img)
        return [(t, Rect(ox + r.x * k, oy + r.y * k, r.w * k, r.h * k), c)
                for t, r, c in find_text(lines, query)]

    def op_ocr(self, args: dict[str, Any]) -> dict[str, Any]:
        img, k, ox, oy = self._ocr_image(args.get("region"), args.get("space", "shot"))
        lines = ocr(img, args.get("lang"))
        min_conf = float(args.get("min_confidence", 40))
        out = []
        for ln in lines:
            if ln.conf < min_conf:
                continue
            r = ln.rect
            out.append({"text": ln.text, "confidence": round(ln.conf),
                        "box": Rect(ox + r.x * k, oy + r.y * k, r.w * k, r.h * k).as_list()})
        return {"lines": out}

    # ---- waiting -------------------------------------------------------------

    def op_wait(self, args: dict[str, Any]) -> Steps:
        seconds = min(float(args.get("duration", args.get("seconds", 1))), 30.0)
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if self.session is not None and self.session.alive:
                self.session.pump(min(left, SLICE))
            else:
                time.sleep(min(left, SLICE))
            yield
        return {"done": f"waited {seconds}s"}

    def op_wait_for(self, args: dict[str, Any]) -> Steps:
        timeout = min(float(args.get("timeout", 10)), 120.0)
        gone = bool(args.get("gone"))
        text, name, role = args.get("text"), args.get("name"), args.get("role")
        if not (text or name or args.get("screen_idle")):
            raise UseComputerError("give text (OCR), name (accessibility), or screen_idle")
        return self._wait_for(args, timeout, gone, text, name, role)

    def _wait_for(self, args: dict[str, Any], timeout: float, gone: bool, text: str | None,
                  name: str | None, role: str | None) -> Steps:
        s = self.ensure()
        end = time.monotonic() + timeout
        if args.get("screen_idle"):
            quiet = float(args.get("quiet", 0.5))
            while time.monotonic() < end:
                if s.wait_quiet(quiet, min(SLICE + quiet, end - time.monotonic())):
                    return {"met": True}
                yield
            return {"met": False}
        last_seq = -1
        while True:
            present = False
            if name:
                present = self._a11y_present(name, role, args.get("scope", "all"))
            elif text and s.frame_seq != last_seq:
                last_seq = s.frame_seq
                present = bool(self._ocr_find(text, args.get("region")))
            if present != gone:
                return {"met": True, "after": round(timeout - (end - time.monotonic()), 2)}
            if time.monotonic() > end:
                return {"met": False, "after": timeout}
            s.pump(0.3)
            yield

    def _a11y_present(self, name: str, role: str | None, scope: str) -> bool:
        q = name.casefold()
        try:
            frames = self._scope_frames(scope)
        except UseComputerError:
            return False
        for frame in frames:
            for acc in _iter_showing(frame, 3000):
                try:
                    if q in (acc.get_name() or "").casefold() and (
                            role is None or acc.get_role_name() == role):
                        return True
                except Exception:
                    continue
        return False

    # ---- clipboard / session -------------------------------------------------

    def op_clipboard_get(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"text": self.ensure().clipboard_get()}

    def op_clipboard_set(self, args: dict[str, Any]) -> dict[str, Any]:
        text = args.get("text")
        if text is None:
            raise UseComputerError("text is required")
        self.ensure().clipboard_set(str(text))
        return {"done": "clipboard set"}

    def op_stop(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.session is not None:
            self.session.stop()
            self.session = None
        self.owner = None
        return {"done": "session stopped; the screen-sharing indicator is gone"}

    def op_resume(self, args: dict[str, Any]) -> dict[str, Any]:
        self.revoked = False
        return {"done": "control may be taken again on the next action"}

    def op_launch(self, args: dict[str, Any]) -> dict[str, Any]:
        """Start a program directly (no GUI search). argv list, detached."""
        argv = args.get("argv")
        if not argv or not isinstance(argv, list):
            raise UseComputerError("argv (list) is required")
        proc = subprocess.Popen([str(a) for a in argv], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        return {"done": f"started pid {proc.pid}"}

    def op_batch(self, args: dict[str, Any]) -> Steps:
        actions = args.get("actions") or []
        client = args.get("_client", "anon")
        results = []
        for i, item in enumerate(actions):
            op = item.get("op")
            try:
                r = self.dispatch(op, item.get("args", {}), client)
                done: dict[str, Any] = (yield from r) if inspect.isgenerator(r) else r  # type: ignore[assignment]
                results.append({"op": op, **done})
            except UseComputerError as exc:
                results.append({"op": op, "error": str(exc)})
                return {"results": results, "stopped_at": i}
        return {"results": results}


def _q(s: str | None) -> str:
    return '"' + (s or "").replace('"', '\\"') + '"'
