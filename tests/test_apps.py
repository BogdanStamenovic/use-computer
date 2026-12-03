"""open_app's name resolution: an unknown name is an error, never a guess."""

import pytest

from use_computer import UseComputerError, apps


def test_unknown_app_is_refused(monkeypatch):
    monkeypatch.setattr(apps, "_search", lambda name: [])
    with pytest.raises(UseComputerError, match="no installed app matches 'Firefox'"):
        apps.match("Firefox")


def test_entry_owns_its_accessibility_names():
    e = apps.Entry("Text Editor", "org.gnome.TextEditor.desktop", "gnome-text-editor")
    assert e.owns("gnome-text-editor")
    assert not e.owns("epiphany")
    web = apps.Entry("Web", "org.gnome.Epiphany.desktop", "epiphany")
    assert web.owns("epiphany") and not web.owns("Google Chrome")


def test_chrome_preset_has_the_flags_that_make_it_drivable(monkeypatch, tmp_path):
    monkeypatch.setattr(apps.shutil, "which", lambda n: "/usr/bin/" + n)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("USE_COMPUTER_DESKTOP", "ucfix")
    p = apps.preset_for("Google Chrome")
    assert p is not None
    assert p.env == {"ACCESSIBILITY_ENABLED": "1", "GNOME_ACCESSIBILITY": "1"}
    assert "--force-renderer-accessibility" in p.argv and "--password-store=basic" in p.argv
    assert not any("ozone" in a for a in p.argv)
    # A profile per desktop, so a launch is never forwarded to another desktop's Chrome.
    assert any(a.endswith("/chrome/ucfix") and a.startswith("--user-data-dir=") for a in p.argv)
    assert apps.preset_for("Files") is None
