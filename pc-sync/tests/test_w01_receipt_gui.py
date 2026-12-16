"""Configure Slicer Sync must offer recovery without silently discarding a report."""

import sys
from unittest.mock import MagicMock

from sw_sync import config_gui, sync_io
from test_w01_receipt_pause import env, rejected  # noqa: F401


def test_banner_offers_retry_and_requires_confirmation_to_dismiss(rejected, monkeypatch):
    _, _, dirs, _ = rejected
    saved = sync_io.load_state(dirs)
    tk = MagicMock()
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    monkeypatch.setattr(config_gui.ConfigWindow, "_build_list", lambda self, parent: None)
    tk.Tk.return_value.after.side_effect = lambda delay, fn, *args: fn(*args)
    threads = MagicMock()
    threads.Thread.side_effect = lambda target, daemon: MagicMock(start=target)
    monkeypatch.setattr(config_gui, "threading", threads)

    window = config_gui.ConfigWindow(config_gui.ConfigController(dirs))
    window.refresh_status_banner()
    actions = {call.kwargs["text"].lower(): call.kwargs["command"]
               for call in tk.ttk.Button.call_args_list}
    assert callable(actions.get("retry report"))
    assert callable(actions.get("dismiss report"))

    confirm = tk.messagebox.askyesno
    confirm.side_effect = [False, True]
    actions["dismiss report"]()
    confirm.assert_called_once()
    assert sync_io.load_state(dirs) == saved

    actions["dismiss report"]()
    assert confirm.call_count == 2
    after = sync_io.load_state(dirs)
    assert "report" not in after
    for key in ("installed", "live_owed", "orca_live_owed"):
        assert after[key] == saved[key]