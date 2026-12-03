"""A single-use web page that hands control of a desktop to the user: tap to click.

For what an agent must not do itself but cannot route around, a CAPTCHA above all:
the user opens the link on their phone, sees the desktop, taps where they would click,
types short non-secret text if needed, and presses Done. The agent polls the handoff's
status and carries on once it says done.

Merged from polikompas-manager's tools/tapview.py (2026-12-03), which Bogdan used from
his phone to solve an Instagram reCAPTCHA. Differences: it ends itself (Done button,
timeout, or the agent's stop) instead of running until killed; it goes through the
caller's daemon connection and lease instead of spawning a CLI per tap; it can type
and press a few keys; screenshots are small JPEGs and the next one is only requested
after the last one loaded, so a slow relayed link never piles up requests.

Same exposure model as secretpage: tailnet IP by default, 192-bit token in the path,
every other path a bare 404, link dead after Done or the timeout.
"""

from __future__ import annotations

import base64
import html
import secrets
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from .secretpage import _qr, default_host

Call = Callable[..., dict[str, Any]]
KEYS = {"Return": "Enter", "Tab": "Tab", "BackSpace": "Backspace", "Escape": "Esc"}
MAX_TEXT = 500
SHOT_ARGS = {"format": "jpeg", "quality": 60, "settle": False}

_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Control the agent's desktop</title><style>
:root{--bg:#f6f6f4;--fg:#1b1b1b;--muted:#6b6b6b;--card:#fff;--line:#d9d9d4;--accent:#2f5d50;--bad:#a33}
@media (prefers-color-scheme:dark){:root{--bg:#151615;--fg:#ececea;--muted:#9a9a96;--card:#1e201f;--line:#333;--accent:#7fbfa9;--bad:#e88}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:12px 16px 24px;box-sizing:border-box}
h1{font-size:17px;margin:0 0 2px}.muted{color:var(--muted);font-size:13px;margin:0 0 8px}
.prompt{margin:0 0 10px}
#shot{width:100%;display:block;border:1px solid var(--line);border-radius:8px;touch-action:manipulation;
min-height:80px;background:var(--card);cursor:crosshair}
#status{min-height:1.4em;margin:8px 0;font-size:14px}.bad{color:var(--bad)}
.row{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}
input[type=text]{flex:1 1 200px;min-width:0;font:inherit;padding:9px 11px;border-radius:8px;
border:1px solid var(--line);background:var(--card);color:var(--fg)}
button{font:inherit;padding:9px 14px;border-radius:8px;border:1px solid var(--line);
background:var(--card);color:var(--fg);cursor:pointer}
button.primary{background:var(--accent);color:var(--bg);border:0;font-weight:600}
label{font-size:14px;color:var(--muted);align-self:center}
</style></head><body><main>
<h1>Control the agent's desktop</h1><p class="muted">__WHERE__</p>
<p class="prompt">__PROMPT__</p>
<img id="shot" alt="Loading the screen of the desktop...">
<p id="status" aria-live="polite">Tap the picture to click there.</p>
<form id="typeform" class="row" autocomplete="off">
<input type="text" id="text" maxlength="__MAX__" placeholder="Text to type (not for passwords)"
 autocomplete="off" autocapitalize="off" spellcheck="false">
<label><input type="checkbox" id="enter"> Enter after</label>
<button type="submit">Type</button></form>
<div class="row">__KEYS__</div>
<div class="row"><button class="primary" id="done">Done: give control back to the agent</button></div>
<p class="muted">Single use. Closes when you press Done or after __MIN__ minutes.</p>
</main><script>
const T=location.pathname, img=document.getElementById('shot'), st=document.getElementById('status');
let n=0, closed=false, timer=null;
function say(t,bad){st.textContent=t;st.className=bad?'bad':''}
function next(ms){clearTimeout(timer);if(!closed)timer=setTimeout(()=>{img.src=T+'/shot?n='+(++n)},ms)}
img.onload=()=>next(1500);
img.onerror=()=>{if(!closed){say('Screenshot failed; retrying...',true);next(3000)}};
async function post(path,body){
  const r=await fetch(T+path,{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},
    body:new URLSearchParams(body)});
  const t=await r.text();
  if(r.status===410){closed=true;say(t||'This link is closed.',true);return}
  say(t,!r.ok);next(400);
}
img.addEventListener('click',e=>{
  if(closed||!img.naturalWidth)return;
  const b=img.getBoundingClientRect();
  const x=Math.round((e.clientX-b.left)*img.naturalWidth/b.width);
  const y=Math.round((e.clientY-b.top)*img.naturalHeight/b.height);
  say('Clicking '+x+','+y+'...');post('/click',{x,y});
});
document.getElementById('typeform').addEventListener('submit',e=>{
  e.preventDefault();const f=document.getElementById('text');
  if(!f.value)return;say('Typing...');
  post('/type',{text:f.value,enter:document.getElementById('enter').checked?'1':''});f.value='';
});
document.querySelectorAll('[data-key]').forEach(b=>b.addEventListener('click',()=>post('/key',{key:b.dataset.key})));
document.getElementById('done').addEventListener('click',async()=>{
  await post('/done',{});closed=true;clearTimeout(timer);
});
next(0);
</script></body></html>"""


def _stderr(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def serve(prompt: str, where: str, call: Call, host: str | None = None, port: int = 0,
          timeout: float = 900.0, qr_path: Path | None = None,
          log: Callable[[str], None] = _stderr, stop: threading.Event | None = None) -> str:
    """Serve the control page until Done ("done"), the timeout ("timeout"), or `stop`
    ("stopped"). Prints `open: <url>` as its first log line, like secretpage."""
    host = host or default_host()
    token = secrets.token_urlsafe(24)
    state: dict[str, Any] = {"end": None, "actions": 0}
    act_lock = threading.Lock()
    esc = html.escape
    keys = "".join(f'<button type="button" data-key="{k}">{label}</button>'
                   for k, label in KEYS.items())
    body = (_PAGE.replace("__WHERE__", esc(f"archserver - {where}"))
            .replace("__PROMPT__", esc(prompt)).replace("__KEYS__", keys)
            .replace("__MAX__", str(MAX_TEXT)).replace("__MIN__", f"{timeout / 60:g}")
            .encode())

    def act(what: str, fields: dict[str, str]) -> tuple[int, str]:
        if what == "done":
            state["end"] = "done"
            log("done: the user handed control back")
            return 200, "Control is back with the agent. You can close this page."
        if what == "click":
            try:
                x, y = float(fields["x"]), float(fields["y"])
            except (KeyError, ValueError):
                return 400, "bad coordinates"
            call("click", coordinate=[x, y], button="left", count=1)
            log(f"clicked {x:.0f},{y:.0f}")
            return 200, f"Clicked {x:.0f},{y:.0f}."
        if what == "type":
            text = fields.get("text", "")[:MAX_TEXT]
            if not text:
                return 400, "nothing to type"
            call("type", text=text)
            if fields.get("enter"):
                call("key", text="Return")
            # Length only: someone may type a password here despite the label.
            log(f"typed {len(text)} characters" + (" + Enter" if fields.get("enter") else ""))
            return 200, f"Typed {len(text)} characters."
        if what == "key":
            k = fields.get("key", "")
            if k not in KEYS:
                return 400, "unknown key"
            call("key", text=k)
            log(f"pressed {k}")
            return 200, f"Pressed {KEYS[k]}."
        return 404, ""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a: object) -> None:
            pass

        def _send(self, code: int, data: bytes, ctype: str = "text/plain; charset=utf-8"
                  ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _route(self) -> str | None:
            """The sub-path after the token, or None (after a 404/410 was sent)."""
            path = self.path.split("?")[0]
            prefix = f"/{token}"
            head, sub = path[:len(prefix)], path[len(prefix):]
            if not secrets.compare_digest(head, prefix) or (sub and not sub.startswith("/")):
                self._send(404, b"")
                return None
            if state["end"] is not None:
                self._send(410, b"This link is closed.")
                return None
            return sub

        def do_GET(self) -> None:
            sub = self._route()
            if sub is None:
                return
            if sub == "":
                self._send(200, body, "text/html; charset=utf-8")
            elif sub == "/shot":
                try:
                    shot = call("screenshot", **SHOT_ARGS)
                    self._send(200, base64.b64decode(shot["image"]), shot["mime"])
                except Exception as exc:  # noqa: BLE001 -- the page keeps working without it
                    self._send(503, f"screenshot unavailable: {exc}".encode())
            else:
                self._send(404, b"")

        def do_POST(self) -> None:
            sub = self._route()
            if sub is None:
                return
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            raw = parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
            fields = {k: v[0] for k, v in raw.items()}
            with act_lock:  # one action at a time; a double tap must not interleave
                if state["end"] is not None:
                    self._send(410, b"This link is closed.")
                    return
                try:
                    code, msg = act(sub.lstrip("/"), fields)
                except Exception as exc:  # noqa: BLE001 -- report to the user, keep the page alive
                    code, msg = 409, f"Failed: {exc}"
                    log(f"action failed: {exc}")
                state["actions"] += 1
            self._send(code, msg.encode())

    srv = ThreadingHTTPServer((host, port), Handler)
    url_host = f"[{host}]" if ":" in host else host
    url = f"http://{url_host}:{srv.server_address[1]}/{token}"
    log(f"open: {url}")
    if qr_path is not None:
        term = _qr(url, qr_path)
        log(f"qr: {qr_path}" if term is not None else "qr: unavailable (install qrencode)")
        if term is not None:
            log(term)
    log(f"(control handoff, single use, {timeout / 60:g} min)")
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    end = time.monotonic() + timeout
    try:
        while state["end"] is None:
            if stop is not None and stop.is_set():
                state["end"] = "stopped"
                log("stopped by the agent; link closed")
            elif time.monotonic() >= end:
                state["end"] = "timeout"
                log("timed out; link closed")
            else:
                time.sleep(0.2)
        time.sleep(0.5)  # let the final response flush before the socket closes
    finally:
        srv.shutdown()
        srv.server_close()
        if qr_path is not None:
            qr_path.unlink(missing_ok=True)
    return str(state["end"])
