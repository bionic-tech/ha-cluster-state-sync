"""A reply that arrives after its call timed out must never answer the next call.

The client used to keep the connection after a timeout. When the store recovered,
its late reply was read as the answer to whatever was asked next, and everything
after that was one behind. A leader that held the lease read "nothing" for its
renewal and stopped Home Assistant (reproduced on v0.6.3, 2026-12-27).

Everything here runs the REAL `ValkeyClient` over a socket-shaped store, so the
bytes, the parser and the ordering are the real ones. No socket is opened.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import pathlib

import pytest

from custom_components.cluster_state_sync.crypto import derive_fileset_key
from custom_components.cluster_state_sync.lease import (
    FORCE_SCRIPT,
    LEASE_SCRIPT,
    RELEASE_SCRIPT,
    RENEW_ONLY_SCRIPT,
)
from custom_components.cluster_state_sync.scripts import cluster_promoter, fileset_pull
from custom_components.cluster_state_sync.scripts.resp import (
    RespError,
    ServerReplyError,
    ValkeyClient,
)
from tests.test_cluster_promoter import NAMESPACE, NODE, _runner
from tests.test_fileset_pull import NS, SECRET, _published

PEER = "the-peer"
LEADER = cluster_promoter._leader_key(NAMESPACE)
HOLD = cluster_promoter._hold_key(NAMESPACE)
VERSION = cluster_promoter._leader_version_key(NAMESPACE)

SCRIPTS = {
    cluster_promoter.HEARTBEAT_SCRIPT: "heartbeat",
    LEASE_SCRIPT: "lease",
    RENEW_ONLY_SCRIPT: "renew",
    RELEASE_SCRIPT: "release",
    FORCE_SCRIPT: "force",
}


class Store:
    """The data, shared by every connection; `calls` is what reached the server."""

    def __init__(self, **data: str) -> None:
        self.data = dict(data)
        self.calls: list[str] = []
        self.connections = 0
        self.stall = ""

    def connect(self, **_kw: object) -> ValkeyClient:
        self.connections += 1
        return ValkeyClient(StoreSocket(self))

    def answer(self, args: list[str]) -> tuple[str, bytes]:
        command = args[0]
        if command == "TIME":
            return "time", b"*2\r\n$1\r\n1\r\n$1\r\n0\r\n"
        if command in ("GET", "SET", "DEL"):
            key = args[1]
            name = f"{command.lower()}-{ {LEADER: 'leader', HOLD: 'hold'}.get(key, 'version') }"
            if command == "GET":
                value = self.data.get(key)
                return name, b"$-1\r\n" if value is None else b"$%d\r\n%s\r\n" % (
                    len(value),
                    value.encode(),
                )
            if command == "SET":
                self.data[key] = args[2]
                return name, b"+OK\r\n"
            return name, b":%d\r\n" % (self.data.pop(key, None) is not None)
        script, key, node = SCRIPTS[args[1]], args[3], args[4]
        if script == "heartbeat":
            return script, b"+OK\r\n"
        held = self.data.get(key)
        yes = script == "force" or held == node or (script == "lease" and held is None)
        if yes and script == "release":
            del self.data[key]
        elif yes:
            self.data[key] = node
        return script, b":%d\r\n" % yes


class StoreSocket:
    """One connection. The stalled call's reply is late, not lost."""

    def __init__(self, store: Store) -> None:
        self.store, self.replies, self.late = store, [], False

    def sendall(self, raw: bytes) -> None:
        parts = raw.decode().split("\r\n")
        # Bulk strings, so a script's own newlines stay inside one part.
        name, reply = self.store.answer(parts[2::2])
        self.store.calls.append(name)
        self.replies.append(reply)
        if name == self.store.stall:
            self.store.stall, self.late = "", True

    def recv(self, _size: int) -> bytes:
        if self.late:
            self.late = False
            raise TimeoutError("timed out")
        return self.replies.pop(0)

    def close(self) -> None: ...


def _tick(
    tmp_path: pathlib.Path,
    store: Store,
    *,
    previous: str = "MASTER",
    node_id: str = NODE,
    **kwargs: object,
) -> tuple[int, list[str], str]:
    """One `run()` on a new connection: (rc, scripts run, recorded state)."""
    state = tmp_path / "vrrp-state"
    state.write_text(f"{previous}\n")
    ran: list[list[str]] = []
    rc = cluster_promoter.run(
        store.connect(),
        namespace=NAMESPACE,
        node_id=node_id,
        ttl=30,
        state_path=state,
        install_dir=tmp_path,
        force_path=tmp_path / "force-master",
        runner=_runner(ran, state),
        probe=lambda *_a: True,
        **kwargs,  # type: ignore[arg-type]
    )
    return rc, [pathlib.Path(c[0]).name for c in ran], state.read_text().strip()


# -- the leader ----------------------------------------------------------------


@pytest.mark.parametrize("stall", ["time", "heartbeat", "get-hold", "lease"])
def test_a_leader_whose_store_stalls_and_recovers_stays_the_leader(
    tmp_path: pathlib.Path, stall: str
) -> None:
    store = Store(**{LEADER: NODE})
    store.stall = stall

    assert _tick(tmp_path, store) == (1, [], "MASTER"), "failed, and decided nothing"
    assert store.stall == "", "the stall must have happened"
    assert store.calls[-1] == stall, "nothing more is asked on that connection"

    assert _tick(tmp_path, store) == (0, [], "MASTER"), "and the next tick renews"
    assert store.calls[-1] == "lease"


def test_the_control_a_leader_that_lost_the_lease_is_demoted(tmp_path: pathlib.Path) -> None:
    assert _tick(tmp_path, Store(**{LEADER: PEER})) == (0, ["notify_backup.sh"], "BACKUP")


@pytest.mark.parametrize("stall", ["time", "heartbeat", "get-hold", "renew"])
def test_a_held_leader_does_not_misread_its_renewal(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], stall: str
) -> None:
    store = Store(**{LEADER: NODE})
    store.stall = stall
    hold = tmp_path / "hold"
    hold.write_text("work\n")

    assert _tick(tmp_path, store, hold_path=hold) == (1, [], "MASTER")
    assert "Not holding the lease" not in capsys.readouterr().out


@pytest.mark.parametrize("stall", ["time", "heartbeat", "get-hold", "release"])
def test_a_handover_whose_release_is_unconfirmed_is_not_a_demotion(
    tmp_path: pathlib.Path, stall: str
) -> None:
    """The request stays, so the next tick finishes it."""
    store = Store(**{LEADER: NODE})
    store.stall = stall
    request = tmp_path / "handover"
    request.write_text("disk swap\n")

    assert _tick(tmp_path, store, handover_path=request) == (1, [], "MASTER")
    assert request.exists()

    assert _tick(tmp_path, store, handover_path=request)[1:] == (["notify_backup.sh"], "BACKUP")
    assert LEADER not in store.data and not request.exists()


# -- the standby ---------------------------------------------------------------


@pytest.mark.parametrize("stall", ["time", "heartbeat", "get-hold", "get-version", "get-leader"])
def test_a_refused_standby_does_not_mistake_the_version_record_for_a_leader(
    tmp_path: pathlib.Path, stall: str
) -> None:
    """Nobody leads and Home Assistant runs here. One reply behind, the holder read
    returned the version record, "a peer leads", and the only live instance was
    stopped."""
    store = Store(**{VERSION: json.dumps({"node_id": PEER, "ha_version": "2026.10.4"})})
    store.stall = stall

    result = _tick(
        tmp_path,
        store,
        previous="",
        local_ha_version=lambda: "2026.6.4",
        reconcile_backup=True,
        inspect_container=lambda: {"Restarting": False, "Running": True},
    )

    assert store.stall == ""
    assert result == (1, [], "")


@pytest.mark.parametrize("stall", ["time", "heartbeat", "get-hold", "lease"])
def test_a_standby_does_not_promote_on_a_misread_reply(tmp_path: pathlib.Path, stall: str) -> None:
    store = Store(**{LEADER: PEER})
    store.stall = stall

    assert _tick(tmp_path, store, previous="BACKUP") == (1, [], "BACKUP")


# -- the one-shot commands -----------------------------------------------------


def _one_shot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, store: Store, *mode: str
) -> int:
    monkeypatch.setattr(ValkeyClient, "connect", staticmethod(store.connect))
    argv = ["--redis", "store:6379", "--node-id", NODE, "--namespace", NAMESPACE]
    argv += ["--state-file", str(tmp_path / "vrrp-state"), "--install-dir", str(tmp_path)]
    return cluster_promoter.main([*argv, "--force-file", str(tmp_path / "force-master"), *mode])


@pytest.mark.parametrize(
    ("stall", "mode"),
    [
        ("get-leader", ["--adopt"]),
        ("set-hold", ["--set-hold", "work"]),
        ("del-hold", ["--clear-hold"]),
    ],
)
def test_a_one_shot_command_reports_a_stall_as_a_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stall: str, mode: list[str]
) -> None:
    store = Store(**{LEADER: NODE})
    store.stall = stall

    assert _one_shot(tmp_path, monkeypatch, store, *mode) == 1
    assert not (tmp_path / "vrrp-state").exists(), "adopt records nothing it did not read"


# -- the forced claim ----------------------------------------------------------


@pytest.mark.parametrize("stall", ["time", "heartbeat", "get-hold"])
def test_the_forced_claim_goes_out_on_a_fresh_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stall: str
) -> None:
    store = Store(**{LEADER: PEER})
    store.stall = stall
    state = tmp_path / "vrrp-state"
    (tmp_path / "force-master").touch()
    leader_at_promotion: list[str] = []

    def notify(cmd: list[str]) -> int:
        leader_at_promotion.append(store.data[LEADER])
        state.write_text("MASTER\n")
        return 0

    monkeypatch.setattr(cluster_promoter, "_run_notify_script", notify)

    assert _one_shot(tmp_path, monkeypatch, store) == 0
    assert leader_at_promotion == [NODE]
    assert store.connections == 2
    assert store.calls[-2:] == [stall, "force"]


# -- the client ----------------------------------------------------------------


class _Wire:
    def __init__(self, *replies: bytes | Exception, send: Exception | None = None) -> None:
        self.replies, self.send, self.sent = list(replies), send, 0

    def sendall(self, _raw: bytes) -> None:
        self.sent += 1
        if self.send is not None:
            raise self.send

    def recv(self, _size: int) -> bytes:
        reply = self.replies.pop(0) if self.replies else b""
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.mark.parametrize(
    ("wire", "call"),
    [
        (_Wire(send=BrokenPipeError("gone")), lambda c: c.get("k")),
        (_Wire(TimeoutError("timed out"), b"$1\r\nx\r\n"), lambda c: c.get("k")),
        (_Wire(b"$5\r\nab", TimeoutError("timed out")), lambda c: c.get("k")),
        (_Wire(b""), lambda c: c.get("k")),
        (_Wire(b"?what\r\n"), lambda c: c.get("k")),
        (_Wire(b"$x\r\n"), lambda c: c.get("k")),
        (_Wire(b"$2\r\nabcd"), lambda c: c.get("k")),
        (_Wire(b"*2\r\n-ERR no\r\n$1\r\nx\r\n"), lambda c: c.eval("s", ["k"], [])),
        (_Wire(b":1\r\n"), lambda c: c.get("k")),
        (_Wire(b"+OK\r\n"), lambda c: c.mget(["k"])),
        (_Wire(b"*1\r\n$1\r\nx\r\n"), lambda c: c.mget(["k", "l"])),
        (_Wire(b"+OK\r\n"), lambda c: c.time()),
        (_Wire(b"$2\r\nOK\r\n"), lambda c: c.delete("k")),
        (_Wire(b":1\r\n"), lambda c: c.set("k", "v")),
    ],
    ids=[
        "send-failed",
        "timed-out",
        "timed-out-part-way",
        "closed",
        "unknown-type",
        "bad-length",
        "no-terminator",
        "error-inside-an-array",
        "get-got-a-number",
        "mget-got-a-string",
        "mget-got-too-few",
        "time-got-a-string",
        "del-got-a-string",
        "set-got-a-number",
    ],
)
def test_a_connection_that_may_be_out_of_step_is_never_used_again(
    wire: _Wire, call: Callable[[ValkeyClient], object]
) -> None:
    client = ValkeyClient(wire)
    with pytest.raises(RespError) as first:
        call(client)
    assert not isinstance(first.value, ServerReplyError)
    sent = wire.sent

    wire.send, wire.replies = None, [b":1\r\n"]
    with pytest.raises(RespError, match="not using this connection again") as later:
        client.eval("s", ["k"], [])
    assert str(first.value) in str(later.value), "the operator needs the first reason"
    assert wire.sent == sent, "and nothing was sent"


def test_an_error_reply_leaves_the_connection_usable() -> None:
    client = ValkeyClient(_Wire(b"-NOPERM no TIME for you\r\n", b":1\r\n"))
    with pytest.raises(ServerReplyError, match="NOPERM"):
        client.time()
    assert client.eval("s", ["k"], []) == 1


# -- the pull, which shares the client -----------------------------------------


def _bulk(text: str) -> bytes:
    return b"$%d\r\n%s\r\n" % (len(text), text.encode())


@pytest.mark.parametrize("late", ["manifest", "blobs"])
def test_a_pull_that_stalls_stages_nothing_and_does_not_cry_corruption(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    late: str,
) -> None:
    """`verify_failed` would make the swap refuse the last good copy."""
    published = _published({".storage/auth": b"new"}).values
    manifest = _bulk(next(v for k, v in published.items() if k.endswith(":manifest")))
    blobs = b"*1\r\n" + _bulk(next(v for k, v in published.items() if ":blob:" in k))
    stalled = TimeoutError("timed out")
    wire = _Wire(stalled, manifest) if late == "manifest" else _Wire(manifest, stalled, blobs)
    wire.close = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(ValkeyClient, "connect", staticmethod(lambda **_kw: ValkeyClient(wire)))
    staged, key = tmp_path / "staged", tmp_path / "key"
    (staged / "storage").mkdir(parents=True)
    (staged / "storage" / "good").write_text("last good copy")
    key.write_text(derive_fileset_key(SECRET).hex())

    argv = ["--redis", "store:6379", "--namespace", NS, "--key-file", str(key)]
    assert fileset_pull.main([*argv, "--staged", str(staged)]) == 1

    assert "timed out" in capsys.readouterr().err
    assert (staged / "storage" / "good").read_text() == "last good copy"
    assert not (staged / "verify_failed").exists()
