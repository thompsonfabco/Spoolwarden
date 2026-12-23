"""Consistency checks for operator documentation and datastore mode contracts."""
import argparse
import ast
import ipaddress
import os
from pathlib import Path
import re

import pytest

from spoolwarden import config, datastore_mode, hostlayout, modules, output, status
from spoolwarden.cli import _build_parser, cmd_datastore, cmd_enterprise, context, enterprise_ops
from spoolwarden.enterprise import sessions, users
from spoolwarden.enterprise import policy as enterprise_policy
from spoolwarden.enterprise.policy import break_glass as policy_break_glass
from spoolwarden.enterprise.store import activation_archive, admin_ops, audit_spool, break_glass, conversion_freeze
from spoolwarden.enterprise.store import conversion_preflight, remote
from spoolwarden.enterprise.store.health import probes
from spoolwarden.enterprise.store.restore import command as restore_command
from spoolwarden.setup_page import proxy
from test_settings_loss_gates import _fault, _hub, _unavailable, install, policy  # noqa: F401 - fixtures

ROOT = Path(__file__).resolve().parents[2]  # repository root directory
ENTERPRISE_DOC = ROOT / "docs" / "enterprise.md"  # Enterprise operator guide
DATASTORE_DOC = ROOT / "docs" / "architecture" / "datastore-mode.md"  # datastore mode contract doc
README_DOC = ROOT / "README.md"  # top-level user README

DATASTORE_SUBCOMMANDS = tuple(  # every concrete `datastore <sub>` command registered by the CLI
    " ".join(spec.path)
    for spec in cmd_datastore.COMMANDS
    if len(spec.path) > 1
)


REFERENCED_ROOTS = ("enterprise", "datastore", "backup", "restore")  # every command under these has a reference row
GLOBAL_SWITCHES = {"--color", "--plain", "--no-progress", "--numbered", "--json", "--quiet", "-q"}  # any command


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _subcommands(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    return next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)


def _options(parser: argparse.ArgumentParser) -> list[tuple[str, ...]]:
    return [tuple(a.option_strings) for a in parser._actions
            if a.option_strings and not isinstance(a, argparse._HelpAction) and a.help != argparse.SUPPRESS]


def _walk(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()):
    """Every command the program takes: a parser without subcommands, or one that has options of its own."""
    subs = _subcommands(parser)
    if path and (subs is None or _options(parser)):
        yield path, parser
    for name, child in (subs.choices.items() if subs else ()):
        yield from _walk(child, (*path, name))


def _reference_rows() -> list[tuple[list[str], str]]:
    """(the commands of the first column, the whole row) for each row of the command reference."""
    text = _read(ENTERPRISE_DOC)
    section = text[text.index("## Break-glass and database command reference"):].split("\n## ")[0]
    rows = []  # one entry per table row
    for line in section.splitlines():
        if line.startswith("| `"):
            spans = re.findall(r"`([^`]+)`", re.split(r"(?<!\\)\|", line)[1])
            rows.append(([s if s.split()[0] in REFERENCED_ROOTS else f"enterprise {s}"
                          for s in spans if s[0].isalpha()], line))
    return rows


def _named_commands(text: str) -> list[str]:
    """Every command a document writes out: `sudo spoolwarden ...` in text or a code block, and the short forms
    `datastore ...`, `enterprise ...` and `restore --...`."""
    fence = re.compile(r"^ *```.*?^ *```", re.M | re.S)
    spans = [line.strip() for block in fence.findall(text) for line in block.splitlines()]
    spans += [" ".join(s.split()) for s in re.findall(r"`([^`]+)`", fence.sub("", text))]
    found = []  # each as the words after `spoolwarden`
    for span in spans:
        full = re.match(r"(?:sudo )?spoolwarden (.+)", span)
        if full:
            found.append(full[1].split(" # ")[0])
        elif re.match(r"(?:enterprise|datastore) [a-z]|restore --", span):
            found.append(span)
    return found


def _unknown_in(command: str) -> str:
    """What in a written command the program does not take; "" when all of it is known."""
    parser = _build_parser()[0]
    options = {flag for action in parser._actions for flag in action.option_strings}
    words = [w.strip("[].,;") for w in re.split(r"\s+|\\?\|", command)]
    for word in filter(None, words):
        subs = _subcommands(parser)
        if word.startswith("-"):
            if word.split("=")[0] not in options | GLOBAL_SWITCHES:
                return word
        elif subs and word in subs.choices:
            parser = subs.choices[word]
            options |= {flag for action in parser._actions for flag in action.option_strings}
        elif subs and all(a.option_strings or a is subs for a in parser._actions) and re.fullmatch(r"[a-z][a-z-]*", word):
            return word
    return ""


def test_reference_has_a_row_for_every_command_and_option():
    rows = _reference_rows()
    missing = []  # commands and options the program takes and the reference does not name
    for path, parser in _walk(_build_parser()[0]):
        if path[0] not in REFERENCED_ROOTS:
            continue
        name = " ".join(path)
        mine = [line for commands, line in rows if any(c == name or c.startswith(name + " ") for c in commands)]
        if not mine:
            missing.append(name)
            continue
        for flags in _options(parser):
            if not any(re.search(re.escape(flag) + r"(?![\w-])", line) for flag in flags for line in mine):
                missing.append(f"{name} {flags[-1]}")
    assert not missing


@pytest.mark.parametrize("doc", (ENTERPRISE_DOC, DATASTORE_DOC, README_DOC), ids=lambda p: p.name)
def test_docs_write_no_command_or_option_the_program_does_not_take(doc):
    written = _named_commands(_read(doc))
    if doc == ENTERPRISE_DOC:
        written += [c for commands, _line in _reference_rows() for c in commands]
    assert written
    assert not {c: _unknown_in(c) for c in written if _unknown_in(c)}


def test_the_command_check_sees_an_invented_command_and_option():
    assert _unknown_in("datastore forget") == "forget"
    assert _unknown_in("enterprise db restore --force") == "--force"
    assert _unknown_in("datastore migrate --keep existing|source") == ""
    assert _named_commands("Run `sudo spoolwarden datastore\nshow`.\n```\nspoolwarden pair\n```\n") == [
        "pair", "datastore show"]


@pytest.mark.parametrize("doc, header, known", (
    (ENTERPRISE_DOC, "| Mode in Checks |", datastore_mode.MODES),
    (DATASTORE_DOC, "| Recorded mode |", datastore_mode.MODES),
    (ENTERPRISE_DOC, "| Reason | Meaning |", datastore_mode.REASONS),
    (DATASTORE_DOC, "| Reason | Operator message |", datastore_mode.REASONS),
), ids=("enterprise-modes", "datastore-modes", "enterprise-reasons", "datastore-reasons"))
def test_mode_and_reason_tables_list_exactly_what_the_code_has(doc, header, known):
    text = _read(doc)
    table = text[text.index(header):].split("\n\n")[0]
    assert set(re.findall(r"^\| `([A-Za-z_]+)` \|", table, re.M)) == set(known)


def test_datastore_commands_refuse_demo_mode_as_the_docs_say(monkeypatch):
    class Refused(Exception):
        """The demo refusal was reached."""

    def refuse():
        raise Refused

    monkeypatch.setattr(context, "_is_root", lambda: True)
    monkeypatch.setattr(cmd_datastore.demo, "stop", refuse)
    for spec in cmd_datastore.COMMANDS:
        if len(spec.path) == 2 and spec.path[1] not in ("show", "check-start"):
            with pytest.raises(Refused):
                spec.handler(argparse.Namespace())
    for doc in (ENTERPRISE_DOC, DATASTORE_DOC):
        assert ("commands other than `datastore show` and `datastore check-start`" in _read(doc)), doc.name


def test_conversion_text_states_the_limits_the_code_uses():
    text = " ".join(_read(ENTERPRISE_DOC).split())
    assert f"in the last {conversion_preflight.MAX_BACKUP_AGE / 3600:g} hours" in text
    assert f"at least {conversion_preflight.SPACE_FLOOR >> 20} MiB" in text
    assert conversion_preflight.STAGING_FACTOR == 4 and "at least four times the size" in text
    assert f"removed after {activation_archive.RETENTION_DAYS} days" in text
    assert f"`{activation_archive.ARCHIVE.as_posix()}/<cutover id>`" in text
    assert f"`{conversion_freeze.WORK.as_posix()}`" in text
    assert f"exceeds {probes.DISK_WARN_PERCENT:g}% full" in text


def test_docs_say_the_postgresql_restore_is_refused_while_it_is():
    assert restore_command.RESTORE_COMMAND_OPEN is False  # when it opens, the text below has to change
    text = " ".join(_read(ENTERPRISE_DOC).split())
    assert "This release cannot restore the backup of a Hub on PostgreSQL" in text
    assert "The backup of a Hub on PostgreSQL is refused in this release" in text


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
        assert spec.requires_root == (name != "datastore show"), f"`{name}` root need differs from the docs"
    assert ("except `datastore show`, `enterprise status` and `enterprise devices` without options, which need none"
            in enterprise)


def test_datastore_show_runs_without_root(monkeypatch, capsys):
    monkeypatch.setattr(context, "_require_root", lambda: False)
    assert cmd_datastore._handle_show(argparse.Namespace()) != output.NEEDS_SUDO
    assert capsys.readouterr().out


def test_enterprise_commands_need_root_as_the_docs_say(monkeypatch):
    enterprise = _read(ENTERPRISE_DOC)
    table = enterprise[enterprise.index("## Break-glass and database command reference"):].split("\n## ")[0]
    named = set(re.findall(r"`(?:enterprise )?([a-z]+(?:-[a-z]+)*)[^`]*`",
                           "".join(re.split(r"(?<!\\)\|", line)[1] for line in table.splitlines()
                                   if line.startswith("| `enterprise "))))  # sub-commands in the first column
    assert {"status", "devices", "db", "audit", "policy", "key-import", "passkey"} <= named
    refused = object()  # what a command returns when it asks for sudo
    monkeypatch.setattr(context, "_is_root", lambda: False)
    monkeypatch.setattr(output, "need_sudo", lambda _command: refused)
    monkeypatch.setattr(config, "load", lambda: {})
    monkeypatch.setattr(modules, "enabled", lambda _cfg: set())
    monkeypatch.setattr(enterprise_policy, "load_policy", lambda **_kw: {"toggles": {}, "devices": {}})
    for sub in sorted(named):
        args = argparse.Namespace(enterprise_cmd=sub, legacy=None, role=None)
        answer = cmd_enterprise._cmd_enterprise(args)
        assert (answer is refused) == (sub not in ("status", "devices")), f"`enterprise {sub}` root need"
    change = argparse.Namespace(enterprise_cmd="devices", legacy="block", role=None)
    assert enterprise_ops._enterprise_devices(change) is refused
    assert ("`enterprise status`, `enterprise devices` without options and `enterprise db dba-script` only print, "
            "and record no audit event") in enterprise


def test_migrate_row_warns_that_activation_is_final():
    row = next(line for line in _read(ENTERPRISE_DOC).splitlines() if line.startswith("| `datastore migrate"))
    assert "activation cannot be undone" in row and "stops the Hub" in row


def test_ignored_emergency_files_have_the_documented_severity(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path))
    glass = tmp_path / "enterprise" / "break-glass.xml"  # a retired override file left behind
    glass.parent.mkdir()
    glass.write_text("x", encoding="ascii")
    rows = list(status._ignored_emergency_files())
    assert [row.state for row in rows] == [status.FAIL]
    assert "| Ignored recovery files (`fail`) |" in _read(ENTERPRISE_DOC)


def test_docs_name_the_record_file_the_code_uses():
    record = (datastore_mode.AUTHORITY_DIR / datastore_mode.RECORD_NAME).as_posix()  # where root keeps the mode
    assert record in _read(ENTERPRISE_DOC)


def test_legacy_override_files_change_nothing_and_are_documented(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path))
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
        assert glass.name in text and fallback.name in text
        assert re.search(r"`setup_code_fallback`\) are ignored\s+in every mode", text), doc.name


def test_no_proxy_is_trusted_while_sign_in_is_off_and_the_docs_say_so(monkeypatch):
    monkeypatch.setattr(proxy, "sign_in_gate", lambda: (False, None))
    assert proxy._read_network_state()[0] == ()
    for doc, sentence in (
            (ENTERPRISE_DOC, "the Hub trusts no proxy (the login policy `multiuser_login` does not change this): "
                             "it ignores the listed ones and `X-Forwarded-For` and uses the address that connected."),
            (DATASTORE_DOC, "no proxy is trusted: the Hub does not read `X-Forwarded-For` and uses the direct peer "
                            "address.")):
        text = _read(doc)
        assert "While the Enterprise module is off and the database mode does not force sign-in" in text
        assert sentence in text, doc.name


@pytest.mark.datastore_record  # writes its own mode record
@pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")
def test_unreadable_policy_answer_is_the_documented_503(install, policy):  # noqa: F811 - the imported fixtures
    etc = install(datastore_mode.LEGACY_SPLIT)
    policy.signin = None  # PostgreSQL is down
    hub = _hub()
    _fault(etc, "missing")
    _unavailable(hub.get("/setup/api/devices"), datastore_mode.LEGACY_SPLIT)  # through the real sign-in gate
    for doc in (ENTERPRISE_DOC, DATASTORE_DOC):
        text = _read(doc)
        assert "ent_db_unavailable" in text and "LEGACY_SPLIT" in text


def test_datastore_doc_states_conversion_stale_dataset_and_network_recovery():
    datastore = _read(DATASTORE_DOC)
    assert "`sudo spoolwarden datastore migrate` converts a real installation to unified PostgreSQL." in datastore
    assert "provides no command" not in datastore
    assert "an unreadable cutover table, `migration_interrupted` or `stale_dataset`." in datastore  # revalidate refuses
    assert ("For `stale_dataset`, `sudo spoolwarden datastore verify` shows the facts; when this database is the "
            "intended one, run `sudo spoolwarden datastore rebind`.") in datastore
    assert "Network recovery through an override file is refused in every mode." in datastore


def test_print_only_enterprise_commands_record_no_audit_event(monkeypatch):
    recorded = []  # every audit event any command tried to store or spool
    record = lambda *args, **kwargs: recorded.append((args, kwargs))  # noqa: E731
    for name in dir(enterprise_ops.event_sink):
        if name.startswith("emit"):
            monkeypatch.setattr(enterprise_ops.event_sink, name, record)
    monkeypatch.setattr(audit_spool, "spool_event", record)
    enterprise_ops._enterprise_audit("enterprise.control", {})
    assert recorded  # control: a recorded event is seen here
    recorded.clear()
    monkeypatch.setattr(context, "_is_root", lambda: True)
    monkeypatch.setattr(config, "load", lambda: {})
    monkeypatch.setattr(modules, "enabled", lambda _cfg: {"enterprise"})
    monkeypatch.setattr(enterprise_policy, "load_policy", lambda **_kw: {"toggles": {}, "devices": {}})
    monkeypatch.setattr(users, "list_users", lambda *a, **kw: [])
    monkeypatch.setattr(sessions, "list_sessions", lambda *a, **kw: [])
    database = {"mode": "remote", "server": {"host": "db.example", "hostaddr": "192.0.2.1"}, "roles": {}}
    monkeypatch.setattr(admin_ops, "read_database_config", lambda: database)
    monkeypatch.setattr(remote, "render_dba_script", lambda _cfg: "-- script")
    for args in (argparse.Namespace(enterprise_cmd="status"),
                 argparse.Namespace(enterprise_cmd="devices", legacy=None, role=None),
                 argparse.Namespace(enterprise_cmd="db", db_cmd="dba-script")):
        assert cmd_enterprise._cmd_enterprise(args) == 0, args.enterprise_cmd
        assert not recorded, f"`enterprise {args.enterprise_cmd}` recorded an audit event"


@pytest.mark.datastore_record  # writes its own mode record
@pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")
def test_listed_proxies_are_trusted_with_the_login_policy_off(install, policy, monkeypatch):  # noqa: F811
    install(datastore_mode.LEGACY_SPLIT)  # Enterprise module on
    document = {"toggles": {"multiuser_login": False}, "network": {"trusted_proxies": ["192.0.2.10/32"]}}
    monkeypatch.setattr(enterprise_policy, "load_policy", lambda **_kw: document)
    assert proxy._read_network_state()[0] == (ipaddress.ip_network("192.0.2.10/32"),)


def test_readme_links_enterprise_and_datastore_docs():
    readme = _read(README_DOC)
    assert "(docs/enterprise.md)" in readme
    assert "(docs/architecture/datastore-mode.md)" in readme


def test_the_preflight_names_only_commands_the_program_takes():
    """F75: every `sudo spoolwarden ...` written in the check before a conversion."""
    source = Path(conversion_preflight.__file__).read_text(encoding="utf-8")
    words = r"(?:--)?[A-Za-z][\w-]*"  # one word of a written command; punctuation ends the command
    written = {found for node in ast.walk(ast.parse(source))
               if isinstance(node, ast.Constant) and isinstance(node.value, str)
               for found in re.findall(rf"sudo spoolwarden ({words}(?: {words})*)", node.value)}
    assert {"backup create", "restore ZIP"} <= written
    assert not {c: _unknown_in(c) for c in written if _unknown_in(c)}
    assert conversion_preflight.BACKUP_ACTION == "sudo spoolwarden backup create"
    assert f"restore {hostlayout.ETC_DIR}/enterprise/database.xml " in conversion_preflight.DATABASE_ACTIONS["settings"]
