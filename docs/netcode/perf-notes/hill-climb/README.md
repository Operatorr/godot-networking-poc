# Hill-climb: the one-minute stress loop and the climb to 1000 players

**Status:** Active (started 2026-10-29). This directory is the **single place** to look for
"where are we, what is the bottleneck, what do we try next". The ledger next to it
([`ledger.md`](ledger.md)) gets one row per run, appended automatically.

## Why this exists

The 2026-10-13/14 Hetzner campaign (`../load-test-reports/2026-10-14-one-pass/`) took 20–30
minutes per run (5-minute measured window, two remote hosts, archive + audit pipeline) and ended
with Strategy ramps breaking at **176–191 authenticated players** and a conclusion of *"the CPU
hot path and the role of retransmissions are not measured"*. Every later "bounded diagnostic"
(2026-10-21, -22, -29) spent its budget on measurement validity and never answered **why**.

The fix is a loop that is cheap enough to run after every change: **one command, ~90 seconds,
full telemetry, a report an agent can read in one screen.** Only with that loop in place does
iterating (hill-climbing) on the server make sense.

## The loop

```bash
./scripts/quick_stress.sh                        # 100 strategy bots × 60 s, local Arena
./scripts/quick_stress.sh --bots 200 --label x   # a rung of the ladder, tagged
cat loadtest-runs/latest/REPORT.md               # the report (also printed to stdout)
```

What one run does (no human in the loop, ~90 s for 100 bots):

1. `cargo build --release` (incremental: seconds when nothing changed).
2. Starts a **local Arena** (`deployment/server_config.loadtest.json`: `max_players 999`, no API,
   unsigned tickets) with `OMEGA_MEASURE_DIR` on → per-tick `ticks.csv` + 1 Hz `server.ndjson`
   (loop-phase timings, bytes by packet type/channel, events by type and delivery, procfs CPU/RSS,
   socket read gaps).
3. Starts a 1 Hz **host sampler** (`scripts/quick_stress/sample_host.py`): server + swarm process
   CPU/RSS, system CPU/steal, host-wide UDP `InErrors/RcvbufErrors/SndbufErrors`, the server
   socket's rx/tx queue + drops.
4. Runs the swarm: `--scenario quick` = **strategy** (gameplay-like) bots, **one join per 100 ms**,
   sharded over `--threads` OS threads (default `min(4, nproc-1)`) so the generator is never the
   bottleneck on a multi-core box.
5. Stops everything, renders `REPORT.md` + `summary.json` (`scripts/quick_stress/report.py`),
   prints the verdict block + key numbers, appends a row to [`ledger.md`](ledger.md).

The measured duration starts only when every swarm shard has finished its ramp, so the requested
population is up for the whole of it. Cancelling the harness stops the swarm, server and sampler,
exits 128+signal and renders no report. Report fixtures:
`python3 -m unittest discover scripts/quick_stress`.

Everything lands in `loadtest-runs/<utc-timestamp>-<label>/` (gitignored; `loadtest-runs/latest`
is a symlink). Typical sizes for 100 bots × 60 s: `ticks.csv` ~300 KB, `server.ndjson` ~400 KB,
logs < 100 KB. The server logs at `info` (two lines per join, nothing per hit/projectile);
the report's *Log hygiene* section flags any file over 20 MB — fix the source, don't sample it.

Wall-clock budget: ramp (bots × stagger) + duration + ~10 s. 100 bots × 60 s ≈ 85 s; 200 bots ≈ 95 s.

For the CAX11 with Mac mini bots, use `scripts/cax11_climb/climb.py`: alternating trials, identity
proven by hash and config diff, median and range per arm, and a run budget. Its evidence lands in
`loadtest-runs/cax11-climb/`.

For the European certification, use `scripts/cax11_climb/certify.py` with an SSH-accessible
Linux generator with at least four vCPUs. Build `omega-server` and `omega-load-test` in separate
host checkouts from the same merged `master` commit. Allow only the generator to reach the
isolated Arena on UDP 8081. The private settings file gives the SSH targets and checkout paths,
the SSH key and known-hosts file, the Arena address, and the source commit. Run:

```bash
python3 -B scripts/cax11_climb/certify.py freeze /path/to/private-settings.json
python3 -B scripts/cax11_climb/certify.py run /path/to/private-settings.json
```

The command writes the freeze, run journal, smoke and trial evidence under
`loadtest-runs/cax11-europe/`. It runs 200 and 225 five times each, then confirms the
highest 5/5 population three times. A gate failure consumes its scheduled slot.
Infrastructure reruns share a separate two-run allowance and require a recorded reason.
If the controller stops after reserving a slot, inspect the evidence before recording
an infrastructure invalidation in that attempt's `invalid.json` and resuming.

### Reading a report

The first screen is the whole answer:

- **PASS/FAIL/INCOMPLETE** and *Why not a pass* — connected/requested, peak server population and
  how long it held, bot errors, failed success criteria, ticks over 33 ms, kernel receive-buffer
  drops. **INCOMPLETE** means no gate failed but one could not be measured (no Tick data, a dead
  sampler, an unavailable drop counter); it never counts as a pass.
- **Bottleneck read** — in the order each one invalidates the next: *GENERATOR-BOUND* (swarm CPU
  per thread > 85 %: the server numbers are suspect, add threads/hosts), *SERVER CPU-BOUND*
  (> 85 % of a core, with the two biggest loop phases named), *UDP RECEIVE OVERFLOW*,
  *ENET RETRANSMIT STORM* (server-view loss > 5 % with kernel drops; without drops it reads
  *ENET PACKET LOSS*, and high RTT alone reads *ELEVATED RTT*), *TICK OVERRUN* (p95 > 33.3 ms),
  *NETWORK* (loss > 2 % / RTT p95 > 150 ms), or *NO BOTTLENECK HIT* with a naive linear headroom
  estimate.
- One line each: server CPU, bots CPU, tick p95/max, % ticks over 33 ms, RcvbufErrors, RTT p95,
  loss, KB/s per bot, **reliable events per peer per second**, server bytes out.

Then the tables, in the order you need them when the verdict says CPU-bound: tick work
distribution → **CPU by loop phase** (`service_and_route` = ENet receive + packet handlers,
`simulation` = movement/projectiles/AI/collisions, `snapshot_build` = AoI + delta scheduling +
encoding, `outbox_flush` = encode + `peer.send` for every queued packet, `enet_flush` = ENet
command/ack processing + UDP sends; `snapshot_build` runs inside `world_tick`, and the "phases sum"
counts it once) → traffic by packet type and channel → **GameEvent packets per second by type and
delivery** (the reliable column is the N² term) → host → bots → criteria → log hygiene.

### Success criteria (what "flawless" means)

From `rust/load_test/src/metrics.rs`, asserted by the swarm: RTT avg < 100 ms, RTT p95 < 150 ms,
bandwidth < 5 KB/s per player, ENet loss < 2 %, crash rate < 5 %, tick rate ≥ 30 Hz. The report
adds: every requested bot connected, zero bot errors, < 1 % of ticks over 33.3 ms, zero kernel
UDP receive drops.

Two of these need a decision before they can gate anything (see *Open questions*): the
**5 KB/s** bandwidth gate is already failed at 20 strategy bots (10 KB/s) and the swarm's
**tick-rate** estimate reads 29.9997 Hz on a perfect server (truncated u32 `server_ms` spans);
the report uses the server's own tick clock for that criterion.

## The ladder (checklist)

Climb one rung at a time. A rung is **done** when a 60 s quick run passes every criterion at
that population on the reference box. Record the rung's run in the ledger and link it here.
Each `[ ]` is a decision or a measured fact; tick it with the ledger row that proves it.

- [x] **Loop exists**: one command, < 2 min, report readable in one screen. (2026-10-29, this doc)
- [x] **Generator is not the bottleneck**: swarm sharded over threads (`--threads`),
      swarm CPU reported per run.
- [x] **Server loop phases measured** (service/route, simulation, snapshot build, outbox flush,
      ENet flush) + process CPU + reliable-event rates by type. No more "hot path not measured".
- [x] **Rung 50** strategy: PASS at 60 s (`harness-check`, 2026-10-29; bandwidth 19 KB/s reported separately).
- [x] **Rung 100** strategy: PASS at 60 s (`changeA-100`, 2026-10-30: CPU 22 %, tick p95 8.7 ms, 0 drops).
- [x] **Rung 150** strategy: PASS at 60 s (`changeA-150`: CPU 38 %, tick p95 15.8 ms, 0 drops, RTT p95 3 ms).
- [ ] **Rung 200** strategy: *near-pass* locally (`changeA-200`: 200/200 connected for the full
      minute, RTT p95 8 ms, loss 0.08 %, CPU 58 %, tick p95 25.9 ms — but **178** kernel drops and
      0.7 % of ticks over 33 ms). Blocked on Change C (Snapshot build = 13 ms of the 18 ms tick).
      *(The old wall: 176–191 on CAX11; 12/200 survived locally before Change A.)*
- [x] **Rung 200 on CAX11** with Change A. All six gates passed in five runs with a Frankfurt
      generator. See [the European certification ledger](ledger.md#cax11-europe-20261202).
- [ ] **Rung 300**
- [ ] **Rung 500** — POC target floor.
- [ ] **Rung 1000** — POC target ceiling.
- [ ] **Same rung on the live host class** (Hetzner CAX11 / CCX13 / DO droplet): the local box is
      a 4-vCPU shared VM; the ladder here measures the *code*, the live run measures the *box*.
- [x] **5-minute confirmation** at 200 on CAX11. All three runs held 200 players for at least
      five minutes and passed all six gates. See [the European certification](cax11-europe-certification-20261202.md).

Optimization candidates are listed under *Hypotheses* with their status; when one is applied,
re-run the rung that failed, append the ledger row, and move the hypothesis to *Confirmed* or
*Refuted* with the before/after numbers.

## Hypotheses for the 190 wall

Written from the first local ladder (see *Findings* below) and the Hetzner evidence
(`../load-test-reports/2026-10-14-one-pass/CAX11-CONCLUSION.md`). Status: **untested / testing /
confirmed / refuted**. Each one names the measurement that decides it.

| # | Hypothesis | Decides it | Status |
|---|---|---|---|
| H1 | **Reliable broadcast storm.** Every `PROJECTILE_FIRED` (player *and* monster), `DAMAGE`, `EXP_GAIN`, `ABILITY_EFFECT`, … is a reliable ch1 packet **broadcast to every connected peer with no AoI filter** (`rust/server/src/sim/world.rs`, `outbox.broadcast`). Packets/s = players × events/s, events/s ∝ players ⇒ **N²**. Each one is an ENet reliable command (allocation, ack bookkeeping, retransmit timer) on the server and an ack datagram from every client back to the server. | `event_sends_per_s` total vs players in the report; `outbox_flush` + `enet_flush` phase share; datagrams in/s. | **confirmed, fixed by Change A** — removing events (movement run) made 200 trivial; AoI-scoped + unreliable events take the 200 rung from 12 survivors to 200/200 at 8 ms RTT |
| H2 | **Snapshot build is O(peers × visible entities)** per tick (`broadcast_state_updates`: per peer a grid query, a HashSet of previously-visible ids, a delta-mask check per visible entity, a sort, encoding). With everyone in one 2000-unit arena and AoI 1000 u, most peers see most entities. | `snapshot_build` % of core vs players (expect ~N² in a clustered arena). | **confirmed** (~N^1.6: 1.7 / 5.2 / 10.3 ms at 50/100/150; 7.8 ms at 200 movement) — the next wall after H1, around ~450 players |
| H3 | **Kernel receive-buffer overflow is a symptom of (H1/H2) stalls**, not a cause: a 20–30 ms tick leaves the 512 KB socket buffer to absorb a full tick of inbound inputs + acks from N clients; past ~150 clients at ~100 B × 30 Hz + acks that is > 512 KB per stall. | `RcvbufErrors` appearing only when `tick p95` or `read-gap max` crosses ~20 ms. If drops appear with low tick times, buffer size/drain cadence is the cause instead. | **confirmed as trigger, refuted as cause**: drops start at 150 with p95 22 ms; 16 MB buffers keep peers alive but the storm (H1) then pins the CPU |
| H4 | **Generator saturation** on the Hetzner bot host (single-threaded swarm at 81–87 % of a core) distorted the 190 reading. | Bots CPU per thread in the report; the sharded swarm removes it. | **fixed in harness** (3 threads ≤ 56 % total at 200); re-measure on Hetzner |
| H5 | **Host class**: CAX11 is 2 shared Ampere vCPUs; a dedicated x86 core (CCX13) moves the wall but does not change the N² shape. | Same rung on both hosts; compare `ms per tick` per phase. | **not the explanation**: the local VM reproduces the CAX11 collapse at the same population with the same signature |
| H6 | **Bandwidth gate**: 5 KB/s per player is unreachable with the current snapshot size (~15 KB/s per player of ch0 deltas at 50 bots) — either the gate or the wire format has to change. | Snapshot bytes per peer per tick vs the 1200 B/snap budget; what the peer budget scheduler defers. | **confirmed**: 16–42 KB/s per player at every rung, all Snapshot bytes — needs a decision |

## Decisions (2026-10-30, on PR #52)

1. **Bandwidth**: 5 KB/s per player stays a **long-term target**, reported on its own line in
   every report and never folded into the scaling PASS/FAIL. (Rungs below are judged on
   connectivity, errors, tick budget, kernel drops, RTT and loss.)
2. **Event delivery**: AoI-scope events; use unreliable delivery only where authoritative
   Snapshot recovery is validated. → Change A, implemented, see Findings.
3. **Reference host**: the rented Hetzner **CAX11** pair for the 200 rung and above; the user's
   own machine only through a scheduled Wayfinder ticket. Order of work: A → re-run 200 →
   reassess B and C (C looks good too).

## Findings

_Newest at the bottom. Numbers are from `loadtest-runs/<label>/REPORT.md` (ledger rows in
[`ledger.md`](ledger.md)); the box is a 4-vCPU shared x86 VM, swarm on the same box over 3 threads._

### 2026-10-29 — first local ladder, strategy bots, 60 s: the wall is at 200 and it is not CPU

| bots | tick avg / p95 / max ms | snapshot build ms/tick | sim ms/tick | service+route ms/tick | outbox+ENet flush ms/tick | server CPU | reliable events/s total (per peer) | server out | bytes in/s · datagrams in/s | server-socket drops | result |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 50 | 2.9 / 3.9 / 91 | 1.7 | 0.3 | 1.0 | 0.9 | 13 % | 7.9 k (158) | 0.9 MB/s | 32 KB/s · 3.3 k | 0 | all criteria but bandwidth (19 KB/s per bot) |
| 100 | 8.2 / 11.5 / 19.5 | 5.2 | 0.5 | 1.5 | 2.5 | 30 % | 39 k (390) | 2.9 MB/s | 65 KB/s · 7.2 k | 0 | all criteria but bandwidth (32 KB/s per bot) |
| 150 | 16.4 / 22.5 / 44.7 | 10.3 | 1.1 | 2.3 | 5.0 | 56 % | 100 k (671) | 5.6 MB/s | 97 KB/s · 12.3 k | **1,117** | criteria pass except bandwidth; **first kernel drops**, 48 % of ticks > 16 ms |
| 200 | collapses within 5 s of the 200th join | — | — | **one `host.service()` call of 1.45–1.67 s** | — | 35 % avg, 100 % peaks | 190 k/s offered | — | — | **191–193 k** | 188/200 peers time out (ENet reason 0) inside 20 s; server RSS 12 → 134 MB |

**What the numbers say (the "why" the Hetzner campaign could not give):**

1. **The per-tick cost is super-linear and the Snapshot build is two thirds of it.**
   `snapshot_build` goes 1.7 → 5.2 → 10.3 ms for 50 → 100 → 150 players (≈ N^1.6: every peer
   evaluates every entity inside its 1000 u AoI, and in a 2000 u arena that is nearly everyone).
   Pure simulation (movement, projectiles, AI, collisions) is 0.3 → 1.1 ms: **not** the problem.
   Extrapolated, the Snapshot build alone passes the 33 ms tick budget around **220–250 players**
   on this box, regardless of anything else. → H2 **confirmed**.
2. **Reliable GameEvents are the N² term on the wire.** 158 → 390 → 671 reliable packets *per
   peer per second* at 50/100/150 (7.9 k → 39 k → 100 k packets/s on the server), 42–55 % of them
   `PROJECTILE_FIRED`, then `EXP_GAIN` and `DAMAGE`. Each is one ENet reliable command per peer
   (allocation, sequence/ack bookkeeping, retransmit timer) and one ack back from each client.
   At 200 the server was *offering* ~190 k reliable packets/s and 18–22 k UDP sends/s. → H1
   **confirmed** as the dominant traffic/packet-rate term (bytes are still dominated by Snapshots:
   24 KB/s vs 4.7 KB/s per player at 100).
3. **The collapse at 200 is a feedback loop, not a CPU ceiling.** Timeline from the 1 Hz samples
   (`n200-default-buf`): at t≈20 s (199 peers) UDP sends jump 9.9 k → 18.5 k/s while datagrams
   *received* stay flat at ~12 k/s — i.e. the server socket is already dropping inbound (acks +
   inputs); ENet's mean peer RTT goes 2 → 51 ms. Five seconds later: received 3.2 k/s, sends
   22 k/s (retransmits), RSS 21 → 103 MB (queued reliable commands), one `host.service()` call of
   0.8 s, then 1.67 s (ENet walking its sent-reliable lists / freeing queues), peer loss 2 → 9 →
   16 %, and peers time out one after another. Server CPU averaged 35 % during this; only the
   1 s peaks hit 100 %. **Dropped acks → retransmits → bigger queues → longer service stalls →
   more drops.** This is exactly the Hetzner sequence ("receive-buffer errors → later near-core
   CPU and lost players → join timeout"), reproduced on a laptop-class VM in 90 s.
4. **Why the drops start at 150–200**: the server socket's 512 KB receive buffer is measured in
   kernel skb *truesize* (≈ 2 KB per small datagram), so it holds only ~250 datagrams ≈ **20 ms of
   inbound at 150 players, 15 ms at 200**. Any tick longer than that drops the acks that arrived
   during it. At 150 the p95 tick is 22 ms → 1,117 drops; at 200 the tick is ~17 ms *before* the
   storm starts, and every drop makes the next tick longer. → H3 is the **trigger**, H1 + H2 are
   the **fuel** — see the two isolation runs below: a 16 MB buffer keeps the peers alive but
   the storm then pins the CPU; removing the events removes the wall entirely.
5. **The bandwidth gate (5 KB/s per player) is failed at every rung** (19 / 32 / 42 KB/s). It is
   Snapshot bytes (15–24 KB/s per player at 50–100, 1200 B/snap budget × 30 Hz = 36 KB/s cap),
   not events. The gate needs a decision (open question 1).
6. **The generator was never the limit here**: 3 swarm threads at 19–54 % of a core total. The
   Hetzner bot host (single thread, 81–87 %) *was* at its limit — H4 fixed in the harness.

### 2026-10-29 — two isolation runs at 200 that settle it

| run | change | peers kept | RTT avg / p95 | tick avg / p95 ms | server CPU | `service_and_route` | `snapshot_build` | reliable events/s (per peer) | socket drops | send-queue max |
|---|---|---|---|---|---|---|---|---|---|---|
| `n200-buf16mb` | 16 MB recv + send buffers (config max; kernel doubles to 32 MB) | **200/200** | **765 / 1855 ms** | 10.2 / 30.8 (max 115) | **98 %** | **69 % of a core**, 23 ms/tick, one call of **3.7 s** | 18 % (5.9 ms) | 92 k (476) offered, ENet peer loss peaked 23 % (worst 57 %) | 109 k | **28.8 MB** |
| `n200-movement` | same 200 bots, `movement` behavior (no shooting ⇒ no events) | **200/200** | **2.1 / 5 ms** | **10.9 / 14.5** (max 57) | 37 % | 4 % (1.4 ms) | 23 % (7.8 ms) | **405 (2)** | 45 | 123 KB |

- **Bigger socket buffers remove the trigger but not the fuel.** Nobody times out any more, yet
  the server is now a one-core ENet retransmit machine: 69 % of the CPU is `host.service()`
  (ack/retransmit bookkeeping over the reliable queues, not our packet handlers), 29 MB of
  datagrams queued on the send side, and players see 1–2 s RTT — unplayable, just differently.
- **Take the reliable events away and 200 players is an easy rung.** Same box, same snapshot
  traffic (3.1 MB/s, 16 KB/s per player), 11 ms ticks, 2 ms RTT, 37 % CPU. The Snapshot build
  (7.8 ms) is now the only term that grows, and it is ~N^1.6: it reaches the 33 ms budget
  around **~450 players** on this box with no further change.

**Conclusion — why we could not get past ~190:** the per-projectile / per-damage / per-XP
**reliable broadcasts** (N² packets, ~100 k/s at 150, ~190 k/s offered at 200) saturate ENet's
reliable machinery; the first long tick drops acks from the 512 KB receive buffer, ENet
retransmits, queues grow, `host.service()` stalls for seconds, and peers time out. It is not
the host class (the local 4-vCPU VM reproduces Hetzner CAX11 exactly), not projectile *count*
(≈100–250 live projectiles are cheap to simulate), not packet size, and not the generator.

**What to change, in order of leverage (each one is a quick_stress run away from being measured):**

- **A. (DONE 2026-10-30, commit `98a6304`) Stop broadcasting `PROJECTILE_FIRED` reliably to everyone.** Scope it to peers whose AoI
  contains the shooter (the Snapshot already carries the projectile entity for everyone else) and
  consider making it unreliable-sequenced (a lost fire event is healed by the next Snapshot).
  Same AoI scoping for `DAMAGE`, `EXP_GAIN`, `ABILITY_EFFECT`. Expected: reliable packets/s from
  ~N² to ~N × AoI-density; ack traffic and ENet bookkeeping shrink with it. Removes the fuel.
- **B. Make a long tick unable to drop acks**: raise the receive buffer to the 16 MB config max
  (and `net.core.rmem_max` on the host), and/or move socket reads off the tick thread. Removes
  the trigger; does not fix the growth.
- **C. Cut the Snapshot build**: cache the per-peer visible set and only re-evaluate entities
  whose grid cell changed; skip the per-peer `HashSet` rebuild; encode each entity's record once
  per tick and share bytes across peers. Expected: `snapshot_build` from N^1.6 toward N·k.
- **D. Then** re-run the ladder and climb.

### 2026-10-30 — Change A measured: the 200 rung goes from 12 survivors to 200, RTT 8 ms

What A does (`rust/server/src/sim/{world,combat,player}.rs`, `net/outbox.rs`): every per-shot /
per-hit event is sent to `PlayerManager::aoi_recipients(anchor, always)` — authenticated peers
within the Snapshot AoI *exit* radius of where it happened, plus the parties involved — instead
of to everyone. Player-owned `PROJECTILE_FIRED` is additionally **unreliable** on the Snapshot
channel (validated recovery: the projectile entity rides every Snapshot; player-projectile hits
are resolved server-side; a lost event costs one client a tint and a shoot sound). Monster-owned
`PROJECTILE_FIRED` stays reliable because the client's PvE hit reports need the owner.
`EXP_GAIN` and `RESPAWN` became unicasts (the client already dropped every one that was not its
own). `KILL_PVP`, `PLAYER_INFO`, `LEADERBOARD`, `PROGRESS` are untouched. Covered by
`projectile_and_damage_events_are_aoi_scoped` in `world.rs`.

| bots | | tick avg / p95 / max ms | snapshot build ms/tick | service+route | server CPU | reliable+unreliable events/s (per peer) | avg recipients (of N) | socket drops | RTT p95 | result |
|---|---|---|---|---|---|---|---|---|---|---|
| 100 | before | 8.2 / 11.5 / 19.5 | 5.2 | 1.5 ms | 30 % | 39 k (390) | 100 | 0 | 3 ms | pass |
| 100 | **after A** | **6.3 / 8.7 / 18.2** | 4.3 | **0.7 ms** | **22 %** | **15 k (154)** | 33.5 | 0 | 3 ms | pass |
| 150 | before | 16.4 / 22.5 / 44.7 | 10.3 | 2.3 ms | 56 % | 100 k (671) | 150 | **1,117** | 8 ms | drops |
| 150 | **after A** | **11.5 / 15.8 / 23.4** | 8.1 | **0.9 ms** | **38 %** | **38 k (252)** | 44 | **0** | 3 ms | **pass** |
| 200 | before | collapse | — | 1.5 s stalls | 35 % avg / 100 % peaks | 190 k offered | 200 | **193 k** | 217 ms, 12/200 alive | fail |
| 200 | **after A** | **18.2 / 25.9 / 39.9** | 13.1 | 1.1 ms | 58 % | **78 k (393)** | 58 | **178** | **8 ms, 200/200 alive** | near-pass |

Verified per the decision list:

- **Gameplay correctness**: kill rates unchanged at equal population (KILL_PVP 7.9/s at 100 before
  and after; 14.9/s at 200), respawns and leaderboard flow unchanged, bots still dodge (they learn
  owners from the same events), 0 decode failures, 0 bot errors, all 91 server unit tests green
  including the new scoping test. *Not* play-tested in Godot in this session (no engine here):
  the client paths touched are read-only verified (`arena_base.gd` handlers, `client_entity_manager.gd`
  projectile sources). A human smoke run is the remaining check.
- **Average event recipients**: `PROJECTILE_FIRED` reaches 47 of 100, 91 of 200 players (the AoI
  exit ring is 1100 u in a 2000 u arena, so ~half the arena is "visible"); `EXP_GAIN`/`RESPAWN`
  exactly 1. Total event packets/s: 39 k → 15 k at 100, 100 k → 38 k at 150.
- **Retransmissions**: ENet smoothed peer loss 0.00–0.03 % at every rung (was 13–23 % at 200),
  RTT mean 2–9 ms (was 0.6–5.7 s).
- **CPU / ticks / RTT / kernel drops**: table above.

Where the remaining cost is, at 200: `snapshot_build` **13.1 ms of the 18.2 ms tick (39 % of a
core)**, scheduler deferring 6,739 entity records per tick with 61 % of peers at their byte
budget — Change C is now the lever. `PLAYER_INFO` is the next largest event (73/s per peer at
200: it is re-broadcast on every level-up) and could be coalesced into the leaderboard cadence.


### 2026-11-02 — CAX11 Change A, Mac mini bots: 200 connected, FAIL

One authorized 200-strategy run at frozen `0c9ecaf`, with bots on the operator's Mac mini
instead of a second CAX11. The server retained 200 for 70.10 s; the selected full minute
contains 1800 consecutive Ticks at 200, zero bot errors, Tick p95/max 27.65/59.24 ms and
0.167% over 33.3 ms. **FAIL:** 5,656 server socket drops across the run and RTT p95 221 ms.
Idle path RTT was already about 208 ms; this is not a same-location capacity comparison.
Server CPU averaged 78.6% of a core; Snapshot build 16.19 ms/Tick. Mac workers averaged
27.17%/27.10% CPU, with no observed CPU saturation. Bandwidth 46.23 KB/s remains separate.
The CAX11 rung stays unchecked; no higher rung or Change C was attempted.
See [compact evidence, commands, hashes and limitations](cax11-changeA-200-20261102.md).

### 2026-11-03 — CAX11 Tick work climb: 225 players pass everything but absolute RTT

A bounded climb on one CAX11 with Mac mini bots, under a frozen harness (`scripts/cax11_climb/`).
A 2 MiB receive buffer ended socket drops at 200 (47,893 median to 0 in 5/5 runs). The frozen case
then became **225 players**, the lowest ladder step that misses the Tick gate with everyone
connected. **Tick work p95 went from 35.89 to 23.53 ms (−34.4%)**, overruns from 10.3% to 0.22%, and
server CPU from 98.5% to 68.3% of a core. All gates except absolute RTT pass in 5/5 runs. Four of nine
attempts were kept: a cheaper hash for Snapshot keys, a byte-at-a-time bit writer with id bitsets,
compact sort keys, and presized buffers with one delta-cache probe. Output is byte-identical to the
old pipeline. Bot RTT p95 is still about 219 ms on a 207 ms path, so the CAX11 rung stays unchecked
until a closer bot server exists. Rare stalls and a higher deferred records p95 remain open.
See [the evidence, attempts and limits](cax11-tick-climb-20261103.md).

### 2026-12-02 — CAX11 certified at 200 with Frankfurt bots

The Falkenstein CAX11 passed all six gates **5/5 at 200** and **3/3 in the
five-minute confirmation**. The 225-player result was **4/5**. One run held
all 225 players but recorded 14,800 receive drops and 2.06% of Ticks over
33.3 ms. The same burst included three `service_and_route` calls over 100 ms.
The four-vCPU generator stayed below 36% on its busiest sampled worker, with
zero UDP errors and zero connect timeouts in the campaign. The 300-player
climb can start with its own European baseline and include the game-host stall
in its profiling. See [the certification evidence](cax11-europe-certification-20261202.md).
