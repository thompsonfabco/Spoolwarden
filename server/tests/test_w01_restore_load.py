"""F112 (1): `install.sh --restore --key-file` on a new machine checks its arguments before the Enterprise packages are
installed, so the check loads none of them."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]     # the folder the package is imported from
# the packages of the `enterprise` extra (pyproject.toml), by the name they are imported under
_EXTRA = ("ldap3", "signxml", "lxml", "psycopg", "psycopg_pool", "jwt", "fido2")
# the program run as the new machine would: no import of the extra succeeds
_CHECK = """
import sys
from pathlib import Path
for name in %r:
    sys.modules[name] = None        # an import of it fails as on a machine without it
sys.path.insert(0, %r)
from types import SimpleNamespace
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store.restore import command
command.RESTORE_COMMAND_OPEN = True
command.dm.read_mode = lambda: SimpleNamespace(record=None, reason="record_missing")
absent = Path(sys.argv[1])
command.conninfo.database_xml_path = lambda: absent / "database.xml"
secrets_store._master_key_path = lambda: absent / "master.key"
secrets_store._new_master_key_path = lambda: absent / "master.key.new"
secrets_store.credential_path = lambda: absent / "credential"
sys.exit(command.check_key_file())
""" % (_EXTRA, str(SERVER))


def test_the_key_file_check_of_a_new_machine_needs_no_enterprise_package(tmp_path, monkeypatch):
    monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY", raising=False)
    done = subprocess.run([sys.executable, "-c", _CHECK, str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, (done.stdout, done.stderr)
