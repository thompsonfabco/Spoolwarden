"""The Android app has words for every code the Hub's database status can send: the codes are the server's own."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]    # the repository
sys.path.insert(0, str(ROOT / "server"))

from spoolwarden import datastore_mode as dm, datastore_status as ds, readiness  # noqa: E402

KOTLIN = (ROOT / "android/app/src/main/java/com/thompsonfabco/spoolwarden/ui/hub/DatastoreModel.kt").read_text(
    encoding="utf-8")    # the app's tables of codes


def app_codes(table: str) -> set[str]:
    body = re.search(rf"val {table}: Map<String, Int> = mapOf\(.*?\n(.*?)\n\)", KOTLIN, re.S).group(1)
    return set(re.findall(r'^\s*"([^"]+)" to R\.string\.', body, re.M))


ACTION_IDS = (set(dm.ACTIONS) | set(readiness.READY_ACTIONS) | set(ds.ACTIONS)
              | {f"migration_interrupted.{way}" for way in dm.WAY_OUT_ACTIONS}
              | {f"record.{reason}" for reason in ("sealed_source", "stale_dataset")})    # every action id


@pytest.mark.parametrize("table,codes", [
    ("DATASTORE_MODES", set(dm.MODES)),
    ("DATASTORE_REASONS", set(dm.REASONS) | set(readiness.READY_REASONS) | set(ds.REASONS)),
    ("DATASTORE_ACTIONS", ACTION_IDS),
    ("DATASTORE_PHASES", set(ds.PHASES) - {""}),
    ("DATASTORE_PARTS", set(ds.COMPONENTS)),
    ("DATASTORE_STATES", set(ds.STATES)),
])
def test_the_app_knows_the_server_s_codes(table, codes):
    assert app_codes(table) == codes


def test_the_app_reads_only_fields_the_server_sends():
    """A field the app reads under another name than the server writes would be silently empty."""
    wire = (ROOT / "android/app/src/main/java/com/thompsonfabco/spoolwarden/net/DatastoreModels.kt").read_text(
        encoding="utf-8")
    read = set(re.findall(r'o(?:\.str|\.long|\.bool)\("([a-z_]+)"\)|o\["([a-z_]+)"\]', wire))
    source = Path(ds.__file__).read_text(encoding="utf-8")
    missing = {a or b for a, b in read if f'"{a or b}"' not in source}
    assert read and not missing
    assert ds.FORMAT == int(re.search(r"const val FORMAT = (\d+)L", wire).group(1))
