"""Storage backends for Cluster State Sync.

The backend abstraction exists so the recorder/Postgres backend can be added
later without touching the core integration. v0.1 ships Redis only.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import json
import logging
import pathlib
import socket
import time
from typing import Any

from awesomeversion import AwesomeVersion, AwesomeVersionException
import redis.asyncio as aioredis
from redis.asyncio.sentinel import Sentinel

from .const import (
    LEASE_TTL_SECONDS,
    NODE_REGISTRY_TTL,
    SCHEMA_VERSION,
    fileset_blob_key,
    fileset_manifest_key,
    hold_key,
    leader_key,
    leader_version_key,
    meta_key,
    node_key,
    node_key_pattern,
    promoter_key,
    promoter_key_pattern,
    states_key,
    statistics_key,
    statistics_status_key,
)
from .lease import LEASE_SCRIPT as _LEASE_SCRIPT
from .lease import RELEASE_SCRIPT as _RELEASE_SCRIPT
from .lease import RENEW_ONLY_SCRIPT as _RENEW_ONLY_SCRIPT
from .lease import lease_ttl_ms

# Take-or-renew, evaluated atomically inside Valkey (AR-0017).
#
# A read-then-write in Python would reintroduce exactly the race this exists to
# close: both nodes could read "unheld" in the same instant and both conclude
# they are leader. Redis runs a script atomically, so acquisition and renewal
# are one indivisible decision.
#
# Renewing only when we already hold it is what makes this a lease rather than
# a lock grab: a follower cannot steal leadership from a live leader, and a
# dead leader's lease simply expires.
# Read both keys in one atomic script (AR-0018).
#
# The writer sets states and meta inside a MULTI. A pipelined reader has no
# such guarantee: it can land between the peer's HSET and its SET and come away
# with states from one flush and meta from another. The meta's
# `last_snapshot_at` then understates the age of the states actually held --
# and that is the timestamp an operator reads to decide whether a promotion is
# safe.
_READ_SCRIPT = """
return { redis.call('HGETALL', KEYS[1]), redis.call('GET', KEYS[2]) }
"""

#: Record a running node's version while nobody leads: when none is recorded, or
#: in place of exactly the record it read (ARGV[2]), which `may_replace_version`
#: approved.
#:
#: Checked here, not by the caller. `read_cluster_view` answers "no leader" for a
#: failed read too, and a peer can take the lease, publish and die between a read
#: and a write; either would let this node overwrite what a leader said.
_BOOTSTRAP_VERSION_SCRIPT = """
if redis.call('GET', KEYS[1]) then
    return 0
end
local recorded = redis.call('GET', KEYS[2])
if recorded and recorded ~= ARGV[2] then
    return 0
end
redis.call('SET', KEYS[2], ARGV[1])
return 1
"""

_LOGGER = logging.getLogger(__name__)

# Every key `to_json` emits, excluding the signature itself. Authenticated
# input is parsed against this closed set: an entry carrying anything else was
# not written by any version of this integration (AR-0036).
_SIGNED_FIELDS = frozenset({"v", "s", "a", "lc", "lu", "n"})


@dataclass
class SnapshotEntry:
    """A single entity's state, as stored and restored."""

    entity_id: str
    state: str
    attributes: dict[str, Any]
    last_changed: str  # ISO-8601
    last_updated: str  # ISO-8601
    source_node: str

    def to_json(self, secret: str | None = None) -> str:
        """Serialise this entry, signing it when a cluster secret is configured."""
        payload: dict[str, Any] = {
            "v": SCHEMA_VERSION,
            "s": self.state,
            "a": self.attributes,
            "lc": self.last_changed,
            "lu": self.last_updated,
            "n": self.source_node,
        }
        if secret:
            payload["h"] = _sign(self.entity_id, payload, secret)
        return json.dumps(payload, default=str)

    @classmethod
    def from_json(cls, entity_id: str, raw: str, secret: str | None = None) -> SnapshotEntry:
        """Parse one stored entry, verifying its signature when required.

        Raises on malformed, unreadable or unauthentic input; callers are
        expected to skip the offending entry rather than abandon the whole
        restore (AR-0013).

        AR-0005: without this check, everything downstream is decoration. The
        restore only applies entries whose `source_node` is the peer — but
        `source_node` is just a field in the record, so anything able to write
        to the shared hash could claim to be the peer and have arbitrary state
        applied verbatim by `async_set`. The signature is what makes that field
        mean anything.
        """
        data = json.loads(raw)

        # Authenticate before interpreting. Everything below this point treats
        # the payload as structured data; none of it should run against bytes
        # we have not established came from a cluster node.
        if secret:
            presented = data.get("h")
            if not presented or not isinstance(presented, str):
                raise ValueError(
                    "entry is unsigned but this cluster requires signatures; refusing it"
                )
            signed_fields = {k: v for k, v in data.items() if k != "h"}
            # AR-0036: close the schema *before* deriving a signature over it.
            #
            # Verifying whatever keys happen to be present sounds safe — any
            # extra field changes the canonical form and breaks the HMAC — but
            # it was not, because one particular extra field changed the
            # canonical form back. `_sign` bound the entity_id by merging it
            # into the payload, so a payload carrying its own `e` won the merge
            # and named whichever entity the attacker liked. Re-adding the
            # original entity_id to a validly-signed entry therefore let it be
            # replayed onto any other field of the hash with a signature that
            # verified perfectly — exactly the attack the binding exists to
            # stop, and reachable without the secret.
            #
            # `_sign` no longer lets `e` be shadowed, so this check is the
            # second of two locks. It is the more valuable one: it refuses the
            # whole class rather than the one instance of it, so the next
            # field with a special meaning cannot be smuggled in either.
            unexpected = set(signed_fields) - _SIGNED_FIELDS
            if unexpected:
                raise ValueError(
                    f"entry carries unexpected field(s) {sorted(unexpected)}; refusing it"
                )
            expected = _sign(entity_id, signed_fields, secret)
            # compare_digest, not ==, so a wrong signature cannot be recovered
            # byte by byte from response timing.
            if not hmac.compare_digest(presented, expected):
                raise ValueError("entry failed signature verification; refusing it")

        version = data.get("v", 1)
        if not isinstance(version, int) or isinstance(version, bool):
            raise ValueError(f"entry has a non-integer schema version {version!r}")
        if version > SCHEMA_VERSION:
            raise ValueError(
                f"entry written by a newer node (schema v{version} > "
                f"v{SCHEMA_VERSION}); refusing to guess at its meaning"
            )

        return cls(
            entity_id=entity_id,
            state=data["s"],
            attributes=data.get("a", {}),
            last_changed=data["lc"],
            last_updated=data["lu"],
            source_node=data.get("n", "unknown"),
        )


def _sign(entity_id: str, payload: dict[str, Any], secret: str) -> str:
    """HMAC-SHA256 over the entry's canonical form.

    `entity_id` is bound into the signed material even though it is the hash
    *field* name rather than part of the value. Without it, a validly-signed
    `input_boolean.holiday_mode = "on"` could simply be copied onto the
    `alarm_control_panel.house` field: a perfectly valid signature on entirely
    the wrong entity.

    AR-0036: the binding is only worth anything if the payload cannot undo it.
    This was written as `{"e": entity_id, **payload}`, where a payload with its
    own `e` key wins the merge and the argument is silently discarded — the
    binding removed itself on request. `e` is now assigned last, so it always
    names the field the entry actually arrived on.

    `sort_keys` keeps the canonical form stable regardless of dict ordering, so
    a signature made by one node verifies on the other. Legitimate entries
    never carry an `e`, so signatures are unchanged by this and a mixed-version
    pair still verifies each other's writes.
    """
    canonical_form = dict(payload)
    canonical_form["e"] = entity_id
    canonical = json.dumps(
        canonical_form,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


class ClusterBackend(ABC):
    """Abstract storage backend.

    Implementations must be safe to call from the asyncio event loop and
    must never raise into the caller — failures should be logged and swallowed
    so that backend outages don't break HA itself.

    Deliberate exception: `write_fileset` raises rather than swallowing.
    Every other method's degrade-default (`{}`, `0`, `False`, `None`) means
    genuine absence — there is no honest empty value that could mean "this
    write did not happen" without being indistinguishable from "it happened
    and stored nothing". A caller that treated a swallowed write failure as
    success would report a fileset generation that was never actually
    stored — AR-0040's failure shape, a restore that silently did nothing
    for its entire life while the suite stayed green. Do not "fix" this back
    to return-quietly; see `write_fileset` on `RedisBackend` for the full
    reasoning.
    """

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def write_snapshot(self, entries: dict[str, SnapshotEntry], source_node: str) -> bool:
        """Flush a batch of state entries. Returns True on success."""

    @abstractmethod
    async def read_snapshot(self) -> tuple[dict[str, SnapshotEntry], dict[str, Any]]:
        """Load the full snapshot and metadata. Returns ({}, {}) on miss/error."""

    @abstractmethod
    async def read_cluster_view(self) -> tuple[str | None, dict[str, Any]]:
        """Who holds the lease, and the snapshot meta — without the snapshot.

        `read_snapshot` deserialises and verifies every entry, which is far too
        much work to do on a poll when all you want is two small values. This
        reads the leader key and the meta key and nothing else.

        Degrades to `(None, {})` rather than raising: an unreachable backend is
        a reading to publish, not an error that should blank the entities and
        hide the problem.
        """

    @abstractmethod
    async def register_node(self, node_id: str) -> float | None:
        """Announce this node, with its clock offset against the store.

        Returns the offset in seconds (local clock minus the store's), or None
        if it could not be measured.
        """

    @abstractmethod
    async def read_members(self) -> dict[str, dict[str, Any]]:
        """Every node that has announced itself recently, by node id."""

    @abstractmethod
    async def health(self) -> bool:
        """Lightweight liveness check, for the cluster status endpoint."""

    @abstractmethod
    async def acquire_leadership(self, node_id: str) -> bool:
        """Take or renew the cluster lease. True if this node holds it."""

    @abstractmethod
    async def renew_leadership(self, node_id: str) -> bool:
        """Renew a lease this node already holds. Never take a free one.

        The maintenance hold's read of leadership: keep what we have across a
        planned restart, but do not claim a lease that has come free, because
        during maintenance "free" usually means the peer is mid-restart.
        """

    @abstractmethod
    async def publish_cluster_hold(self, text: str, ttl_seconds: int | None = None) -> bool:
        """Raise the CLUSTER-WIDE maintenance hold. True if it landed.

        `ttl_seconds` for an automatic hold, so a node that dies mid-restart
        does not leave the cluster held forever; None for an operator's hold,
        which is indefinite by design.

        Reports failure rather than swallowing it. Every other backend call
        here degrades quietly because a missed snapshot costs freshness, but a
        hold that silently failed to publish tells the operator failover is
        suspended when it is not -- which is the accident, not a degradation.
        """

    @abstractmethod
    async def publish_leader_version(self, node_id: str, ha_version: str) -> bool:
        """Record the Home Assistant version the LEADER is running. True if it landed.

        Read by a standby's promoter before it takes the lease, so a standby
        whose image is a different Home Assistant does not start it against
        the replicated `.storage`. No expiry: it is needed exactly when the
        leader is dead. Only the node holding the lease may call this -- the
        caller's rule, see `ClusterViewCoordinator`.

        Never raises. A missed publish costs nothing while the last one
        stands, and a standby that finds no version at all refuses to promote,
        which is the safe direction.
        """

    @abstractmethod
    async def bootstrap_leader_version(self, node_id: str, ha_version: str) -> bool:
        """Record this node's version if NOBODY leads, and only over nothing or itself.

        Only a leader publishes, and the version guard refuses to promote a
        node until something is published. On a first install or a wiped store
        that is a deadlock: a running node could never become leader.

        The same deadlock follows when the node that led last is upgraded while
        the lease is free, so that node may also replace its OWN record with a
        newer version: see `may_replace_version`. Never raises.
        """

    @abstractmethod
    async def read_cluster_hold(self) -> str | None:
        """The cluster-wide hold's text, or None if there is none.

        Raises when it could not be read, a backend with no connection included.
        None would say "no hold": a store can refuse this read and still grant the
        lease in the next call, and a dashboard would show failover as live.
        """

    @abstractmethod
    async def clear_cluster_hold(self) -> bool:
        """Drop the cluster-wide hold. True if it is now gone.

        Clearing is cluster-wide from either node, deliberately: the hold is a
        property of the cluster, and an operator looking at the one running
        dashboard must be able to release it from there.
        """

    @abstractmethod
    async def write_fileset(self, manifest: bytes, blobs: Mapping[str, bytes]) -> None:
        """Store `blobs`, then swap the manifest.

        The order is the contract: a reader must see either the previous
        manifest, whose blobs all still exist, or the new one with every blob
        it references already present.
        """

    @abstractmethod
    async def read_fileset_manifest(self) -> bytes | None:
        """Return the current sealed manifest, or None if none has been written."""

    @abstractmethod
    async def read_blobs(self, refs: Sequence[str]) -> dict[str, bytes]:
        """Return whichever of `refs` are present. Absent refs are omitted."""

    @abstractmethod
    async def prune_blobs(self, keep: Collection[str]) -> int:
        """Delete every stored blob whose ref is not in `keep`. Returns the count."""

    @abstractmethod
    async def write_statistics(self, sealed: bytes) -> None:
        """Store the sealed long-term-statistics window, replacing the last one.

        A single key rather than the fileset's content-addressed blobs: the
        window is one object that is entirely rewritten each pass, so there is
        nothing to deduplicate and nothing to garbage collect. Raises on
        failure, like `write_fileset` and unlike the reads -- a publisher
        reporting a window it never stored is the AR-0040 shape.
        """

    @abstractmethod
    async def read_statistics_status(self) -> bytes | None:
        """Return the follower's last status, still sealed.

        Bytes rather than a parsed dict because this channel is sealed
        (AR-0045) and this class holds no key: opening it belongs to the
        caller, which does. None on a miss or a backend failure.
        """

    @abstractmethod
    async def read_promoter_nodes(self) -> set[str]:
        """Node ids whose host-side promoter heartbeat is currently live.

        The only signal that distinguishes "the standby is switched off" from
        "the standby is up and its replication has stopped" -- two states that
        look identical from the statistics channel alone, and need opposite
        things from an operator (AR-0046).
        """


class _PrebuiltSSLContext:
    """Stands in for `redis`'s `RedisSSLContext`, returning a ready context.

    `redis` only ever calls `.get()` on that object, so a two-line stand-in is
    enough and avoids subclassing a private class whose constructor signature
    has changed between releases.
    """

    __slots__ = ("context",)

    def __init__(self, context: Any) -> None:
        self.context = context

    def get(self) -> Any:
        return self.context


def _version_payload(node_id: str, ha_version: str) -> str:
    return json.dumps(
        {
            "node_id": node_id,
            "ha_version": ha_version,
            "at": datetime.now(tz=UTC).isoformat(),
        }
    )


def may_replace_version(raw: str, node_id: str, ha_version: str) -> bool:
    """Whether a node may replace this version record while nobody leads.

    The record says which core the replicated files in the store were last
    written by, and a standby whose image matches it will open them. So:

    - only the node that wrote it. A standby that replaced a peer's record would
      afterwards match itself;
    - only with a NEWER version. A newer core reads and migrates older files.
      After a downgrade the store still holds what the newer core published, and
      an older standby would match and open it.

    Anything that cannot be read or compared is False: the operator decides.
    """
    try:
        record = json.loads(raw)
        return record["node_id"] == node_id and bool(
            AwesomeVersion(ha_version) > AwesomeVersion(record["ha_version"])
        )
    except (ValueError, TypeError, LookupError, AwesomeVersionException):
        return False


class RedisBackend(ClusterBackend):
    """Redis / Valkey backend.

    Supports two connection modes:

    * Direct: a single host:port (e.g. a Valkey VIP that already does HA).
    * Sentinel: a list of sentinel hosts and a master service name. Use this
      when pointing at your existing Valkey Sentinel cluster — the client
      will follow leader elections automatically.
    """

    def __init__(
        self,
        *,
        namespace: str,
        host: str | None = None,
        port: int = 6379,
        username: str | None = None,
        password: str | None = None,
        db: int = 2,
        use_sentinel: bool = False,
        sentinel_hosts: list[tuple[str, int]] | None = None,
        sentinel_service: str | None = None,
        use_tls: bool = False,
        tls_ca_certs: str | None = None,
        secret: str | None = None,
    ) -> None:
        self._namespace = namespace
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._db = db
        self._use_sentinel = use_sentinel
        self._sentinel_hosts = sentinel_hosts or []
        self._sentinel_service = sentinel_service
        self._use_tls = use_tls
        self._tls_ca_certs = tls_ca_certs
        # The CA's *contents*, read once off the event loop. See
        # `_load_ca` and `_tls_kwargs`.
        self._tls_ca_data: str | None = None
        self._secret = secret
        self._client: aioredis.Redis | None = None
        self._sentinel: Sentinel | None = None

    @property
    def _tls_kwargs(self) -> dict[str, Any]:
        """TLS parameters for the redis client (AR-0003).

        `ssl_cert_reqs="required"` is not optional: with TLS enabled but
        verification off, an attacker on the path presents any certificate and
        the connection is encrypted to *them*. There is deliberately no
        "insecure TLS" toggle — if the CA path is omitted the system trust
        store is used, which is still verification.
        """
        if not self._use_tls:
            return {"ssl": False, "ssl_ca_certs": None, "ssl_cert_reqs": None}
        kwargs: dict[str, Any] = {"ssl": True, "ssl_cert_reqs": "required"}
        if self._tls_ca_data is not None:
            # The PEM itself, so `redis` builds its SSLContext from memory.
            kwargs["ssl_ca_data"] = self._tls_ca_data
        else:
            # No CA configured, or it could not be read: the system trust store,
            # which is still verification.
            kwargs["ssl_ca_certs"] = None
        return kwargs

    async def _load_ca(self) -> None:
        """Read the CA bundle once, off the event loop.

        `redis.asyncio` builds its `SSLContext` lazily on the first connect, so
        passing `ssl_ca_certs` (a path) means `load_verify_locations` opens a
        file on whichever loop called `connect()`. Home Assistant flags that as
        a blocking call, with a link inviting a bug report, and it is right to:
        it was observed stalling the config flow's own connectivity test, where
        the operator is watching a spinner.

        Passing `ssl_ca_data` instead hands `redis` the bytes and leaves no
        filesystem work on the loop. Read once and cached, because the CA does
        not change between reconnects and this runs on every one.

        **Home Assistant still logs the warning, and that is now a false
        positive we cannot silence from here.** Its exemption
        (`block_async_io._check_load_verify_locations_call_allowed`) fires only
        when `cadata` is the *sole* keyword argument, and `redis`'s
        `RedisSSLContext.get` unconditionally calls
        `load_verify_locations(cafile=self.ca_certs, cadata=self.ca_data)` —
        two arguments, even when the first is None. There is no `ssl_context`
        parameter to pass a pre-built context through instead. With
        `cafile=None` OpenSSL reads no file, so the blocking is genuinely gone;
        only the detector cannot tell. The fix belongs upstream in `redis`
        (omit `cafile` when it is None) — see TODO.md.

        A CA that cannot be read falls back to the system trust store rather
        than failing the connection. That is a real trade and it is the right
        way round: verification still happens, against a different trust root,
        and the alternative -- refusing to connect -- turns a mistyped path into
        a total outage rather than a connection that fails loudly at handshake
        if the server really is not trusted.
        """
        if not self._use_tls or not self._tls_ca_certs or self._tls_ca_data is not None:
            return
        path = self._tls_ca_certs
        try:
            loop = asyncio.get_running_loop()
            self._tls_ca_data = await loop.run_in_executor(
                None, lambda: pathlib.Path(path).read_text(encoding="utf-8")
            )
        except OSError as err:
            _LOGGER.warning(
                "Could not read the TLS CA at %s (%s) — falling back to the "
                "system trust store. Verification still happens, but against a "
                "different root than you configured.",
                path,
                err,
            )

    async def connect(self) -> None:
        # Before either branch: both pass `_tls_kwargs`, and both would
        # otherwise read the CA from the event loop.
        await self._load_ca()
        if self._use_sentinel:
            if not self._sentinel_hosts or not self._sentinel_service:
                raise ValueError("Sentinel mode requires sentinel_hosts and sentinel_service")
            # Both legs need TLS: the sentinel connections themselves and the
            # master connection they resolve to. Securing one and not the other
            # still leaves credentials and state on the wire in the clear.
            # ---------------------------------------------------------------
            # UNTESTED PATH. No Sentinel runs anywhere on the fleet, so nothing
            # in the suite exercises these two legs — they are the only part of
            # this backend never run against a real server. Deferred by
            # decision, not oversight: ADD 24 §3. If you are enabling
            # `use_sentinel`, you are the first person to run this code.
            #
            # The last two defects here were made of exactly this shape: the
            # missing `username` below, and an ACL recipe that had never met a
            # real server. Treat a green suite as no evidence for this branch.
            # ---------------------------------------------------------------
            # username as well as password: a named ACL user authenticates
            # with AUTH <user> <pass>, and passing the password alone silently
            # authenticates as `default` instead (ADD 03 §2.3).
            self._sentinel = Sentinel(
                self._sentinel_hosts,
                socket_timeout=2.0,
                username=self._username,
                password=self._password,
                **self._tls_kwargs,
            )
            self._client = self._sentinel.master_for(
                self._sentinel_service,
                socket_timeout=2.0,
                username=self._username,
                password=self._password,
                db=self._db,
                decode_responses=True,
                **self._tls_kwargs,
            )
        else:
            self._client = aioredis.Redis(
                host=self._host,
                port=self._port,
                username=self._username,
                password=self._password,
                db=self._db,
                socket_timeout=2.0,
                socket_connect_timeout=2.0,
                decode_responses=True,
                health_check_interval=30,
                **self._tls_kwargs,
            )
        # Build the TLS context off the event loop before anything connects.
        await self._warm_tls_context()
        # Force a connection round-trip so we fail fast on bad config.
        await self._client.ping()
        _LOGGER.info(
            "Redis backend connected (sentinel=%s, namespace=%s)",
            self._use_sentinel,
            self._namespace,
        )

    async def _warm_tls_context(self) -> None:
        """Build the SSL context in an executor, not on the event loop.

        Home Assistant reported us three times on every connect:

            Detected blocking call to load_default_certs ... inside the event
            loop by custom integration 'cluster_state_sync' at backend.py:506

        `redis` builds its `SSLContext` lazily, inside `RedisSSLContext.get()`,
        on whichever thread first opens a connection -- and that call reads the
        system trust store from disk. `redis` 6.4 accepts no pre-built context
        (`SSLConnection` has no `ssl_context` parameter), so the context cannot
        simply be handed over.

        What it does expose is `ConnectionPool.connection_class`. So: build the
        context once in a worker thread, then point the pool at a subclass that
        hands every connection that finished object instead of building its own.
        Without the subclass this would warm one connection and leave every
        later one blocking again, because each builds its own `RedisSSLContext`.

        🚨 Wrapped in a bare `except` on purpose, and it must stay that way.
        This is an optimisation reaching into another library's internals on the
        cluster's critical connect path. If `redis` reorganises, the right
        outcome is the warning coming back -- not a cluster that cannot reach
        its backend. Failure here costs a log line; failure of `connect()` costs
        the house.
        """
        if not self._use_tls or self._client is None:
            return
        try:
            pool = self._client.connection_pool
            base = pool.connection_class
            if not isinstance(base, type):
                # Under test the pool is a mock, and subclassing a mock
                # produces something that is not a connection class. Nothing to
                # warm and nothing worth pretending: leave the pool alone.
                return

            probe = pool.make_connection()
            loop = asyncio.get_running_loop()
            context = await loop.run_in_executor(None, probe.ssl_context.get)

            class _WarmedSSLConnection(base):  # type: ignore[misc, valid-type]
                """Every connection reuses the context built above."""

                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    super().__init__(*args, **kwargs)
                    self.ssl_context = _PrebuiltSSLContext(context)

            pool.connection_class = _WarmedSSLConnection
        except Exception:  # noqa: BLE001 -- see this method's docstring
            _LOGGER.debug(
                "Could not pre-build the TLS context off the event loop; "
                "Home Assistant may warn about a blocking call on connect",
                exc_info=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:  # noqa: BLE001 — best-effort close
                _LOGGER.debug("Error closing Redis client", exc_info=True)
            self._client = None

    async def write_snapshot(self, entries: dict[str, SnapshotEntry], source_node: str) -> bool:
        if not entries or self._client is None:
            return False
        try:
            pipe = self._client.pipeline(transaction=True)
            mapping = {eid: e.to_json(self._secret) for eid, e in entries.items()}
            # AR-0001/AR-0017: deliberately NO `DEL` before the `HSET`.
            #
            # v0.1 wiped the hash and rewrote it from the last interval's change
            # buffer, so each flush destroyed both the rest of the snapshot and
            # anything the peer node had written. `HSET` alone merges, which
            # makes the write last-writer-wins per field and therefore safe
            # while both nodes still run the flush loop. That is the interim
            # guard until the AR-0017 leader lease lands.
            #
            # The caller passes its full authoritative map, so a node's own view
            # is always written whole rather than as a fragment.
            #
            # Consequence: an entity deleted in HA lingers in the hash until
            # overwritten or the namespace is bumped. Tombstones are v0.2; this
            # is the documented known limitation in the README.
            pipe.hset(states_key(self._namespace), mapping=mapping)
            pipe.set(
                meta_key(self._namespace),
                json.dumps(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "last_snapshot_at": _utc_now_iso(),
                        "source_node": source_node,
                        "entry_count": len(entries),
                    }
                ),
            )
            await pipe.execute()
            return True
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Failed to write snapshot to Redis", exc_info=True)
            return False

    async def read_snapshot(self) -> tuple[dict[str, SnapshotEntry], dict[str, Any]]:
        if self._client is None:
            return {}, {}
        try:
            # AR-0018: one atomic script rather than a pipeline. The writer
            # sets both keys inside a MULTI; a pipelined reader has no such
            # guarantee and can land between the peer's HSET and its SET,
            # coming away with states from one flush and meta from another.
            raw_states, raw_meta = await self._client.eval(
                _READ_SCRIPT,
                2,
                states_key(self._namespace),
                meta_key(self._namespace),
            )
            # Lua returns a hash as a flat array, not as pairs.
            if isinstance(raw_states, list):
                raw_states = dict(zip(raw_states[::2], raw_states[1::2], strict=False))

            # AR-0013: parse per entry. As a single comprehension, one
            # malformed value raised out of the whole call, `read_snapshot`
            # returned ({}, {}), and the standby came up completely cold — a
            # total failover failure caused by one bad field.
            entries: dict[str, SnapshotEntry] = {}
            skipped = 0
            for eid, raw in (raw_states or {}).items():
                try:
                    entries[eid] = SnapshotEntry.from_json(eid, raw, self._secret)
                except Exception:  # noqa: BLE001 — one bad entry, not a bad snapshot
                    skipped += 1
                    _LOGGER.debug("Skipping unreadable entry %s", eid, exc_info=True)
            if skipped:
                _LOGGER.warning(
                    "Skipped %d unreadable snapshot entries; restored the remaining %d",
                    skipped,
                    len(entries),
                )
            try:
                meta = json.loads(raw_meta) if raw_meta else {}
            except (ValueError, TypeError):
                _LOGGER.debug("Snapshot meta is unreadable", exc_info=True)
                meta = {}
            return entries, meta
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Failed to read snapshot from Redis", exc_info=True)
            return {}, {}

    async def read_cluster_view(self) -> tuple[str | None, dict[str, Any]]:
        """Leader and snapshot meta in one round trip. See the base class."""
        if self._client is None:
            return None, {}
        try:
            leader, raw_meta = await self._client.mget(
                leader_key(self._namespace), meta_key(self._namespace)
            )
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.debug("Could not read the cluster view", exc_info=True)
            return None, {}
        try:
            meta = json.loads(raw_meta) if raw_meta else {}
        except (ValueError, TypeError):
            # Same posture as read_snapshot: unreadable meta is missing meta,
            # not a reason to lose the leader we successfully read alongside it.
            _LOGGER.debug("Snapshot meta is unreadable", exc_info=True)
            meta = {}
        return (leader or None), meta

    async def health(self) -> bool:
        if self._client is None:
            return False
        try:
            await asyncio.wait_for(self._client.ping(), timeout=1.0)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def register_node(self, node_id: str) -> float | None:
        """Write this node's registry entry, and measure the clock against the store.

        **Measured against Valkey, never against the peer.** Two nodes cannot
        compare clocks directly without a round trip whose latency they cannot
        separate from the skew they are trying to measure. Both compare
        themselves to the same third party instead, and the difference of the
        two offsets is the skew -- with most of the round trip cancelling,
        because it appears in both measurements with the same sign.

        The offset is taken around the call rather than after it: `TIME` is
        answered at some instant between the request leaving and the reply
        arriving, so the midpoint of the two local readings is the best
        estimate of "local time when the server said that", and the error is
        bounded by half the round trip rather than all of it.
        """
        if self._client is None:
            return None
        try:
            before = time.time()
            seconds, micros = await self._client.time()
            after = time.time()
            server = float(seconds) + float(micros) / 1_000_000
            offset = (before + after) / 2 - server
            payload = json.dumps(
                {
                    "node_id": node_id,
                    "offset_s": round(offset, 3),
                    "at": datetime.now(tz=UTC).isoformat(),
                }
            )
            await self._client.set(
                node_key(self._namespace, node_id), payload, ex=NODE_REGISTRY_TTL
            )
            return offset
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.debug("Could not register this node", exc_info=True)
            return None

    async def read_members(self) -> dict[str, dict[str, Any]]:
        """Every member that has announced itself inside the registry TTL.

        `scan_iter`, not `keys`: the member count is tiny, but this runs on a
        poll against a store the operator may well be sharing with other
        things, and `KEYS` blocks the server for the whole keyspace rather than
        the handful of keys we asked about.

        A member whose payload will not parse is skipped rather than fatal --
        it is one row of a diagnostic, and losing the whole reading because one
        node wrote something odd would defeat the point of having it.
        """
        if self._client is None:
            return {}
        members: dict[str, dict[str, Any]] = {}
        try:
            async for key in self._client.scan_iter(
                match=node_key_pattern(self._namespace), count=100
            ):
                raw = await self._client.get(key)
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                node_id = entry.get("node_id")
                if isinstance(node_id, str) and node_id:
                    members[node_id] = entry
        except Exception:  # noqa: BLE001 — a diagnostic must not break setup
            _LOGGER.debug("Could not read cluster members", exc_info=True)
            return {}
        return members

    async def acquire_leadership(self, node_id: str) -> bool:
        """Take or renew this node's cluster lease (AR-0017).

        Returns False on any failure. A backend that cannot answer is not a
        yes: assuming leadership when it cannot be established is how two
        leaders happen, which is the condition the lease exists to prevent.
        """
        if self._client is None:
            return False
        try:
            result = await self._client.eval(
                _LEASE_SCRIPT,
                1,
                leader_key(self._namespace),
                node_id,
                lease_ttl_ms(LEASE_TTL_SECONDS),
            )
            return bool(int(result))
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Could not evaluate the cluster lease", exc_info=True)
            return False

    async def renew_leadership(self, node_id: str) -> bool:
        """Renew only — the maintenance hold's version of `acquire_leadership`.

        Same failure posture as `acquire_leadership`: a backend that cannot
        answer is not a yes. Here that means a node under maintenance whose
        Valkey is unreachable reports itself a follower and stops publishing,
        which is the safe direction — the lease it cannot renew will expire on
        its own, and the peer is entitled to it.
        """
        if self._client is None:
            return False
        try:
            result = await self._client.eval(
                _RENEW_ONLY_SCRIPT,
                1,
                leader_key(self._namespace),
                node_id,
                lease_ttl_ms(LEASE_TTL_SECONDS),
            )
            return bool(int(result))
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Could not renew the cluster lease", exc_info=True)
            return False

    async def release_leadership(self, node_id: str) -> None:
        """Give up the lease on a clean shutdown so the peer promotes sooner.

        Best-effort: if this fails the lease just expires on its own TTL, which
        costs the standby up to LEASE_TTL_SECONDS of the failover budget.
        """
        if self._client is None:
            return
        try:
            # Only delete a lease we actually hold — never one the peer has
            # since taken. Shared with the host-side promoter's own release
            # under design D3 — see lease.py's docstring for why this is no
            # longer inlined here.
            await self._client.eval(
                _RELEASE_SCRIPT,
                1,
                leader_key(self._namespace),
                node_id,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not release the cluster lease", exc_info=True)

    async def publish_cluster_hold(self, text: str, ttl_seconds: int | None = None) -> bool:
        """Raise the cluster-wide hold — see the base class.

        A plain SET, not a take-or-renew: unlike the lease, the hold has no
        owner to check. Whoever raises it raises it for everyone, and a second
        node setting it over the first is not a conflict -- it is two operators
        agreeing.
        """
        if self._client is None:
            return False
        try:
            if ttl_seconds is None:
                await self._client.set(hold_key(self._namespace), text)
            else:
                await self._client.set(
                    hold_key(self._namespace), text, px=int(ttl_seconds * 1000)
                )
            return True
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning(
                "Could not publish the cluster-wide maintenance hold. Failover is NOT "
                "suspended on the peer — set it there too, or fix the backend first",
                exc_info=True,
            )
            return False

    async def publish_leader_version(self, node_id: str, ha_version: str) -> bool:
        """Record the leader's Home Assistant version — see the base class.

        The payload shape is a wire contract with
        `cluster_promoter._read_leader_version`, which reads `ha_version` and
        ignores the rest; `node_id` and `at` are for a human with `valkey-cli`.
        """
        if self._client is None:
            return False
        try:
            await self._client.set(
                leader_version_key(self._namespace), _version_payload(node_id, ha_version)
            )
            return True
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.debug("Could not publish the leader's Home Assistant version", exc_info=True)
            return False

    async def bootstrap_leader_version(self, node_id: str, ha_version: str) -> bool:
        """Fill an absent version, or refresh this node's own — see the base class."""
        if self._client is None:
            return False
        try:
            recorded = await self._client.get(leader_version_key(self._namespace))
            if recorded is not None and not may_replace_version(recorded, node_id, ha_version):
                return False
            result = await self._client.eval(
                _BOOTSTRAP_VERSION_SCRIPT,
                2,
                leader_key(self._namespace),
                leader_version_key(self._namespace),
                _version_payload(node_id, ha_version),
                recorded or "",
            )
            written = bool(int(result))
            if written and recorded:
                _LOGGER.warning(
                    "Nobody leads the cluster, and the Home Assistant version on record was "
                    "this node's own from before an upgrade; it now says %s",
                    ha_version,
                )
            return written
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.debug("Could not bootstrap the Home Assistant version", exc_info=True)
            return False

    async def read_cluster_hold(self) -> str | None:
        """The cluster-wide hold's text — see the base class."""
        if self._client is None:
            raise ConnectionError("not connected to the backend")
        return await self._client.get(hold_key(self._namespace))

    async def clear_cluster_hold(self) -> bool:
        """Drop the cluster-wide hold — see the base class.

        An absent key is success, the same way `hold.clear_hold` treats an
        absent file: the host script and this may both have run, and two paths
        to the same outcome must not disagree about it.
        """
        if self._client is None:
            return False
        try:
            await self._client.delete(hold_key(self._namespace))
            return True
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Could not clear the cluster-wide maintenance hold. Failover may still be "
                "suspended on the peer",
                exc_info=True,
            )
            return False

    async def write_fileset(self, manifest: bytes, blobs: Mapping[str, bytes]) -> None:
        """Blobs first, manifest last — see the base class.

        Base64 because `connect()` builds the client with
        `decode_responses=True` so every value comes back as `str`; sealed
        blobs are AES-GCM ciphertext, arbitrary bytes, and pushing them
        through a UTF-8-decoding round trip would corrupt them silently.

        Deliberately raises rather than following this module's usual
        log-and-return-quietly convention (compare `write_snapshot`): a
        publisher builds a `PublishResult` from this call's outcome, and a
        silent no-op here would let that result report a generation that was
        never actually stored — the same failure shape as AR-0040, where a
        restore did nothing for its entire life while the suite stayed green.
        Task 5's caller wraps this in try/except and logs, so raising is
        handled, not fatal.
        """
        if self._client is None:
            raise RuntimeError("Cannot write fileset: backend is not connected")
        if blobs:
            pipe = self._client.pipeline(transaction=False)
            for ref, sealed in blobs.items():
                pipe.set(
                    fileset_blob_key(self._namespace, ref),
                    base64.b64encode(sealed).decode("ascii"),
                )
            await pipe.execute()
        await self._client.set(
            fileset_manifest_key(self._namespace),
            base64.b64encode(manifest).decode("ascii"),
        )

    async def read_fileset_manifest(self) -> bytes | None:
        """Return the current sealed manifest.

        Returns None on a miss *or* on a backend failure -- the class
        contract (a read must never raise into the caller) applies here the
        same as it does to `read_snapshot`; only `write_fileset` deviates.
        """
        if self._client is None:
            return None
        try:
            raw = await self._client.get(fileset_manifest_key(self._namespace))
            return base64.b64decode(raw) if raw is not None else None
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Failed to read fileset manifest from Redis", exc_info=True)
            return None

    async def read_blobs(self, refs: Sequence[str]) -> dict[str, bytes]:
        """Absent refs are omitted rather than raising: a follower whose blob
        the GC removed needs a short answer it can act on, not an exception
        halfway through a pull. A transient Redis failure is treated the same
        way -- returns {} rather than propagating, per the class contract."""
        refs = list(refs)
        if not refs or self._client is None:
            return {}
        try:
            values = await self._client.mget(
                [fileset_blob_key(self._namespace, ref) for ref in refs]
            )
            return {
                ref: base64.b64decode(value)
                for ref, value in zip(refs, values, strict=True)
                if value is not None
            }
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Failed to read fileset blobs from Redis", exc_info=True)
            return {}

    async def prune_blobs(self, keep: Collection[str]) -> int:
        """Delete unreferenced blobs. Scans rather than tracking a set, so a
        publisher that crashed mid-write still gets cleaned up. A transient
        Redis failure returns 0 rather than propagating -- a GC pass that
        could not run is not an error the caller need react to."""
        if self._client is None:
            return 0
        try:
            prefix = fileset_blob_key(self._namespace, "")
            doomed = [
                key
                async for key in self._client.scan_iter(match=f"{prefix}*", count=500)
                if _ref_of(key, prefix) not in keep
            ]
            if not doomed:
                return 0
            return int(await self._client.delete(*doomed))
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Failed to prune fileset blobs in Redis", exc_info=True)
            return 0

    async def write_statistics(self, sealed: bytes) -> None:
        """Base64 for the same reason `write_fileset` uses it: the client is
        built with `decode_responses=True`, and sealed bytes pushed through a
        UTF-8 round trip come back corrupted without complaint."""
        if self._client is None:
            raise RuntimeError("Cannot write statistics: backend is not connected")
        await self._client.set(
            statistics_key(self._namespace),
            base64.b64encode(sealed).decode("ascii"),
        )

    async def read_statistics_status(self) -> bytes | None:
        """Read the follower's sealed status line. Never raises -- class contract."""
        if self._client is None:
            return None
        try:
            raw = await self._client.get(statistics_status_key(self._namespace))
            return base64.b64decode(raw) if raw is not None else None
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Failed to read the statistics follower status", exc_info=True)
            return None

    async def read_promoter_nodes(self) -> set[str]:
        """Whose promoter is beating. Empty on failure -- class contract.

        Scanned rather than tracked: the heartbeat is written by a host-side
        timer this integration never sees, on a node whose Home Assistant may
        be stopped, which is exactly why it is the right signal here.
        """
        if self._client is None:
            return set()
        try:
            prefix = promoter_key(self._namespace, "")
            return {
                _ref_of(key, prefix)
                async for key in self._client.scan_iter(
                    match=promoter_key_pattern(self._namespace), count=100
                )
            }
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Failed to read promoter heartbeats from Redis", exc_info=True)
            return set()

    async def read_promoters(self) -> dict[str, dict[str, Any]]:
        """Every beating promoter, with whatever it reported about itself.

        🚨 **This is the only thing that can speak for a COLD standby.** Its
        Home Assistant is deliberately stopped, so `register_node` never runs
        there and the node is absent from `nodes:*` entirely — which made
        `cluster_members` read 1 on a healthy two-node cold cluster and 1 on a
        broken one, and made clock skew (a property of a pair) permanently
        unknowable. ADR-009 identified the promoter as "the only possible
        reporter"; this is the read that was missing.

        Tolerates BOTH payload shapes, deliberately. Promoters before this
        change wrote a bare unix timestamp; newer ones write JSON carrying
        `offset_s`. During a rolling upgrade one node writes each, and a reader
        that understood only the new shape would report the un-upgraded node as
        absent — turning an upgrade into an apparent node loss.

        An unparseable or offset-less entry still counts as PRESENT with no
        offset. Liveness and clock agreement are different questions and a
        missing answer to the second is not a "no" to the first.
        """
        if self._client is None:
            return {}
        found: dict[str, dict[str, Any]] = {}
        try:
            prefix = promoter_key(self._namespace, "")
            keys = [
                key
                async for key in self._client.scan_iter(
                    match=promoter_key_pattern(self._namespace), count=100
                )
            ]
            for key in keys:
                node = _ref_of(key, prefix)
                entry: dict[str, Any] = {"node_id": node}
                try:
                    raw = await self._client.get(key)
                except Exception:  # noqa: BLE001 — one unreadable key is not a dead cluster
                    raw = None
                parsed = None
                if raw:
                    try:
                        parsed = json.loads(raw)
                    except (TypeError, ValueError):
                        parsed = None  # the old bare-timestamp format
                if isinstance(parsed, dict):
                    entry.update(parsed)
                    entry["node_id"] = node
                else:
                    # 🚨 A promoter predating 0.6.0. It writes a bare timestamp
                    # and — far more importantly — it does not READ the
                    # cluster-wide hold key at all.
                    #
                    # This is how a partial upgrade becomes dangerous rather
                    # than merely incomplete: HACS updates the integration and
                    # NOT the host bundle, so a 0.6.0 switch would publish the
                    # hold, report "failover is suspended on EVERY node", and
                    # be ignored by every promoter. An operator told the
                    # cluster is held when it is not is the exact accident of
                    # GOTCHAS 29, recreated by its own fix.
                    entry["legacy_bundle"] = True
                found[node] = entry
            return found
        except Exception:  # noqa: BLE001 — never crash HA on backend failure
            _LOGGER.warning("Failed to read promoter heartbeats from Redis", exc_info=True)
            return {}


def default_node_id() -> str:
    """Derive a stable node identifier from the container hostname."""
    return socket.gethostname()


def _ref_of(key: bytes | str, prefix: str) -> str:
    """Recover the blob ref from a full Redis key."""
    text = key.decode() if isinstance(key, bytes) else key
    return text[len(prefix) :]


def _utc_now_iso() -> str:
    from datetime import datetime

    return datetime.now(tz=UTC).isoformat()
