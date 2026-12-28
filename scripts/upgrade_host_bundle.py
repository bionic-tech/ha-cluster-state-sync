#!/usr/bin/env python3
"""Install ONE release of the host bundle on every node, in order, stopping at the first failure.

**Why this exists.** The host bundle (`/etc/cluster-sync/`) is installed by hand
on each host, and updating the integration never touches it. On 2026-10-24 one
file was copied to one node; the standby that a failover would promote then ran
a decider 38 days older than the leader's, and nothing noticed. This makes "both
nodes" one command, and makes it refuse rather than finish half-done.

**What it does.** Renders each node's bundle from THIS checkout (which must be
clean and at the tag `v<version>`), with that node's own values (node id,
container, config path, peer), and compares every file against what is
installed, including the live copies of the systemd units and the tmpfiles
fragment:

    python scripts/upgrade_host_bundle.py --nodes nodes.json --version 0.6.4
    python scripts/upgrade_host_bundle.py --nodes nodes.json --version 0.6.4 --apply

Without `--apply` it only reports. With it, and before writing anything, it
refuses unless:

* `nodes.json` lists at least two nodes;
* every setting in each node's installed files matches the render (only
  `--bundle-version` may differ; `--allow-setting-change NAME` accepts one
  named setting when a release really changes it). A setting that cannot be
  read from an installed file must be stated in `nodes.json`;
* no file it would replace is a symlink;
* every node has the marker its promoter needs before it will promote
  (`.cluster_sync_present`, beside the hold flag). The marker vouches that the
  config disk is mounted. Whether the disk under that path is the right one is
  a judgement `install.sh` leaves to the person running it, so this script
  names the disk and refuses; it never creates the marker;
* the CLUSTER-WIDE hold is ON as seen from every node, changed or not, and the
  leader has its LOCAL hold too: without it, a Home Assistant restart there
  replaces the cluster hold with an automatic one that expires;
* the promoters' own journals show exactly one node renewing the lease, and it
  is the LAST node listed.

Then nodes are done strictly in the order listed. For each one it:

1. uploads every changed file to a staging directory and syntax-checks it there;
2. checks the hold from every node again;
3. in ONE remote script: verifies the staged checksums, backs up each file it
   will replace (`<name>.bak-<version>-<timestamp>`), and moves them all;
4. re-reads every checksum, waits for one promoter tick, started after the
   install, to exit 0, and checks the SAME node is still renewing the lease.

Any failure stops the run before the next node. At the end every file on every
node is compared with its render again; exit 0 means all of them match.

**What is still not atomic.** Losing the connection before step 3 changes no
installed file; it can leave a `.staged-*` directory, which nothing reads.
Step 3 ignores a dropped connection and carries on, but then this end cannot
tell whether it finished: run the dry run to see. The moves are one `mv`, so
each file is replaced whole, but the set is not: a promoter tick starting in
that instant can load a mix (the next tick is 10 s later, the lease lasts 30),
and a host crash or disk error in that instant can leave one. There is no
automatic rollback; restore from the `.bak-*` copies by hand. Nodes are never
upgraded together, so a stop part-way leaves earlier nodes on the new release.
The hold is checked, not locked: someone can still lift it between the last
check and the move.

**What it never does.** It never writes the two credential files
(`bundle.SECRET_FILENAMES`), nor reads them: it only tests whether the password
file exists, because scripts are rendered differently without one. It never
changes systemd units or the tmpfiles fragment: if those differ, it refuses
`--apply` and says to run that node's `install.sh`, because a unit change needs
systemd reloaded, which is a different act. It never lifts a hold, starts or
stops Home Assistant.

`nodes.json` holds only non-secret values; see `docs/examples-upgrade-nodes.json`.
Keep your copy outside the checkout, which must be clean.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import pathlib
import re
import shlex
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from custom_components.cluster_state_sync import bundle  # noqa: E402
from custom_components.cluster_state_sync.const import INTEGRATION_VERSION  # noqa: E402
from custom_components.cluster_state_sync.hold import AUTO_HOLD_MARKER  # noqa: E402

INSTALL_DIR = bundle.INSTALL_DIR
#: Changing these needs systemd reloaded; that is `install.sh`'s job, not ours.
UNIT_SUFFIXES = (".service", ".timer", ".conf")
#: Where `install.sh` puts the copies systemd actually reads.
LIVE_UNIT_DIR = "/etc/systemd/system"
LIVE_TMPFILES = "/etc/tmpfiles.d/cluster-sync.conf"
#: Placeholders: the credential files are never shipped, so their content is moot.
DUMMY_SECRETS = {"cluster_secret": "x" * 44, "redis_password": "unused"}
TICK_TIMEOUT_SECONDS = 90.0

#: (argv, stdin) -> (returncode, stdout). Injected so tests never reach a host.
Runner = Callable[[list[str], bytes | None], tuple[int, str]]


def _subprocess_runner(argv: list[str], stdin: bytes | None) -> tuple[int, str]:
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv built below, no shell
            argv, input=stdin, capture_output=True, timeout=120, check=False
        )
    except subprocess.TimeoutExpired:
        return 124, ""
    return done.returncode, done.stdout.decode("utf-8", "replace")


class UpgradeError(Exception):
    """A refusal or failure. The message says what, where, and what is left."""


@dataclass
class Node:
    name: str
    ssh: str
    cfg: dict[str, object]
    has_password: bool = True
    rendered: dict[str, str] = field(default_factory=dict)

    def remote(self, runner: Runner, script: str, stdin: bytes | None = None) -> tuple[int, str]:
        """Run a shell snippet on the node. The script travels as an argument
        to ONE remote `bash -c`, quoted once, so nothing is re-interpreted."""
        return runner(
            ["ssh", "-o", "BatchMode=yes", self.ssh, "bash -c " + shlex.quote(script)], stdin
        )

    def as_root(self, runner: Runner, script: str, stdin: bytes | None = None) -> tuple[int, str]:
        """The same, with the whole snippet under one `sudo`."""
        return self.remote(runner, "sudo -n bash -c " + shlex.quote(script), stdin)


def load_nodes(path: pathlib.Path) -> list[Node]:
    data = json.loads(path.read_text(encoding="utf-8"))
    common = data.get("common", {})
    nodes = []
    for raw in data["nodes"]:
        for secret in DUMMY_SECRETS:
            if secret in raw.get("cfg", {}) or secret in common:
                raise UpgradeError(f"{path}: '{secret}' does not belong in this file")
        nodes.append(Node(raw["name"], raw["ssh"], {**common, **raw.get("cfg", {})}))
    if len({n.name for n in nodes}) != len(nodes):
        raise UpgradeError(f"{path}: node names must be unique")
    return nodes


def check_checkout(version: str, repo: pathlib.Path = REPO) -> None:
    """Refuse unless `repo` is clean and its HEAD is the release tag.

    The version string alone proves nothing: every commit after a release
    still carries it.
    """

    def git(*args: str) -> str:
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv
                ["git", "-C", str(repo), *args],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            raise UpgradeError(f"could not run git in this checkout: {err}") from None
        if done.returncode != 0:
            raise UpgradeError(
                f"`git {' '.join(args)}` failed, so this checkout cannot be shown to be "
                f"the release tag v{version}"
            )
        return done.stdout.strip()

    if git("rev-parse", "HEAD") != git("rev-parse", f"refs/tags/v{version}^{{commit}}"):
        raise UpgradeError(f"this checkout is not at tag v{version}: check out the release tag")
    if git("status", "--porcelain"):
        raise UpgradeError("this checkout has uncommitted or untracked files; use a clean one")


def detect_password(node: Node, runner: Runner) -> bool:
    """Does this node have a Valkey password file? Existence only, never read.

    Says "absent" in words: a failed `sudo` and a missing file would otherwise
    share an exit code.
    """
    path = shlex.quote(f"{INSTALL_DIR}/{bundle.VALKEY_PASSWORD_FILENAME}")
    rc, out = node.as_root(
        runner,
        f"if test -f {path}; then echo present; "
        f"elif test -e {path} || test -L {path}; then echo odd; else echo absent; fi",
    )
    answer = out.strip()
    if rc != 0 or answer not in ("present", "absent"):
        raise UpgradeError(
            f"{node.name}: cannot tell whether the Valkey password file exists "
            f"(rc {rc}). Nothing was changed."
        )
    return answer == "present"


def render(node: Node) -> dict[str, str]:
    """This node's bundle, minus the files we never ship.

    `install.sh` copies its siblings and never itself, so an installed copy is
    not part of the bundle either.
    """
    secrets = dict(DUMMY_SECRETS)
    if not node.has_password:
        secrets["redis_password"] = ""
    full = bundle.build_bundle({**node.cfg, **secrets})
    skip = bundle.SECRET_FILENAMES | {"install.sh"}
    return {name: body for name, body in full.items() if name not in skip}


def md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()


def expected_files(node: Node) -> dict[str, str]:
    """absolute path -> content: the bundle, and the live copies of its units."""
    files = {f"{INSTALL_DIR}/{name}": body for name, body in node.rendered.items()}
    for name, body in node.rendered.items():
        if name.endswith((".service", ".timer")):
            files[f"{LIVE_UNIT_DIR}/{name}"] = body
        elif name == "cluster-sync-tmpfiles.conf":
            files[LIVE_TMPFILES] = body
    return files


def installed_checksums(node: Node, runner: Runner) -> dict[str, str]:
    """path -> md5 of the installed file, "" when the node says it is absent."""
    paths = sorted(expected_files(node))
    rc, out = node.as_root(
        runner,
        "set -e\n"
        f"for f in {' '.join(shlex.quote(p) for p in paths)}; do\n"
        '  if test -L "$f"; then echo "symlink  $f"; '
        'elif test -e "$f"; then md5sum "$f"; else echo "absent  $f"; fi\n'
        "done",
    )
    found: dict[str, str] = {}
    for line in out.splitlines():
        digest, _, path = line.partition("  ")
        if digest == "symlink":
            # Replacing one would lose the link, and its mode reads as 777.
            raise UpgradeError(
                f"{node.name}: {path} is a symlink; replace it with a real file. "
                "Nothing more was changed."
            )
        if digest == "absent" or re.fullmatch(r"[0-9a-f]{32}", digest):
            found[path] = "" if digest == "absent" else digest
    if rc != 0 or set(found) != set(paths):
        raise UpgradeError(f"{node.name}: could not read installed checksums (rc {rc})")
    return found


def plan(node: Node, installed: dict[str, str]) -> list[str]:
    """What differs or is missing: bundle files by name, live units by path."""
    return sorted(
        path.removeprefix(INSTALL_DIR + "/")
        for path, body in expected_files(node).items()
        if installed.get(path) != md5(body)
    )


#: Promoter flags that take no value, so a following word is not theirs.
SWITCHES = frozenset({"--tls", "--no-probe", "--reconcile-backup"})
#: Always compared, whether or not the command line mentions them.
WRAPPER_VARIABLES = ("NODE_ID", "HA_URL")
#: These say WHICH node this is. No release changes them.
NEVER_ALLOWED = frozenset({"NODE_ID", "node-id"})


def wrapper_settings(text: str) -> dict[str, tuple[str, ...]]:
    """Every promoter argument in a `cluster-promoter.sh`, and each variable it uses.

    Raises ValueError when the text is not a wrapper this can read.
    """
    lines = text.splitlines()
    starts = [
        i
        for i, line in enumerate(lines)
        if line.lstrip().startswith("python3 ") and "cluster_promoter.py" in line
    ]
    if len(starts) != 1:
        raise ValueError("expected exactly one promoter command")
    command = ""
    for line in lines[starts[0] :]:
        command += line.removesuffix("\\") + " "
        if not line.endswith("\\"):
            break
    words = shlex.split(command)[2:]

    found: dict[str, list[str]] = {}
    i = 0
    while i < len(words):
        word = words[i]
        i += 1
        if not word.startswith("--"):
            found.setdefault("extra arguments", []).append(word)
            continue
        flag, joined, value = word.partition("=")
        if not joined and flag not in SWITCHES and i < len(words):
            if not words[i].startswith("--") and words[i] not in ("$@", "$NO_PROBE_FLAG"):
                value = words[i]
                i += 1
        found.setdefault(flag.removeprefix("--"), []).append(value)

    used = set(WRAPPER_VARIABLES) | set(re.findall(r"\$\{?([A-Za-z_]\w*)", command))
    for line in lines:
        match = re.match(r"\s*(?:export\s+)?([A-Za-z_]\w*)=(.*)$", line)
        if match and match[1] in used:
            found.setdefault(match[1], []).append(" ".join(shlex.split(match[2])))
    if missing := [v for v in WRAPPER_VARIABLES if not any(found.get(v, []))]:
        raise ValueError(f"no value for {', '.join(missing)}")
    return {name: tuple(values) for name, values in found.items()}


@dataclass(frozen=True)
class Shown:
    """Where an installed file shows a render input: every match of `pattern`."""

    setting: str
    file: str
    pattern: str
    #: The line is left out when the setting is off, so no match is a value.
    #: Otherwise no match means the file cannot be read for this setting.
    optional: bool = False


_SWAP = "cluster-fileset-swap.sh"
_NOTIFY = ("notify_master.sh", "notify_backup.sh", "notify_fault.sh")
_PULLS = ("cluster-fileset-pull.sh", "cluster-statistics-pull.sh")
_MACVLAN = ("leader-macvlan.nft", "follower-macvlan.nft")

#: The render inputs, by their nodes.json name, as the per-node files show them.
#: `cluster-promoter.sh` and the start/stop commands are parsed separately. A
#: test walks every input `build_bundle` reads, so a new one must be added here.
SHOWN: tuple[Shown, ...] = (
    Shown("fileset_stale_after", _SWAP, r"^STALE_AFTER=(.+)$"),
    Shown("ha_config_path", _SWAP, r"^CONFIG=(.+)$"),
    Shown("ha_container", _SWAP, r"^CONTAINER=(.+)$"),
    Shown("ha_container", "notify_master.sh", r"^  --container (\S+) --apply"),
    Shown("ha_config_path", "notify_master.sh", r"^  --storage (\S+)/\.storage "),
    Shown("ha_container_ip", "notify_master.sh", r'^    if curl .* "(\S+)" ; then$'),
    Shown("settle_delay", "notify_master.sh", r"^sleep (\S+)$"),
    Shown(
        "statistics_interval_minutes", "cluster-statistics-pull.timer", r"^OnUnitActiveSec=(.+)$"
    ),
    *(
        shown
        for file in _PULLS
        for shown in (
            Shown("ha_config_path", file, r"^CONFIG=(.+)$"),
            Shown("ha_container", file, r"^CONTAINER=(.+)$"),
            Shown("redis_host", file, r"^ +--redis (\S+):\d+ "),
            Shown("redis_port", file, r"^ +--redis \S+:(\d+) "),
            Shown("cluster_namespace", file, r"^ +--namespace (\S+) "),
            Shown("redis_db", file, r"^ +--db (\S+) "),
            Shown("redis_username", file, r"^ +--username (\S+) ", optional=True),
            Shown("redis_use_tls", file, r"^ +(--tls) ", optional=True),
            Shown("redis_tls_ca_certs", file, r'^ +-v "?(.+?):/ca:ro', optional=True),
        )
    ),
    *(
        Shown(
            "docker_network",
            file,
            r"^(?:nft -f )?/etc/cluster-sync/((?:apply-|leader|follower)\S+)$",
        )
        for file in _NOTIFY
    ),
    # The operator fills these in by hand, so a render would blank them.
    Shown("docker_network", "apply-leader.sh", r"^NETWORK_MODE=(\S*)"),
    Shown("docker_network", "apply-follower.sh", r"^NETWORK_MODE=(\S*)"),
    *(Shown("macvlan device", file, r'\bdevice "([^"]*)"') for file in _MACVLAN),
    Shown("ha_uid", "follower-host.nft", r"\bskuid (\S+)", optional=True),
    Shown("iot_subnets", "follower-host.nft", r"\bip daddr (.+) counter", optional=True),
    Shown("iot_subnets", "follower-macvlan.nft", r"\bip daddr (.+) counter", optional=True),
    Shown("iot_subnets", "follower-bridge.sh", r"^iptables .* -d (\S+) ", optional=True),
    Shown("block_discovery", "follower-host.nft", r"\budp dport (.+) counter", optional=True),
    Shown("block_discovery", "follower-macvlan.nft", r"\budp dport (.+) counter", optional=True),
    Shown("block_discovery", "follower-bridge.sh", r"^iptables .* --dport (\S+) ", optional=True),
    Shown("ha_container_ip", "follower-macvlan.nft", r"\bip saddr (\S+)", optional=True),
    Shown("ha_container_ip", "follower-bridge.sh", r"^HA_IP=(.+)$"),
)

#: Files that exist only for some settings: present on one side is a difference.
PRESENT_WHEN: dict[str, str] = {
    "cluster-statistics-pull.sh": "statistics_enabled",
    "nft-safety-revert.sh": "topology_model",
    **{
        f"{role}-{kind}": "docker_network"
        for role in ("leader", "follower")
        for kind in ("host.nft", "macvlan.nft", "bridge.sh")
    },
    "apply-leader.sh": "docker_network",
    "apply-follower.sh": "docker_network",
}
#: Their own rows are skipped when the file is missing on either side.
_OPTIONAL_FILES = frozenset(PRESENT_WHEN) | {"cluster-statistics-pull.timer"}

SETTING_FILES = tuple(
    sorted({row.file for row in SHOWN} | set(PRESENT_WHEN) | set(_NOTIFY) | {"cluster-promoter.sh"})
)

_HA_COMMAND = re.compile(
    r"(?:set -a; \. (?P<compose_env_file>\S+); set \+a; )?docker (?:"
    r"(?:start|stop -t \d+) (?P<container>\S+)|"
    r"(?P<compose>compose)(?: -f (?P<compose_file>\S+))?(?: --profile (?P<compose_profile>\S+))?"
    r" (?:up -d --no-deps|stop -t \d+) (?P<compose_service>\S+))(?: \|\| \\)?"
)
#: Setting names, and with dashes the promoter flags that repeat them.
_COMPOSE_KEYS = ("compose_env_file", "compose_file", "compose_profile", "compose_service")


def ha_commands(text: str) -> list[dict[str, str]]:
    """The settings behind each command that starts or stops Home Assistant."""
    found = []
    for line in text.splitlines():
        if match := _HA_COMMAND.fullmatch(line):
            mode = "compose" if match["compose"] else "docker"
            command = {"ha_start_mode": mode, **{key: match[key] or "" for key in _COMPOSE_KEYS}}
            if mode == "docker":
                command["ha_container"] = match["container"]
            found.append(command)
    return found


def compare_settings(
    installed: dict[str, str], rendered: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """(differing, unreadable): setting -> the file that shows it."""
    differing: dict[str, str] = {}
    unreadable: dict[str, str] = {}
    for file, setting in PRESENT_WHEN.items():
        if (file in installed) != (file in rendered):
            differing.setdefault(setting, file)
    for row in SHOWN:
        if row.file in _OPTIONAL_FILES and not (row.file in installed and row.file in rendered):
            continue
        ours, theirs = (
            [v.strip("\"'") for v in re.findall(row.pattern, side.get(row.file, ""), re.MULTILINE)]
            for side in (rendered, installed)
        )
        if ours == theirs:
            continue
        if not theirs and not row.optional:
            unreadable.setdefault(row.setting, row.file)
        else:
            differing.setdefault(row.setting, row.file)
    for file in _NOTIFY:
        ours, theirs = ha_commands(rendered[file]), ha_commands(installed.get(file, ""))
        if len(ours) != len(theirs):
            for key in ours[0] if ours else ():
                if key == "ha_start_mode" or ours[0][key]:
                    unreadable.setdefault(key, file)
            continue
        for mine, other in zip(ours, theirs, strict=True):
            for key in mine.keys() & other.keys():
                if mine[key] != other[key]:
                    differing.setdefault(key, file)
    return differing, {k: v for k, v in unreadable.items() if k not in differing}


def installed_texts(node: Node, runner: Runner) -> dict[str, str]:
    """The installed per-node files that show settings; an absent one is left out."""
    rc, out = node.as_root(
        runner,
        "set -e\n"
        f"cd {INSTALL_DIR}\n"
        f"for f in {' '.join(shlex.quote(f) for f in SETTING_FILES)}; do\n"
        '  if test -e "$f" || test -L "$f"; then B=$(base64 -w0 < "$f"); echo "$f =$B"; '
        'else echo "$f absent"; fi\n'
        "done",
    )
    texts: dict[str, str] = {}
    answered = set()
    for line in out.splitlines():
        name, _, body = line.partition(" ")
        answered.add(name)
        if body.startswith("="):
            texts[name] = base64.b64decode(body[1:]).decode("utf-8", "replace")
    if rc != 0 or answered != set(SETTING_FILES):
        raise UpgradeError(f"{node.name}: cannot read the installed files (rc {rc})")
    return texts


def check_identity(
    node: Node, runner: Runner, allowed: frozenset[str] = frozenset(), out=print
) -> None:
    """Refuse unless the installed files have the settings we rendered.

    The post-install check compares a host with the same render, so it could
    never notice a wrong nodes.json. Values are never printed: a hand-edited
    wrapper can hold anything.
    """
    if "cluster-promoter.sh" not in node.rendered:
        raise UpgradeError(f"{node.name}: these settings render no promoter (fileset_enabled?)")
    texts = installed_texts(node, runner)
    text = texts.get("cluster-promoter.sh")
    if not text:
        raise UpgradeError(f"{node.name}: cannot read the installed cluster-promoter.sh")
    try:
        installed = wrapper_settings(text)
    except ValueError:
        # Not chained or quoted: the parser's message could carry file content.
        raise UpgradeError(
            f"{node.name}: cannot parse the installed cluster-promoter.sh. Nothing was changed."
        ) from None
    rendered = wrapper_settings(node.rendered["cluster-promoter.sh"])
    problems = {
        name: _side(name in installed, name in rendered) + " in cluster-promoter.sh"
        for name in installed.keys() | rendered.keys()
        if name != "bundle-version" and installed.get(name) != rendered.get(name)
    }
    # A compose flag the installed wrapper predates is not a changed setting: the
    # notify scripts show the same value, and those are compared below.
    for key in _COMPOSE_KEYS:
        if (flag := key.replace("_", "-")) not in installed:
            problems.pop(flag, None)
    differing, unreadable = compare_settings(texts, node.rendered)
    problems |= {name: f"different in {file}" for name, file in differing.items()}
    problems |= {
        # Stating it in nodes.json is not enough: an unreadable line is usually
        # a hand-edited one, and it would be replaced without anyone being told.
        name: f"cannot be read from {file}; compare it by hand"
        for name, file in unreadable.items()
    }
    usable = allowed - NEVER_ALLOWED
    if accepted := sorted(problems.keys() & usable):
        out(f"{node.name}: accepting changed settings: {', '.join(accepted)}")
    if wrong := sorted(problems.keys() - usable):
        detail = ", ".join(f"{name} ({problems[name]})" for name in wrong)
        raise UpgradeError(
            f"{node.name}: nodes.json does not describe this host. Settings that differ from "
            f"the installed files: {detail}. Nothing was changed."
        )


def marker_problem(node: Node, runner: Runner) -> str | None:
    """Why this node would refuse every failover once upgraded, or None.

    Asks for what `install.sh` proves before it writes the marker: that the
    config directory really is one. Neither can tell the right disk from a bare
    mountpoint that happens to look like it, so the disk is named here too.
    """
    flag = wrapper_settings(node.rendered["cluster-promoter.sh"]).get("presence-file")
    if not flag:
        return None  # no ha_config_path, so this release runs without that guard
    marker = pathlib.PurePosixPath(flag[0])
    config = shlex.quote(str(marker.parent))
    rc, out = node.as_root(
        runner,
        f"if ! test -d {config}/.storage; then echo no-storage; "
        f"elif test -f {shlex.quote(str(marker))}; then echo present; else echo absent; fi\n"
        f"df -P {config} 2>/dev/null"
        """ | awk 'NR==2 {print $1 " mounted at " $6}'""",
    )
    answer, _, disk = out.strip().partition("\n")
    if rc != 0 or answer not in ("present", "absent", "no-storage"):
        raise UpgradeError(
            f"{node.name}: cannot tell whether {marker} exists (rc {rc}). Nothing was changed."
        )
    if answer == "present":
        return None
    if answer == "no-storage":
        return (
            f"{node.name}: {marker.parent} holds no .storage (it is on {disk or 'no known disk'}). "
            "Its disk is probably not mounted; mount it first"
        )
    return (
        f"{node.name}: {marker} is missing, so this node would refuse every failover. It "
        f"vouches that the config disk is mounted. {marker.parent} is on "
        f"{disk or 'no known disk'}: only if that is the right disk, run there: "
        f"sudo touch {shlex.quote(str(marker))}"
    )


def _side(installed: bool, rendered: bool) -> str:
    if installed and rendered:
        return "different value"
    return "only installed" if installed else "only in the render"


_HOLD_LINE = re.compile(r"hold (ON |off|\?\?\?) \((local|cluster)\)\s+-> (.*)")
_HOLD_UNREADABLE = "the cluster-wide hold could not be read from the store"


def cluster_hold_problem(rc: int, out: str, *, need_local: bool = False) -> str | None:
    """Why this `cluster-hold.sh status` does not prove a cluster-wide hold.

    The script prints the local half first and the cluster half last, and exits
    1 when either is ON. Lines between them are the operator's own reason text,
    so a second status line there is ambiguous and refused. Up to 0.6.3 it said
    "off" for a cluster half it could not read; later releases say "???".
    """
    lines = [line for line in out.splitlines() if line.strip()]
    heads = [m for line in lines if (m := _HOLD_LINE.fullmatch(line))]
    if (
        [m[2] for m in heads] != ["local", "cluster"]
        or heads[0].string != lines[0]
        or heads[1].string != lines[-1]
    ):
        return f"unreadable hold status (rc {rc})"
    if heads[1][1] == "???":
        return _HOLD_UNREADABLE
    local, cluster = (m[1] == "ON " for m in heads)
    if rc != (1 if local or cluster else 0):
        return f"hold status contradicts its exit code (rc {rc})"
    if not cluster:
        return "the cluster-wide hold is off, or (up to 0.6.3) the store did not answer"
    if AUTO_HOLD_MARKER in heads[1][3]:
        return "the hold is Home Assistant's automatic restart hold, which expires by itself"
    if need_local and (not local or AUTO_HOLD_MARKER in out):
        return (
            "this node leads and has no local hold of its own, so a Home Assistant restart "
            "here would replace the cluster hold with one that expires"
        )
    return None


def check_hold(nodes: list[Node], runner: Runner, leader: str | None = None) -> None:
    """Refuse unless EVERY node sees the cluster-wide hold.

    All of them, not only the ones being changed: an unheld standby promotes if
    the leader misses its lease while its files are being replaced. Once the
    leader is known, it needs its local hold as well.
    """
    for node in nodes:
        rc, text = node.remote(runner, f"sudo -n {INSTALL_DIR}/cluster-hold.sh status")
        if problem := cluster_hold_problem(rc, text, need_local=node.name == leader):
            if problem == _HOLD_UNREADABLE:
                raise UpgradeError(
                    f"{node.name}: {problem}. Try again once it answers; no installed "
                    "file was changed after this check."
                )
            raise UpgradeError(
                f"{node.name}: maintenance hold is not ON: {problem}. Set it with "
                "`cluster-hold.sh on` first; no installed file was changed after this check."
            )


#: What a held promoter logs each tick. "Renewed" is the store's own answer to
#: an identity-checked renewal, so it measures the lease, and only a promoter
#: that itself sees the cluster-wide hold prints this line.
_TICK_LINE = re.compile(
    r"cluster promoter: CLUSTER-WIDE maintenance hold, set by .*"
    r"\. (Renewed|Not holding) the lease, taking no action\."
)


def tick_renewed(journal: str, after_s: float) -> bool | None:
    """Did the newest held tick logged after `after_s` renew? None if there is none."""
    newest: tuple[float, bool] | None = None
    for line in journal.splitlines():
        try:
            entry = json.loads(line)
            at = int(entry["__MONOTONIC_TIMESTAMP"]) / 1e6
            match = _TICK_LINE.fullmatch(entry["MESSAGE"])
        except (ValueError, KeyError, TypeError):
            continue
        if match and at > after_s and (newest is None or at >= newest[0]):
            newest = (at, match[1] == "Renewed")
    return newest[1] if newest else None


def lease_holder(nodes: list[Node], runner: Runner, sleep=time.sleep) -> str:
    """The one node whose promoter is renewing the lease, from fresh ticks.

    Read from the promoters' journals, so no credential is needed here.
    """
    after = {node.name: _node_uptime(node, runner) for node in nodes}
    renewed: dict[str, bool] = {}
    deadline = time.monotonic() + TICK_TIMEOUT_SECONDS
    while True:
        for node in nodes:
            if node.name in renewed:
                continue
            rc, text = node.remote(
                runner,
                "sudo -n journalctl -u cluster-promoter.service -b -n 40 --no-pager "
                "-o json --output-fields=MESSAGE",
            )
            answer = tick_renewed(text, after[node.name]) if rc == 0 else None
            if answer is not None:
                renewed[node.name] = answer
        if len(renewed) == len(nodes):
            break
        if time.monotonic() >= deadline:
            silent = ", ".join(n.name for n in nodes if n.name not in renewed)
            raise UpgradeError(
                f"cannot tell who holds the lease: no held promoter tick from {silent} "
                f"within {TICK_TIMEOUT_SECONDS:.0f}s"
            )
        sleep(3)
    holders = [name for name, yes in renewed.items() if yes]
    if len(holders) != 1:
        raise UpgradeError(
            f"expected one node renewing the lease, found {len(holders)}"
            + (f" ({', '.join(holders)})" if holders else "")
        )
    return holders[0]


def _stage(node: Node, runner: Runner, names: list[str], stage: str) -> None:
    """Upload and syntax-check every file. Touches no installed file."""
    rc, _ = node.as_root(runner, f"mkdir -m 0700 {shlex.quote(stage)}")
    if rc != 0:
        raise UpgradeError(f"{node.name}: could not create {stage} (rc {rc}); nothing changed")
    for name in names:
        if name.endswith(".sh"):
            check, mode = 'bash -n "$N"', "0755"
        elif name.endswith(".py"):
            # Not py_compile, which would leave a __pycache__ behind.
            check = (
                "python3 -I -c 'import sys; p = sys.argv[1]; "
                'compile(open(p, "rb").read(), p, "exec")\' "$N"'
            )
            mode = "0755"
        else:
            check, mode = "true", "0644"
        # `cat`, not `install /dev/stdin`: sshd may hand over a socket, which
        # cannot be reopened by path.
        rc, _ = node.as_root(
            runner,
            "set -euo pipefail\n"
            f"T={shlex.quote(f'{INSTALL_DIR}/{name}')}; N={shlex.quote(f'{stage}/{name}')}\n"
            f'if test -e "$T"; then M=$(stat -c %a "$T"); else M={mode}; fi\n'
            'cat > "$N"\n'
            'chmod "$M" "$N"\n'
            f"{check}\n",
            node.rendered[name].encode("utf-8"),
        )
        if rc != 0:
            _discard_stage(node, runner, names, stage)
            raise UpgradeError(
                f"{node.name}: staging {name} failed (rc {rc}); no installed file was changed"
            )


def _discard_stage(node: Node, runner: Runner, names: list[str], stage: str) -> None:
    """Best effort: a leftover staging directory is untidy, not harmful."""
    staged = " ".join(shlex.quote(f"{stage}/{n}") for n in names)
    node.as_root(runner, f"rm -f -- {staged}; rmdir -- {shlex.quote(stage)}")


def _commit(node: Node, runner: Runner, names: list[str], stage: str, stamp: str) -> None:
    """Verify, back up and move every staged file, in one remote script."""
    quoted = " ".join(shlex.quote(n) for n in names)
    sums = "".join(f"{md5(node.rendered[n])}  {n}\n" for n in names)
    rc, _ = node.as_root(
        runner,
        "set -euo pipefail\n"
        "trap '' HUP PIPE\n"  # once started, finish without us
        f"cd {shlex.quote(stage)}\n"
        f"printf %s {shlex.quote(sums)} | md5sum -c --status\n"
        f"D={shlex.quote(INSTALL_DIR)}\n"
        f"for n in {quoted}; do\n"
        f'  if test -e "$D/$n"; then cp -a -- "$D/$n" "$D/$n.bak-{stamp}"; fi\n'
        "done\n"
        f'mv -f -t "$D" -- {quoted}\n'
        "cd /\n"
        f"rmdir -- {shlex.quote(stage)} || true\n",
    )
    if rc != 0:
        raise UpgradeError(
            f"{node.name}: installing failed (rc {rc}); stopped here. Its files may be old, "
            f"new or mixed: run without --apply to see. Backups end in .bak-{stamp}"
        )


def _node_uptime(node: Node, runner: Runner) -> float:
    """The node's own monotonic clock, in seconds (from /proc/uptime)."""
    rc, out = node.remote(runner, "cat /proc/uptime")
    try:
        return float(out.split()[0])
    except (IndexError, ValueError):
        raise UpgradeError(f"{node.name}: could not read /proc/uptime (rc {rc})") from None


def parse_systemctl_show(out: str) -> dict[str, str]:
    """`systemctl show -p A -p B` output as a dict.

    🚨 Parsed by KEY, never by position: systemd prints properties in its own
    order, not the order the `-p` flags were given (measured on a node,
    2026-12-01: Result, ExecMainStartTimestampMonotonic,
    ExecMainExitTimestampMonotonic, ExecMainStatus).
    """
    found: dict[str, str] = {}
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            found[key.strip()] = value.strip()
    return found


def _promoter_tick_after(node: Node, runner: Runner, after_s: float, sleep=time.sleep) -> None:
    """Wait for one promoter tick that STARTED after `after_s` (node uptime).

    STARTED, not merely exited: a tick that loaded the old code before the
    files moved and finished afterwards proves nothing about the new code.
    Both readings are the node's own monotonic clock, so no skew between this
    machine and the node enters the comparison.
    """
    deadline = time.monotonic() + TICK_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        rc, out = node.remote(
            runner,
            "systemctl show cluster-promoter.service -p Result -p ExecMainStatus "
            "-p ExecMainStartTimestampMonotonic -p ExecMainExitTimestampMonotonic",
        )
        props = parse_systemctl_show(out) if rc == 0 else {}
        try:
            started = int(props.get("ExecMainStartTimestampMonotonic", "0")) / 1e6
            exited = int(props.get("ExecMainExitTimestampMonotonic", "0")) / 1e6
        except ValueError:
            started = exited = 0.0
        if started > after_s and exited >= started:
            result, status = props.get("Result", "?"), props.get("ExecMainStatus", "?")
            if result == "success" and status == "0":
                return
            raise UpgradeError(
                f"{node.name}: first promoter tick after install failed "
                f"(Result={result}, status={status}); stopped here"
            )
        sleep(3)
    raise UpgradeError(f"{node.name}: no promoter tick within {TICK_TIMEOUT_SECONDS:.0f}s")


def run(
    nodes: list[Node],
    *,
    version: str,
    apply: bool,
    runner: Runner = _subprocess_runner,
    sleep=time.sleep,
    out=print,
    allowed: frozenset[str] = frozenset(),
) -> int:
    if version != INTEGRATION_VERSION:
        raise UpgradeError(
            f"this checkout renders {INTEGRATION_VERSION!r}, not {version!r}: "
            "check out the release tag you mean to install"
        )
    if refused := sorted(allowed & NEVER_ALLOWED):
        raise UpgradeError(f"{', '.join(refused)} says which node this is and cannot be allowed")
    if len(nodes) < 2:
        raise UpgradeError("nodes.json must list every node of the cluster, so at least two")
    check_checkout(version)
    for node in nodes:
        node.has_password = detect_password(node, runner)
        if not node.has_password:
            out(f"{node.name}: no Valkey password file; rendering without one")
        node.rendered = render(node)
    for node in nodes:
        check_identity(node, runner, allowed, out)
    plans: dict[str, list[str]] = {}
    for node in nodes:
        plans[node.name] = plan(node, installed_checksums(node, runner))
        out(
            f"{node.name}: {len(plans[node.name])} of {len(expected_files(node))} files differ"
            + (f": {', '.join(plans[node.name])}" if plans[node.name] else "")
        )
    units = {n: [f for f in p if f.endswith(UNIT_SUFFIXES)] for n, p in plans.items()}
    if any(units.values()):
        detail = "; ".join(f"{n}: {', '.join(u)}" for n, u in units.items() if u)
        out(f"systemd units differ ({detail}): run that node's install.sh instead")
        if apply:
            raise UpgradeError(
                f"refusing --apply while units differ ({detail}): run that node's install.sh "
                "instead; nothing was changed"
            )
    if problems := [text for node in nodes if (text := marker_problem(node, runner))]:
        for text in problems:
            out(text)
        if apply:
            raise UpgradeError(f"{'; '.join(problems)}. Nothing was changed.")
        return 1
    if not any(plans.values()):
        out(f"all {len(nodes)} nodes match {version}")
        return 0
    if not apply:
        return 1

    check_hold(nodes, runner)
    holder = lease_holder(nodes, runner, sleep)
    if holder != nodes[-1].name:
        raise UpgradeError(
            f"{holder} holds the lease, so it must be last in nodes.json: standby first. "
            "Nothing was changed."
        )
    out(f"{holder} holds the lease")

    stamp = f"{version}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    stage = f"{INSTALL_DIR}/.staged-{stamp}"
    for node in nodes:
        names = plans[node.name]
        if not names:
            out(f"{node.name}: already matches {version}")
            continue
        check_hold(nodes, runner, holder)
        _stage(node, runner, names, stage)
        try:
            check_hold(nodes, runner, holder)  # staging took time; this is the one that counts
        except UpgradeError:
            _discard_stage(node, runner, names, stage)
            raise
        _commit(node, runner, names, stage, stamp)
        after_s = _node_uptime(node, runner)
        if left := plan(node, installed_checksums(node, runner)):
            raise UpgradeError(f"{node.name}: still differs after install: {', '.join(left)}")
        _promoter_tick_after(node, runner, after_s, sleep=sleep)
        now = lease_holder(nodes, runner, sleep)
        if now != holder:
            raise UpgradeError(
                f"the lease moved from {holder} to {now} while {node.name} was upgraded; "
                "stopped here"
            )
        out(f"{node.name}: installed {len(names)} files, promoter tick OK, {holder} still leads")

    mismatched = [n.name for n in nodes if plan(n, installed_checksums(n, runner))]
    if mismatched:
        raise UpgradeError(f"final check: {', '.join(mismatched)} do not match {version}")
    out(f"all {len(nodes)} nodes match {version}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--nodes", required=True, type=pathlib.Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--allow-setting-change",
        action="append",
        default=[],
        metavar="NAME",
        help="accept a change to ONE promoter setting, named as the refusal names it "
        "(for example base-grace or settle_delay); repeat for each",
    )
    args = parser.parse_args(argv)
    try:
        return run(
            load_nodes(args.nodes),
            version=args.version,
            apply=args.apply,
            allowed=frozenset(args.allow_setting_change),
        )
    except UpgradeError as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
