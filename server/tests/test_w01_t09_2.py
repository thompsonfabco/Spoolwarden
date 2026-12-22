"""Consistency checks for operator documentation and datastore mode contracts."""
from pathlib import Path

from spoolwarden import datastore_mode
from spoolwarden.api import middleware
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.policy import break_glass as policy_break_glass
from spoolwarden.enterprise.store import break_glass
from spoolwarden.setup_page import proxy

ROOT = Path(__file__).resolve().parents[2]  # repository root directory
ENTERPRISE_DOC = ROOT / "docs" / "enterprise.md"  # Enterprise operator guide
DATASTORE_DOC = ROOT / "docs" / "architecture" / "datastore-mode.md"  # datastore mode contract doc
README_DOC = ROOT / "README.md"  # top-level user README

DATASTORE_SUBCOMMANDS = tuple(  # every concrete `datastore <sub>` command registered by the CLI
    " ".join(spec.path)
    for spec in cmd_datastore.COMMANDS
    if len(spec.path) > 1
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_docs_cover_every_datastore_mode():
    enterprise = _read(ENTERPRISE_DOC)
    datastore = _read(DATASTORE_DOC)
    for mode in datastore_mode.MODES:
        assert f"`{mode}`" in enterprise, f"docs/enterprise.md missing mode {mode}"
        assert f"`{mode}`" in datastore, f"docs/architecture/datastore-mode.md missing mode {mode}"


def test_docs_cover_every_datastore_reason_code():
    enterprise = _read(ENTERPRISE_DOC)
    datastore = _read(DATASTORE_DOC)
    for reason in datastore_mode.REASONS:
        assert f"`{reason}`" in enterprise, f"docs/enterprise.md missing reason {reason}"
        assert f"`{reason}`" in datastore, f"docs/architecture/datastore-mode.md missing reason {reason}"


def test_enterprise_command_reference_lists_all_datastore_commands():
    enterprise = _read(ENTERPRISE_DOC)
    ref_section = enterprise[enterprise.index("## Break-glass and database command reference"):]
    assert DATASTORE_SUBCOMMANDS, "expected registered datastore subcommands"
    for cmd in DATASTORE_SUBCOMMANDS:
        assert cmd in ref_section, f"docs/enterprise.md command reference missing `{cmd}`"


def test_datastore_doc_references_all_datastore_commands():
    datastore = _read(DATASTORE_DOC)
    for cmd in DATASTORE_SUBCOMMANDS:
        assert cmd in datastore, f"docs/architecture/datastore-mode.md missing `{cmd}`"


def test_datastore_command_rows_name_every_option_and_who_needs_root():
    enterprise = _read(ENTERPRISE_DOC)
    rows = enterprise[enterprise.index("## Break-glass and database command reference"):].splitlines()
    for spec in cmd_datastore.COMMANDS:
        if len(spec.path) < 2:
            continue
        name = " ".join(spec.path)  # the command as the CLI registers it
        row = next(line for line in rows if line.startswith(f"| `{name}`") or line.startswith(f"| `{name} "))
        for arg in spec.args:
            assert arg.flags[0] in row, f"`{name}` row is missing {arg.flags[0]}"
        assert spec.requires_root or name == "datastore show", f"`{name}` needs no root but the docs say sudo"
    assert "except `datastore show`, which needs none" in enterprise


def test_docs_name_the_record_file_the_code_uses():
    record = (datastore_mode.AUTHORITY_DIR / datastore_mode.RECORD_NAME).as_posix()  # where root keeps the mode
    assert record in _read(ENTERPRISE_DOC)


def test_legacy_override_files_change_nothing_and_are_documented(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    glass = break_glass.break_glass_path()  # the retired sign-in override
    fallback = policy_break_glass._setup_code_fallback_path()  # the retired setup code switch
    assert tmp_path in glass.parents and tmp_path in fallback.parents
    glass.parent.mkdir(parents=True)
    glass.write_text('<break-glass version="1" login="off" network="open"/>\n', encoding="utf-8")
    fallback.write_text("off\n", encoding="ascii")
    assert break_glass.read_state() is not None  # control: the file is well formed
    assert not break_glass.is_active() and not break_glass.network_open()
    toggles = {"multiuser_login": True, "rbac": True, "setup_code_fallback": True}  # policy as stored
    assert break_glass.overlay_toggles(toggles) == toggles
    assert policy_break_glass.setup_code_fallback_effective(toggles, []) is True  # the "off" file is not read
    for doc in (ENTERPRISE_DOC, DATASTORE_DOC):
        text = _read(doc)
        assert glass.name in text and fallback.name in text and "ignored" in text


def test_no_proxy_is_trusted_while_sign_in_is_off_and_the_docs_say_so(monkeypatch):
    monkeypatch.setattr(proxy, "sign_in_gate", lambda: (False, None))
    assert proxy._read_network_state()[0] == ()
    assert "While Enterprise sign-in is off" in _read(ENTERPRISE_DOC)
    assert "While Enterprise sign-in is off" in _read(DATASTORE_DOC)


def test_unreadable_policy_answer_is_the_documented_503(monkeypatch):
    monkeypatch.setattr(datastore_mode, "db_unavailable_fields", lambda: {})
    answer = middleware._db_unavailable_response()  # what a sign-in gate returns without its policy
    assert answer.status_code == 503 and b"ent_db_unavailable" in answer.body
    for doc in (ENTERPRISE_DOC, DATASTORE_DOC):
        text = _read(doc)
        assert "ent_db_unavailable" in text and "LEGACY_SPLIT" in text


def test_readme_links_enterprise_and_datastore_docs():
    readme = _read(README_DOC)
    assert "(docs/enterprise.md)" in readme
    assert "(docs/architecture/datastore-mode.md)" in readme
