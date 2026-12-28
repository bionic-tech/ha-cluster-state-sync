"""Do both nodes run the same host bundle -- and does anything notice when not?

On 2026-12-01 the standby that a failover would promote turned out to have run
a decider 38 days older than the leader's. The host bundle is installed by hand
per host; the only drift check read a declared stamp that neither node's
wrapper sent, and treated blank as fine. These tests pin the three remedies:

* the promoter MEASURES a fingerprint of the files that must match;
* the repair treats a blank or missing report as a finding, not an all-clear;
* the upgrade command does every node or stops, and never ships credentials.

Every remedy here is fed a case it must REJECT, not only one it must accept.
"""

from __future__ import annotations

import contextlib
from datetime import timedelta
import functools
import io
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

import custom_components.cluster_state_sync as integration
from custom_components.cluster_state_sync import bundle, hold, parity
from custom_components.cluster_state_sync.const import DATA_UNSUB, DOMAIN, INTEGRATION_VERSION
from custom_components.cluster_state_sync.scripts import cluster_promoter
from tests.fakes import FakeBackend

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import upgrade_host_bundle as uhb  # noqa: E402

A, B = "node-a", "node-b"
_REAL_CHECK_CHECKOUT = getattr(uhb, "check_checkout", None)
V = INTEGRATION_VERSION


def _hb(build: str | None = "f" * 16, stamp: str | None = V) -> dict:
    entry: dict = {}
    if build is not None:
        entry["build"] = build
    if stamp is not None:
        entry["bundle_version"] = stamp
    return entry


# --------------------------------------------------------------------------
# parity.assess -- the rule
# --------------------------------------------------------------------------


def test_two_nodes_on_the_same_build_and_stamp_are_in_sync() -> None:
    assert parity.assess({A: _hb(), B: _hb()}).in_sync


@pytest.mark.parametrize(
    ("a", "b", "why"),
    [
        (_hb("1" * 16), _hb("2" * 16), "different builds"),
        (_hb(), _hb(build=None), "one node reports no build"),
        (_hb(build=None), _hb(build=None), "neither node reports a build"),
        (_hb(), _hb(build=""), "a blank build"),
        (_hb(), _hb(stamp=""), "a blank stamp: the 2026-12-01 case"),
        (_hb(), _hb(stamp=None), "a missing stamp"),
        (_hb(), _hb(stamp="0.5.2"), "different stamps"),
        (_hb(), {}, "a legacy promoter that reports nothing"),
        (_hb(stamp=""), _hb(stamp=""), "BOTH unstamped: the real 2026-12-01 state"),
    ],
)
def test_anything_short_of_measured_agreement_is_not_in_sync(a, b, why) -> None:
    view = parity.assess({A: a, B: b})
    assert not view.in_sync, why


def test_unreported_nodes_are_named_and_described_not_skipped() -> None:
    view = parity.assess({A: _hb(), B: {}})
    assert view.unbuilt == {B}
    assert view.unstamped == {B}
    assert "node-b: release not reported, fingerprint not reported" in view.describe()


def test_one_reporting_node_is_unknown_not_in_sync() -> None:
    """The other promoter dead or never run is exactly when parity matters."""
    view = parity.assess({A: _hb()})
    assert not view.in_sync
    assert "Only one node" in view.describe()


def test_no_promoters_at_all_is_not_parity() -> None:
    """An empty read is not two matching nodes."""
    assert not parity.assess({}).in_sync


def test_a_non_string_field_is_treated_as_unreported() -> None:
    assert parity.assess({A: {"build": 7, "bundle_version": V}}).unbuilt == {A}


# --------------------------------------------------------------------------
# The repair
# --------------------------------------------------------------------------


class _BundleCheck:
    """`_setup_bundle_check` itself, driven by its own timers over a fake store."""

    def __init__(self, hass) -> None:
        self.hass = hass
        self.backend = FakeBackend()
        self.runtime: dict = {DATA_UNSUB: []}
        self.now = dt_util.utcnow()
        # The first check comes soon after start, the rest hourly. Jumping an
        # hour straight away would fire both timers: two reads, not one.
        self.wait = integration.FILESET_FIRST_PUBLISH_DELAY + 1

    async def start(self) -> None:
        await integration._setup_bundle_check(self.hass, self.runtime, self.backend)

    async def read(self, promoters: dict[str, dict | None]):
        """One scheduled check that finds `promoters`; returns the repair, or None."""
        self.backend.promoter_nodes = set(promoters)
        self.backend.promoter_payloads = {n: p for n, p in promoters.items() if p is not None}
        self.now += timedelta(seconds=self.wait)
        self.wait = integration.BUNDLE_CHECK_INTERVAL
        async_fire_time_changed(self.hass, self.now)
        await self.hass.async_block_till_done()
        return ir.async_get(self.hass).async_get_issue(DOMAIN, "bundle_parity")


@pytest.fixture
async def check(hass):
    driver = _BundleCheck(hass)
    await driver.start()
    yield driver
    for unsub in driver.runtime[DATA_UNSUB]:
        unsub()


GOOD = {A: _hb(), B: _hb()}
DRIFT = {A: _hb("1" * 16), B: _hb("2" * 16)}
ONE_SILENT = {A: _hb()}


async def test_a_measured_disagreement_raises_the_repair_at_once(check) -> None:
    """At the first check after start, too, not an hour later."""
    issue = await check.read(DRIFT)
    assert issue is not None
    assert "node-b" in issue.translation_placeholders["nodes"]
    assert await check.read(GOOD) is None, "and parity clears it"


@pytest.mark.parametrize(
    "bad",
    [ONE_SILENT, {A: _hb(), B: _hb(stamp="")}, {A: _hb(), B: None}, {A: _hb(), B: _hb("")}],
    ids=["missed-heartbeat", "blank-stamp", "legacy", "blank-build"],
)
async def test_an_unmeasured_fault_needs_two_bad_reads_running(check, bad) -> None:
    assert await check.read(bad) is None, "one bad read is not enough"
    assert await check.read(bad) is not None, "the second is"
    assert await check.read(GOOD) is None


async def test_a_good_read_between_two_bad_ones_starts_the_count_again(check) -> None:
    assert await check.read(ONE_SILENT) is None
    assert await check.read(GOOD) is None
    assert await check.read(ONE_SILENT) is None


async def test_an_empty_read_changes_nothing_either_way(check) -> None:
    """A store that did not answer is evidence of neither drift nor parity."""
    assert await check.read(GOOD) is None
    assert await check.read({}) is None
    assert await check.read({}) is None, "two silences are not two bad reads"
    assert await check.read(ONE_SILENT) is None
    assert await check.read(DRIFT) is not None
    assert await check.read({}) is not None, "silence does not clear a real finding"


def test_the_repair_has_text_in_both_string_files() -> None:
    base = REPO / "custom_components" / "cluster_state_sync"
    for name in ("strings.json", "translations/en.json"):
        issue = json.loads((base / name).read_text())["issues"]["bundle_parity"]
        assert "{nodes}" in issue["description"], name


# --------------------------------------------------------------------------
# The promoter's fingerprint
# --------------------------------------------------------------------------


def _install(tmp_path: pathlib.Path) -> pathlib.Path:
    for name in cluster_promoter.SHARED_BUNDLE_FILES:
        (tmp_path / name).write_text(f"# {name}\n")
    (tmp_path / "cluster-promoter.sh").write_text("NODE_ID=node-a\n")
    return tmp_path


def test_a_one_byte_change_to_a_shared_file_changes_the_fingerprint(tmp_path) -> None:
    d = _install(tmp_path)
    before = cluster_promoter._bundle_fingerprint(d)
    (d / "lease.py").write_text("# lease.py \n")
    assert cluster_promoter._bundle_fingerprint(d) != before


def test_a_per_node_wrapper_does_not_change_the_fingerprint(tmp_path) -> None:
    d = _install(tmp_path)
    before = cluster_promoter._bundle_fingerprint(d)
    (d / "cluster-promoter.sh").write_text("NODE_ID=node-b\n")
    assert cluster_promoter._bundle_fingerprint(d) == before


def test_a_missing_shared_file_changes_the_fingerprint(tmp_path) -> None:
    d = _install(tmp_path)
    before = cluster_promoter._bundle_fingerprint(d)
    (d / "ha-device-preflight.py").unlink()
    assert cluster_promoter._bundle_fingerprint(d) != before


def test_an_unreadable_install_reports_blank_not_a_value(tmp_path, monkeypatch) -> None:
    d = _install(tmp_path)

    def boom(self):
        raise PermissionError("no")

    monkeypatch.setattr(pathlib.Path, "read_bytes", boom)
    assert cluster_promoter._bundle_fingerprint(d) == ""


def test_the_promoter_and_bundle_agree_on_the_shared_files() -> None:
    assert cluster_promoter.SHARED_BUNDLE_FILES == bundle.SHARED_BUNDLE_FILES


def _cfg(node: str, container: str, path: str, peer: str) -> dict:
    return {
        "redis_host": "valkey.lan",
        "redis_port": 6380,
        "redis_db": 2,
        "cluster_namespace": "prod",
        "cluster_secret": "s" * 44,
        "leadership_source": "lease",
        "topology_model": "cold",
        "fileset_enabled": True,
        "statistics_enabled": True,
        "node_id": node,
        "ha_container": container,
        "ha_config_path": path,
        "peer_host": peer,
    }


def test_the_shared_files_really_are_identical_across_nodes() -> None:
    """If a name in the list varied per node, two correct nodes would disagree."""
    one = bundle.build_bundle(_cfg("a-1", "homeassistant", "/srv/ha/config", "b"))
    two = bundle.build_bundle(_cfg("b-2", "home-assistant-2", "/srv/ha", "a"))
    for name in bundle.SHARED_BUNDLE_FILES:
        assert name in one, f"{name} is not emitted by the bundle at all"
        assert one[name] == two[name], f"{name} varies between nodes"
    # And the control: the wrapper DOES vary, so the comparison can fail.
    assert one["cluster-promoter.sh"] != two["cluster-promoter.sh"]


@pytest.mark.parametrize("clock_ok", [True, False])
def test_the_beat_carries_the_build(clock_ok: bool) -> None:
    written: list[list[str]] = []

    class Client:
        def time(self):
            if not clock_ok:
                raise ConnectionError("no TIME")
            return (int(__import__("time").time()), 0)

        def eval(self, script, keys, args):
            written.append(args)
            return 1

    cluster_promoter._beat(Client(), "k", 60_000, A, V, "abc123")
    payload = json.loads(written[0][0])
    assert payload["build"] == "abc123"
    assert payload["bundle_version"] == V


def test_a_real_tick_publishes_the_fingerprint_of_its_install_dir(tmp_path) -> None:
    """The fingerprint must reach the heartbeat, not just exist as a function."""
    from tests.test_cluster_promoter import FakeClient

    d = _install(tmp_path)
    (d / "vrrp-state").write_text("MASTER\n")
    client = FakeClient(holds=True)
    cluster_promoter.run(
        client,
        namespace="prod",
        node_id=A,
        ttl=30,
        state_path=d / "vrrp-state",
        install_dir=d,
        force_path=d / "force-master",
        runner=lambda cmd: 0,
        bundle_version=V,
    )
    assert client.heartbeats, "no heartbeat was written"
    payload = json.loads(client.heartbeats[-1][2][0])
    assert payload["build"] == cluster_promoter._bundle_fingerprint(d)
    assert payload["build"], "a readable install must not publish a blank build"


# --------------------------------------------------------------------------
# The upgrade command, against fake hosts
# --------------------------------------------------------------------------


@functools.cache
def _tick_line(holds: bool, scope: str = "cluster") -> str:
    """What the REAL promoter logs for one tick under a hold."""
    from tests.test_cluster_promoter import FakeClient

    client = FakeClient(holds=holds)
    with tempfile.TemporaryDirectory() as raw:
        d = pathlib.Path(raw)
        (d / "vrrp-state").write_text("MASTER\n" if holds else "BACKUP\n")
        if scope == "cluster":
            client.store[cluster_promoter._hold_key("prod")] = (
                "upgrade. of the bundle\norigin: a-1\n"
            )
        else:
            (d / "hold").write_text("upgrade\n")
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            cluster_promoter.run(
                client,
                namespace="prod",
                node_id=A,
                ttl=30,
                state_path=d / "vrrp-state",
                install_dir=d,
                force_path=d / "force-master",
                runner=lambda cmd: 0,
                hold_path=d / "hold",
            )
    return printed.getvalue().rstrip("\n")


SUDO_STUB = '#!/bin/bash\n[[ -e "$FAKE_ROOT/sudo-broken" ]] && exit 1\nshift\nexec "$@"\n'
#: The store client: `--show-hold` answers from a file, everything else is python.
PYTHON_STUB = f"""#!/bin/bash
for a in "$@"; do
    if [[ "$a" == --show-hold ]]; then
        [[ -e "$FAKE_ROOT/store-broken" ]] && exit 1
        cat "$FAKE_ROOT/store-hold" 2>/dev/null
        exit 0
    fi
done
exec {shlex.quote(sys.executable)} "$@"
"""
OPERATOR_HOLD = "set by a-1: upgrading the bundle\n"


class FakeHosts:
    """Each host is a directory, and the remote scripts really RUN in it.

    `/etc/` is redirected into the directory and `sudo` is a stub, so the real
    rendered `cluster-hold.sh` supplies its own output and exit code. Only
    systemctl, journalctl and the clock are answered here.
    """

    def __init__(self, base: pathlib.Path) -> None:
        self.base = base
        self.calls: list[tuple[str, str]] = []
        self.tick_ok = True
        self.tick_after_install = True
        self.uptime = 250721.47
        self.renewing = {"a"}
        self.tick_scope = "cluster"
        #: (host, script) -> None, or a return code. "before": it never ran.
        self.drop_before = lambda host, script: None
        self.drop_after = lambda host, script: None
        self.on_call = lambda host, script: None
        self.before: dict[str, dict[str, str]] = {}
        for host in ("a", "b"):
            root = self.root(host)
            for d in ("bin", "config", "etc/cluster-sync", "etc/systemd/system", "etc/tmpfiles.d"):
                (root / d).mkdir(parents=True)
            for name, body in (("sudo", SUDO_STUB), ("python3", PYTHON_STUB)):
                (root / "bin" / name).write_text(body)
                (root / "bin" / name).chmod(0o755)
            self.hold(host, OPERATOR_HOLD)
            (root / "config" / ".storage").mkdir()
            self.marker(host).touch()
        self.local_hold("a", "upgrading the bundle\n")

    def root(self, host: str) -> pathlib.Path:
        return self.base / host

    def path(self, host: str, name: str) -> pathlib.Path:
        return self.root(host) / "etc" / "cluster-sync" / name

    def marker(self, host: str) -> pathlib.Path:
        return self.root(host) / "config" / hold.PRESENCE_FILENAME

    def hold(self, host: str, text: str) -> None:
        (self.root(host) / "store-hold").write_text(text)

    def local_hold(self, host: str, text: str) -> None:
        (self.root(host) / "config" / hold.HOLD_FILENAME).write_text(text)

    def install(self, nodes: list[uhb.Node]) -> None:
        """Everything as `install.sh` leaves it."""
        for node in nodes:
            node.rendered = uhb.render(node)
            for path, body in uhb.expected_files(node).items():
                target = self.root(node.ssh) / path.lstrip("/")
                target.write_text(body)
                target.chmod(0o755 if path.endswith((".sh", ".py")) else 0o644)
            if node.has_password:
                secret = self.path(node.ssh, bundle.VALKEY_PASSWORD_FILENAME)
                secret.write_text("SENTINEL-PASSWORD\n")
        self.before = {host: self.files(host) for host in ("a", "b")}

    def edit(self, host: str, name: str, old: str, new: str) -> None:
        path = self.path(host, name)
        text = path.read_text()
        assert old in text
        path.write_text(text.replace(old, new))

    def make_stale(self, *hosts: str, name: str = "lease.py") -> None:
        for host in hosts:
            path = self.path(host, name)
            # A script keeps its settings, which are compared before anything else.
            path.write_text(path.read_text() + "# old\n" if name.endswith(".sh") else "old = 1\n")
        self.before = {host: self.files(host) for host in ("a", "b")}

    def files(self, host: str) -> dict[str, str]:
        etc = self.root(host) / "etc"
        return {str(p.relative_to(etc)): p.read_text() for p in etc.rglob("*") if p.is_file()}

    def unchanged(self, host: str, *, ignoring_staged: bool = False) -> bool:
        now = self.files(host)
        if ignoring_staged:
            now = {k: v for k, v in now.items() if ".staged-" not in k}
        return now == self.before[host]

    def __call__(self, argv: list[str], stdin: bytes | None) -> tuple[int, str]:
        host = argv[3]
        script = shlex.split(argv[4])[2]
        self.calls.append((host, script))
        self.on_call(host, script)
        if (rc := self.drop_before(host, script)) is not None:
            return rc, ""
        rc, out = self._answer(host, script, stdin)
        if (dropped := self.drop_after(host, script)) is not None:
            return dropped, ""
        return rc, out

    def _answer(self, host: str, script: str, stdin: bytes | None) -> tuple[int, str]:
        if script == "cat /proc/uptime":
            return 0, f"{self.uptime:.2f} 99.0\n"
        if script.startswith("systemctl show"):
            # systemd's OWN order, not the order of the -p flags: captured from
            # a node 2026-12-01. A fake in the flags' order hid a parser bug.
            # The stale tick STARTS before the install and EXITS after it --
            # the one case a check on the exit time alone would wrongly accept.
            started = self.uptime + (5.0 if self.tick_after_install else -5.0)
            exited = max(started + 0.07, self.uptime + 1.0)
            result = "success" if self.tick_ok else "exit-code"
            status = "0" if self.tick_ok else "1"
            return 0, (
                f"Result={result}\n"
                f"ExecMainStartTimestampMonotonic={int(started * 1e6)}\n"
                f"ExecMainExitTimestampMonotonic={int(exited * 1e6)}\n"
                f"ExecMainStatus={status}\n"
            )
        if script.startswith("sudo -n journalctl"):
            line = _tick_line(host in self.renewing, self.tick_scope)
            return 0, _journal((self.uptime + 5.0, line))
        root = self.root(host)
        done = subprocess.run(
            ["bash", "-c", script.replace("/etc/", f"{root}/etc/")],
            input=stdin or b"",
            capture_output=True,
            env={"PATH": f"{root}/bin:{os.environ['PATH']}", "FAKE_ROOT": str(root)},
            check=False,
        )
        return done.returncode, done.stdout.decode().replace(f"{root}/etc/", "/etc/")


def _journal(*entries: tuple[float, object]) -> str:
    return "".join(
        json.dumps({"__MONOTONIC_TIMESTAMP": str(int(at * 1e6)), "MESSAGE": msg}) + "\n"
        for at, msg in entries
    )


@pytest.fixture(autouse=True)
def _tagged_checkout(monkeypatch) -> list[str]:
    """The suite does not run from a release tag; `check_checkout` has its own tests."""
    seen: list[str] = []
    monkeypatch.setattr(uhb, "check_checkout", seen.append)
    monkeypatch.setattr(uhb, "TICK_TIMEOUT_SECONDS", 0.05)
    return seen


@pytest.fixture
def hosts(tmp_path) -> FakeHosts:
    return FakeHosts(tmp_path / "hosts")


@pytest.fixture
def nodes(hosts) -> list[uhb.Node]:
    """Standby then leader, both already on this release."""
    common = {k: v for k, v in _cfg("x", "x", "/x", "x").items() if k != "cluster_secret"}
    built = [
        uhb.Node(
            name,
            host,
            {
                **common,
                "node_id": node_id,
                "ha_container": container,
                "ha_config_path": str(hosts.root(host) / "config"),
                "peer_host": peer,
            },
        )
        for name, host, node_id, container, peer in (
            ("standby", "b", "b-2", "ha2", "a"),
            ("leader", "a", "a-1", "ha", "b"),
        )
    ]
    hosts.install(built)
    return built


def _run(nodes, hosts, *, apply: bool = True, **kwargs) -> int:
    kwargs.setdefault("out", lambda *_: None)
    return uhb.run(nodes, version=V, apply=apply, runner=hosts, sleep=lambda _: None, **kwargs)


def _is_commit(script: str) -> bool:
    return "mv -f -t" in script


REAL_SYSTEMCTL = (
    "Result=success\n"
    "ExecMainStartTimestampMonotonic=250720997084\n"
    "ExecMainExitTimestampMonotonic=250721065104\n"
    "ExecMainStatus=0\n"
)


def test_systemctl_output_is_parsed_by_key_from_a_real_capture() -> None:
    props = uhb.parse_systemctl_show(REAL_SYSTEMCTL)
    assert props["ExecMainStatus"] == "0"
    assert props["ExecMainStartTimestampMonotonic"] == "250720997084"


# -- the ordinary run -------------------------------------------------------


def test_matching_nodes_report_clean_and_write_nothing(nodes, hosts) -> None:
    assert _run(nodes, hosts) == 0
    assert hosts.unchanged("a") and hosts.unchanged("b")


def test_dry_run_reports_drift_and_changes_nothing(nodes, hosts) -> None:
    hosts.make_stale("a", name="cluster_promoter.py")
    assert _run(nodes, hosts, apply=False) == 1
    assert hosts.unchanged("a") and hosts.unchanged("b")


def test_stale_files_are_installed_backed_up_and_verified(nodes, hosts) -> None:
    hosts.make_stale("b")
    hosts.make_stale("b", name="notify_master.sh")
    hosts.path("b", "lease.py").chmod(0o700)
    hosts.path("b", "resp.py").unlink()
    assert _run(nodes, hosts) == 0
    for name in ("lease.py", "notify_master.sh", "resp.py"):
        assert hosts.path("b", name).read_text() == nodes[0].rendered[name]
    assert hosts.path("b", "lease.py").stat().st_mode & 0o777 == 0o700, "mode must be kept"
    backups = {k: v for k, v in hosts.files("b").items() if ".bak-" in k}
    assert sorted(k.split("/")[1].split(".bak-")[0] for k in backups) == [
        "lease.py",
        "notify_master.sh",
    ]
    old_script = nodes[0].rendered["notify_master.sh"] + "# old\n"
    assert set(backups.values()) == {"old = 1\n", old_script}
    left = {p.name for p in hosts.path("b", "").iterdir() if p.is_dir()}
    assert left == set(), "no staging directory or __pycache__ may be left"
    assert hosts.unchanged("a")


def test_both_nodes_are_done_in_the_order_listed(nodes, hosts) -> None:
    hosts.make_stale("a", "b")
    assert _run(nodes, hosts) == 0
    assert [host for host, script in hosts.calls if _is_commit(script)] == ["b", "a"]


def test_a_failed_tick_on_the_first_node_stops_before_the_second(nodes, hosts) -> None:
    hosts.make_stale("a", "b")
    hosts.tick_ok = False
    with pytest.raises(uhb.UpgradeError, match="tick after install failed"):
        _run(nodes, hosts)
    assert hosts.unchanged("a"), "the leader must not be touched"


def test_a_tick_that_started_before_the_install_is_not_accepted(nodes, hosts) -> None:
    """It ran the OLD code. Finishing after the install proves nothing."""
    hosts.make_stale("b")
    hosts.tick_after_install = False
    with pytest.raises(uhb.UpgradeError, match="no promoter tick"):
        _run(nodes, hosts)


def test_unreadable_checksums_are_a_refusal_not_missing_files(nodes, hosts) -> None:
    hosts.make_stale("b")
    hosts.drop_before = lambda host, script: 1 if "md5sum" in script else None
    with pytest.raises(uhb.UpgradeError, match="could not read installed checksums"):
        _run(nodes, hosts)
    assert hosts.unchanged("b")


@pytest.mark.parametrize("count", [0, 1])
def test_fewer_than_two_nodes_is_refused(nodes, hosts, count) -> None:
    with pytest.raises(uhb.UpgradeError, match="at least two"):
        _run(nodes[1 : 1 + count], hosts, apply=False)
    assert hosts.calls == []


def test_the_lease_holder_must_be_last_in_the_order(nodes, hosts) -> None:
    hosts.make_stale("a", "b")
    with pytest.raises(uhb.UpgradeError, match="leader holds the lease, so it must be last"):
        _run(nodes[::-1], hosts)
    assert hosts.unchanged("a") and hosts.unchanged("b")


@pytest.mark.parametrize(
    "where", ["etc/cluster-sync/lease.py", "etc/systemd/system/cluster-promoter.timer"]
)
def test_a_symlinked_file_is_refused(nodes, hosts, tmp_path, where) -> None:
    target = hosts.root("b") / where
    real = target.rename(tmp_path / "real")
    target.symlink_to(real)
    real.write_text("old = 1\n")
    with pytest.raises(uhb.UpgradeError, match="is a symlink"):
        _run(nodes, hosts)
    assert target.is_symlink() and real.read_text() == "old = 1\n"


# -- 1. the hold ------------------------------------------------------------


def _status(hosts: FakeHosts, host: str) -> tuple[int, str]:
    return hosts(["ssh", "", "", host, "bash -c '/etc/cluster-sync/cluster-hold.sh status'"], None)


def test_the_real_hold_script_exits_1_when_held_and_is_accepted(nodes, hosts) -> None:
    rc, out = _status(hosts, "b")
    assert rc == 1 and "hold ON  (cluster)" in out
    assert uhb.cluster_hold_problem(rc, out) is None
    # And with the local half too, whose reason can run to several lines.
    (hosts.root("b") / "config" / ".cluster_sync_hold").write_text("one\ntwo\norigin: b-2\n")
    rc, out = _status(hosts, "b")
    assert rc == 1 and "hold ON  (local)" in out
    assert uhb.cluster_hold_problem(rc, out) is None


def test_the_real_hold_script_when_off_or_only_local_is_refused(nodes, hosts) -> None:
    hosts.hold("b", "")
    rc, out = _status(hosts, "b")
    assert rc == 0
    assert "cluster-wide hold is off" in uhb.cluster_hold_problem(rc, out)
    (hosts.root("b") / "config" / ".cluster_sync_hold").write_text("only here\n")
    rc, out = _status(hosts, "b")
    assert rc == 1, "held locally exits 1 as well, so the code alone proves nothing"
    assert "cluster-wide hold is off" in uhb.cluster_hold_problem(rc, out)


HELD = "hold off (local)   -> /x absent\nhold ON  (cluster) -> set by a: why\n"


@pytest.mark.parametrize(
    ("rc", "out"),
    [
        (0, HELD),
        (255, HELD),
        (1, "hold off (local)   -> /x absent\nhold off (cluster) -> no cluster-wide hold\n"),
        (1, ""),
        (1, "hold ON\n"),
        (1, "hold ON  (cluster) -> set by a: why\n"),
        (1, HELD + "hold off (cluster) -> no cluster-wide hold\n"),
        (1, HELD + "trailing\n"),
        (1, "noise\n" + HELD),
    ],
)
def test_unreadable_or_contradictory_hold_output_is_refused(rc, out) -> None:
    assert uhb.cluster_hold_problem(1, HELD) is None, "the control"
    assert uhb.cluster_hold_problem(rc, out)


def test_an_automatic_restart_hold_is_refused(nodes, hosts) -> None:
    """It expires on its own, possibly in the middle of the upgrade."""
    hosts.make_stale("b")
    hosts.hold("b", f"set by a-1: {hold.AUTO_HOLD_MARKER} Home Assistant is restarting\n")
    with pytest.raises(uhb.UpgradeError, match="expires by itself"):
        _run(nodes, hosts)
    assert hosts.unchanged("b")


@pytest.mark.parametrize("unheld", ["a", "b"])
@pytest.mark.parametrize("stale", ["a", "b"])
def test_every_node_must_be_held_even_one_that_needs_no_change(nodes, hosts, stale, unheld) -> None:
    hosts.make_stale(stale)
    hosts.hold(unheld, "")
    with pytest.raises(uhb.UpgradeError, match="hold is not ON"):
        _run(nodes, hosts)
    assert hosts.unchanged("a") and hosts.unchanged("b")
    assert not any(".staged-" in script for _, script in hosts.calls)


def test_a_hold_lifted_while_staging_stops_before_the_move(nodes, hosts) -> None:
    hosts.make_stale("b")

    def lift(host: str, script: str) -> None:
        if 'cat > "$N"' in script:
            hosts.hold("a", "")

    hosts.on_call = lift
    with pytest.raises(uhb.UpgradeError, match="leader: maintenance hold is not ON"):
        _run(nodes, hosts)
    assert hosts.unchanged("b"), "nothing installed, and the staged files cleaned up"


def test_a_hold_lifted_after_the_first_node_stops_before_the_second(nodes, hosts) -> None:
    hosts.make_stale("a", "b")

    def lift(host: str, script: str) -> None:
        if _is_commit(script):
            hosts.hold("b", "")

    hosts.on_call = lift
    with pytest.raises(uhb.UpgradeError, match="hold is not ON"):
        _run(nodes, hosts)
    assert hosts.unchanged("a")
    assert not any(host == "a" and ".staged-" in script for host, script in hosts.calls)


def test_the_leader_needs_its_local_hold_too(nodes, hosts) -> None:
    hosts.make_stale("b")
    for text in (None, hold.auto_hold_body(origin="a-1")):
        if text is None:
            (hosts.root("a") / "config" / hold.HOLD_FILENAME).unlink()
        else:
            hosts.local_hold("a", text)
        with pytest.raises(uhb.UpgradeError, match="leader: .* no local hold of its own"):
            _run(nodes, hosts)
        assert hosts.unchanged("b")
        assert not any(".staged-" in script for _, script in hosts.calls)


#: `cluster-hold.sh status` up to 0.6.3, for the cluster half.
OLD_STATUS = """
        if CLUSTER="$("$PROMOTER" --show-hold 2>/dev/null)" && [[ -n "$CLUSTER" ]]; then
            echo "hold ON  (cluster) -> $CLUSTER"
            RC=1
        else
            echo "hold off (cluster) -> no cluster-wide hold"
        fi
        exit "$RC"
"""


def _install_old_hold_script(hosts: FakeHosts, *names: str) -> None:
    for host in names:
        path = hosts.path(host, "cluster-hold.sh")
        head, rest = path.read_text().split("        # Reported separately, never merged", 1)
        path.write_text(head + OLD_STATUS + rest[rest.index("        ;;") :])
    hosts.before = {host: hosts.files(host) for host in ("a", "b")}


@pytest.mark.parametrize("old", [(), ("a", "b")], ids=["this-release", "older-hold-script"])
def test_a_hold_that_cannot_be_read_is_refused(nodes, hosts, old) -> None:
    hosts.make_stale("b")
    _install_old_hold_script(hosts, *old)
    (hosts.root("b") / "store-broken").touch()
    with pytest.raises(uhb.UpgradeError) as refused:
        _run(nodes, hosts)
    assert hosts.unchanged("a") and hosts.unchanged("b")
    if not old:
        assert "could not be read" in str(refused.value)
        assert "is not ON" not in str(refused.value), "nobody knows that"


def test_nodes_with_the_older_hold_script_can_still_be_upgraded(nodes, hosts) -> None:
    """Node by node: the first is on the new script while the second is on the old."""
    _install_old_hold_script(hosts, "a", "b")
    _run(nodes, hosts)
    for host in ("a", "b"):
        assert "hold ???" in hosts.path(host, "cluster-hold.sh").read_text()


@pytest.mark.parametrize("rc", [0, 1, 3, 255])
def test_an_unreadable_cluster_half_is_refused_whatever_the_exit_code(rc) -> None:
    for local in ("off", "ON "):
        out = f"hold {local} (local)   -> /x\nhold ??? (cluster) -> could NOT be read\n"
        assert uhb.cluster_hold_problem(rc, out)


#: The shape read from two live nodes on 2026-12-27, with invented names.
LIVE_REASON = "set 2027-01-02T03:04:05+00:00 by ops (ticket 12; step 3): bundle, then reboot"
LIVE_STATUS = (
    "hold ON  (local)   -> /srv/ha/config/.cluster_sync_hold\n"
    f"  reason: {LIVE_REASON}\n"
    f"hold ON  (cluster) -> set by node-one: {LIVE_REASON}\n"
)


def test_hold_output_of_the_live_shape_is_accepted() -> None:
    assert uhb.cluster_hold_problem(1, LIVE_STATUS, need_local=True) is None
    assert uhb.cluster_hold_problem(0, LIVE_STATUS)
    assert uhb.cluster_hold_problem(1, LIVE_STATUS.replace("ON  (cluster)", "off (cluster)"))


@pytest.mark.parametrize("who", ["this node", "node-one-0001"])
@pytest.mark.parametrize(("words", "renewed"), [("Renewed", True), ("Not holding", False)])
def test_journal_lines_of_the_live_shape_are_read(who, words, renewed) -> None:
    line = (
        f"cluster promoter: CLUSTER-WIDE maintenance hold, set by {who} -- failover is "
        f"suspended on EVERY node until it is cleared. {words} the lease, taking no action."
    )
    assert uhb.tick_renewed(_journal((10, line)), 5) is renewed


# -- 2. staging, moving, and the lease --------------------------------------


@pytest.mark.parametrize("nth", [0, 1])
def test_a_connection_lost_while_staging_changes_no_installed_file(nodes, hosts, nth) -> None:
    hosts.make_stale("b")
    hosts.make_stale("b", name="resp.py")
    uploads: list[str] = []

    def drop(host: str, script: str) -> int | None:
        if 'cat > "$N"' in script:
            uploads.append(script)
            return 255 if len(uploads) == nth + 1 else None
        return None  # the link comes back: a lost upload must still stop the run

    hosts.drop_before = drop
    with pytest.raises(uhb.UpgradeError, match=r"staging [\w.]+ failed"):
        _run(nodes, hosts)
    assert hosts.unchanged("b", ignoring_staged=True)
    assert not any(_is_commit(script) for _, script in hosts.calls)


@pytest.mark.parametrize("name", ["lease.py", "notify_master.sh"])
def test_a_file_that_does_not_parse_is_never_installed(nodes, hosts, monkeypatch, name) -> None:
    real = uhb.render
    monkeypatch.setattr(uhb, "render", lambda n: {**real(n), name: real(n)[name] + "if (\n"})
    # Another file sorts first and is good: it must not be installed either.
    hosts.make_stale("b", name="crypto.py")
    with pytest.raises(uhb.UpgradeError, match=f"staging {name} failed"):
        _run(nodes, hosts)
    assert hosts.unchanged("b"), "and the staging directory is cleaned up"


def test_a_staged_file_damaged_before_the_move_is_not_installed(nodes, hosts) -> None:
    hosts.make_stale("b")

    def damage(host: str, script: str) -> None:
        if _is_commit(script):
            next(hosts.path("b", "").glob(".staged-*/lease.py")).write_text("x = 1\n")

    hosts.on_call = damage
    with pytest.raises(uhb.UpgradeError, match="installing failed"):
        _run(nodes, hosts)
    assert hosts.unchanged("b", ignoring_staged=True), "not even a backup is made"


def test_all_files_move_in_one_remote_script(nodes, hosts) -> None:
    hosts.make_stale("b")
    hosts.make_stale("b", name="resp.py")
    hosts.drop_after = lambda host, script: 255 if _is_commit(script) else None
    with pytest.raises(uhb.UpgradeError, match="may be old, new or mixed"):
        _run(nodes, hosts)
    # The connection died, the script had not: it did all of them.
    for name in ("lease.py", "resp.py"):
        assert hosts.path("b", name).read_text() == nodes[0].rendered[name]
    assert hosts.unchanged("a")


def test_the_lease_moving_during_a_node_stops_the_run(nodes, hosts) -> None:
    hosts.make_stale("a", "b")

    def failover(host: str, script: str) -> None:
        if _is_commit(script):
            hosts.renewing = {"b"}

    hosts.on_call = failover
    with pytest.raises(uhb.UpgradeError, match="lease moved from leader to standby"):
        _run(nodes, hosts)
    assert hosts.unchanged("a")


@pytest.mark.parametrize(("renewing", "count"), [(set(), "0"), ({"a", "b"}, "2")])
def test_no_leader_or_two_is_refused_before_any_write(nodes, hosts, renewing, count) -> None:
    hosts.make_stale("b")
    hosts.renewing = renewing
    with pytest.raises(uhb.UpgradeError, match=f"renewing the lease, found {count}"):
        _run(nodes, hosts)
    assert hosts.unchanged("b")


def test_a_promoter_that_sees_only_a_local_hold_is_refused(nodes, hosts) -> None:
    hosts.make_stale("b")
    hosts.tick_scope = "local"
    with pytest.raises(uhb.UpgradeError, match="cannot tell who holds the lease"):
        _run(nodes, hosts)
    assert hosts.unchanged("b")


def test_the_lease_answer_comes_from_the_real_promoters_words() -> None:
    assert uhb.tick_renewed(_journal((10, _tick_line(True))), 5) is True
    assert uhb.tick_renewed(_journal((10, _tick_line(False))), 5) is False


@pytest.mark.parametrize(
    "journal",
    [
        "",
        "not json\n",
        "[]\n",
        _journal((10, None)),
        _journal((10, "cluster promoter: Renewed the lease")),
        _journal((4, _tick_line(True))),
        _journal((10, _tick_line(True, "local"))),
    ],
    ids=["empty", "garbage", "not-an-object", "no-text", "other-line", "too-old", "local-hold"],
)
def test_a_journal_that_proves_nothing_is_not_an_answer(journal) -> None:
    assert uhb.tick_renewed(journal, 5) is None


def test_the_newest_tick_wins() -> None:
    journal = _journal((10, _tick_line(True)), (20, _tick_line(False)))
    assert uhb.tick_renewed(journal, 5) is False


# -- 3. nodes.json describes this host --------------------------------------


@pytest.mark.parametrize(
    ("key", "value", "setting"),
    [
        ("node_id", "a-1", "NODE_ID"),
        ("ha_container", "ha", "ha-container"),
        ("ha_config_path", "/srv/other", "hold-file"),
        ("cluster_namespace", "test", "namespace"),
        ("redis_host", "other.lan", "redis"),
        ("redis_port", 6379, "redis"),
        ("redis_db", 3, "db"),
        ("redis_username", "someone", "username"),
        ("redis_use_tls", True, "tls"),
        ("ha_container_ip", "192.0.2.7", "HA_URL"),
        ("topology_model", "warm", "reconcile-backup"),
    ],
)
def test_a_setting_that_does_not_match_the_host_is_refused(
    nodes, hosts, key, value, setting
) -> None:
    hosts.make_stale("b")
    nodes[0].cfg[key] = value
    with pytest.raises(uhb.UpgradeError, match="does not describe this host") as err:
        _run(nodes, hosts)
    assert re.search(rf"\b{setting} \(", str(err.value))
    assert hosts.unchanged("b")


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ("    --ttl 30 \\\n", "    --ttl 45 \\\n", "ttl (different value"),
        ("    --ttl 30 \\\n", "", "ttl (only in the render"),
        (
            "    --ttl 30 \\\n",
            "    --ttl 30 \\\n    --password SENTINEL \\\n",
            "password (only installed",
        ),
        (
            "    --ttl 30 \\\n",
            "    --ttl 30 \\\n    --password=SENTINEL \\\n",
            "password (only installed",
        ),
        ("    HA_URL=http://127", "    HA_URL=http://u:SENTINEL@127", "HA_URL (different value"),
        ('NO_PROBE_FLAG=""', 'NO_PROBE_FLAG="--no-probe"', "NO_PROBE_FLAG (different value"),
        ("    $NO_PROBE_FLAG \\\n", "    SENTINEL \\\n", "extra arguments (different value"),
    ],
)
def test_a_hand_edited_wrapper_is_refused_without_printing_values(
    nodes, hosts, old, new, said
) -> None:
    hosts.edit("b", "cluster-promoter.sh", old, new)
    printed: list[str] = []
    with pytest.raises(uhb.UpgradeError) as err:
        _run(nodes, hosts, out=printed.append)
    assert said in str(err.value)
    assert "SENTINEL" not in str(err.value) + "".join(printed)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "echo hello\n",
        'python3 cluster_promoter.py --redis "SENTINEL\n',
        "python3 cluster_promoter.py\n",
    ],
)
def test_a_wrapper_that_cannot_be_parsed_is_refused(nodes, hosts, text) -> None:
    hosts.path("b", "cluster-promoter.sh").write_text(text)
    with pytest.raises(uhb.UpgradeError, match="cannot (read|parse)") as err:
        _run(nodes, hosts)
    assert "SENTINEL" not in str(err.value)


def test_only_the_bundle_version_may_differ_freely(nodes, hosts) -> None:
    hosts.edit("b", "cluster-promoter.sh", f"--bundle-version {V}", "--bundle-version 0.0.1")
    assert _run(nodes, hosts) == 0
    assert (
        hosts.path("b", "cluster-promoter.sh").read_text()
        == nodes[0].rendered["cluster-promoter.sh"]
    )


def test_an_allowed_setting_is_accepted_and_no_other(nodes, hosts) -> None:
    hosts.edit("b", "cluster-promoter.sh", "--base-grace 120", "--base-grace 60")
    assert _run(nodes, hosts, apply=False, allowed=frozenset({"base-grace"})) == 1
    hosts.edit("b", "cluster-promoter.sh", "--ttl 30", "--ttl 45")
    with pytest.raises(uhb.UpgradeError, match=r"ttl \(different") as err:
        _run(nodes, hosts, allowed=frozenset({"base-grace"}))
    assert "base-grace" not in str(err.value)


@pytest.mark.parametrize("name", ["NODE_ID", "node-id"])
def test_the_node_id_can_never_be_allowed(nodes, hosts, name) -> None:
    with pytest.raises(uhb.UpgradeError, match="cannot be allowed"):
        _run(nodes, hosts, allowed=frozenset({name}))


# Every render input, with a second value and the settings that make it matter.
WARM = {"topology_model": "warm", "iot_subnets": "192.0.2.0/24"}
COMPOSE = {"ha_start_mode": "compose", "compose_file": "/srv/one.yml"}
TLS = {"redis_use_tls": True, "redis_tls_ca_certs": "/srv/one.crt"}
INPUT_CASES: list[tuple[str, object, dict]] = [
    ("block_discovery", False, WARM),
    ("block_discovery", False, {**WARM, "docker_network": "bridge"}),
    ("cluster_namespace", "other", {}),
    ("compose_env_file", "/srv/env", COMPOSE),
    ("compose_file", "/srv/two.yml", COMPOSE),
    ("compose_profile", "home", COMPOSE),
    ("compose_service", "svc", COMPOSE),
    ("docker_network", "host", WARM),
    ("docker_network", "bridge", {**WARM, "docker_network": "macvlan"}),
    ("fileset_stale_after", 7, {}),
    ("ha_config_path", "/srv/other", {}),
    ("ha_container", "other", {}),
    ("ha_container", "other", COMPOSE),
    ("ha_container_ip", "192.0.2.9", {}),
    ("ha_container_ip", "192.0.2.9", {**WARM, "docker_network": "macvlan"}),
    ("ha_start_mode", "compose", {}),
    ("ha_uid", 1234, WARM),
    ("iot_subnets", "198.51.100.0/24", WARM),
    ("iot_subnets", "198.51.100.0/24", {**WARM, "docker_network": "bridge"}),
    ("iot_subnets", "", {**WARM, "docker_network": "macvlan"}),
    ("node_id", "other", {}),
    ("redis_db", 9, {}),
    ("redis_host", "other.lan", {}),
    ("redis_port", 7000, {}),
    ("redis_tls_ca_certs", "/srv/two.crt", TLS),
    ("redis_use_tls", True, {}),
    ("redis_username", "someone", {}),
    ("settle_delay", 99, WARM),
    ("statistics_enabled", False, {}),
    ("statistics_interval_minutes", 60, {}),
    ("topology_model", "warm", {}),
]
#: Inputs with no comparison, and why. `fileset_enabled` off renders no promoter.
NOT_COMPARED = {
    "peer_host": "reaches install.sh only, which is never shipped",
    "cluster_secret": "reaches the key file only, which is never shipped",
    "redis_password": "its file's existence is tested on the host instead",
    "fileset_enabled": "off is refused outright",
}


def _inputs_read_by_the_bundle() -> set[str]:
    """What `build_bundle` really reads, plus every `cfg` lookup in its source."""
    seen: set[str] = set()

    class Recorder(dict):
        def get(self, key, default=None):
            seen.add(key)
            return super().get(key, default)

        def __getitem__(self, key):
            seen.add(key)
            return super().__getitem__(key)

    for extra in (*(case[2] for case in INPUT_CASES), {**WARM, **COMPOSE, **TLS}):
        bundle.build_bundle(Recorder({**_cfg("n", "ha", "/srv/ha", "p"), **extra}))
    source = pathlib.Path(bundle.__file__).read_text()
    names = re.findall(r"cfg(?:\.get\(|\[)\s*(\w+)", source)
    return seen | {getattr(bundle, name) for name in names}


def test_every_render_input_has_a_comparison() -> None:
    """Fails when bundle.py starts reading an input the upgrade does not compare."""
    assert _inputs_read_by_the_bundle() == {key for key, _, _ in INPUT_CASES} | set(NOT_COMPARED)


@pytest.mark.parametrize(("key", "other"), [("peer_host", "zz"), ("cluster_secret", "z" * 44)])
def test_uncompared_inputs_reach_no_file_we_ship(nodes, key, other) -> None:
    for extra in ({}, WARM):
        cfg = {**nodes[0].cfg, **extra, "cluster_secret": "s" * 44}
        one, two = bundle.build_bundle(cfg), bundle.build_bundle({**cfg, key: other})
        assert (
            not {n for n in one if one[n] != two.get(n)} - bundle.SECRET_FILENAMES - {"install.sh"}
        )


def test_a_nodes_file_with_the_fileset_off_is_refused(nodes, hosts) -> None:
    nodes[0].cfg["fileset_enabled"] = False
    with pytest.raises(uhb.UpgradeError, match="render no promoter"):
        _run(nodes, hosts)


@pytest.mark.parametrize("direction", ["installed-has-it", "nodes-file-has-it"])
@pytest.mark.parametrize(("key", "other", "context"), INPUT_CASES)
def test_every_input_that_differs_is_refused_by_name(
    nodes, hosts, key, other, context, direction
) -> None:
    node = nodes[0]
    plain = {**node.cfg, **context}
    changed = {**plain, key: other}
    on_host, in_file = (changed, plain) if direction == "installed-has-it" else (plain, changed)
    node.cfg = on_host
    hosts.path("b", "").rename(hosts.root("b") / "etc" / "before")
    hosts.path("b", "").mkdir()
    hosts.install(nodes)
    uhb.check_identity(node, hosts)  # the control: what is installed matches itself
    node.cfg = in_file
    node.rendered = uhb.render(node)
    with pytest.raises(uhb.UpgradeError, match="does not describe this host") as err:
        uhb.check_identity(node, hosts)
    named = {"node_id": "NODE_ID"}.get(key, key)
    assert f"{named} (" in str(err.value)
    assert hosts.unchanged("b")


def test_omitted_compose_settings_stop_the_whole_run(nodes, hosts) -> None:
    """The reproduced fault: `docker start` was written over `docker compose up`."""
    for node in nodes:
        node.cfg |= COMPOSE
    hosts.install(nodes)
    for node in nodes:
        for key in COMPOSE:
            del node.cfg[key]
    hosts.make_stale("b")
    with pytest.raises(uhb.UpgradeError, match=r"compose_file \(.*ha_start_mode \(") as err:
        _run(nodes, hosts)
    assert "/srv/one.yml" not in str(err.value)
    assert hosts.unchanged("a") and hosts.unchanged("b")


def test_a_setting_that_cannot_be_read_must_be_allowed_even_if_stated(nodes, hosts) -> None:
    hosts.edit("b", "cluster-fileset-swap.sh", "STALE_AFTER=", "LIMIT=")
    hosts.edit("b", "notify_master.sh", "docker start ", "/usr/local/bin/start-ha ")
    hosts.before["b"] = hosts.files("b")
    with pytest.raises(uhb.UpgradeError, match="compare it by hand") as err:
        _run(nodes, hosts)
    assert "fileset_stale_after (cannot be read" in str(err.value)
    assert "ha_start_mode (cannot be read" in str(err.value)
    # Stated in nodes.json, as the example file does: a hand-edited start
    # command would be replaced, so that alone must not be enough.
    nodes[0].cfg |= {"fileset_stale_after": 1800, "ha_start_mode": "docker"}
    for apply in (False, True):
        with pytest.raises(uhb.UpgradeError, match="ha_start_mode"):
            _run(nodes, hosts, apply=apply)
    assert hosts.unchanged("a") and hosts.unchanged("b")
    named = frozenset({"fileset_stale_after", "ha_start_mode", "ha_container"})
    assert _run(nodes, hosts, apply=False, allowed=named) == 1


def test_a_changed_setting_can_be_allowed_by_name(nodes, hosts) -> None:
    hosts.edit("b", "cluster-fileset-swap.sh", "STALE_AFTER=", "STALE_AFTER=9")
    with pytest.raises(uhb.UpgradeError, match="fileset_stale_after"):
        _run(nodes, hosts, apply=False)
    assert _run(nodes, hosts, apply=False, allowed=frozenset({"fileset_stale_after"})) == 1


@pytest.mark.parametrize(
    ("file", "old", "new", "said"),
    [
        ("apply-leader.sh", "NETWORK_MODE= ", "NETWORK_MODE=host ", "docker_network ("),
        ("leader-macvlan.nft", 'device "eth0"', 'device "ens9"', "macvlan device ("),
    ],
)
def test_values_the_operator_filled_in_by_hand_are_not_blanked(
    nodes, hosts, file, old, new, said
) -> None:
    for node in nodes:
        node.cfg |= WARM
    hosts.install(nodes)
    hosts.edit("b", file, old, new)
    with pytest.raises(uhb.UpgradeError) as err:
        _run(nodes, hosts)
    assert said in str(err.value)


def test_the_example_nodes_file_shows_the_compose_settings() -> None:
    for node in uhb.load_nodes(REPO / "docs" / "examples-upgrade-nodes.json"):
        assert {"ha_start_mode", *uhb._COMPOSE_KEYS} <= node.cfg.keys()


# -- the presence marker, which only install.sh creates ----------------------


@pytest.mark.parametrize("host", ["a", "b"])
@pytest.mark.parametrize("stale", [("b",), ()], ids=["something-to-install", "all-current"])
def test_a_node_without_its_marker_is_refused_before_any_write(nodes, hosts, host, stale) -> None:
    """The new promoter refuses to promote without it, so finishing the upgrade
    would leave a standby that declines every failover."""
    hosts.make_stale(*stale)
    hosts.marker(host).unlink()
    name = {"a": "leader", "b": "standby"}[host]

    with pytest.raises(uhb.UpgradeError, match="would refuse every failover") as err:
        _run(nodes, hosts)

    assert f"{name}: " in str(err.value)
    assert f"sudo touch {hosts.marker(host)}" in str(err.value)
    assert " mounted at /" in str(err.value), "which disk is the operator's to judge"
    assert not hosts.marker(host).exists(), "and never created here"
    assert hosts.unchanged("a") and hosts.unchanged("b")


def test_the_dry_run_reports_a_missing_marker_and_is_not_clean(nodes, hosts) -> None:
    hosts.marker("b").unlink()
    said: list[str] = []

    assert _run(nodes, hosts, apply=False, out=said.append) == 1

    assert "standby: " in "\n".join(said) and "would refuse every failover" in "\n".join(said)
    assert not any("nodes match" in line for line in said)


@pytest.mark.parametrize("marker", [True, False], ids=["marker-there", "marker-missing"])
def test_a_config_path_without_storage_is_never_told_to_create_the_marker(
    nodes, hosts, marker
) -> None:
    """A bare mountpoint. The marker vouches that the disk is mounted, so one
    lying there is a false witness, and advice to create it would make one."""
    (hosts.root("b") / "config" / ".storage").rmdir()
    if not marker:
        hosts.marker("b").unlink()

    with pytest.raises(uhb.UpgradeError, match="holds no .storage") as err:
        _run(nodes, hosts)

    assert "sudo touch" not in str(err.value)


def test_a_marker_check_that_did_not_run_is_a_refusal_not_a_pass(nodes, hosts) -> None:
    hosts.drop_before = lambda _host, script: 255 if hold.PRESENCE_FILENAME in script else None
    with pytest.raises(uhb.UpgradeError, match="cannot tell whether"):
        _run(nodes, hosts)


def test_compose_flags_a_release_adds_need_no_permission(nodes, hosts) -> None:
    """They repeat what the notify scripts already show, and those ARE compared:
    asking for four more --allow-setting-change says nothing new."""
    for node in nodes:
        node.cfg |= COMPOSE
    hosts.install(nodes)
    for flag, value in (("service", "ha2"), ("file", "/srv/one.yml")):
        hosts.edit("b", "cluster-promoter.sh", f"    --compose-{flag} {value} \\\n", "")
    assert _run(nodes, hosts, apply=False) == 1

    hosts.edit("a", "cluster-promoter.sh", "/srv/one.yml", "/srv/other.yml")
    with pytest.raises(uhb.UpgradeError, match=r"compose-file \(different value"):
        _run(nodes, hosts, apply=False)


# -- 4. deployments with no Valkey password ---------------------------------


def test_a_node_without_a_password_file_gets_scripts_that_need_none(nodes, hosts) -> None:
    for node in nodes:
        node.has_password = False
        hosts.path(node.ssh, bundle.VALKEY_PASSWORD_FILENAME).unlink()
    hosts.install(nodes)
    for node in nodes:
        node.has_password = True  # what a fresh run starts from
    assert _run(nodes, hosts) == 0, "a correct no-password install must already match"
    assert "PASSWORD_FILE" not in nodes[0].rendered["cluster-fileset-pull.sh"]


def test_a_node_with_a_password_file_keeps_scripts_that_read_it(nodes, hosts) -> None:
    assert _run(nodes, hosts) == 0
    assert "PASSWORD_FILE" in nodes[0].rendered["cluster-fileset-pull.sh"]


def test_a_failed_password_check_is_a_refusal_not_no_password(nodes, hosts) -> None:
    (hosts.root("b") / "sudo-broken").touch()
    with pytest.raises(uhb.UpgradeError, match="cannot tell whether the Valkey password"):
        _run(nodes, hosts)


def test_a_password_path_that_is_not_a_file_is_refused(nodes, hosts) -> None:
    path = hosts.path("b", bundle.VALKEY_PASSWORD_FILENAME)
    path.unlink()
    path.symlink_to("/nonexistent")
    with pytest.raises(uhb.UpgradeError, match="cannot tell whether the Valkey password"):
        _run(nodes, hosts)


def test_credentials_are_never_compared_read_sent_or_backed_up(nodes, hosts) -> None:
    hosts.make_stale("a", "b")
    answers: list[str] = []

    def spy(argv, stdin):
        rc, out = hosts(argv, stdin)
        answers.append(out)
        assert b"SENTINEL" not in (stdin or b"")
        return rc, out

    printed: list[str] = []
    assert (
        uhb.run(nodes, version=V, apply=True, runner=spy, sleep=lambda _: None, out=printed.append)
        == 0
    )
    assert "SENTINEL" not in "".join(answers + printed)
    naming = [s for _, s in hosts.calls if any(n in s for n in bundle.SECRET_FILENAMES)]
    assert len(naming) == 2, "one existence test per node, and nothing else"
    assert all("test -f" in s and "cat" not in s for s in naming)
    for host in ("a", "b"):
        assert not [k for k in hosts.files(host) if "valkey.env.bak" in k or "key.bak" in k]


# -- 6. install.sh, live units, and the checkout ----------------------------


def test_install_sh_is_neither_compared_nor_copied(nodes, hosts) -> None:
    """It copies its siblings and never itself, so on a host it is always absent."""
    assert "install.sh" in bundle.build_bundle({**nodes[0].cfg, "cluster_secret": "s" * 44})
    assert "install.sh" not in nodes[0].rendered
    assert not hosts.path("b", "install.sh").exists()


@pytest.mark.parametrize(
    "path",
    [
        "etc/systemd/system/cluster-promoter.timer",
        "etc/systemd/system/cluster-promoter.service",
        "etc/tmpfiles.d/cluster-sync.conf",
        "etc/cluster-sync/cluster-promoter.timer",
    ],
)
@pytest.mark.parametrize("how", ["changed", "missing"])
def test_a_unit_difference_refuses_apply(nodes, hosts, path, how) -> None:
    target = hosts.root("b") / path
    target.write_text("old") if how == "changed" else target.unlink()
    hosts.make_stale("b")
    with pytest.raises(uhb.UpgradeError, match=r"units differ.*run that node's install\.sh"):
        _run(nodes, hosts)
    assert hosts.unchanged("b")


def test_a_checkout_of_another_version_is_refused(nodes, hosts) -> None:
    with pytest.raises(uhb.UpgradeError, match="check out the release tag"):
        uhb.run(nodes, version="0.0.1", apply=False, runner=hosts, out=lambda *_: None)


@pytest.mark.parametrize("apply", [True, False])
def test_the_checkout_is_checked_before_any_host_is_contacted(
    nodes, hosts, monkeypatch, apply
) -> None:
    def refuse(version: str) -> None:
        raise uhb.UpgradeError(f"not {version}")

    monkeypatch.setattr(uhb, "check_checkout", refuse)
    with pytest.raises(uhb.UpgradeError, match=f"not {re.escape(V)}"):
        _run(nodes, hosts, apply=apply)
    assert hosts.calls == []


def test_check_checkout_wants_the_tag_and_a_clean_tree(tmp_path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
            + ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            check=True,
            capture_output=True,
        )

    check = _REAL_CHECK_CHECKOUT
    with pytest.raises(uhb.UpgradeError, match="cannot be shown"):
        check("1.0.0", tmp_path)  # not a repository at all
    git("init", "-q")
    (tmp_path / "f").write_text("1")
    git("add", "f")
    git("commit", "-qm", "one")
    with pytest.raises(uhb.UpgradeError, match="cannot be shown"):
        check("1.0.0", tmp_path)  # no such tag
    git("tag", "-am", "release", "v1.0.0")
    check("1.0.0", tmp_path)

    (tmp_path / "new").write_text("x")
    with pytest.raises(uhb.UpgradeError, match="uncommitted or untracked"):
        check("1.0.0", tmp_path)
    (tmp_path / "new").unlink()
    (tmp_path / "f").write_text("2")
    with pytest.raises(uhb.UpgradeError, match="uncommitted or untracked"):
        check("1.0.0", tmp_path)
    git("commit", "-qam", "two")
    with pytest.raises(uhb.UpgradeError, match="not at tag v1.0.0"):
        check("1.0.0", tmp_path)


def test_a_secret_in_the_nodes_file_is_refused(tmp_path) -> None:
    path = tmp_path / "nodes.json"
    path.write_text(
        json.dumps({"nodes": [{"name": "a", "ssh": "a", "cfg": {"cluster_secret": "x"}}]})
    )
    with pytest.raises(uhb.UpgradeError, match="does not belong"):
        uhb.load_nodes(path)


def test_the_example_nodes_file_loads_and_renders() -> None:
    nodes = uhb.load_nodes(REPO / "docs" / "examples-upgrade-nodes.json")
    assert [n.name for n in nodes] == ["standby", "leader"]
    for node in nodes:
        assert "cluster_promoter.py" in uhb.render(node)
