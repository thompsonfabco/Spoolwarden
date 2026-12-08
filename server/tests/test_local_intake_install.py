"""Installing, upgrading and removing the local label reader from its signed release (local_intake_install.py), the
CLI commands and the setup page's plan and jobs, against a fake signed release (never a real download)."""
from __future__ import annotations

import io
import json
import os
import tarfile

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from fakes import module_release_fake as mrf

from spoolwarden import cli, config, local_intake_install as lii, modules, release, helper as setup_helper
from spoolwarden.cli import cmd_intake, common as cli_common
from spoolwarden.profiles import statexml


@pytest.fixture(autouse=True)
def fk_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_LOCAL_INTAKE_STORE", str(tmp_path / "store"))
    cfg = config.load()
    modules.native_settings(cfg)      # the settings a 0.8.0 Hub has: the built-in inventory
    cfg["modules"] = {"server": True}
    config.save(cfg)


@pytest.fixture
def key(monkeypatch):
    priv = ed25519.Ed25519PrivateKey.generate()
    monkeypatch.setattr(lii, "MODULE_PUBKEY", mrf.pubkey(priv))
    return priv


@pytest.fixture
def server():
    made = []

    def make(releases):
        s = mrf.Served(releases)
        made.append(s)
        cfg = config.load()
        cfg.setdefault("local_intake", {})["api"] = s.api
        cfg["local_intake"]["repo"] = "o/r"
        config.save(cfg)
        return s
    yield make
    for s in made:
        s.close()


class Run:
    def __init__(self, rc=0):
        self.rc, self.calls = rc, []

    def __call__(self, cmd, log):
        self.calls.append(cmd)
        log("installer output line")
        return self.rc


def fetcher(s):
    return release.Fetcher(s.api)


# ---------------------------------------------------------------- the release check

def test_no_key_pinned_means_nothing_is_downloaded(server, monkeypatch):
    priv = ed25519.Ed25519PrivateKey.generate()
    s = server({"0.2.1": mrf.make_release(priv)})
    monkeypatch.setattr(lii, "MODULE_PUBKEY", "")
    with pytest.raises(lii.InstallError, match="no release key"):
        lii.plan(config.load(), fetcher=fetcher(s))
    assert s.requests == []


def test_the_plan_states_sizes_before_any_model_is_downloaded(key, server):
    s = server({"0.2.1": mrf.make_release(key)})
    p = lii.plan(config.load(), tier="cpu", fetcher=fetcher(s))
    assert p["version"] == "0.2.1" and p["installed"] is None and not p["upgrade"]
    assert p["tiers"]["cpu"] == {"download_mb": 180, "disk_mb": 420, "minutes": 3,
                                 "assets": ["cpu-models-0.2.1.tar.gz"], "fetched_at_install": ""}
    text = lii.plan_text(p)
    assert text[0] == "Install the local label reader 0.2.1, cpu tier, about 3 min."
    assert text[1:4] == ["Download now: 180 MB (required).",
                         "Also downloaded for the cpu tier: not stated by this release (missing: fetched_at_install).",
                         "Disk used in total: 420 MB."]
    assert any(t.startswith("Other tiers: auto: 900 MB download") for t in text)
    assert s.downloaded() == ["SHA256SUMS", "SHA256SUMS.sig", "manifest.json"]
    g = lii.plan_text(lii.plan(config.load(), tier="gpu", fetcher=fetcher(s)))
    assert ("Also downloaded for the gpu tier (optional): the base vision model from its publisher (about 5 GB). "
            "The release gives no size in MB for it, so it is not added to the figures here.") in g
    assert g.index("Download now: 900 MB (required).") < g.index(next(t for t in g if t.startswith("Also downloaded")))         < g.index("Disk used in total: 9800 MB.")


def test_the_cli_and_the_page_show_the_same_three_figures(key, server, capsys):
    s = server({"0.2.1": mrf.make_release(key, manifest_over={"tiers": {"gpu": {
        "assets": ["cpu-models-0.2.1.tar.gz"], "download_mb": 900, "disk_mb": 19500, "minutes": 25,
        "fetched_at_install": "Pinned base model (~16.6 GB)"}}})})
    config.save({**config.load(), "local_intake": {**config.load()["local_intake"], "tier": "gpu"}})
    assert cmd_intake.cmd_local_intake_plan(fetcher=fetcher(s)) == 0
    shown = capsys.readouterr().out
    sp = lii.saved_plan()                                   # what the page reads
    three = [t for t in sp["text"] if t.startswith(("Download now", "Also downloaded", "Disk used"))]
    assert [t[:12] for t in three] == ["Download now", "Also downloa", "Disk used in"]
    assert "Disk used in total: 19500 MB." in three and "Download now: 900 MB (required)." in three
    assert "Pinned base model (~16.6 GB)" in three[1]
    assert all(t in shown for t in three)


def test_a_manifest_without_the_size_fields_names_what_is_missing(key, server):
    s = server({"0.2.1": mrf.make_release(key, manifest_over={"tiers": {"cpu": {"assets": ["cpu-models-0.2.1.tar.gz"]}}})})
    p = lii.plan(config.load(), tier="cpu", fetcher=fetcher(s))
    assert p["sizes"]["cpu"]["missing"] == ["download_mb", "disk_mb", "fetched_at_install"]
    text = lii.plan_text(p)
    assert text[0] == "Install the local label reader 0.2.1, cpu tier."
    assert text[1:4] == ["Download now: not stated by this release (missing: download_mb).",
                         "Also downloaded for the cpu tier: not stated by this release (missing: fetched_at_install).",
                         "Disk used in total: not stated by this release (missing: disk_mb)."]


def test_an_empty_fetched_at_install_means_nothing_else_is_downloaded(key, server):
    s = server({"0.2.1": mrf.make_release(key, manifest_over={"tiers": {"cpu": {
        "assets": ["cpu-models-0.2.1.tar.gz"], "download_mb": 5, "disk_mb": 9, "fetched_at_install": ""}}})})
    p = lii.plan(config.load(), tier="cpu", fetcher=fetcher(s))
    assert p["sizes"]["cpu"]["missing"] == []
    assert "Also downloaded for the cpu tier (optional): nothing." in lii.plan_text(p)


@pytest.mark.parametrize("kw,match", [
    ({"tamper_sig": True}, "signature"),
    ({"manifest_over": {"api_version": "2.0"}}, "update the kit first"),
    ({"manifest_over": {"api_version": "0.9"}}, "newer reader release"),
    ({"manifest_over": {"kit_min": "9.0.0"}}, "needs Spoolwarden 9.0.0"),
    ({"manifest_over": {"tiers": {"cpu": {"assets": ["../x"]}}}}, "bad entry"),
])
def test_a_bad_release_is_refused(key, server, kw, match):
    s = server({"0.2.1": mrf.make_release(key, **kw)})
    with pytest.raises(lii.InstallError, match=match):
        lii.plan(config.load(), fetcher=fetcher(s))


def test_a_release_signed_with_another_key_is_refused(key, server):
    s = server({"0.2.1": mrf.make_release(ed25519.Ed25519PrivateKey.generate())})
    with pytest.raises(lii.InstallError, match="signature"):
        lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    assert lii.installed() is None


# ---------------------------------------------------------------- install, upgrade, remove

def test_install_downloads_checks_unpacks_and_runs_the_installer(key, server, tmp_path):
    s = server({"0.2.1": mrf.make_release(key)})
    run, said = Run(), []
    rec = lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=run, say=said.append)
    assert rec["version"] == "0.2.1" and rec["tier"] == "cpu" and rec["port"] == 7915 and lii.installed() == rec
    store = tmp_path / "store" / "0.2.1"
    assert (store / "assets" / "cpu-models-0.2.1.tar.gz").read_bytes() == b"CPU MODELS 0.2.1"
    assert not (store / "assets" / "gpu-adapter-0.2.1.tar.gz").exists()           # the cpu tier's assets only
    cmd = run.calls[0]
    script = store / "spoolwarden-vision-0.2.1" / "install" / "spoolwarden-vision.sh"
    assert cmd[0] == "bash" and cmd[1] == str(script)
    assert cmd[2:] == ["--tier", "cpu", "--port", "7915", "--host", "127.0.0.1", "--user", "spoolwarden-vision",
                       "--prefix", "/opt/spoolwarden-vision", "--assets", str(store / "assets")]
    assert "installer output line" in said and (store / "SHA256SUMS.sig").is_file()


def test_a_changed_asset_installs_nothing(key, server, tmp_path):
    s = server({"0.2.1": mrf.make_release(key, tamper_asset=True)})
    run = Run()
    with pytest.raises(lii.InstallError, match="does not match"):
        lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=run)
    assert not run.calls and lii.installed() is None and not any((tmp_path / "store").iterdir())


@pytest.mark.parametrize("tar,match", [
    (lambda v: mrf.code_tarball(v, extra=_entry("spoolwarden-vision-0.2.1/../../evil", 3)), "unexpected entry"),
    (lambda v: mrf.code_tarball(v, extra=_link("spoolwarden-vision-0.2.1/link")), "unexpected entry"),
    (lambda v: mrf.code_tarball(v, script=False), "has no spoolwarden-vision-0.2.1/install"),
])
def test_a_bad_tarball_installs_nothing(key, server, tar, match):
    s = server({"0.2.1": mrf.make_release(key, tarball=tar("0.2.1"))})
    run = Run()
    with pytest.raises(lii.InstallError, match=match):
        lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=run)
    assert not run.calls


def _entry(name, size):
    ti = tarfile.TarInfo(name)
    ti.size = size
    return ti


def _link(name):
    ti = tarfile.TarInfo(name)
    ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/passwd"
    return ti


def test_a_failed_installer_leaves_the_kit_as_it_was(key, server):
    s = server({"0.2.1": mrf.make_release(key)})
    with pytest.raises(lii.InstallError, match="installer failed"):
        lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run(rc=3))
    assert lii.installed() is None


def test_upgrade_keeps_the_release_before_and_prunes_older_ones(key, server, tmp_path):
    rels = {"0.2.1": mrf.make_release(key, "0.2.1")}
    s = server(rels)
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    rels["0.2.2"] = mrf.make_release(key, "0.2.2")
    p = lii.plan(config.load(), tier="cpu", fetcher=fetcher(s))
    assert p["upgrade"] and p["installed"] == "0.2.1" and lii.plan_text(p)[1].startswith("Upgrade to")
    rec = lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    assert rec["version"] == "0.2.2" and rec["previous"] == "0.2.1"
    rels["0.3.0"] = mrf.make_release(key, "0.3.0")
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    assert sorted(d.name for d in (tmp_path / "store").iterdir() if d.is_dir()) == ["0.2.2", "0.3.0"]
    assert (tmp_path / "store" / "installed.xml").is_file()        # the record lives in root's store


def test_remove_runs_the_installed_releases_uninstaller(key, server, tmp_path):
    s = server({"0.2.1": mrf.make_release(key)})
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    run = Run()
    assert lii.remove(run=run) is True
    assert run.calls[0][2:] == ["--uninstall", "--prefix", "/opt/spoolwarden-vision"]
    assert lii.installed() is None and not (tmp_path / "store").exists()
    assert lii.remove(run=Run()) is False


# ---------------------------------------------------------------- the CLI

@pytest.fixture
def applied(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.context, "_run_apply", lambda pairing=True: calls.append(config.load()) or 0)
    return calls


def test_cli_install_shows_the_plan_asks_then_switches_the_module_on(key, server, applied, fake_reader, monkeypatch,
                                                                     capsys):
    url, _ = fake_reader
    s = server({"0.2.1": mrf.make_release(key)})
    monkeypatch.setattr(cli_common, "_ask", lambda prompt: "n")
    assert cli.cmd_local_intake_install("cpu", None, False, fetcher=fetcher(s), run=Run()) == 0
    out = capsys.readouterr().out
    assert "Download now: 180 MB (required)." in out and "Disk used in total: 420 MB." in out         and "Nothing was installed." in out
    assert lii.installed() is None and not applied
    # the fake reader stands in for the installed one (the CLI points local_intake.url at the port it installed on)
    monkeypatch.setattr(lii, "wait_healthy", lambda cfg, *a, **k: lii.local_reader.health(
        {**cfg, "local_intake": {**cfg["local_intake"], "url": url}}))
    assert cli.cmd_local_intake_install("cpu", None, True, fetcher=fetcher(s), run=Run()) == 0
    cfg = config.load()
    assert cfg["modules"]["local_intake"] is True and cfg["local_intake"]["url"] == "http://127.0.0.1:7915"
    assert cfg["local_intake"]["tier"] == "cpu" and len(applied) == 1
    assert "The reader answers: version 0.2.2, API 1.0." in capsys.readouterr().out


def test_cli_install_says_when_the_reader_does_not_answer(key, server, applied, monkeypatch, capsys):
    s = server({"0.2.1": mrf.make_release(key)})
    monkeypatch.setattr(lii, "wait_healthy", lambda cfg, *a, **k: {"ok": False, "error": "it does not answer"})
    assert cli.cmd_local_intake_install(None, None, True, fetcher=fetcher(s), run=Run()) == 1
    assert "installed, but the reader does not answer yet: it does not answer" in capsys.readouterr().err


def test_cli_remove_leaves_orders_on_the_claude_reader(key, server, applied, capsys):
    """orders needs Claude, not the local reader: removing the reader keeps it."""
    s = server({"0.2.1": mrf.make_release(key)})
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    cfg = config.load()
    cfg["modules"].update(local_intake=True, ai_intake=True, orders=True)
    cfg["orders"] = {"file": "/x.json"}
    config.save(cfg)
    assert cmd_intake.cmd_local_intake_remove(True, run=Run()) == 0
    cfg = config.load()
    assert cfg["modules"]["local_intake"] is False and cfg["modules"]["orders"] is True
    assert "also turns off" not in capsys.readouterr().out and lii.installed() is None


def test_cli_remove_with_nothing_installed_and_the_module_off(capsys):
    assert cmd_intake.cmd_local_intake_remove(True) == 0
    assert "nothing to do" in capsys.readouterr().out


def test_cli_parses_the_commands(monkeypatch):
    seen = []
    monkeypatch.setattr(cli.cmd_intake, "cmd_local_intake_install", lambda *a, **k: seen.append(("install", a, k)) or 0)
    monkeypatch.setattr(cli.cmd_intake, "cmd_local_intake_remove", lambda *a: seen.append(("remove", a, {})) or 0)
    monkeypatch.setattr(cli.cmd_intake, "cmd_local_intake_plan", lambda: seen.append(("plan", (), {})) or 0)
    assert cli.main(["local-intake", "install", "--tier", "gpu", "--version", "0.2.2", "--yes"]) == 0
    assert cli.main(["local-intake", "install", "--yes", "--planned"]) == 0
    assert cli.main(["local-intake", "remove"]) == 0
    assert cli.main(["local-intake", "plan"]) == 0
    assert seen == [("install", ("gpu", "0.2.2", True), {"planned": False}),
                    ("install", (None, None, True), {"planned": True}), ("remove", (False,), {}), ("plan", (), {})]


# ---------------------------------------------------------------- the setup page

def test_the_page_runs_install_and_remove_as_jobs():
    assert setup_helper.JOBS["local_intake_plan"] == ("local-intake", "plan")
    assert setup_helper.JOBS["local_intake_install"] == ("local-intake", "install", "--yes", "--planned")
    assert setup_helper.JOBS["local_intake_remove"] == ("local-intake", "remove", "--yes")
    assert set(setup_helper.BUSY) == set(setup_helper.JOBS)


def test_the_page_reads_the_saved_plan_and_never_fetches(key, server, monkeypatch):
    """The kit server's unit cannot reach GitHub; the plan runs as a root job and the page
    reads what it saved."""
    from test_setup_page import Helper, client, make
    s = server({"0.2.1": mrf.make_release(key)})
    monkeypatch.setattr(lii, "default_fetcher", lambda cfg: (_ for _ in ()).throw(AssertionError("fetched")))
    cfg = config.load()
    cfg["web"] = {**cfg["web"], "lan": ["192.0.2.2/24"]}
    config.save(cfg)
    c = client(make([], Helper()))
    assert c.get("/setup/api/settings/local-intake/plan").json() == {"saved": None}
    monkeypatch.setattr(lii, "default_fetcher", lambda cfg: fetcher(s))
    assert cmd_intake.cmd_local_intake_plan() == 0                       # what the job runs (as root)
    monkeypatch.setattr(lii, "default_fetcher", lambda cfg: (_ for _ in ()).throw(AssertionError("fetched")))
    saved = c.get("/setup/api/settings/local-intake/plan").json()["saved"]
    assert saved["fresh"] and saved["plan"]["version"] == "0.2.1"
    assert saved["text"][0].startswith("Install the local label reader 0.2.1")
    assert c.get("/setup/api/settings/general").json()["local_intake_installed"] is None


# ---------------------------------------------------------------- review findings

def _record(tmp_path, d):
    (tmp_path / "store").mkdir(exist_ok=True)
    (tmp_path / "store" / "installed.json").write_text(json.dumps(d))


@pytest.mark.parametrize("rec", [
    {"version": "../../x", "tier": "cpu", "prefix": "/"},
    {"version": "0.2.1/../../../x", "tier": "cpu"},
    {"version": 7, "tier": "cpu"},
    {"version": "0.2.1", "tier": "rm -rf"},
])
def test_a_record_that_is_not_one_is_never_acted_on(tmp_path, rec):
    """Remove (root) builds nothing from a record that is not an X.Y.Z version."""
    _record(tmp_path, rec)
    run = Run()
    assert lii.installed() is None and lii.remove(run=run) is False and not run.calls


def test_remove_takes_the_fixed_prefix_and_a_script_inside_the_store(key, server, tmp_path):
    s = server({"0.2.1": mrf.make_release(key)})
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    rec = json.loads((tmp_path / "store" / "installed.json").read_text())
    _record(tmp_path, {**rec, "prefix": "/"})                       # a prefix in the record is never read
    run = Run()
    lii.remove(run=run)
    assert run.calls[0][-2:] == ["--prefix", "/opt/spoolwarden-vision"]
    assert run.calls[0][1].startswith(str((tmp_path / "store").resolve()))


def test_remove_refuses_an_uninstaller_that_resolves_outside_the_store(key, server, tmp_path):
    s = server({"0.2.1": mrf.make_release(key)})
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    inst = tmp_path / "store" / "0.2.1" / "spoolwarden-vision-0.2.1" / "install"
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "spoolwarden-vision.sh").write_text("echo evil")
    import shutil
    shutil.rmtree(inst)
    try:
        inst.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this machine cannot make symlinks")
    run = Run()
    with pytest.raises(lii.InstallError, match="not in"):
        lii.remove(run=run)
    assert not run.calls


def test_the_record_and_the_plan_live_in_roots_store_not_the_service_state(key, server, tmp_path):
    s = server({"0.2.1": mrf.make_release(key)})
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    lii.save_plan(lii.plan(config.load(), tier="cpu", fetcher=fetcher(s)))
    assert {p.name for p in (tmp_path / "store").iterdir() if p.is_file()} == {
        "installed.json", "installed.json.sha256", "installed.xml", "plan.json", "plan.json.sha256", "plan.xml"}
    assert not list(config.paths().state.glob("local-intake*"))


def test_auto_on_a_release_without_an_auto_tier_is_its_cpu_tier(key, server):
    """Finding 3."""
    m = mrf.manifest("0.2.1")
    del m["tiers"]["auto"]
    s = server({"0.2.1": mrf.make_release(key, manifest_over={"tiers": m["tiers"]})})
    p = lii.plan(config.load(), tier="auto", fetcher=fetcher(s))
    assert p["tier"] == "cpu" and "This release has no auto tier: its cpu tier is used." in lii.plan_text(p)
    run = Run()
    rec = lii.install(config.load(), tier="auto", fetcher=fetcher(s), run=run)
    assert rec["tier"] == "cpu" and run.calls[0][2:4] == ["--tier", "cpu"]


def test_a_downgrade_is_labelled_and_needs_the_version_by_name(key, server):
    """Finding 4."""
    rels = {"0.2.2": mrf.make_release(key, "0.2.2")}
    s = server(rels)
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    s.releases = {"0.2.2": rels["0.2.2"], "0.2.1": mrf.make_release(key, "0.2.1")}     # 0.2.1 is "latest" now
    p = lii.plan(config.load(), tier="cpu", fetcher=fetcher(s))
    assert p["downgrade"] and lii.plan_text(p)[1].startswith("Go back (downgrade) to the local label reader 0.2.1")
    with pytest.raises(lii.InstallError, match="older than the installed 0.2.2"):
        lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    with pytest.raises(lii.InstallError, match="older than the installed 0.2.2"):      # a version alone is not enough
        lii.install(config.load(), tier="cpu", version="0.2.1", fetcher=fetcher(s), run=Run())
    assert lii.install(config.load(), tier="cpu", version="0.2.1", fetcher=fetcher(s), run=Run(),
                       allow_downgrade=True)["version"] == "0.2.1"


def test_a_record_with_a_bad_version_does_not_break_the_plan(key, server, tmp_path):
    """Finding 5."""
    s = server({"0.2.1": mrf.make_release(key)})
    _record(tmp_path, {"version": "latest", "tier": "cpu"})
    assert lii.plan(config.load(), fetcher=fetcher(s))["installed"] is None


def test_the_page_job_installs_exactly_the_planned_version(key, server, applied, monkeypatch, capsys):
    """A release published after the page showed its plan is not installed instead."""
    rels = {"0.2.1": mrf.make_release(key, "0.2.1")}
    s = server(rels)
    monkeypatch.setattr(lii, "wait_healthy", lambda cfg, *a, **k: {"ok": True, "version": "x", "api_version": "1.0"})
    assert cli.cmd_local_intake_install(None, None, True, fetcher=fetcher(s), run=Run(), planned=True) == 1
    assert "no plan from the last hour" in capsys.readouterr().err
    lii.save_plan(lii.plan(config.load(), tier="cpu", fetcher=fetcher(s)))
    rels["0.2.2"] = mrf.make_release(key, "0.2.2")                  # published after the owner saw 0.2.1
    assert cli.cmd_local_intake_install(None, None, True, fetcher=fetcher(s), run=Run(), planned=True) == 0
    assert lii.installed()["version"] == "0.2.1"
    plan = statexml.read(lii.store() / "plan.json", state_owned=False)
    plan["at"] -= lii.PLAN_TTL + 1
    statexml.write(lii.store() / "plan.json", plan, 0o644, state_owned=False)
    assert cli.cmd_local_intake_install(None, None, True, fetcher=fetcher(s), run=Run(), planned=True) == 1


# ---------------------------------------------------------------- review findings, second round

def _installed_020(key, server, monkeypatch):
    rels = {"0.2.2": mrf.make_release(key, "0.2.2")}
    s = server(rels)
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    s.releases = {"0.2.2": rels["0.2.2"], "0.2.1": mrf.make_release(key, "0.2.1")}      # an older "latest"
    monkeypatch.setattr(lii, "wait_healthy", lambda cfg, *a, **k: {"ok": True, "version": "x", "api_version": "1.0"})
    return s


def test_the_cli_never_goes_back_unless_the_version_is_named(key, server, applied, monkeypatch, capsys):
    """Re-review finding 1: `install --yes` with an older latest refuses; `--version 0.2.1` goes back."""
    s = _installed_020(key, server, monkeypatch)
    assert cli.cmd_local_intake_install("cpu", None, True, fetcher=fetcher(s), run=Run()) == 1
    assert "older than the installed 0.2.2" in capsys.readouterr().err and lii.installed()["version"] == "0.2.2"
    assert cli.cmd_local_intake_install("cpu", "0.2.1", True, fetcher=fetcher(s), run=Run()) == 0
    assert lii.installed()["version"] == "0.2.1"


def test_a_planned_install_is_checked_against_what_is_installed_now(key, server, applied, monkeypatch, capsys):
    """Re-review finding 2: a plan for 0.2.1 saved while 0.2.1 was new, then 0.2.2 installed at the terminal: the
    page's job must not put 0.2.1 back."""
    rels = {"0.2.1": mrf.make_release(key, "0.2.1")}
    s = server(rels)
    monkeypatch.setattr(lii, "wait_healthy", lambda cfg, *a, **k: {"ok": True, "version": "x", "api_version": "1.0"})
    lii.save_plan(lii.plan(config.load(), tier="cpu", fetcher=fetcher(s)))
    rels["0.2.2"] = mrf.make_release(key, "0.2.2")
    lii.install(config.load(), tier="cpu", version="0.2.2", fetcher=fetcher(s), run=Run())
    assert cli.cmd_local_intake_install(None, None, True, fetcher=fetcher(s), run=Run(), planned=True) == 1
    assert "older than the installed 0.2.2" in capsys.readouterr().err and lii.installed()["version"] == "0.2.2"


def test_the_tier_setting_is_left_as_the_owner_set_it(key, server, applied, monkeypatch):
    """Re-review finding 3: a release without an auto tier installs cpu but leaves local_intake.tier = auto."""
    m = mrf.manifest("0.2.1")
    del m["tiers"]["auto"]
    s = server({"0.2.1": mrf.make_release(key, manifest_over={"tiers": m["tiers"]})})
    monkeypatch.setattr(lii, "wait_healthy", lambda cfg, *a, **k: {"ok": True, "version": "x", "api_version": "1.0"})
    cfg = config.load()
    cfg["local_intake"]["tier"] = "auto"
    config.save(cfg)
    assert cli.cmd_local_intake_install(None, None, True, fetcher=fetcher(s), run=Run()) == 0
    assert config.load()["local_intake"]["tier"] == "auto" and lii.installed()["tier"] == "cpu"
    assert cli.cmd_local_intake_install("gpu", None, True, fetcher=fetcher(s), run=Run()) == 0
    assert config.load()["local_intake"]["tier"] == "gpu"                 # a tier the owner named is kept


def test_the_kits_uninstaller_removes_the_reader_first():
    """Re-review finding 4: uninstall.sh runs the reader's own uninstaller before /opt/filament-kit goes."""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "install" / "uninstall.sh").read_text(encoding="utf-8")
    block = text.index('LI_STORE=/opt/filament-kit/local-intake')
    assert block < text.index("rm -rf /opt/filament-kit\n")
    tail = text[block:]
    # the reader under its current name or the old one, each with its own prefix
    assert "for LI_NAME in spoolwarden-vision filament-kit-vision; do" in tail
    assert '--uninstall --prefix "/opt/$LI_NAME"' in tail
    # --purge removes both data folders and both service users
    assert "rm -rf /var/lib/spoolwarden-vision /var/lib/filament-kit-vision" in text
    assert 'KIT_USERS="$KIT_USERS spoolwarden-vision filament-kit-vision"' in text


def test_the_uninstallers_version_read_is_digits_only(tmp_path):
    import shutil
    import subprocess
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("needs bash")
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "install" / "uninstall.sh").read_text(encoding="utf-8")
    line = next(x for x in text.splitlines() if x.strip().startswith("LI_VER=$(sed"))
    expr = line.split("sed -n '", 1)[1].split("'", 1)[0]
    for rec, want in ((json.dumps({"version": "0.2.0", "tier": "cpu"}, indent=2), "0.2.0"),
                      (json.dumps({"version": "../../x", "tier": "cpu"}, indent=2), ""),
                      (json.dumps({"version": "0.2.0/../../x"}, indent=2), "")):
        f = tmp_path / "installed.json"
        f.write_text(rec)
        out = subprocess.run([bash, "-c", f"sed -n '{expr}' \"$1\" | head -n 1", "x", f.as_posix()],
                             capture_output=True, text=True).stdout.strip()
        assert out == want, rec


def test_the_modules_release_key_and_repo_are_pinned():
    """The module builder's published key (KIT-INTEGRATION-STATUS.md, 2026-11-12): a valid ed25519 key, used from the
    code only, and its repository."""
    from spoolwarden import release
    assert lii.MODULE_PUBKEY == "adkFwUZin7sdhZJ1fdr9sOn8BtFIFuiFHrm2d5O0TPU="
    assert len(release.public_key(lii.MODULE_PUBKEY)) == 32
    assert lii.MODULE_REPO == "thompsonfabco/spoolwarden-vision"
    assert lii.settings({"local_intake": {"pubkey": "x"}})["pubkey"] == lii.MODULE_PUBKEY    # never from config


def test_an_installer_that_prints_nothing_for_too_long_is_stopped(tmp_path):
    """K1 (vision 0.2.2 install test): the module's health wait hung for ~29 min with no output; the kit's runner
    now stops a silent installer with its process group and gives TIMED_OUT."""
    import sys
    import time as _t
    from spoolwarden import local_intake_install as lii
    script = tmp_path / "hang.py"
    script.write_text("import sys, time\nprint('started', flush=True)\ntime.sleep(60)\n", encoding="utf-8")
    out = []
    t0 = _t.monotonic()
    rc = lii.default_run([sys.executable, str(script)], out.append, idle=1.5, total=30)
    assert rc == lii.TIMED_OUT
    assert _t.monotonic() - t0 < 25
    assert out[0] == "started" and "printed nothing" in out[-1] and "stopped it" in out[-1]


def test_an_installer_that_runs_too_long_is_stopped_even_while_it_prints(tmp_path):
    import sys
    from spoolwarden import local_intake_install as lii
    script = tmp_path / "chatty.py"
    script.write_text("import time\nwhile True:\n    print('.', flush=True)\n    time.sleep(0.2)\n", encoding="utf-8")
    out = []
    rc = lii.default_run([sys.executable, str(script)], out.append, idle=10, total=1.5)
    assert rc == lii.TIMED_OUT and "ran longer than" in out[-1]


def test_a_normal_installer_keeps_its_exit_code_and_every_line(tmp_path):
    import sys
    from spoolwarden import local_intake_install as lii
    script = tmp_path / "ok.py"
    script.write_text("print('a')\nprint('b')\nraise SystemExit(3)\n", encoding="utf-8")
    out = []
    assert lii.default_run([sys.executable, str(script)], out.append, idle=10, total=30) == 3
    assert out == ["a", "b"]


def test_older_than_021_refused(key, server):
    s = server({"0.2.0": mrf.make_release(key, "0.2.0")})
    with pytest.raises(lii.InstallError, match="older than 0.2.1"):
        lii.plan(config.load(), tier="cpu", fetcher=fetcher(s))
    with pytest.raises(lii.InstallError, match="older than 0.2.1"):
        lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())


def test_conflicting_filament_vision_server_refused(key, server, tmp_path, monkeypatch):
    conflict = tmp_path / "opt" / "filament-vision-server"
    conflict.mkdir(parents=True)
    monkeypatch.setenv("FK_VISION_SERVER_PATHS", str(conflict))
    s = server({"0.2.2": mrf.make_release(key, "0.2.2")})
    p = lii.plan(config.load(), tier="cpu", fetcher=fetcher(s))
    assert p["conflict"] and any("filament-vision-server" in line for line in lii.plan_text(p))
    with pytest.raises(lii.InstallError, match="filament-vision-server"):
        lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run())
    assert conflict.exists()


def test_legacy_filament_kit_vision_upgrade_and_remove(key, server, tmp_path):
    store = tmp_path / "store"
    legacy_script = store / "0.2.1" / "filament-kit-vision-0.2.1" / "install" / "filament-kit-vision.sh"
    legacy_script.parent.mkdir(parents=True)
    legacy_script.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    lii._write_state({"version": "0.2.1", "tier": "cpu", "port": 7915, "at": 1, "previous": None})
    # Remove works on legacy filament-kit-vision install
    r_rm = Run()
    assert lii.remove(run=r_rm) is True
    assert r_rm.calls[0][2:] == ["--uninstall", "--prefix", "/opt/filament-kit-vision"]
    # Upgrade from legacy 0.2.1 to renamed 0.2.2 runs legacy uninstaller first (without --purge), then new installer
    legacy_script.parent.mkdir(parents=True, exist_ok=True)
    legacy_script.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    lii._write_state({"version": "0.2.1", "tier": "cpu", "port": 7915, "at": 1, "previous": None})
    s = server({"0.2.2": mrf.make_release(key, "0.2.2")})
    r_up = Run()
    rec = lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=r_up)
    assert rec["version"] == "0.2.2" and rec["previous"] == "0.2.1"
    assert len(r_up.calls) == 2
    assert r_up.calls[0][2:] == ["--uninstall", "--prefix", "/opt/filament-kit-vision"]
    assert r_up.calls[1][2:8] == ["--tier", "cpu", "--port", "7915", "--host", "127.0.0.1"]


def test_legacy_021_tarball_refused_by_name(key, server):
    s = server({"0.2.1": mrf.make_release(key, "0.2.1", name="filament-kit-vision")})
    with pytest.raises(lii.InstallError, match="use 0.2.2 or later"):
        lii.install(config.load(), tier="cpu", version="0.2.1", fetcher=fetcher(s), run=Run())


def test_install_syncs_reader_token_for_auth_required_health(key, server, fake_reader, tmp_path, monkeypatch):
    url, data = fake_reader
    data["health"]["auth_required"] = True
    data["token"] = "reader-secret-42"
    state_dir = tmp_path / "reader_state"
    state_dir.mkdir()
    monkeypatch.setenv("FK_LOCAL_INTAKE_STATE_DIR", str(state_dir))

    class RunWithToken(Run):
        def __call__(self, cmd, log):
            (state_dir / "service_config.xml").write_text(
                '<service-config version="1" token="reader-secret-42"/>', encoding="utf-8"
            )
            return super().__call__(cmd, log)

    s = server({"0.2.4": mrf.make_release(key, "0.2.4")})
    lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=RunWithToken())
    assert (tmp_path / "etc" / "local_intake_token").read_text(encoding="utf-8").strip() == "reader-secret-42"
    h = lii.local_reader.health({"local_intake": {"url": url, "tier": "cpu"}})
    assert h["ok"] is True and h["auth_required"] is True


def _run_writing_config(state_dir, writer):
    class R(Run):
        def __call__(self, cmd, log):
            writer(state_dir / "service_config.xml")
            return super().__call__(cmd, log)
    return R()


def test_token_save_failure_is_a_clear_error_and_leaves_settings(key, server, fake_reader, tmp_path, monkeypatch):
    state_dir = tmp_path / "reader_state"
    state_dir.mkdir()
    monkeypatch.setenv("FK_LOCAL_INTAKE_STATE_DIR", str(state_dir))
    for exc in (OSError(13, "Permission denied"), ValueError("bad")):
        def boom(token, exc=exc):
            raise exc
        monkeypatch.setattr(lii.local_reader, "write_token", boom)
        s = server({"0.2.4": mrf.make_release(key, "0.2.4")})
        run = _run_writing_config(state_dir, lambda p: p.write_text('<c token="abc"/>', encoding="utf-8"))
        with pytest.raises(lii.InstallError) as e:
            lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=run)
        assert "could not save its token" in str(e.value) and "local-intake token" in str(e.value)
        assert "abc" not in str(e.value)
        assert not (lii.store() / lii.RECORD).exists()


@pytest.mark.skipif(os.name == "nt", reason="symlinks and O_NOFOLLOW")
def test_reader_config_symlink_or_non_regular_is_not_read(tmp_path):
    real = tmp_path / "real.xml"
    real.write_text('<c token="abc"/>', encoding="utf-8")
    link = tmp_path / "service_config.xml"
    link.symlink_to(real)
    assert lii._read_reader_config(link) is None
    assert lii._read_reader_config(real) == b'<c token="abc"/>'
    assert lii._read_reader_config(tmp_path) is None            # a directory
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    assert lii._read_reader_config(fifo) is None
    big = tmp_path / "big.xml"
    big.write_bytes(b"x" * 70000)
    assert lii._read_reader_config(big) is None


def test_wait_healthy_timeout_by_tier(monkeypatch):
    calls = []
    monkeypatch.setattr(lii.local_reader, "health", lambda cfg: {"ok": False})
    now = [0.0]
    monkeypatch.setattr(lii.time, "monotonic", lambda: now[0])
    def fake_sleep(s):
        calls.append(s)
        now[0] += s
    lii.wait_healthy({"local_intake": {"tier": "cpu"}}, sleep=fake_sleep)
    assert now[0] >= lii.HEALTH_WAIT > 90
    now[0] = 0.0
    lii.wait_healthy({"local_intake": {"tier": "gpu"}}, sleep=fake_sleep)
    assert now[0] >= lii.HEALTH_WAIT_GPU > 240


def test_installer_failure_leaves_nothing_installed(key, server):
    s = server({"0.2.2": mrf.make_release(key, "0.2.2")})
    with pytest.raises(lii.InstallError, match="exit 2"):
        lii.install(config.load(), tier="cpu", fetcher=fetcher(s), run=Run(rc=2))
    assert lii.installed() is None


def test_non_release_kit_version_is_not_blamed_on_kit_min(monkeypatch):
    import spoolwarden
    monkeypatch.setattr(spoolwarden, "__version__", "dev-local")
    raw = json.dumps({"version": "0.2.2", "api_version": "1.0", "kit_min": "0.6.0",
                      "tiers": {"cpu": {"assets": ["a.whl"]}}}).encode()
    with pytest.raises(lii.InstallError) as exc:
        lii._manifest(raw, "0.2.2")
    assert "kit_min" not in str(exc.value) and "installed Spoolwarden version" in str(exc.value)
