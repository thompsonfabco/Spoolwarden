import logging
import os
from pathlib import Path
import platform
import socket
import sys

import pytest

from fakes import loopback_pair, spoolman_fake as inventory_fake

loopback_pair.install()     # Windows: a socketpair whose wait is bounded, so a used-up loopback cannot hang a worker
# a skip, skipif or xfail in test_enterprise_*.py fails the run (enterprise_no_skip.py)
from enterprise_no_skip import (  # noqa: F401
    pytest_make_collect_report,
    pytest_runtest_call,
    pytest_runtest_makereport,
    pytest_runtest_setup,
)

# a test that leaves datastore_mode patched is put right and fails (datastore_harness/leak_guard.py)
from datastore_harness.leak_guard import pytest_runtest_teardown  # noqa: F401

# a test that runs over 5 minutes is named with its threads' stacks (late_report.py)
from late_report import pytest_configure, pytest_runtest_protocol, pytest_unconfigure  # noqa: F401

# Throwaway PostgreSQL fixtures (tools/testenv_plugin/sw_pg.py); psycopg is imported lazily inside fixtures only
_TESTENV_PLUGIN_DIR = str(Path(__file__).resolve().parents[2] / "tools" / "testenv_plugin")
if _TESTENV_PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _TESTENV_PLUGIN_DIR)
from sw_pg import (  # noqa: E402, F401
    pg_cluster,
    pg_db,
    pg_hub_db,
    pg_ident_db,
    pg_ro_db,
    pg_root_db,
    pg_role_conn,
    pg_store,
    pg_template_db,
    pg_web_db,
)
from sw_epg import epg, epg_hub, epg_root, epg_web  # noqa: E402, F401 - the filled ENTERPRISE_PG database
from sw_sources import home_turned_enterprise, split_enterprise  # noqa: E402, F401 - conversion sources
from sw_lanes import is_browser_file  # noqa: E402
import outside_ids  # noqa: E402
import sw_leftovers  # noqa: E402

collect_ignore = ["at02"]  # Acceptance cases run separately by explicit file path.


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    session.config.pluginmanager.register(outside_ids)  # for the whole run, not only the files under this folder
    if not hasattr(session.config, "workerinput"):  # once per run, not once per worker
        sw_leftovers.sweep()                        # servers and folders a killed run left


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Every test of a browser lane file (tools/testenv_plugin/sw_lanes.py) gets the browser_audit mark before `-m`
    selects: the recipes run it on the browser workers, never in the big non-browser run."""
    legacy_split = _legacy_split_files()
    for item in items:
        if is_browser_file(item.path.name):
            item.add_marker(pytest.mark.browser_audit)
        if item.path.name in legacy_split:      # Enterprise/PostgreSQL tests read a LEGACY_SPLIT record
            item.add_marker(pytest.mark.datastore_legacy_split)


@pytest.fixture(autouse=True)
def _test_run_stays_dumpable(monkeypatch):
    """The Hub's start and the catalog update close their process to the account (procguard); not the test run itself,
    whose tests read its `/proc` and fork into user namespaces."""
    from spoolwarden import procguard
    monkeypatch.setattr(procguard, "close_to_account", lambda: None)


@pytest.fixture(autouse=True)
def _restore_app_logger():
    """main() gives the spoolwarden logger, and the station's start-up the intake-station logger, its own handler and
    stops propagation; put both back after every test so later caplog-based tests still see records, whatever order
    the tests run in."""
    logs = [logging.getLogger(n) for n in ("spoolwarden", "intake-station")]
    saved = [(list(log.handlers), log.level, log.propagate) for log in logs]
    yield
    for log, (handlers, level, propagate) in zip(logs, saved):
        log.handlers[:], log.level, log.propagate = handlers, level, propagate


@pytest.fixture(autouse=True)
def _no_prints_of_another_test():
    """The bridge keeps prints it cannot store in memory, for the life of the process. Each test starts without those of
    the tests before it."""
    yield
    for module, names in (("settlement", ("_active", "_kept", "_storing")), ("last_print", ("_notes",))):
        loaded = sys.modules.get("spoolwarden.bridge." + module)
        for name in names if loaded else ():
            getattr(loaded, name).clear()


@pytest.fixture
def mountable(monkeypatch):
    """The demo may be switched on (`demo.MOUNTABLE` is False in the product until the seal's leak lists are empty): a
    test that calls `demo.start` takes this, so it runs the real start path."""
    from spoolwarden import demo
    monkeypatch.setattr(demo, "MOUNTABLE", True)


HOST_NAME = "workshop-hub"


@pytest.fixture(autouse=True)
def _no_kept_answers_of_another_test():
    """The Hub keeps some good answers for a short time, for the life of the process. Each test starts without them."""
    yield
    status = sys.modules.get("spoolwarden.status")
    if status is not None:
        status._unit_answers.clear()
    sink = sys.modules.get("spoolwarden.events.sink")
    if sink is not None:                # which store the events went to, as the test before it left it
        sink._USE_PG_LAST.clear()
        sink._USE_PG_MODE.clear()
    config = sys.modules.get("spoolwarden.config")
    if config is not None:              # a start without the database, as the test before it left it
        config.START_SHORT.clear()


@pytest.fixture(autouse=True)
def _made_up_host_name(monkeypatch):
    """No test sees this machine's real host name (it is owner data, and a test that asserted it passed on one PC
    only): every lookup the server code uses answers `workshop-hub`. A test that needs another name sets its own."""
    from spoolwarden import config
    monkeypatch.setattr(socket, "gethostname", lambda: HOST_NAME)
    monkeypatch.setattr(socket, "getfqdn", lambda name="": HOST_NAME)
    monkeypatch.setattr(platform, "node", lambda: HOST_NAME)
    real_getaddrinfo, real_gethostbyname = socket.getaddrinfo, socket.gethostbyname
    # the made-up name resolves here, at once, as a machine's own name does (no DNS wait in any test)
    def _fake_getaddrinfo(host, port, family=0, *a, **k):
        if str(host).lower() in (HOST_NAME, HOST_NAME + ".local"):
            host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
        return real_getaddrinfo(host, port, family, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", lambda host: "127.0.0.1" if str(host).lower() in (HOST_NAME, HOST_NAME + ".local")
                        else real_gethostbyname(host))
    monkeypatch.setitem(config.DEFAULTS, "server_name", HOST_NAME)    # read once, when config was imported
    if hasattr(os, "uname"):
        real = os.uname()
        monkeypatch.setattr(os, "uname", lambda: os.uname_result((real.sysname, HOST_NAME, *real[2:])))


@pytest.fixture(autouse=True)
def _roomy_disk_for_alerts(monkeypatch):
    """The status rows and the alert code measure the disk (alerts.py, EA3): no test result may depend on how full the
    machine running it is. Only calls made from alerts.py see a roomy disk; every other caller gets the real answer, and a
    test that wants a full disk sets `alerts.shutil.disk_usage` itself (the later patch wins)."""
    import shutil
    import sys
    from collections import namedtuple
    real, usage = shutil.disk_usage, namedtuple("usage", "total used free")

    def disk_usage(path):
        if sys._getframe(1).f_globals.get("__name__") == "spoolwarden.alerts":
            return usage(1000 * 1000 ** 3, 100 * 1000 ** 3, 900 * 1000 ** 3)
        return real(path)
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)


@pytest.fixture(autouse=True)
def _no_real_journal(monkeypatch):
    """No test writes audit lines into the machine's real journal (/dev/log on Linux and CI): a test that checks the
    journal route patches `cli._journal_address` itself."""
    from spoolwarden import cli
    monkeypatch.setattr(cli.context, "_journal_address", lambda: None)


# The places the server code writes on a real machine. Resolved per OS: on Windows "/etc" is C:\etc, which is where a
# test once left a real drop-in file.
SYSTEM_ROOTS = ("/etc", "/var/lib", "/var/backups", "/usr", "/opt", "/run")


def _system_path(path) -> bool:
    try:
        text = os.path.normcase(os.path.abspath(os.fsdecode(path)))
    except (TypeError, ValueError):
        return False
    for root in SYSTEM_ROOTS:
        root = os.path.normcase(os.path.abspath(root))
        if text == root or text.startswith(root + os.sep):
            return True
    return False


@pytest.fixture(autouse=True)
def system_writes(request, monkeypatch, tmp_path_factory):
    """No test writes outside its temp dirs. `apply.execute` and `refresh_station` default to a temp dir as their root
    (they default to `/`), and every write to a system path (/etc, /var/lib, /usr, /opt, /run ...) is refused and
    recorded; the test then fails at its end, naming each one. The list is this fixture's value: a test that
    plants a write on purpose empties it. A root-only test that works on real system paths on purpose (testenv --root)
    carries `@pytest.mark.real_system_paths("reason")` and is not guarded; the marker fails the test when it is not
    running as root."""
    import builtins
    import io
    from spoolwarden import apply
    root = tmp_path_factory.mktemp("sysroot")
    for fn in (apply.execute, apply.refresh_station):
        monkeypatch.setitem(fn.__kwdefaults__, "root", root)
    attempts: list[str] = []
    marker = request.node.get_closest_marker("real_system_paths")
    if marker is not None:
        if not (hasattr(os, "geteuid") and os.geteuid() == 0):
            pytest.fail("real_system_paths is for tests that run as root: " + str(marker.args[:1] or "no reason given"))
        yield attempts
        return

    def refuse(what, path):
        attempts.append(f"{what} {path}")
        raise PermissionError(f"test guard: a test must not write to the system path {path}")

    real_open, real_replace, real_rename, real_mkdir = io.open, os.replace, os.rename, os.mkdir

    def guarded_open(file, mode="r", *a, **k):
        if isinstance(file, (str, bytes, os.PathLike)) and any(c in str(mode) for c in "wax+") and _system_path(file):
            refuse("open", file)
        return real_open(file, mode, *a, **k)

    def guarded_replace(src, dst, *a, **k):
        if _system_path(dst):
            refuse("replace", dst)
        return real_replace(src, dst, *a, **k)

    def guarded_rename(src, dst, *a, **k):
        if _system_path(dst):
            refuse("rename", dst)
        return real_rename(src, dst, *a, **k)

    def guarded_mkdir(path, *a, **k):
        if _system_path(path):
            refuse("mkdir", path)
        return real_mkdir(path, *a, **k)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(os, "replace", guarded_replace)
    monkeypatch.setattr(os, "rename", guarded_rename)
    monkeypatch.setattr(os, "mkdir", guarded_mkdir)
    yield attempts
    assert not attempts, "the test wrote to the system path(s): " + "; ".join(attempts)


@pytest.fixture(autouse=True)
def _command_line_output(monkeypatch):
    """What the command line writes (glyphs, colour, width) is the same on every machine: ASCII glyphs, no colour,
    80 columns, a colour-capable terminal type (colour then follows the stream, as on a real machine, whatever TERM the
    tests run under), and the switches of the last run forgotten. A wait's progress line (the design's section 6.6:
    one line once 2 seconds pass with no other output) is out of reach, so a slow or loaded machine cannot add a line to
    an exact stderr check; a test of the line itself sets `output.PROGRESS_AFTER` to a small number."""
    from spoolwarden import output
    monkeypatch.setattr(output, "PROGRESS_AFTER", 3600.0)
    for name in ("NO_COLOR", "SPOOLWARDEN_PLAIN", "LC_ALL", "LC_CTYPE", "LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPOOLWARDEN_GLYPHS", "ascii")
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setenv("TERM", "xterm")
    output.reset()
    yield
    output.reset()


@pytest.fixture
def secret_terminal(monkeypatch):
    """Standard input counts as a terminal for the secret prompts: they then go to getpass (which the test replaces).
    Without it a secret prompt reads the next line of standard input, as it does when piped."""
    import sys
    from spoolwarden import secret_input
    monkeypatch.setattr(secret_input, "_isatty", lambda stream: stream is sys.stdin)


def old_rows(out: str) -> list[str]:
    """`status` output as the lines it had before (`OK   text`, `FAIL text`, `     fix: ...`, `--   text`), so a test
    of what a row says need not know the heading, glyph and wrapping of the new layout. The header, the group headings
    and the summary are left out; a row wrapped at the width is joined again. Any other line is an AssertionError, so a
    stray line, a wrong word or a row that lost its layout fails the test that reads the output through here."""
    import re
    from spoolwarden import status
    mark = {"OK": "OK   ", "needs a look": "FAIL ", "note": "--   "}
    rows: list[str] = []
    for n, line in enumerate(l for l in out.splitlines() if l.strip()):
        m = re.match(r"^(?:  [+!*o~x] |)([A-Za-z][A-Za-z ]*?)(?: {2,}|$)(.*)$", line)
        if line.startswith("  ") and not line.startswith(" " * 5) and m and m[1] in mark:
            rows.append(mark[m[1]] + m[2])
        elif line.startswith(" " * 18) and rows:
            text = line.strip()
            if text.startswith("Fix: "):
                rows.append("     fix: " + text[5:])
            else:
                rows[-1] += " " + text
        elif line in status.GROUPS or re.fullmatch(r"\d+ (?:needs? a look|OK|notes?)(?: - \d+ (?:needs? a look|OK|notes?))*", line) or (
                n == 0 and re.match(r"Spoolwarden \S+ - ", line)):
            continue
        else:
            raise AssertionError(f"a status line that is no row, heading, header or summary: {line!r}")
    return rows


def free_port() -> int:
    from fakes import serving
    return serving.free_port()


@pytest.fixture
def dead_port():
    """A port nothing can answer for the whole test: a socket bound and never listening, so a connection is refused
    and no other process (pytest runs side by side, and their fake servers draw from the same ports) can take it."""
    from fakes import serving
    sock = serving.bind()
    yield sock.getsockname()[1]
    sock.close()


@pytest.fixture
def inventory_api():
    """Base path defined independently of the product by the inventory protocol fake."""
    return inventory_fake.V1 + "/"


@pytest.fixture
def spoolman_fake_store():
    """In-memory data behind the fake Spoolman; seed or inspect it directly (reset per test)."""
    return inventory_fake.new_store()


fake_inventory = pytest.fixture(lambda spoolman_url: spoolman_url)  # the same address under a name that needs no old word


@pytest.fixture
def spoolman_url(spoolman_fake_store, monkeypatch):
    """The fake inventory's address. A Hub's settings reach it as they reach the built-in inventory (backend `native`
    at this address): for the test, this address is the native one."""
    from spoolwarden import inventory_backends
    for url in _serve(inventory_fake.app(spoolman_fake_store)):
        monkeypatch.setattr(inventory_backends, "NATIVE_URL", url)
        yield url


def _serve(asgi):
    """Serve `asgi` on a free 127.0.0.1 port in a thread (fakes.serving); yields its URL."""
    from fakes import serving
    running = serving.start(asgi)
    try:
        yield running.url
    finally:
        running.stop()


@pytest.fixture
def fake_reader():
    """The fake local label reader: (url, data); change `data` (local_reader_fake.new_data) to steer it."""
    from fakes import local_reader_fake
    data = local_reader_fake.new_data()
    for url in _serve(local_reader_fake.app(data)):
        yield url, data


@pytest.fixture(autouse=True)
def _no_real_spoolman_for_the_storage_screens(monkeypatch):
    """`config` and `config show` ask Spoolman how full the storage locations are; a test never reaches a real one."""
    from spoolwarden import locations_cli

    class NoSpools:
        def get(self, path):
            return []
    monkeypatch.setattr(locations_cli, "default_spoolman", lambda: NoSpools())


@pytest.fixture(autouse=True)
def _one_job_per_test(monkeypatch):
    """Each test is its own job for steps.py: no step owner in the environment and no Steps made yet (a real job is
    one process; the tests run many commands in one)."""
    from spoolwarden import steps
    monkeypatch.delenv(steps.ENV, raising=False)
    monkeypatch.setattr(steps, "_made_here", False)


DATASTORE_HARNESS = Path(__file__).resolve().parent / "datastore_harness"  # the child hook folder
DATASTORE_RECORD_ENV = "SPOOLWARDEN_TEST_DATASTORE_RECORD"  # the record path a child process reads
LEGACY_SPLIT_LIST = DATASTORE_HARNESS / "legacy_split_files.txt"  # the files whose tests get LEGACY_SPLIT
_TEST_RECORDS: dict[str, bytes] = {}  # the rendered temporary records by mode (HOME, LEGACY_SPLIT), made once each


def _legacy_split_files() -> frozenset[str]:
    """The test file names of LEGACY_SPLIT_LIST (comments and blank lines skipped)."""
    lines = LEGACY_SPLIT_LIST.read_text(encoding="utf-8").splitlines()
    return frozenset(ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#"))


@pytest.fixture(autouse=True)
def _datastore_home_record(request, tmp_path_factory):
    """Use a temporary HOME record independent of each test's settings directory.
    Tests in LEGACY_SPLIT_LIST (Enterprise/PostgreSQL)
    read a LEGACY_SPLIT record instead: the mode in which both stores are allowed, as today. A child Python process gets the same record through the test-only
    sitecustomize on PYTHONPATH (a `python -I` child only through its named launch line). Tests that manage
    the record themselves opt out with the `datastore_record` mark."""
    if request.node.get_closest_marker("datastore_record"):
        yield
        return
    from spoolwarden import datastore_mode as dm
    mode = dm.LEGACY_SPLIT if request.node.get_closest_marker("datastore_legacy_split") else dm.HOME
    if mode not in _TEST_RECORDS:
        _TEST_RECORDS[mode] = dm.render(dm.Record(mode=mode, changed_at="2026-01-01T00:00:00Z", release="test"))
    path = tmp_path_factory.mktemp("authority") / dm.RECORD_NAME
    if os.name == "nt":
        # CPython on Windows can report creation time via stat and change time via fstat
        # for st_ctime_ns. Give this new synthetic file a single generation before the
        # first real read, even if creation and writing span different clock ticks.
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class FileBasicInfo(ctypes.Structure):
            _fields_ = [("creation", ctypes.c_longlong), ("access", ctypes.c_longlong),
                        ("write", ctypes.c_longlong), ("change", ctypes.c_longlong),
                        ("attributes", wintypes.DWORD)]

        set_info = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
        set_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(FileBasicInfo), wintypes.DWORD)
        set_info.restype = wintypes.BOOL
        with path.open("xb") as record:
            record.write(_TEST_RECORDS[mode])
            record.flush()
            # FILETIME counts 100 ns ticks from 1601. Use the actual write time.
            ticks = os.fstat(record.fileno()).st_mtime_ns // 100 + 116444736000000000
            info = FileBasicInfo(ticks, 0, ticks, ticks, 0)
            if not set_info(msvcrt.get_osfhandle(record.fileno()), 0, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            created = os.fstat(record.fileno())
    else:
        path.write_bytes(_TEST_RECORDS[mode])
    # its own MonkeyPatch, not the test's: a test body's `monkeypatch.undo()` must not take the record away
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dm, "record_path", lambda: path)
        if os.name == "nt" and mode == dm.LEGACY_SPLIT:
            # use the fixture record for the fixed Windows state, keeping Windows lock and path behavior.
            state = dm._read_uncached(path)
            if state.mode != mode or not state.ok or state.record != dm.parse(_TEST_RECORDS[mode]):
                pytest.fail(f"unexpected temporary datastore record: {state.mode} {state.reason} {state.detail}")
            with path.open("rb") as check:
                if (not os.path.samestat(created, os.fstat(check.fileno()))
                        or check.read(len(_TEST_RECORDS[mode]) + 1) != _TEST_RECORDS[mode]
                        or not os.path.samestat(created, os.stat(path, follow_symlinks=False))):
                    pytest.fail("temporary datastore record changed after creation")
            mp.setattr(dm, "_WINDOWS_STATE", state)
        windows_state = dm._WINDOWS_STATE  # Expected fixture state after the test finishes.
        mp.setenv(DATASTORE_RECORD_ENV, str(path))
        old = os.environ.get("PYTHONPATH")
        hook_path = str(DATASTORE_HARNESS) + (os.pathsep + old if old else "")   # the child hook in front
        mp.setenv("PYTHONPATH", hook_path)
        dm.forget_cache()
        yield
        dm.forget_cache()
        # self-check: a test without the mark that patched these through its own
        # `monkeypatch` would put the harness's values back after this context restored the real ones, leaking the
        # record into later tests of the worker. Fail loudly instead.
        leaked = [name for name, ok in (("datastore_mode.record_path", dm.record_path() == path),
                                        (DATASTORE_RECORD_ENV, os.environ.get(DATASTORE_RECORD_ENV) == str(path)),
                                        ("PYTHONPATH", os.environ.get("PYTHONPATH") == hook_path)) if not ok]
        if os.name == "nt" and dm._WINDOWS_STATE is not windows_state:
            leaked.append("datastore_mode._WINDOWS_STATE")
        if leaked:
            pytest.fail("this test patched the datastore harness's own values without the datastore_record mark: "
                        + ", ".join(leaked), pytrace=False)


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    """Tests that read the printer registry indirectly (camera sources pin TLS leaves through it) never touch the
    real /var/lib/filament-kit; a test's own FK_STATE still wins."""
    monkeypatch.setenv("FK_STATE", str(tmp_path / "fk-state"))


@pytest.fixture
def provision_audit_parent(monkeypatch):
    """Prepare only the service parent after the test has selected its temporary state folder."""
    def provision():
        from spoolwarden import perms
        from spoolwarden.apply import executor
        from spoolwarden.enterprise.store import audit_spool

        parent = audit_spool.spool_dir("service").parent
        if os.name == "nt":
            # Windows has no Enterprise installer. The temporary folder belongs to the test account.
            parent.mkdir(parents=True, exist_ok=True, mode=perms.get("state/enterprise").mode)
        else:
            with monkeypatch.context() as patch:
                patch.setattr(perms, "ids", lambda perm: (os.getuid(), os.getgid()))
                executor._ensure_service_spool_parent()

    return provision


@pytest.fixture(autouse=True)
def _library_snapshot(monkeypatch):
    """The program ships no library entries (they are downloaded), so on its first library access in a test's state
    directory (whatever FK_STATE the test chose) the snapshot is installed there as a downloaded copy: the
    production path. Tests of the empty case request the `no_library` fixture."""
    from libsnap import install_snapshot
    from spoolwarden import library
    real = library._dir
    done = set()

    def _dir():
        d = real()
        if d not in done:
            done.add(d)
            install_snapshot(d.parent)
        return d

    monkeypatch.setattr(library, "_dir", _dir)
    monkeypatch.setattr(library, "_real_dir", real, raising=False)


@pytest.fixture
def no_library(monkeypatch):
    """A fresh install: nothing downloaded."""
    from spoolwarden import library
    monkeypatch.setattr(library, "_dir", library._real_dir)


@pytest.fixture(autouse=True)
def _no_real_kit_paths(tmp_path_factory, monkeypatch):
    """Every test starts with FK_ETC/FK_STATE/FK_OPT in a temp folder, so a test that forgets its own never writes
    (or reads) the real /etc/filament-kit, /var/lib/filament-kit or /opt/filament-kit; on Windows those resolve to
    C:/etc/... and a stray config there changed other tests' builds. Tests that set their own still win."""
    base = tmp_path_factory.mktemp("kit-paths")
    for name in ("etc", "state", "opt"):
        (base / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(base / name))


@pytest.fixture(autouse=True)
def _no_host_postgres(request, tmp_path_factory, monkeypatch):
    """No test reads this computer's /etc/postgresql: runners share a host, and a real-cluster test (testenv --root)
    puts a cluster named spoolwarden there while others run. The program's reads below "/" go to an empty folder, and
    pg_lsclusters is pointed at it too (the install scripts' tests name their own PG_ETC). A test marked
    real_system_paths asks for the real one; a test that names its own root keeps it."""
    if request.node.get_closest_marker("real_system_paths"):
        return
    from spoolwarden import pg_release
    from spoolwarden.enterprise.store import cluster
    empty = tmp_path_factory.mktemp("no-postgres")  # a root with no cluster below it
    conf_root = empty / "etc" / "postgresql"  # what stands for /etc/postgresql
    conf_root.mkdir(parents=True)
    monkeypatch.setenv("PG_CLUSTER_CONF_ROOT", str(conf_root))    # where postgresql-common's tools look
    major_of, dir_of = pg_release.cluster_major, cluster.cluster_etc_dir

    def cluster_major(*, root: Path = Path("/")):
        return major_of(root=empty if Path(root) == Path("/") else root)

    def cluster_etc_dir(major, *, root: Path = Path("/"), name: str = cluster.CLUSTER_NAME):
        return dir_of(major, root=empty if Path(root) == Path("/") else root, name=name)

    monkeypatch.setattr(pg_release, "cluster_major", cluster_major)
    monkeypatch.setattr(cluster, "cluster_etc_dir", cluster_etc_dir)


def wait_for_reader_seen_threads(timeout: float = 15.0) -> None:
    """reader_api.Reader hands a reader's call to the Hub on a daemon thread named `reader-seen`, off the request.
    Every test that calls a /reader route leaves one running; it must end inside its test, or it runs on later, with
    the test's folders gone and FK_STATE unset, and writes to the default state folder (on Windows the drive's
    var/lib/filament-kit folder, which the system_writes guard then reports against whichever test is running: seen in test_reader_hub_nomcp)."""
    import threading
    for t in threading.enumerate():
        if t.name == "reader-seen" and t is not threading.current_thread():
            t.join(timeout)
            assert not t.is_alive(), f"the reader-seen thread did not end within {timeout} s"


@pytest.fixture(autouse=True)
def _reader_seen_threads_end(monkeypatch, system_writes, _state_dir, _no_real_kit_paths):
    """Asks for the fixtures it must end before (the guard's check, the temp folders and environment), so it tears down first."""
    yield
    wait_for_reader_seen_threads()


@pytest.fixture(autouse=True)
def _push_feed_threads_end(monkeypatch, system_writes, _state_dir, _no_real_kit_paths):
    """A web unit built with web.push on starts the daemon thread `push-feed`, which no test stops. It runs on into
    later tests and pairs itself into their folders (kit_token, the pairings), where a conversion then finds its source
    changed. Ends the feeds this test started; a longer-lived fixture's feed is older and stays."""
    import threading
    before = set(threading.enumerate())     # the threads that are not this test's
    yield
    feeds = [t for t in threading.enumerate() if t.name == "push-feed" and t not in before]     # this test's feeds
    for t in feeds:
        t.stop_flag.set()
    for t in feeds:
        t.join(15.0)
        assert not t.is_alive(), "the push-feed thread did not end within 15 s"


@pytest.fixture
def moonraker():
    """A running FakeMoonraker (tests/fakes/fake_moonraker.py); `.host`, `.port` set; stopped after the test."""
    from fakes.fake_moonraker import FakeMoonraker
    fake = FakeMoonraker()
    fake.host, fake.port, stop = fake.serve()
    yield fake
    stop()


@pytest.fixture(autouse=True)
def _no_running_kit_server(monkeypatch):
    """`printer map` and `printer report` ask a running kit server first (cli._server_api). A test is never served by
    whatever kit may run on this machine: no server, unless the test sets up its own."""
    from spoolwarden import cli
    monkeypatch.setattr(cli.context, "_server_api", lambda: None)


@pytest.fixture(autouse=True)
def _fresh_refusal_lines():
    """The Hub writes one refusal line a minute (Setup route and reason; path check); each test starts with none written."""
    import sys
    mod = sys.modules.get("spoolwarden.setup_page.refusal_log")
    if mod is not None:
        mod._LINES, mod._DATASTORE_LINES, mod._PATH_LINES = mod.RefusalLines(), mod.RefusalLines(), mod.RefusalLines()


@pytest.fixture(autouse=True)
def _fresh_trusted_proxy_cache():
    """setup_page caches the trusted proxies for a few seconds; each test starts with none cached (only when a test
    before it imported setup_page: importing it here would change what the base-install tests see loaded)."""
    import sys
    mod = sys.modules.get("spoolwarden.setup_page.proxy")
    if mod is not None:
        mod._proxy_cache.update({"until": 0.0, "gen": -1, "nets": None, "last": None})
