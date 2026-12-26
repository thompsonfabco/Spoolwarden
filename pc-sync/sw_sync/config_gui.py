"""Tkinter configuration GUI and controller for sw_sync slicer paths."""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from sw_sync import paths_config, store, studio, sync, sync_io

_KIND_LABELS = {
    "bambu": "Bambu Studio",
    "orca": "Orca Slicer",
    "orca_install": "Orca Install",
}
_LABEL_TO_KIND = {v: k for k, v in _KIND_LABELS.items()}
_BASE_TITLE = "Spoolwarden Slicer Sync — Configuration"
BROWSER_SIGNIN_LABEL = "Sign in with browser"


@dataclass(frozen=True)
class FormFieldSpec:
    """Declarative descriptor for a labeled form row in a modal dialog."""

    key: str
    label: str
    widget: str  # "combobox", "entry", "password", or "path"
    width: int = 42
    required: bool = False


_ENTRY_FORM_FIELDS: tuple[FormFieldSpec, ...] = (
    FormFieldSpec(key="kind", label="Kind:", widget="combobox", width=24, required=True),
    FormFieldSpec(key="label", label="Label:", widget="entry", width=42, required=False),
    FormFieldSpec(key="path", label="Path:", widget="path", width=42, required=True),
)

_AUTH_FORM_FIELDS: tuple[FormFieldSpec, ...] = (
    FormFieldSpec(key="username", label="Username:", widget="entry", width=28, required=True),
    FormFieldSpec(key="password", label="Password:", widget="password", width=28, required=True),
)


def _cli():
    """The CLI module (sw_sync/__main__.py), for its commands. In spoolwarden-sync.exe that file is the running script
    (`__main__`, marked SW_SYNC_CLI), not a submodule of the package, so `config` reuses it. Anywhere else the dotted
    import loads it: the form PyInstaller follows (task_entry.py uses it too) and the one the spec names for the config
    exe; `from sw_sync import __main__` was not collected there (RTA-X0008)."""
    running = sys.modules.get("__main__")
    if getattr(running, "SW_SYNC_CLI", False):
        return running
    import sw_sync.__main__ as cli
    return cli


def _format_auth_error(exc: Exception) -> str:
    """Format an authentication exception into a user-facing error message."""
    from sw_sync import client

    if isinstance(exc, client.ApiError):
        if exc.is_db_unavailable:
            return exc.message or client.ENT_DB_UNAVAILABLE_MSG
        if exc.code == "admins_local_only":
            return exc.message or "Administrator accounts must sign in with a local account."
        if exc.code == "mfa_required":
            return exc.message or "Multi-factor authentication code required."
        if exc.code == "password_change_required":
            return exc.message or "You must change your password before signing in."
        return exc.message or str(exc)
    return str(exc)


class ConfigController:
    """Headless-testable controller for loading, editing, and saving slicer path entries."""

    def __init__(
        self,
        dirs: store.AppDirs,
        appdata: Path | None = None,
        *,
        layout=None,
        program_files=None,
        registry=None,
    ):
        self.dirs = dirs
        self.appdata = appdata
        self.layout = layout
        self.program_files = program_files
        self.registry = registry
        self.entries: list[paths_config.SlicerEntry] = []

    def load(self) -> list[paths_config.SlicerEntry]:
        """Load saved slicer paths, or auto-detect them when none are saved yet."""
        loaded = paths_config.load_slicer_paths(self.dirs)
        if loaded:
            self.entries = loaded
        else:
            self.entries = paths_config.detect_slicer_paths(
                self.appdata,
                layout=self.layout,
                program_files=self.program_files,
                registry=self.registry,
            )
        return self.entries

    def autodetect(self) -> int:
        """Detect slicer paths and merge any newly discovered entries; return count added."""
        detected = paths_config.detect_slicer_paths(
            self.appdata,
            layout=self.layout,
            program_files=self.program_files,
            registry=self.registry,
        )
        merged = paths_config.merge_detected(self.entries, detected)
        added = len(merged) - len(self.entries)
        self.entries = merged
        return added

    def set_enabled(self, index: int, enabled: bool) -> None:
        """Set the enabled state of the entry at `index`."""
        self.entries[index].enabled = bool(enabled)

    def toggle(self, index: int) -> bool:
        """Toggle the enabled state of the entry at `index` and return its new value."""
        self.entries[index].enabled = not self.entries[index].enabled
        return self.entries[index].enabled

    def modify(
        self,
        index: int,
        path: str,
        *,
        kind: str | None = None,
        label: str | None = None,
    ) -> None:
        """Update the path (and optionally kind/label) of the entry at `index`."""
        entry = self.entries[index]
        if kind is not None:
            if kind not in paths_config.VALID_KINDS:
                raise ValueError(f"invalid slicer kind {kind!r}; expected one of {', '.join(paths_config.VALID_KINDS)}")
            entry.kind = kind
        clean_path = str(path).strip()
        if not clean_path:
            raise ValueError("slicer entry path must not be empty")
        entry.path = clean_path
        if label is not None:
            clean_label = str(label).strip()
            entry.label = clean_label or Path(clean_path).name or _KIND_LABELS[entry.kind]
        entry.custom = True

    def add(
        self,
        kind: str,
        path: str,
        *,
        label: str | None = None,
        enabled: bool = True,
    ) -> paths_config.SlicerEntry:
        """Append a new custom slicer entry and return it."""
        if kind not in paths_config.VALID_KINDS:
            raise ValueError(f"invalid slicer kind {kind!r}; expected one of {', '.join(paths_config.VALID_KINDS)}")
        clean_path = str(path).strip()
        if not clean_path:
            raise ValueError("slicer entry path must not be empty")
        clean_label = str(label).strip() if label is not None else ""
        if not clean_label:
            clean_label = Path(clean_path).name or _KIND_LABELS[kind]
        entry = paths_config.SlicerEntry(
            kind=kind,
            label=clean_label,
            path=clean_path,
            enabled=bool(enabled),
            custom=True,
        )
        self.entries.append(entry)
        return entry

    def remove(self, index: int) -> paths_config.SlicerEntry:
        """Remove and return the entry at `index`."""
        return self.entries.pop(index)

    def save(self) -> dict:
        """Persist current slicer entries to config."""
        return paths_config.save_slicer_paths(self.dirs, self.entries)


def _looks_like_slicer_dir(kind: str, folder: Path) -> bool:
    """Return True if `folder` resembles a valid directory for `kind`."""
    if kind == "orca_install":
        return (store.win_long_path(folder / "orca-slicer.exe").is_file()
                or store.win_long_path(folder / "resources").is_dir())
    return (store.win_long_path(folder / "user").is_dir()
            or any(store.win_long_path(folder, tree=True).glob("*.json")))


_WIN_OPEN_LIMIT = 259  # longest path Windows viewers take (MAX_PATH less its end mark)


def _open_log_file(log_path: Path) -> bool:
    """Open `log_path` in the OS default viewer if it exists; return True when launched.
    OSError, with nothing started, when the path is too long for a Windows viewer."""
    if not store.win_long_path(log_path).exists():
        return False
    if sys.platform == "win32":
        length = len(str(log_path).encode("utf-16-le")) // 2  # as Windows counts it
        if length > _WIN_OPEN_LIMIT:
            raise OSError(f"The path is {length} characters long; Windows can open at most {_WIN_OPEN_LIMIT}.")
        os.startfile(str(log_path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(log_path)])
    else:
        subprocess.Popen(["xdg-open", str(log_path)])
    return True


def _build_form_rows(
    parent,
    specs: tuple[FormFieldSpec, ...],
    initial: dict[str, str],
    *,
    tk,
    ttk,
    filedialog=None,
    dialog=None,
    combo_values: dict[str, list[str]] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Build grid form rows from `specs`, returning `(vars_by_key, widgets_by_key)`."""
    vars_by_key: dict[str, object] = {}
    widgets_by_key: dict[str, object] = {}
    has_browse = any(s.widget == "path" for s in specs)
    for row_idx, spec in enumerate(specs):
        ttk.Label(parent, text=spec.label).grid(row=row_idx, column=0, sticky="w", pady=4)
        var = tk.StringVar(value=initial.get(spec.key, ""))
        vars_by_key[spec.key] = var
        if spec.widget == "combobox":
            widget = ttk.Combobox(
                parent,
                textvariable=var,
                values=(combo_values or {}).get(spec.key, []),
                state="readonly",
                width=spec.width,
            )
            widget.grid(row=row_idx, column=1, columnspan=2 if has_browse else 1, sticky="we", pady=4, padx=(8, 0))
        elif spec.widget == "path":
            widget = ttk.Entry(parent, textvariable=var, width=spec.width)
            widget.grid(row=row_idx, column=1, sticky="we", pady=4, padx=(8, 4))
            if filedialog is not None:
                ttk.Button(
                    parent,
                    text="Browse...",
                    command=lambda v=var: _browse_directory(v, filedialog, dialog),
                ).grid(row=row_idx, column=2, pady=4)
        else:
            show = "*" if spec.widget == "password" else ""
            widget = ttk.Entry(parent, textvariable=var, show=show, width=spec.width)
            widget.grid(row=row_idx, column=1, columnspan=2 if has_browse else 1, sticky="we", pady=4, padx=(8, 0))
        widgets_by_key[spec.key] = widget
    return vars_by_key, widgets_by_key


def _browse_directory(var, filedialog, parent_dlg) -> None:
    """Open a directory picker and store the selected folder in `var`."""
    chosen = filedialog.askdirectory(
        parent=parent_dlg,
        initialdir=var.get() or None,
        title="Select Slicer Folder",
    )
    if chosen:
        var.set(chosen)


class ConfigWindow:
    """Tkinter configuration window for Spoolwarden Slicer Sync."""

    def __init__(self, controller: ConfigController):
        self.controller = controller
        self.selected_idx: int | None = 0 if controller.entries else None
        self.dirty = False
        self.busy = False
        self.row_vars: list = []
        self.row_frames: list = []

        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass

        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.simpledialog = simpledialog

        self.root = tk.Tk()
        self.root.title(_BASE_TITLE)
        self.root.geometry("800x540")
        self.root.minsize(640, 420)

        style = ttk.Style(self.root)
        self.bg_normal = style.lookup("TFrame", "background") or "SystemButtonFace"
        self.fg_normal = style.lookup("TLabel", "foreground") or "SystemWindowText"
        self.bg_sel = style.lookup("Treeview", "background", ("selected",)) or "SystemHighlight"
        self.fg_sel = style.lookup("Treeview", "foreground", ("selected",)) or "SystemHighlightText"

        self.hub_var = tk.StringVar(value="Hub: checking...")
        self.sync_var = tk.StringVar(value="Last sync: checking...")
        self.task_var = tk.StringVar(value="Schedule: checking...")
        self.auth_var = tk.StringVar(value="Account: checking...")
        self.status_var = tk.StringVar(value="")

        self._build_ui()

    def _build_ui(self) -> None:
        """Construct the main window layout, banner, path list, and action buttons."""
        main_frame = self.ttk.Frame(self.root, padding=12)
        main_frame.pack(fill="both", expand=True)

        self._build_banner(main_frame)
        self.ttk.Label(
            main_frame,
            text="Select the slicer folders to sync and configure custom paths:",
        ).pack(anchor="w", pady=(0, 6))
        self._build_list(main_frame)
        self._build_controls(main_frame)
        self.ttk.Label(main_frame, textvariable=self.status_var).pack(anchor="w", pady=(4, 0))

        self.root.bind("<Up>", self.on_key)
        self.root.bind("<Down>", self.on_key)
        self.root.bind("<Delete>", self.on_key)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_banner(self, parent) -> None:
        """Build the sync status banner and top-level Hub/auth action buttons."""
        banner = self.ttk.LabelFrame(parent, text="Sync Status", padding=8)
        banner.pack(fill="x", pady=(0, 8))

        # shown only while a refused install report pauses uploads; packed under the rest of the banner
        self.report_row = self.ttk.Frame(banner)
        self.report_label = self.ttk.Label(self.report_row, wraplength=620, justify="left")
        self.report_label.pack(anchor="w", pady=(6, 4))
        self.retry_btn = self.ttk.Button(self.report_row, text="Send Report Again", command=self.on_retry_report)
        self.retry_btn.pack(side="left", padx=(0, 6))
        self.dismiss_btn = self.ttk.Button(self.report_row, text="Dismiss Report", command=self.on_dismiss_report)
        self.dismiss_btn.pack(side="left")

        self.banner_info = banner_info = self.ttk.Frame(banner)
        banner_info.pack(side="left", fill="x", expand=True)
        for var in (self.hub_var, self.sync_var, self.task_var, self.auth_var):
            self.ttk.Label(banner_info, textvariable=var).pack(anchor="w")

        banner_btns = self.ttk.Frame(banner)
        banner_btns.pack(side="right", anchor="e")
        self.sync_btn = self.ttk.Button(banner_btns, text="Sync Now", command=self.on_sync_now)
        self.sync_btn.pack(side="left", padx=(0, 6))
        self.pair_btn = self.ttk.Button(banner_btns, text="Pair...", command=self.on_pair_or_unpair)
        self.pair_btn.pack(side="left", padx=(0, 6))
        self.auth_btn = self.ttk.Button(banner_btns, text="Sign In...", command=self.on_sign_in_or_out)
        self.auth_btn.pack(side="left", padx=(0, 6))
        self.log_btn = self.ttk.Button(banner_btns, text="Open Log", command=self.on_open_log)
        self.log_btn.pack(side="left")

    def _build_list(self, parent) -> None:
        """Build the scrollable slicer path list canvas."""
        list_container = self.ttk.Frame(parent)
        list_container.pack(fill="both", expand=True)

        self.canvas = self.tk.Canvas(list_container, highlightthickness=1, background=self.bg_normal)
        scrollbar = self.ttk.Scrollbar(list_container, orient="vertical", command=self.canvas.yview)
        self.rows_frame = self.ttk.Frame(self.canvas)

        self.rows_frame.bind(
            "<Configure>",
            lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        self.canvas_window = self.canvas.create_window((0, 0), window=self.rows_frame, anchor="nw")
        self.canvas.bind(
            "<Configure>",
            lambda e: self.canvas.itemconfigure(self.canvas_window, width=e.width),
        )
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.canvas.bind(seq, self.on_mousewheel)

    def _build_controls(self, parent) -> None:
        """Build the bottom row of path editing and Save/Close buttons."""
        controls = self.ttk.Frame(parent)
        controls.pack(fill="x", pady=(10, 4))

        self.ttk.Button(controls, text="Auto-detect paths", command=self.on_autodetect).pack(side="left", padx=(0, 6))
        self.ttk.Button(controls, text="Modify...", command=self.on_modify).pack(side="left", padx=(0, 6))
        self.ttk.Button(controls, text="Add...", command=self.on_add).pack(side="left", padx=(0, 6))
        self.ttk.Button(controls, text="Remove", command=self.on_remove).pack(side="left", padx=(0, 6))

        self.ttk.Button(controls, text="Close", command=self.on_close).pack(side="right")
        self.ttk.Button(controls, text="Save", command=self.on_save).pack(side="right", padx=(0, 6))

    def set_dirty(self, val: bool) -> None:
        """Update dirty state and window title indicator."""
        self.dirty = val
        self.root.title(f"*{_BASE_TITLE}" if val else _BASE_TITLE)

    def set_busy(self, val: bool, msg: str = "") -> None:
        """Enable/disable banner action buttons while a background operation runs."""
        self.busy = val
        state = "disabled" if val else "normal"
        for btn in (self.sync_btn, self.pair_btn, self.auth_btn, self.retry_btn, self.dismiss_btn):
            btn.configure(state=state)
        if msg:
            self.status_var.set(msg)

    def on_mousewheel(self, event) -> None:
        """Scroll the slicer path list on mouse wheel events."""
        if getattr(event, "num", None) == 4:
            self.canvas.yview_scroll(-1, "units")
        elif getattr(event, "num", None) == 5:
            self.canvas.yview_scroll(1, "units")
        elif getattr(event, "delta", 0):
            self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def refresh_status_banner(self, check_task: bool = False) -> None:
        """Refresh Hub pairing, account session, last sync outcome, and optional schedule status."""
        from sw_sync import client

        try:
            cfg = store.load_config(self.controller.dirs)
        except ValueError:
            cfg = {}
        tok = store.load_token(self.controller.dirs)
        user_sess = store.load_user_session(self.controller.dirs)
        if tok and cfg.get("host"):
            port = cfg.get("port", "")
            dev = client.hub_text(cfg.get("device") or "")  # an older config or session may hold Hub texts as sent
            self.hub_var.set(f"Hub: Paired to {cfg['host']}:{port}" + (f" ({dev})" if dev else ""))
            self.pair_btn.configure(text="Unpair")
        else:
            self.hub_var.set("Hub: Not paired")
            self.pair_btn.configure(text="Pair...")

        if user_sess:
            uname = client.hub_text(user_sess.get("username") or "user")
            urole = client.hub_text(user_sess.get("role") or "user")
            self.auth_var.set(f"Account: Signed in as {uname} ({urole})")
            self.auth_btn.configure(text="Sign Out")
        else:
            self.auth_var.set("Account: Not signed in (device token)" if tok else "Account: Not signed in")
            self.auth_btn.configure(text="Sign In...")

        st = sync_io.load_state(self.controller.dirs)
        self.report_rows = [] if cfg.get("role") == "secondary" else sync_io.held_reports(st)  # the ones shown
        if self.report_rows:
            words = sync.paused_words(self.report_rows)
            self.report_label.configure(text=words[0].upper() + words[1:] + ".")
            self.report_row.pack(side="bottom", fill="x", before=self.banner_info)
        else:
            self.report_row.pack_forget()
        w = st.get("waiting")
        failed = st.get("last_error") if isinstance(st.get("last_error"), dict) else None
        last = st.get("last") or {}
        if isinstance(w, dict) and w.get("since"):
            self.sync_var.set(f"Last sync: Waiting for {w.get('app') or 'slicer'} to close")
        elif failed:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(failed.get("at") or 0)))
            self.sync_var.set(f"Last sync: Error at {when} — {failed.get('detail', '')}")
        elif last:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(last.get("at") or 0)))
            self.sync_var.set(f"Last sync: {last.get('outcome', 'done')} at {when}")
        else:
            self.sync_var.set("Last sync: None yet")

        if check_task:
            threading.Thread(target=self._probe_task_bg, daemon=True).start()

    def _probe_task_bg(self) -> None:
        """Probe scheduled task registration off the UI thread."""
        cli_main = _cli()

        reg = cli_main._task_registered()
        if reg is True:
            msg = "Schedule: Active (runs every 10 minutes)"
        elif reg is False:
            msg = "Schedule: Not registered"
        else:
            msg = "Schedule: N/A"
        self.root.after(0, lambda: self.task_var.set(msg))

    def on_sync_now(self) -> None:
        """Trigger an immediate background sync run."""
        if self.busy:
            return
        self.set_busy(True, "Syncing with Spoolwarden...")

        def _work() -> None:
            cli_main = _cli()

            rc = cli_main.cmd_run(self.controller.dirs, self.controller.appdata, quiet=True, layout=self.controller.layout)
            self.root.after(0, lambda: self._on_sync_done(rc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_sync_done(self, rc: int) -> None:
        """Handle completion of a background Sync Now run."""
        self.set_busy(False, "Sync complete." if rc == 0 else f"Sync finished with code {rc}.")
        self.refresh_status_banner(check_task=False)

    def on_retry_report(self) -> None:
        """Send the refused install report again, off the UI thread."""
        if self.busy:
            return
        self.set_busy(True, "Sending the install report again...")

        def _work() -> None:
            rc = _cli().cmd_retry_report(self.controller.dirs, self.controller.appdata, self.controller.layout, quiet=True)
            paused = sync_io.paused_trees(sync_io.load_state(self.controller.dirs))
            words = "Not accepted. Uploads stay paused." if paused else "Not accepted yet. Uploads go on."
            self.root.after(0, self._on_report_done, "Uploads go on." if rc == 0 else words)

        threading.Thread(target=_work, daemon=True).start()

    def on_dismiss_report(self) -> None:
        """Give up the refused install report that is shown, after a question."""
        rows = self.report_rows
        if self.busy or not rows or not self.messagebox.askyesno(
            "Dismiss Report",
            "Dismiss the refused install report? The Slicer presets stay installed, the Hub keeps no record of that install, "
            "and uploads go on.",
            parent=self.root, default="no",
        ):
            return
        rc = _cli().cmd_dismiss_report(self.controller.dirs, yes=True, shown=rows)
        self._on_report_done("Install report dismissed." if rc == 0 else "Not dismissed: a sync is running.")

    def _on_report_done(self, message: str) -> None:
        self.set_busy(False, message)
        self.refresh_status_banner(check_task=False)

    def on_pair_or_unpair(self) -> None:
        """Pair with a Hub via pasted fkit: link, or unpair if already paired."""
        if self.busy:
            return
        if store.load_token(self.controller.dirs):
            if not self.messagebox.askyesno(
                "Unpair",
                "Unpair this PC from Spoolwarden? (Your slicer folders will be kept.)",
                parent=self.root,
            ):
                return
            cli_main = _cli()

            rc = cli_main.cmd_unpair(self.controller.dirs, yes=True)
            self.refresh_status_banner(check_task=False)
            self.status_var.set("Unpaired from Spoolwarden." if rc == 0 else "Could not unpair (sync may be running).")
            return

        link_text = self.simpledialog.askstring(
            "Pair with Spoolwarden",
            "Paste the fkit: pairing link from 'sudo spoolwarden pair --slicer-sync':",
            parent=self.root,
        )
        if not link_text or not link_text.strip():
            return
        raw = link_text.strip()
        self.set_busy(True, "Pairing with Spoolwarden...")
        threading.Thread(target=self._pair_bg, args=(raw,), daemon=True).start()

    def _pair_bg(self, raw: str) -> None:
        """Execute pairing in a background thread and report back to the UI thread."""
        from sw_sync import client
        cli_main = _cli()

        err_msg = ""
        rc = 1
        try:
            if client.is_pair_link(raw):
                link = client.parse_link(raw)
                cfg = {"host": link.host, "port": link.port, "fp": link.fp, "ips": list(link.ips)}
                self.controller.dirs.ensure()
                with store.single_instance(self.controller.dirs):
                    store.recover_interrupted_pair(self.controller.dirs)
                    rc = cli_main._finish_pair(self.controller.dirs, cfg, link.token, self.controller.appdata, self.controller.layout)
            else:
                err_msg = "Please paste an fkit: pairing link."
        except Exception as exc:  # noqa: BLE001
            err_msg = store.plain_text(exc)
        self.root.after(0, lambda: self._on_pair_done(rc, err_msg))

    def _on_pair_done(self, rc: int, err_msg: str) -> None:
        """Handle completion of background pairing."""
        self.set_busy(False, "Paired with Spoolwarden." if rc == 0 else (err_msg or "Pairing failed."))
        self.refresh_status_banner(check_task=False)

    def on_open_log(self) -> None:
        """Open the sync log file or inform the user if none exists yet."""
        log_file = self.controller.dirs.log_file  # the plain path, for the messages
        try:
            if not _open_log_file(log_file):
                self.messagebox.showinfo("Open Log", f"No log file yet at:\n{log_file}", parent=self.root)
        except OSError as e:  # e.g. a path over the Windows limit (_open_log_file starts nothing then)
            self.messagebox.showinfo("Open Log", f"Could not open the log file at:\n{log_file}\n\n{store.plain_text(e)}",
                                     parent=self.root)

    def on_sign_in_or_out(self) -> None:
        """Sign out of the active user session, or open the sign-in dialog."""
        if self.busy:
            return
        sess = store.load_user_session(self.controller.dirs)
        if sess:
            from sw_sync import client

            who = client.hub_text(sess.get("username") or "current user")
            if self.messagebox.askyesno("Sign Out", f"Sign out {who}?", parent=self.root):
                self.set_busy(True, "Signing out...")
                threading.Thread(target=self._logout_bg, args=(sess,), daemon=True).start()
            return

        try:
            cfg = store.load_config(self.controller.dirs)
        except ValueError:
            cfg = {}
        if not cfg.get("host") or not cfg.get("fp"):
            self.messagebox.showinfo("Sign In", "Pair this PC with a Hub first before signing in.", parent=self.root)
            return
        self._open_sign_in_dialog(cfg)

    def _logout_bg(self, sess: dict) -> None:
        """Best-effort remote logout followed by clearing local user session."""
        tok = sess.get("token")
        if tok:
            try:
                cfg = store.load_config(self.controller.dirs)
            except ValueError:
                cfg = {}
            if cfg.get("host") and cfg.get("fp"):
                from sw_sync import client

                try:
                    client.Client(cfg, tok, timeout=5).logout()
                except Exception:  # noqa: BLE001
                    pass
        store.clear_user_session(self.controller.dirs)
        self.root.after(0, self._on_logout_done)

    def _on_logout_done(self) -> None:
        """Update UI state after sign-out completes."""
        self.set_busy(False, "Signed out.")
        self.refresh_status_banner(check_task=False)

    def _open_sign_in_dialog(self, cfg: dict) -> None:
        """Open the modal sign-in dialog using `_AUTH_FORM_FIELDS`."""
        dlg = self.tk.Toplevel(self.root)
        dlg.title("Sign In to Spoolwarden")
        dlg.transient(self.root)
        dlg.grab_set()
        frm = self.ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)

        form_vars, _widgets = _build_form_rows(frm, _AUTH_FORM_FIELDS, {}, tk=self.tk, ttk=self.ttk)
        err_var = self.tk.StringVar(value="")
        self.ttk.Label(frm, textvariable=err_var, foreground="red").grid(
            row=len(_AUTH_FORM_FIELDS), column=0, columnspan=2, sticky="w"
        )

        def finish_auth(res: dict) -> None:
            u = res.get("user") or {}
            uname = u.get("username") if isinstance(u, dict) else str(u or form_vars["username"].get().strip())
            store.save_user_session(
                self.controller.dirs,
                {
                    "token": res["token"],
                    "username": uname,
                    "role": res.get("role"),
                    "permissions": res.get("permissions") or [],
                },
            )
            dlg.destroy()
            self.refresh_status_banner(check_task=False)
            self.status_var.set(f"Signed in as {uname}.")

        def do_password() -> None:
            uname, pw = form_vars["username"].get().strip(), form_vars["password"].get()
            if not uname or not pw:
                err_var.set("Enter username and password.")
                return
            err_var.set("Signing in...")
            threading.Thread(
                target=self._login_password_bg,
                args=(cfg, uname, pw, finish_auth, err_var),
                daemon=True,
            ).start()

        def do_browser() -> None:
            err_var.set("Opening browser to sign in...")
            threading.Thread(
                target=self._login_browser_bg,
                args=(cfg, finish_auth, err_var),
                daemon=True,
            ).start()

        btns = self.ttk.Frame(frm)
        btns.grid(row=len(_AUTH_FORM_FIELDS) + 1, column=0, columnspan=2, sticky="e", pady=(8, 0))
        self.ttk.Button(btns, text="Sign In", command=do_password).pack(side="left", padx=(0, 6))
        self.ttk.Button(btns, text=BROWSER_SIGNIN_LABEL, command=do_browser).pack(side="left", padx=(0, 6))
        self.ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="left")

    def _login_password_bg(self, cfg: dict, uname: str, pw: str, on_ok, err_var) -> None:
        """Perform password login in a background thread."""
        from sw_sync import client

        try:
            res = client.Client(cfg, None).login_password(uname, pw)
            self.root.after(0, lambda: on_ok(res))
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, lambda msg=_format_auth_error(exc): err_var.set(msg))

    def _login_browser_bg(self, cfg: dict, on_ok, err_var) -> None:
        """Perform loopback browser login in a background thread."""
        from sw_sync import client
        cli_main = _cli()

        try:
            res = cli_main._loopback_browser_login(cfg, client.Client(cfg, None))
            self.root.after(0, lambda: on_ok(res))
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, lambda msg=_format_auth_error(exc): err_var.set(msg))

    def update_selection_highlight(self) -> None:
        """Highlight the currently selected row in the slicer path list."""
        for idx, rf in enumerate(self.row_frames):
            is_sel = idx == self.selected_idx
            bg = self.bg_sel if is_sel else self.bg_normal
            fg = self.fg_sel if is_sel else self.fg_normal
            rf.configure(bg=bg)
            for child in rf.winfo_children():
                if isinstance(child, self.tk.Label):
                    child.configure(bg=bg, fg=fg)

    def select_row(self, idx: int) -> None:
        """Select row `idx` and refresh selection highlighting."""
        self.selected_idx = idx
        self.update_selection_highlight()

    def _on_row_toggle(self, idx: int, var) -> None:
        """Handle checkbox toggle for row `idx`."""
        self.select_row(idx)
        self.controller.set_enabled(idx, var.get())
        self.set_dirty(True)

    def refresh_list(self) -> None:
        """Rebuild the slicer path rows from `self.controller.entries`."""
        for child in self.rows_frame.winfo_children():
            child.destroy()
        self.row_vars.clear()
        self.row_frames.clear()

        if self.selected_idx is not None and self.selected_idx >= len(self.controller.entries):
            self.selected_idx = len(self.controller.entries) - 1 if self.controller.entries else None

        for idx, entry in enumerate(self.controller.entries):
            rf = self.tk.Frame(self.rows_frame, bg=self.bg_normal, padx=6, pady=4)
            rf.pack(fill="x", expand=True, pady=1)
            self.row_frames.append(rf)

            var = self.tk.BooleanVar(value=entry.enabled)
            self.row_vars.append(var)

            cb = self.ttk.Checkbutton(rf, variable=var, command=lambda i=idx, v=var: self._on_row_toggle(i, v))
            cb.pack(side="left", padx=(0, 6))

            kind_lbl = self.tk.Label(
                rf,
                text=_KIND_LABELS.get(entry.kind, entry.kind),
                width=14,
                anchor="w",
                bg=self.bg_normal,
                fg=self.fg_normal,
                font=("TkDefaultFont", 9, "bold"),
            )
            kind_lbl.pack(side="left", padx=(0, 8))

            name_lbl = self.tk.Label(rf, text=entry.label, width=20, anchor="w", bg=self.bg_normal, fg=self.fg_normal)
            name_lbl.pack(side="left", padx=(0, 8))

            path_lbl = self.tk.Label(rf, text=entry.path, anchor="w", bg=self.bg_normal, fg=self.fg_normal)
            path_lbl.pack(side="left", fill="x", expand=True)

            for widget in (rf, kind_lbl, name_lbl, path_lbl):
                widget.bind("<Button-1>", lambda _e, i=idx: self.select_row(i))
                widget.bind("<Double-Button-1>", lambda _e, i=idx: (self.select_row(i), self.on_modify()))
                for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                    widget.bind(seq, self.on_mousewheel)

        self.update_selection_highlight()

    def open_entry_dialog(
        self,
        title: str,
        initial_kind: str = "bambu",
        initial_label: str = "",
        initial_path: str = "",
    ) -> tuple[str, str, str] | None:
        """Open a modal dialog described by `_ENTRY_FORM_FIELDS` to add or edit a slicer path."""
        result: list[tuple[str, str, str] | None] = [None]
        dlg = self.tk.Toplevel(self.root)
        dlg.title(title)
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)

        body = self.ttk.Frame(dlg, padding=12)
        body.pack(fill="both", expand=True)

        form_vars, widgets = _build_form_rows(
            body,
            _ENTRY_FORM_FIELDS,
            {
                "kind": _KIND_LABELS.get(initial_kind, _KIND_LABELS["bambu"]),
                "label": initial_label,
                "path": initial_path,
            },
            tk=self.tk,
            ttk=self.ttk,
            filedialog=self.filedialog,
            dialog=dlg,
            combo_values={"kind": [_KIND_LABELS[k] for k in paths_config.VALID_KINDS]},
        )

        btn_row = self.ttk.Frame(body)
        btn_row.grid(row=len(_ENTRY_FORM_FIELDS), column=0, columnspan=3, sticky="e", pady=(10, 0))

        def on_ok(_event=None) -> None:
            raw_path = form_vars["path"].get().strip()
            if not raw_path:
                self.messagebox.showerror("Invalid Path", "Please enter or browse to a folder path.", parent=dlg)
                return
            folder = Path(raw_path)
            if not store.win_long_path(folder).is_dir():
                self.messagebox.showerror("Invalid Path", f"Folder does not exist:\n{raw_path}", parent=dlg)
                return
            kind_key = _LABEL_TO_KIND.get(form_vars["kind"].get(), "bambu")
            if not _looks_like_slicer_dir(kind_key, folder):
                if not self.messagebox.askyesno(
                    "Confirm Folder",
                    f"'{raw_path}' does not look like a {_KIND_LABELS[kind_key]} folder.\nUse it anyway?",
                    parent=dlg,
                ):
                    return
            result[0] = (kind_key, form_vars["label"].get(), raw_path)
            dlg.destroy()

        self.ttk.Button(btn_row, text="OK", command=on_ok).pack(side="left", padx=(0, 6))
        self.ttk.Button(btn_row, text="Cancel", command=dlg.destroy).pack(side="left")

        dlg.bind("<Return>", on_ok)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        widgets["path"].focus_set()
        dlg.wait_window()
        return result[0]

    def on_autodetect(self) -> None:
        """Auto-detect slicer paths and append any newly discovered entries."""
        added = self.controller.autodetect()
        if added:
            self.set_dirty(True)
        self.refresh_list()
        self.status_var.set(f"Added {added} new path(s)." if added else "No new paths found.")

    def on_modify(self) -> None:
        """Open the edit dialog for the currently selected slicer path entry."""
        idx = self.selected_idx
        if idx is None or not (0 <= idx < len(self.controller.entries)):
            self.messagebox.showinfo("Modify Path", "Select a path entry first.", parent=self.root)
            return
        entry = self.controller.entries[idx]
        edited = self.open_entry_dialog("Modify Slicer Path", entry.kind, entry.label, entry.path)
        if edited is None:
            return
        kind, label, path = edited
        try:
            self.controller.modify(idx, path, kind=kind, label=label)
        except ValueError as e:
            self.messagebox.showerror("Modify Path", store.plain_text(e), parent=self.root)
            return
        self.set_dirty(True)
        self.refresh_list()
        self.status_var.set("Updated path entry.")

    def on_add(self) -> None:
        """Open the add dialog to append a custom slicer path entry."""
        added = self.open_entry_dialog("Add Slicer Path")
        if added is None:
            return
        kind, label, path = added
        try:
            self.controller.add(kind, path, label=label)
        except ValueError as e:
            self.messagebox.showerror("Add Path", store.plain_text(e), parent=self.root)
            return
        self.selected_idx = len(self.controller.entries) - 1
        self.set_dirty(True)
        self.refresh_list()
        self.status_var.set("Added custom path.")

    def on_remove(self) -> None:
        """Remove the currently selected slicer path entry."""
        idx = self.selected_idx
        if idx is None or not (0 <= idx < len(self.controller.entries)):
            self.messagebox.showinfo("Remove Path", "Select a path entry first.", parent=self.root)
            return
        self.controller.remove(idx)
        self.set_dirty(True)
        self.refresh_list()
        self.status_var.set("Removed path entry.")

    def on_save(self) -> bool:
        """Save current slicer entries to disk; return False if a sync lock blocks saving."""
        try:
            self.controller.save()
        except store.AlreadyRunning as e:
            self.messagebox.showerror(
                "Save",
                f"Cannot save while another sync is running ({store.plain_text(e)}). Try again in a moment.",
                parent=self.root,
            )
            self.status_var.set("Save skipped: sync is running.")
            return False
        self.set_dirty(False)
        self.status_var.set(f"Saved {len(self.controller.entries)} path(s).")
        return True

    def on_close(self) -> None:
        """Prompt to save unsaved changes before closing the window."""
        if self.dirty:
            ans = self.messagebox.askyesnocancel(
                "Unsaved Changes",
                "You have unsaved slicer path changes. Save before closing?",
                parent=self.root,
            )
            if ans is None:
                return
            if ans and not self.on_save():
                return
        self.root.destroy()

    def on_key(self, event) -> None:
        """Handle Up, Down, and Delete keyboard navigation when not focused on an input."""
        if isinstance(self.root.focus_get(), (self.ttk.Entry, self.ttk.Combobox)):
            return
        if not self.controller.entries:
            return
        cur = self.selected_idx if self.selected_idx is not None else 0
        if event.keysym == "Up":
            self.select_row(max(0, cur - 1))
        elif event.keysym == "Down":
            self.select_row(min(len(self.controller.entries) - 1, cur + 1))
        elif event.keysym == "Delete":
            self.on_remove()

    def run(self) -> int:
        """Populate the list and status banner and enter the Tkinter main loop."""
        self.refresh_list()
        self.refresh_status_banner(check_task=True)
        self.root.mainloop()
        return 0


def run_gui(controller: ConfigController) -> int:
    """Launch the Tkinter configuration window for `controller` and return its exit code."""
    return ConfigWindow(controller).run()


def _data_parent(appdata_arg: str | None, localappdata_arg: str | None) -> Path:
    """The folder that holds the sync's data folders, as _resolve_env picks it."""
    if sys.platform.startswith("linux") and not appdata_arg and not localappdata_arg:
        return store.linux_data_dir(os.environ)
    if sys.platform == "darwin" and not appdata_arg and not localappdata_arg:
        return store.mac_data_dir(os.environ)
    return Path(localappdata_arg or os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")


def _resolve_env(appdata_arg: str | None, localappdata_arg: str | None):
    """Resolve `(appdata, dirs, layout)` for Windows, Linux, or macOS."""
    if sys.platform.startswith("linux") and not appdata_arg and not localappdata_arg:
        layout = studio.LinuxLayout.from_env(os.environ)
        return None, store.data_dirs(store.linux_data_dir(os.environ)), layout
    if sys.platform == "darwin" and not appdata_arg and not localappdata_arg:
        layout = studio.MacLayout.from_env(os.environ)
        return None, store.data_dirs(store.mac_data_dir(os.environ)), layout
    appdata = Path(appdata_arg or os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    local = Path(localappdata_arg or os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return appdata, store.data_dirs(local), None


def _tell_standing_aside() -> None:
    """The window's one message while an older Slicer Sync is the one installed and in use."""
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk()
        root.withdraw()
        messagebox.showinfo("Spoolwarden Slicer Sync", "An older Slicer Sync is installed and is the one in use. "
                            "Use its own settings, or install this release again.")
        root.destroy()
    except Exception:  # noqa: BLE001 - no display: there is nobody to tell
        pass


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for `spoolwarden-sync-config`."""
    parser = argparse.ArgumentParser(prog="spoolwarden-sync-config", description="Configure Spoolwarden Slicer Sync paths.")
    parser.add_argument("--appdata", help=argparse.SUPPRESS)
    parser.add_argument("--localappdata", help=argparse.SUPPRESS)
    parser.add_argument("--apply-paths", help="Apply slicer path entries from a JSON file and save config")
    parser.add_argument("--detect-json", action="store_true", help="Detect slicer paths and print as JSON")
    parser.add_argument("--list-json", action="store_true", help="Print saved slicer paths as JSON")
    args = parser.parse_args(argv)

    # a release from before the rename was installed over this build (a rollback): it is the one in use, and this
    # window must not touch the data folders either (the copy holds the stand-aside mark)
    cli = _cli()
    exe_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else None
    if cli._stands_aside(exe_dir, _data_parent(args.appdata, args.localappdata), quiet=True):
        if not (args.apply_paths or args.detect_json or args.list_json):
            _tell_standing_aside()
        return 0
    appdata, dirs, layout = _resolve_env(args.appdata, args.localappdata)
    try:
        return _run(args, appdata, dirs, layout)
    finally:
        store.mirror(dirs)


def _run(args: argparse.Namespace, appdata: Path | None, dirs: store.AppDirs, layout) -> int:
    """Do what the parsed `args` ask: apply or list slicer paths, detect them, or open the window."""

    if args.apply_paths:
        raw = json.loads(store.win_long_path(args.apply_paths).read_text(encoding="utf-8-sig"))
        entries = [paths_config.SlicerEntry.from_dict(item) for item in raw]
        try:
            paths_config.save_slicer_paths(dirs, entries)
        except store.AlreadyRunning as e:
            print(f"error: {store.plain_text(e)}", file=sys.stderr)
            return 1
        return 0

    if args.detect_json:
        pf = paths_config.default_program_files() if layout is None else None
        entries = paths_config.detect_slicer_paths(appdata, layout=layout, program_files=pf)
        print(json.dumps([e.to_dict() for e in entries]))
        return 0

    if args.list_json:
        entries = paths_config.load_slicer_paths(dirs)
        print(json.dumps([e.to_dict() for e in entries]))
        return 0

    controller = ConfigController(dirs, appdata, layout=layout)
    controller.load()
    return run_gui(controller)


if __name__ == "__main__":
    sys.exit(main())
