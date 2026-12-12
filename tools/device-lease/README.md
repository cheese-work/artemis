# DLP-1 registry, broker, queue, resume and recovery

Authority generation and the G4-gated phase 3 preparation runbook are in
[CUTOVER.md](CUTOVER.md). No live authority switch is performed here.

The additive SmartQA HTTP contract is documented in
[SMARTQA-EXTENSIONS.md](SMARTQA-EXTENSIONS.md) (CHE-4515). Its backend stays
unconfigured in production; phase 1 installs no second allocating authority.

`registry.py` is a standard-library inventory and candidate filter for the
CHE-4285 rev 4 protocol. It performs no ADB, network, Multica or lease operation.
The existing SmartQA lease API keeps its CHE-2099 behavior. The broker core below
shares its transaction and canonical identity primitives.

`DeviceRegistry.load(path)` reads a trusted UTF-8 JSON array:

```json
[
  {
    "device_id": "rig-phone-1",
    "aliases": ["usb-fixture-1", "192.0.2.10:5555"],
    "pool": "rig",
    "model": "Fixture phone",
    "api": 34,
    "abi": "arm64-v8a",
    "restricted": false,
    "identity_confirmed": true
  }
]
```

This example is synthetic, not a live-device inventory. Canonical ids and aliases
come from a trusted identity source or verified inventory. Never infer identity
from a matching model, an IP address or a transport's appearance. Alias changes
require a new registry snapshot. Duplicate canonical ids and aliases shared by
different records reject the entire snapshot; insertion order never picks a winner.
Records are immutable. Malformed metadata raises `ValueError`; unreadable inventory
files raise `OSError`. Callers must leave admission closed on either error.

`resolve(alias)` returns the same `Device` for its canonical id, USB serial and
wireless aliases, or `None` for an unknown alias. Metadata includes `pool`, `model`,
`api`, `abi`, `restricted`, `identity_confirmed` and `restricted_policy`.
Unknown model, API and ABI values stay `None`; they are not guessed.

`eligible(alias, state, route="raw_adb")` requires a registered device, confirmed
identity and a fresh `device` state for that alias. Supply the state from trusted
discovery; inventory never caches readiness. Every other state, including
`unauthorized` and `no permissions`, is refused. New records default to restricted
and unconfirmed. This function does not check observation age: the caller must
expire stale observations before filtering candidates.

Restricted devices are refused for raw ADB. The only recognized restricted policy
is `restricted_policy="che-2129"`, with `route="che-2129"` and confirmed identity.
That result means the device is a candidate for the existing audited CHE-2129
command route; it never enables a shell, sync tunnel or root. Unknown policies
and unknown routes fail closed.

The default registry always contains `500c592` in pool `root`, restricted and
unconfirmed, with unknown model/API/ABI. It stays restricted if an inventory row
renames it or supplies `restricted=false`. There is no identity confirmation or
grant for that device in this change. CHE-2082/G5 still requires the device owner's
identity confirmation and per-device grant before any use. Pool membership grants
no permission, including root permission.

Eligibility is not admission. Consumers must still enforce device grants, Android
squad admission, testcase reviews, qualification, existing claims, Artemis execution
locks, lease ownership and leader-verified cleanup/release. The broker, recovery,
remote gateway and live-device recovery work are separate slices. No code here
starts or restarts an ADB server or changes a live device policy.

Run the hermetic tests from the repository root:

```sh
python3 tests/unit/runtime/test_device_registry.py -v
```

The same tests are discovered by the repository's normal pytest unit suite.

## AVD lifecycle metadata (source schema only)

`kind` defaults to `physical` for existing records. Physical records cannot use
pool `avd` or carry AVD lifecycle fields. A snapshot may additionally contain
**one** record with `kind="avd"` and `pool="avd"`. It uses the same canonical
registry, queue and SQLite occupancy as physical devices; aliases add no slots.
This schema change does not edit the live ten-device fleet or release an old AVD.

The synthetic complete example is
[`tests/fixtures/device_lease/avd.json`](../../tests/fixtures/device_lease/avd.json).
Its paths, names, digests and ports are fixtures, not verified target bindings.
Required AVD fields are:

| Fields | Validation / meaning |
| --- | --- |
| `avd_name` | Literal AVD name: leading alphanumeric, then alphanumeric, `_`, `.` or `-`; never a path or command. |
| `avd_data_path` | Absolute canonical real data-directory path, with no symlink alias, traversal or trailing separator. |
| `avd_definition_path` | Absolute canonical path of the trusted AVD definition (`.ini`). |
| `console_port`, `adb_port` | Fixed integer pair: even console port 5554–5682 and ADB port equal to console + 1. Booleans and strings are invalid. |
| `aliases` | Must contain `emulator-<console_port>`; may also contain `127.0.0.1:<adb_port>`. No duplicates or other endpoints. The canonical ID must differ from both endpoints. |
| `api`, `abi` | Positive integer API and nonempty trimmed ABI; no inferred guest identity. |
| `emulator_path`, `emulator_sha256` | Canonical absolute emulator executable path and pinned lowercase SHA-256. |
| `config_sha256`, `image_sha256` | Pinned lowercase SHA-256 of `config.ini` and the immutable system-image manifest (binding the image files and their digests). |

All three paths must equal their resolved spelling on the loading host; existing
symlink prefixes are rejected. Paths may be absent: loading metadata does not
verify file existence, contents, open userdata, process ownership or port state.
Hashes are expected identities, not evidence that a binary or image was checked.
The trusted lifecycle worker must independently verify those bindings before use
and revalidate them to prevent path/process replacement. Missing or malformed
metadata rejects the complete snapshot. Different names, paths or port pairs
cannot create a second AVD record.

AVD records default to restricted and identity-unconfirmed, just like physical
records. `eligible()` currently refuses **every AVD**, including a record with
`identity_confirmed=true` paired with a `device` observation or an injected
ordinary admission map. Metadata can describe a powered-off slot without
fabricating an actual device or admitting work. Startup-only admission, launch,
identity evidence, scoped qualification/work promotion and recovery are subsequent
layers; this source change exposes no boot command or startup grant. Shared ADB
remains `127.0.0.1:5037`; neither fixed endpoint is an ADB server control address.

```sh
python3 tests/unit/runtime/test_device_registry_avd.py -v
```

## Broker core

`broker.py` owns a SQLite lease-group domain. `device_lease` is the small shared
package used by this broker and the CHE-2099 service/router. It resolves canonical
ids without copying identity policy and samples the clock only after
`BEGIN IMMEDIATE`. Domain refusals commit expiry maintenance; interruptions and
unexpected exceptions roll back the complete grant, run budget and retry record.
The shared package is included in the existing wheel's package discovery.

The domain receives an immutable registry and a trusted `admitted` snapshot:
canonical device id -> currently allowed endpoint alias. The owner must collect
and validate readiness and grants before supplying that snapshot. Trusted
`admission_sources` readers additionally join current Artemis execution locks and
Android issue claims on every decision; aliases resolve to canonical devices.
Only snapshot entries with a matching registered endpoint and confirmed,
unrestricted identity can be allocated. No discovery, device command, network or
Multica call runs inside the writer transaction. The durable queue supplies renewal
conflicts. The optional `conflicting_waiter(conn, device_ids)` hook adds other pure
SQL conflicts. Clients cannot supply the snapshot or hook over RPC.

Acquire accepts `principal`, `run_id`, `purpose`, `pool`, optional `device_id`,
`count`, integer `ttl` and `idempotency_key`. Canonical selection, run uniqueness
and all-or-none reservation occur in one transaction. `count` defaults to 1.
An impossible batch raises `impossible_batch`; a busy batch raises `device_busy`
with a durable ticket and the holder whose expiry comes first. A head batch ticket
reserves the free remainder without granting access.
USB and wireless aliases never count as separate phones. A run cannot nest or
expand its lease group. Mixed pools are not supported by this slice.

A group response has `lease_id`, `holder`, `run_id`, `purpose`, `started_at`,
`expires_at`, `ttl`, `hard_deadline`, `state`, nullable recovery owner/ops issue and
`devices[]`. Every device has canonical `device_id`, `endpoint`, `restricted` and
nullable `space_epoch`. Timestamps are epoch seconds. Human displays must render
times separately in ICT. Lease ids identify rows; they are not credentials.

TTL defaults to 1800 s and accepts 300..3600 s. Pool `root` accepts at most 1800 s;
pool membership never grants root or device permission. Renewal requires at most
1/3 of the stored TTL remaining, an active unexpired lease, no drain and no eligible
conflicting waiter. The new expiry is `min(now + ttl, started_at + hard_cap)`.
The hard cap is 7200 s (3600 s for `root`). The first grant and deadline persist
per principal/run across release/reacquire; changing the key cannot reset them.

Successful acquire and renew results are stored with the request fingerprint in
the same transaction as the change. A retry with the same principal/run/key returns
the original response; a changed operation or arguments raises
`idempotency_conflict`. Refusals do not consume a key. An idempotent replay is a
historical response, never a new access grant: use `status` to read current state.
Checks at the eventual gateway must use current state, expiry and authority.

### Startup admission (CHE-6325, source only)

The private leader control socket accepts `start` and `claim-startup`. The holder
socket exposes neither operation and `acquire` accepts no access-phase flag.
`start` takes the ordinary holder/context fields, a required canonical AVD or
endpoint alias, and a managed binding reference. Local shell and remote labels
cannot authorize startup. `count` must be one.

The existing group remains `active` with persisted `access_phase: starting`.
`startup` in its readback stores the complete pinned registry device, authority
generation, scoped grant and independently verified prior release. Managed
principal, agent, issue, task, PID, process start and boot identity remain in the
existing binding and context records. The first grant starts the usual TTL and
hard cap. Startup renewal and work mutations refuse `access_phase_denied`.
General R1/ADB access also requires `access_phase: work`; registry readiness
continues to reject every offline, starting or unconfirmed AVD.

Owner composition may add `startup: {"path": "/owner/startup.json",
"max_age_seconds": 60}` together with `managed_bindings_dir`. The private owner
file has exactly these fields:

```json
{
  "generation": 1,
  "device": "the complete registry Device object, not an endpoint string",
  "principal": "executor-agent",
  "agent_id": "executor-agent",
  "issue_id": "execution-issue",
  "run_id": "live-task",
  "grant": {"reference": "scoped-startup-grant", "observed_at": 100000, "expires_at": 100900},
  "release": {"verifier": "configured-leader", "holder": "prior-holder", "evidence": "independent-release-reference", "passed": true}
}
```

Numeric times above are synthetic epoch values. The verifier must be the
configured leader and differ from both the former holder and current executor.
The generation must match the broker authority. Missing, malformed, stale or
expired evidence closes startup. A separate fresh complete ClaimLedger census,
both writer sources, the shared claims guard, canonical occupancy, FIFO conflicts
and restart reconciliation are still required. All owner-file and process reads
occur before the SQLite writer transaction.

#### Cold AVD with no broker lease (CHE-9719, source only)

A wiped or stopped AVD that never held a broker lease has no former holder, so the
`release` object may take the `unleased` form instead of `holder`:
`{"verifier": "<leader>", "unleased": true, "evidence": "<ref>", "passed": true}`.
The same verifier rules apply (configured leader, not the principal or agent). A
mixed `holder` + `unleased` object is refused. This is not a lease: no historical
lease is created. The committed `start` writes one audit event, `unleased_recovery`,
with the new lease ID, verifier and evidence in the same transaction. An
idempotent retry replays it without a second event. An existing non-released group
for the device still blocks the start, so a quarantined lease keeps its
`recover-quarantine` and leader-verification path. Target registration is a registry
row of its own (`x99_api35_medium_phone`, `emulator-5556` and `127.0.0.1:5557`,
console 5556, ADB 5557); never alias `emulator-5570` to it. The row's paths and
digests come from the host owner at activation, not from this source.

Startup tickets share the existing queue. A ticket or offer grants no access.
After parking, a new managed run needs a fresh scoped owner grant to use
`claim-startup`; ordinary `claim` refuses startup tickets. Idempotent retries
return the same lease and deadlines and do not repeat the `startup:committed`
boundary. This boundary is a test hook after commit, not a launch implementation.
Without an explicitly configured worker, `launch_startup` still refuses
`startup_launch_unavailable`. No promotion to work or live activation is included.

### Journalled startup and identity (CHE-6326, source only)

The owner control socket additionally accepts `launch-startup` and
`verify-startup`, each with `lease_id`, `principal` and `run_id`. Neither exists on
the holder socket. A grant reference in status is visible audit data, not a
credential: launch revalidates the current owner proof, live managed run, lease,
authority, writer census and guard. Verification never changes the access phase.

The shared claims guard covers this sequence; process/file/socket I/O stays
outside SQLite writer transactions:

1. Check the scoped host preflight, pinned artifacts, free fixed ports and no open
   AVD. Commit a `planned` row to `broker_launches` before spawning anything.
2. Start one trusted worker with a child blocked on a private pipe before exec.
   Commit both PID/start-time/boot-ID records as `paused`, together with the
   existing `broker_changes` work manifest. A failed journal closes the pipe and
   the child exits without running the executable.
3. Recheck admission and resource ownership. Commit `executing`, then confirm the
   lease and paused identities are still valid before releasing the pipe once.
   The child keeps its journalled PID across exec. The worker remains its parent
   and reaps it.
4. Verify the actual child and parent, real AVD definition/data path, opened
   `userdata-qemu.img`, fixed socket owners and exact serial. Only after those
   checks and a real `device` row may four fixed serial-specific property probes
   read AVD name, API, ABI and boot completion. Recheck process ownership after
   probes. A mismatch fences the group and retains occupancy.

An unconfirmed boot is not itself an identity disagreement. Missing sockets
during boot, an absent/offline serial and incomplete boot return `startup_not_ready`.
Failed ADB probes, timeouts, unreadable process evidence and other uncertain
observations return `startup_observation_unavailable`. These refusals do not
themselves fence an otherwise live starting lease. A retry
must perform the complete observation again; it never spawns another child.
Wrong guest name/API/ABI, replaced process identity, changed pinned artifacts,
wrong command-line paths/ports and positively attributed competing owners still
return `startup_identity_mismatch` and fence occupancy.

`(generation, grant_ref)` is consumed once when the planned attempt commits.
Duplicate calls after `executing` return the journal without another gate release.
A crash, journal failure or uncertain attempt before execution returns
`startup_launch_uncertain`; recovery must reconcile it before a new grant/attempt.
Neither retries nor verification alter the original TTL or hard deadline. A stored
identity is historical evidence: later promotion must call `verify_startup` again
and separately validate its qualification/work authority and execution lock.

The Linux adapter adapts the existing Popen launch primitive, with fixed `-avd`,
`-datadir`, `-data` and `-ports`, plus `-no-snapshot` and `-no-snapshot-load`.
It preserves existing userdata, requires the configured emulator/config digests
and the `system.img` digest from `image.sysdir.1`, and refuses uncertain `/proc`
visibility. It never adopts an old process or changes ports. Its raw loopback
smart sockets cannot start ADB and expose no server-control or global-disconnect
operation. Kernel TIME_WAIT rows (inode 0) have no live socket and are excluded
from ownership. Live bound/listening sockets with an unseen owner still block.
The worker and child both allow 120 seconds for journalling and artifact rechecks
before the gate expires. EOF aborts immediately. Child stdin/stdout use read/write
`/dev/null` without an extra descriptor.
Full artifact hashing and bounded handshakes can refuse a slow host;
this adapter still needs separate live qualification before activation.

Opt-in owner composition extends the existing `startup` section:

`linux-paused` requires effective UID 0 with full host PID and `/proc` visibility.
Composition rejects this worker for a non-root process before serving requests.
Even root must be able to inspect every relevant process descriptor; unreadable
entries refuse observation rather than being skipped. The existing user-service
deployment cannot enable this adapter as configured. A separately admitted
privileged deployment is required before activation; this source change grants
no privilege, changes no unit and enables no live worker. Without the worker
setting, user-service composition continues to expose no launch capability.

```json
{
  "path": "/owner/startup.json",
  "max_age_seconds": 60,
  "worker": {
    "adapter": "linux-paused",
    "host_preflight": {"path": "/owner/shared-adb.json", "max_age_seconds": 60}
  }
}
```

The private `shared-adb.json` has exactly `observed_at` (epoch seconds), `host`
(`127.0.0.1`), `port` (`5037`), a nonempty ops `evidence` reference, and `listener`
(`mode: local`, integer `pid`, string `process_start` and `boot_id`). The adapter
rechecks that this exact process owns the shared socket. Missing, stale or
uncertain evidence blocks before spawn. No running service/configuration is
changed by this source implementation; expiry/restart reconciliation and later
phase/claim/SDK handoffs remain the following stages.

Startup offers now require the proof to match the ticket's bound run as well as
its principal/agent/issue/device. A parked ticket has no live bound run. A new
managed run validates its fresh proof through `claim-startup`, then offers and
claims atomically; an unrelated run's proof cannot reserve the slot.

Release or observed expiry changes `active` to `fencing`; it never deletes
ownership. The trusted recovery worker can compare-and-set `fencing` -> `cleaning`
-> `verifying`, or move a recovery state to `quarantine` with a named recovery
owner and ops issue. These CAS calls record state after the trusted recovery worker
performs its actions. Every state except `released` blocks a new grant. There is no
client or automatic transition to `released`; only `verify_release` in the trusted
leader control plane can record that decision. Failed or uncertain recovery cannot
silently free a phone.

## Local daemon and clients

The executable `tools/device-lease/device-lease` uses only the Python standard
library. `serve` owns the database, a per-database exclusive file lock and a private
Unix socket. The default state directory is
`~/.local/state/artemis-device-lease` (0700); the socket is `broker.sock` (0600).
An existing state directory must already have the correct owner and permissions.
The lock file stays on disk after shutdown to preserve inode-based exclusion.
No client command opens or writes a database. `acquire`, `renew`, `release`,
`status`, `heartbeat`, `ticket-status`, `cancel-ticket`, `park` and `claim` are allowed over
newline-delimited JSON RPC. Frames are bounded to
64 KiB and reads to 2 s; the cooperative transport handles one request at a time.

This CLI invocation illustrates the contract. Without `serve --composition` the
daemon admits no devices, even with an inventory. With a complete composition (see
"Live serve composition" below) it admits only freshly ready, granted, unclaimed
devices. No live broker is installed or started by this change. Remote
authentication, isolation and single-authority cutover remain later slices.

```sh
tools/device-lease/device-lease acquire --pool rig --count 2 --ttl 1800 \
  --principal fixture-agent --run-id fixture-run --purpose CHE-fixture \
  --agent-id fixture-agent --issue-id CHE-fixture --pid "$AGENT_RUN_PID" \
  --idempotency-key fixture-acquire
tools/device-lease/device-lease renew --lease-id LEASE_ID --ttl 1800 \
  --principal fixture-agent --run-id fixture-run --idempotency-key fixture-renew
```

`--socket` before the subcommand selects a socket for a client; it never selects
an allocating authority. `serve --state-dir PATH [--registry FILE]` is the owner
entry point for an isolated development instance. Client exit codes: 0 for a
response, 1 for a domain refusal, 2 for configuration/transport failure.

`AGENT_RUN_PID` must name the live agent run process, not this short-lived CLI.
The CLI reads that PID's Linux start time and boot id and submits the complete
identity. RPC acquire refuses a missing binding or a remote binding. Direct
in-process `Broker.acquire` defaults to the current process identity; its
`agent_id` and `issue_id` default to `principal` and `purpose` for existing callers.
An explicitly empty identity field is invalid.

Same-UID local callers remain cooperative. Principal/run strings are labels,
not authentication. The private socket excludes other Unix users, but this slice
does not claim enforced isolation from agents sharing the daemon's Unix user.
Park, claim, Multica signaling and recovery composition are described below. Remote authentication
and access are slice 5. SmartQA extensions and single-authority cutover are slice 6;
the unchanged CHE-2099 service must not be enabled alongside a live broker as a
second admitting authority. `500c592` remains excluded from raw ADB (G5/CHE-2082).

Run the core and transport tests without dependencies or live devices:

```sh
python3 tests/unit/runtime/test_device_lease_broker.py -v
python3 tests/unit/runtime/test_device_lease_queue.py -v
```

## Fleet inventory readback (CHE-5297)

`device-lease inventory` asks the running daemon for every registry device once,
including the default `500c592` record. It needs no principal, run or lease id
and changes no lease. Output is JSON:

```json
{"admission_available": true,
 "devices": [{"device_id": "rig-1", "aliases": ["usb-rig-1"], "pool": "rig",
              "model": null, "restricted": false, "eligible": true, "reason": null,
              "claimed": false, "lease": {"lease_id": "...", "state": "active",
              "holder": "agent", "run_id": "run-1", "expires_at": 100300.0}}]}
```

`eligible` mirrors candidate selection; it grants nothing. `reason` is the first
failing check: `restricted` (spare and `500c592` records stay here),
`identity_unconfirmed`, `not_admitted` (no fresh readiness/grant) or
`endpoint_mismatch`. `claimed` reports a current Artemis lock or Android claim.
`lease` is the device's current non-released group, or null. When any composition
input is missing or stale, `admission_available` is false and no device is
admitted, whatever its row shows.

## Live serve composition (CHE-5297)

`serve --composition FILE` reads an owner-only JSON file (regular file, owned by
the daemon user, not group/world writable). Every field is required; a missing or
invalid field exits 2 with `composition incomplete: <field>` before any state
directory, database or socket is created:

```json
{
  "admitted": {"path": "/private/state/admitted.json", "max_age_seconds": 60},
  "artemis_locks_dir": "/path/to/artemis/temp/device-locks",
  "android_claims": {"source": "ledger", "max_age_seconds": 300},
  "guard_path": "/private/state/claims.guard",
  "recovery": {"adapter": "owned", "owner": "OPS_OWNER", "ops_issue": "CHE-NNNN"},
  "leader_control_socket": "/private/leader/control.sock",
  "leader_id": "CURRENT_ANDROID_ADMISSION_LEADER_ID"
}
```

1. **Fresh readiness and grants.** `admitted.path` holds
   `{"generation": 1, "devices": [{"device_id": "CANONICAL_ID",
   "endpoint": "ENDPOINT_ALIAS", "state": "device", "observed_at": EPOCH,
   "grant": {"reference": "CHE-grant", "observed_at": EPOCH, "expires_at": EPOCH}}]}`.
   The trusted owner writes this private file; registry membership is not a grant.
   The broker re-reads it on every decision. Each readiness and grant observation
   must be within `max_age_seconds` (at most 5 s future skew), with an unexpired
   grant. Stale, offline, restricted, spare, or mismatched devices are excluded.
   Unreadable or malformed sources close admission; no cached snapshot survives.
   Legacy plain device maps are rejected.
2. **Claim readers.** `artemis` reads every execution-lock owner file, including
   stale records. Partial, unreadable or unknown identities close admission.
   `android` reads the authoritative ledger in the same `leases.sqlite3` used by
   the daemon. Missing, incomplete or stale census closes admission even with
   zero rows. Registry membership is not evidence of an empty census.
3. **One shared exclusion.** Broker decisions and BOTH writers hold `guard_path`
   through their ownership check and commit. SDK writers require both
   `ARTEMIS_DEVICE_ADMISSION_GUARD=<guard_path>` and
   `ARTEMIS_DEVICE_CLAIMS_DB=<state-dir>/leases.sqlite3`. Configure every writer
   and the exact SDK lock directory before attesting the complete census.
   Arbitrary snapshot replacement and `write-android-claims` are disabled.
4. **Deadline-bounded recovery.** `recovery.adapter` must be `owned`, the concrete
   local adapter. Imported callback factories cannot enable live serve. The owner
   journals complete work manifests and allowed undo intents before execution.
   `recover_pending` passes the remaining two-minute deadline. Unknown work or
   uncertain undo quarantines with `owner` and `ops_issue`.
5. **Leader control plane.** `record-change`, `verify-release` and
   `recover-quarantine` use only `leader_control_socket` (0700 directory, 0600
   socket). The holder socket refuses these operations. Same-UID callers stay
   cooperative: the separate directory is the boundary, not authentication.

```sh
tools/device-lease/device-lease --control-socket /private/leader/control.sock \
  verify-release --lease-id LEASE_ID --verifier LEADER_ID --evidence REFERENCE --passed
```

Run the hermetic composition and inventory tests:

```sh
python3 -B tests/unit/runtime/test_device_lease_compose.py -v
python3 -B tests/unit/runtime/test_device_lease_inventory.py -v
```

## Durable queue and offers

Busy acquire commits one open ticket per issue in SQLite. A ticket records its
principal, agent, issue, pool/exact selector, count, TTL and FIFO position. It has
no run binding. Another acquire on the same issue returns that ticket only to
the same owner, including when the new run changes its request. Poll and cancel
require the principal, agent and issue to match. Cancellation frees its position.

Exact and pool selectors share one FIFO among conflicting eligible sets. A later
ticket or direct acquire can pass earlier tickets only when the sets are disjoint.
A head batch reserves free members until all N are free. Only then does it become
`offered`. Selection, run uniqueness, queue order and reservation share the writer
transaction. Offered selection stays stable while the devices remain eligible.
Offers provide no lease, credential or device endpoint access.

`start_offer_window(ticket_id, offer_sequence)` is a trusted worker hook, not an
RPC. Slice 3b calls it only after the matching Multica property write/read-back,
outside the writer transaction. Until then `offer_expires_at` is null. Repeating
the hook cannot extend a window. After 900 s without a claim, the ticket moves to
the tail; a second miss cancels it. Re-offering increments the sequence. Park, claim, abandonment and the property writer are described below.

## Run liveness and restart barrier

Every active lease persists its run id and local PID/start-time/boot-id identity.
The broker reads local process identities before taking the writer lock, rejecting
dead, reused or zombie PIDs. Probe and clock seams permit hermetic tests. The
trusted domain also supports remote bindings and heartbeats every 30 s; 90 s
without a heartbeat fences the group. Remote authentication remains slice 5 and
remote acquisition is refused by this local transport. Heartbeats never extend
lease expiry or resurrect a fenced group.

The foreground daemon checks liveness, expiry and offers even when clients are
idle. Epoch expiries persist for responses and recovery. Monotonic deadlines
govern running lease/offer durations. A backward monotonic clock or a wall versus
monotonic discontinuity over 5 s fences active groups and invalidates offers.

After taking the exclusive database lock and before serving clients, the daemon
calls `restart()`. It fences every active group and persists a reconciliation
barrier, including unfinished recovery from earlier restarts. All new grants and
offers wait, even for disjoint devices. The trusted recovery worker must
bring each group to `verifying`, `quarantine` with its owner/ops issue, or verified
`released`, then call `finish_reconcile(lease_id)`. This acknowledgment cannot free
a device: `verifying` and `quarantine` still block reuse. No client can invoke
restart, reconciliation, signal acknowledgment or recovery over RPC. An embedded
owner must call `restart()` once after obtaining exclusive ownership too.

No daemon is installed or live admission enabled here. The owner-provided recovery
adapter must close streams, stop run-owned work and confirm cleanup. No device
command, ADB server reset or policy change is performed by the hermetic tests.

## Recovery and admission runbook (DLP-1 rules 5, 8–11, Authority 3)

1. **Compose before admitting.** Keep one exclusive broker owner and one authority.
   Pass trusted current `admitted` grants/readiness. Set `admission_sources` to
   `{"artemis": read_execution_locks, "android": read_issue_claims}`. Each reader
   returns a collection of canonical ids or registered aliases; include all existing
   claims, including the requesting run's. Read Artemis execution-lock metadata
   (`DeviceExecutionLock.get_active_owners`) on the intended host/endpoint, and
   Android issue claims through the authorized Multica client. Do not use
   `DevicePool.get_claimed_serials` here: that convenience reader swallows failures.
   Unknown identities, invalid snapshots and reader failures close new admission.
   Readers run outside SQLite's writer transaction. Supply `admission_guard`, a
   context-manager factory shared by both claim writers and broker decisions, to
   hold exclusion from source reads through commit. Without cooperative writers,
   the snapshot cannot prevent a new external claim racing the grant; do not
   enable live admission in that configuration. Missing either named source or
   the shared guard closes admission; inventory alone cannot bypass these checks.
2. **Record before changing.** The trusted owner calls
   `record_change(lease_id=..., principal=..., run_id=..., change=...)` before each
   allowed device mutation. A change names a canonical `device_id` in the lease.
   Supported typed intents are setting (`name`, `before`, `after`), app (`package`,
   `installed_by_run=true`, `allowed_remove=true`), data-preserving `app_preserve`
   (`package`, `was_installed`, `before_version_code`, `target_version_code`,
   `target_sha256`, `allowed_remove=false`; quiesces with `am force-stop` and verifies
   `versionCode` without uninstalling or clearing app data) and HOME (`allowed=true`).
   Each includes `kind` and `device_id`. The journal is append-only and cleanup
   walks it in reverse order. No arbitrary shell command is accepted. Only a
   trusted grant/execution adapter may assert app provenance and HOME permission;
   holder-supplied booleans are not authorization. Keep pre-existing apps/data.
3. **Fence and clean.** Configure `recovery_io`, `recovery_owner` and an existing
   `ops_issue`. `maintain()` is the foreground worker, also called by the daemon
   while idle. Release, expiry, revoke, suspect liveness and restart retain device
   ownership. `recovery_io.fence(group, timeout=remaining_seconds)` must reject
   new access, revoke credentials, close every stream and confirm termination of
   only old-run tracked work, including device processes and reverse forwards.
   Closing sockets alone is insufficient. Return exactly `True` only on confirmed
   success. `undo(group, change, timeout=...)` restores only recorded changes,
   compares current values to the recorded mutation, and must be idempotent.
   Both callbacks run outside the SQLite writer lock and honor their deadlines.
   The two-minute monotonic budget includes fencing and cleanup. Overdue recovery
   still attempts emergency fencing, then quarantines. Exceptions, false results
   and interrupted cleanup quarantine the whole group with the named owner/issue.
4. **Hold for independent release verification.** Successful cleanup stops at
   `verifying`. Preserve lease id, run binding, audit and cleanup evidence for the
   Android squad leader. Only the trusted leader control plane calls
   `verify_release(lease_id, verifier=LEADER_ID, evidence=REFERENCE, passed=True)`.
   `LEADER_ID` must match the owner-configured `leader_id`. A role identity change
   requires an explicit composition update; the retired identity is then refused.
   A failed verdict quarantines. The named recovery owner can supply evidence
   using `recover_quarantine`; this returns only to `verifying`, never directly
   to availability. A successful leader verdict records `released`. No TTL-only
   release exists. These control-plane hooks and `record_change` are absent from
   the holder socket/CLI. The caller authenticates the operator; a string id is
   not a credential, and same-UID access remains cooperative.
5. **Retain and inspect evidence.** Every committed lifecycle/ticket event is
   queued transactionally in `broker_audit`, then exported outside the writer
   transaction to `<database>.audit.jsonl` with sequence, ICT time, agent, run id,
   issue and canonical device id. A batch produces one line per member/event.
   Ticket events retain the originating run label, not a live run binding.
   Export appends and fsyncs; a retry validates the exact existing prefix before
   appending the missing suffix, without duplicating events after a lost response.
   Audit corruption or export failure closes new grants/renewals; fencing and
   cleanup continue, with events retained in SQLite. Ops restores the preserved
   exact log prefix and re-exports; never truncate/overwrite the audit in place.
   Keep an unrepaired device unavailable with its named owner and ops issue.

On startup, call `restart()` after taking the daemon lock; reconcile every held
group before new grants. A state already in `cleaning` is uncertain after an
interruption and requires manual recovery. Automatic verification, gateway
authentication, production wiring and cutover are outside this slice. Restricted
devices and `500c592` keep their existing G5/CHE-2082 restrictions. Neither broker
nor adapter may restart shared ADB or reset unrelated devices/data.

```sh
python3 tests/unit/runtime/test_device_lease_recovery.py -v
```

## Non-admitting SmartQA shadow (CHE-4517, phase 2)

Every core acquire, renew, release, status and recovery decision appends a
`broker_decisions` row in the same SQLite transaction as its outcome. The entry
contains the operation, request, ICT time, pre-decision inventory, admission map,
groups, run budgets, idempotency responses and the broker response or refusal.
Renewal also captures the existing SQL waiter's result. A rollback leaves no
decision; a lost response after commit leaves a replayable decision. Journal
failure rolls back the decision. Invalid RPC envelopes are transport errors,
not core decisions. The journal is private owner state, not a new client RPC.

Run the shadow explicitly in a separate process, after broker requests:

```sh
python3 tools/device-lease/shadow.py --database /private/state/leases.sqlite3 \
  --output /private/state/shadow.jsonl --after 0 --limit 100
```

Use the real private owner directory for these example paths. The command prints
the last processed sequence. Supply that number as `--after` on the next run.
The JSONL is append-only; retrying an older cursor may append duplicate sequences.
The bounded batch limit is 1..1000. No worker, timer or live backend is installed.

The reader opens SQLite with `mode=ro` and `query_only`, materializes its batch,
and closes the connection before evaluation. `smartqa_decide` computes the
proposed DLP-1 extension decision from immutable JSON bytes. It uses shared input
validation and registry eligibility, with independent selection and lifecycle
projection. It never calls the broker's allocating methods, the HTTP dispatch,
or the legacy CHE-2099 allocator. This is a projection of the extension contract,
not production SmartQA scheduler parity or queue/live-binding qualification.
Future queue operations need corresponding snapshot and projection support.

Each comparison records both inputs, both decisions, and `match`, `different`,
`error` or `timeout`. Only the generated top-level lease id and a newly generated ticket id are ignored
when comparing acquire results; existing ticket ids and all other fields remain significant; device ids, timing, ownership and refusal details
remain significant. Evaluator exception text is excluded. A replacement pure
evaluator can be supplied as `compare(..., decide=client.decide)`; it receives
bytes, never a database connection or an allocating client capability.

Shadow exceptions or timeouts cannot change broker state or hold its transaction.
A hung evaluator stalls only the separately invoked shadow process; the caller
owns that process's deadline. Comparison output errors also affect only that
invocation. Output files are private (0600), regular, and cannot alias the source
database or its sidecars. Keep logs inside the private owner directory: snapshots
contain device endpoints and principal/run labels. Full snapshots retain history;
measure journal size before any live rollout and define owner-controlled retention
there. This slice does not enable live admission or approve G4 cutover.

```sh
TMPDIR=/tmp python3 tests/unit/runtime/test_device_lease_shadow.py -v
```

## Park, claim and waiting (CHE-4510, DLP-1 Waiting and resume 1–11)

A busy acquire records a provisional waiting-run binding. `park` drops it and
persists a tombstone for that run id. The principal, agent and issue continue to
own the ticket. A later claim from the parked run is refused even when that PID
still exists. Maintenance auto-parks a dead local waiting run after checking its
PID/start time/boot id outside the writer lock. A ticket imported from slice 3a
has no recorded binding; upgrade initializes its 75 min activity clock once.

The successor must supply the same principal, agent and issue plus its own live
run id and process identity. Claim consumes only an offered, parked ticket. The
lease group, run budget, claiming binding, ticket state, latency and idempotency
response commit together. Claim does not grant a second group to a run that
already holds one, bypass FIFO, extend a hard cap or bypass restart reconciliation.
The existing cooperative same-UID boundary still applies; labels are not credentials.

Illustrative recipe with synthetic identifiers (no live device access):

```sh
# Before ending the waiting run: register exactly one condition, then park.
multica issue wakeup create ISSUE_ID --until-property DO_ID=TICKET_ID:NEXT_SEQUENCE \
  --expires-in 60m --on-timeout wake
tools/device-lease/device-lease park --ticket TICKET_ID --principal PRINCIPAL \
  --agent-id AGENT_ID --issue-id ISSUE_ID --run-id WAITING_RUN_ID
# End the turn. A successor run reads the ticket and claims an offer:
tools/device-lease/device-lease ticket-status --ticket TICKET_ID \
  --principal PRINCIPAL --agent-id AGENT_ID --issue-id ISSUE_ID
tools/device-lease/device-lease claim --ticket TICKET_ID --principal PRINCIPAL \
  --agent-id AGENT_ID --issue-id ISSUE_ID --run-id SUCCESSOR_RUN_ID \
  --pid "$AGENT_RUN_PID" --idempotency-key CLAIM_KEY
```

`NEXT_SEQUENCE` is the ticket's `offer_sequence + 1` while queued. If the ticket
is already offered, use its current sequence or claim in the current live run
after parking the old binding. A value already set when a condition is registered
fires on the next platform check. An old sequence never satisfies a new condition.
An offer is only a reservation: it has no holder access or credential.

On a condition-timeout run, invoke `wait` once:

```sh
tools/device-lease/device-lease wait --ticket TICKET_ID --principal PRINCIPAL \
  --agent-id AGENT_ID --issue-id ISSUE_ID --offer-property-id DO_ID
```

`wait` polls and refreshes the ticket. If still queued, it creates one next-sequence
condition wakeup with a 60 min timeout and posts exactly one one-line final comment.
End the turn after that comment; do not post a duplicate final comment. If offered,
`wait` returns `action=claim`; if cancelled it returns `action=reacquire`. Continue
that same run with the indicated action instead of ending without a final result.
The wait CLI performs Multica calls with the waiting agent's own task credentials.

Only when the actual run's `[WAKEUP]` block explicitly offers check-in, pass that
block in `--wakeup-block-file FILE`. Then `wait` uses the offered check-in instead
of the comment. Do not construct this file from issue history. A condition-timeout
block does not offer check-in, so omit this option on that route.

Only a valid owner poll or successful claim refreshes activity. Broker maintenance,
property retries, repeated acquire and parking do not refresh it. After 75 min
without a poll/claim, a ticket is cancelled before a late poll can resurrect it.
After one 15 min offer miss, the ticket moves behind its conflicts; after two it is
cancelled. A successor that finds cancellation acquires a new ticket. These waits
cost at most one fallback run/comment per 60 min plus one run per offer.

## Owner-only Device offer signal

Live setup is NOT-RUN. Creating the workspace text property `Device offer` needs
a workspace owner or admin; the setup request is separate from this fake-tested
PR and does not block its review. Ops must provision and own a dedicated Multica
CLI profile on X99. Do not copy the profile or its credential into a lease client,
a run's task config, RPC, logs or the repository. Launch the owner outside an agent
task's `MULTICA_TASK_CONFIG_ROOT`; the CLI refuses named profiles in task sandboxes.
Only the `Device offer` property is written by the offer worker. No device admission
or shared-service deployment is enabled by this slice.

The foreground owner can opt into signaling with the paired flags
`serve --multica-profile OPS_PROFILE --offer-property-id DO_ID`. Startup appends a
`kind:capability-change` event, with ICT time and the profile name, to its private
state directory's `capabilities.jsonl`. Missing one flag refuses configuration.
Without the flags there is no Multica writer. No client RPC exposes either flag.
To reverse setup, stop using these flags, revoke the dedicated profile, and have
an owner/admin archive the property. Do not archive a property while waits use it.

`OfferWorker.run_once()` snapshots pending offers, commits the transaction, sets
`DO=TICKET_ID:SEQUENCE` through the dedicated profile and reads it back. Only a
matching read-back acknowledges the current offer and starts its 900 s window.
Write failures and mismatches leave the deadline unset. The foreground loop retries
with exponential backoff from 60 s to 3600 s, without sleeps or background jobs.
A stale acknowledgment cannot start a later offer. The fallback poll covers a lost
signal; a valid live successor can claim an offered ticket even if signaling failed.

Each signalled claim records `ticket_id`, `offer_sequence`, `readback_at`,
`claimed_at`, `latency_seconds` and `run_id` in `broker_claim_latency` in the same
transaction as the grant. Idempotent retries cannot add another sample. Unsignalled
fallback claims have no read-back origin and are excluded from latency samples.
For an owner-side read-only snapshot, the nearest-rank p95 is:

```sql
SELECT latency_seconds FROM broker_claim_latency ORDER BY latency_seconds
LIMIT 1 OFFSET (SELECT max(0, (count(*) * 95 + 99) / 100 - 1) FROM broker_claim_latency);
```

The hermetic measured sample is 12 s. Live p95 is NOT-RUN; no live property or device
was used. The 15 min window remains provisional: if live p95 exceeds 10 min, raise
the window in the plan before slice 4 merges (Waiting and resume 11).

Run all broker/queue/resume tests with synthetic devices and fake Multica:

```sh
python3 -m unittest discover -s tests/unit/runtime -p 'test_device_lease*.py' -v
```

## R1 remote access (owner-composed, disabled in the local daemon)

`remote_adb.py` adds per-run Ed25519 public-key bindings and one filtered loopback
listener per binding. It reuses the shared smart-socket parser and gateway.
`StreamOwner` factors the listener/client/task closure previously in `HostTunnel`;
both B2 and R1 use it. B2 keeps its existing service profile.

This library does not install SSH, firewall rules, USB permissions or a live
device profile. The cooperative holder RPC exposes none of these owner methods.
Live isolated-agent rollout remains disabled until ops and the independent
security review establish the R1 boundary in the CHE-4512 design note, revision 4.
No device class is admitted by these fake tests. There is no direct-ADB fallback.

Compose the library under the broker's exclusive owner lock:

1. Supply `BrokerAdmission(broker, authenticate=..., generation=..., inspect=...)`
   as `RemoteAccess.resolve`. Authentication verifies the control principal,
   agent/issue and current live Multica run, not caller labels or a network source.
   Admission joins the current remote broker lease, its canonical registry mapping,
   current device grant, mapping revision, reviewed attestation profile, frozen
   pre-lease baseline and effective isolation evidence. Unknown reads return no
   snapshot. The broker retains expiry, heartbeat and hard-cap authority.
2. Use a private owner directory (0700) and store (0600). Set `bootstrap=True`
   **only** for a new deployment store; ordinary startup refuses missing history.
   Fingerprint tombstones never expire. Registration is serialized and atomic;
   only an idempotent retry of the same still-active binding can reuse its key.
   Startup changes the incarnation and requires `await access.reconcile()` to
   close recorded sessions before admission. Run the broker restart recovery too;
   credential reconciliation never frees a device.
3. Supply an ops adapter with async `reserve(binding)`, `publish(binding, line)`,
   `revoke(binding)`, `stop(session)` and `retire(binding, port)` methods.
   `reserve` durably records the destination and installs the tunnel-UID-only
   loopback rule **before** returning a port. No port 5037, wildcard or another
   binding's port is accepted. `publish` installs only the generated
   `restrict,port-forwarding,permitopen="127.0.0.1:PORT"` public-key line.
   It must verify the complete `SSH_SERVER_POLICY` too: local TCP forwarding only,
   no stream-local/remote forwarding, sessions, shell, exec, SFTP, PTY, agent/X11
   forwarding or tunnels. Bound SSH connection/channel buffering and counts before
   allocation. Do not use a generic host account or trust loopback source identity.
4. The trusted SSH authentication callback calls `authenticate` **after** proving
   private-key possession. Supply the supervisor-observed PID/start/boot identity,
   never a client-provided process identity. Persist registration before auth
   succeeds; no registration means no forwarding. The supervisor must stop exact
   run-owned children on broker death, including interrupted authentication.
   `stop` verifies start time/boot id before stopping only that session and returns
   true only after closure is confirmed. `retire` verifies no orphan listener or
   session can reach the old destination before removing its isolation rule.
5. Route release/revoke/authority/policy/control-loss events through
   `await access.fence_lease(lease_id)` on the gateway owner loop. The local dead
   binding barrier precedes all awaits. Dispatch and raw relay revalidate the
   tuple; a 50 ms monitor handles lost control and a monotonic deadline handles
   expiry independently of wall-clock changes. An observed authorization failure
   cannot revive the key. Renewal requires explicit fencing and a fresh key;
   failure to rotate never extends the original deadline.

The client keeps its fresh private key in its run's private 0700 directory with
0600 key permissions. The broker never receives that private key. Use a private
network namespace, a loopback-only local forward, pinned known host keys,
`StrictHostKeyChecking=yes`, `IdentitiesOnly=yes`, `ExitOnForwardFailure=yes`,
`ControlMaster=no`, `ControlPath=none`, `-N` and `-T`. Point `ADB_SERVER_SOCKET`
only at that forward; an absent tunnel must fail closed. Ops must prove host and
container agent UIDs cannot reach gateway ports, port 5037 or USB, and that
device-facing IPv4/IPv6 networks enforce R1-I1, including device-to-device paths.
An opaque evidence string or successful SSH launch does not prove that boundary.

For recovery, wrap the existing owned-work adapter in
`RemoteRecovery(access, owner_loop, owned, inspection=...)` and use it as
`Broker.recovery_io`. Run broker recovery on a worker thread, outside both the
gateway event loop and SQLite writer transaction. Gateway/session closure comes
before stopping owned device work. After recorded undo, `verify_state` compares
independent post-cleanup evidence with the protected pre-lease baseline.
The comparison also checks the profile and baseline digests retained in every
credential admission snapshot for that principal/run/lease. All bindings must be
closed and the canonical device mapping must agree. Missing history or a changed
release-time baseline/profile refuses reuse, even when the new baseline equals
the observed state. Remote-mode recovery requires `verify_state`; an adapter
without that method quarantines instead of falling back to local recovery.
`remote_attestation.py` requires all reviewed reachable state classes, the complete
user/profile set, off/off network debugging and unchanged key fingerprints.
It pins build, services, privacy grant and verifier/normalization implementation.
The verifier normalizes only fields approved by that exact profile review.
Unknown differences or missing evidence quarantine; no reset, uninstall, unowned
process kill or baseline adoption occurs here. Successful recovery still stops at
`verifying` for the Android squad leader. The quarantine callback must record the
broker quarantine with its recovery owner/ops issue; it must not free a device.

R1 denies global controls, implicit/id selectors, forwarding/reverse, root,
remount, reboot, tcpip, TCP/localabstract sockets and unknown services. A restricted
or unknown device gets no raw credential. `500c592` stays excluded. Both feature
replies are synthesized locally as empty; no unscoped upstream feature discovery
is permitted. All serials, including wireless aliases, come from the pinned
canonical mapping. Mapping, grant, baseline/profile or authority changes fence.

Framing uses the shared four-hex parser, strict request text, a single 5 s partial
frame/status deadline and bounded upstream replies. Valid fragmentation and
coalescing preserve order. After selection, raw device bytes are not reparsed as
host commands. Admission reserves a full 256 KiB stream window in the shared
64 MiB process budget and the 4 MiB lease budget, preserving 64 KiB control space.
This conservative reservation admits at most 15 simultaneous full-window streams
per lease, below the shared 32-stream ceiling. Socket readers enforce a hard text
buffer cap before buffering; drained writes apply backpressure. Fencing awaits
listener/client/task closure and returns every reservation. Unconfirmed closure
quarantines and does not retire the port. Logs contain a service family/decision,
never request strings, command arguments, sync paths or private credentials.
The socket protocol uses fixed 8 KiB receive buffers so flow control pauses before
the hard text-buffer ceiling, including during large raw transfers. Shared B2/R1
closure has a 5 s deadline and aborts stalled client transports on timeout.
The monitor contains each fence failure and retries revoked bindings. A failed
quarantine callback or durable close write closes admission. Quarantine callback
failures remain in the owner's `unconfirmed` set and emit a payload-free event.

Run the standalone fake checks from the repository root:

```sh
python3 -B -m unittest discover -s tools/device-lease -p 'test_remote_*.py' -v
```

`tests/unit/runtime/test_device_lease_remote.py` also exposes these checks to the
normal unit suite. To exercise the optional stock-client fixture, set `R1_ADB`
to the exact `adb 37.0.0-14910828` binary. That test checks the version, uses only
private fake endpoints with explicit `-H/-P`, and exercises filtered discovery,
legacy shell and exec-out. The optional feature set remains empty. Sync/package
wire compatibility and a complete Artemis/uiautomator2 journey are not claimed
by those three client probes. Live SSH/isolation/device verification is NOT-RUN.

### Authoritative Android claims (CHE-5438)

`device_lease.claims.ClaimLedger` stores claims and their source generation in
the same `leases.sqlite3` as the broker. `census` requires an explicit complete
owner census covering `android` and `artemis`, a fresh observation and increasing
generation for configuration changes. Uninitialized, incomplete or stale census
data closes admission even when no claims exist. Known claims cannot disappear
through an empty replacement: their owner/run must call `release` with the claim ID.
Issue references are audit evidence only; they do not drive admission.

Every Android `claim` checks non-released broker groups, offered reservations,
and SDK lock files under `guard_path`. The SDK writer uses the same checks when
`ARTEMIS_DEVICE_ADMISSION_GUARD` and `ARTEMIS_DEVICE_CLAIMS_DB` are set. Setting
only one refuses acquisition. The census binds the guard, canonical alias map,
and SDK lock directory; a mismatched writer fails closed. Configure ALL writers
before the owner attests the census. Standalone SDK use without either variable
is unchanged; it must not share an enabled broker's fleet.

`write_claims_snapshot` is disabled. Caller-provided lists are not an authority.
Live serve uses the ledger only. Legacy JSON claim mirrors cannot enable admission.

### Concrete local owner recovery (CHE-5438)

`owned_recovery.OwnedRecovery` consumes `broker_changes`. Before allowing work
to execute, the owner journals one complete `work` manifest per leased device:

```json
{"kind":"work","device_id":"rig-1","complete":true,"processes":[
  {"mode":"local","pid":1234,"process_start":"START_TICKS","boot_id":"BOOT_ID"}
],"forwards":[{"direction":"reverse","local":"tcp:8765","remote":"tcp:8766"}]}
```

For an ordinary local or managed run the broker journals a root-only `work`
manifest at grant time (the attested binding PID/start/boot, no forwards), so no
leader-socket `record-change` is needed to reach `verifying`. A manifest the owner
records later for the same device supersedes it. A missing manifest, unknown
descendant or forward, or a missing root still quarantines (CHE-10085).

Spawn a worker paused at its own execution barrier, record its exact identity,
then permit execution. The complete manifests must include the binding root's
exact PID/start/boot identity. An omitted or mismatched root refuses recovery.
Empty forward arrays are allowed; absent tracking never proves idle.
Unknown descendants or forwards, reused PIDs, a root missing before fencing,
failed inspection, or deadline exhaustion quarantine. A root that this fence
validated and stopped can be absent at the final descendant check. Linux pidfds
pin each tracked identity before SIGTERM; no process-name kill or SIGKILL fallback.
The adapter reads `multica daemon status --output json` and excludes that PID,
itself and PID 1 before signaling. Process integration tests signal only disposable
test-created children. Device commands use fixtures.

Forward/reverse removal targets recorded local/remote TCP pairs only and confirms
absence. Setting undo supports the fixed brightness and stay-awake allowlist:
compare current value to recorded before/after, restore numeric/null before value,
then read back. App undo requires an explicitly removable run-installed package,
valid package syntax and exact package absence readback. Unsupported or ambiguous
changes (including legacy HOME without comparable state) quarantine. Recovery
never resets a device or restarts ADB. Raw local ADB remains cooperative.
This adapter accepts local bindings only; remote bindings fail closed.

### Startup-origin AVD recovery (CHE-6327, source only)

The daemon commits its restart fence before listening. The broker fences a
startup-origin lease on expiry, revoke, lost managed holder, authority change
or lost/replaced launch binding. Work-phase checks also require a verified
binding and the existing shared ADB listener. A retry cannot revive an active
response for a fenced lease, release the gate twice or extend the original TTL
or hard cap. This change does not promote a lease or authorize work access.

Recovery uses the pinned AVD, launch journal and matching work manifest. It
checks PID, start ticks, boot ID and descendants before signaling. It stops
only exact journalled child and worker identities using pidfds, with no ADB
commands, data reset or restoration of guest state. A complete host resource
check and a clean startup fence can move the lease only to `verifying`. A
planned-only or inconsistent journal, reused PID, unknown owner, timed-out
fence, interrupted cleanup or work-phase guest state requiring restoration
stays `quarantine`. Recovery does not extend the AVD cleanup window on restart.

The configured `recovery_owner` owns quarantine and records cleanup evidence
under the configured `ops_issue`. Quarantine recovery can only move to
`verifying`. The configured Android authority (`leader_id`), independent of
the holder, executor and recovery owner, must verify release through the
private control socket. Process absence, readiness, restart reconciliation and
elapsed TTL never release the canonical slot. Live activation remains separate.

### Owner producer operations and activation

The following commands are owner operations, not holder RPCs. Use the same
`--state-dir`, `--registry` and private `--composition` as `serve`. They initialize
schema and write records, never enable admission by discovering inventory. They
execute no device commands. Source inputs must be owner-owned regular JSON files
that are not group/world writable. Run `device-lease OP --help` for exact flags.

| Operation | Additional flags | Result |
| --- | --- | --- |
| `write-readiness` | `--input OBSERVATIONS.json` | Validate and atomically publish per-device grants and observations |
| `census-android-claims` | `--input CENSUS.json [--validate-reload]` | Attest a complete writer census, or preview a replacement without publishing |
| `claim-android` | `--device-id ALIAS --owner OWNER --run-id RUN --reference AUDIT_REF` | Return owned claim ID, or refuse occupancy |
| `release-android` | `--claim-id ID --owner OWNER --run-id RUN --actor LABEL [--actor-run-id RUN]` | Remove only that exactly-owned claim and record a `claim_release` receipt |
| `list-android-claims` | none | Read source metadata and all authoritative claim rows, including stale state |

Claim deletion receipts (CHE-10235): `release-android` and the owner-consented
claim handoff are the only two paths that delete a claim. Each successful deletion
writes one receipt in the same SQLite transaction, through the broker audit outbox
(`broker_audit`, exported to `leases.sqlite3.audit.jsonl`). If the receipt cannot be
queued, the transaction rolls back and the claim stays. A wrong-owner or wrong-run
request deletes nothing and writes no receipt. Receipt fields: `event`
(`claim_release` or `claim_transfer`), `time`, `claim_id`, `device_id`, `agent`/`run_id`
(the claim owner and its run), `issue` (the claim reference), `actor`, `actor_run_id`,
`actor_verified` (always `false`), `outcome` (`deleted` or `transferred`) and, for a
handoff, `lease_id`. For a handoff the actor is the acquiring principal and run, which
exact-owner validation already requires to equal the claim owner and run.

Trust limit: `--actor` and `--actor-run-id` are labels the caller types. Every
process of the daemon's Unix user can claim any label, so a receipt attributes a
deletion to a label, never to an authenticated identity. Use a label that names the
real operator or tool; do not reuse another run's identity. Receipts are not written
retroactively; deletions made before this change have no actor on record.

A census input contains `generation` (positive integer), `observed_at` (epoch),
`complete: true`, `writers: ["android", "artemis"]`, and `claims` (the full list of
`claim_id`, canonical `device_id`, `owner`, `run_id`, `reference` records). Empty
claims require an actual complete census. Existing claims cannot be discarded by
replacement. Refresh the observation before `android_claims.max_age_seconds`
expires and carry every live claim forward. Configuration changes require a new
generation. Readiness inputs use the format above and cannot roll back generation.

`record-change --lease-id ID --principal OWNER --run-id RUN --change-file JSON`
requires global `--control-socket`, not the holder socket. It journals allowed
intent through the live broker before execution. It does not perform the mutation.

CHE-5042 owns the real census, installing the merged release, configuring every
writer and producer, enabling admission, and the live race/renew/reaper smoke.
Before enabling admission, verify every SDK launcher exports both
`ARTEMIS_DEVICE_ADMISSION_GUARD` and `ARTEMIS_DEVICE_CLAIMS_DB` with the same guard
and database as `serve`. Verify the launcher's SDK lock directory matches the
census. With neither variable set, the SDK keeps standalone locking behavior;
that launcher must not use the enabled broker's fleet.

With the variables set, one SDK lock file whose device identity is absent from
the census registry refuses every SDK acquisition in that lock directory.
Unknown ownership fails closed. Reconcile the owner and registry before enabling
admission; deleting an unknown lock is not a census.

#### Browser WebUSB enrollment

For a guarded SmartQA browser run, the queue verifies the live bridge belongs to
the run's authenticated principal and probes `ro.serialno` through that bridge.
The worker keeps the loopback port as its ADB route. For admission, it uses a
separate `webusb:<digest>` alias derived by `DeviceIdentity.webusb_claim_alias`
from the principal and serial with the instance's device pepper. The alias is not
hardware attestation: enroll only a trusted principal and a known phone whose
serial was independently verified. Never log or publish the pepper or raw serial.

The operator derives the alias in the target instance and adds it to the private
broker registry for that phone, then follows the normal complete census procedure.
If a phone has multiple routes or enrolled principals, all aliases must map to
the same canonical device entry. Do not add ephemeral loopback ports to the
registry or turn a relay-only entry into a raw ADB grant. A lock from either
route blocks the canonical device, and unknown relay aliases are refused.

Use an isolated broker, ADB server, lock directory, and dedicated phone for
staging qualification. Prove the staging process cannot access production ADB
or host USB before enabling ADB, and restore staging to ADB-off after the run.
No production enrollment is implied by a staging pass.

This implementation makes no host config change and leaves admission closed.
Do not copy fixture census, process IDs or grant references into the live fleet.

### X99 freshness timer (CHE-5042)

After reconciling existing claims with `census-android-claims`, the trusted owner
can run `device-lease refresh --composition FILE --registry FILE --state-dir DIR
--host-config FILE` from a user systemd oneshot timer. The owner-only host file is:

```json
{
  "devices": ["CONFIRMED_UNRESTRICTED_RIG_SERIAL"],
  "reference": "CHE-authorized-per-device-grants",
  "expires_at": 1794646800,
  "writers": [{"unit": "artemis-qa.service", "sdk_lock": "/path/to/artemis/runtime/device_lock.py"}],
  "isolated_writers": [{"unit": "artemis-qa-staging.service", "adb_path": "/path/to/disabled/adb", "sha256": "EXACT_DISABLED_WRAPPER_DIGEST"}]
}
```

`isolated_writers` may be empty. The owner attests that these lists cover every
supported fleet launcher. This does not detect arbitrary same-user Python imports
or defend against bypassing cooperative launchers. Future user services should
inherit the same guard/database settings. Direct SDK launchers must set both.
A guarded writer must use the configured SDK lock directory and contain the SDK
admission check. Disabled staging must retain both wrapper environment settings
and the exact owner-approved wrapper digest; this command never enables staging.

Enumeration diagnostic (CHE-10235): when a registered, unrestricted, physical rig
serial is missing from the shared server's `host:devices-l` answer, refresh reads
sysfs (`/sys/bus/usb/devices`) once. It reads only `serial` and each interface's
class/subclass/protocol, and only for serials it is looking for. A serial whose
interface is ff/42/01 (ADB) is reported in the result as
`enumeration_diagnostics`, for example:

```json
{"enumeration_diagnostics": [{"serial": "271b67798f1c7ece", "reason": "usb_adb_interface_present_adb_absent", "observed_at": 1795000000.0}]}
```

`reason` is `usb_adb_interface_present_adb_absent`, or `host_usb_observation_unavailable`
(sysfs unreadable) or `host_usb_observation_stale` (older than the readiness age) for
every missing serial. The diagnostic never makes a serial ready: it stays absent from
`devices`, claims are kept, and every existing gate applies. ADB states `offline` and
`unauthorized` are not enumeration gaps and add no diagnostic. It does not say why the
phone dropped out (for example, it does not claim ENOBUFS). Detection sends no ADB or
device command and starts no ADB server, resets no USB device or service, and
deletes no claim.

Refresh takes the shared flock from observations through both owner commits. It
checks live service environments, reads only `host:devices-l` from the existing
loopback ADB server on port 5037, and grants only configured confirmed rig rows.
It never starts ADB or sends device commands. Grants expire at the fixed owner
expiry, not a new rolling expiry on every refresh. Removing a serial revokes it
at the next refresh. Existing ledger claims are carried forward verbatim; initial
census is mandatory. A failed observation invalidates the census immediately.
Stopping the timer closes admission when source freshness expires. Run every
20 seconds with a 60-second readiness age; serialize refreshes with the same
flock. No lock or lease is held between timer invocations.

### Standing rig pool and per-claim grants (CHE-9765)

For standing rig approval, use `pool` instead of the legacy top-level
`devices`, `reference` and `expires_at` fields. Mixing the two formats fails
closed. Keep the actual writer and isolation lists from the owner census:

```json
{
  "pool": {
    "name": "rig",
    "devices": ["CONFIRMED_UNRESTRICTED_RIG_SERIAL_1", "CONFIRMED_UNRESTRICTED_RIG_SERIAL_2"],
    "reference": "CHE-9610 standing rig approval; CHE-9765"
  },
  "writers": [{"unit": "artemis-qa.service", "sdk_lock": "/path/to/artemis/runtime/device_lock.py"}],
  "isolated_writers": []
}
```

No global issue expiry is required for a standing pool. The existing freshness
timer must still observe the configured phones and guarded writers: disconnected,
offline or unauthorized phones are not ready. Readiness records carry a two-hour
authority horizon; every claim records that original horizon and remains bounded
by its own TTL and run cap. An optional `pool.expires_at` applies a fixed owner
expiry instead. A later refresh cannot extend an existing claim's recorded
authority. Removing a serial stops new admission on the next refresh; a current
lease remains bounded by its recorded expiry and normal fencing/recovery.

Each composed physical lease returns `grants[]` with canonical device, agent,
issue, executor run, standing approval reference, grant time and authority expiry.
These records are committed atomically with the lease, retained for audit, and
available through `status`. Concurrent claims never rewrite the host pool file.
The database change adds tables; existing leases, quarantine, claims and queue
tickets remain in place, and old host configuration stays readable.

Without `--device-id`, `acquire --pool rig` selects free eligible phones by
longest idle time, using the last acquisition or verified release time. Never-used
phones come first, with canonical id breaking ties. Historical leases provide an
acquisition-time fallback when upgrading. `--model` matches the exact registered
model string and `--api` the exact API level; both may be combined. `inventory`
includes both fields. Filters persist with queued tickets and still apply when
offering a phone to a successor run. An explicit canonical id or registered alias
selects that phone, subject to any supplied filters. FIFO between conflicting
tickets and all-or-none batches still apply; existing valid offers keep their
reservations. Claimed, quarantined, fencing, cleaning and verifying devices are
never granted. Redmi `500c592` and the `spare` pool remain unavailable.

The reviewed source alone does not install or widen the live broker. The owner
must install the exact reviewed head and record before/after source hashes. For
CHE-9765, initially include S9 `271b67798f1c7ece` and A6 `5200679eb8f6653b`.
Add A7 `52104549650ec311` only after the existing audited `recover-quarantine`
and independent verified-release flow completes. S9 `2285349f38057ece`, A6
`52005dc458d6550f` and A7 `521015a6fc12241f` may join when visible on USB
(CHE-9766). Preserve existing writer/census ownership and use the existing
guard during the host-file update. Never clear quarantine or reset shared ADB
to make the pool appear available.

After installation and refresh, retain `inventory` showing at least three
eligible rig phones. Two independently admitted live executor runs on different
issues must acquire and read back their own leases at the same time; record both
lease ids, run ids, issues, serials and `grants[]`. Each executor then releases
through the normal independent cleanup flow. Synthetic unit leases do not meet
this live acceptance criterion. Rollback uses the saved source and legacy host
config after draining/recovering current holders; preserve the database and
audit history rather than restoring a database snapshot over new work.

### AVD phase grants and reload preview (CHE-6328)

The physical `host-config` fields, fixed expiry and output rows do not change.
Do not put an AVD in `devices` or in the ordinary `write-readiness` input. The
startup snapshot remains the startup grant, scoped to the pinned AVD and live
executor run, with independent prior release. It does not authorize guest probes.

To prepare separate phase grants, set the optional composition field
`"avd_grants": {"path": "/path/to/avd-grants.json", "max_age_seconds": 60}`.
It requires startup composition and the registered AVD. Its owner-only JSON
array contains at most one row per `identity`, `qualification` or `work` phase:

```json
[
  {
    "phase": "identity",
    "device_id": "CANONICAL_AVD_ID",
    "endpoint": "emulator-5584",
    "lease_id": "COMMITTED_STARTUP_LEASE_ID",
    "generation": 1,
    "reference": "AUTHORITY_EVIDENCE_REFERENCE",
    "observed_at": 1794646740,
    "expires_at": 1794646800
  }
]
```

The endpoint in the example is a fixture, not an approved target. The grant's
generation is the broker authority generation from the startup proof, not the
writer census generation. The lease binds the grant to the same executor run;
references alone are not credentials. Expiry is fixed by the source. An absent,
invalid or expired identity grant refuses `verify-startup` before guest probes.
Refresh uses the actual ADB `device` row for the exact serial, fresh identity from
the broker launch journal, current process binding and the matching qualification
or work grant. It reports these separately as `avd_readiness` in owner readback.
No row in that output grants a lease, enables ordinary allocation, or completes
the qualification or work handoff. An idle or unverified AVD has no such row.

### Claim and SDK work handoff (CHE-6329)

When the startup executor already owns an Android claim, the owner can record
explicit consent in the owner-only startup snapshot as `claim_handoff` with
`claim_id`, `owner`, `run_id`, `census_generation` and a consent `reference`.
The claim owner and run must match the scoped startup proof and the live ledger
row. The census generation must still be current and fresh. Under `claims.guard`,
the broker moves the original claim and consent to `android_claim_handoffs` in the
same transaction as the new occupying lease. A foreign SDK lock or reservation
still blocks admission. A failed transaction leaves the original claim active.

Before use, the `qualification` or `work` grant must also carry `testcase` with
`author`, a SHA-256 `revision`, and exactly two `reviews`. Each review has a
distinct independent `reviewer` and `reference`, the same `revision`, and a
`verdict` of `PASS`. The authority supplies the required reviews in this trusted
source. `work` also requires a `qualification` reference to independently
verified qualification; the first `qualification` does not. Keep the separate
`identity` grant live while the SDK revalidates device and boot evidence.

Only for a separately admitted executor, the launcher supplies
`ARTEMIS_DEVICE_LEASE_HANDOFF` as a JSON object with `socket` (absolute holder
socket path), `lease_id`, canonical `device_id`, `issue_id`, authority `generation`
and `phase` (`qualification` or `work`). The SDK keeps both claim guard variables
and the existing `MULTICA_*` managed run binding. Initialize the SDK with the
exact leased serial and shared `127.0.0.1:5037`; this is not a cloud/chat route.
The broker checks the socket peer is the managed root or its live descendant,
rechecks guest identity and boot, and installs the execution lock under the
claim guard before committing the same lease to `work`. The SDK reads back the
committed lock before probing the device. No bare lease ID or other alias earns
an exception. Normal SDK ownership checks still apply outside this route.

There is no added TTL, renewal, allocator, or independent managed-run registry.
Loss of the admitted grant, live peer, lock, or verified host binding fences the
lease. On restart every startup-origin lease is fenced before requests are
served. Uncertain work cleanup stays quarantined and holds the slot until named
recovery and independent release verification. No live admission, qualification
or activation is implied by this source change.

**Checklist for a separately admitted activation (not executed here):**

1. Confirm reviewed default-branch SHA, independently verified prior release,
   Android-authority admission, and the verified name, data path, process and
   fixed endpoint pins. Pin the X99-built artifact by that SHA and its verified
   digest; record the previous running SHA and rollback digest.
2. Stage the owner-only registry and composition files. Confirm the physical
   grants, claim/SDK guards, shared ADB and managed run binding remain unchanged.
   Attest a fresh census covering both writers, with a strictly higher
   generation and every live claim unchanged under its canonical ID.
3. Drain and reconcile non-released groups and outstanding offers before any
   lifecycle configuration change. A quarantined group is still occupied;
   never delete it or use expiry to bypass reconciliation. Without a lifecycle
   change, a new census preserves quarantine in the same database.
4. With the same guard, state database and lock directory, validate the staged
   inputs with `census-android-claims --validate-reload --composition FILE
   --registry FILE --state-dir DIR --input CENSUS.json`. This read-only preview
   does not publish the census, change broker state or reserve the drain.
5. Only under the separate admission, keep admission closed, recheck the drain,
   then apply the validated inputs and restart using the reviewed artifact.
   Registry and composition are loaded at `serve` startup, not on JSON edits.
   Read back the running process's artifact SHA and digest, the loaded census
   generation, claims, canonical aliases, group states, and shared ADB listener.
   If readback differs, keep admission closed and use the separately approved
   rollback procedure. Do not start or restart ADB.

The private leader socket remains the release boundary. `leader_id` is an
explicit cooperative role check, not a credential. The in-process Broker's
historical default is retained for callers outside live composition; production
composition always requires a configured identity.

### Physical claim-to-lease transfer (CHE-10283)

A physical device has no startup proof, so the AVD route above cannot move its
Android claim into a lease. `transfer-physical` is the owner-control route for
that case. It runs on the private leader socket only. The holder socket refuses
it. The AVD path and its `claim_handoff` rules are unchanged.

```
daemon.py --control-socket CTRL.sock transfer-physical \
  --principal OWNER --agent-id OWNER --issue-id CHE-123 --run-id RUN \
  --device-id a --managed-binding BINDING_ID --consent-file consent.json \
  --actor OPERATOR --actor-run-id OPERATOR_RUN --ttl 1800 --idempotency-key KEY
```

`consent.json` is owner-only (0600) and holds exactly these keys: `claim_id`,
`owner`, `run_id`, `census_generation`, `reference`, `device_id`, `serial`,
`agent_id`, `issue_id` and `grant_reference`. Any missing or extra key refuses.
The broker moves the claim only when all of these hold under the admission guard:

1. `claim_id`, `owner`, `run_id` and `reference` match the live claim row, and
   the claim owner is the request principal on the same managed run.
2. `device_id` is the canonical ID of an unrestricted, identity-confirmed
   physical device. `serial` is its admitted serial.
3. `issue_id` and `agent_id` match the request and the live admission window.
   `grant_reference` is that window's reference, and the window has not expired.
4. `census_generation` is the current census generation and the census is fresh.
5. No foreign SDK lock, queued ticket, reservation or other lease holds the
   device. A queued ticket keeps its FIFO place and the claim stays put.

The claim row, the new lease, the consent record and the `claim_transfer`
receipt commit in one transaction. A failed or interrupted transaction leaves the
claim live. A retry with the same `--idempotency-key` returns the same lease. A
new key cannot transfer the claim twice. The lease expires with the admission
window and the run budget, whichever is first. It adds no renewal path.

**Actor attribution.** `--actor` and `--actor-run-id` name who ran the command.
They are stored in the receipt as `actor`, `actor_run_id` and
`actor_verified=false`, apart from the claim owner (CHE-10235). Nothing
authenticates them.

**SDK lock.** The launcher sets `ARTEMIS_DEVICE_LEASE_HANDOFF` with `phase` set
to `work` and `generation` set to the consent `census_generation`. The broker
checks the managed-run peer, the claim consent, the live admission window and the
lease endpoint. It then installs the execution lock under the claim guard, and the
SDK reads it back before it touches the device. A retry from the same peer reuses
the lock. A second holder is refused. A foreign lock blocks the install. A lease
alone, or a wrong `generation`, `phase`, `issue_id` or `device_id`, grants no SDK
access. When the run ends the lease fences, and the SDK revalidation fails.

**Release cleanup.** `verify-release` removes the lock file only if it still
holds this lease's installed owner and the holder process is gone. A live
holder blocks release with `execution_lock_busy`. A replaced or foreign lock is
never touched.

**Trust limit.** Broker, SDK and launcher share one Unix UID. The consent file,
the actor label and the principal and run fields are cooperative controls, not
credentials. Any process of that user can write them. The broker defends
against stale, mismatched and racing requests. It does not defend against a
hostile same-UID process.

## Managed Multica host binding (CHE-5868)

Producer contract pin: `cheese-work/multica@6d95bc618617c20baa7e1e2d9ccf9991d9e7d3cc`,
[draft PR 1643](https://github.com/cheese-work/multica/pull/1643).

A Codex shell can see PID 1 inside its tool namespace. That PID is not a host
holder identity. The managed local route accepts an opaque launcher reference
instead of probing the shell's `/proc` or borrowing a daemon PID.

This route is **off by default**. It requires separately deployed Multica launcher
support and owner configuration on both sides. The owner selects one existing
0700 directory outside task writable roots with `MULTICA_RUN_BINDINGS_DIR` in
the Multica daemon environment and `managed_bindings_dir` in the broker's private
composition JSON. Both services must run as the same owner in the same host PID
namespace. A bad configured directory fails startup; an absent setting preserves
the existing local PID route and refuses managed references. This change does
not edit an installed composition, restart a service or admit a device.

The native launcher allocates a 256-bit random `MULTICA_RUN_BINDING_ID` per launch
attempt. It publishes `<id>.json` (0600) atomically only after successful start.
Version 1 has exactly these fields:

```text
version=1, binding_id, agent_id, principal, task_id, issue_id,
pid, process_start, boot_id, pid_namespace
```

`principal` is the trusted task's agent ID. `task_id` is the exact Multica task ID,
not the issue ID or a caller-invented run label. `pid` is the launcher's actual
child process root in its host namespace, with Linux start ticks and boot ID.
Exec wrappers retain this PID. A waiting wrapper counts only while it remains
alive; detached children cannot extend its binding. The launcher revokes on
cancellation, failed startup and lifecycle exit. Dead or reused holders fail
independent broker probes even if a stale file remains.

`acquire` and `claim` accept mutually exclusive `--pid` or `--managed-binding`.
For an admitted CHE-5792 run, the managed arguments are:

```sh
--principal "$MULTICA_AGENT_ID" --agent-id "$MULTICA_AGENT_ID" \
--issue-id CHE-5792 --run-id "$MULTICA_TASK_ID" \
--managed-binding "$MULTICA_RUN_BINDING_ID"
```

These are arguments to the existing CLI, not an admission or an instruction to
acquire now. Pool, purpose, ticket, idempotency key and the device grants still
follow their existing contracts. Managed mode never calls client-side
`process_identity`. RPC clients cannot choose the registry path or submit an
alternate host PID. The broker resolves the reference, checks the entire
agent/task/principal/issue association, then independently checks namespace,
boot, start time and process liveness. Missing, malformed, unsafe or replaced
records fail closed. Concurrent tasks cannot accidentally use each other's
reference. Maintenance re-resolves the exact persisted record before the writer
lock, fences active groups and parks queued/offered bindings on revocation.

Owned recovery uses the resolved host root with all existing complete-work
journal, descendant, PID-reuse, daemon-exclusion and leader-release checks.
No automatic journal or cleanup permission is inferred from a managed binding.
Uncertain recovery still quarantines. Same-UID labels and private files remain
cooperative, not authentication against the host owner. Credential-isolated or
remote execution uses the separately gated R1 route (CHE-4513); this is not a
relay or a substitute for R1 activation.

Offline checks use synthetic inventory only:

```sh
python3 -B tests/unit/runtime/test_device_lease_managed_runs.py -v
```

For cross-repository proof, Multica's `TestBindingNestedNamespace` accepts
`ARTEMIS_MANAGED_BINDING_PROBE` pointing to this checkout's
`tests/unit/runtime/managed_binding_contract_probe.py`. The probe uses only a
temporary database and fake inventory: publish, resolve, synthetic grant,
revoke, fence. It does not connect to an installed broker or device.
