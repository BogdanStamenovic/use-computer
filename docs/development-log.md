# Development log

What was tried while building use-computer, in order, including the dead ends. Machine:
Arch Linux, GNOME Shell 50.4 on Wayland, mutter 50.4, Python 3.14, i7-1265U, 1920x1080.

## 1. Picking the input and capture route

- `xdotool`, `wtype`, `ydotool`, `grim`: not installed, and the first two don't work on
  GNOME Wayland anyway (xdotool only reaches XWayland windows, wtype needs the wlroots
  virtual-keyboard protocol, grim needs wlr-screencopy). `/dev/uinput` is root-only.
- `org.gnome.Shell.Screenshot.Screenshot`: **AccessDenied** ("Screenshot is not allowed"),
  as expected since GNOME 41 allowlists callers.
- `org.gnome.Shell.Introspect.GetWindows`: **AccessDenied** too. No window list or geometry
  API for outside callers.
- `org.gnome.Mutter.RemoteDesktop` + `org.gnome.Mutter.ScreenCast`: work with no dialog.
  Spike: session → `RecordMonitor("")` → `PipeWireStreamAdded` in 22 ms → first frame through
  `pipewiresrc` 41 ms later, and `NotifyPointerMotionAbsolute` put the cursor exactly at the
  center. Chosen.

## 2. Accessibility coordinates on Wayland

- GTK4 reports every element's SCREEN extents at (0, 0); WINDOW extents are correct.
- GNOME Shell's own AT-SPI tree lists `Wayland window` actors with real screen rectangles,
  but those include client-side shadows. For a 600x400 GTK4 window the actor was 628x429.
- Clicked a known point in a test window and read the app's logged local coordinate to get
  ground truth: shadow is 14 px left, 12 px top (and so 17 px bottom). Asymmetric, so it
  can't be derived from sizes. → `locate.py` edge-strength search.
- `Atspi.Component.grab_focus()` on a GTK4 entry: `atspi_error (1)`. GTK4 doesn't implement
  it, so focusing a field means clicking it.

## 3. Typing non-ASCII

- `NotifyKeyboardKeysym` with Latin-1 / Unicode keysyms for `šđčćž` and Cyrillic: silently
  dropped. ASCII worked. Mutter only maps keysyms present in the active layout.
- Legacy Latin-2 keysyms (`0x1a9` = š …): also dropped.
- `SetKeymapLayoutIndex(2)` to switch to the user's `rs+latin` layout: **"Invalid current
  keymap (0)"**. It only works on a keymap the session installed via `SetKeymap`, and that
  would replace the seat's keymap for the physical keyboard too. Rejected. It also wouldn't
  cover Cyrillic, which isn't configured.
- `wl-copy` + Ctrl+V: rejected as the primary path because on GNOME wl-copy briefly maps its
  own surface to get focus, which can steal focus from the field being typed into.
- **Chosen:** Mutter's own selection API (`SetSelection` / `SelectionTransfer` /
  `SelectionWrite`) + Ctrl+V (Ctrl+Shift+V in terminals), previous clipboard restored,
  handed to `wl-copy` when the session ends so it survives. Verified:
  `Hi šđčćž Ћирилица + done` arrives intact.

## 4. Test isolation: a headless GNOME Shell — and an incident

- Goal: develop without moving the user's real mouse while they work.
- First attempt: `dbus-run-session -- gnome-shell --headless --virtual-monitor 1920x1080`
  with the real `XDG_RUNTIME_DIR`. RemoteDesktop/ScreenCast worked on the private bus.
- **Incident:** AT-SPI registry activation from the private bus failed ("unit failed",
  handed to the real systemd user instance). Worse, that run spawned a second
  `at-spi-bus-launcher` that **overwrote the real `/run/user/1000/at-spi/bus` socket**, plus
  17 orphaned GNOME services (gvfsd, portals, dconf-service, evolution, goa). The orphaned
  `xdg-document-portal` held the only `/run/user/1000/doc` FUSE mount. New apps on the real
  desktop lost accessibility.
- Verified in the headless shell first that GNOME Shell survives losing its a11y bus, then
  repaired: killed the orphans (identified by `DBUS_SESSION_BUS_ADDRESS=/tmp/dbus-…` in their
  environment), `systemctl --user restart at-spi-dbus-bus.service` (new socket `bus_0`;
  gnome-shell and GTK apps re-registered), removed the dead socket file, re-activated the
  real document portal via `GetMountPoint`.
- Fix: private `XDG_RUNTIME_DIR` with only `pipewire-0` symlinked in, `at-spi-bus-launcher`
  and `at-spi2-registryd` started directly, registry before the shell.
- Twice `pkill -f PATTERN` / `pgrep -f PATTERN` matched the shell running the command and
  killed it (exit 144). The stop script matches on process environment instead.
- Remaining limitation: the headless GNOME Shell never registers itself with AT-SPI, so
  window-origin resolution can't be exercised headless. It also logs "Will monitor session N"
  for the real login session, so runs are kept short.

## 5. Bugs found by end-to-end runs

- Clicks "missed" in the headless shell: they didn't. The shell starts in the Activities
  overview and an earlier click had opened the calendar popup. Tests now activate the window
  first.
- `Atspi.Action.get_name(i)` returns `""`; the deprecated `get_action_name(i)` works.
- GTK4 labels expose `link.open` (noise); GTK4 check boxes expose no action at all.
  `form_input` falls back to a real click.
- `verified` was always `null`: `acc.get_text_iface().get_text(0, n)` resolves to the
  deprecated `Accessible.get_text()` (0 args) in PyGObject. Interface methods are now called
  unbound, `Atspi.Text.get_text(acc, 0, n)`. This also fixed field values in the tree.
- Suspected a stale libatspi cache in the long-lived daemon. Tested names and focus states
  after changes: both fresh. Not the cause, no change made.

## 6. OCR tuning (1920x1080 GNOME frame)

| upscale | psm | time | result |
|---|---|---|---|
| 1.0 | 11 | 0.46 s | "Press:", "41", "En:" (unusable) |
| 1.5 | 11 | 0.65 s | mostly right |
| 2.0 | 11 | 0.68 s | all labels right |
| 3.0 | 11 | 1.10 s | same as 2.0 |

Chose 2x (3x for regions ≤ 600 px), sparse-text mode.

## 7. Whisper

- faster-whisper 1.2.1 / CTranslate2 4.8.2 install fine on Python 3.14.
- large-v3-turbo CTranslate2 download is **1.6 GB** (fp16 on disk; int8 at load), not the
  800 MB first estimated. RAM ~2.1 GB during transcription.
- espeak-ng English, 6.9 s: word-perfect, 14.9 s. Beam 1 vs 5 makes no difference; 4 → 12
  threads: 23 s → 16 s. The floor comes from Whisper's fixed 30 s window.
- 62 s of speech: 62 s to transcribe, 9/9 sentences correct → ~1x real time on long audio.
- espeak-ng Serbian: auto-detected as Italian; with `language="sr"` mostly right. espeak's
  Serbian voice is barely intelligible, so this says little about real Serbian speech.
- `pw-record -P '{ stream.capture.sink=true }'` captures the default output's monitor
  (what the speakers play) without a microphone.

## 8. Promoting the test harness into virtual desktops

The headless shell from §4 turned out to be the whole feature: driving it needed **no new
control code at all**. `daemon.socket_path()` already hashes `DBUS_SESSION_BUS_ADDRESS` into
the socket name, so a client whose env points at another bus transparently gets its own
daemon, Mutter session and control lease. First run against a fresh headless shell — windows,
screenshot, launching an app through the Activities search — worked unmodified. What was left
was lifecycle, a viewer, and four bugs that only showed up by running it.

**Teardown is the hard part.** Four separate traps, all found by running it, none by reading:

1. **FUSE mounts outlive the shell.** xdg-document-portal and gvfsd leave `doc/` and `gvfs/`
   mounted inside the runtime dir; `rm -rf` fails with "Operation not permitted" / "Device or
   resource busy" forever after. Teardown must `fusermount3 -u` both first.
2. **Killing by name nearly repeated the §4 incident.** A `pkill -f at-spi2-registryd` during
   cleanup would have taken down the *real* desktop's accessibility bus. Only the process
   group is ever signalled now, and `_killpg` refuses pgid ≤ 1 and our own group.
3. **`alive` was the wrong thing to wait on.** It checks the bus socket, which disappears the
   moment dbus-daemon dies — so the desktop looked dead while gnome-shell was still running,
   and the SIGKILL escalation never fired. Every `vd stop` left an orphaned shell. Waiting on
   the process group instead fixed it.
4. **A stale state file must never delete an arbitrary directory.** `_teardown_runtime`
   refuses any path whose name is not `use-computer-vd-*`, with a test for it.

**The viewer must not join the desktop it watches.** The obvious implementation — set
`DBUS_SESSION_BUS_ADDRESS` in `os.environ` and open a GTK window — works, and is wrong: GTK
then resolves the *accessibility* bus on the watched desktop too, so the viewer window, drawn
on the real screen, appeared in the virtual desktop's own `windows` list. An agent working
there would see a phantom window and could try to click it. `RemoteSession` now takes an
explicit `bus_address`, and the viewer never touches its environment.

**Ctrl-C did nothing** in the GTK viewer: Python's signal handler never runs while GLib owns
the main loop. `GLib.unix_signal_add` fixed it.

**Frames.** Both viewers share one `RemoteSession` rather than opening a second `pipewiresrc`
on Mutter's node — no second consumer, no duplicated pipeline, and it reuses the frame path
the daemon already proves out. Feeding `gtk4paintablesink` directly also produced a
`gst_video_frame_map_id: assertion 'info->finfo->format == meta->format' failed` warning;
going through `session.frame()` → `Gdk.MemoryTexture` avoids the negotiation entirely.

**Terminal output sizes** (full 1600x900 frame, chafa 1.18.2): kitty protocol ~2 MB, sixel
~342 KB, symbols ~1.7 KB. Symbols is what makes `watch --tty` usable over SSH.

**Headless hosts work.** On an Arch box at `multi-user.target` with no desktop session at all:
shell started, ScreenCast v4 and RemoteDesktop v1 both answered, gnome-text-editor launched,
frame captured. Mutter logged `Created gbm renderer for '/dev/dri/renderD128'` and obtained a
high-priority EGL context, i.e. it rendered on the GPU rather than llvmpipe. The only errors
were GDM registration failures (`No display available`), which are cosmetic.

## 9. The 2026-12-03 handoff night, and the control handoff

Bogdan tried to type an Instagram password from his iPhone into desktop `polikompas`
(01:48–02:00Z). Five separate failures; all reproduced or measured on a private desktop
`ucfix` with `tests/e2e/harness.py`, never on an agent's desktop.

**1. The page queued behind the agent's own wait_for.** Two layers, not one: the daemon ran
each op to completion on its one thread, *and* the MCP server sent every tool call (the
handoff page's screenshot and typing included) through one socket under one lock. Measured
with `tests/e2e/handoff_latency.py` (agent calls `wait_for(timeout=40)`, 1.5 s later starts a
handoff, then GET + POST):

| | handoff start | page GET | screenshot | POST (type) | wait_for |
|---|---|---|---|---|---|
| before (4126ae9), 2 runs | 0.35 s | 38.3 s | inlined in the GET | 37.9 s | 40 s |
| after, 5 runs | 0.7–2.9 s | 0.01 s | 0.58–2.1 s | 0.88–3.3 s | 40.0–40.4 s, unchanged |

The three options in the brief, judged on that measurement: *slices* (chosen) bring the page
to one OCR pass of latency and leave the wait intact; *handoff ops jumping the queue* has no
queue to jump on a single thread (it needs the same interleaving underneath); *refusing
blocking ops while a handoff is pending* would also give ~0 latency but breaks the agent's
legitimate wait and needs the daemon to know about handoffs that live in another process.
Waiting ops are now generators that yield every slice (`SLICE = 0.25 s` plus whatever one
OCR or a11y check costs); the daemon resumes them round-robin and serves other connections in
between. Ops on one connection still run in order. The handoff got its own connection, and
the page renders without a screenshot, which the browser fetches from `<token>/shot`.
The old page inlined the screenshot as a base64 JPEG at q82 (page ~56 KB here, more for a busy
screen); now the page is ~2 KB and the separate JPEG at q60 ~26 KB. Side finding: in one before-run the old POST said "typed" and nothing reached
the field; secret typing now reports `landed` from the field's length (never its content).

**2. `open_app("Firefox")` opened Epiphany.** `Gio.DesktopAppInfo.search("Firefox")` returns
`[]` on this box; the overview's first result was Epiphany's "search the web" provider. Names
are now resolved against that index first. While testing, a second flaw showed: Super did not
open the overview (a fresh Chrome window had just appeared), the frame-change wait passed on
Chrome's repaint, and "Settings" went into Chrome's address bar as a Google search. gnome-shell
never marks its search entry FOCUSED over AT-SPI, but its `Main stage` frame goes ACTIVE (and
no app frame is) while the overview is up; open_app now types only in that state, pressing
Super at most twice.

**3. Chrome** needs `ACCESSIBILITY_ENABLED=1 GNOME_ACCESSIBILITY=1`,
`--force-renderer-accessibility`, `--password-store=basic`, no `--ozone-platform=x11`. Testing
the preset found a fourth requirement: a profile per desktop. With the default profile the
launch was forwarded to a Chrome another agent (polikompas-legal) had running on the default
profile on its own desktop. Its window was not mine after all (both owners checked), but the
forwarding is real. Chrome's windows also appear *without focus* on a virtual desktop (direct
launch, no activation token), so open_app counts a new window of the app as opened and says
it lacks focus.

**4. The passkey popup.** Handled by remembering the field (`secret_target` op) at start.
Tested: focus moved to another field of the same window → the secret landed in the password
field (12 chars), the other field untouched. Another app's window in front → refused, nothing
typed anywhere (`find` for the dummy string: no hit). The second case is the honest limit.

**5. Keyring prompt.** Reproduced with a real unlock prompt (Secret Service `Unlock` +
`Prompt` on one D-Bus connection; with two `gdbus` calls the prompt object is already gone):
plain `type` refused and the prompt's field stayed empty. The old code's behaviour was *not*
re-run against it, since that would be a real wrong-password attempt on the login keyring.

**Merged tapview.py as `handoff --control`.** The original ran until killed; its user's
`pkill -f tapview` matched the caller's own shell. This session's `pkill -f` on a Chrome
profile path did exactly the same (exit 144) — use `pgrep -f "[c]hrome/..."` and kill by pid.

**Found while verifying the update: PipeWire links chained through another desktop.**
`vd_shell.sh` linked the new desktop's `pipewire-0` to `$XDG_RUNTIME_DIR/pipewire-0` of the
process starting it. Started from a process already pointed at a virtual desktop (an MCP
server inside `agent`, or a CLI call with `--desktop`), that is the *other desktop's* link,
and it dies when that desktop is reaped: every later capture fails with "Couldn't connect
pipewire context". At the time, `polikompas` linked through `agent`'s runtime dir. The
script now links the final target (`readlink -f`, falling back to `/run/user/UID`). Chain test:
start `ucfix2` with `XDG_RUNTIME_DIR` pointing at `ucfix`, stop `ucfix`, screenshot `ucfix2`: ok.
