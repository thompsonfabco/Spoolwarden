"""Run as a program by test_update_event_after_swap.py: the updater from a program folder of its own, whose files
are swapped for another release's where install.sh would. Prints one JSON line with what happened."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path


def main() -> None:
    prog, older, op, pubkey, api, store = sys.argv[1:]
    from spoolwarden import config, event_sink, release, update_preflight, updates

    assert Path(updates.__file__).parent == Path(prog) / "spoolwarden", updates.__file__
    release.PUBKEY = pubkey
    updates.current_version = lambda: "1.1.0"
    updates._require_root = lambda: True
    updates._feed_after_install = lambda *a: 0              # it runs the new program, which is not this test's
    update_preflight.require_backup = lambda cfg, target: None
    if store == "database":
        from spoolwarden.enterprise.auth import helper_client
        from spoolwarden.events import sink
        from spoolwarden import datastore_mode as dm

        if dm.windows():    # no host record there: the stand-in `moved_pg` gives the test's own process
            dm.read_mode = lambda path=None: dm.ModeState(dm.ENTERPRISE_PG)
        helper_client.root_process = lambda: True
        sink._is_root = lambda: True                        # root writes events with the helper's database role
        updates._schema_fits = lambda target: True          # the target's schema has its own tests
        updates._mode_unfit_text = lambda target: None
    at_swap: set = set()                                    # the modules loaded when the files were swapped

    def run(cmd):
        if cmd[0] == "bash":
            shutil.rmtree(Path(prog) / "spoolwarden")
            shutil.copytree(older, Path(prog) / "spoolwarden")
            at_swap.update(sys.modules)
        return 0

    class Server(release.Fetcher):
        def release(self, repo=None, version=None):
            return release.Fetcher(api).release("o/r", version)

    event_sink.set_sink(event_sink.StoreSink())             # as the command line as root does
    with event_sink.acting("cli"):
        if op == "rollback":
            rc = updates.rollback(config.load(), run=run)
        else:
            rc = updates.update(config.load(), fetcher=Server("http://127.0.0.1"), run=run)
    late = sorted(m for m in set(sys.modules) - at_swap if m.split(".")[0] == "spoolwarden")
    print(json.dumps({"rc": rc, "swapped": bool(at_swap), "late": late}))


if __name__ == "__main__":
    main()
