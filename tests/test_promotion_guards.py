"""The two guards a standby must pass before it TAKES the lease (2026-11-16).

Both exist because of one week in November 2026. The leader was upgraded to
Home Assistant 2026.10.4 while the cold standby's image stayed on 2026.6.4, so
a failover would have started an older core against a newer `.storage` -- and
nothing anywhere would have said so until it had happened. And the standby's
hold flag lives on a removable disk: unplug the disk and "no hold file" reads
exactly like "not held".

    version guard   the leader publishes its Home Assistant version; the
                    standby reads its own from the stopped container's image
                    label; anything but an exact match -- EITHER UNKNOWN
                    INCLUDED -- is no lease attempt and no container start.
    presence guard  the installer writes a marker beside the hold flag; a
                    promoter that cannot see the marker cannot tell whether it
                    is held, and refuses.

A plain `force-master` bypasses NEITHER; each can be skipped only by its own
name written inside that file. Force is the operator saying "the peer is gone",
which is a statement about the peer; these are statements about THIS node.

🚨 Every refusal here is paired with `test_the_control_*`, which uses the same
harness and DOES promote. A refusal test on its own passes for every reason a
promotion fails to happen -- including a harness that could never promote.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import json
import os
import pathlib
import subprocess
import threading
import time

import pytest

from custom_components.cluster_state_sync.const import leader_version_key
from custom_components.cluster_state_sync.hold import PRESENCE_FILENAME
from custom_components.cluster_state_sync.lease import FORCE_SCRIPT, LEASE_SCRIPT
from custom_components.cluster_state_sync.scripts import cluster_promoter
from tests.test_cluster_promoter import NAMESPACE, NODE, FakeClient, _runner

NEW = "2026.10.4"
OLD = "2026.6.4"


def _publish(client: FakeClient, version: str, by: str = "the-leader") -> None:
    client.store[cluster_promoter._leader_version_key(NAMESPACE)] = json.dumps(
        {"node_id": by, "ha_version": version, "at": "2026-11-16T18:30:00+00:00"}
    )


def _tick(
    tmp_path: pathlib.Path,
    client: FakeClient,
    *,
    previous: str | None = "BACKUP",
    local: str | None = NEW,
    marker: bool = True,
    hold: bool = False,
    force: bool = False,
    guarded: bool = True,
    holder: str | None = None,
    running: bool | None = None,
    running_version: str | None = "the image's",
    during_guards: Callable[[], None] = lambda: None,
) -> tuple[int, list[str]]:
    """One promoter tick on a standby, returning (rc, notify scripts run).

    `holder` is who the store says holds the lease. `running` turns on the
    cold-standby reconcile, with a container in that state. What runs is what the
    image says, as with `docker start`; compose can make `running_version` differ.
    """
    state = tmp_path / "vrrp-state"
    if previous is not None:
        state.write_text(f"{previous}\n")
        if previous == "BACKUP":
            # Long since settled: a fresh one is a demotion still in progress.
            os.utime(state, (0, 0))
    if holder is not None:
        client.store[cluster_promoter._leader_key(NAMESPACE)] = holder
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    if marker:
        (config / PRESENCE_FILENAME).write_text("installed\n")
    if hold:
        (config / ".cluster_sync_hold").write_text("maintenance\n")
    force_path = tmp_path / "force-master"
    if force:
        force_path.touch()
    recorded: list[list[str]] = []

    def local_version() -> str | None:
        during_guards()
        return local

    rc = cluster_promoter.run(
        client,
        namespace=NAMESPACE,
        node_id=NODE,
        ttl=30,
        state_path=state,
        install_dir=tmp_path,
        force_path=force_path,
        runner=_runner(recorded, state),
        hold_path=config / ".cluster_sync_hold",
        presence_path=(config / PRESENCE_FILENAME) if guarded else None,
        local_ha_version=local_version if guarded else None,
        running_ha_version=lambda: local if running_version == "the image's" else running_version,
        reconcile_backup=running is not None,
        inspect_container=(
            None if running is None else lambda: {"Restarting": False, "Running": running}
        ),
    )
    return rc, [c[0].rsplit("/", 1)[-1] for c in recorded]


def _lease_scripts(client: FakeClient) -> list[str]:
    return [script for script, _keys, _args in client.calls]


# -- the control ---------------------------------------------------------------


def test_the_control_a_matching_standby_with_its_marker_promotes(
    tmp_path: pathlib.Path,
) -> None:
    """Without this, every refusal below could be a harness that cannot promote."""
    client = FakeClient(holds=True)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, local=NEW)

    assert rc == 0
    assert scripts == ["notify_master.sh"]
    assert _lease_scripts(client) == [LEASE_SCRIPT]


# -- the version guard ---------------------------------------------------------


@pytest.mark.parametrize(
    ("leader", "standby"),
    [(NEW, OLD), (OLD, NEW)],
    ids=["leader-newer", "standby-newer"],
)
def test_a_version_mismatch_takes_no_lease_and_starts_nothing(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], leader: str, standby: str
) -> None:
    """Both directions. An older core on a newer `.storage` is the incident; a
    newer core on an older one MIGRATES it, and the old leader can then never
    read its own config again."""
    client = FakeClient(holds=True)  # the lease is there for the taking
    _publish(client, leader)

    rc, scripts = _tick(tmp_path, client, local=standby)

    assert rc == 0
    assert scripts == [], "a refused standby must run no notify script"
    assert _lease_scripts(client) == [], "and must not touch the lease at all"
    err = capsys.readouterr().err
    assert err.count("REFUSING to promote") == 1, "one line per tick"
    assert f"version on record is {leader}, published by the-leader" in err
    assert f"this node's container image is {standby}" in err


@pytest.mark.parametrize(
    "payload",
    [None, "", "not json", "[]", '{"node_id": "x"}', '{"ha_version": ""}', '{"ha_version": 7}'],
    ids=["absent", "empty", "garbage", "wrong-shape", "no-field", "blank", "not-a-string"],
)
def test_an_unknown_leader_version_refuses(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], payload: str | None
) -> None:
    """Decided 2026-11-16: unknown means refuse. A leader that has never run a
    release which publishes its version has not been shown to match."""
    client = FakeClient(holds=True)
    if payload is not None:
        client.store[cluster_promoter._leader_version_key(NAMESPACE)] = payload

    rc, scripts = _tick(tmp_path, client, local=NEW)

    assert rc == 0
    assert scripts == []
    assert _lease_scripts(client) == []
    err = capsys.readouterr().err
    said = "no Home Assistant version is on record" in err
    assert said is (not payload), "only an ABSENT answer is 'none on record'"
    assert ("is not a version" in err) is bool(payload)


def test_a_store_that_cannot_answer_for_the_leader_version_refuses(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read that raises is an unknown, not a match -- and not "none on
    record", which sends the operator to the wrong machine."""

    class Deaf(FakeClient):
        def get(self, key: str) -> str | None:
            if key == cluster_promoter._leader_version_key(NAMESPACE):
                raise OSError("connection reset")
            return super().get(key)

    client = Deaf(holds=True)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, local=NEW)

    assert scripts == []
    assert _lease_scripts(client) == []
    assert rc == 0
    err = capsys.readouterr().err
    assert "the Home Assistant version on record could not be read from the store" in err
    assert "no Home Assistant version is on record" not in err


@pytest.mark.parametrize("local", [None, ""], ids=["unreadable", "blank"])
def test_an_unknown_local_version_refuses(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], local: str | None
) -> None:
    client = FakeClient(holds=True)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, local=local)

    assert rc == 0
    assert scripts == []
    assert _lease_scripts(client) == []
    assert "this node's container image version could not be read" in capsys.readouterr().err


# -- the presence guard --------------------------------------------------------


def test_a_missing_marker_refuses_even_though_no_hold_file_is_visible(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """THE case: the disk carrying the hold flag is unplugged. Versions match,
    no hold is visible -- and without the marker that reads as "go"."""
    client = FakeClient(holds=True)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, local=NEW, marker=False, hold=False)

    assert rc == 0
    assert scripts == []
    assert _lease_scripts(client) == []
    err = capsys.readouterr().err
    assert err.count("REFUSING to promote") == 1
    assert "cannot tell whether it is held" in err
    assert PRESENCE_FILENAME in err


def test_the_refusal_names_every_guard_that_fired(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fixing one and discovering the other a tick later is two trips."""
    client = FakeClient(holds=True)
    _publish(client, NEW)

    _tick(tmp_path, client, local=OLD, marker=False)

    err = capsys.readouterr().err
    assert err.count("REFUSING to promote") == 1
    assert "cannot tell whether it is held" in err
    assert f"this node's container image is {OLD}" in err


# -- force-master bypasses neither --------------------------------------------


@pytest.mark.parametrize(
    ("local", "marker"),
    [(OLD, True), (NEW, False), (None, True)],
    ids=["version-mismatch", "marker-missing", "version-unknown"],
)
def test_force_master_bypasses_neither_guard(
    tmp_path: pathlib.Path, local: str | None, marker: bool
) -> None:
    client = FakeClient(holds=True)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, local=local, marker=marker, force=True)

    assert rc == 0
    assert scripts == []
    assert FORCE_SCRIPT not in _lease_scripts(client)
    assert _lease_scripts(client) == []
    assert not (tmp_path / "force-master.used").exists(), "the force was not consumed"


def test_the_control_force_master_still_works_when_both_guards_pass(
    tmp_path: pathlib.Path,
) -> None:
    client = FakeClient(holds=False)  # only force can promote this one
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, local=NEW, force=True)

    assert rc == 0
    assert scripts == ["notify_master.sh"]
    assert _lease_scripts(client) == [FORCE_SCRIPT]


# -- what the guards must NOT do ----------------------------------------------


def test_an_established_leader_is_never_judged_by_the_guards(
    tmp_path: pathlib.Path,
) -> None:
    """The guards gate a TAKE. A leader mid-upgrade has, for a moment, a
    container image that differs from the version it last published; judging a
    RENEWAL by that would demote the leader for upgrading."""
    client = FakeClient(holds=True)
    _publish(client, OLD)

    rc, scripts = _tick(tmp_path, client, previous="MASTER", local=NEW, marker=False)

    assert rc == 0
    assert scripts == [], "no transition"
    assert _lease_scripts(client) == [LEASE_SCRIPT], "renewed as usual"


def test_a_node_that_already_holds_the_lease_is_not_taking_it(
    tmp_path: pathlib.Path,
) -> None:
    """Reboot under `unless-stopped`: the state file is gone from tmpfs, Home
    Assistant is already serving and its own integration holds the lease.
    Nothing is being started, so there is nothing for the guards to prevent --
    and refusing would leave a serving leader that can never read MASTER."""
    client = FakeClient(holds=True)
    client.store[cluster_promoter._leader_key(NAMESPACE)] = NODE

    rc, scripts = _tick(tmp_path, client, previous=None, local=NEW, marker=True)

    assert rc == 0
    assert scripts == ["notify_master.sh"]


def test_a_refusal_with_no_recorded_state_stops_nothing(
    tmp_path: pathlib.Path,
) -> None:
    """`decide()` turns "no lease, unknown previous" into a demotion, and
    notify_backup.sh stops the container. Refusing to promote must not become
    stopping a Home Assistant this tick never looked at."""
    client = FakeClient(holds=True)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, previous=None, local=OLD)

    assert rc == 0
    assert scripts == []
    assert _lease_scripts(client) == []


def test_a_held_node_reports_the_hold_not_the_guards(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hold already refuses the take. Two refusal lines for one tick would
    send the operator after the wrong one."""
    client = FakeClient(holds=False)
    _publish(client, NEW)

    _tick(tmp_path, client, local=OLD, hold=True)

    assert "REFUSING to promote" not in capsys.readouterr().err


def test_guards_that_were_never_configured_do_not_refuse(tmp_path: pathlib.Path) -> None:
    """Bare metal and Core have no container to read a label from. `run()`
    without the two arguments behaves exactly as it did."""
    client = FakeClient(holds=True)

    rc, scripts = _tick(tmp_path, client, marker=False, guarded=False)

    assert rc == 0
    assert scripts == ["notify_master.sh"]


# -- a refusal, by who holds the lease (independent review, 2026-12-27) --------

PEER = "the-peer"


@pytest.mark.parametrize("previous", ["BACKUP", None], ids=["backup", "state-file-missing"])
@pytest.mark.parametrize("force", [False, True], ids=["unforced", "forced"])
def test_a_refusal_when_nobody_leads_never_stops_the_running_instance(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    previous: str | None,
    force: bool,
) -> None:
    """The only live Home Assistant, reading BACKUP after a reboot, with the
    lease free. Refusing to PROMOTE it must not become stopping it: nothing
    else is serving, and only a leader publishes the version it is waiting for."""
    client = FakeClient(holds=True)

    rc, scripts = _tick(tmp_path, client, previous=previous, local=NEW, running=True, force=force)

    assert (rc, scripts) == (0, [])
    assert _lease_scripts(client) == []
    err = capsys.readouterr().err
    assert err.count("REFUSING to promote") == 1
    assert "Nobody holds the lease" in err


@pytest.mark.parametrize("previous", ["BACKUP", None], ids=["backup", "state-file-missing"])
def test_a_refusal_while_a_peer_leads_still_stops_a_second_live_instance(
    tmp_path: pathlib.Path, previous: str | None
) -> None:
    client = FakeClient(holds=False)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, previous=previous, local=OLD, holder=PEER, running=True)

    assert (rc, scripts) == (0, ["notify_backup.sh"])
    assert _lease_scripts(client) == [], "and it still never tried the lease"


def test_the_control_a_stopped_standby_that_is_refused_is_left_alone(
    tmp_path: pathlib.Path,
) -> None:
    client = FakeClient(holds=False)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, local=OLD, holder=PEER, running=False)

    assert (rc, scripts) == (0, [])


def test_an_unreadable_holder_fails_the_tick_and_stops_nothing(tmp_path: pathlib.Path) -> None:
    class Deaf(FakeClient):
        def get(self, key: str) -> str | None:
            if key == cluster_promoter._leader_key(NAMESPACE):
                raise cluster_promoter.ValkeyError("timed out")
            return super().get(key)

    client = Deaf(holds=True)
    _publish(client, NEW)

    rc, scripts = _tick(tmp_path, client, local=OLD, running=True)

    assert (rc, scripts) == (1, [])
    assert _lease_scripts(client) == []


def test_a_refused_force_does_not_undo_a_hold(tmp_path: pathlib.Path) -> None:
    """A hold means "never demote here". A force file lifts it so that this node
    can PROMOTE; when the promotion is refused, what is left is the hold."""
    client = FakeClient(holds=False)
    _publish(client, NEW)

    rc, scripts = _tick(
        tmp_path, client, local=OLD, holder=PEER, running=True, hold=True, force=True
    )

    assert (rc, scripts) == (0, [])


def test_a_standby_with_a_leader_is_told_who_leads_and_offered_no_takeover(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Printed every ten seconds on a standby with nothing wrong at the peer: a
    ready-made takeover command there is an invitation to make two leaders."""
    client = FakeClient(holds=False)
    _publish(client, NEW)

    _tick(tmp_path, client, local=OLD, holder=PEER)

    err = capsys.readouterr().err
    assert f"{PEER} holds the lease" in err
    assert "printf" not in err and "force-master" not in err


def test_a_refused_force_shows_the_command_and_says_it_is_still_armed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient(holds=False)
    _publish(client, NEW)

    _tick(tmp_path, client, local=OLD, holder=PEER, force=True)

    err = capsys.readouterr().err
    assert f"{PEER} holds the lease" in err
    assert "printf '%s\\n' skip-version-guard | sudo tee" in err
    assert "still in place" in err and "even from a healthy leader" in err
    assert f"sudo rm {tmp_path / 'force-master'}" in err


def test_an_unforced_refusal_does_not_claim_a_force_file_is_armed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient(holds=False)
    _publish(client, NEW)

    _tick(tmp_path, client, local=OLD)

    assert "still in place" not in capsys.readouterr().err


# -- the refusal says what is true of THIS case --------------------------------
#
# One text used to serve all of them, and on the node that led last and is still
# serving it said "the leader runs X" beside "nobody holds the lease", and asked
# the operator to confirm that a dead peer was dead.

PEER_DEAD = "confirmed the peer is dead"
NOT_ELSEWHERE = "confirmed Home Assistant is not also running on another node"


def _refusal(capsys: pytest.CaptureFixture[str]) -> str:
    err = capsys.readouterr().err
    assert err.count("REFUSING to promote") == 1
    assert "the leader runs" not in err, "nothing read says what the leader RUNS"
    return err


def _own_command(err: str) -> bool:
    return SKIP_VERSION in err and "sudo tee" in err


@pytest.mark.parametrize(
    ("recorded", "local", "advice"),
    [
        (NEW, OLD, f"Update this node to {NEW}."),
        (OLD, NEW, f"Update {PEER} to {NEW}."),
        (NEW, "2026.12.0b1", "Bring both nodes to the newer of the two versions."),
    ],
    ids=["this-node-older", "this-node-newer", "order-unknown"],
)
def test_a_mismatch_with_a_peer_that_leads(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    recorded: str,
    local: str,
    advice: str,
) -> None:
    """The way out is always forward. Updating the standby first is what the guide
    tells people to do, and this line used to answer it with "go back"."""
    client = FakeClient(holds=False)
    _publish(client, recorded, by=PEER)

    _tick(tmp_path, client, local=local, holder=PEER, force=True)

    err = _refusal(capsys)
    assert (
        f"on record is {recorded}, published by {PEER}, "
        f"and this node's container image is {local}" in err
    )
    assert f"{PEER} holds the lease" in err
    assert advice in err
    assert PEER_DEAD in err


@pytest.mark.parametrize("publisher", [NODE, "a-third-node", None])
def test_a_leader_that_has_not_published_yet_is_not_given_anothers_version(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], publisher: str | None
) -> None:
    """A peer that was just promoted publishes once its Home Assistant is up, and
    never on an older release of the integration. A record that names nobody may be
    the holder's own, so it must not be called somebody else's."""
    client = FakeClient(holds=False)
    _publish(client, NEW, by=publisher)  # type: ignore[arg-type]

    _tick(tmp_path, client, local=OLD, holder=PEER)

    err = _refusal(capsys)
    assert (f"That version is not {PEER}'s own" in err) is (publisher is not None)
    assert (f"Whether that version is {PEER}'s own is not known" in err) is (publisher is None)
    assert "within about a minute" not in err, "an older release never publishes"
    assert "if its release of this integration does that" in err
    assert "Update " not in err


@pytest.mark.parametrize("publisher", [PEER, None])
@pytest.mark.parametrize(("recorded", "local"), [(NEW, OLD), (OLD, NEW), (OLD, None)])
def test_a_live_node_is_never_told_to_start_the_peer_or_go_back(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    publisher: str | None,
    recorded: str,
    local: str | None,
) -> None:
    """Home Assistant started by hand here after the peer died. A peer that came
    back could promote beside it or instead of it, and an older version here would
    open files the newer one has migrated."""
    client = FakeClient(holds=True)
    _publish(client, recorded, by=publisher)  # type: ignore[arg-type]

    rc, scripts = _tick(tmp_path, client, local=local, running=True)

    assert (rc, scripts) == (0, [])
    err = _refusal(capsys)
    assert "Leave it running." in err
    assert f"Do not start {publisher or 'the node that led last'}: two could end up live" in err
    assert "Do not move this node to an older version" in err
    assert "again" not in err and "Update this node" not in err
    assert f"bring this node to {recorded}" not in err
    assert PEER_DEAD in err and _own_command(err)


@pytest.mark.parametrize(
    ("recorded", "local", "advice"),
    [
        (NEW, OLD, f"Start {PEER} again if you can. Or update this node to {NEW}."),
        (OLD, NEW, f"Taking over would open its files with {NEW}, and {OLD} may not open them"),
        (NEW, None, f"Start {PEER} again if you can. Only if"),
        (NEW, "2026.12.0b1", "Do not move this node to an older version."),
    ],
    ids=["older", "newer", "image-unreadable", "order-unknown"],
)
def test_a_stopped_node_is_told_what_is_safe_for_its_version(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    recorded: str,
    local: str | None,
    advice: str,
) -> None:
    client = FakeClient(holds=True)
    _publish(client, recorded, by=PEER)

    _tick(tmp_path, client, local=local, running=False)

    err = _refusal(capsys)
    assert advice in err
    assert ("update this node to" in err) is (local == OLD), "only ever forward"
    assert PEER_DEAD in err and _own_command(err)


@pytest.mark.parametrize("publisher", [PEER, None])
def test_when_docker_does_not_answer_the_advice_starts_with_checking(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], publisher: str | None
) -> None:
    client = FakeClient(holds=True)
    _publish(client, NEW, by=publisher)  # type: ignore[arg-type]

    _tick(tmp_path, client, local=OLD)

    peer = publisher or "the node that led last"
    err = _refusal(capsys)
    assert "Whether Home Assistant is running on this node is not known. Check that first." in err
    assert f"If it is running, leave it running, do not start {peer}" in err
    assert f"If not, start {peer} again." in err
    assert ("published by a node it does not name" in err) is (publisher is None)
    assert PEER_DEAD in err


ENDS_BY_ITSELF = "this refusal then ends by itself"


@pytest.mark.parametrize(
    ("recorded", "local", "running", "running_version", "marker", "says"),
    [
        (OLD, NEW, True, NEW, True, f"corrects it within about a minute, and {ENDS_BY_ITSELF}"),
        (OLD, NEW, True, NEW, False, "corrects it within about a minute."),
        (OLD, None, True, NEW, True, "corrects it within about a minute."),
        (OLD, None, True, None, True, None),
        (OLD, NEW, True, None, True, f"on a version newer than {OLD}, and not otherwise"),
        (OLD, NEW, None, None, True, f"on a version newer than {OLD}, and not otherwise"),
        (
            NEW,
            OLD,
            True,
            OLD,
            True,
            f"Nothing corrects it to an older version. Update this node to {NEW}.",
        ),
        (NEW, None, True, NEW, True, f"already runs {NEW}, so there is nothing to update"),
        (OLD, NEW, False, None, True, "Nothing corrects it while Home Assistant is stopped here"),
        (NEW, OLD, False, None, True, f"Prefer updating this node to {NEW}"),
        (OLD, NEW, True, OLD, True, f"Compose would now start {NEW} instead"),
        (OLD, NEW, True, "2026.8.1", True, "Put the compose image back to 2026.8.1 first."),
    ],
    ids=[
        "newer-runs",
        "newer-runs-but-the-disk-marker-is-missing",
        "newer-runs-but-the-new-image-is-unreadable",
        "nothing-readable",
        "running-version-unreadable",
        "docker-did-not-answer",
        "downgraded",
        "same-version-runs-but-the-image-is-unreadable",
        "stopped-newer",
        "stopped-older",
        "compose-tag-moved-on-running-equals-the-record",
        "compose-tag-moved-on-running-is-newer-too",
    ],
)
def test_nobody_leads_and_the_record_is_this_nodes_own(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    recorded: str,
    local: str | None,
    running: bool | None,
    running_version: str | None,
    marker: bool,
    says: str | None,
) -> None:
    """The node that led last, changed with the lease free. "Wait, it ends by
    itself" is true in exactly one of these, and an operator told to wait in any
    other one waits for ever."""
    client = FakeClient(holds=True)
    _publish(client, recorded, by=NODE)

    rc, scripts = _tick(
        tmp_path,
        client,
        local=local,
        running=running,
        running_version=running_version,
        marker=marker,
    )

    assert (rc, scripts) == (0, [])
    err = _refusal(capsys)
    assert "Nobody holds the lease" in err
    assert "That record is this node's own" in err
    if says is None:
        assert "correct" not in err
    else:
        assert says in err
    if recorded == running_version:
        assert "Update this node" not in err, "it already runs that version"
    assert (ENDS_BY_ITSELF in err) is (says is not None and ENDS_BY_ITSELF in says)
    assert PEER_DEAD not in err
    assert NOT_ELSEWHERE in err and _own_command(err)


def test_a_live_node_whose_compose_image_moved_is_told_before_it_takes_over(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A takeover runs `up -d`, which would restart the live node on the other
    image, here an older one than its files."""
    client = FakeClient(holds=True)
    _publish(client, "2026.8.1", by=PEER)

    _tick(tmp_path, client, local=OLD, running=True, running_version=NEW)

    err = _refusal(capsys)
    assert f"running on this node, version {NEW}. Compose would now start {OLD} instead" in err
    assert f"Put the compose image back to {NEW} first." in err


@pytest.mark.parametrize("publisher", [PEER, NODE])
@pytest.mark.parametrize(
    ("running", "says"),
    [
        (True, f"Home Assistant is running on this node, version {OLD}."),
        (False, "Home Assistant is not running on this node."),
        (None, "Whether Home Assistant is running on this node is not known."),
    ],
)
def test_it_says_whether_home_assistant_runs_here_only_after_looking(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    publisher: str,
    running: bool | None,
    says: str,
) -> None:
    client = FakeClient(holds=True)
    _publish(client, NEW, by=publisher)

    _tick(tmp_path, client, local=OLD, running=running)

    assert says in _refusal(capsys)


def test_a_missing_disk_marker_on_the_node_that_led_last_names_no_dead_peer(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The versions match, so nothing is said about them; who published still
    decides what the operator has to check."""
    client = FakeClient(holds=True)
    _publish(client, NEW, by=NODE)

    _tick(tmp_path, client, marker=False, running=True)

    err = _refusal(capsys)
    assert NOT_ELSEWHERE in err and PEER_DEAD not in err
    assert "on record" not in err and "That record" not in err


@pytest.mark.parametrize(
    ("this", "that", "newer"),
    [
        ("2026.10.0", "2026.9.4", True),
        ("2026.9.4", "2026.10.0", False),
        ("2026.12.0b1", "2026.11.0", None),
        ("2026.12", "2026.11.0", None),
        (None, "2026.11.0", None),
    ],
)
def test_versions_are_ordered_as_numbers_or_not_at_all(
    this: str | None, that: str, newer: bool | None
) -> None:
    assert cluster_promoter._is_newer(this, that) is newer


# -- force-master changing under a running tick --------------------------------


@pytest.mark.parametrize("hold", [True, False], ids=["held", "not-held"])
def test_removing_force_master_mid_tick_takes_no_action(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], hold: bool
) -> None:
    """The guards ask docker, which takes seconds. A force file that got this
    tick past the hold and is gone by then must not leave an ORDINARY take."""
    client = FakeClient(holds=True)
    _publish(client, NEW)

    rc, scripts = _tick(
        tmp_path,
        client,
        hold=hold,
        force=True,
        during_guards=(tmp_path / "force-master").unlink,
    )

    assert (rc, scripts) == (0, [])
    assert _lease_scripts(client) == []
    assert "taking no action this tick" in capsys.readouterr().err


def test_withdrawing_a_skip_mid_tick_withdraws_it(tmp_path: pathlib.Path) -> None:
    client = FakeClient(holds=True)
    _publish(client, NEW)
    _force_with(tmp_path, SKIP_VERSION)

    rc, scripts = _tick(
        tmp_path,
        client,
        local=OLD,
        during_guards=lambda: (tmp_path / "force-master").write_text(""),
    )

    assert (rc, scripts) == (0, [])
    assert _lease_scripts(client) == []


def test_a_force_file_that_appears_mid_tick_waits_for_the_next(
    tmp_path: pathlib.Path,
) -> None:
    client = FakeClient(holds=False)
    _publish(client, NEW)

    _, scripts = _tick(tmp_path, client, during_guards=(tmp_path / "force-master").touch)

    assert scripts == []
    assert _lease_scripts(client) == [LEASE_SCRIPT], "an ordinary tick; force waits for the next"


# -- the wire contract ---------------------------------------------------------


def test_the_promoter_and_the_integration_agree_on_the_leader_version_key() -> None:
    """Same deliberate duplication as the hold key (ADR-005), same drift risk:
    disagree, and the leader publishes to one key while every standby reads
    another and refuses forever."""
    for namespace in ("prod", "test", "a-b_c"):
        assert cluster_promoter._leader_version_key(namespace) == leader_version_key(namespace)


def test_the_install_guide_names_the_label_the_promoter_reads() -> None:
    from custom_components.cluster_state_sync import bundle

    assert bundle.IMAGE_VERSION_LABEL == cluster_promoter.IMAGE_VERSION_LABEL


def test_the_install_guide_does_not_promise_an_unconditional_takeover() -> None:
    """The operator reads this during an outage. It must say what is refused,
    and that a refused force can still fire later."""
    from custom_components.cluster_state_sync.bundle import build_bundle
    from tests.test_bundle import FS

    guide = build_bundle(FS)["INSTALL.md"]
    section = guide[guide.index("### `force-master`") :]
    assert "MASTER unconditionally" not in section
    assert "A refused `force-master` stays armed" in section
    assert '{{ index .Config.Labels "io.hass.version" }}' in section


def test_the_troubleshooting_entry_quotes_what_the_promoter_really_says() -> None:
    """An operator searches that page for the line in front of them."""
    root = pathlib.Path(__file__).parent.parent
    page = (root / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    entry = page.split("## A node says `REFUSING to promote`", 1)[1].split("\n## ", 1)[0]
    source = pathlib.Path(cluster_promoter.__file__).read_text(encoding="utf-8")

    for phrase in (
        "the Home Assistant version on record is ",
        "That record is this node's own",
        "corrects it within about a minute",
        "Compose would now start ",
        "no Home Assistant version is on record",
        "the Home Assistant version on record could not be read",
        "this node's container image version could not be read",
        "the installer's marker ",
        "is not visible",
    ):
        assert phrase in entry, phrase
        assert phrase in source, phrase


def test_every_page_that_lifts_a_hold_says_the_leader_goes_first() -> None:
    """`off` clears the cluster-wide hold as well as that node's own, so clearing the
    standby first can promote it beside a leader that is held and still serving."""
    docs = pathlib.Path(__file__).parent.parent / "docs"
    guide = (docs / "GUIDE-infrastructure.md").read_text(encoding="utf-8")
    order = guide.split("#### Clearing the hold: the leader first", 1)[1].split("\n### ", 1)[0]
    steps = ["hold ON  (local)", "On the node that was leading", "Confirm it leads", "Only then"]
    assert [order.index(s) for s in steps] == sorted(order.index(s) for s in steps)
    assert "Clear the hold on both" not in guide
    link = "GUIDE-infrastructure.md#clearing-the-hold-the-leader-first"
    for page in ("TROUBLESHOOTING.md", "RUNBOOK-installation.md", "GUIDE-dashboard.md"):
        assert link in (docs / page).read_text(encoding="utf-8"), page


def test_the_guide_gives_a_version_check_for_each_way_of_starting() -> None:
    """With compose the existing container says what ran last time."""
    docs = pathlib.Path(__file__).parent.parent / "docs"
    guide = (docs / "GUIDE-infrastructure.md").read_text(encoding="utf-8")
    block = guide.split("Compare the two versions yourself", 1)[1].split("```")[1]
    commands = [line for line in block.splitlines() if line.startswith("docker")]
    label = "--format '{{ index .Config.Labels \"io.hass.version\" }}'"
    assert commands == [
        f"docker inspect {label} <ha-container>",
        "docker compose config --images <service>",
        f"docker image inspect {label} <image>",
    ]


# -- reading the image label ---------------------------------------------------


def _fake_docker(monkeypatch: pytest.MonkeyPatch, *, rc: int = 0, out: str = "") -> list[list[str]]:
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

    monkeypatch.setattr(cluster_promoter.subprocess, "run", fake_run)
    return seen


def test_the_label_reader_returns_the_image_version(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake_docker(monkeypatch, out="2026.6.4\n")

    assert cluster_promoter._image_version_reader("home-assistant-2")() == OLD
    assert seen[0][:2] == ["docker", "inspect"]
    assert seen[0][-1] == "home-assistant-2"
    assert "io.hass.version" in " ".join(seen[0])


@pytest.mark.parametrize(
    ("rc", "out"),
    [(1, ""), (0, ""), (0, "\n"), (0, "<no value>\n")],
    ids=["docker-failed", "empty", "blank-line", "no-such-label"],
)
def test_the_label_reader_answers_unknown_rather_than_guessing(
    monkeypatch: pytest.MonkeyPatch, rc: int, out: str
) -> None:
    """`<no value>` is what docker prints for a missing label, with exit 0. It
    is not a version, and two nodes both reading it are not a match."""
    _fake_docker(monkeypatch, rc=rc, out=out)

    assert cluster_promoter._image_version_reader("homeassistant")() is None


def test_the_label_reader_survives_having_no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(cmd, **kwargs):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(cluster_promoter.subprocess, "run", boom)

    assert cluster_promoter._image_version_reader("homeassistant")() is None


# -- compose mode: the image `up -d` would start, not the container that exists --

#: Stands in for docker. Answers `compose ... config` and `image inspect` from
#: files beside it, and records every call with the variable the env file sets.
DOCKER_STUB = """#!/bin/bash
here=$(dirname "$0")
echo "TAG=${TAG:-} $*" >> "$here/calls"
case "$1" in
  compose) cat "$here/config"; echo SENTINEL-STDERR >&2; exit "$(cat "$here/config.rc")" ;;
  image) image="${@: -1}"; test -f "$here/images/$image" || exit 1; cat "$here/images/$image" ;;
  inspect) echo CONTAINER-LABEL ;;
esac
"""


class _Compose:
    def __init__(self, root: pathlib.Path) -> None:
        self.bin = root / "bin"
        (self.bin / "images").mkdir(parents=True)
        (self.bin / "docker").write_text(DOCKER_STUB)
        (self.bin / "docker").chmod(0o755)
        self.env_file = root / "estate.env"
        self.env_file.write_text("TAG=from-env-file\necho noise on stdout\n")
        self.config({"image": "ha:new"})
        self.image("ha:new", f"{NEW}\n")

    def config(self, service: object, *, rc: int = 0) -> None:
        # Another service's image must never be the answer.
        services = {"db": {"image": "db:1", "environment": {"P": "SENTINEL"}}, "ha": service}
        self.raw(json.dumps({"name": "estate", "services": services}), rc=rc)

    def raw(self, text: str, *, rc: int = 0) -> None:
        (self.bin / "config").write_text(text)
        (self.bin / "config.rc").write_text(str(rc))

    def image(self, name: str, label: str) -> None:
        (self.bin / "images" / name).write_text(label)

    def calls(self) -> list[str]:
        return (self.bin / "calls").read_text().splitlines()

    def read(self, **over: str) -> str | None:
        kwargs = {"service": "ha", "file": "/srv/c.yml", "env_file": str(self.env_file)} | over
        return cluster_promoter._compose_image_version_reader(**kwargs)()


@pytest.fixture
def compose(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _Compose:
    made = _Compose(tmp_path)
    monkeypatch.setenv("PATH", f"{made.bin}:{os.environ['PATH']}")
    return made


def test_compose_reads_the_label_of_the_image_it_would_start(compose: _Compose) -> None:
    """The existing container was made from the old image; `up -d` recreates it
    from whatever the project file names NOW. The label that matters is that
    image's -- the container's own is a stale answer that looks right."""
    assert compose.read() == NEW
    assert compose.calls() == [
        "TAG=from-env-file compose -f /srv/c.yml config --format json ha",
        "TAG= image inspect --format " + '{{ index .Config.Labels "io.hass.version" }} ha:new',
    ]


@pytest.mark.parametrize(
    "service",
    [
        {"image": "ha:not-pulled-here"},
        {"build": {"context": "."}},
        {"image": ""},
        {"image": 7},
        None,
        {"image": "ha:new", "pull_policy": "always"},
        {"image": "ha:new", "pull_policy": "daily"},
        {"image": "ha:new", "pull_policy": "build"},
    ],
    ids=[
        "not-local", "build-only", "blank", "not-a-string", "no-such-service",
        "pull-always", "pull-daily", "always-built",
    ],
)  # fmt: skip
def test_an_image_compose_cannot_be_shown_to_start_is_unknown(
    compose: _Compose, service: object
) -> None:
    """A policy that pulls or builds at start means the image inspected here
    is not necessarily the one that will run."""
    compose.config(service)
    assert compose.read() is None


@pytest.mark.parametrize("policy", ["missing", "if_not_present", "never"])
def test_a_pull_policy_that_keeps_a_local_image_is_fine(compose: _Compose, policy: str) -> None:
    compose.config({"image": "ha:new", "pull_policy": policy})
    assert compose.read() == NEW


@pytest.mark.parametrize("label", ["", "\n", "<no value>\n"])
def test_a_compose_image_without_the_label_is_unknown(compose: _Compose, label: str) -> None:
    compose.image("ha:new", label)
    assert compose.read() is None


@pytest.mark.parametrize(
    ("raw", "rc"),
    [("SENTINEL not json", 0), ('["SENTINEL"]', 0), ('{"services": "SENTINEL"}', 0), ("", 1)],
    ids=["garbage", "a-list", "wrong-shape", "compose-failed"],
)
def test_a_project_that_cannot_be_read_is_unknown_and_never_printed(
    compose: _Compose, capfd: pytest.CaptureFixture[str], raw: str, rc: int
) -> None:
    """The rendered project holds every secret of every service in it. `capfd`,
    not `capsys`: what a child process prints counts too."""
    compose.raw(raw, rc=rc)
    assert compose.read() is None
    captured = capfd.readouterr()
    assert "SENTINEL" not in captured.out + captured.err


def test_a_project_that_reads_well_is_never_printed_either(
    compose: _Compose, capfd: pytest.CaptureFixture[str]
) -> None:
    assert compose.read() == NEW
    captured = capfd.readouterr()
    assert captured.out + captured.err == ""


def test_a_missing_env_file_is_unknown(compose: _Compose) -> None:
    """The start command sources it under `set -e`, so it would fail too."""
    assert compose.read(env_file="/nonexistent/env") is None


def test_the_two_docker_calls_share_one_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The unit is killed at 150 s and a promotion may use 120 of them. Two
    calls with a full allowance each would double what a slow docker can cost."""
    clock = [100.0]
    limits: list[float] = []

    def fake_run(cmd, *, timeout, **_kwargs):
        limits.append(timeout)
        clock[0] += 7.0
        out = '{"services": {"ha": {"image": "ha:new"}}}' if "compose" in cmd else NEW
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(cluster_promoter.subprocess, "run", fake_run)
    monkeypatch.setattr(cluster_promoter.time, "monotonic", lambda: clock[0])

    assert cluster_promoter._compose_image_version_reader(service="ha")() == NEW
    assert limits == [10.0, 3.0]


def test_a_compose_call_that_uses_all_the_time_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hang(cmd, *, timeout, **_kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(cluster_promoter.subprocess, "run", hang)
    assert cluster_promoter._compose_image_version_reader(service="ha")() is None


COMPOSE_CFG = {
    "ha_start_mode": "compose",
    "ha_container": "homeassistant",
    "compose_file": "/srv/estate.yml",
    "compose_service": "ha",
    "compose_profile": "automation",
}


@pytest.mark.parametrize(
    "drop", [None, "compose_file", "compose_service", "compose_profile", "compose_env_file"]
)
def test_the_guard_asks_about_the_very_project_the_promotion_starts(
    compose: _Compose, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, drop: str | None
) -> None:
    """Runs the generated start command and the generated wrapper's flags
    through the real `main()`, and compares what docker was asked. A guard that
    renders another file, profile or environment vouches for another image."""
    from custom_components.cluster_state_sync.bundle import build_bundle
    from tests.test_bundle import FS

    cfg = {**FS, **COMPOSE_CFG, "compose_env_file": str(compose.env_file)}
    if drop:
        del cfg[drop]
    service = cfg.get("compose_service", "homeassistant")
    services = {service: {"image": "ha:new"}}
    compose.raw(json.dumps({"services": services}))
    bundle = build_bundle(cfg)

    start = [ln for ln in bundle["notify_master.sh"].splitlines() if " up -d " in ln]
    subprocess.run(["bash", "-c", start[0]], check=True, capture_output=True)
    started = compose.calls()[0]
    (compose.bin / "calls").unlink()

    script = bundle["cluster-promoter.sh"]
    extra = [
        word
        for flag in ("--compose-service", "--compose-file", "--compose-profile")
        + ("--compose-env-file",)
        if f" {flag} " in script
        for word in (flag, _shell_words(script, flag))
    ]
    client = FakeClient(holds=True)
    _publish(client, NEW)
    rc, ran = _main(tmp_path, monkeypatch, lambda **_kw: client, local=OLD, extra=extra)

    assert (rc, ran) == (0, ["notify_master.sh"]), "the container's own label is not consulted"
    prefix = started.removesuffix(f" up -d --no-deps {service}")
    assert prefix != started
    assert compose.calls()[0] == f"{prefix} config --format json {service}"


def test_docker_mode_still_reads_the_container(compose: _Compose) -> None:
    """`docker start` starts that container, whatever the project file says."""
    from custom_components.cluster_state_sync.bundle import build_bundle
    from tests.test_bundle import FS

    script = build_bundle({**FS, **COMPOSE_CFG, "ha_start_mode": "docker"})["cluster-promoter.sh"]

    assert "--compose-" not in script


# -- the leader's half: publishing its version --------------------------------


class _AsyncStore:
    """The async client seam of `RedisBackend`, backed by a plain dict."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.kwargs: dict[str, dict] = {}

    async def set(self, key: str, value: str, **kwargs) -> None:
        self.store[key] = value
        self.kwargs[key] = kwargs

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


class _AsyncExploding(_AsyncStore):
    async def set(self, key: str, value: str, **kwargs) -> None:
        raise ConnectionError("valkey is unreachable")


def _redis_backend(client: object):
    from custom_components.cluster_state_sync.backend import RedisBackend

    be = RedisBackend(namespace=NAMESPACE, host="valkey.invalid", port=6379)
    be._client = client  # noqa: SLF001 -- injecting at the client seam
    return be


class _SyncView:
    """The promoter's synchronous view of the same dict."""

    def __init__(self, store: dict[str, str]) -> None:
        self._store = store

    def get(self, key: str) -> str | None:
        return self._store.get(key)


async def test_what_the_leader_publishes_is_what_the_promoter_reads() -> None:
    """The whole wire contract in one assertion: key AND payload shape. Each
    half tested against its own fake would agree with itself forever."""
    client = _AsyncStore()
    be = _redis_backend(client)

    assert await be.publish_leader_version("tiger1", NEW) is True

    read = cluster_promoter._read_leader_version(_SyncView(client.store), NAMESPACE)
    assert (read.version, read.publisher, read.unknown) == (NEW, "tiger1", "")


async def test_the_published_version_never_expires() -> None:
    """It is needed at the moment the leader is dead. A key that lapsed with
    the leader would turn every real failover into "unknown, refusing"."""
    client = _AsyncStore()
    be = _redis_backend(client)

    await be.publish_leader_version("tiger1", NEW)

    kwargs = client.kwargs[leader_version_key(NAMESPACE)]
    assert not kwargs.get("ex") and not kwargs.get("px"), kwargs


async def test_publishing_never_raises_on_a_dead_store() -> None:
    assert await _redis_backend(_AsyncExploding()).publish_leader_version("n", NEW) is False
    assert await _redis_backend(None).publish_leader_version("n", NEW) is False


async def test_the_node_holding_the_lease_publishes_its_running_version(hass) -> None:
    from homeassistant.const import __version__ as running

    from custom_components.cluster_state_sync.coordinator import ClusterViewCoordinator
    from tests.fakes import FakeBackend

    backend = FakeBackend()
    backend.connected = True
    backend.lease_holder = "tiger1"

    await ClusterViewCoordinator(hass, backend, "tiger1")._async_update_data()

    assert backend.leader_versions == [("tiger1", running)]


async def test_a_node_that_does_not_hold_the_lease_publishes_nothing(hass) -> None:
    """THE must-reject for the publisher. A follower -- or a warm standby on a
    different release -- that published would overwrite the leader's answer
    with its own, and the guard would then compare a standby against itself.

    With nobody leading it may fill a gap, and only a gap: the last leader's
    version is what the replicated `.storage` was written by."""
    from custom_components.cluster_state_sync.coordinator import ClusterViewCoordinator
    from tests.fakes import FakeBackend

    for holder in ("tiger1", None):
        backend = FakeBackend()
        backend.connected = True
        backend.lease_holder = holder
        backend.leader_versions = [("tiger1", OLD)]

        await ClusterViewCoordinator(hass, backend, "tiger2")._async_update_data()

        assert backend.leader_versions == [("tiger1", OLD)], holder


async def test_with_no_leader_and_no_version_the_running_node_fills_the_gap(hass) -> None:
    """A first install, or a store that was wiped: only a leader publishes, and
    the version guard will not let anyone become one until somebody has."""
    from homeassistant.const import __version__ as running

    from custom_components.cluster_state_sync.coordinator import ClusterViewCoordinator
    from tests.fakes import FakeBackend

    backend = FakeBackend()
    backend.connected = True

    await ClusterViewCoordinator(hass, backend, "tiger1")._async_update_data()

    assert backend.leader_versions == [("tiger1", running)]


@pytest.mark.parametrize(
    ("recorded", "running", "replaces"),
    [
        ("2026.10.4", "2026.12.0", True),
        ("2026.10.9", "2026.10.10", True),
        ("2026.12.0b1", "2026.12.0", True),
        ("2026.12.0", "2026.12.0", False),
        ("2026.12.0", "2026.12.0b1", False),
        ("2026.12.0", "2026.10.4", False),
        ("custom-build", "2026.12.0", False),
        ("2026.12.0", "custom-build", False),
    ],
)
def test_only_a_newer_version_replaces_a_nodes_own_record(
    recorded: str, running: str, replaces: bool
) -> None:
    """ "Cannot be compared" is not "newer"."""
    from custom_components.cluster_state_sync.backend import may_replace_version

    raw = json.dumps({"node_id": "tiger1", "ha_version": recorded})
    assert may_replace_version(raw, "tiger1", running) is replaces
    assert may_replace_version(raw, "tiger2", running) is False


async def test_the_poll_repairs_this_nodes_own_stale_version_when_nobody_leads(hass) -> None:
    from homeassistant.const import __version__ as running

    from custom_components.cluster_state_sync.coordinator import ClusterViewCoordinator
    from tests.fakes import FakeBackend

    backend = FakeBackend()
    backend.connected = True
    backend.leader_versions = [("tiger1", OLD)]

    await ClusterViewCoordinator(hass, backend, "tiger1")._async_update_data()

    assert backend.leader_versions == [("tiger1", OLD), ("tiger1", running)]


async def test_a_node_that_sees_a_peer_leading_does_not_even_try_to_bootstrap(hass) -> None:
    """The store would refuse it, so only the call itself shows the mistake: a
    follower asking on every poll, relying on one check instead of two."""
    from custom_components.cluster_state_sync.coordinator import ClusterViewCoordinator
    from tests.fakes import FakeBackend

    class Spy(FakeBackend):
        asked = 0

        async def bootstrap_leader_version(self, node_id: str, ha_version: str) -> bool:
            Spy.asked += 1
            return await super().bootstrap_leader_version(node_id, ha_version)

    backend = Spy()
    backend.connected = True
    for holder, asked in (("tiger1", 0), (None, 1)):
        backend.lease_holder = holder
        await ClusterViewCoordinator(hass, backend, "tiger2")._async_update_data()
        assert Spy.asked == asked, holder


@pytest.mark.parametrize("fails_at", ["get", "eval"], ids=["the-read", "the-write"])
async def test_a_failed_bootstrap_does_not_fail_the_poll(hass, fails_at: str) -> None:
    from custom_components.cluster_state_sync.coordinator import ClusterViewCoordinator

    class Dead:
        """The store goes away at one point of the bootstrap or the other."""

        def __getattr__(self, name: str) -> Callable[..., object]:
            async def fail(*args: object, **_kwargs: object) -> object:
                if leader_version_key(NAMESPACE) in args:
                    attempted.append(name)
                if name == "get" and fails_at == "eval":
                    return None
                raise ConnectionError("valkey is unreachable")

            return fail

        def scan_iter(self, **_kwargs: object) -> object:
            raise ConnectionError("valkey is unreachable")

    attempted: list[str] = []
    view = await ClusterViewCoordinator(hass, _redis_backend(Dead()), "tiger1")._async_update_data()

    assert view.leader is None
    assert fails_at in attempted, "the bootstrap was tried, and its failure swallowed"


async def test_the_bootstrap_is_false_without_a_store() -> None:
    assert await _redis_backend(None).bootstrap_leader_version("n", NEW) is False


# -- the host bundle: wiring the flag and writing the marker ------------------


def _shell_words(script: str, flag: str) -> str:
    """The argument that follows `flag` on its own continuation line."""
    import shlex

    lines = [ln for ln in script.splitlines() if ln.strip().startswith(flag + " ")]
    assert len(lines) == 1, f"expected exactly one `{flag}` line, found {len(lines)}"
    return shlex.split(lines[0].rstrip("\\").strip())[1]


@pytest.mark.parametrize(
    "config_path", ["/mnt/docker_data/homeassistant", "/mnt/docker_data/homeassistant/config/"]
)
def test_the_wrapper_points_the_promoter_at_the_marker_beside_the_hold_flag(
    config_path: str,
) -> None:
    """BESIDE is the property. A marker on a different filesystem from the hold
    flag says nothing about whether the hold flag can be seen."""
    from custom_components.cluster_state_sync.bundle import build_bundle
    from custom_components.cluster_state_sync.const import CONF_HA_CONFIG_PATH
    from tests.test_bundle import FS

    script = build_bundle({**FS, CONF_HA_CONFIG_PATH: config_path})["cluster-promoter.sh"]

    marker = pathlib.PurePosixPath(_shell_words(script, "--presence-file"))
    hold = pathlib.PurePosixPath(_shell_words(script, "--hold-file"))
    assert marker.name == PRESENCE_FILENAME
    assert marker.parent == hold.parent == pathlib.PurePosixPath(config_path.rstrip("/"))


def test_the_installer_writes_the_marker_after_proving_the_config_directory() -> None:
    """After the `.storage` check, so it is never written into a directory that
    is not Home Assistant's; before the timers start, so the first tick of the
    new promoter finds it. Matched on an EXECUTED line -- a comment that
    mentions the marker is not the installer writing it."""
    from custom_components.cluster_state_sync.bundle import build_bundle
    from custom_components.cluster_state_sync.const import CONF_HA_CONFIG_PATH
    from tests.test_bundle import FS

    bundle = build_bundle({**FS, CONF_HA_CONFIG_PATH: "/mnt/docker_data/homeassistant"})
    marker = _shell_words(bundle["cluster-promoter.sh"], "--presence-file")
    lines = bundle["install.sh"].splitlines()

    writes = [i for i, ln in enumerate(lines) if ln.startswith("run ") and marker in ln]
    assert len(writes) == 1, [lines[i] for i in writes]
    proved = next(i for i, ln in enumerate(lines) if ln.startswith('ok "config directory holds'))
    started = next(i for i, ln in enumerate(lines) if ln.startswith("run systemctl enable --now"))
    assert proved < writes[0] < started


def test_no_known_host_config_path_means_no_marker_and_no_flag() -> None:
    """With `ha_config_path` unset the host path of `/config` is unknown, and
    so is the hold flag's. A flag pointing at `/config/...` on a host that has
    no `/config` would refuse every failover, and no installer run could
    clear it -- so neither half is emitted. Both or neither."""
    from custom_components.cluster_state_sync.bundle import build_bundle
    from tests.test_bundle import FS

    bundle = build_bundle(FS)

    assert "--presence-file" not in bundle["cluster-promoter.sh"]
    assert PRESENCE_FILENAME not in bundle["install.sh"]


def test_the_marker_is_never_replicated() -> None:
    """The fileset puller writes into the config path whether or not the disk
    is mounted. A marker that could arrive that way would appear on the bare
    mountpoint of an unplugged disk -- the exact state it exists to expose."""
    from custom_components.cluster_state_sync.const import DEFAULT_FILESET_EXCLUSIONS

    assert PRESENCE_FILENAME in DEFAULT_FILESET_EXCLUSIONS


# -- the named override: each guard is skipped by its own name ----------------

SKIP_VERSION = "skip-version-guard"
SKIP_PRESENCE = "skip-presence-guard"


def _force_with(tmp_path: pathlib.Path, *lines: str) -> pathlib.Path:
    path = tmp_path / "force-master"
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


@pytest.mark.parametrize(
    ("local", "marker", "skip"),
    [(OLD, True, SKIP_VERSION), (None, True, SKIP_VERSION), (NEW, False, SKIP_PRESENCE)],
    ids=["version-mismatch", "version-unknown", "marker-missing"],
)
def test_a_named_skip_promotes_past_its_own_guard_and_is_logged(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    local: str | None,
    marker: bool,
    skip: str,
) -> None:
    client = FakeClient(holds=False)
    _publish(client, NEW)
    _force_with(tmp_path, skip)

    rc, scripts = _tick(tmp_path, client, local=local, marker=marker)

    assert rc == 0
    assert scripts == ["notify_master.sh"]
    assert _lease_scripts(client) == [FORCE_SCRIPT]
    err = capsys.readouterr().err
    assert "REFUSING" not in err
    assert f"SKIPPING a promotion guard ({skip})" in err
    used = (tmp_path / "force-master.used").read_text()
    assert NODE in used
    assert skip in used


@pytest.mark.parametrize(
    ("local", "marker", "skip"),
    [(OLD, True, SKIP_PRESENCE), (NEW, False, SKIP_VERSION)],
    ids=["presence-skip-vs-version", "version-skip-vs-presence"],
)
def test_a_skip_never_covers_the_other_guard(
    tmp_path: pathlib.Path, local: str, marker: bool, skip: str
) -> None:
    client = FakeClient(holds=True)
    _publish(client, NEW)
    _force_with(tmp_path, skip)

    rc, scripts = _tick(tmp_path, client, local=local, marker=marker)

    assert rc == 0
    assert scripts == []
    assert _lease_scripts(client) == []
    assert not (tmp_path / "force-master.used").exists()


def test_both_guards_need_both_names(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient(holds=False)
    _publish(client, NEW)

    _force_with(tmp_path, SKIP_VERSION)
    _, scripts = _tick(tmp_path, client, local=OLD, marker=False)
    assert scripts == [], "one name must not carry the other guard with it"
    err = capsys.readouterr().err
    # `tee` replaces the file, so the command must repeat the name already given.
    assert f"printf '%s\\n' {SKIP_PRESENCE} {SKIP_VERSION} | sudo tee" in err

    _force_with(tmp_path, SKIP_VERSION, SKIP_PRESENCE)
    _, scripts = _tick(tmp_path, client, local=OLD, marker=False)
    assert scripts == ["notify_master.sh"]


@pytest.mark.parametrize(
    "line", ["skip-all", "skip", "SKIP-VERSION-GUARD!", "# skip-version-guard"]
)
def test_an_unrecognised_line_skips_nothing_and_says_so(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    client = FakeClient(holds=True)
    _publish(client, NEW)
    _force_with(tmp_path, line)

    _, scripts = _tick(tmp_path, client, local=OLD)

    assert scripts == []
    assert "not a guard name" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("local", "marker", "names"),
    [(OLD, True, [SKIP_VERSION]), (NEW, False, [SKIP_PRESENCE])],
    ids=["version", "presence"],
)
def test_the_command_the_refusal_prints_actually_works(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    local: str,
    marker: bool,
    names: list[str],
) -> None:
    """Run what is printed. A hint compared only with itself can be wrong forever."""
    client = FakeClient(holds=False)
    _publish(client, NEW)
    _tick(tmp_path, client, local=local, marker=marker)
    err = capsys.readouterr().err
    assert "confirmed the peer is dead" in err
    command = err[err.index("printf ") :].splitlines()[0]
    assert "sudo " in command

    subprocess.run(["sh", "-c", command.replace("sudo ", "")], check=True, capture_output=True)
    assert (tmp_path / "force-master").read_text().split() == names

    _, scripts = _tick(tmp_path, client, local=local, marker=marker)
    assert scripts == ["notify_master.sh"]


def test_a_skip_is_recorded_even_when_force_was_already_used(tmp_path: pathlib.Path) -> None:
    """`.used` is written once per bypass. An earlier plain force must not hide
    a later guard skip."""
    (tmp_path / "force-master.used").write_text(f"{NODE} 2026-12-01T00:00:00+00:00\n")
    client = FakeClient(holds=False)
    _publish(client, NEW)
    _force_with(tmp_path, SKIP_VERSION)

    _tick(tmp_path, client, local=OLD)

    lines = (tmp_path / "force-master.used").read_text().splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("2026-12-01T00:00:00+00:00"), "the first use is kept"
    assert SKIP_VERSION in lines[1]


def test_a_skip_that_was_not_needed_is_not_recorded_as_used(tmp_path: pathlib.Path) -> None:
    client = FakeClient(holds=False)
    _publish(client, NEW)
    _force_with(tmp_path, SKIP_VERSION)

    _, scripts = _tick(tmp_path, client, local=NEW)

    assert scripts == ["notify_master.sh"]
    assert "skip" not in (tmp_path / "force-master.used").read_text()


# -- force-master with the store unreachable: the case it exists for ----------


def _main_with_dead_store(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, local: str | None = NEW
) -> tuple[int, list[str]]:
    def refuse(**_kw: object) -> object:
        raise cluster_promoter.ValkeyError("cannot reach Valkey at store:6379")

    return _main(tmp_path, monkeypatch, refuse, local=local)


def _main(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    connect: Callable[..., object],
    *,
    local: str | None = NEW,
    extra: Sequence[str] = (),
) -> tuple[int, list[str]]:
    """The real `main()`, with only the socket, docker and the notify script replaced."""
    state = tmp_path / "vrrp-state"
    state.write_text("BACKUP\n")
    recorded: list[list[str]] = []
    monkeypatch.setattr(cluster_promoter.ValkeyClient, "connect", staticmethod(connect))
    monkeypatch.setattr(cluster_promoter, "_run_notify_script", _runner(recorded, state))
    monkeypatch.setattr(cluster_promoter, "_image_version_reader", lambda _c: lambda: local)
    argv = ["--redis", "store:6379", "--node-id", NODE, "--namespace", NAMESPACE]
    argv += ["--ttl", "30", "--state-file", str(state), "--install-dir", str(tmp_path)]
    argv += ["--force-file", str(tmp_path / "force-master"), "--ha-container", "ha", *extra]
    rc = cluster_promoter.main(argv)
    return rc, [c[0].rsplit("/", 1)[-1] for c in recorded]


def test_force_master_promotes_when_the_store_cannot_be_reached(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main()` used to exit on the failed connection before it ever looked at
    the force file, so the override did nothing in the one case it is for."""
    _force_with(tmp_path, SKIP_VERSION)

    rc, scripts = _main_with_dead_store(tmp_path, monkeypatch)

    assert rc == 0
    assert scripts == ["notify_master.sh"]


def test_a_dead_store_without_force_still_fails_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rc, scripts = _main_with_dead_store(tmp_path, monkeypatch)

    assert rc == 1
    assert scripts == []


def test_plain_force_with_a_dead_store_says_which_option_is_needed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The leader's version lives in the store, so a dead store always fires the
    version guard. The operator must be told the option, not just "cannot reach"."""
    _force_with(tmp_path)

    rc, scripts = _main_with_dead_store(tmp_path, monkeypatch)

    assert rc == 1, "who holds the lease is unknown, so the tick failed"
    assert scripts == []
    err = capsys.readouterr().err
    assert "REFUSING to promote" in err
    assert SKIP_VERSION in err


class _Stalled(FakeClient):
    """The handshake worked; after that every call waits out the socket timeout.
    Or, with `cause=None`, the server answers each one with an error."""

    def __init__(self, cause: OSError | None) -> None:
        super().__init__()
        self.cause, self.asked, self.closed = cause, 0, False

    def _fail(self, *_args: object, **_kwargs: object) -> object:
        self.asked += 1
        if self.cause is None:
            raise cluster_promoter.ServerReplyError("NOPERM")
        raise cluster_promoter.ValkeyError("no") from self.cause

    get = set = eval = time = _fail

    def close(self) -> None:
        self.closed = True


class _Blip(FakeClient):
    """A live peer holds the lease and answers its calls; only call `stalls` waits
    out the socket timeout."""

    def __init__(self, stalls: int) -> None:
        super().__init__(holds=False)
        self.stalls, self.asked = stalls, 0

    def _count(self) -> None:
        self.asked += 1
        if self.asked == self.stalls:
            raise cluster_promoter.ValkeyError("no") from TimeoutError("timed out")

    def get(self, key: str) -> str | None:
        self._count()
        return super().get(key)

    def time(self) -> tuple[int, int]:
        self._count()
        return (0, 0)

    def eval(self, script: str, keys: Sequence[str], args: Sequence[str]) -> object:
        self._count()
        return super().eval(script, keys, args)

    def close(self) -> None: ...


@pytest.mark.parametrize("stalls", [1, 2, 3, 4], ids=["time", "heartbeat", "hold", "version"])
def test_one_stalled_call_does_not_cost_the_forced_claim(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stalls: int
) -> None:
    """Promoting without the claim leaves a live peer renewing the lease: two
    serve until the next tick, which is after `notify_master.sh` has finished."""
    client = _Blip(stalls)
    _force_with(tmp_path, SKIP_VERSION)

    rc, scripts = _main(tmp_path, monkeypatch, lambda **_kw: client)

    assert (rc, scripts) == (0, ["notify_master.sh"])
    assert _lease_scripts(client)[-1] == FORCE_SCRIPT
    assert client.asked == stalls + 1, "the stall, the claim, and nothing in between"


def test_the_forced_claim_comes_before_the_notify_script(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _Blip(1)
    _force_with(tmp_path, SKIP_VERSION)
    claimed: list[bool] = []
    real_runner = _runner

    def watching(recorded: list[list[str]], state: pathlib.Path) -> Callable[[list[str]], int]:
        run = real_runner(recorded, state)

        def notify(cmd: list[str]) -> int:
            claimed.append(FORCE_SCRIPT in _lease_scripts(client))
            return run(cmd)

        return notify

    monkeypatch.setitem(_main.__globals__, "_runner", watching)

    _main(tmp_path, monkeypatch, lambda **_kw: client)

    assert claimed == [True]


def test_a_connection_that_failed_is_tried_once_more_for_the_claim(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _Blip(0)
    tries: list[int] = []

    def connect(**_kw: object) -> object:
        tries.append(1)
        if len(tries) == 1:
            raise cluster_promoter.ValkeyError("no") from TimeoutError("timed out")
        return client

    _force_with(tmp_path, SKIP_VERSION)

    rc, scripts = _main(tmp_path, monkeypatch, connect)

    assert (rc, scripts) == (0, ["notify_master.sh"])
    assert len(tries) == 2
    assert _lease_scripts(client) == [FORCE_SCRIPT]


def test_a_forced_tick_waits_for_a_dead_store_twice_at_most(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first stall and the claim. Each wait is 5 s, a forced tick makes five
    calls, and systemd kills the unit at 150 s, mid-promotion."""
    client = _Stalled(TimeoutError("timed out"))
    _force_with(tmp_path, SKIP_VERSION)

    rc, scripts = _main(tmp_path, monkeypatch, lambda **_kw: client)

    assert (rc, scripts) == (0, ["notify_master.sh"])
    assert client.asked == 2
    assert client.closed
    assert "could not claim the lease" in capsys.readouterr().err


def test_a_forced_tick_keeps_asking_a_store_that_answers(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error REPLY costs no wait, and says nothing about the next call: a
    store that forbids TIME must still be given the forced claim."""
    client = _Stalled(None)
    _force_with(tmp_path, SKIP_VERSION)

    _main(tmp_path, monkeypatch, lambda **_kw: client)

    assert client.asked == 5


def test_an_ordinary_tick_still_tries_the_lease_after_a_refused_heartbeat(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heartbeat the server refuses must never decide anything (`_beat`). One that
    STALLS ends the tick instead: `tests/test_late_reply.py`."""
    client = _Stalled(None)

    _main(tmp_path, monkeypatch, lambda **_kw: client)

    assert client.asked > 2


class _Slow(FakeClient):
    """Every call is answered, `seconds` later."""

    def __init__(self, seconds: float) -> None:
        super().__init__(holds=False)
        self.seconds = seconds

    def get(self, key: str) -> str | None:
        time.sleep(self.seconds)
        return super().get(key)

    def time(self) -> tuple[int, int]:
        time.sleep(self.seconds)
        return (0, 0)

    def eval(self, script: str, keys: Sequence[str], args: Sequence[str]) -> object:
        time.sleep(self.seconds)
        return super().eval(script, keys, args)


@pytest.mark.parametrize("slow", ["connect", "every-call"])
def test_a_forced_tick_bounds_the_store_as_a_whole(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    """Five waits of just under 5 s in a reconnect alone would pass the unit's
    150 s. A connect that never returns stands for a name lookup, which has no
    timeout of its own."""
    monkeypatch.setattr(cluster_promoter, "FORCED_READS_SECONDS", 0.3)
    monkeypatch.setattr(cluster_promoter, "FORCED_CLAIM_SECONDS", 0.3)
    never = threading.Event()
    client = _Slow(0.2)

    def connect(**_kw: object) -> object:
        if slow == "connect":
            never.wait(20)
        return client

    _force_with(tmp_path, SKIP_VERSION)
    started = time.monotonic()
    rc, scripts = _main(tmp_path, monkeypatch, connect)
    took = time.monotonic() - started
    claims = _lease_scripts(client)
    never.set()
    for thread in threading.enumerate():
        if thread.name == "valkey":
            thread.join(5)

    assert (rc, scripts) == (0, ["notify_master.sh"])
    assert took < 1.0, "0.3 before the claim and 0.3 for it, not 0.2 for each call"
    assert claims == ([FORCE_SCRIPT] if slow == "every-call" else [])


@pytest.mark.parametrize("slow", ["connect", "every-call"])
def test_a_forced_refusal_on_a_slow_store_says_the_store_was_too_slow(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    slow: str,
) -> None:
    monkeypatch.setattr(cluster_promoter, "FORCED_READS_SECONDS", 0.3)
    never = threading.Event()

    def connect(**_kw: object) -> object:
        if slow == "connect":
            never.wait(20)
        return _Slow(0.2)

    _force_with(tmp_path)
    result = _main(tmp_path, monkeypatch, connect)
    never.set()
    for thread in threading.enumerate():
        if thread.name == "valkey":
            thread.join(5)

    assert result == (1, [])
    err = _refusal(capsys)
    assert "the store was too slow" in err
    assert "could not be read from the store" not in err
    assert "no Home Assistant version is on record" not in err


def test_a_call_that_overruns_cannot_keep_the_promoter_from_exiting() -> None:
    """Python waits at exit for every thread that is not a daemon, and systemd
    would kill the unit instead."""
    release = threading.Event()
    before = set(threading.enumerate())
    with pytest.raises(cluster_promoter.ValkeyError):
        cluster_promoter._within(0.01, lambda: release.wait(20))
    abandoned = set(threading.enumerate()) - before
    daemons = [thread.daemon for thread in abandoned]
    release.set()
    for thread in abandoned:
        thread.join(5)
    assert daemons == [True]


def test_the_unit_outlasts_a_forced_tick_on_a_stalled_store() -> None:
    from custom_components.cluster_state_sync.bundle import build_bundle
    from tests.test_bundle import FS

    unit = build_bundle(FS)["cluster-promoter.service"]
    limit = int(unit.split("TimeoutStartSec=")[1].split("s\n")[0])

    assert cluster_promoter.FORCED_READS_SECONDS > cluster_promoter.CONNECT_TIMEOUT_SECONDS
    assert cluster_promoter.FORCED_CLAIM_SECONDS > cluster_promoter.CONNECT_TIMEOUT_SECONDS
    # 6 (connecting and reading) + 6 (reconnecting and claiming) + 10 (docker)
    # + 120 (notify) = 142, and some room for Python to start.
    assert limit - 5 > (
        cluster_promoter.FORCED_READS_SECONDS
        + cluster_promoter.FORCED_CLAIM_SECONDS
        + cluster_promoter.IMAGE_VERSION_TIMEOUT_SECONDS
        + cluster_promoter.NOTIFY_TIMEOUT_SECONDS
    )


@pytest.mark.parametrize(
    ("marker", "local", "scripts"),
    [(True, NEW, ["notify_master.sh"]), (False, NEW, []), (True, OLD, [])],
    ids=["control", "marker-missing", "version-mismatch"],
)
def test_main_hands_both_guards_to_the_tick(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    marker: bool,
    local: str,
    scripts: list[str],
) -> None:
    """Every guard above is tested on `run()`. A `main()` that forgot to pass
    one would leave all of those green and the host unguarded."""
    client = FakeClient(holds=True)
    _publish(client, NEW)
    presence = tmp_path / PRESENCE_FILENAME
    if marker:
        presence.touch()

    _, ran = _main(
        tmp_path,
        monkeypatch,
        lambda **_kw: client,
        local=local,
        extra=["--presence-file", str(presence)],
    )

    assert ran == scripts


def test_main_asks_what_is_running_as_well_as_what_compose_would_start(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With compose they can differ, and the advice in a refusal turns on it."""
    client = FakeClient(holds=True)
    _publish(client, OLD, by=NODE)
    monkeypatch.setattr(
        cluster_promoter, "_compose_image_version_reader", lambda **_kw: lambda: NEW
    )
    monkeypatch.setattr(cluster_promoter, "_docker_inspector", lambda _c: lambda: {"Running": True})

    _, ran = _main(
        tmp_path, monkeypatch, lambda **_kw: client, local=OLD, extra=["--compose-service", "ha"]
    )

    assert ran == []
    assert f"version {OLD}. " in (err := capsys.readouterr().err)
    assert f"Compose would now start {NEW} instead" in err


@pytest.mark.parametrize(
    "mode", [["--adopt"], ["--set-hold", "x"], ["--clear-hold"], ["--show-hold"]]
)
def test_the_other_modes_still_fail_on_a_dead_store_even_with_a_force_file(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: list[str]
) -> None:
    """`--set-hold` answering 0 without reaching the store would be a hold that
    does not exist."""

    def refuse(**_kw: object) -> object:
        raise cluster_promoter.ValkeyError("cannot reach Valkey")

    monkeypatch.setattr(cluster_promoter.ValkeyClient, "connect", staticmethod(refuse))
    force = _force_with(tmp_path, SKIP_VERSION)
    argv = ["--redis", "store:6379", "--node-id", NODE, "--namespace", NAMESPACE]
    argv += ["--ttl", "30", "--state-file", str(tmp_path / "s"), "--install-dir", str(tmp_path)]
    assert cluster_promoter.main([*argv, "--force-file", str(force), *mode]) == 1
