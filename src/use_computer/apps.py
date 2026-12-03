"""Which app a name means, before anything is typed into the overview.

GNOME's overview runs the first result on Return, and when no *app* matches, the first
result is whatever a search provider offers. On 2026-12-03 open_app("Firefox") on a box
without Firefox hit Epiphany's "search the web" provider, opened Epiphany, and reported
success. So the name is resolved here first, with the same index the shell uses
(g_desktop_app_info_search), and an unmatched name is an error, not a guess.

Presets cover apps that need a non-default launch to be drivable at all (Chrome).
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from typing import Any

from . import UseComputerError


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.casefold())


@dataclass
class Entry:
    name: str
    desktop_id: str
    executable: str = ""
    # Accessibility app names known to belong to this app, beyond what the fields give.
    aliases: tuple[str, ...] = ()
    keys: set[str] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        stem = self.desktop_id.removesuffix(".desktop")
        cands = [self.name, stem, stem.rsplit(".", 1)[-1], os.path.basename(self.executable),
                 *self.aliases]
        self.keys = {k for c in cands if len(k := _norm(c)) >= 3}

    def owns(self, a11y_app_name: str) -> bool:
        """Does an AT-SPI application name plausibly belong to this app?"""
        n = _norm(a11y_app_name)
        if len(n) < 3:
            return False
        return any(n in k or k in n for k in self.keys)


@dataclass
class Preset:
    name: str
    desktop_id: str
    argv: list[str]
    env: dict[str, str]
    app_names: tuple[str, ...]
    timeout: float = 20.0


def _chrome() -> Preset | None:
    exe = shutil.which("google-chrome-stable") or shutil.which("google-chrome")
    if exe is None:
        return None
    # Each piece was found the hard way on a virtual desktop (2026-12-03):
    # - without the two env vars Chrome never registers on the AT-SPI bus, so
    #   read_screen, find and the secret-typing guard see nothing inside it;
    # - --force-renderer-accessibility exposes the web page itself, not just the frame;
    # - --password-store=basic avoids a GNOME keyring unlock dialog on start, into
    #   which an agent's next keystrokes would otherwise go;
    # - no --ozone-platform=x11: a virtual desktop has no Xwayland;
    # - a profile per desktop: Chrome is single-instance per profile, so a second launch
    #   with a profile already open elsewhere is forwarded to that instance and its window
    #   opens on THAT desktop. Tested: it popped a window onto another agent's desktop.
    from . import vd
    desktop = os.environ.get("USE_COMPUTER_DESKTOP") or "real"
    profile = vd.state_dir().parent / "chrome" / re.sub(r"[^A-Za-z0-9_.-]", "_", desktop)
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Preset(
        name="Google Chrome", desktop_id="google-chrome.desktop",
        argv=[exe, f"--user-data-dir={profile}", "--force-renderer-accessibility",
              "--password-store=basic", "--no-first-run", "--no-default-browser-check"],
        env={"ACCESSIBILITY_ENABLED": "1", "GNOME_ACCESSIBILITY": "1"},
        app_names=("Google Chrome", "chrome", "google-chrome"))


_PRESETS = {
    "chrome": _chrome, "googlechrome": _chrome, "googlechromestable": _chrome,
}


def preset_for(name: str) -> Preset | None:
    make = _PRESETS.get(_norm(name))
    return make() if make is not None else None


def _app_info(desktop_id: str) -> Any:
    import gi
    try:
        gi.require_version("GioUnix", "2.0")
        from gi.repository import GioUnix
        return GioUnix.DesktopAppInfo.new(desktop_id)
    except (ValueError, ImportError):
        from gi.repository import Gio
        return Gio.DesktopAppInfo.new(desktop_id)


def _search(name: str) -> Any:
    import gi
    try:
        gi.require_version("GioUnix", "2.0")
        from gi.repository import GioUnix
        return GioUnix.DesktopAppInfo.search(name)
    except (ValueError, ImportError, AttributeError):
        from gi.repository import Gio
        return Gio.DesktopAppInfo.search(name)


def match(name: str) -> Entry:
    """The installed app GNOME's search ranks first for `name`; error if there is none."""
    for group in _search(name):
        for desktop_id in group:
            info = _app_info(desktop_id)
            if info is None or info.get_nodisplay() or not info.should_show():
                continue
            return Entry(info.get_name() or desktop_id, desktop_id,
                         info.get_executable() or "")
    raise UseComputerError(
        f"no installed app matches {name!r}, so nothing was opened (GNOME would have run "
        "whatever search result came first). Check the name, or launch the program directly"
        + ("; for Chrome use open_app('chrome')" if _norm(name) in {"firefox", "browser"}
           and preset_for("chrome") else ""))
