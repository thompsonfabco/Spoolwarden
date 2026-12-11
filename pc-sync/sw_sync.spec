# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 6.11.1, onedir: two executables that share one folder (one COLLECT).
#   spoolwarden-sync.exe       console: pair / status / run / unpair
#   spoolwarden-sync-task.exe  windowed: `run --quiet`, started by Task Scheduler (no console window)
# On Linux only the first is built (spoolwarden-sync; the systemd user timer runs `run --quiet` itself);
# pc-sync/linux/build.sh packs it with install.sh / uninstall.sh.
# Build:  pyinstaller --noconfirm pc-sync/sw_sync.spec   ->  dist/spoolwarden-sync/
# pc-sync runtime is stdlib only; UPX is off (packed exes trip antivirus heuristics).
import os
import sys

HERE = SPECPATH  # noqa: F821 - defined by PyInstaller
PKG = os.path.join(HERE, "sw_sync")
EXCLUDES = ["tkinter", "unittest", "pydoc", "test", "pytest", "cryptography"]
# The runtime folder beside the exes. Not "_internal", the folder of a release from before the rename: a rollback
# installs that release's runtime there, and this build, which then only stands aside, must keep starting on its
# own runtime, not on that one.
CONTENTS = "_spoolwarden"  # the exes' runtime folder (PyInstaller contents_directory)


def _analysis(script, allow_tk=False, hidden=()):
    excludes = [e for e in EXCLUDES if not (allow_tk and e == "tkinter")]
    return Analysis(  # noqa: F821
        [os.path.join(PKG, script)],
        pathex=[HERE],
        binaries=[],
        datas=[],
        hiddenimports=list(hidden),
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=excludes,
        noarchive=False,
        optimize=0,
    )


def _exe(a, name, console):
    return EXE(  # noqa: F821
        PYZ(a.pure),  # noqa: F821
        a.scripts,
        [],
        exclude_binaries=True,
        name=name,
        contents_directory=CONTENTS,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=console,
        disable_windowed_traceback=True,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )


cli = _analysis("__main__.py")
cli_exe = _exe(cli, "spoolwarden-sync", console=True)
parts = [cli_exe, cli.binaries, cli.datas]
if sys.platform == "win32":
    task = _analysis("task_entry.py")
    task_exe = _exe(task, "spoolwarden-sync-task", console=False)
    parts += [task_exe, task.binaries, task.datas]
    # config_gui loads the CLI module (sw_sync/__main__.py) for its commands; name it so this exe has it (RTA-X0008)
    config = _analysis("config_gui.py", allow_tk=True, hidden=["sw_sync.__main__"])
    config_exe = _exe(config, "spoolwarden-sync-config", console=False)
    parts += [config_exe, config.binaries, config.datas]

coll = COLLECT(  # noqa: F821
    *parts,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="spoolwarden-sync",
)
