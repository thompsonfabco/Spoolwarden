# Next release

Draft notes. See [0.8.2](v0.8.2.md) for the current release.

## PC Sync

- The presets it backed up stay safe when the Bambu Studio folder changes. A change that is stopped part-way is finished on the next run.
- Long Windows folder and file names work.
- It no longer stops working when the Hub does not accept the report of an install. It goes on syncing and sends the report again later.
- Changes you made to presets are kept when the Hub never heard of the install before.
- When one folder, or one slicer, cannot be read, the others are still synced, and the message names the one that failed. A further Bambu Studio folder that cannot be written no longer holds up the others either.
- Preset files with names the Hub does not accept stay on your PC. The log and `spoolwarden-sync status` name them.
- More error messages say what happened in plain words.
- With only Orca Slicer on the PC, presets are built and synced, even if Bambu Studio was never installed there (presets for Bambu printers need `presets_orca` turned on), and the Hub records the install: Slicer Sync no longer shows as failed, and accepted updates leave the list once they are written. This needs the Hub updated too.
- A PC with only Orca Slicer is now told when Orca Slicer presets are off on the Hub, and why a Bambu AMS slot cannot be set without Bambu Studio.
- The updated Hub also takes the install report of a very large preset library.
- If PC Sync says a change of the Bambu Studio folder is unfinished, let it run once more before you go back to 0.8.2.
- With only Orca Slicer: if you go back to 0.8.2, presets you deleted can come back with the next build. Changes you made in Orca Slicer can then be listed as updates: do not accept those, or your change is replaced.

## Hub

- Order imports that run at the same time no longer lose orders.
- A damaged order history is kept instead of being overwritten. The import says so and names the file, and the page offers to replace it.
- The backup that runs as root no longer opens the databases of the service account itself: it copies them with that account's rights.
- Webhook events from commands run as root are queued with the service account's rights.
- The German and Russian pages show the product name and its commands correctly.

The [earlier draft notes](https://github.com/thompsonfabco/Spoolwarden/blob/2392e97508aa3bb8c55630b1b69e729e003bd3cd/release-notes/next.md) are retained in Git history and do not describe a new release.
