"""X0398: version.txt may hold the APK's whole-number versionCode (10502); the phone offer is its dotted name (1.5.2),
so the console and the Hub compare it with the phone's versionName. A dotted text is passed through."""
import pytest

from spoolwarden import config, hub_view
from spoolwarden.setup_console import device_tab


@pytest.mark.parametrize("text, want", [("10502", "1.5.2"), ("20000", "2.0.0"), ("1.5.2", "1.5.2"), ("", None)])
@pytest.mark.parametrize("offer", [hub_view._phone_offer, device_tab._phone_offer], ids=["hub", "console"])
def test_the_phone_offer_is_a_version_name(tmp_path, monkeypatch, text, want, offer):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "version.txt").write_text(text + "\n", encoding="utf-8")
    monkeypatch.setattr(config, "paths", lambda: type("P", (), {"opt": tmp_path})())
    assert offer() == want
    assert (tmp_path / "app" / "version.txt").read_text(encoding="utf-8") == text + "\n"
