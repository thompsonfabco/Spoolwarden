# Slicer Sync

The Windows and Linux client (`spoolwarden-sync`, Python package `sw_sync`) synchronizes slicer presets with the Hub. See [Slicer Sync installation and pairing](../docs/user-guide.md#pair-your-pc).

- `SPOOLWARDEN_SYNC_SHOW_LINK=1` (the old name `FKSYNC_SHOW_LINK=1` still works): a diagnostic setting. By default the sync reads the pairing link without echo at a terminal, because the link carries the token; with this set the pasted link is shown as you type it. Use only for local troubleshooting; the link contains a pairing credential.
- Data folder: `%LOCALAPPDATA%\filament-kit-sync` on Windows, `~/.local/share/filament-kit-sync` on Linux, `~/Library/Application Support/filament-kit-sync` on macOS. The folder keeps its name from before the rename; `spoolwarden-sync` beside it is kept a copy of it.
- After going back to a release from before the rename, this build stands aside while that release's program is installed; installing this release again removes it.
