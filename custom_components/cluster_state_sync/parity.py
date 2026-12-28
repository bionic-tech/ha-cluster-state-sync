"""Do the cluster's nodes run the same host bundle? (2026-12-01)

The host bundle -- the promoter and its scripts under `/etc/cluster-sync/` --
is installed by hand on each host. HACS updates the integration and never the
bundle, so nothing keeps the two nodes level. On 2026-10-24 one file was
copied to one node, and for 38 days the standby that would be promoted ran an
older decider than the leader.

The existing check (`bundle_version_mismatch`) compares each promoter's
declared stamp with this integration's version, and it could not see that
drift for two reasons:

* the stamp is sent only by a wrapper REGENERATED from the integration, and
  neither node's wrapper had been, so both stamps were blank;
* it treated a blank stamp as "nothing to report". Absence and agreement
  shared a signal.

This module answers the parity question with two partners: a MEASURED
fingerprint of the files that must be identical on every node, compared across
nodes, and the stamp, where blank is reported as a fault rather than skipped.
Pure and synchronous, so it can be tested without a store or Home Assistant.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Parity:
    """What the promoter heartbeats say about the bundles they run."""

    #: node -> fingerprint of the shared bundle files ("" = not reported).
    builds: dict[str, str] = field(default_factory=dict)
    #: node -> declared release stamp ("" = not reported).
    stamps: dict[str, str] = field(default_factory=dict)

    @property
    def unbuilt(self) -> set[str]:
        """Nodes that reported no fingerprint: an older promoter, or a failure."""
        return {node for node, build in self.builds.items() if not build}

    @property
    def unstamped(self) -> set[str]:
        """Nodes whose wrapper sends no release stamp (not regenerated)."""
        return {node for node, stamp in self.stamps.items() if not stamp}

    @property
    def distinct_builds(self) -> set[str]:
        return {build for build in self.builds.values() if build}

    @property
    def in_sync(self) -> bool:
        """True only when every node is MEASURED to match. Unknown is not sync.

        Needs at least two reporting nodes: parity is a property of a pair, and
        one node agreeing with itself is the case where the other promoter has
        died or never ran -- which is when a mismatch would matter most.
        """
        return (
            len(self.builds) >= 2
            and not self.unbuilt
            and not self.unstamped
            and len(self.distinct_builds) == 1
            and len(set(self.stamps.values())) == 1
        )

    def describe(self) -> str:
        """One line per node, for the repair. Fingerprints shortened to 8."""
        lines = []
        if len(self.builds) < 2:
            lines.append("Only one node's promoter is reporting; parity cannot be measured.")
        for node in sorted(self.builds):
            build = self.builds[node][:8] or "not reported"
            stamp = self.stamps.get(node) or "not reported"
            lines.append(f"{node}: release {stamp}, fingerprint {build}")
        return "\n".join(lines)


def assess(promoters: dict[str, dict[str, Any]]) -> Parity:
    """Build the parity view from `backend.read_promoters()`.

    A legacy (bare-timestamp) promoter reports neither field, so it lands in
    both `unbuilt` and `unstamped`. That is correct: it is the most out of date
    node there can be.
    """
    builds: dict[str, str] = {}
    stamps: dict[str, str] = {}
    for node, entry in promoters.items():
        build = entry.get("build")
        stamp = entry.get("bundle_version")
        builds[node] = build if isinstance(build, str) else ""
        stamps[node] = stamp if isinstance(stamp, str) else ""
    return Parity(builds=builds, stamps=stamps)
