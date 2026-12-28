#!/usr/bin/env python3
"""Take or renew the cluster lease, and promote or demote on a change of it.

Keepalived is not installed on either tiger, and never will be — the
promotion scripts (`notify_master.sh`, `notify_backup.sh`, `notify_fault.sh`)
were generated as its hooks, but nothing runs on the wire to invoke them.
Nothing writes `/run/cluster-sync/vrrp-state`; the fileset-pull timer reads
it, finds no `BACKUP`, and skips — once a minute, forever. This program is
what replaces Keepalived: the Valkey lease, taken or renewed here every tick,
*is* the leader election. Keepalived's VRRP heartbeat and this program's
lease-renewal timer both answer the same question — "am I still the one
node holding this?" — and this one runs on hardware that already has to
reach Valkey for the fileset pull anyway.

It reads `vrrp-state` to learn what the previous tick decided, but never
writes it: `notify_master.sh` and `notify_backup.sh` already write that file,
first and atomically, before doing anything else (`bundle.py`'s
`_record_vrrp_state`), and a second writer would race the once-a-minute
reader those scripts exist to feed. On a change of the lease outcome — and
only on a change, never on a schedule, the same rule the integration's own
`ServiceGate` follows — this execs the matching notify script and lets it do
that writing.

**The leader renews only while Home Assistant answers HTTP (design D3).**
§7 of the design doc used to call health-checking beyond the lease out of
scope; that was withdrawn 2026-09-01 as false. Before this program existed,
`acquire_leadership` ran only from inside Home Assistant, so a dead Home
Assistant stopped renewing the lease and it lapsed on its own. This host-side
timer renews regardless of Home Assistant's health, so the lease drifted from
meaning "this node is serving Home Assistant" to meaning "this host is
powered on" — and a wedged-but-running Home Assistant on a live host is
exactly the outage this design exists for. See `_probe_ha` and D3's asymmetry
in `run()`: the probe gates renewal, never taking, so a standby whose Home
Assistant is deliberately stopped can still take a free lease and start it.

Standard library only. This runs on the host, where neither Home Assistant
nor any of its dependencies exist. It imports `resp.py` (the RESP/Valkey
client) and `lease.py` (the shared take-or-renew script) — **never
`fileset_pull.py`**, even though that module used to be where `resp.py`'s
contents lived: `fileset_pull.py` also imports `crypto.py`, which imports the
third-party `cryptography` package, and this promoter needs none of it. It
used to import `ValkeyClient` from `fileset_pull` anyway, and dragged that
whole decryption stack in transitively — on a host without
`python3-cryptography` installed, the systemd timer failed on every tick with
nothing but a log line to show for it. See `resp.py`'s own docstring for the
incident that found it.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
import hashlib
import json
import os
import pathlib
import shlex
import subprocess
import sys
import threading
import time
from typing import Any, NamedTuple
import urllib.error
import urllib.request

try:  # imported as part of the integration package, e.g. by the tests
    from ..lease import (
        FORCE_SCRIPT,
        LEASE_SCRIPT,
        RELEASE_SCRIPT,
        RENEW_ONLY_SCRIPT,
        lease_ttl_ms,
    )
    from .resp import DEFAULT_DB, PASSWORD_ENV, ServerReplyError, ValkeyClient, ValkeyError
except ImportError:  # run as a standalone script on the host, with its siblings beside it
    from lease import (  # type: ignore[no-redef]
        FORCE_SCRIPT,
        LEASE_SCRIPT,
        RELEASE_SCRIPT,
        RENEW_ONLY_SCRIPT,
        lease_ttl_ms,
    )
    from resp import (  # type: ignore[no-redef]
        DEFAULT_DB,
        PASSWORD_ENV,
        ServerReplyError,
        ValkeyClient,
        ValkeyError,
    )

#: Default lease TTL, in seconds. Mirrors `const.LEASE_TTL_SECONDS`, repeated
#: rather than imported for the same reason `resp.DEFAULT_DB` repeats
#: `const.DEFAULT_REDIS_DB`: `const.py` pulls in `voluptuous`, which this
#: stdlib-only host script may not import.
DEFAULT_TTL_SECONDS = 30

#: The promoter's own connect/socket timeout -- deliberately shorter than
#: `resp.SOCKET_TIMEOUT` (30s), which is a legitimate default for the
#: fileset pull's one-minute batch job but far too long here: that timeout
#: covers the connection AND every subsequent `recv`, so AUTH, SELECT and
#: EVAL against a Valkey that accepts the TCP handshake but never answers
#: could each block for up to 30s -- roughly 90s total, the design's "three
#: attempts per TTL" gone, and a healthy leader losing the lease it never
#: got the chance to renew, with nothing to log because nothing had failed
#: yet. 5s keeps a single stalled call well under the default 30s TTL and
#: under the 10-second tick interval (`bundle.py`'s `OnUnitActiveSec`), so a
#: hung connection fails in time for the NEXT tick to actually run.
CONNECT_TIMEOUT_SECONDS = 5.0

#: How long a notify script gets before this process gives up on it.
#: `subprocess.run` with no `timeout=` can block forever -- a stuck Docker
#: daemon on `docker start`, say. Nothing bounds a systemd oneshot's own
#: runtime by default, so a hung tick never exits, systemd will not start
#: the NEXT tick of a still-running oneshot, and the lease laps at its TTL
#: while this node sits mid-promotion, unable to demote. The peer then
#: legitimately takes over -- two masters, indefinitely, with this one stuck
#: rather than failed. 120s is comfortably longer than a real promotion
#: (rehearsed at ~31s end to end) and well under how many ticks fit in a
#: lease TTL's worth of renewals, so a promotion this slow is genuinely
#: exceptional rather than borderline.
NOTIFY_TIMEOUT_SECONDS = 120

#: Where Home Assistant's own HTTP API answers, from the host (design D3).
#: `/api/` needs no credentials -- see `_probe_ha` -- so this is a plain URL,
#: never a token.
DEFAULT_HA_URL = "http://127.0.0.1:8123/"

#: How long the HTTP probe waits before counting as silent. Short on purpose:
#: this runs once a tick, well inside the 10-second interval, and a probe
#: that itself hangs must not be what keeps a dead leader's lease alive.
PROBE_TIMEOUT_SECONDS = 5.0

#: How long after this node records MASTER it renews without probing
#: (design D3). `docker start` returns long before Home Assistant serves
#: HTTP, and a cold boot routinely outlasts the lease's own TTL -- without
#: this, a freshly-promoted node would fail its own probe while still
#: booting, release the lease it just took, and flap. Comfortably longer
#: than a cold Home Assistant boot; overridable via `--probe-grace`.
#: **600, not 300.** 300 was shorter than a real Home Assistant takes to boot,
#: which made every promotion of node-b self-terminating. Measured twice on
#: 2026-09-04: `Home Assistant initialized in 328.71s` and `325.11s`, against a
#: 300s grace. The sequence was deterministic, not flaky --
#:
#:     18:39:26  container starts
#:     18:44:26  grace expires; Home Assistant still ~27s from ready
#:     18:44:53  Home Assistant initialized in 325.11s
#:     18:45:14  Demoting to BACKUP - stopping home-assistant-2
#:
#: -- and it was read as "the standby keeps crashing" for a day. The node
#: promoted, released the lease it had just taken, stopped its own Home
#: Assistant, and did it again on the next promotion.
#:
#: The grace must exceed the SLOWEST cold boot on the slowest node, not a
#: typical one, because being wrong in this direction costs a full failover
#: rather than a slow one.
DEFAULT_PROBE_GRACE_SECONDS = 600.0

#: The BASE grace, used when nothing says Home Assistant is on its way back.
#:
#: 600s was chosen to exceed the slowest cold boot on the slowest node, and it
#: does -- but it applies that worst case to every failure, so a genuinely
#: wedged instance costs ten minutes before the peer may promote. Measured cold
#: boots on the fleet this was built for: 24.0s and 62.9s to
#: `Home Assistant initialized`. 120s is roughly twice the slowest, which is the
#: margin the old flat value was really buying.
#:
#: The full `DEFAULT_PROBE_GRACE_SECONDS` is still granted, but only while the
#: container is *demonstrably* restarting -- see `container_is_returning`.
DEFAULT_BASE_GRACE_SECONDS = 120.0

#: How recently a container must have started for "it is still booting" to be a
#: fair reading. Matched to the base grace deliberately: a start older than the
#: window we would have waited anyway is not evidence of a boot in progress.
RETURNING_STARTED_WITHIN_SECONDS = 120.0

#: Home Assistant's own "restart me" exit code. A container that exited 100 was
#: asked to restart -- by a config reload or an upgrade -- and is not a crash.
HA_RESTART_EXIT_CODE = 100

#: How long after releasing a lease for a silent probe this node refuses to
#: take a free one back (design M3). Without this: release writes BACKUP
#: (`docker stop`), the very next tick sees `previous == "BACKUP"`, takes
#: the lease it just freed, promotes (`docker start`), and earns a fresh
#: `DEFAULT_PROBE_GRACE_SECONDS` -- a perpetual cycle with the peer down,
#: worse than a restart loop because each promotion also re-runs the
#: fileset swap. Only gates TAKING a lease this node released for its own
#: unhealthy probe; a lease free for any other reason (first boot, the peer
#: crashed) is unaffected -- see the hold-down marker's own docstring.
#: Overridable via `--release-holddown`.
#:
#: **900, and 180 was measured to be wrong.** This value has now failed in both
#: directions on real hardware, so both are recorded here.
#:
#: Too long (900) looked like the fault first: node-b sat BACKUP for 901
#: seconds with its peer down before promoting unaided. The reasoning that
#: followed -- that 900 was a 6x overshoot of the failover budget -- was wrong,
#: because it treated the window as a delay to be minimised rather than as the
#: thing keeping a broken leader out.
#:
#: Too short (180) took the house down. 2026-09-04, with both nodes live:
#:
#:     21:02:11  node-a demotes (its Home Assistant was stopped)
#:     21:02:14  node-b promotes
#:     21:05:48  node-a RECLAIMS -- hold-down expired at 180s
#:     21:05:52  node-b demotes
#:     21:06:20  node-b promotes again
#:     21:06:21  node-a demotes again
#:
#: A released leader whose Home Assistant is still stopped takes the lease back
#: the moment this expires, because D3's probe gates renewal and never taking.
#: So the window must outlast the repair of whatever caused the release -- an
#: operator's attention span, not a boot time.
#:
#: What makes 900 affordable now, and did not before, is that `--adopt` unlinks
#: the marker (see `adopt`). The window is no longer a sentence with no appeal:
#: an operator who has fixed the node says so, and promotes immediately.
DEFAULT_RELEASE_HOLDDOWN_SECONDS = 900.0

#: How far back `--adopt` dates the state file. Comfortably beyond any sane
#: `--probe-grace`, so an adopted node is probed on its very next tick rather
#: than trusted for a window it never earned.
_ADOPT_BACKDATE_SECONDS = 86400.0


class PromoterError(Exception):
    """The promoter refuses to run, for a reason of its own.

    For the promoter's own configuration problems — an unusable `--ttl`, say
    — never for wrapping a failure from the Valkey client. Those are
    `ValkeyError` (or a subclass), and `run()` catches that boundary
    separately so a backend failure and a promoter misconfiguration are never
    confused with each other.
    """


class _StoreTooSlow(ValkeyError):
    """A forced tick ran out of the time it gives the store. Nothing was refused."""


def _leader_key(namespace: str) -> str:
    """`const.leader_key`, repeated rather than imported.

    Same reasoning as `fileset_pull._manifest_key`: `const.py` imports
    `voluptuous`, which is not on a bare host, so the format is duplicated
    here instead of shared.
    """
    return f"ha:cluster_state_sync:{namespace}:leader"


def _leader_version_key(namespace: str) -> str:
    """Mirrors `const.leader_version_key` -- the leader's Home Assistant version.

    Repeated rather than imported, as `_leader_key` is (ADR-005).
    `test_promotion_guards.py` fails if the two ever drift: the leader would
    publish to one key while every standby read another and refused forever.
    """
    return f"ha:cluster_state_sync:{namespace}:leader_ha_version"


#: The label every official Home Assistant image carries. Read from the
#: container rather than asked of a process: a cold standby has no process.
IMAGE_VERSION_LABEL = "io.hass.version"


class _VersionRecord(NamedTuple):
    """The Home Assistant version the store holds, and which node said so.

    `publisher` is not always who leads now: a promoted peer publishes only once
    its Home Assistant is up, and after an outage nobody leads at all.
    """

    version: str | None
    publisher: str | None = None
    unknown: str = ""  # why there is no version

    def __str__(self) -> str:
        if self.version is None:
            return self.unknown
        return (
            f"the Home Assistant version on record is {self.version}, "
            f"published by {self.publisher or 'a node it does not name'}"
        )


def _read_leader_version(client: Any, namespace: str) -> _VersionRecord:
    """What the last leader published, or a record saying why there is none.

    🚨 No version means UNKNOWN, and unknown refuses. Every failure lands there on
    purpose -- a store that will not answer, a key nobody has written, a
    payload that will not parse, a field of the wrong type. None of those has
    been shown to match, and "could not check" is the reading this guard
    exists to stop being treated as "fine".

    They all refuse, but they are not the same fault: "nobody published" sends an
    operator to the leader, a failed read sends them to the store.
    """
    try:
        raw = client.get(_leader_version_key(namespace))
    except _StoreTooSlow as err:
        return _VersionRecord(
            None, unknown=f"the Home Assistant version on record was not read, because {err}"
        )
    except Exception:  # noqa: BLE001 - unreadable is unknown, and unknown refuses
        return _VersionRecord(
            None, unknown="the Home Assistant version on record could not be read from the store"
        )
    if not raw:
        return _VersionRecord(
            None,
            unknown="no Home Assistant version is on record (no node has led on a release "
            "that publishes it, or the store lost it)",
        )
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    version, publisher = payload.get("ha_version"), payload.get("node_id")
    if not isinstance(version, str) or not version.strip():
        return _VersionRecord(
            None, unknown="what the store holds as the Home Assistant version is not a version"
        )
    return _VersionRecord(
        version.strip(), publisher if isinstance(publisher, str) and publisher else None
    )


#: How long reading the local version may take, however many docker calls it
#: needs. The unit is killed at 150s (`bundle._promoter_service`) and a
#: promotion may use NOTIFY_TIMEOUT_SECONDS of that.
IMAGE_VERSION_TIMEOUT_SECONDS = 10.0

_LABEL_FORMAT = '{{ index .Config.Labels "' + IMAGE_VERSION_LABEL + '" }}'


def _docker_output(cmd: list[str], timeout: float) -> str | None:
    """What a command printed, or None if it failed in any way.

    🚨 Never report the output or the error: `docker compose config` prints
    every secret in the project, and its complaints can quote them.
    """
    if timeout <= 0:
        return None
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, no operator text as shell
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _version_label(printed: str | None) -> str | None:
    """The version in a printed label, or None for anything that is not one.

    🚨 That includes docker's `<no value>`, which it prints for a missing label
    WITH EXIT 0 -- two nodes that both lack the label would otherwise "match".
    """
    version = (printed or "").strip()
    return version if version and not version.startswith("<") else None


def _image_version_reader(container: str) -> Callable[[], str | None]:
    """Build a callable reading the Home Assistant version of a container's image.

    From the image LABEL, because on a cold standby the container is stopped
    and there is no process to ask -- and the label is readable either way
    (measured 2026-11-16: 2026.6.4 on the stopped standby, 2026.10.4 on the
    serving leader). `.HA_VERSION` in the config directory was rejected: it is
    written by whichever core last ran THERE, which is not what `docker start`
    is about to run.

    Right for `docker start` only, which starts this very container. Compose
    may not: see `_compose_image_version_reader`.
    """

    def read() -> str | None:
        cmd = ["docker", "inspect", "--format", _LABEL_FORMAT, container]
        return _version_label(_docker_output(cmd, IMAGE_VERSION_TIMEOUT_SECONDS))

    return read


#: Pull policies under which `up -d` runs an image that is already here. Any
#: other one ("always", "daily", "build"...) may fetch or build a different image
#: at the moment of promotion, so the local one proves nothing.
_LOCAL_PULL_POLICIES = (None, "", "missing", "if_not_present", "never")


def _compose_image(rendered: str | None, service: str) -> str | None:
    """The local image `up -d` would start `service` from, or None if unknown."""
    try:
        entry = json.loads(rendered or "")["services"][service]
        image, policy = entry.get("image"), entry.get("pull_policy")
    except (ValueError, TypeError, LookupError, AttributeError):
        return None  # and say nothing: see `_docker_output`
    if not isinstance(image, str) or not image or policy not in _LOCAL_PULL_POLICIES:
        return None
    return image


def _compose_image_version_reader(
    *, service: str, file: str = "", profile: str = "", env_file: str = ""
) -> Callable[[], str | None]:
    """The same answer where Home Assistant is started with `docker compose up -d`.

    `up -d` recreates the container when the project file names another image,
    so the existing container's label describes what ran LAST time. Ask compose
    which image it would use, then read that image's label.

    Built like `bundle._compose_prefix`, env file sourced and all, or it would
    render a different project from the one the promotion starts;
    `test_the_guard_asks_about_the_very_project_the_promotion_starts` compares them.
    """
    compose = ["docker", "compose"]
    if file:
        compose += ["-f", file]
    if profile:
        compose += ["--profile", profile]
    compose += ["config", "--format", "json", service]
    if env_file:
        # Paths travel as arguments, never as script text. The env file's own
        # output must not land in front of the JSON.
        script = 'set -euo pipefail; set -a; . "$1" >/dev/null; set +a; shift; exec "$@"'
        compose = ["bash", "-c", script, "bash", env_file, *compose]

    def read() -> str | None:
        deadline = time.monotonic() + IMAGE_VERSION_TIMEOUT_SECONDS
        image = _compose_image(_docker_output(compose, IMAGE_VERSION_TIMEOUT_SECONDS), service)
        if image is None:
            return None
        cmd = ["docker", "image", "inspect", "--format", _LABEL_FORMAT, image]
        return _version_label(_docker_output(cmd, deadline - time.monotonic()))

    return read


#: What an operator writes INSIDE the force file to skip one promotion guard.
#: One name per guard and no name for both, deliberately: "the versions differ
#: and I accept that" must never also mean "I cannot see whether this node is
#: held". Lines in the force file rather than files of their own, so removing
#: `force-master` removes every skip with it -- a skip left behind would be
#: picked up silently by the next plain `touch force-master`.
SKIP_VERSION_GUARD = "skip-version-guard"
SKIP_PRESENCE_GUARD = "skip-presence-guard"
GUARD_SKIPS = (SKIP_PRESENCE_GUARD, SKIP_VERSION_GUARD)


def _read_force(force_path: pathlib.Path) -> str | None:
    """The force file's text, or None when there is no force file.

    Present but unreadable is a plain force: a skip that could not be read was
    not given.
    """
    try:
        return force_path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    except OSError:
        return ""


def _guard_skips(text: str, force_path: pathlib.Path) -> set[str]:
    """The guards this force file names. Empty for the plain `touch` case.

    An unrecognised line is reported rather than ignored, because the operator
    who mistyped it believes the guard is off.
    """
    lines = {line.strip() for line in text.splitlines() if line.strip()}
    for unknown in sorted(lines.difference(GUARD_SKIPS)):
        print(
            f"cluster promoter: {force_path} contains {unknown!r}, which is not a "
            f"guard name and skips nothing (names: {', '.join(GUARD_SKIPS)}).",
            file=sys.stderr,
        )
    return lines.intersection(GUARD_SKIPS)


def _promotion_refusals(
    client: Any,
    *,
    namespace: str,
    presence_path: pathlib.Path | None,
    local_ha_version: Callable[[], str | None] | None,
) -> tuple[dict[str, str], _VersionRecord | None, str | None]:
    """Every reason this node must not TAKE the lease, in plain words, keyed by
    the name that skips that guard, and the two versions it was judged by: the
    record, and this node's image.

    The reasons say what was read and no more: who leads is not known here, and
    what a mismatch means depends on it (`_situation`).

    No reasons means go. A guard that was not configured (None) is not a guard and
    contributes nothing -- bare metal and Core have no container to read a
    label from. `bundle.py` passes both wherever it can.

    All of them, not the first: an operator who fixes one and meets the next a
    tick later has made two trips for one fault.
    """
    reasons: dict[str, str] = {}
    record: _VersionRecord | None = None
    local: str | None = None
    if presence_path is not None and not presence_path.is_file():
        reasons[SKIP_PRESENCE_GUARD] = (
            f"the installer's marker {presence_path} is not visible, so the disk "
            f"that carries the hold flag may not be mounted and this node cannot "
            f"tell whether it is held (re-run install.sh once the disk is back; "
            f"the marker is {presence_path.name})"
        )
    if local_ha_version is not None:
        local = local_ha_version()
        record = _read_leader_version(client, namespace)
        if not local:
            reasons[SKIP_VERSION_GUARD] = (
                "this node's container image version could not be read "
                f"(docker label {IMAGE_VERSION_LABEL}; with compose, the image must "
                "already be on this host and pull_policy must not fetch or build one), "
                f"and {record}"
            )
        elif record.version != local:
            reasons[SKIP_VERSION_GUARD] = f"{record}, and this node's container image is {local}"
    return reasons, record, local


def _is_newer(this: str | None, that: str | None) -> bool | None:
    """Whether one release is newer than another, or None if that is not known.

    Plain `YYYY.M.P` releases only. A beta or a hand-made label is None, and the
    caller must then say nothing that depends on the order.
    """
    parsed = []
    for version in (this, that):
        parts = (version or "").split(".")
        if len(parts) != 3 or not all(p.isascii() and p.isdigit() for p in parts):
            return None
        parsed.append(tuple(int(p) for p in parts))
    return parsed[0] > parsed[1]


def _situation(
    *,
    record: _VersionRecord | None,
    versions_refused: bool,
    only_versions: bool,
    holder: str | None,
    holder_unknown: bool,
    node_id: str,
    local: str | None,
    running: bool | None,
    running_version: str | None,
) -> tuple[str, str]:
    """What a refusal means here, and what has to be true before overriding it.

    `local` is the version this node would START, `running_version` the one that
    is running, which compose can make different. `running` is None when docker
    was not asked or did not answer.
    """
    peer_is_dead = "you have confirmed the peer is dead"
    if holder_unknown:
        return "Who holds the lease could not be read.", peer_is_dead
    publisher = record.publisher if record is not None else None
    # What to say about the versions: nothing, unless they are what refused.
    version = record.version if record is not None and versions_refused else None
    if holder is not None:
        said = f"{holder} holds the lease; this node could not take over from it."
        if version:
            said += _advice_with_a_leader(version, publisher, holder=holder, local=local)
        return said, peer_is_dead

    said = "Nobody holds the lease. Nothing was stopped."
    # This node was the last to publish, so there may be no dead peer to confirm.
    mine = publisher == node_id
    condition = (
        "you have confirmed Home Assistant is not also running on another node"
        if mine
        else peer_is_dead
    )
    if running is None:
        said += " Whether Home Assistant is running on this node is not known."
    else:
        said += f" Home Assistant is {'' if running else 'not '}running on this node"
        said += f", version {running_version}." if running and running_version else "."
    if not version:
        return said, condition
    if mine:
        said += " That record is this node's own, not a peer's."
    if running and running_version and local and running_version != local:
        # Compose only. Nothing said about the running version would survive an
        # `up -d`, which is also what a takeover runs.
        return (
            f"{said} Compose would now start {local} instead, and taking over would "
            f"restart it on that. Put the compose image back to {running_version} first.",
            condition,
        )
    if mine:
        said += _advice_own_record(
            version,
            local=local,
            running=running,
            running_version=running_version,
            only_versions=only_versions,
        )
    else:
        said += _advice_peer_record(version, publisher, local=local, running=running)
    return said, condition


def _advice_with_a_leader(
    version: str, publisher: str | None, *, holder: str, local: str | None
) -> str:
    if publisher != holder:
        whose = (
            f"That version is not {holder}'s own."
            if publisher
            else f"Whether that version is {holder}'s own is not known."
        )
        return (
            f" {whose} {holder} publishes its own once its Home Assistant is up, if its "
            f"release of this integration does that."
        )
    if local is None:
        return ""  # the reason already says what to fix
    # Never "go back": files a newer core has opened may not open in an older one.
    newer = _is_newer(local, version)
    if newer is None:
        return " Bring both nodes to the newer of the two versions."
    if newer:
        return f" Update {holder} to {local}."
    return f" Update this node to {version}."


def _advice_own_record(
    version: str,
    *,
    local: str | None,
    running: bool | None,
    running_version: str | None,
    only_versions: bool,
) -> str:
    """This node led last. `backend.may_replace_version` corrects its record, and
    only while Home Assistant runs here on something newer."""
    if running is False:
        said = " Nothing corrects it while Home Assistant is stopped here."
        if _is_newer(version, local):
            said += f" Prefer updating this node to {version}: its files came from that version."
        return said
    if running and running_version is None and local is None:
        return ""  # an unreadable label: the reason already says what to fix
    if running and running_version == version:
        # Only the image can be at fault: had it been read, it would match.
        return (
            f" Home Assistant here already runs {version}, so there is nothing to update. "
            f"The image a takeover would start is what could not be read: fix that."
        )
    newer = _is_newer(running_version, version) if running else None
    if newer is None:
        return (
            f" It is corrected within about a minute if Home Assistant is running here "
            f"on a version newer than {version}, and not otherwise."
        )
    if not newer:
        return f" Nothing corrects it to an older version. Update this node to {version}."
    # The image is that same version too (`_situation` returned already if not).
    return " Home Assistant here corrects it within about a minute" + (
        ", and this refusal then ends by itself." if only_versions and local else "."
    )


def _advice_peer_record(
    version: str, publisher: str | None, *, local: str | None, running: bool | None
) -> str:
    peer = publisher or "the node that led last"
    if running is None:
        return (
            f" Check that first. If it is running, leave it running, do not start {peer}, "
            f"and do not move this node to an older version. If not, start {peer} again."
        )
    if running:
        # The live node. A peer that started could promote beside it or instead of
        # it, and a promotion here swaps nothing in while Home Assistant runs.
        return (
            f" Leave it running. Do not start {peer}: two could end up live. Do not move "
            f"this node to an older version: it may not open the files here."
        )
    said = f" Start {peer} again if you can."
    if local is None:
        return said
    newer = _is_newer(local, version)
    if newer is None:
        return f"{said} Do not move this node to an older version."
    if newer:
        return (
            f"{said} Taking over would open its files with {local}, and {version} may not "
            f"open them afterwards."
        )
    return f"{said} Or update this node to {version}."


def _refusal_message(
    *,
    refusals: dict[str, str],
    blocking: dict[str, str],
    record: _VersionRecord | None,
    holder: str | None,
    holder_unknown: bool,
    node_id: str,
    local: str | None,
    running: bool | None,
    running_version: str | None,
    forced: bool,
    force_path: pathlib.Path,
) -> str:
    """The one line a refused tick prints.

    A takeover command appears only where taking over is a sane thing to be
    considering: somebody already asked for it, or nobody leads. This line
    repeats every ten seconds on a standby whose peer is fine, and a
    ready-made command there is an invitation to make two leaders.
    """
    quoted = shlex.quote(str(force_path))
    situation, condition = _situation(
        record=record,
        versions_refused=SKIP_VERSION_GUARD in blocking,
        only_versions=set(blocking) == {SKIP_VERSION_GUARD},
        holder=holder,
        holder_unknown=holder_unknown,
        node_id=node_id,
        local=local,
        running=running,
        running_version=running_version,
    )
    message = (
        "cluster promoter: REFUSING to promote -- "
        + "; and ".join(blocking.values())
        + f". No lease attempt was made and nothing was started. {situation}"
    )
    if forced:
        message += (
            " A plain force-master does not override this, and it is still in place: "
            "it takes over on the first tick these reasons clear, even from a healthy "
            f"leader. Remove it (sudo rm {quoted}) unless you still want that."
        )
    if forced or (holder is None and not holder_unknown):
        # Every guard that FIRED, not only those still blocking: `tee`
        # replaces the file, so a name already given has to be repeated.
        message += (
            f" Only if {condition} and accept the above, take "
            f"over anyway with: printf '%s\\n' {' '.join(refusals)} | sudo tee {quoted}"
        )
    return message


def _promoter_key(namespace: str, node_id: str) -> str:
    """Mirrors `const.promoter_key`. Repeated rather than imported for the same
    reason every other constant here is: this file is emitted as standalone
    text onto a host that has no `custom_components` on its path (ADR-005)."""
    return f"ha:cluster_state_sync:{namespace}:promoters:{node_id}"


def read_state(path: pathlib.Path) -> str:
    """The previous tick's decision, or `""` when it cannot be known.

    Never raises, and never defaults to `MASTER`: a node that assumes
    leadership because it could not read a status file is the split-brain
    this whole design exists to prevent. A missing file, a missing directory,
    and a permission error are all "unknown" — decide() already treats an
    unknown previous state safely on both branches.

    `errors="replace"`, deliberately: a torn write (`_record_vrrp_state` in
    bundle.py acknowledges this reader can catch one in progress) can leave a
    partial multi-byte sequence, and plain `read_text` raises
    `UnicodeDecodeError` on that -- a `ValueError`, not an `OSError`, so it
    would escape `run()`'s `except (ValkeyError, OSError)` as a bare
    traceback. That would crash the leader's promoter BEFORE the lease is
    renewed, on every tick: it stops renewing without ever discovering it
    lost the lease, and the peer legitimately takes over while this node
    never demotes -- the exact ordering hazard `run()`'s own comment above
    the eval call warns against, reopened one layer down. `errors="replace"`
    turns undecodable bytes into a placeholder instead, so a corrupt file
    reads as a value that matches neither `MASTER` nor `BACKUP` -- handled by
    `decide()` as a transition, the same as any other unrecognised state.
    """
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def decide(*, holds_lease: bool, previous: str) -> str | None:
    """`MASTER`, `BACKUP`, or `None` when nothing changed.

    Acts on the *change* of the lease outcome, never on the outcome itself.
    Re-running `notify_master.sh` every tick because this node still holds
    the lease would restart containers and reapply firewall rules forever —
    the anti-thrash rule the integration's own `ServiceGate` already
    establishes.
    """
    current = "MASTER" if holds_lease else "BACKUP"
    return None if current == previous else current


#: Publish this promoter's heartbeat. `SET key ts PX ttl` -- unconditional,
#: because the question it answers is "is this promoter running at all", not
#: "does it lead". A follower's heartbeat is the interesting one: on a cold
#: standby the promoter is the ONLY thing running, so it is the only thing that
#: can report the machine is still able to promote (ADR-009).
HEARTBEAT_SCRIPT = "return redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])"

#: The bundle files that are IDENTICAL on every node of one release. The shell
#: wrappers and units are rendered per node (node id, container name, config
#: path), so hashing them would make two correct nodes disagree; the release
#: stamp (`--bundle-version`) speaks for those instead.
#:
#: 🚨 Why this exists: on 2026-10-24 one file was hand-copied to one node, and
#: the stamp -- which only a REGENERATED wrapper sends -- stayed blank on both.
#: A declared version cannot see a hand-copy. A measured one can.
#: `bundle.py`'s `SHARED_BUNDLE_FILES` must list the same names; a test fails if
#: they diverge.
SHARED_BUNDLE_FILES: tuple[str, ...] = (
    "cluster-fileset-identity.py",
    "cluster_promoter.py",
    "crypto.py",
    "fileset_pull.py",
    "ha-device-preflight.py",
    "lease.py",
    "resp.py",
    "statistics_pull.py",
    "statistics_sync.py",
)


def _bundle_fingerprint(install_dir: pathlib.Path) -> str:
    """A short digest of this node's SHARED bundle files, or "" if unreadable.

    Absent files are hashed as absent rather than skipped, so a node that is
    missing a module disagrees with one that has it. Never raises: like the
    heartbeat that carries it, this is a diagnostic and must not change a
    decision. "" is reported as "no fingerprint", never as a match.
    """
    try:
        digest = hashlib.sha256()
        for name in SHARED_BUNDLE_FILES:
            path = install_dir / name
            digest.update(name.encode() + b"\0")
            digest.update(path.read_bytes() if path.is_file() else b"<absent>")
            digest.update(b"\0")
        return digest.hexdigest()[:16]
    except Exception:  # noqa: BLE001 - a diagnostic must never fail the tick
        return ""


def _beat(
    client: Any,
    key: str,
    ttl_ms: int,
    node_id: str = "",
    bundle_version: str = "",
    build: str = "",
) -> None:
    """Best effort, always. A failed heartbeat must never change a decision.

    Deliberately swallows everything: this is an observability signal, and a
    promoter that skipped a promotion because it could not write a diagnostic
    would be a far worse bug than a missing diagnostic.

    **Now carries this node's clock offset against the store**, because on a
    COLD standby the promoter is the only process running -- Home Assistant is
    deliberately stopped there, so `backend.register_node` never runs and that
    node never appears in the registry at all. The consequence was that
    `cluster_members` read 1 on a healthy two-node cold cluster and 1 on a
    broken one, and clock skew -- which needs two offsets -- could never be
    computed. ADR-009 named the promoter as "the only possible reporter" and
    then reported only liveness.

    Offset measured exactly as `backend.register_node` does: around a `TIME`
    call, taking the midpoint of the two local readings, so the error is
    bounded by half the round trip rather than all of it. Both nodes compare
    themselves to the same third party; the difference of the offsets is the
    skew.

    A store too old to answer `TIME`, or any failure measuring it, still
    writes a heartbeat -- liveness without an offset is strictly better than
    no heartbeat, and the reader treats a missing offset as unknown rather
    than as zero.
    """
    payload: str
    try:
        before = time.time()
        seconds, micros = client.time()
        after = time.time()
        server = float(seconds) + float(micros) / 1_000_000
        payload = json.dumps(
            {
                "node_id": node_id,
                "offset_s": round((before + after) / 2 - server, 3),
                "bundle_version": bundle_version,
                "build": build,
                "at": datetime.now(UTC).isoformat(),
            }
        )
    except Exception:  # noqa: BLE001 - an unmeasurable clock is not a dead node
        payload = json.dumps(
            {
                "node_id": node_id,
                "bundle_version": bundle_version,
                "build": build,
                "at": datetime.now(UTC).isoformat(),
            }
        )
    try:
        client.eval(HEARTBEAT_SCRIPT, [key], [payload, str(ttl_ms)])
    except Exception:  # noqa: BLE001 - see docstring
        pass


def container_is_returning(
    inspect: Callable[[], dict[str, Any] | None],
    *,
    now: float | None = None,
    started_within: float = RETURNING_STARTED_WITHIN_SECONDS,
) -> tuple[bool, str]:
    """Is Home Assistant *coming back*, as opposed to simply not answering?

    Returns `(returning, reason)`. The reason is carried into the log line and
    the operator surface, because "no failover yet" and "no failover ever" look
    identical from outside and the difference is the whole explanation
    (ADR-008 §3: a message may not assert a fact the code did not establish).

    Three signals, and deliberately **not** a fourth. An increasing restart
    count means a crash loop, and a crash loop is precisely when the peer
    *should* take over -- treating it as "coming back" would build the mode
    this must never have, where failover silently never happens.

    This does not weaken D3. A wedged-but-running Home Assistant reports
    `Restarting == false` with an old `StartedAt`, so it still demotes on the
    base grace. ADR-006 rejected `docker inspect` as a *replacement* for the
    HTTP probe, which was right; this uses it only to tell "down and coming
    back" from "down".

    `inspect` returning `None` -- no Docker, no such container, a CLI that is
    not there -- means **no extension**, which is the pre-existing behaviour on
    every platform that cannot answer the question.
    """
    state = inspect()
    if not state:
        return False, ""
    if state.get("Restarting") is True:
        return True, "container is restarting"
    if state.get("ExitCode") == HA_RESTART_EXIT_CODE and state.get("Running") is not True:
        return True, f"container exited {HA_RESTART_EXIT_CODE} (Home Assistant asked to restart)"
    started = state.get("StartedAtEpoch")
    if isinstance(started, (int, float)) and started > 0:
        age = (time.time() if now is None else now) - started
        if 0 <= age < started_within:
            return True, f"container started {age:.0f}s ago and is still booting"
    return False, ""


def _probe_ha(url: str, timeout: float) -> bool:
    """Is Home Assistant's own HTTP API answering (design D3)?

    No credentials, on purpose: `GET /api/` returns 401 without a token, and
    that 401 IS proof the server is up and answering. So *any* response
    counts as alive, including an error one -- only a connection that never
    got a response at all counts as dead.

    Getting the discrimination backwards here is the one way this function
    can fail dangerously. `HTTPError` (any 4xx/5xx, the 401 included) is a
    subclass of `URLError`, so it MUST be caught first, or the 401 that
    proves Home Assistant is alive would be read as the same "silent" case a
    genuinely dead server produces -- and every renewal would be refused on
    a perfectly healthy leader.

    `except Exception: return False` -- deliberately broad, and deliberately
    NOT narrowed to `(URLError, TimeoutError)`. Verified against a real
    socket: a listener speaking non-HTTP on this port (Home Assistant with
    `http: ssl_certificate:` set, probed with a plain `http://` URL --
    `bundle.py`'s `_promoter_ha_url` builds exactly that) raises
    `http.client.BadStatusLine`, which is neither a `URLError` nor an
    `OSError` -- it would escape this function AND `run()`'s own
    `(ValkeyError, OSError)` boundary as a bare traceback, aborting the
    whole tick before either renewal or demotion. That is worse than a
    stale lease: the old leader never demotes -- its containers and
    firewall rules stay up -- while the standby eventually takes the lease
    on TTL expiry alone. Two masters, and the exact failure D3 exists to
    close, reopened by D3's own code. `ConnectionResetError` (accept-then-
    close) IS an `OSError`, so it would have been swallowed by `run()`'s
    boundary anyway -- but with the same effect, since arriving there means
    the tick aborts before `decide()` ever runs, not that it demotes.
    Every failure of this function means exactly one thing -- "Home
    Assistant answered nothing useful" -- and the whole contract this
    function makes to its caller is a plain bool. Never re-narrow this to a
    specific exception list; the next transport surprise will not be on it
    either.
    """
    try:
        urllib.request.urlopen(url, timeout=timeout)
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False
    return True


#: How long after becoming BACKUP a still-running container is none of our
#: business.
#:
#: `notify_backup.sh` writes BACKUP *first* and only then runs
#: `docker stop -t 120`, so for up to two minutes a demotion in progress looks
#: exactly like the fault below. 180s clears that with margin. Measured from
#: the state file's mtime, not this process's start, so restarting the promoter
#: cannot reset the clock -- the same discipline `_recently_touched`'s other
#: two callers use.
BACKUP_SERVING_GRACE_SECONDS = 180.0


def _backup_is_serving(
    *,
    previous: str,
    holds_lease: bool,
    reconcile: bool,
    inspect_container: Callable[[], dict[str, Any] | None] | None,
    state_path: pathlib.Path,
    grace: float = BACKUP_SERVING_GRACE_SECONDS,
) -> bool:
    """Is this node calling itself BACKUP while still serving Home Assistant?

    🚨 **The state nothing could see, and the second half of GOTCHAS 29.**

    `decide()` acts on a *change*. After a reboot under a maintenance hold the
    state file is reset to `BACKUP` by `systemd-tmpfiles` (it lives on tmpfs)
    while `unless-stopped` brings the container back -- so `previous` is
    `BACKUP`, the lease is the peer's, and there is no change left to act on.
    The demotion that would have run `docker stop` never ran, and clearing the
    hold does not help, because clearing a hold does not create a transition.
    Two live instances, indefinitely, with every check green.

    `BACKUP`-but-serving is a third state in a check that only ever had two.

    **Four conditions, and every one of them is load-bearing:**

    * `reconcile` -- **cold topology only.** In the warm model a standby runs
      Home Assistant continuously; that is what warm *means*. Firing here would
      stop the standby's house on every warm install, turning a fix into the
      outage. This flag is set by `bundle.py` from the deployment's own
      topology, never inferred.
    * `previous == "BACKUP"` -- we already believe we are the standby.
    * `not holds_lease` -- we are not the leader and not about to become one.
      Checked after the lease call, never before: a node that is taking the
      lease this tick is promoting, and its container *should* be running.
    * the state file is not fresh -- `notify_backup.sh` writes BACKUP before
      `docker stop -t 120`, so a demotion in flight is indistinguishable from
      this fault for up to two minutes. The grace is what tells them apart.

    An operator who wants Home Assistant up on the standby deliberately has the
    maintenance hold, which returns long before this is reached. That is the
    escape hatch, and it is the one they already know.
    """
    if not reconcile or previous != "BACKUP" or holds_lease:
        return False
    if inspect_container is None:
        # No Docker, no such container, bare metal, Core. Absence of an answer
        # is not evidence of a fault -- ADR-006 makes the same call about
        # `inspect` returning None, and inventing a demotion from a question we
        # could not ask is how a fix becomes an outage.
        return False
    if _recently_touched(state_path, grace):
        return False
    try:
        info = inspect_container()
    except Exception:  # noqa: BLE001 -- an unanswerable question is not a fault
        return False
    if not info:
        return False
    # 🚨 FLAT, not nested. `_docker_inspector` shells out with a `--format`
    # template and hands back {"Restarting", "Running", "ExitCode",
    # "StartedAtEpoch"} -- it is NOT raw `docker inspect` JSON, so there is no
    # "State" wrapper. `container_is_returning` reads it the same way.
    #
    # This was written as `(info.get("State") or {}).get("Running")`, which
    # evaluates to bool(None) -- FALSE, always. The reconcile was dead code and
    # shipped that way (2026-09-20 → 22). Every unit test passed, because the
    # test's fake returned the nested shape the code expected rather than the
    # shape the real inspector produces: the unfaithful-fake failure of
    # GOTCHAS 8, in the one branch whose whole job is to stop a second live
    # Home Assistant.
    #
    # Only a run on real hardware found it. See `test_the_fake_inspector_
    # matches the real one` -- a contract test now pins the two together.
    return info.get("Running") is True


def _recently_touched(path: pathlib.Path, window_seconds: float) -> bool:
    """True until `window_seconds` after `path`'s mtime.

    Shared by two unrelated timers that both need "has it been less than N
    seconds since this file was last written", measured from the file
    itself rather than this process's own start time so restarting the
    promoter never resets either clock: the D3 boot-grace window
    (`state_path`, `DEFAULT_PROBE_GRACE_SECONDS`) and the M3 release
    hold-down (the holddown marker, `DEFAULT_RELEASE_HOLDDOWN_SECONDS`).
    """
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        # No file, or it vanished underneath us: nothing to measure from, so
        # there is nothing to protect. Treat as expired rather than silently
        # granting an unbounded window -- for grace, that would mean never
        # probing at all; for the hold-down, a take that can never happen.
        return False
    return age < window_seconds


def _mark_force_used(force_path: pathlib.Path, node_id: str, skipped: Sequence[str] = ()) -> None:
    """Record who *first* bypassed the split-brain guard, and when.

    Written once, not on every tick the override stays in place: the marker's
    forensic purpose is "when did this bypass begin", and rewriting it on
    every renewal would leave only the most recent tick's timestamp, which
    answers a different question. `with_name`, not `with_suffix` -- the
    latter *replaces* an existing suffix, so a force file an operator names
    with a dot in it (`force.master`, say) would otherwise produce a marker
    named `force.used` instead of `force.master.used`.

    A guard skip is a bypass of its own, so it gets a line even when a plain
    force was recorded earlier -- once per set of guards, for the same reason.
    """
    used = force_path.with_name(force_path.name + ".used")
    suffix = f" skipped: {' '.join(skipped)}" if skipped else ""
    if used.exists() and (
        not skipped
        or any(
            line.endswith(suffix)
            for line in used.read_text(encoding="utf-8", errors="replace").splitlines()
        )
    ):
        return
    stamp = datetime.now(tz=UTC).isoformat()
    with used.open("a", encoding="utf-8") as handle:
        handle.write(f"{node_id} {stamp}{suffix}\n")


def _require_identity(value: str, flag: str) -> str:
    """Guard against an unset generator variable reaching Valkey as `""`.

    A blank `--node-id` or `--namespace` is not a usage error a human is
    likely to make by hand; it is what an interpolated-but-unset template
    variable looks like. Two nodes each presenting `""` would both renew the
    *same* lease and both believe they lead -- the identity collision that
    cost this project a day. `PromoterError`, not a bare return: this is
    exactly the promoter's own configuration refusal the class exists for.
    """
    if not value.strip():
        raise PromoterError(f"{flag} must not be empty")
    return value


#: Marker the integration writes into a hold it set itself, so that an
#: automatic hold and an operator's hold are distinguishable. An operator's
#: hold is indefinite and must stay that way; only an automatic one expires.
AUTO_HOLD_MARKER = "cluster_state_sync:auto-hold"


def _hold_key(namespace: str) -> str:
    """Mirrors `const.hold_key` -- the CLUSTER-WIDE maintenance hold.

    Repeated rather than imported for the same reason `_leader_key` is
    (ADR-005): this file is emitted as standalone text onto a host with no
    `custom_components` on its path, and `const.py` imports voluptuous.

    🚨 **This node is the reason the key exists.** On a cold standby the
    promoter is the ONLY part of this system running -- Home Assistant is
    deliberately stopped -- so a hold raised on the peer's dashboard can reach
    this node by no other route. Before this key, it could not, and the
    standby promoted straight through a hold the operator had correctly set
    (GOTCHAS 29).

    `test_promoter_keys.py` fails if this and `const.hold_key` diverge.
    """
    return f"ha:cluster_state_sync:{namespace}:hold"


def _hold_origin(text: str) -> str | None:
    """Which node raised this hold, mirroring `hold.hold_origin`.

    None when it did not say -- a hold set by `touch`, or by any version from
    before the origin line existed. Callers report "unknown" rather than
    naming a node they are guessing at.
    """
    for line in text.splitlines():
        if line.strip().lower().startswith("origin:"):
            return line.strip()[len("origin:") :].strip() or None
    return None


def _text_is_expired(text: str) -> tuple[bool, str | None]:
    """Has a self-expiring hold outlived its deadline?

    🚨 The expiry has to live HERE, not in the integration that set it.

    An automatic hold exists to cover Home Assistant restarting. If Home
    Assistant never comes back, the thing that set the hold is gone -- so
    nothing inside it can ever clear it, and a cluster would sit held forever
    on a dead node. The promoter is the only participant still running, which
    makes it the only place the deadline can be enforced.

    A hold with no `expires:` line never expires. That is the operator's hold
    and the behaviour it has always had: a person said "not yet", and only a
    person says otherwise.

    An unparseable or absent deadline is treated as NO expiry, deliberately.
    Guessing that a malformed hold has lapsed would resume failover during
    exactly the maintenance somebody asked us to sit out.

    Takes text, not a path, so the local file and the cluster-wide key are
    judged by ONE parser. Two would drift, and the half that drifted would be
    the half nobody was watching.
    """
    for line in text.splitlines():
        if not line.lower().startswith("expires:"):
            continue
        stamp = line.split(":", 1)[1].strip()
        try:
            deadline = datetime.fromisoformat(stamp)
        except ValueError:
            return False, None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        return now > deadline, stamp
    return False, None


def _hold_is_expired(hold_path: pathlib.Path) -> tuple[bool, str | None]:
    """`_text_is_expired` for the local flag file. Unreadable reads as no expiry."""
    try:
        return _text_is_expired(hold_path.read_text(encoding="utf-8"))
    except OSError:
        return False, None


def _read_cluster_hold(client: Any, namespace: str) -> str | None:
    """The cluster-wide hold's text, or None when there is no hold.

    Raises when it could not be read. This used to answer None then too, on the
    argument that a promoter that cannot reach Valkey cannot take the lease
    either. A store can refuse this one command (`-LOADING`, `-NOPERM`) and answer
    the next, and that tick took a free lease straight through a hold.
    """
    value = client.get(_hold_key(namespace))
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _holddown_path(state_path: pathlib.Path) -> pathlib.Path:
    """Where M3's release hold-down marker lives, by default.

    A sibling of `state_path` -- the same `/run/cluster-sync/` directory
    `vrrp-state` and `force-master` already live in -- rather than a
    brand-new CLI flag: it is this node's own record of its own recent
    release, not something an operator needs to point anywhere else.
    """
    return state_path.with_name("release-holddown")


def _docker_inspector(container: str) -> Callable[[], dict[str, Any] | None]:
    """Ask Docker for the container's state, or `None` if it cannot be asked.

    `None` on *any* failure -- no docker, no such container, malformed output --
    because the caller treats "cannot answer" as "no extension", which is the
    flat pre-adaptive behaviour and the safe direction. A promoter that refuses
    to demote because a CLI is missing would be worse than one that demotes
    early.

    Deliberately shells out rather than importing a Docker SDK: this file is
    emitted as text onto a host with nothing installed but `python3` (ADR-005).
    """

    def inspect() -> dict[str, Any] | None:
        try:
            out = subprocess.run(  # noqa: S603
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{.State.Restarting}} {{.State.Running}} "
                    "{{.State.ExitCode}} {{.State.StartedAt}}",
                    container,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0:
            return None
        parts = out.stdout.split()
        if len(parts) < 4:
            return None
        started = 0.0
        try:
            started = datetime.fromisoformat(parts[3].replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
        return {
            "Restarting": parts[0] == "true",
            "Running": parts[1] == "true",
            "ExitCode": int(parts[2]) if parts[2].lstrip("-").isdigit() else None,
            "StartedAtEpoch": started,
        }

    return inspect


def _grace_extended(
    *,
    state_path: pathlib.Path,
    base_grace: float,
    probe_grace: float,
    inspect_container: Callable[[], dict[str, Any] | None] | None,
    reason_path: pathlib.Path | None,
) -> bool:
    """Should the base grace be extended because Home Assistant is returning?

    Called only once the base grace has expired and the probe has already
    failed, so it can afford a `docker inspect`; on the happy path it never
    runs at all.

    🚨 **The cap is the point.** Extension stops at `probe_grace` no matter what
    the container says, so a crash loop -- which signals "restarting" forever --
    demotes on schedule. Without this the adaptive path would create the one
    mode TODO explicitly forbids: a failover that silently never happens.
    """
    if inspect_container is None:
        return False
    # Past the ceiling: no signal may extend further.
    if not _recently_touched(state_path, probe_grace):
        _write_reason(reason_path, "")
        return False
    try:
        returning, reason = container_is_returning(inspect_container)
    except Exception:  # noqa: BLE001 - a broken inspector must not block demotion
        return False
    if not returning:
        _write_reason(reason_path, "")
        return False
    print(
        f"cluster promoter: probe failed and the {base_grace:.0f}s base grace has "
        f"expired, but NOT demoting yet -- {reason}. Extending to the full "
        f"{probe_grace:.0f}s, after which this node demotes regardless.",
        file=sys.stderr,
    )
    _write_reason(reason_path, reason)
    return True


def _write_reason(path: pathlib.Path | None, reason: str) -> None:
    """Publish why a demotion is being deferred, for the operator surface.

    Best effort by design: this is an explanation, and failing to write an
    explanation must never change what the promoter does.
    """
    if path is None:
        return
    try:
        if reason:
            path.write_text(reason + "\n", encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def run(
    client: Any,
    *,
    namespace: str,
    node_id: str,
    ttl: int,
    state_path: pathlib.Path,
    install_dir: pathlib.Path,
    force_path: pathlib.Path,
    runner: Callable[[list[str]], int],
    ha_url: str = DEFAULT_HA_URL,
    probe_grace: float = DEFAULT_PROBE_GRACE_SECONDS,
    probe: Callable[[str, float], bool] | None = None,
    holddown_path: pathlib.Path | None = None,
    release_holddown: float = DEFAULT_RELEASE_HOLDDOWN_SECONDS,
    hold_path: pathlib.Path | None = None,
    handover_path: pathlib.Path | None = None,
    base_grace: float = DEFAULT_BASE_GRACE_SECONDS,
    heartbeat_ttl_ms: int = 60_000,
    inspect_container: Callable[[], dict[str, Any] | None] | None = None,
    grace_reason_path: pathlib.Path | None = None,
    reconcile_backup: bool = False,
    bundle_version: str = "",
    presence_path: pathlib.Path | None = None,
    local_ha_version: Callable[[], str | None] | None = None,
    running_ha_version: Callable[[], str | None] | None = None,
) -> int:
    """One tick: take or renew the lease, and act only on a change of it.

    `except (ValkeyError, OSError)` — deliberately not `except Exception`.
    `ValkeyError` is the whole Valkey client's failure boundary (`RespError`
    subclasses it, and `resp.py` already wraps every socket, TLS, DNS,
    timeout and malformed-reply failure into one of the two); `OSError`
    covers this function's own file work. A bare `except Exception` would
    let a programming error keep this timer green while nothing is ever
    promoted — a log line the only symptom, which is exactly the incident
    this project exists because of.

    Note this boundary is not as clean as that description makes it sound:
    `urllib.error.URLError` -- the probe's own connection-refused/DNS-failure
    exception -- IS an `OSError` by inheritance (`URLError.__mro__` runs
    straight through it), so a probe failure that reached here would be
    silently folded into "this function's own file work" rather than
    reported as what it actually is. That is exactly why `_probe_ha` must
    never let anything escape it at all (see its own docstring): a probe
    failure has to flow through `decide()`'s ordinary release-then-demote
    path, not abort the tick here before `decide()` ever runs -- aborting
    here would demote nobody, since the old leader never gets the chance to
    write BACKUP, while the lease it stopped renewing quietly expires out
    from under it.

    `probe` defaults to `_probe_ha` (a real HTTP call) when omitted -- safe
    here only because the asymmetry below means it is never reached unless
    `previous` is already `"MASTER"` *and* the grace window has expired, and
    no test drives that combination without supplying a fake. Anything that
    did would hit the test harness's real-socket block, loudly, rather than
    quietly reaching a network.
    """
    try:
        previous = read_state(state_path)

        key = _leader_key(namespace)
        # Before anything can decide to return early, say that this promoter is
        # alive. Placed first deliberately: every branch below can exit, and a
        # heartbeat that only fires on the happy path would go quiet for the
        # very states an operator most needs to see -- a held-down node, a node
        # in maintenance hold, a node whose probe is failing.
        _beat(
            client,
            _promoter_key(namespace, node_id),
            heartbeat_ttl_ms,
            node_id,
            bundle_version,
            _bundle_fingerprint(install_dir),
        )
        holddown = holddown_path if holddown_path is not None else _holddown_path(state_path)

        # Either half suspends failover here, and the asymmetry is the point:
        # in the cold model only ONE node is running Home Assistant, so the
        # dashboard the operator reaches is necessarily the only one there is.
        # A hold set from it must bind the peer -- and the peer's promoter, the
        # only thing running there, is the reader that has to see it.
        local_held = hold_path is not None and hold_path.is_file()
        if local_held:
            assert hold_path is not None  # narrowed by `local_held`
            expired, deadline = _hold_is_expired(hold_path)
            if expired:
                # Say it plainly. A hold that lapses silently looks identical
                # to one that was never set, and the difference matters if the
                # node it was covering is the one that never came back.
                print(
                    f"cluster promoter: the maintenance hold expired at {deadline} "
                    "and is being ignored. It was set automatically to cover a "
                    "restart; Home Assistant has not returned, so failover is "
                    "live again.",
                    file=sys.stderr,
                )
                local_held = False

        # Unreadable is not "not held", and it is not "held" either: it stops this
        # node taking a lease, and stops nothing a leader already has.
        hold_error: Exception | None = None
        try:
            cluster_text = _read_cluster_hold(client, namespace)
        except Exception as err:  # noqa: BLE001 -- whatever it was, nothing was read
            cluster_text, hold_error = None, err
        cluster_held = cluster_text is not None
        if cluster_held:
            assert cluster_text is not None  # narrowed by `cluster_held`
            expired, deadline = _text_is_expired(cluster_text)
            if expired:
                # The key carries a TTL too, so this is the belt to that
                # braces: it catches a deadline that has passed while the TTL
                # has not, which is what a clock skew between the node that
                # set it and this one looks like.
                print(
                    f"cluster promoter: the CLUSTER-WIDE maintenance hold expired at "
                    f"{deadline} and is being ignored.",
                    file=sys.stderr,
                )
                cluster_held = False

        held = local_held or cluster_held
        # Read ONCE, before the hold check it can lift, and compared again after
        # the guards. They ask docker, which takes seconds; an operator's `rm` in
        # that window would otherwise leave a tick that got past the hold because
        # it was forced and then made an ORDINARY take that nobody forced.
        force_text = _read_force(force_path)
        forced = force_text is not None
        if held and not forced:
            # Maintenance hold (hold.py). Renew what we have, never take what
            # is free, and never demote. Two branches collapse into one here
            # because the same file answers both questions: on the leader this
            # keeps the lease alive across a planned restart, so it never comes
            # free at all; on the standby it declines a lease that came free
            # anyway -- during planned work "free" usually means the peer is
            # mid-restart rather than dead.
            #
            # `force-master` still wins. The hold is the operator saying "not
            # yet"; force-master is the operator saying "now, I have checked".
            # An override that the hold could veto would be no override.
            result = client.eval(RENEW_ONLY_SCRIPT, [key], [node_id, lease_ttl_ms(ttl)])
            holds_lease = bool(result)
            # Say WHERE the hold came from, and how far it reaches. The old
            # message said "Failover is SUSPENDED" for what was only ever a
            # node-local fact, which read as a cluster-wide guarantee it could
            # not give -- and an operator who believed it rebooted the leader
            # (GOTCHAS 29). Scope first, then origin, then where to clear it.
            if cluster_held:
                origin = _hold_origin(cluster_text or "") or "an unnamed node"
                whose = "by this node" if origin == node_id else f"by {origin}"
                scope = (
                    f"CLUSTER-WIDE maintenance hold, set {whose} -- failover is "
                    f"suspended on EVERY node until it is cleared"
                )
            elif hold_error is not None:
                scope = (
                    f"LOCAL maintenance hold ({hold_path}) -- this node is held. Whether the "
                    f"PEER is held is not known: the CLUSTER-WIDE hold could not be read "
                    f"({hold_error})"
                )
            else:
                # Names the GAP, not the scope. The previous wording -- "the peer
                # is unaffected and may still promote" -- was accurate and was
                # read as reassurance by an operator working at speed
                # (homelab-32, 2026-10-02), who took "LOCAL" as a statement about
                # blast radius rather than about coverage.
                #
                # So say the condition and the timescale instead of the category.
                # "May still promote" is a possibility; "the lease lapses in Ns
                # and the peer takes it" is a mechanism somebody can act on.
                scope = (
                    f"LOCAL maintenance hold ({hold_path}) -- this node is held, the "
                    f"PEER IS NOT. Nothing stops it promoting if this node's promoter "
                    f"stops: the lease would lapse {ttl}s later and the peer would take "
                    f"it. Use cluster-hold.sh for a hold that binds both"
                )
            print(
                f"cluster promoter: {scope}. "
                f"{'Renewed' if holds_lease else 'Not holding'} the lease, taking no action.",
            )
            if decide(holds_lease=holds_lease, previous=previous) is not None:
                # Deliberately not acted on. Say so, because a hold that
                # silently swallowed a real transition would look identical to
                # a healthy cluster right up until it mattered.
                print(
                    "cluster promoter: a leadership change is pending and is "
                    "being held; remove the hold to let it happen.",
                    file=sys.stderr,
                )
            return 0

        if hold_error is not None and not forced:
            print(
                f"cluster promoter: the CLUSTER-WIDE maintenance hold could not be read "
                f"({hold_error}), so there may be one. Until it can be read, a node that "
                f"is not leading takes no lease, and a leader renews but does not hand over "
                f"or stop a Home Assistant that is not answering.",
                file=sys.stderr,
            )
            if previous != "MASTER":
                # Renewing is not taking: after a reboot the state file is gone while
                # Home Assistant serves and holds the lease. Failed, not 0, because
                # this node cannot fail over until the hold can be read. Whether
                # Home Assistant runs here is not asked: that is a docker call.
                print(
                    "cluster promoter: taking no action, as under a hold. If Home Assistant is "
                    "running here as well, it is not stopped, even if a peer leads.",
                    file=sys.stderr,
                )
                client.eval(RENEW_ONLY_SCRIPT, [key], [node_id, lease_ttl_ms(ttl)])
                return 1

        # The two promotion guards (2026-11-16). Ahead of `force-master` ON
        # PURPOSE: force is the operator saying "the peer is gone", which is a
        # statement about the peer. These are statements about THIS node --
        # its image is a different Home Assistant, or it cannot see the disk
        # its hold flag lives on -- and the peer being gone makes neither
        # untrue. Decided 2026-12-26/27: a guard can be skipped, but only by its own
        # name written inside the force file (GUARD_SKIPS), and it is logged.
        #
        # They gate a TAKE and nothing else. `previous == "MASTER"` is a
        # renewal: a leader mid-upgrade briefly has an image that differs from
        # the version it last published, and judging a renewal by that would
        # demote the leader for upgrading.
        refusals, record, local = (
            _promotion_refusals(
                client,
                namespace=namespace,
                presence_path=presence_path,
                local_ha_version=local_ha_version,
            )
            if previous != "MASTER"
            else ({}, None, None)
        )
        skips = _guard_skips(force_text or "", force_path) if refusals else set()
        blocking = {name: why for name, why in refusals.items() if name not in skips}
        # What a refusal does next depends on who holds the lease, so ask. Only
        # once a guard has fired: the ordinary tick costs no extra round trip.
        holder: str | None = None
        holder_error: Exception | None = None
        if blocking:
            try:
                holder = client.get(key) or None
            except (ValkeyError, OSError) as err:
                holder_error = err
            if holder == node_id:
                # Not a take. After a reboot the state file is gone from tmpfs
                # while `unless-stopped` has Home Assistant serving and its
                # integration holding the lease; nothing is being started, so
                # there is nothing here to prevent.
                blocking = {}

        if forced and _read_force(force_path) != force_text:
            print(
                f"cluster promoter: {force_path} was changed or removed while this tick "
                "was checking; taking no action this tick.",
                file=sys.stderr,
            )
            return 0

        if blocking:
            # A store that cannot say who holds the lease fails the tick, as the
            # lease call itself would. A forced one prints the refusal first: an
            # operator taking over with the store down needs to see which option
            # is missing, not just "cannot reach Valkey".
            if holder_error is not None and not forced:
                raise holder_error
            running: bool | None = None
            if holder is None and holder_error is None and inspect_container is not None:
                # Only to say so. "Nobody leads" reads very differently on the
                # node that is serving, and the message must not guess.
                running = (inspect_container() or {}).get("Running")
            running_version = running_ha_version() if running and running_ha_version else None
            print(
                _refusal_message(
                    refusals=refusals,
                    blocking=blocking,
                    record=record,
                    holder=holder,
                    holder_unknown=holder_error is not None,
                    node_id=node_id,
                    local=local,
                    running=running,
                    running_version=running_version,
                    forced=forced,
                    force_path=force_path,
                ),
                file=sys.stderr,
            )
            if holder_error is not None:
                raise holder_error
            if holder is None:
                # Nobody leads, so a Home Assistant running here may be the only
                # one there is. Everything below that could stop it -- the
                # unknown-state demotion, the cold-standby reconcile -- exists
                # for a SECOND live instance, and without a leader there is none.
                return 0
            if held or hold_error is not None:
                # Only the force file got this tick past the hold, and what it
                # asked for was refused. What is left is the hold: no demotion.
                return 0
            # A peer leads. Falls through to `decide()` and the cold-standby
            # reconcile, exactly as a declined lease would: a second live
            # instance here must still be stopped.
            holds_lease = False
        elif forced:
            # D2's override. holds_lease is forced True unconditionally: the
            # whole point of the override is to promote when Valkey itself
            # may be unreachable, so the decision must never depend on
            # consulting the lease.
            #
            # It must still WRITE the lease, best-effort. Skipping the
            # consult but leaving the old key standing opens exactly the
            # split-brain the lease exists to prevent: this node promotes by
            # fiat while the key it never touched keeps counting down, and
            # whoever legitimately takes it next -- the repaired peer,
            # typically -- believes it leads too, by a different mechanism.
            # Claiming it here means a healthy or later-recovered peer's own
            # renewal is refused and it demotes, converging on one master.
            try:
                client.eval(FORCE_SCRIPT, [key], [node_id, lease_ttl_ms(ttl)])
            except ValkeyError as err:
                # Best-effort on purpose: this override exists precisely for
                # when Valkey cannot be reached, so a failed write must not
                # block the promotion it was invoked to force.
                print(
                    f"cluster promoter: could not claim the lease under force-master: {err}",
                    file=sys.stderr,
                )
            holds_lease = True
            if hold_error is not None:
                print(
                    f"cluster promoter: force-master is OVERRIDING a CLUSTER-WIDE maintenance "
                    f"hold that could not be read ({hold_error}); there may be one.",
                    file=sys.stderr,
                )
            skipped = [name for name in refusals if name in skips]
            for name in skipped:
                print(
                    f"cluster promoter: force-master is SKIPPING a promotion guard "
                    f"({name}): {refusals[name]}.",
                    file=sys.stderr,
                )
            _mark_force_used(force_path, node_id, skipped)
        elif (
            previous == "MASTER"
            and hold_error is None  # the peer may be held, and then nobody would lead
            and handover_path is not None
            and handover_path.is_file()
        ):
            # An operator asked, from the dashboard, for this node to hand the
            # cluster over. Placed BEFORE the D3 probe branch on purpose: a
            # deliberate handover must not depend on Home Assistant being
            # unwell, and it is the one release that happens while everything
            # is working perfectly.
            #
            # The request is consumed here rather than left for the next tick.
            # A hold is a state you are in; a handover is an event that happens
            # once, and a request that survived its own execution would hand
            # the cluster over again on the very next tick.
            reason = "requested"
            try:
                reason = handover_path.read_text(encoding="utf-8").strip() or reason
            except OSError:
                pass
            print(
                f"cluster promoter: HANDING OVER on request ({reason}). Releasing "
                f"the lease so the peer can promote, and stopping Home Assistant "
                f"here. This node will refuse to take the lease back for "
                f"{release_holddown:.0f}s (clear it with --adopt).",
                file=sys.stderr,
            )
            client.eval(RELEASE_SCRIPT, [key], [node_id])
            holds_lease = False
            # Same hold-down as a probe-driven release, and for the same
            # reason: without it this node takes back on its very next tick
            # the lease it was just asked to give away.
            try:
                holddown.touch()
            except OSError:
                pass
            # Consumed last: if anything above raised, the request survives and
            # the operator's intent is not silently lost.
            try:
                handover_path.unlink()
            except OSError:
                pass
        elif (
            previous == "MASTER"
            and hold_error is None  # a planned restart under a hold looks like this too
            and not _recently_touched(state_path, base_grace)
            and not (probe if probe is not None else _probe_ha)(ha_url, PROBE_TIMEOUT_SECONDS)
            and not _grace_extended(
                state_path=state_path,
                base_grace=base_grace,
                probe_grace=probe_grace,
                inspect_container=inspect_container,
                reason_path=grace_reason_path,
            )
        ):
            # D3. The probe gates RENEWAL only, never taking -- this whole
            # branch is reachable only when we already believe we hold the
            # lease. A standby's `previous != "MASTER"` never evaluates the
            # probe at all (short-circuited above), because taking a free
            # lease is what starts Home Assistant in the first place; gating
            # that on Home Assistant already answering would mean a standby
            # could never promote.
            #
            # A leader that has stopped answering HTTP releases rather than
            # merely letting the lease lapse, so the standby can promote on
            # ITS very next tick instead of waiting out the remaining TTL.
            # No try/except here, unlike the force branch above: this is the
            # same fail-closed posture as the ordinary renewal below --
            # Valkey being unreachable while trying to release must fail the
            # whole tick loudly, not be treated as "released, so demote"
            # while the key might still be ours.
            # Say so. This is the most consequential thing the promoter does
            # -- it drops the lease and `notify_backup.sh` then stops Home
            # Assistant -- and until 2026-09-05 it did it in total silence.
            # Reconstructing the 2026-09-04 flap meant inferring releases from
            # a container's exit code and one line in notify_backup.sh, hours
            # after the fact. Every other branch says what it did; this one
            # matters more than any of them.
            print(
                f"cluster promoter: RELEASING the lease -- {ha_url} did not "
                f"answer within {PROBE_TIMEOUT_SECONDS}s and the "
                f"{probe_grace:.0f}s post-promotion grace has expired. "
                f"Demoting and stopping Home Assistant; the peer may now "
                f"promote. This node will refuse to take the lease back for "
                f"{release_holddown:.0f}s (clear it with --adopt once repaired).",
                file=sys.stderr,
            )
            client.eval(RELEASE_SCRIPT, [key], [node_id])
            holds_lease = False
            # M3. Recorded so THIS node's own next tick refuses to take the
            # lease straight back -- see the hold-down elif below. Best-
            # effort, deliberately outside any try/except: the release above
            # already happened (or the tick already failed and returned), so
            # a holddown write failing here must not turn a successful
            # release into a failed tick.
            try:
                holddown.touch()
            except OSError:
                pass
        elif previous != "MASTER" and _recently_touched(holddown, release_holddown):
            # NO PROBE HERE, deliberately. An earlier version cleared the
            # hold-down once the probe answered again, reasoning that a healthy
            # node should not be kept out. That was wrong twice over.
            #
            # It is unreachable exactly when it matters. A cold standby's Home
            # Assistant is *deliberately stopped* (`notify_backup.sh` runs
            # `docker stop`), so its probe can never succeed, so the escape
            # hatch never opens for the node that most needs it. Measured on
            # 2026-09-04: node-b sat BACKUP for 901 seconds with its peer
            # down, then promoted on its own the instant the window expired.
            #
            # And it breaks D3's invariant -- *the probe gates renewal, never
            # taking* (see `run()`'s docstring and `_probe_ha`). Letting the
            # probe decide whether the hold-down blocks a take is the probe
            # gating a take, however indirectly.
            #
            # What clears a hold-down is time, or an operator: `--adopt`
            # removes the marker outright (see `adopt`), which is the
            # deliberate act the old probe branch was groping for.
            # M3's hold-down. Without this: release (above) writes BACKUP via
            # notify_backup.sh, this node's very next tick sees
            # `previous == "BACKUP"`, takes the lease it just freed, promotes
            # (notify_master.sh, docker start, the fileset swap), earns a
            # fresh D3 boot grace, fails its probe again once grace expires,
            # and releases again -- a perpetual cycle with the peer down,
            # worse than a plain restart loop because each promotion also
            # re-runs the fileset swap. Gated on `previous != "MASTER"`
            # specifically: this refuses only a TAKE, never a renewal, and
            # only this node's own recent release triggers it -- a lease
            # free for any other reason (first boot, the peer crashed) has
            # no holddown marker and is never blocked by this branch.
            #
            # Announced for the same reason as the release above: a node
            # sitting at BACKUP and not taking looks identical to a node that
            # simply has not noticed, and the difference is the whole
            # explanation.
            #
            # It does NOT say the lease is free, because this branch has not
            # looked. It fires on the hold-down marker and `previous` alone --
            # the peer may well have taken the lease already, and on
            # 2026-09-07 it had: this line printed "NOT taking the free lease"
            # on node-b while node-a demonstrably held it, which sent an
            # operator hunting a split-brain that did not exist. A log line
            # asserting a fact it never checked is the exact failure this
            # project keeps finding elsewhere; it does not get a pass here.
            age = time.time() - holddown.stat().st_mtime if holddown.exists() else 0.0
            print(
                f"cluster promoter: NOT attempting to take the lease -- this "
                f"node released it {age:.0f}s ago and is holding down for "
                f"{release_holddown:.0f}s to avoid a promote/fail/release "
                f"cycle. Whether the peer now holds it is not checked here; "
                f"`--adopt` reports the holder and clears this once Home "
                f"Assistant is healthy on this node.",
                file=sys.stderr,
            )
            holds_lease = False
        else:
            # Ordinary take-or-renew: a standby taking a free lease (with no
            # active hold-down), a freshly-promoted leader still inside its
            # boot grace, or an established leader whose probe just
            # answered. All three renew identically -- LEASE_SCRIPT's own
            # identity check is what makes "take" and "renew" the same call.
            # Reaching here past a hold-down means it EXPIRED (the elif above
            # is the only thing that reads it, and it refuses while the marker
            # is recent). Unlink the spent marker so the next tick does not
            # re-stat a file whose window has already passed.
            if previous != "MASTER" and holddown.exists():
                try:
                    holddown.unlink()
                except OSError:
                    pass
            result = client.eval(LEASE_SCRIPT, [key], [node_id, lease_ttl_ms(ttl)])
            holds_lease = bool(result)

        new_state = decide(holds_lease=holds_lease, previous=previous)
        if new_state is None:
            if not _backup_is_serving(
                previous=previous,
                holds_lease=holds_lease,
                reconcile=reconcile_backup,
                inspect_container=inspect_container,
                state_path=state_path,
            ):
                return 0
            # Force the demotion that never ran. Deliberately expressed as a
            # transition into BACKUP rather than a bespoke `docker stop`: it
            # then goes through the same tested path as every other demotion
            # -- notify_backup.sh, its post-stop hooks releasing the radios,
            # and the verification below that the state actually landed. A
            # second way to demote is a second thing to keep correct.
            print(
                "cluster promoter: this node reads BACKUP but Home Assistant is still "
                "SERVING, and the lease belongs elsewhere. A demotion did not happen -- "
                "typically a reboot under a maintenance hold, where the state file is "
                "reset on tmpfs while `unless-stopped` restores the container. Running "
                "the demotion now to stop a second live instance.",
                file=sys.stderr,
            )
            new_state = "BACKUP"

        # The lease call above must always happen before this, never after.
        # Checking (or requiring) the state directory first would let a live
        # MASTER whose /run/cluster-sync has gone missing return before ever
        # calling eval: it would stop renewing its lease without ever
        # discovering it lost it, the peer would legitimately take over, and
        # this node would never demote -- two masters, indefinitely, with no
        # way for this one to find out. Ensuring the directory here, only
        # once a transition has actually been decided, also mirrors what
        # notify_master.sh already does (`mkdir -p`, bundle.py): a directory
        # that merely does not exist yet is self-healing, not a permanent
        # refusal -- only a directory that genuinely cannot be created (its
        # path is blocked by a file, say) still fails closed below, and
        # having failed, still refuses to exec.
        state_path.parent.mkdir(parents=True, exist_ok=True)

        script = "notify_master.sh" if new_state == "MASTER" else "notify_backup.sh"
        cmd = [str(install_dir / script)]
        rc = runner(cmd)
        if rc != 0:
            print(f"cluster promoter: {cmd[0]} exited {rc}", file=sys.stderr)
            return rc

        # notify_master.sh's own write of vrrp-state is deliberately
        # non-fatal (bundle.py's _record_vrrp_state), so it can exit 0
        # without having actually recorded the transition -- e.g. a `/run`
        # that exists but is unwritable. Left unchecked, `previous` would
        # read the same stale value forever and every following tick would
        # call it a promotion again: the thrash the transition-only rule
        # exists to prevent, now silent because the script itself reported
        # success. This does not fix that loop, but it stops it being quiet.
        after = read_state(state_path)
        if after != new_state:
            print(
                f"cluster promoter: {cmd[0]} exited 0 but {state_path} reads "
                f"{after!r}, not {new_state!r}",
                file=sys.stderr,
            )
            return 1
        return 0
    except (ValkeyError, OSError) as err:
        print(f"cluster promoter: {err}", file=sys.stderr)
        return 1


def set_cluster_hold(
    client: ValkeyClient,
    *,
    namespace: str,
    node_id: str,
    reason: str,
) -> int:
    """Raise the cluster-wide hold. Non-zero if it did not land.

    🚨 **Reports failure loudly and exits non-zero.** Every other backend call
    in this file degrades quietly, because a missed heartbeat costs a
    diagnostic. This one is the opposite: an operator who is told the hold is
    set, and then reboots the leader, has been handed the exact accident the
    hold exists to prevent. `cluster-hold.sh` checks this exit code.

    No TTL: a hold raised by a person is indefinite by design, and only a
    person clears it. The integration's automatic holds carry their own
    `expires:` line and a matching key TTL -- set from there, not here.
    """
    body = f"{reason.strip()}\norigin: {node_id}\n" if reason.strip() else f"origin: {node_id}\n"
    try:
        client.set(_hold_key(namespace), body)
    except Exception as err:  # noqa: BLE001 -- reported, not swallowed
        print(
            f"cluster promoter: could NOT raise the cluster-wide hold ({err}). "
            "Treat failover as live on every node that has no local hold: fix the "
            "store, or run `cluster-hold.sh on` on both nodes, before doing anything. "
            "If the store was only slow, this hold may still arrive later.",
            file=sys.stderr,
        )
        return 1
    print(
        f"cluster promoter: CLUSTER-WIDE maintenance hold raised by {node_id}. "
        "Failover is suspended on every node until it is cleared."
    )
    return 0


def clear_cluster_hold(client: ValkeyClient, *, namespace: str) -> int:
    """Drop the cluster-wide hold, whichever node raised it.

    Deliberately not identity-checked, unlike the lease's release: the hold is
    a property of the cluster rather than a claim by one node, and an operator
    at the one running dashboard must be able to release a hold the peer set.
    """
    try:
        client.delete(_hold_key(namespace))
    except Exception as err:  # noqa: BLE001 -- reported, not swallowed
        print(
            f"cluster promoter: could NOT clear the cluster-wide hold ({err}). "
            "Failover may still be suspended on every node.",
            file=sys.stderr,
        )
        return 1
    print("cluster promoter: cluster-wide maintenance hold cleared. Failover is live again.")
    return 0


def show_cluster_hold(client: ValkeyClient, *, namespace: str) -> int:
    """Print the cluster-wide hold, or nothing. 0 if it was read, 1 if not.

    Nothing, not "none": `cluster-hold.sh status` tests the output for
    emptiness, and the exit code for whether the store was read at all. Held or
    not is no part of the exit code: the *caller* decides what a hold means for
    its own. `main()` also exits 1 when it cannot connect.
    """
    try:
        text = _read_cluster_hold(client, namespace)
    except Exception as err:  # noqa: BLE001 -- reported, not swallowed
        print(
            f"cluster promoter: could NOT read the cluster-wide hold ({err}). "
            "There may or may not be one.",
            file=sys.stderr,
        )
        return 1
    if not text:
        return 0
    reason = " ".join(
        line.strip()
        for line in text.splitlines()
        if not line.strip().lower().startswith(("origin:", "expires:"))
    ).strip()
    origin = _hold_origin(text) or "an unnamed node"
    print(f"set by {origin}: {reason or 'no reason given'}")
    return 0


def adopt(
    client: ValkeyClient,
    *,
    namespace: str,
    node_id: str,
    state_path: pathlib.Path,
) -> int:
    """Record the role this node already has, without acting on it.

    Arming the timer on a cluster that is already running is otherwise a
    promotion. `decide()` fires on a *change*, and a fresh install has no
    `vrrp-state` at all, so the very first tick reads `previous == ""`, treats
    the status quo as a transition into it, and runs the matching notify
    script. On the node that is already the leader that means
    `notify_master.sh`: a fileset swap and a device pre-flight that rewrites
    `.storage` underneath a Home Assistant which never stopped running. The
    install would break the thing it was installing.

    So `install.sh` seeds the file with this first, and the real first tick
    then sees no change and does nothing.

    Two properties make it safe to run against a live cluster:

    **It observes with `GET`; it never evaluates the lease script.** Taking the
    lease on a standby *is* the promotion this exists to avoid, and even a
    renewal on the leader would extend a TTL on the strength of an install
    step rather than a health check.

    **A lease nobody holds reads as BACKUP**, for the same reason `read_state`
    refuses to default to MASTER: a node that claims leadership because it
    could not establish otherwise is the split brain the design exists to
    prevent. If that leaves a genuinely-leaderless cluster seeded BACKUP
    everywhere, the first ordinary tick takes the lease and promotes properly,
    through the path that is tested.
    """
    try:
        holder = client.get(_leader_key(namespace))
        state = "MASTER" if holder == node_id else "BACKUP"

        # Same write discipline as `_record_vrrp_state` in bundle.py: the pull
        # timer reads this file on a schedule and can catch a write in
        # progress, and a torn value matches none of MASTER, BACKUP or FAULT.
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(f".adopt.{os.getpid()}")
        tmp.write_text(f"{state}\n", encoding="utf-8")
        tmp.replace(state_path)

        # Backdate it, or adopting grants a five-minute no-probe window.
        #
        # D3's grace is measured from this file's mtime: a node that has just
        # promoted renews without probing while Home Assistant boots. Adopt is
        # the opposite -- it records a state the node has been in, possibly for
        # weeks. Leaving a fresh mtime told the promoter this node had just
        # promoted, so it renewed the lease unconditionally for five minutes
        # after Home Assistant stopped. Measured: a failover that took 12
        # seconds when the state file was old sat at two minutes and counting
        # when `install.sh` had run shortly before.
        old = time.time() - _ADOPT_BACKDATE_SECONDS
        os.utime(state_path, (old, old))

        # Clear any hold-down. This is the operator's escape hatch, and the
        # only one: `run()` deliberately will not let the D3 probe open it
        # (see the hold-down branch), because a cold standby's Home Assistant
        # is stopped on purpose and its probe can never answer. Adopting is an
        # explicit human act against a cluster whose real state is being
        # re-read from Valkey, so a marker left by an earlier release is
        # exactly the stale thing adoption exists to clear.
        #
        # Best-effort, like the `touch()` that writes it: the state file above
        # is already committed, and failing to unlink a marker must not turn a
        # successful adopt into a failed install.
        try:
            _holddown_path(state_path).unlink()
        except OSError:
            pass
    except (ValkeyError, OSError) as err:
        # Same boundary as `run()`, and the same reason: install.sh must stop
        # rather than enable a timer whose first tick would then find no
        # seeded state and promote.
        print(f"cluster promoter: adopt failed: {err}", file=sys.stderr)
        return 1

    held_by = f"held by {holder!r}" if holder else "unheld"
    print(f"cluster promoter: adopted {state} ({state_path}); lease {held_by}")
    return 0


def _run_notify_script(cmd: list[str]) -> int:
    """The default `runner` passed to `run()`: exec with a hard ceiling.

    `check=False` -- a non-zero exit is `run()`'s own to interpret and log,
    not this function's to raise on. A timeout is different in kind: nothing
    downstream can interpret a process that never returned at all, so this
    is the one place that turns "never finished" into a return code, rather
    than letting the whole tick hang forever (see `NOTIFY_TIMEOUT_SECONDS`).
    """
    try:
        return subprocess.run(cmd, check=False, timeout=NOTIFY_TIMEOUT_SECONDS).returncode
    except subprocess.TimeoutExpired:
        print(
            f"cluster promoter: {cmd[0]} did not exit within "
            f"{NOTIFY_TIMEOUT_SECONDS}s -- treating as failed",
            file=sys.stderr,
        )
        return 1


#: On a forced tick: how long the store may take in all before the claim, connecting
#: included, and how long the claim may take in all, reconnecting included.
#: CONNECT_TIMEOUT_SECONDS bounds one socket call; TCP, TLS, AUTH, SELECT and the
#: command are five, and a name lookup has no limit at all.
#:
#: 6 + 6 + 10 (docker) + 120 (notify) = 142s, and systemd kills the unit at 150s.
#: Each is over CONNECT_TIMEOUT_SECONDS, so one stalled call still ends as itself.
FORCED_READS_SECONDS = 6.0
FORCED_CLAIM_SECONDS = 6.0


def _within(seconds: float, call: Callable[[], Any]) -> Any:
    """`call()`, or a ValkeyError once `seconds` have passed.

    A thread, because nothing else bounds a name lookup or a reply that arrives a
    byte at a time. One that overruns is abandoned: it is a daemon, and whatever
    connection it was using must not be used again.
    """
    done: list[Any] = []
    failed: list[BaseException] = []

    def work() -> None:
        try:
            done.append(call())
        except BaseException as err:  # noqa: BLE001 - re-raised in the caller
            failed.append(err)

    thread = threading.Thread(target=work, name="valkey", daemon=True)
    thread.start()
    thread.join(max(0.0, seconds))
    if failed:
        raise failed[0]
    if not done:
        raise _StoreTooSlow(f"no answer from Valkey within {seconds:.0f}s")
    return done[0]


class _ForcedStore:
    """The store, for a forced tick: once it fails to answer, only the claim asks again.

    A forced tick promotes with or without the store, so waiting for it only eats
    into the 150s systemd allows. The first failure answers for every later call:
    the heartbeat and hold reads shrug, and the version guard reads "unknown".

    Except FORCE_SCRIPT, always sent once more, on a new connection because the old
    one may hold a late reply (`ValkeyClient`). A stalled heartbeat must not cost
    the claim: a live peer keeps renewing a lease this node did not take, and both
    serve.

    Forced ticks only. An ordinary one cannot promote without the store: a stall
    fails it, deciding nothing, and the next tick starts afresh. A leader renewed
    30s ahead rides out one failed tick; after two in a row the lease expires at
    about the moment the third one renews it, and the peer may be first.
    """

    def __init__(self, connect: Callable[[], Any]) -> None:
        self._connect = connect
        self._client: Any = None
        self._err: ValkeyError | None = None
        self._left = FORCED_READS_SECONDS
        try:
            self._client = self._read(connect)
        except ValkeyError as err:
            self._err = err

    def _read(self, call: Callable[[], Any]) -> Any:
        """Spend from the one allowance. Not a deadline: docker runs in between."""
        started = time.monotonic()
        try:
            return _within(self._left, call)
        except _StoreTooSlow as err:
            raise _StoreTooSlow(
                f"the store was too slow (a forced tick allows it {FORCED_READS_SECONDS:.0f}s)"
            ) from err
        finally:
            self._left -= time.monotonic() - started

    def _claim(self, *args: Any) -> Any:
        if self._err is not None:
            self.close()
            self._client = self._connect()
        return self._client.eval(*args)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def call(*args: Any) -> Any:
            if name == "eval" and args[0] == FORCE_SCRIPT:
                return _within(FORCED_CLAIM_SECONDS, lambda: self._claim(*args))
            if self._err is not None:
                raise self._err
            try:
                return self._read(lambda: getattr(self._client, name)(*args))
            except ServerReplyError:
                raise  # an answer, and the connection is still good
            except ValkeyError as err:
                self._err = err
                raise

        return call

    def close(self) -> None:
        if self._client is not None:
            self._client.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis", required=True, help="host:port")
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--node-id", required=True)
    parser.add_argument(
        "--db",
        type=int,
        default=DEFAULT_DB,
        help="Valkey database the lease lives in (default: %(default)s)",
    )
    parser.add_argument("--username", default=None, help="Valkey ACL user, if the server has one")
    parser.add_argument("--tls", action="store_true", help="connect over TLS, with verification")
    parser.add_argument(
        "--tls-ca-file",
        default=None,
        help="CA bundle to verify the server against; omit to use the system trust store",
    )
    parser.add_argument(
        "--ttl",
        type=int,
        default=DEFAULT_TTL_SECONDS,
        help="lease TTL, in seconds (default: %(default)s)",
    )
    parser.add_argument("--state-file", required=True, type=pathlib.Path)
    parser.add_argument("--install-dir", required=True, type=pathlib.Path)
    parser.add_argument("--force-file", required=True, type=pathlib.Path)
    parser.add_argument(
        "--ha-url",
        default=DEFAULT_HA_URL,
        help="Home Assistant's own HTTP API, probed before renewing a held "
        "lease -- design D3 (default: %(default)s)",
    )
    parser.add_argument(
        "--probe-grace",
        type=float,
        default=DEFAULT_PROBE_GRACE_SECONDS,
        help="the CEILING on the grace. Reached only while the container is "
        "demonstrably restarting; extension stops here regardless, so a crash "
        "loop still demotes (default: %(default)s)",
    )
    parser.add_argument(
        "--base-grace",
        type=float,
        default=DEFAULT_BASE_GRACE_SECONDS,
        help="renew without probing for this long after promoting. A wedged "
        "Home Assistant demotes at this point; one that is visibly coming back "
        "is extended toward --probe-grace (default: %(default)s)",
    )
    parser.add_argument(
        "--ha-container",
        default="",
        help="container name to inspect when deciding whether Home Assistant "
        "is coming back. Empty (the default) disables the adaptive grace and "
        "falls back to the flat --probe-grace, which is correct anywhere "
        "docker cannot answer: bare metal, Core, or no CLI",
    )
    parser.add_argument(
        "--compose-service",
        default="",
        help="set when Home Assistant is started with `docker compose up -d`: the "
        "version guard then reads the image compose would start for this service, "
        "not the one the existing container was made from",
    )
    parser.add_argument("--compose-file", default="", help="the compose project file")
    parser.add_argument("--compose-profile", default="", help="the compose profile to enable")
    parser.add_argument(
        "--compose-env-file", default="", help="shell file sourced before running compose"
    )
    parser.add_argument(
        "--grace-reason-file",
        type=pathlib.Path,
        default=None,
        help="where to publish why a demotion is being deferred, for the operator surface",
    )
    parser.add_argument(
        "--no-probe",
        action="store_true",
        help="skip the D3 liveness probe entirely and renew unconditionally "
        "while holding the lease -- an escape hatch for a host that cannot "
        "reach Home Assistant over HTTP; disables the protection D3 exists "
        "for (see INSTALL.md)",
    )
    parser.add_argument(
        "--release-holddown",
        type=float,
        default=DEFAULT_RELEASE_HOLDDOWN_SECONDS,
        help="after releasing a lease for a silent probe, refuse to take a "
        "free one back for this long -- design M3, so a wedged-but-running "
        "Home Assistant does not cycle release/promote/re-fail-probe every "
        "few minutes (default: %(default)s)",
    )
    parser.add_argument(
        "--hold-file",
        default=None,
        type=pathlib.Path,
        help="maintenance hold: while this file exists, renew a lease already "
        "held, never take a free one, and never promote or demote -- so a "
        "planned restart does not become a failover (see hold.py). "
        "force-master still overrides it",
    )
    parser.add_argument(
        "--handover-file",
        type=pathlib.Path,
        default=None,
        help="operator handover request, written by the dashboard. When present "
        "on the leader, the lease is released so the peer promotes, and the "
        "request is consumed. Lives in the config directory so the container "
        "and the host see one file.",
    )
    parser.add_argument(
        "--adopt",
        action="store_true",
        help="record the role this node already holds into --state-file and "
        "exit, running no notify script -- what install.sh uses so arming "
        "the timer on a live cluster is not itself a promotion",
    )
    parser.add_argument(
        "--set-hold",
        metavar="REASON",
        help="raise the CLUSTER-WIDE maintenance hold and exit. This is what "
        "`cluster-hold.sh on` calls: the hold must reach the peer, and this "
        "is the only component on a bare host that can talk to the store",
    )
    parser.add_argument(
        "--clear-hold",
        action="store_true",
        help="drop the CLUSTER-WIDE maintenance hold and exit. Clears it for "
        "every node, whichever one raised it",
    )
    parser.add_argument(
        "--reconcile-backup",
        action="store_true",
        help="COLD topology only: if this node reads BACKUP while Home "
        "Assistant is still serving and the lease is elsewhere, run the "
        "demotion that never happened. Never pass this on a warm standby, "
        "where a running Home Assistant is the correct state -- bundle.py "
        "sets it from the deployment's own topology",
    )
    parser.add_argument(
        "--bundle-version",
        default="",
        help="the integration version this bundle was generated from. Published "
        "in the heartbeat so a running integration can tell whether the host "
        "side matches it — HACS updates one and not the other",
    )
    parser.add_argument(
        "--presence-file",
        type=pathlib.Path,
        default=None,
        help="marker install.sh writes beside the hold flag. A standby that "
        "cannot see it cannot tell whether it is held -- the disk may be "
        "unplugged -- and refuses to promote. A plain force-master does not "
        f"override it; the line {SKIP_PRESENCE_GUARD!r} inside the force file does",
    )
    parser.add_argument(
        "--show-hold",
        action="store_true",
        help="print the CLUSTER-WIDE hold's reason and origin, or nothing at "
        "all when there is none, and exit: 0 if the store was read, 1 if it "
        "could not be. What `cluster-hold.sh status` reports separately from "
        "the local flag",
    )
    # There is deliberately no --password. See resp.PASSWORD_ENV:
    # argv is world readable through `ps`, so the password arrives in the
    # environment instead.
    args = parser.parse_args(argv)

    try:
        node_id = _require_identity(args.node_id, "--node-id")
        namespace = _require_identity(args.namespace, "--namespace")
        if args.ttl <= 0:
            raise PromoterError("--ttl must be a positive number of seconds")
    except PromoterError as err:
        print(f"cluster promoter: {err}", file=sys.stderr)
        return 1

    host, _, port = args.redis.partition(":")

    def connect() -> ValkeyClient:
        return ValkeyClient.connect(
            host=host,
            port=int(port or 6379),
            username=args.username,
            # Empty is treated as absent: an exported-but-unset variable is
            # how a missing password file shows up, and "" is not a password.
            password=os.environ.get(PASSWORD_ENV) or None,
            db=args.db,
            use_tls=args.tls,
            ca_file=args.tls_ca_file,
            timeout=CONNECT_TIMEOUT_SECONDS,
        )

    one_shot = args.adopt or args.set_hold is not None or args.clear_hold or args.show_hold
    try:
        # force-master exists for exactly the store that cannot be reached and the
        # peer that is dead. Exiting on a failed connection, as this did until
        # 2026-12-27, meant the override did nothing in the one situation it is for.
        client: Any = (
            _ForcedStore(connect) if args.force_file.exists() and not one_shot else connect()
        )
    except ValkeyError as err:
        print(f"cluster promoter: {err}", file=sys.stderr)
        return 1

    # --no-probe: a probe that always reports "alive" has exactly the effect
    # of never releasing on this branch, without a second code path in run()
    # for "the probe is disabled". The only way this differs from the probe
    # never running at all is that it also never renews-without-probing on a
    # true positive, which is not a distinction that matters -- a lease held
    # under --no-probe renews unconditionally either way.
    probe = (lambda _url, _timeout: True) if args.no_probe else None

    # Same condition as the adaptive grace: no container named, no docker to
    # ask, so no image to compare.
    local_ha_version = None
    if args.compose_service:
        local_ha_version = _compose_image_version_reader(
            service=args.compose_service,
            file=args.compose_file,
            profile=args.compose_profile,
            env_file=args.compose_env_file,
        )
    elif args.ha_container:
        local_ha_version = _image_version_reader(args.ha_container)

    try:
        if args.adopt:
            return adopt(
                client,
                namespace=namespace,
                node_id=node_id,
                state_path=args.state_file,
            )
        if args.set_hold is not None:
            return set_cluster_hold(
                client, namespace=namespace, node_id=node_id, reason=args.set_hold
            )
        if args.clear_hold:
            return clear_cluster_hold(client, namespace=namespace)
        if args.show_hold:
            return show_cluster_hold(client, namespace=namespace)
        return run(
            client,
            namespace=namespace,
            node_id=node_id,
            ttl=args.ttl,
            state_path=args.state_file,
            install_dir=args.install_dir,
            force_path=args.force_file,
            runner=_run_notify_script,
            ha_url=args.ha_url,
            probe_grace=args.probe_grace,
            probe=probe,
            release_holddown=args.release_holddown,
            hold_path=args.hold_file,
            handover_path=args.handover_file,
            base_grace=args.base_grace,
            inspect_container=(_docker_inspector(args.ha_container) if args.ha_container else None),
            grace_reason_path=args.grace_reason_file,
            reconcile_backup=args.reconcile_backup,
            bundle_version=args.bundle_version,
            presence_path=args.presence_file,
            local_ha_version=local_ha_version,
            running_ha_version=(
                _image_version_reader(args.ha_container) if args.ha_container else None
            ),
        )
    finally:
        # This runs from a systemd timer, forever. A socket leaked on every
        # tick is a slow-motion outage on the node standing by to take over.
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
