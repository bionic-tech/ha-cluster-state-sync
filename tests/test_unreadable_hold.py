"""A maintenance hold that could not be READ is not a hold that is off.

The promoter used to take "the store answered with an error" as "nobody set a
hold", and could take a free lease through one. `cluster-hold.sh status` printed
"no cluster-wide hold" for the same reason.

The real `run()` and `ValkeyClient` over the socket-shaped store of
`test_late_reply.py`; the shell half runs the real `cluster-hold.sh`,
`cluster-promoter.sh` and `cluster_promoter.py` of a generated bundle, with only
the socket replaced. No socket is opened.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
from unittest.mock import MagicMock, patch

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.cluster_state_sync as integration
from custom_components.cluster_state_sync import switch
from custom_components.cluster_state_sync.backend import RedisBackend
from custom_components.cluster_state_sync.binary_sensor import MaintenanceHoldBinarySensor
from custom_components.cluster_state_sync.bundle import build_bundle
from custom_components.cluster_state_sync.const import DOMAIN
from custom_components.cluster_state_sync.coordinator import BackendHealthCoordinator
from custom_components.cluster_state_sync.leadership import LeadershipMonitor
from custom_components.cluster_state_sync.scripts import cluster_promoter
from custom_components.cluster_state_sync.switch import MaintenanceHoldSwitch
from scripts import upgrade_host_bundle as uhb
from tests.test_bundle import _topology_cfg
from tests.test_cluster_promoter import NODE
from tests.test_late_reply import HOLD, LEADER, PEER, VERSION, Store, _one_shot, _tick

LOADING = b"-LOADING Valkey is loading the dataset in memory\r\n"
OPERATORS = "swapping the disk\norigin: the-peer\n"


class Refusing(Store):
    """Answers every command, but the hold read with an error."""

    def answer(self, args: list[str]) -> tuple[str, bytes]:
        name, reply = super().answer(args)
        return name, LOADING if name == "get-hold" else reply


def _serving() -> dict[str, bool]:
    return {"Restarting": False, "Running": True}


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorded state is old, so the cold-standby reconcile is armed."""
    monkeypatch.setattr(cluster_promoter, "_recently_touched", lambda *_a: False)


def test_the_control_a_second_live_instance_is_stopped_when_there_is_no_hold(
    tmp_path: pathlib.Path, settled: None
) -> None:
    store = Store(**{LEADER: PEER})
    result = _tick(
        tmp_path, store, previous="BACKUP", reconcile_backup=True, inspect_container=_serving
    )
    assert result == (0, ["notify_backup.sh"], "BACKUP")


# -- the promoter: no take -----------------------------------------------------


@pytest.mark.parametrize("previous", ["BACKUP", ""])
def test_an_unreadable_hold_does_not_permit_a_take(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], previous: str
) -> None:
    store = Refusing(**{HOLD: OPERATORS})

    assert _tick(tmp_path, store, previous=previous) == (1, [], previous)

    assert LEADER not in store.data, "the free lease was taken through the hold"
    err = capsys.readouterr().err
    assert "could not be read" in err and "LOADING" in err


def test_the_control_the_same_standby_takes_the_lease_when_there_is_no_hold(
    tmp_path: pathlib.Path,
) -> None:
    store = Store()
    assert _tick(tmp_path, store, previous="BACKUP") == (0, ["notify_master.sh"], "MASTER")


def test_an_unreadable_hold_never_stops_the_only_running_instance(
    tmp_path: pathlib.Path, settled: None
) -> None:
    """Nobody leads, and Home Assistant runs here on a node that reads BACKUP."""
    store = Refusing(**{HOLD: OPERATORS})
    result = _tick(
        tmp_path, store, previous="BACKUP", reconcile_backup=True, inspect_container=_serving
    )
    assert result == (1, [], "BACKUP")


def test_a_second_live_instance_is_left_alone_and_the_log_says_so(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], settled: None
) -> None:
    """As under a hold that can be read. Nobody asks docker whether there is one."""

    def asked() -> dict[str, bool]:
        raise AssertionError("no docker call for a log line")

    store = Refusing(**{LEADER: PEER})
    result = _tick(
        tmp_path, store, previous="BACKUP", reconcile_backup=True, inspect_container=asked
    )
    assert result == (1, [], "BACKUP")
    assert "If Home Assistant is running here as well, it is not stopped" in capsys.readouterr().err


def test_a_node_that_holds_the_lease_but_lost_its_state_file_still_renews(
    tmp_path: pathlib.Path,
) -> None:
    store = Refusing(**{HOLD: OPERATORS, LEADER: NODE})
    assert _tick(tmp_path, store, previous="") == (1, [], "")
    assert store.calls[-1] == "renew"


# -- the promoter: an established leader ----------------------------------------


@pytest.mark.parametrize("holder", [NODE, None], ids=["held", "lapsed"])
def test_an_unreadable_hold_leaves_the_leader_leading(
    tmp_path: pathlib.Path, holder: str | None
) -> None:
    store = Refusing(**{HOLD: OPERATORS, **({LEADER: holder} if holder else {})})
    assert _tick(tmp_path, store) == (0, [], "MASTER")
    assert store.data[LEADER] == NODE


def _silent_leader(
    tmp_path: pathlib.Path, store: Store, hold_path: pathlib.Path | None = None
) -> tuple[int, list[str], str]:
    """Home Assistant is not answering, long after any grace."""
    state = tmp_path / "vrrp-state"
    ran: list[str] = []
    state.write_text("MASTER\n")
    os.utime(state, (0, 0))

    def notify(cmd: list[str]) -> int:
        ran.append(pathlib.Path(cmd[0]).name)
        state.write_text("BACKUP\n")
        return 0

    rc = cluster_promoter.run(
        store.connect(),
        namespace="prod",
        node_id=NODE,
        ttl=30,
        state_path=state,
        install_dir=tmp_path,
        force_path=tmp_path / "force-master",
        runner=notify,
        probe=lambda *_a: False,
        hold_path=hold_path,
    )
    return rc, ran, state.read_text().strip()


def test_an_unreadable_hold_does_not_demote_a_leader_that_is_restarting(
    tmp_path: pathlib.Path,
) -> None:
    """A planned restart under a hold is a leader whose Home Assistant is silent."""
    store = Refusing(**{HOLD: OPERATORS, LEADER: NODE})
    assert _silent_leader(tmp_path, store) == (0, [], "MASTER")
    assert store.data[LEADER] == NODE


def test_the_control_a_silent_leader_with_no_hold_is_demoted(tmp_path: pathlib.Path) -> None:
    store = Store(**{LEADER: NODE})
    assert _silent_leader(tmp_path, store) == (0, ["notify_backup.sh"], "BACKUP")
    assert LEADER not in store.data


def test_a_handover_waits_until_the_hold_can_be_read(tmp_path: pathlib.Path) -> None:
    """The peer may be held, and then nobody would lead."""
    request = tmp_path / "handover"
    request.write_text("disk swap\n")
    assert _tick(tmp_path, Refusing(**{LEADER: NODE}), handover_path=request) == (0, [], "MASTER")
    assert request.exists()

    store = Store(**{LEADER: NODE})
    assert _tick(tmp_path, store, handover_path=request)[1:] == (["notify_backup.sh"], "BACKUP")
    assert not request.exists()


# -- the promoter: force, and the local half -------------------------------------


def test_a_forced_tick_overrides_a_hold_it_cannot_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "force-master").touch()
    store = Refusing(**{HOLD: OPERATORS, LEADER: PEER})
    assert _tick(tmp_path, store, previous="BACKUP") == (0, ["notify_master.sh"], "MASTER")
    assert store.data[LEADER] == NODE
    err = capsys.readouterr().err
    assert "force-master is OVERRIDING a CLUSTER-WIDE maintenance hold" in err
    assert "could not be read" in err and "LOADING" in err


def test_a_forced_tick_with_nothing_to_override_says_nothing_of_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "force-master").touch()
    assert _tick(tmp_path, Store(), previous="BACKUP")[1] == ["notify_master.sh"]
    assert "OVERRIDING" not in capsys.readouterr().err


def test_a_refused_force_does_not_undo_a_hold_it_cannot_read(
    tmp_path: pathlib.Path, settled: None
) -> None:
    (tmp_path / "force-master").touch()
    record = json.dumps({"node_id": PEER, "ha_version": "2026.10.4"})
    store = Refusing(**{HOLD: OPERATORS, LEADER: PEER, VERSION: record})
    result = _tick(
        tmp_path,
        store,
        previous="BACKUP",
        local_ha_version=lambda: "2026.6.4",
        reconcile_backup=True,
        inspect_container=_serving,
    )
    assert result == (0, [], "BACKUP")


def test_a_local_hold_does_not_claim_the_peer_is_free_when_it_cannot_tell(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hold = tmp_path / "hold"
    hold.write_text("work\n")
    assert _tick(tmp_path, Refusing(**{LEADER: NODE}), hold_path=hold) == (0, [], "MASTER")
    out = capsys.readouterr().out
    assert "PEER IS NOT" not in out
    assert "could not be read" in out and "Renewed the lease" in out


# -- the integration, which takes the lease as well ------------------------------


class _AsyncStore:
    """Enough of redis-py for one leadership check."""

    def __init__(self, holder: str | None, hold: str | Exception | None) -> None:
        self.holder, self.hold = holder, hold

    async def get(self, _key: str) -> str | None:
        if isinstance(self.hold, Exception):
            raise self.hold
        return self.hold

    async def eval(self, script: str, _count: int, _key: str, node: str, *_a: str) -> int:
        if self.holder is None and script != cluster_promoter.RENEW_ONLY_SCRIPT:
            self.holder = node
        return int(self.holder == node)


async def _leads(hass, client: _AsyncStore | None) -> bool:
    backend = _backend(client)
    monitor = LeadershipMonitor(hass, backend, node_id=NODE, source="lease", config_dir=None)
    return await monitor._from_lease()


@pytest.mark.parametrize(
    ("holder", "hold", "leads", "after"),
    [
        (None, ConnectionError("LOADING"), False, None),
        (NODE, ConnectionError("LOADING"), True, NODE),
        (None, OPERATORS, False, None),
        (None, None, True, NODE),
    ],
    ids=["unreadable-free", "unreadable-leading", "held-free", "control-not-held"],
)
async def test_the_integration_takes_no_lease_through_a_hold_it_cannot_read(
    hass, holder, hold, leads, after
) -> None:
    client = _AsyncStore(holder, hold)
    assert await _leads(hass, client) is leads
    assert client.holder == after


async def test_a_backend_that_never_connected_takes_no_lease(hass) -> None:
    assert await _leads(hass, None) is False


# -- what the dashboard shows ----------------------------------------------------

UNREADABLE = ConnectionError("LOADING")


def _backend(client: _AsyncStore | None) -> RedisBackend:
    backend = RedisBackend.__new__(RedisBackend)
    backend._client, backend._namespace = client, "prod"
    return backend


async def _shown(hass, config: pathlib.Path, backend: RedisBackend) -> list[tuple[object, object]]:
    """(state, scope) of the switch, then of the sensor."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    switch = MaintenanceHoldSwitch(entry, str(config), backend, NODE)
    coordinator = BackendHealthCoordinator(hass, backend)
    sensor = MaintenanceHoldBinarySensor(coordinator, entry, str(config))
    shown: list[tuple[object, object]] = []
    for entity in (switch, sensor):
        assert entity.is_on is None, "nothing has been read yet"
        entity.hass, entity.entity_id = hass, f"x.{len(shown)}"
    await switch.async_update()
    with patch.object(sensor, "async_write_ha_state"):
        await sensor._async_refresh_hold()
    for entity in (switch, sensor):
        shown.append((entity.is_on, entity.extra_state_attributes["scope"]))
    return shown


@pytest.mark.parametrize(
    ("local", "hold", "switch", "sensor"),
    [
        (False, UNREADABLE, (None, "unknown"), (None, "unknown")),
        (True, UNREADABLE, (True, "unknown"), (True, "unknown")),
        (False, None, (False, "none"), (False, None)),
        (True, None, (True, "local"), (True, "local")),
        (False, OPERATORS, (True, "cluster"), (True, "cluster")),
    ],
    ids=["unreadable", "unreadable-held-here", "off", "local", "cluster"],
)
async def test_the_dashboard_never_shows_an_unreadable_hold_as_off(
    hass, tmp_path: pathlib.Path, local: bool, hold, switch, sensor
) -> None:
    if local:
        (tmp_path / ".cluster_sync_hold").write_text("work\n")
    assert await _shown(hass, tmp_path, _backend(_AsyncStore(None, hold))) == [switch, sensor]


async def test_the_switch_works_while_the_hold_is_unknown(
    hass, tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    """On still holds this node; off still clears this node's half, and neither ends
    up showing "off"."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    backend = _backend(None)
    switch = MaintenanceHoldSwitch(entry, str(tmp_path), backend, NODE)
    switch.hass, switch.entity_id = hass, "switch.hold"
    flag = tmp_path / ".cluster_sync_hold"

    with patch.object(backend, "read_promoters", return_value={}):
        await switch.async_turn_on()
    assert flag.exists() and switch.is_on is True
    assert "THIS NODE ONLY" in caplog.text

    await switch.async_turn_off()
    assert not flag.exists() and switch.is_on is None
    assert hass.states.get("switch.hold").state == "unknown"


# -- the lease on the way out ----------------------------------------------------


class _Hanging(_AsyncStore):
    async def get(self, _key: str) -> str | None:
        await asyncio.sleep(30)
        return None


@pytest.mark.parametrize(
    ("client", "blocked"),
    [
        (_AsyncStore(NODE, UNREADABLE), True),
        (_Hanging(NODE, None), True),
        (_AsyncStore(NODE, OPERATORS), True),
        (_AsyncStore(NODE, None), False),
    ],
    ids=["unreadable", "hangs", "held", "control-not-held"],
)
async def test_a_stop_keeps_the_lease_when_the_hold_cannot_be_read(
    hass, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, client, blocked: bool
) -> None:
    """Kept wrongly it lapses; handed over wrongly it can move the house."""
    monkeypatch.setattr(integration, "FINAL_FLUSH_TIMEOUT", 0.05)
    async with asyncio.timeout(5):
        answer = await integration._hold_blocks_release(
            hass, str(tmp_path), "shutdown", _backend(client)
        )
    assert answer is blocked


async def test_an_unreadable_hold_on_the_way_out_is_not_called_a_hold(
    hass, tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    backend = _backend(_AsyncStore(NODE, UNREADABLE))
    await integration._hold_blocks_release(hass, str(tmp_path), "shutdown", backend)
    assert "could not be read" in caplog.text
    assert "Maintenance hold is set" not in caplog.text


# -- the documented way out when the old leader is gone --------------------------


def test_a_held_leader_with_home_assistant_stopped_keeps_the_lease_until_its_hold_goes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Why the guide sends the operator to that node first while its host is up."""
    leader, standby = tmp_path / "leader", tmp_path / "standby"
    leader.mkdir()
    standby.mkdir()
    hold = leader / "hold"
    hold.write_text("work\n")
    store = Store(**{LEADER: NODE})

    # Held: it renews without asking Home Assistant, so the standby, cleared, does
    # nothing and says nothing.
    assert _silent_leader(leader, store, hold_path=hold) == (0, [], "MASTER")
    capsys.readouterr()
    peer = _tick(standby, store, previous="BACKUP", node_id=PEER)
    assert peer == (0, [], "BACKUP")
    said = capsys.readouterr()
    assert said.out == said.err == ""

    # Cleared: the first tick releases, and the standby takes over on its next one.
    hold.unlink()
    assert _silent_leader(leader, store, hold_path=hold) == (0, ["notify_backup.sh"], "BACKUP")
    assert "RELEASING the lease" in capsys.readouterr().err
    assert _tick(standby, store, previous="BACKUP", node_id=PEER)[1] == ["notify_master.sh"]


def test_the_guide_does_not_clear_the_standby_while_the_old_host_is_up() -> None:
    docs = pathlib.Path(__file__).parent.parent / "docs"
    guide = " ".join((docs / "GUIDE-infrastructure.md").read_text(encoding="utf-8").split())
    up = guide.split("**If the old leader's host is up", 1)[1].split("**If the old", 1)[0]
    off = guide.split("**If the old leader's host is off", 1)[1].split("[!CAUTION]", 1)[0]
    assert "`cluster-hold.sh off` on the standby" not in up
    assert off.index("promoter") < off.index("`cluster-hold.sh off` on the standby")
    source = " ".join(pathlib.Path(cluster_promoter.__file__).read_text(encoding="utf-8").split())
    for section, line in (
        (up, "RELEASING the lease"),
        (off, "REFUSING to promote"),
        (off, "NOT attempting to take the lease"),
    ):
        assert line in section and line in source
    assert "--adopt" in off and "lease held by" in off
    # On a node that already took the lease, `--adopt` backdates the state file and
    # so ends Home Assistant's boot grace: the next tick can stop it.
    assert off.index("`MASTER` means it already has") < off.index("--adopt")
    assert "Never run it on a node that has just taken over" in off


async def test_the_switches_are_read_before_they_are_shown(hass: HomeAssistant) -> None:
    """Shown first and read later, a healthy hold reads "unknown" after every restart."""
    added: dict[str, object] = {}
    entry = MagicMock(data={}, options={}, runtime_data={})

    def add(entities: list[object], update_before_add: bool = False) -> None:
        added.update(entities=entities, update_before_add=update_before_add)

    await switch.async_setup_entry(hass, entry, add)

    assert len(added["entities"]) == 2
    assert added["update_before_add"] is True


# -- `--show-hold` and `cluster-hold.sh` -----------------------------------------


@pytest.mark.parametrize("fault", ["error", "stall"])
def test_show_hold_says_it_could_not_read(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
) -> None:
    store = Refusing() if fault == "error" else Store()
    store.stall = "get-hold" if fault == "stall" else ""
    assert _one_shot(tmp_path, monkeypatch, store, "--show-hold") == 1
    said = capsys.readouterr()
    assert said.out == "" and "could NOT read the cluster-wide hold" in said.err


#: Replaces the socket in the promoter's own process. STORE_FAULT is
#: "<command> error|stall|refused".
FAKE_SOCKET = '''
import os, pathlib, socket

command, _, kind = os.environ["STORE_FAULT"].partition(" ")
held = pathlib.Path(os.environ["STORE_HOLD"])

class Socket:
    def sendall(self, raw):
        args = raw.decode().split("\\r\\n")[2::2]
        self.reply = b"+OK\\r\\n"
        if args[0] == command:
            self.reply = None if kind == "stall" else b"-LOADING loading\\r\\n"
        elif args[0] == "GET":
            text = held.read_bytes() if held.exists() else None
            self.reply = b"$-1\\r\\n" if text is None else b"$%d\\r\\n%s\\r\\n" % (len(text), text)
        elif args[0] == "SET":
            held.write_text(args[2])
        elif args[0] == "DEL":
            self.reply = b":%d\\r\\n" % held.exists()
            held.unlink(missing_ok=True)
    def recv(self, _size):
        if self.reply is None:
            raise TimeoutError("timed out")
        return self.reply
    def close(self):
        pass

def connect(*_a, **_kw):
    if kind == "refused":
        raise ConnectionRefusedError("refused")
    return Socket()

socket.create_connection = connect
'''


class Host:
    """One node: a generated bundle in a directory, and the shared store's hold."""

    def __init__(self, base: pathlib.Path) -> None:
        self.dir, self.config, self.store = base / "etc", base / "config", base / "store-hold"
        for d in (self.dir, self.config, base / "bin"):
            d.mkdir()
        self.local = self.config / ".cluster_sync_hold"
        cfg = {**_topology_cfg("cold"), "ha_config_path": str(self.config)}
        for name, body in build_bundle(cfg).items():
            if name.endswith((".sh", ".py")) and "/" not in name:
                (self.dir / name).write_text(body)
                (self.dir / name).chmod(0o755)
        (base / "bin" / "sitecustomize.py").write_text(FAKE_SOCKET)
        (base / "bin" / "python3").symlink_to(sys.executable)
        self.bin = base / "bin"

    def hold(self, *args: str, fault: str = "") -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "PYTHONPATH": str(self.bin),
            "PYTHONDONTWRITEBYTECODE": "1",
            "STORE_FAULT": fault,
            "STORE_HOLD": str(self.store),
        }
        script = str(self.dir / "cluster-hold.sh")
        return subprocess.run([script, *args], env=env, capture_output=True, text=True, timeout=60)


@pytest.fixture
def host(tmp_path: pathlib.Path) -> Host:
    return Host(tmp_path)


FAULTS = ["error", "stall", "refused"]


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("local", [False, True], ids=["local-off", "local-on"])
def test_status_says_when_the_cluster_wide_hold_could_not_be_read(
    host: Host, fault: str, local: bool
) -> None:
    if local:
        host.local.write_text("work\n")
    host.store.write_text(OPERATORS)

    ran = host.hold("status", fault=f"GET {fault}")

    assert "no cluster-wide hold" not in ran.stdout
    assert ran.stdout.splitlines()[-1].startswith("hold ??? (cluster) -> could NOT be read")
    assert ran.returncode == (1 if local else 3), "1 still means held, and here it is"
    assert "could not be read" in str(uhb.cluster_hold_problem(ran.returncode, ran.stdout))


@pytest.mark.parametrize(
    ("local", "cluster", "rc"), [(0, 0, 0), (1, 0, 1), (0, 1, 1), (1, 1, 1)]
)
def test_status_keeps_its_meanings_when_the_store_answers(
    host: Host, local: int, cluster: int, rc: int
) -> None:
    if local:
        host.local.write_text("work\n")
    if cluster:
        host.store.write_text(OPERATORS)

    ran = host.hold("status")

    assert ran.returncode == rc
    assert ("hold ON  (local)" in ran.stdout) is bool(local)
    assert ("hold ON  (cluster) -> set by the-peer: swapping the disk" in ran.stdout) is bool(
        cluster
    )
    assert ("no cluster-wide hold" in ran.stdout) is not bool(cluster)
    assert (uhb.cluster_hold_problem(ran.returncode, ran.stdout) is None) is bool(cluster)


@pytest.mark.parametrize("fault", FAULTS)
def test_an_off_that_fails_never_sends_the_operator_to_the_peer(host: Host, fault: str) -> None:
    """Clearing the peer next is the order that makes a standby take over."""
    host.local.write_text("work\n")
    host.store.write_text(OPERATORS)

    ran = host.hold("off", fault=f"DEL {fault}")

    assert ran.returncode == 1
    assert "Clear it there too" not in ran.stderr
    said = " ".join(ran.stderr.split())
    assert "off again on THIS node" in said
    assert "Leave the peer alone" in said


@pytest.mark.parametrize("fault", FAULTS)
def test_an_on_that_fails_does_not_say_the_hold_can_never_arrive(host: Host, fault: str) -> None:
    """After a stall the store may still apply the write."""
    ran = host.hold("on", "work", fault=f"SET {fault}")

    assert ran.returncode == 1 and host.local.exists()
    said = " ".join(ran.stderr.split())
    assert "Failover is still live on every node" not in said
    assert "The peer is NOT held" not in said
    assert "Treat the peer as NOT held" in said
    assert "may still arrive" in said


def test_the_control_on_and_off_reach_the_store(host: Host) -> None:
    assert host.hold("on", "work").returncode == 0
    assert host.store.read_text() == "work\norigin: node-a\n" and host.local.exists()
    assert host.hold("off").returncode == 0
    assert not host.store.exists() and not host.local.exists()
