# Next release

Draft notes. See [0.8.2](v0.8.2.md) for the current release.

## PC Sync

- The presets it backed up stay safe when the Bambu Studio folder changes. A change that is stopped part-way is finished on the next run.
- Long Windows folder and file names work.
- It no longer installs the same build again on every run when the Hub did not accept the report of an install. The report is sent again later.
- Changes you made to presets are kept when the Hub never heard of the install before.
- When one folder, or one slicer, cannot be read or written, the others are still synced, and the message names the one that failed.
- Preset files with names the Hub does not accept stay on your PC. The log and `spoolwarden-sync status` name them.
- Error messages say what happened in plain words.
- If PC Sync says a change of the Bambu Studio folder is unfinished, let it run once more before you go back to 0.8.2.

The [earlier draft notes](https://github.com/thompsonfabco/Spoolwarden/blob/2392e97508aa3bb8c55630b1b69e729e003bd3cd/release-notes/next.md) are retained in Git history and do not describe a new release.
