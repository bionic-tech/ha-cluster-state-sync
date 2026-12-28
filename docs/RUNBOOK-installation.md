# Installation runbook

Two scenarios — new to Home Assistant, or already running it — and the
requirements that decide whether this will work for you at all. **Read section 1
before anything else.** It rules some setups out.

> **Unfamiliar with a term used here?** [GLOSSARY.md](GLOSSARY.md) defines every
> one, assuming no Home Assistant, Docker or clustering background.

> **Want it worked through instead?** [EXAMPLE-two-node-install.md](EXAMPLE-two-node-install.md) is one concrete pass through this runbook with every value filled in, ending in a drill
> that proves the failover. This page is the reference; that one is the
> walkthrough.

## 0. The shortest useful version

If you read nothing else:

1. **Get a working Home Assistant first** and use it for a week. This replicates
   what you have; replicating something you do not yet understand teaches you
   nothing (§3).
2. **Back it up and copy the backup off the machine** (§4 Step 2).
3. **Put Valkey somewhere that is neither Home Assistant machine** (§6). On one
   of them, it dies exactly when you need it.
4. **Do the levels in order and stop between them** (§2). Level 1 is useful on
   its own and takes ten minutes.
5. **The primary joins before the standby.** Always. The go-bag flows leader →
   standby, so the node with real data must lead first (§5).
6. 🚨 **If any of your devices are on USB sticks, read
   [GUIDE-radios.md](GUIDE-radios.md) before buying hardware.** How a radio is
   attached decides whether it can fail over at all, and a directly-attached
   stick never can.

---

## 1. Will this work for me?

This ships in two halves, and they have very different requirements.

| Half | What it is | What it needs |
|---|---|---|
| **The integration** | The custom component. Mirrors entity state to a shared store and restores it at startup. | Any Home Assistant that accepts custom components. |
| **The host bundle** | Generated shell, systemd units and the promoter. Does the actual failover. | Root on the host, `systemd`, `python3` — and, *as generated today*, the `docker` CLI. |

### By installation type

| Your Home Assistant | Integration | Host bundle | Notes |
|---|---|---|---|
| **Container / Docker** | ✅ | ✅ | What this is built and tested against. |
| **Supervised** | ✅ | ⚠️ | You have host root, so the bundle *can* install — but the Supervisor also manages the Home Assistant container and will fight anything that stops it behind its back. Untested. |
| **Home Assistant OS** | ✅ | ⚠️ | No host shell, so the bundle *as generated today* cannot install. **This is a packaging gap, not a limitation of HA OS** — see below. |
| **Core (venv / bare metal)** | ✅ | ⚠️ | Not supported *today*, but nothing fundamental is in the way — see below. |

### Core on bare metal — why it is ⚠️ and not ❌

Bare metal has everything the host bundle actually needs: root, `systemd`,
`python3`. It is better placed than Supervised and far better placed than HA OS.
The blocker is narrower than "it will not work" — the generator only knows how to
emit `docker` commands, and there are exactly two places it does so:

| Where | What it emits | The bare-metal equivalent |
|---|---|---|
| `notify_master/backup/fault.sh` | `docker stop \| start homeassistant` | `systemctl stop \| start home-assistant@homeassistant` |
| `cluster-fileset-pull.sh` | `docker run --entrypoint python3 <ha-image>` | the Core venv's own `python3` |

The second is *easier* on bare metal, not harder. That container exists only to
borrow a Python that has `cryptography` — and a Core venv already has it, because
Home Assistant depends on it.

So this is a missing option in the generator (a "how do I restart Home Assistant"
choice, alongside the existing `NETWORK_MODE`), not a property of bare metal. If
you are on Core and want Level 4, that gap is the thing to raise — and it is
small.

### Home Assistant OS — corrected 2026-09-08

**This runbook previously said automatic failover was "not possible" on HA OS.
That was wrong**, and it had been steering people away from a supported install
type for no good reason.

The Supervisor REST API documents exactly what a promoter needs:

```
POST /core/stop      Stop the Home Assistant core container
POST /core/start     Start it again
POST /host/reboot    /host/shutdown
```

An add-on can request `hassio_api: true` with `hassio_role: homeassistant` and
`map: homeassistant_config` for read/write config access. **And add-ons are
separate containers managed by Supervisor, so a promoter add-on keeps running
while Core is stopped** — which is exactly the property a promoter must have.

So the real position is: **failover on HA OS needs the promoter delivered as an
add-on rather than as systemd units, and that add-on does not exist yet.**
Arguably it is the *more* native delivery vehicle for every install type, not
just this one.

**Until it exists, stop at Level 2 on HA OS.** Everything up to that point works
and is useful. Level 4 needs a packaging change, not a different operating
system.

### Do you have radios? (Zigbee, 433 MHz, Z-Wave)

**This decides more than the installation type does**, and it is the part people
discover too late.

| How the radio is attached | Fails over? |
|---|---|
| Plugged into one Home Assistant machine | ❌ **never** — no software moves a plug |
| USB-over-IP (VirtualHere, `usbip`) | ✅ on host loss; ❌ on a Home-Assistant-only failure |
| Behind its own network daemon (Zigbee2MQTT, deCONZ, Z-Wave JS) | ⚠️ only if that daemon is itself highly available |
| No radios — all Wi-Fi / cloud | ✅ nothing to do |

If any row above is not the last one, read **[GUIDE-radios.md](GUIDE-radios.md)**
before you go further. It also covers the `/dev/serial` bind mount you will need
on **both** nodes, without which every radio fails to open with `[Errno 2]`.

### You also need

- **A Redis-compatible store.** Valkey 8.x or Redis 7+. See section 6 for where
  to put it — the answer is *not* "on one of the Home Assistant machines" if you
  want failover.
- **Two machines**, if you want failover. One machine still buys you something
  (Level 1), just not high availability.
- **The same clock**, roughly. Snapshot ages and lease TTLs are wall-clock. NTP
  on both is enough.

---

## 2. Decide how far you are going

You do not have to do all of this, and each level is useful on its own.

| Level | What you get | What it costs |
|---|---|---|
| **1 — one node** | Entity state survives restarts, restored before automations run. | Integration + a Redis/Valkey. Ten minutes. |
| **2 — two nodes** | Both mirror to a shared store. A standby can be promoted **by hand** and comes up with current state. | Second machine, same secret and namespace. |
| **3 — + go-bag** | The standby also inherits *identity* — users, tokens, integrations — so nobody has to log in again after a promotion. | Fileset replication on. More storage. |
| **4 — + host bundle** | **Unattended failover.** A promoter takes a lease and promotes the standby on its own. | Root and `systemd`. Not possible on HA OS; not yet wired up for Core (§1). |

Most people should do 1, live with it for a week, then decide.

---

## 3. Before you start — have you run Home Assistant before?

This is about **you**, not about any particular machine. A fresh machine at the
onboarding wizard is normal and expected later on; never having run Home
Assistant is a different problem.

**Do not try to install this alongside your first setup.** Get a working Home
Assistant first — one you have used, broken, fixed, and taken a backup of. This
integration replicates whatever you have; replicating an empty instance you do
not yet understand teaches you nothing and hides its own mistakes.

1. **Install Home Assistant normally.** If failover is your goal, choose the
   **Container/Docker** installation — today it is the only one the whole thing
   works on out of the box. **Home Assistant OS cannot reach Level 4 today**
   — not because it is incapable, but because the promoter is not yet packaged
   as an add-on (§1): it is the one option that closes Level 4 permanently, because there is
   no host shell to install anything into. Core on bare metal is a reasonable
   second choice — it needs one generator change, not a migration (§1).
2. **Use it for a week.** Add your devices. Build a dashboard. Take a backup and
   restore it once, so you know that works.
3. **Then continue below**, treating that instance as your primary.

> **A fresh machine is not this section.** If you already run Home Assistant and
> are building a *second* node, its brand-new install sitting on the onboarding
> wizard is exactly where it should be — that is Step 4, not this. Do not follow
> the "use it for a week, add your devices" advice above on a standby: the go-bag
> replaces its `.storage` wholesale at Level 3, so every one of those devices is
> work you would do twice.

---

## 4. Building the cluster

The normal case, whether you have one machine or two, and the order matters.
Steps 1–3 are everything a single node needs. Step 4 onwards adds the standby.

### Step 1 — stand up the store

Somewhere that is **not** either Home Assistant machine (section 6). Minimal
Valkey:

```yaml
services:
  valkey:
    image: valkey/valkey:8.1
    command: >-
      valkey-server --requirepass CHANGE-ME
      --maxmemory 1gb --maxmemory-policy noeviction --appendonly yes
    ports: ["6379:6379"]
    volumes: ["./data:/data"]
    restart: unless-stopped
```

`noeviction` is not optional if you go as far as Level 3: an eviction takes out
a blob the manifest still references, and the standby stages a broken go-bag.

### Step 2 — back up the primary, properly

Before the integration touches it.

**Use Home Assistant's own backup.** Settings → System → Backups → Create
backup. It is better than anything you can do with `tar` from outside, for one
specific reason: the recorder **locks the database for writes** for the duration
(`recorder/backup.py`, `async_pre_backup`). A raw `tar` of a live `/config`
copies SQLite while it is being written and can hand you a torn database that
looks fine until you restore it.

You can also **exclude the database**, which is usually right here — you are
protecting your *identity and configuration*, not your history, and it takes the
archive from gigabytes to a few hundred megabytes.

🚨 **Then copy it off the host.** Backups land in `/config/backups` by default —
on the machine you are about to modify. A backup that lives on the box it is
protecting is not a backup:

```bash
scp <primary>:/path/to/config/backups/<backup>.tar ./
```

**Also take a small, byte-exact copy of `.storage`.** It is about 100 MB, it
takes seconds, and it works even when Home Assistant will not start — which is
exactly when you will want it. `.storage` is the identity this integration
replicates, so it is the part worth having twice:

```bash
docker exec <ha-container> tar -C /config -cf - .storage | zstd -o storage-$(date +%F).tar.zst
```

🚨 **Run that `tar` inside the container.** A host-side `tar` as a normal user
silently skips root-owned `0600` files — including `.storage/auth`, which holds
every refresh token — and exits `0` with a plausible-looking archive. That
mistake produced a 415 MB backup containing no credentials at all on this
project once. Verify before trusting it: the archive must contain
`.storage/auth`, and that file must list your tokens.

### Step 2b — optional: prove the store on the standby first

Skip this if your primary is healthy and you are confident in the store.

Do it if either of these is true: **your primary is fragile in any way** — a
degraded array, a disk you do not trust, no recent restore test — or you simply
want to know the store works before touching anything that matters.

The idea is to spend the risk on the machine that has nothing to lose. Configure
the integration on the **standby** first, in a **throwaway namespace**, and check
one reading. It proves four things at once:

- the store's hostname resolves from the node
- TLS verifies against whatever CA you gave it
- the username and password actually work
- the integration loads and its entities appear

If any of those is wrong you find out on the machine you can rebuild, rather
than on the live one.

1. Get through the standby's Home Assistant onboarding (Step 4's note applies —
   do not invest in it).
2. Add the integration with your real store details, but **namespace `smoke`**,
   fileset **off**.
3. Check **Backend** reads `on`. That single reading is the whole test.
4. **Delete the config entry afterwards.** It rejoins properly at Step 4 with the
   real namespace.

`smoke` is isolated from your real namespace in the store, so nothing this writes
can reach production data. If you like, clear it up afterwards:

```bash
redis-cli ... --scan --pattern 'ha:cluster_state_sync:smoke:*' | xargs -r redis-cli ... DEL
```

> This is a pre-flight, not a scenario. It does not replace Step 3 — the primary
> still joins first, and for the reason given there: the go-bag flows leader →
> standby, so the node with real data must lead before anything can flow.

### Step 3 — the primary joins first

**Always the node with your real configuration, before the empty one.** The
go-bag flows leader → standby, so you want the node that has something worth
copying established as leader before anything can flow the other way.

Copy `custom_components/cluster_state_sync/` into your config directory, restart,
then **Settings → Devices & Services → + ADD INTEGRATION → "Cluster State Sync"**.

- Accept the no-warranty notice.
- **direct**, not sentinel.
- Host, port, username, password, TLS as your store requires.
- **Namespace**: anything; `prod` is fine. Write it down.
- **Cluster secret**: generate one and **store it somewhere you will find it
  again.** The second node needs the identical string.
- **Node ID**: leave the suggested default. It is `hostname-<6 chars of the
  install UUID>` and is unique per instance by construction. Two machines from
  one compose file share a hostname, and identical node IDs mean both halves of
  the cluster claim one identity.
- **Fileset replication: off** for now.

> **On the database number.** It is any of 0-15 and the integration defaults to
> **2**, not 0, on purpose: someone reusing an existing central Redis almost
> certainly has data in db 0 already, and the db number is how you keep this
> integration out of their way — the same isolation a separate database gives
> you in one PostgreSQL server. On a dedicated instance the number is arbitrary.
>
> What matters is that **both nodes use the same one**. Leaving the default is
> the least error-prone choice, because the second node's form pre-fills with it;
> pick anything else and you have to remember to change it twice. Get it wrong
> and both nodes report `Backend: on`, write to different databases, and never
> see each other.


Check **Backend** reads `on`. That one reading proves the host resolves, TLS
verifies, and the credentials work.

**Stop here for at least a day.** This is Level 1, it is doing something useful,
and if anything is wrong you want to find out now rather than with two nodes in
play.

### Step 4 — the second node

**This is where a fresh install belongs.** Build the machine, install Home
Assistant on it, and let it sit at its onboarding wizard — then work through the
wizard quickly and add the integration the same way as Step 3.

> **What you create during that onboarding is temporary.** At Level 3 the go-bag
> replicates `.storage`, which includes `auth`, `auth_provider.homeassistant` and
> `onboarding` — so the first promotion replaces this node's users, passwords and
> refresh tokens with the primary's. Afterwards you log in here with your
> **primary's** credentials. That is the feature working; it is not obvious from
> the wizard in front of you. Do not spend time on this instance's setup, and do
> **not** "restore from backup" during onboarding — that gives you two instances
> claiming one identity before anything exists to arbitrate.

Same namespace. **Same secret.** Different node ID (the default already is).
Fileset off **for now** — it goes on at Step 6, on this node too. See the note
there for why "primary only" is not the rule it looks like.

Optionally, prove the plumbing in a throwaway namespace like `smoke` first, then
switch to the real one — the second node starts publishing its own empty state
the moment the wizard finishes, and that does not belong in your real namespace.

### Step 5 — leadership

Both nodes default to `leadership_source: always`, meaning both write. Once both
are healthy, switch both to **`lease`**. From here only the lease holder writes,
and the split-brain guard is actually doing something.

### Step 6 — the go-bag (Level 3)

Enable fileset replication **on both nodes, primary first** — and only after
Step 5 has put both of them on `lease`.

> **This used to say "primary only", and that was wrong.** The setting has two
> jobs. It gates **publishing**, which is leader-only at runtime — so a standby
> holding no lease publishes nothing, and the split-brain the old wording feared
> cannot happen once Step 5 is done. It also gates **what the bundle emits**:
> `fileset_pull.py`, `cluster-fileset-swap.sh`, `cluster-fileset.key` and
> `cluster_promoter.py` all sit behind it. Leave it off on the standby and
> Step 7 installs a bundle that can neither receive the go-bag nor promote onto
> it — and the only symptom is a timer skipping quietly, once a minute, forever.
>
> Order still matters: turn it on at the primary, confirm it is publishing, then
> turn it on at the standby.

🚨 **This is the destructive step.** The go-bag replaces the standby's
`.storage` with the primary's. Enable it while leadership points the wrong way
and you overwrite your real node with your empty one. Everything before this is
reversible; this is not.

### Step 7 — the host bundle (Level 4)

Generate it from the wizard, copy to `/etc/cluster-sync/` on **both** hosts, read
the generated `INSTALL.md`, set `NETWORK_MODE`, enable the timers.

The first tick takes the lease, calls that a promotion, and runs
`notify_master.sh` — which stops Home Assistant, swaps `.storage` and starts it
again. Do this when you are in front of the machines, not on a Friday.

> The promoter ships **inside** the integration, at `scripts/cluster_promoter.py`.
> It is inert there: the integration reads it as text and emits it for you to
> install deliberately. Copying the integration does not install the promoter.

**Upgrading later: every node, or none.** Updating the integration (HACS)
never touches `/etc/cluster-sync/`. Install a new release on ALL nodes with
`scripts/upgrade_host_bundle.py`, which renders each node's bundle with that
node's values and stops at the first failure:

1. **Check that a node leads**: **Cluster leader** on the panel names it. If it names
   none, do [this](#if-no-node-leads) first.
2. **Hold both nodes, before anything restarts Home Assistant.** On each one:
   `sudo /etc/cluster-sync/cluster-hold.sh on "bundle upgrade"`. Then
   `cluster-hold.sh status` must show `hold ON` for `(local)` and `(cluster)` on both.
   - The leader needs its own local hold as well as the cluster-wide one: without it, a
     Home Assistant restart there replaces yours with an automatic hold that ends after
     300 seconds. The script refuses that automatic hold.
   - From here until step 7 there is no automatic failover.
3. **Update the integration on the leader** and restart Home Assistant. Give it a minute
   once it is up: it publishes its Home Assistant version, and a standby refuses to
   promote until that is there and matches its own image. If the standby's Home
   Assistant is running too, update it there as well.
4. **Prepare the script** on a machine with Python 3.14.2 or later that can reach every
   node with an SSH key and passwordless `sudo`. Use a clean checkout at the release tag
   (`v<version>`); anything else is refused. It imports the integration, so it needs
   Home Assistant's Python packages. Use a virtualenv outside the checkout:

   ```bash
   python3.14 -m venv ../venv && ../venv/bin/pip install -r requirements-dev.txt
   cp docs/examples-upgrade-nodes.json ../nodes.json
   ```

   Fill in `../nodes.json`: every node, standby first, current leader last.
5. **Dry run**, which changes nothing:
   `../venv/bin/python scripts/upgrade_host_bundle.py --nodes ../nodes.json --version <version>`.
   Upgrading from 0.6.3 or earlier, it names `presence-file` as a setting only in
   the render: that is the new disk check. Accept it with
   `--allow-setting-change presence-file` on both runs.
   - Then it reports that `.cluster_sync_present` is missing on each node. That
     file sits beside the hold flag and tells the promoter the config disk is
     mounted; without it the node refuses every failover. The script never
     creates it. It prints which disk the config path is on: check that is the
     disk you expect, not your root filesystem under an unmounted path, then run
     the `sudo touch ...` it prints on that node. (`install.sh` creates the file
     too, so a node installed with 0.7.0 or later already has it.)
6. **The same command with `--apply`.** It refuses if any node, even one that needs no
   change, does not see the cluster-wide hold. It also needs the promoters' journals to
   show exactly one node renewing the lease, and that node must be the last in
   your file. It stops if the lease moves.
7. **Lift the hold** once the dry run says all nodes match and the leader's journal still
   says `Renewed the lease`: [leader first](GUIDE-infrastructure.md#clearing-the-hold-the-leader-first).
   The script never lifts it. If a node then says `REFUSING to promote`, see
   [Troubleshooting](TROUBLESHOOTING.md#a-node-says-refusing-to-promote).

#### If no node leads

A held node renews a lease it has but never takes a free one. So if the lease ran out
during a hold, no node leads until the hold is lifted, and the upgrade script refuses.

This order is for a cold standby: Home Assistant runs on exactly one node, and is
stopped on the other. If it runs on both, or on neither, stop: decide which node has the
configuration you want before you lift anything. On a warm cluster do not use it either:
taking the lease can stop Home Assistant and replace its configuration with the
replicated copy.

1. On both nodes, `journalctl -u cluster-promoter -n 5` must show a maintenance hold and
   `Not holding the lease`. If it shows an error instead, fix that first; it is usually
   the store.
2. On the node where Home Assistant is **stopped**, run `cluster-hold.sh on`, and check
   that `status` shows `hold ON  (local)`. This is what keeps it from taking the lease.
3. On the node where Home Assistant is **running**, check three things:
   - It answers on that host, at the `HA_URL` in `/etc/cluster-sync/cluster-promoter.sh`.
   - `/run/cluster-sync/release-holddown` is missing, or more than 15 minutes old. If it
     is newer, wait: lifting the hold now would stop Home Assistant.
   - With compose, the compose file still names the version that is running. Taking the
     lease can run `up -d`.
4. There, run `cluster-hold.sh off`. Wait a minute. **Cluster leader** on the panel must
   name this node. Do not rely on `vrrp-state` here: it may have said `MASTER` all along.
   If the panel does not name it, run `on` again and read the journal.
5. There, run `cluster-hold.sh on` again. Both nodes are now held and one leads: carry on
   from step 3 of the upgrade.

What a refusal means:

- **"nodes.json does not describe this host"**: a setting in that node's
  installed files (how Home Assistant is started, for example) differs from what
  your file would produce. Settings are named, values are not shown. Fix the
  file. If the release notes say that setting changed, accept it by name with
  `--allow-setting-change <name>`, once per setting.
- **"cannot be read from ...; compare it by hand"**: the installed file does not
  show that setting in a form the script knows, usually because someone edited
  it. The upgrade would replace that edit. Compare the file with what you want,
  put the value in your file, then accept it with `--allow-setting-change <name>`.
- **"would refuse every failover"**: the marker is missing; see step 5.
- **"holds no .storage"**: the config disk on that node is probably not mounted.
  Mount it. Do not create the marker by hand there.
- **"is a symlink"**: a file it would replace is a link. Put a real file there.
- **"units differ"**: a systemd unit or the tmpfiles fragment changed, on disk in
  `/etc/cluster-sync/` or in the copy systemd reads. Regenerate that node's
  bundle and run its `install.sh`. The wizard writes only the bundle of the node it
  runs on, so Home Assistant has to be running there.
- **"may be old, new or mixed"**: the connection was lost while files were being
  moved. Keep the hold ON and do the dry run again to see. Replaced files have a
  `.bak-<version>-<time>` copy beside them; there is no automatic rollback.

Only known settings are compared. Any other hand edit to a file the dry run
lists is replaced without a warning, and survives only in its `.bak-*` copy.

A lost connection before that point changes no installed file. It can leave a
`/etc/cluster-sync/.staged-*` directory, which nothing reads and you can delete.

The `bundle_parity` repair fires at once when the nodes' fingerprints disagree.
When a node, fingerprint or release stamp is missing, or the stamps differ, it
waits for a second bad check in a row (checks are hourly), so one missed
heartbeat does not raise it. It exists because a standby once ran a decider 38
days older than its leader, unnoticed.

---

## 5. Why that order

| Rule | Because |
|---|---|
| Store before either node | Neither node completes setup without a reachable backend. It tests the connection before saving. |
| **Primary before secondary** | The go-bag flows leader → standby. The node with real data must be the established leader before anything can flow. |
| Backup before the primary | You are modifying a live system. |
| Smoke test on the standby *(optional, 2b)* | Spends the risk on the machine that has nothing to lose. Worth it when the primary is fragile. |
| `lease` after both are up | With one node configured, a lease just means "I lead", which proves nothing. |
| Go-bag after leadership | It is the destructive step, and it follows leadership. |
| Host bundle last | It is the only part that stops and starts Home Assistant on its own. |

---

## 6. Where does Valkey go?

**Not on either Home Assistant machine, if you want failover.**

The reason is simple and worth sitting with: if the store lives on node A and
node A dies — which is the exact case failover exists for — the survivor cannot
reach it. This integration **fails closed**: a backend it cannot reach is not a
yes, so no promotion happens. You have built a failover system that stops working
in precisely the situation it was built for.

| Placement | Verdict |
|---|---|
| Third machine (NAS, ops box, Pi) | ✅ Correct. It only needs to be reachable and small. |
| On one of the two nodes | ❌ Defeats the purpose, as above. |
| On both, replicated | ⚠️ Sentinel support exists in the code but is **deferred and untested**. Do not rely on it. |
| Same machine, single node (Level 1) | ✅ Fine. There is no failover to defeat. |

It does not need to be powerful. Budget roughly 1 GB of memory if you go to
Level 3, and rather less if you stop at Level 2.

---

## 7. Two failures that look like success

Both present as entirely green on both nodes, which is why they are worth
knowing in advance.

**Different cluster secrets.** Both nodes report `Backend: on` and mirror
happily, and neither can read the other's entries. The tell is `Entities
restored: 0` after a promotion, and a log line about entries skipped as
unreadable.

**Different namespaces.** Two perfectly healthy clusters of one node each. The
tell is `Cluster leader` naming *itself* on both nodes at once, with `Backend`
on.

If you take one thing from this document: **check the secret and the namespace
match before you debug anything else.**

---

## 8. How to find the values the wizard asks for

<details>
<summary><strong>Expand — every wizard field, and where its value comes from</strong></summary>


Most of the form is obvious. These are the ones people get stuck on, with the
command that answers each. Run them on the **host**, not inside Home Assistant.

### Home Assistant container name

```bash
docker ps --format '{{.Names}}\t{{.Image}}' | grep -i home-assistant
```

Whatever is in the first column. It is often `homeassistant`, but not always —
one node in this project's own fleet calls it `home-assistant-2`, which is
exactly the sort of thing that makes a copied command fail confusingly.

### Home Assistant config path ON THE HOST

Not `/config` — that is the path *inside* the container. The wizard wants the
host directory behind it:

```bash
docker inspect <container> --format '{{range .Mounts}}{{.Type}} {{.Name}} {{.Source}} -> {{.Destination}}{{println}}{{end}}' | grep -i config
```

**Read the `Type` first, because `.Source` is only trustworthy for one of them.**

- `bind` — the answer is `.Source`. Done.
- `volume` — **`.Source` is a lie for this purpose.** It reports Docker's own
  bookkeeping mountpoint under the Docker root
  (`/var/lib/docker/volumes/<name>/_data`, or wherever `Docker Root Dir` points).
  Ask the volume where the data really is:

  ```bash
  docker volume inspect <name> --format '{{.Options}} {{.Mountpoint}}'
  ```

  A `local` volume declared with `o=bind` — which is what `docker compose`
  produces from a `driver_opts: {type: none, o: bind, device: /some/path}`
  block — has the real path in `Options.device`. **That** is the answer, not the
  mountpoint.

🚨 **Why this is not pedantry.** A volume's bookkeeping mountpoint exists only
while a container is using it. Docker mounts it on container start and unmounts
it on stop:

```
WHILE RUNNING   mount | grep _data  ->  1 line
docker stop <container>
WHILE STOPPED   mount | grep _data  ->  0 lines   # unmounted
```

The go-bag swap runs **while Home Assistant is stopped** — that is the whole
point of it. Give the wizard the bookkeeping path and `cluster-fileset-swap.sh`
will stop Home Assistant, write the promoted `.storage` into an empty directory
on whatever filesystem the Docker root lives on, and start Home Assistant again
— which re-binds the real volume and hides the write completely. The promotion
reports success, the logs are clean, and nothing was restored. Verify by
checking the answer holds when the container is *down*:

```bash
docker stop <container>
ls -d <your answer>/.storage && echo "OK — real path"
docker start <container>
```

**Also check for a `config` level, and do not assume it from the other node.**
Two hosts built from different compose files routinely differ by exactly one
path component — `/mnt/data/homeassistant` on one, `/mnt/data/homeassistant/config`
on the other. `.storage` is the marker: whichever directory directly contains
it is the answer.

### The user Home Assistant runs as (`ha_uid`)

```bash
docker exec <container> id
```

`uid=0(root)` means the wizard's default of 1000 is wrong for you. Getting this
wrong makes the generated bundle create files Home Assistant cannot read, and
the failure looks like the integration simply not appearing.

### The container's IP and docker network (warm standby only)

```bash
docker inspect <container> --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{$v.IPAddress}}{{println}}{{end}}'
docker inspect <container> --format '{{.HostConfig.NetworkMode}}'
```

The second one is also the answer to `NETWORK_MODE` in the generated scripts.

### Your Valkey or Redis details

Is it reachable, and does it want a password?

```bash
# plaintext instance
redis-cli -h <host> -p <port> PING          # PONG, or NOAUTH if it needs auth

# TLS-only instance — no redis-cli needed
openssl s_client -connect <host>:<port> -servername <host> </dev/null 2>/dev/null \
  | grep -E 'Verify return code|subject='
```

`NOAUTH Authentication required` means you need a username and password.
`Verify return code: 0 (ok)` means your CA trusts it; anything else means you
need to point the wizard at the right CA file.

### The TLS CA path

The wizard wants the path **inside the Home Assistant container**. The simplest
reliable answer is to put the CA under `/config`, because that directory is
already bind-mounted and needs no container recreate:

```bash
cat /path/to/your-ca.crt | docker exec -i <container> sh -c 'cat > /config/your-ca.crt'
```

then give the wizard `/config/your-ca.crt`. Verify it landed and parses:

```bash
docker exec <container> python3 -c \
  "from cryptography import x509; \
   print(x509.load_pem_x509_certificate(open('/config/your-ca.crt','rb').read()).subject.rfc4514_string())"
```

(The Home Assistant image has no `openssl` binary, which is why that check uses
Python.)

### Cluster secret

There is nothing to look up — you generate it, and it must be **identical** on
both nodes:

```bash
openssl rand -base64 32
```

Save it somewhere you will find it again before you type it in. A mismatch is
one of the two failures that look entirely green on both nodes (§7).

### Node identifier

Leave the suggested value. It is `hostname-<6 chars of the install UUID>` and is
unique per instance by construction. Two machines built from one compose file
share a hostname, and identical node ids mean both halves of the cluster claim
one identity.

### Peer host

Required by the form and currently **read by nothing** — a leftover from the
tier-1 rsync that ADR-006 retired. Put the other node's hostname; the form will
not submit while it is blank.

</details>

---

## Removing it again

Removing the integration does **not** remove what it generated on the host, and
nothing else will tell you that.

1. **Delete the config entry** — Settings → Devices & Services → Cluster State
   Sync → the three-dot menu → Delete. This stops the mirroring and removes the
   entities and the device.
2. **Delete the integration folder** — `config/custom_components/cluster_state_sync/`
   — then restart Home Assistant.
3. **Stop and remove the host units**, on **both** nodes, if you installed the
   bundle:
   ```bash
   sudo systemctl disable --now cluster-promoter.timer cluster-fileset-pull.timer
   sudo rm -f /etc/systemd/system/cluster-promoter.{service,timer}
   sudo rm -f /etc/systemd/system/cluster-fileset-pull.{service,timer}
   sudo systemctl daemon-reload
   sudo rm -rf /etc/cluster-sync /run/cluster-sync
   ```
   🚨 **Leave the promoter running and you keep a timer taking a lease and
   restarting Home Assistant on leadership changes, with nothing left to explain
   why.** This is the step people forget.
4. **Check the firewall**, for a warm-standby install. If a follower ruleset was
   loaded, the node is still gated: `sudo nft list ruleset`. The bundle ships
   `nft-safety-revert.sh` for exactly this.
5. **Optionally clear the shared store** — the snapshot and go-bag outlive the
   integration:
   ```bash
   redis-cli ... --scan --pattern 'ha:cluster_state_sync:<namespace>:*' | xargs redis-cli ... DEL
   ```

Moved here from the README on 2026-09-12.
