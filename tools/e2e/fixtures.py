"""Shared fixtures, host helpers, and fake GitHub releases server for tools/e2e."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[1]
if str(SRC / "tools") not in sys.path:
    sys.path.insert(0, str(SRC / "tools"))
if str(SRC / "server") not in sys.path:
    sys.path.insert(0, str(SRC / "server"))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import sign_release  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ed25519  # noqa: E402
from spoolwarden import release  # noqa: E402

OWNER_REPO = "e2e/filament-kit"
PUBLIC_URL = "https://kit.e2e.test/filament"
STATION_SERVER = "192.0.2.10"           # TEST-NET-1: a documentation address, never routed
SERIAL = "E2E00000000016"
UID = "4:c7:96:11:9:22:89"
SLOT = "P3"                             # unit P = AMS id 15, slot 3 = tray id 2
SLOT_ADDR = (15, 2)
ETC, STATE, OPT = Path("/etc/filament-kit"), Path("/var/lib/filament-kit"), Path("/opt/filament-kit")
VENV_PY = OPT / "venv" / "bin" / "python"
KIT = "https://127.0.0.1:8710"
WEB = "http://127.0.0.1:8101"
NATIVE_MODULES = "server,printers,web"      # the modules every e2e install names: native inventory only, no Spoolman module
NATIVE_KLIPPER_MODULES = NATIVE_MODULES + ",klipper"      # the same with the opt-in klipper module, which a Klipper printer needs
NATIVE_SINCE = (0, 7, 7)      # the first release that can turn its inventory native (its own migration): older tags are skipped
PREVIOUS_MODULES = "spoolman,server,printers,web"      # what an older release installs first: a fresh 0.7.7 is Spoolman-backed
PREVIOUS_KLIPPER_MODULES = PREVIOUS_MODULES + ",klipper"      # the older release's install with the opt-in klipper module
OLD_NAME = "spoolman"      # the old inventory's name as it must never appear in a native Hub's output
INVENTORY_UNIT = "filament-kit-inventory.service"       # the native inventory service's unit
HUB_UNITS = (INVENTORY_UNIT, "filament-kit.service", "filament-kit-web.service")      # what a running e2e Hub has active
# Where Spoolman used to live on a Hub: none of these may exist after any native install (V1-V3, V13).
OLD_SPOOLMAN_PATHS = (Path("/opt/spoolman"), Path("/var/lib/spoolman"), Path("/etc/systemd/system/spoolman.service"))
TREE_PARTS = (
    "get.sh",
    "install",
    "tools",
    "server",
    "station/panel/firmware",
    "reader/firmware",
    "printer-pack",
    "LICENSE",
    "THIRD-PARTY.md",
)
IGNORE = shutil.ignore_patterns(".venv", "__pycache__", "*.egg-info", "build", "dist", ".pytest_cache", "*.pyc")
CAP_NET_BIND_SERVICE_BIT = 1 << 10

CT_PRINTER_SERIAL, CT_PRINTER_NAME, CT_PRINTER_IP = "E2E00000000099", "E2E Example Printer", "127.0.0.1"  # Cross-tag simulator identity and address.
CT_HISTORY_KEEP = 7                       # a non-default General setting (the default is 20)

SEED_ITEM = {
    "vendor": "E2E Test Co",
    "name": "E2E PLA Red",
    "material": "PLA",
    "color_hex": "cc0000",
    "net": 1000,
    "tare": 200,
    "density": 1.24,
    "count": 1,
    "nozzle": 210,
    "bed": 60,
    "sealed": False,          # an opened spool: only then is the tag linked
}


class Skip(Exception):
    """Raised when an e2e scenario's prerequisites are not present."""


class Fail(Exception):
    """Raised when an e2e scenario fails a required step."""


class Run:
    """Command runner and check recorder for an e2e invocation."""

    def skip(self, scenario: str, what: str, reason: str) -> None:
        """Record a leg that was not run: shown as SKIP, kept in results.json as skipped (never as a pass), counted in the summary."""
        print(f"  SKIP {what}: {reason}", flush=True)
        self.results.append({"scenario": scenario, "check": what, "ok": True, "skipped": True, "reason": reason})

    def __init__(self, work: Path):
        self.work = work
        self.logs = work / "log"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.n = 0
        self.results: list[dict] = []
        pip_cache = os.environ.get("SPOOLWARDEN_E2E_PIP_CACHE") or str(work / "pipcache")
        if os.environ.get("SPOOLWARDEN_E2E_PIP_CACHE"):
            Path(pip_cache).mkdir(parents=True, exist_ok=True)
        self.env = dict(os.environ, PIP_CACHE_DIR=pip_cache, DEBIAN_FRONTEND="noninteractive")

    def sh(self, cmd: list[str], *, name: str, log: bool = True, timeout: float = 1800, env: dict | None = None,
           input_text: str | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
        """Run a command with no terminal (a new session: get.sh and install.sh then ask nothing)."""
        self.n += 1
        r = subprocess.run(
            ["setsid", "-w", *cmd],
            input=input_text,
            stdin=None if input_text is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env or self.env,
            cwd=cwd,
        )
        f = self.logs / f"{self.n:02d}-{name}.log"
        body = (
            f"$ {' '.join(cmd)}\nexit {r.returncode}\n--- stdout\n{r.stdout}\n--- stderr\n{r.stderr}\n"
            if log else f"$ {' '.join(cmd)}\nexit {r.returncode}\n(output not logged: it holds a token)\n"
        )
        f.write_text(body, encoding="utf-8")
        return r

    def check(self, scenario: str, what: str, ok: bool, detail: str = "") -> bool:
        print(
            f"  {'ok  ' if ok else 'FAIL'} {what}" + ("" if ok or not detail else f"\n       {detail[-600:]}"),
            flush=True,
        )
        self.results.append({
            "scenario": scenario,
            "check": what,
            "ok": bool(ok),
            **({} if ok else {"detail": detail[-2000:]}),
        })
        return ok


def http(method: str, url: str, *, body=None, headers: dict | None = None, timeout: float = 30,
         raw: bytes | None = None, ctype: str | None = None) -> tuple[int, bytes]:
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    h = dict(headers or {})
    if data is not None:
        h.setdefault("Content-Type", ctype or "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE        # the kit's own self-signed certificate on 127.0.0.1
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def jhttp(method: str, url: str, **kw) -> tuple[int, object]:
    code, data = http(method, url, **kw)
    try:
        return code, json.loads(data or b"null")
    except ValueError:
        return code, data.decode("utf-8", "replace")


def wait_for(fn, timeout: float, step: float = 1.0, what: str | None = None):
    """Call `fn` until it returns something truthy. On a timeout: None, and with `what` the last answer or error is printed."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001 - keep trying until the deadline
            last = e
        time.sleep(step)
    if what:
        print(f"  (timed out after {timeout:g} s waiting for {what}; last: {last!r})", flush=True)
    return None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def tarball_in(dist: Path, version: str) -> str | None:
    """The release tarball make_release.sh wrote to `dist`: spoolwarden-<v>.tar.gz, or filament-kit-<v>.tar.gz from a
    tag of 0.6.12 or older (--previous)."""
    return next(
        (n for n in (f"spoolwarden-{version}.tar.gz", f"filament-kit-{version}.tar.gz") if (dist / n).is_file()),
        None,
    )


def installed_version() -> str | None:
    if not VENV_PY.exists():
        return None
    r = subprocess.run(
        [str(VENV_PY), "-I", "-c", "import spoolwarden; print(spoolwarden.__version__)"],
        capture_output=True,
        text=True,
    )
    return r.stdout.strip() or None


def read_cfg() -> dict:
    return json.loads((ETC / "config.json").read_text(encoding="utf-8"))


def write_cfg(cfg: dict) -> None:
    f = ETC / "config.json"
    tmp = f.with_name("config.json.e2e")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    shutil.chown(tmp, "root", "filament-kit")
    os.chmod(tmp, 0o640)
    os.replace(tmp, f)


def kit_python(code: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    """Run Python in the kit's venv as the service user (as the CLI would), with no terminal."""
    return subprocess.run(
        ["runuser", "-u", "filament-kit", "--", str(VENV_PY), "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", **(env_extra or {})},
    )


def root_python(code: str) -> subprocess.CompletedProcess:
    """Python in the kit's venv as root: what the root helper and `sudo spoolwarden` do."""
    return subprocess.run(
        [str(VENV_PY), "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
    )


def _user_name(uid: int) -> str | None:
    import pwd
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return None


_INVENTORY_CALL = """
import json, sys
from spoolwarden import config
from spoolwarden.spoolman import Spoolman, SpoolmanError
try:
    from spoolwarden.inventory_backends import configured_client
except ImportError:                      # an older release: the plain client on the configured address
    configured_client = None
method, path, body = json.loads(sys.argv[1])
cfg = config.load()
client = configured_client(cfg, default=Spoolman) if configured_client else Spoolman(cfg["spoolman_url"])
try:
    call = {"GET": lambda: client.get(path), "POST": lambda: client.post(path, body), "PATCH": lambda: client.patch(path, body),
            "PUT": lambda: client.put(path, body)}[method]       # the client's public methods only
    print(json.dumps([200, call()]))
except SpoolmanError as e:
    print(json.dumps([e.status or 0, str(e)]))
"""        # runs in the Hub's venv as the service user: the inventory is reached as the Hub reaches it, never by a raw port


def inventory(method: str, path: str, body=None) -> tuple[int, object]:
    """One GET, POST, PATCH or PUT to the Hub's inventory as the Hub makes it (path under /api/v1, e.g. "/spool/3"):
    (status, answer). There is no delete: a spool is archived with a PATCH."""
    r = subprocess.run(
        ["runuser", "-u", "filament-kit", "--", str(VENV_PY), "-I", "-c", _INVENTORY_CALL, json.dumps([method, path, body])],
        capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
    )
    try:
        code, answer = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0, (r.stdout + r.stderr)[-600:]
    return code, answer


def names_old_inventory(text: str) -> bool:
    """True when `text` mentions the old inventory by name (any case)."""
    return OLD_NAME in text.lower()


# The older release's own program (its CLI entry in its own venv), run as root directly: its /usr/local/bin wrapper runs
# inventory-migrate as the service user (not in its list of root commands), which cannot open the old inventory's database.
PREVIOUS_MIGRATE_CMD = [str(VENV_PY), "-I", "-c", "import sys; from spoolwarden.cli import main; sys.exit(main(sys.argv[1:]))",
                        "inventory-migrate", "--yes"]


def make_previous_native(run: "Run") -> subprocess.CompletedProcess:
    """Turn an older release's own Spoolman-backed install native with that release's own migration (root)."""
    return run.sh(PREVIOUS_MIGRATE_CMD, name="previous-native-migrate", timeout=1800)


def primary_ip() -> str | None:
    """This host's own non-loopback IPv4 address (the one a default route would use), or None; sends no packet."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))          # TEST-NET-1: a route lookup only
            ip = s.getsockname()[0]
        except OSError:
            return None
    return None if ip.startswith("127.") else ip


def old_program_leftovers(paths: tuple[Path, ...] = (OLD_SPOOLMAN_PATHS[0], OLD_SPOOLMAN_PATHS[2])) -> list[str]:
    """The old inventory's program and unit file that still exist. Its data folder and user are not listed: they stay
    after an update until the owner removes the old data (D16)."""
    return [str(p) for p in paths if p.exists()]


def old_inventory_leftovers() -> list[str]:
    """What of the old Spoolman is on this host: its program, data, unit file and system user (empty on a native Hub)."""
    import pwd
    left = [str(p) for p in OLD_SPOOLMAN_PATHS if p.exists()]
    try:
        pwd.getpwnam("spoolman")
        left.append("user spoolman")
    except KeyError:
        pass
    return left


def units_active(*units: str) -> dict[str, str]:
    out = {}
    for u in units:
        r = subprocess.run(["systemctl", "is-active", u], capture_output=True, text=True)
        out[u] = r.stdout.strip()
    return out


def parse_proc_status(text: str) -> dict[str, int]:
    """The capability sets and NoNewPrivs of a process, from /proc/<pid>/status: {"CapEff": 0x400, "NoNewPrivs": 1}."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        m = re.match(r"(Cap(?:Inh|Prm|Eff|Bnd|Amb)):\s*([0-9a-fA-F]+)\s*$", line)
        if m:
            out[m.group(1)] = int(m.group(2), 16)
        m = re.match(r"(NoNewPrivs):\s*(\d+)\s*$", line)
        if m:
            out[m.group(1)] = int(m.group(2))
    return out


def ss_listening(port: int) -> bool:
    r = subprocess.run(["ss", "-Hltn", f"sport = :{port}"], capture_output=True, text=True)
    return bool(r.stdout.strip())


def hub_caps() -> dict[str, int]:
    """The capability sets of the running Hub unit's main process ({} when it has none)."""
    pid = subprocess.run(
        ["systemctl", "show", "-p", "MainPID", "--value", "filament-kit.service"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not pid.isdigit() or pid == "0":
        return {}
    return parse_proc_status(Path(f"/proc/{pid}/status").read_text())


def nothing_installed() -> list[str]:
    return [
        str(p)
        for p in (OPT, ETC, STATE, Path("/usr/local/bin/spoolwarden"), Path("/usr/local/bin/filament-kit"))
        if p.exists()
    ]


def uninstall(run: Run, rel: Releases, name: str) -> None:
    run.sh(
        ["bash", str(rel.tree / "install" / "uninstall.sh"), "--purge"],
        name=name,
        input_text="purge\n",
        timeout=600,
    )


def parse_reader_token(text: str) -> str | None:
    """The token `filament-kit reader token` printed: `--json`'s {"token": ...}, the new layout (alone on the line
    after "New Tag Reader token <id> (<name>):") or the old one (after "only this once:" on the same line)."""
    try:
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get("token"), str) and data["token"]:
            return data["token"]
    except ValueError:
        pass
    m = re.search(r"only this once:[ \t]+(\S+)", text)
    if m:
        return m[1]
    m = re.search(r"^New Tag Reader token .*:[ \t]*\r?\n[ \t]*(\S+)[ \t]*$", text, re.M)
    return m[1] if m else None


def knows_yes(help_text: str) -> bool:
    """Whether `filament-kit update --help` lists --yes (the old command line rejects it)."""
    return re.search(r"--yes\b", help_text) is not None


def update_check_sees(text: str, version: str) -> bool:
    """`update --check` names a newer release: "<v> is available" (old) or "Latest release: <v>." (new; the same
    line ends "(up to date)" when nothing is newer)."""
    v = re.escape(version)
    return re.search(rf"{v} is available|Latest release: v?{v}\.", text) is not None


def version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in version.split("."))


class Releases:
    """Builds throwaway signed releases and serves them over a local fake GitHub API."""

    def __init__(self, run: Run):
        self.run = run
        self.work = run.work
        self.www = self.work / "www"
        self.www.mkdir()
        self.priv = ed25519.Ed25519PrivateKey.generate()
        self.key = self.work / "release-key.pem"
        fd = os.open(self.key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(self.priv.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ))
        self.pub = base64.b64encode(self.priv.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )).decode()
        self.port = free_port()
        self.api = f"http://127.0.0.1:{self.port}"
        self.server = None
        self.built: dict[str, Path] = {}           # version -> dist folder
        self.previous_built: dict[str, tuple[Path, str, Path]] = {}      # tag -> build_previous' answer
        self.tree: Path | None = None

    def copy_tree(self, dest: Path) -> Path:
        for part in TREE_PARTS:
            s, d = SRC / part, dest / part
            if s.is_dir():
                shutil.copytree(s, d, ignore=IGNORE)
            else:
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(s, d)
        return dest

    def build_env(self) -> dict:
        """A throwaway venv with `build` for make_release.sh's `python3 -m build` (WSL has no uv)."""
        venv = self.work / "buildvenv"
        if not venv.exists():
            r = self.run.sh(["python3", "-m", "venv", str(venv)], name="buildvenv")
            if r.returncode:
                raise Fail(f"cannot make the build venv: {r.stderr[-400:]}")
            r = self.run.sh([str(venv / "bin" / "python"), "-m", "pip", "install", "-q", "build"], name="pip-build")
            if r.returncode:
                raise Fail(f"cannot install the build package: {r.stderr[-400:]}")
        return dict(self.run.env, PATH=f"{venv / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}")

    def base_version(self) -> str:
        m = re.search(r'^__version__ = "([^"]+)"', (SRC / "server/spoolwarden/__init__.py").read_text(), re.M)
        if not release.unpublished(m[1]):
            return m[1]
        major, minor = release.parse_version(m[1])[:2]
        return f"{major}.{minor + 1}.0"        # the scenarios publish releases, and a build from unstable never is one

    def build(self, version: str, mutate=None) -> Path:
        """dist/ of a release built from a copy of this checkout carrying the throwaway key and `version`; `mutate(tree)`, when
        given, changes the copy before it is built (V6b makes an install.sh that fails)."""
        tree = self.copy_tree(self.work / f"tree-{version}")
        sign_release.set_pubkey(tree, self.pub)
        # server/pyproject.toml takes its version from __version__ (dynamic), so only this file carries it
        for rel, pat in (("server/spoolwarden/__init__.py", r'^__version__ = "[^"]+"'),):
            f = tree / rel
            text = f.read_text(encoding="utf-8")
            new = re.sub(pat, pat.split(" = ")[0].lstrip("^") + f' = "{version}"', text, count=1, flags=re.M)
            if not re.search(pat.replace('[^"]+', re.escape(version)), new, re.M):
                raise Fail(f"cannot set version {version} in {rel}")
            f.write_text(new, encoding="utf-8")
        if mutate is not None:
            mutate(tree)
        dist = self.work / f"dist-{version}"
        env = dict(self.build_env(), FK_DIST=str(dist), FK_NO_APP="1", FK_LIBRARY_SRC=str(self.work / "no-library"))
        r = self.run.sh(
            ["bash", str(tree / "tools" / "make_release.sh")],
            name=f"make-release-{version}",
            env=env,
            cwd=tree,
        )
        if r.returncode or not tarball_in(dist, version):
            raise Fail(f"make_release.sh {version} failed: {r.stderr[-800:]}")
        self.built[version] = dist
        if self.tree is None:
            self.tree = tree
        return dist

    def _sign(self, sums: Path, key: Path | None = None) -> None:
        r = self.run.sh(
            ["python3", "-I", str(self.tree / "tools" / "sign_release.py"), "--root", str(self.tree),
             "sign", str(sums), "--key-file", str(key or self.key)],
            name="sign",
        )
        if r.returncode:
            raise Fail(f"sign_release.py sign failed: {r.stderr[-400:]}")

    def build_previous(self, tag: str) -> tuple[Path, str, Path]:
        """(tree, version, dist) of `tag` as it was released, by its own make_release.sh, with the throwaway key. The tree
        isn't named tree-*: run.sh's clean-up takes the current uninstall.sh from one of those."""
        if tag in self.previous_built:               # f and h may name the same tag
            return self.previous_built[tag]
        tree = self.work / f"previous-{tag}"
        tree.mkdir()
        # SPOOLWARDEN_E2E_GIT_DIR: the repository's own .git when SRC is a worktree whose .git file names another OS's path
        git = ["--git-dir", os.environ["SPOOLWARDEN_E2E_GIT_DIR"]] if os.environ.get("SPOOLWARDEN_E2E_GIT_DIR") else ["-C", str(SRC)]
        r = self.run.sh(
            ["bash", "-c", 'set -o pipefail; git -c safe.directory="*" "${@:4}" archive --format=tar '
             '"refs/tags/$1" | tar -x -C "$2"', "archive", tag, str(tree), "", *git],
            name=f"archive-{tag}",
        )
        if r.returncode:
            raise Fail(
                f"cannot read tag {tag} from {SRC} (a clone with its tags, not a worktree of another OS; "
                f"SPOOLWARDEN_E2E_GIT_DIR names its .git): {r.stderr[-400:]}"
            )
        sign_release.set_pubkey(tree, self.pub)
        m = re.search(r'^__version__ = "([^"]+)"', (tree / "server/spoolwarden/__init__.py").read_text(encoding="utf-8"), re.M)
        dist = self.work / f"dist-{tag}"
        env = dict(self.build_env(), FK_DIST=str(dist), FK_NO_APP="1", FK_LIBRARY_SRC=str(self.work / "no-library"))
        r = self.run.sh(["bash", str(tree / "tools" / "make_release.sh")], name=f"make-release-{tag}", env=env, cwd=tree)
        if r.returncode or not tarball_in(dist, m[1]):
            raise Fail(f"make_release.sh of {tag} failed: {r.stderr[-800:]}")
        self.previous_built[tag] = (tree, m[1], dist)
        return self.previous_built[tag]

    def publish(self, version: str, *, repo: str = OWNER_REPO, hardware: bytes | None = None,
                tamper_tarball: bool = False, foreign_sig: bool = False, latest: bool = True,
                dist: Path | None = None) -> None:
        """Put release `version` on the fake API under `repo` (replacing it): the tarball and bambu_hardware.xml
        (or `hardware` instead), SHA256SUMS of both, signed with the throwaway key."""
        dist = dist or self.built[version]
        out = self.www / "dl" / repo / version
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        tar = tarball_in(dist, version)
        shutil.copy2(dist / tar, out / tar)
        (out / "bambu_hardware.xml").write_bytes(
            hardware if hardware is not None else (dist / "bambu_hardware.xml").read_bytes()
        )
        lines = [f"{hashlib.sha256((out / n).read_bytes()).hexdigest()}  {n}\n" for n in (tar, "bambu_hardware.xml")]
        (out / "SHA256SUMS").write_text("".join(lines), encoding="ascii")
        if foreign_sig:                 # signed, but by another (throwaway) key than the one get.sh carries
            sig = ed25519.Ed25519PrivateKey.generate().sign((out / "SHA256SUMS").read_bytes())
            (out / "SHA256SUMS.sig").write_text(base64.b64encode(sig).decode() + "\n", encoding="ascii")
        else:
            self._sign(out / "SHA256SUMS")
        if tamper_tarball:
            data = bytearray((out / tar).read_bytes())
            data[len(data) // 2] ^= 0x01
            (out / tar).write_bytes(bytes(data))
        doc = {
            "tag_name": f"v{version}",
            "assets": [{"name": n, "url": f"{self.api}/dl/{repo}/{version}/{n}"} for n in sorted(os.listdir(out))],
        }
        rel = self.www / "repos" / repo / "releases"
        (rel / "tags").mkdir(parents=True, exist_ok=True)
        (rel / "tags" / f"v{version}").write_text(json.dumps(doc), encoding="utf-8")
        if latest:
            (rel / "latest").write_text(json.dumps(doc), encoding="utf-8")

    def serve(self) -> None:
        log = open(self.work / "log" / "http-server.log", "wb")
        self.server = subprocess.Popen(
            ["python3", "-I", "-m", "http.server", str(self.port), "--bind", "127.0.0.1", "--directory", str(self.www)],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        if not wait_for(lambda: http("GET", f"{self.api}/")[0] == 200, 20, 0.3):
            raise Fail("the fake release server did not start")

    def stop(self) -> None:
        if self.server is not None:
            self.server.terminate()
            try:
                self.server.wait(10)
            except subprocess.TimeoutExpired:
                self.server.kill()

    def get_sh(self, args: list[str], name: str) -> subprocess.CompletedProcess:
        return self.run.sh(["bash", str(self.tree / "get.sh"), "--api", self.api, *args], name=name, timeout=3600)
