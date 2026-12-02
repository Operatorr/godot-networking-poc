# Part 2: One server core holds 200 realtime players at 30 Hz

> **Author's rewrite draft, Article C2.** The evidence freezes at the
> [200-player certification][certification]. [Part 1](omega-load-testing.C1.md) covers the industry
> cases and replication math. The [shared appendices](omega-load-testing.appendices.md) hold the
> derivations, bit layouts, and run evidence. The [article notes](README.md) track the drafts.

---

## 0. Cold open: 200 players and a 33.3 ms budget

One single-threaded Omega Realm server held **200 authenticated Strategy bots at 30 Hz** on a
Hetzner CAX11 in Falkenstein. A separate bot host in Frankfurt supplied the load. All six gates
passed in five short runs and three runs that held the full population for at least five minutes.

At 225, four of five short runs passed. In the one failure, everyone stayed connected, yet 37 of
1,800 Ticks ran over 33.3 ms and the server dropped 14,800 datagrams at its receive queue. A median
p95 can look comfortable while individual stalls leave the socket unread. These runs put the
focus on tail Tick time and the receive queue. [Certification report][certification].

The first CAX11 campaign asked a different question. On the original build, five join ramps
requested 200, 250, 500, 750, and 999 and peaked at **191, 185, 176, 180, and 190**. The server's
socket began dropping UDP datagrams at **131–164 authenticated players**, while the game process's
one-second CPU samples read **57–76% of one core**. Higher CPU use, lost players, and join timeouts
followed. Every ramp failed before its five-minute measurement window. Those peaks record failed
joins. The certification measures sustained play under defined gates. [Strategy extension report][strategy-ext].

[Original Strategy ramp timelines (F1)](../netcode/perf-notes/load-test-reports/2026-10-14-one-pass/strategy-extension-timelines.png) show authenticated population and game- and bot-host CPU for all five ramps.

[Part 1](omega-load-testing.C1.md) explains the industry limits. Here we open up the wire format
and follow the test from those failed ramps to the scoped result at 200.

---

## 1. What Omega is

Omega Realm is a top-down 2D bullet-hell shooter built to stress-test netcode. Gameplay is minimal
on purpose: three Classes, a shooting attack and one ability each, HP only, one monster type. The
question behind it: can one server **Instance** hold **500–1000 concurrent realtime players**?

- **`omega-server`** is Rust, with a **single-threaded, fixed 30 Hz Tick**. One thread runs the
  simulation, services the network, encodes and flushes.
- Transport is **ENet over UDP** (`rusty_enet` 0.4.0). Three channels: ch0 unreliable sequenced
  (delta Snapshots, ActionConfirm, and player-fire Game events on the certified build), ch1
  reliable (Baselines and other Game events, including monster fire), ch2 unreliable sequenced
  (input). [Certified revision wire contract][wire-certified].
- **`sim_core`**, a shared Rust crate, runs on the server and inside the Godot client's prediction,
  so both use the same movement math. The client requests actions and the server decides the result.

A **Tick** is one server simulation step, scheduled every 33.3 ms at 30 Hz. A **Snapshot** is a
world-state message to one client. The configured Snapshot cadence here is also 30 Hz. A
**Baseline** is a full-state Snapshot that later deltas reference. **AoI** is the area around a
player that governs which entities are sent. A **Game event** is a one-shot occurrence such
as a shot or a kill. A **Frame** is one client render.

The load tests use one Arena Instance, 2,000 × 2,000 units, with the Go API and persistence switched
off. This part doesn't cover how the game *feels* (prediction, interpolation, render smoothness);
it is about how many players one Instance can carry, and why.

---

## 2. Recap: the formula in one page

Part 1 derives this in full. What this part needs:

```
down per client   D = f · ( ceil(k · b_e / 8) + d · (H_s + H_d) )
server egress     E = N · D
naive broadcast   k = N − 1                       → E grows as N²
AoI               k = min(N − 1, ρπR², k_max)      → E grows as N · k
```

Here f is the Snapshot rate, k the entities in one client's Snapshot, b_e the bits per entity,
H_s the Snapshot header, H_d the modeled 38 bytes for an IPv4 datagram with one unreliable
ENet command (20 IP + 8 UDP + 2 ENet header + 8 ENet command), and d the datagrams per Snapshot.

Two consequences. First, **bit-packing and delta encoding are constant factors**; only shrinking k
changes the exponent. Second, a Snapshot should fit one datagram: the IPv6 minimum MTU of 1,280
bytes, less 60 bytes of worst-case headers, leaves 1,220, so we cap game payload at **1,200 B**.
At 1000 players and 30 Hz, naive broadcast of 63-bit records needs about 2 Gbit/s of egress; with
k capped at 64 it needs 133 Mbit/s.

Part 1's two reference points sit at opposite ends of k. **Battlefield** keeps nearly everyone
relevant to everyone, k ≈ N − 1, and pays in tick rate: DICE's 2015 guidance put a 64-player
server at 60 Hz on a whole box, four times the hardware per match of the 30 Hz default. **Rust**
runs a hard grid cull of about 350 m on a 4.5 km map, so at 1000 players k is roughly 10–40, and
its per-player traffic works out to about 14.3 kB/s [D]. Rust gets past the bandwidth wall and hits
a CPU wall at a few hundred players instead. Keep both in mind for where Omega lands.

On the CPU side, the work per Tick has an N · k serialisation
term against a fixed 33.3 ms budget. Formula sheet: [Appendix A](omega-load-testing.appendices.md#appendix-a-formula-sheet).

---

## 3. Omega's wire format, bit by bit

Every packet is `[u8 type][payload]`, no length field (ENet keeps datagram boundaries). Bit fields
are packed **LSB-first**; byte-sized writes pad first, so headers stay byte-aligned and only entity
records form a bitstream. Positions are `trunc(v × 10)` clamped to i16: 0.1-unit steps, truncated
toward zero. The Arena is 2,000 units wide, so 15 bits would do; we send 16.

**Upstream** is a 22-byte `PlayerInput` every Tick: sequence, input flags, aim, predicted position
and velocity, cursor, render Tick and RTT, all byte-aligned. That's **660 B/s** of payload, or
1.8 KB/s on the wire, since each 22-byte input rides in a 60-byte datagram. It isn't bit-packed;
packed, it would be 13–14 B. Full layout: [Appendix B](omega-load-testing.appendices.md#appendix-b-full-bit-layouts).

**Downstream** is the Snapshot:

```
Delta Snapshot header (16 B)
┌──────┬──────────────┬──────────────┬───────┬────────────────┬──────────────┐
│ type │ server_tick  │ server_ms    │ flags │ baseline_tick  │ entity_count │
│ u8   │ u32          │ u32          │ u8    │ u32            │ u16          │
└──────┴──────────────┴──────────────┴───────┴────────────────┴──────────────┘
Moving player, position-only record = 49 bits
┌──────┬───────────┬──────┬──────────┬──────────┐
│ kind │ offset    │ mask │ qx       │ qy       │
│ 2 b  │ 10 b      │ 5 b  │ 16 b     │ 16 b     │
└──────┴───────────┴──────┴──────────┴──────────┘
```

![F3. A delta Snapshot starts with a 16-byte header. Position-only records use 49 bits for players, 54 for projectiles, and 53 for monsters.](html/assets/F3-snapshot-layout-series.png)

*F3. Byte widths are proportional within the header. The entity rows share one bit scale. The encoder pads the final byte of the whole Snapshot.*

The 2-bit kind plus an offset replaces a `u16 id + u8 type`. The 5-bit mask says which fields
follow (POSITION, ANIMATION, FLAGS, REMOVED, FULL). A moving player costs **49 bits** a Tick, a
projectile **54**, a monster **53**; a full Baseline player record is 63. "Delta" here means
omitting unchanged fields; every field sent is absolute. Every 100 Ticks the client gets a Baseline
on reliable ch1, and since the correctness fixes, dependent deltas wait for its exact
acknowledgement.

**AoI** is 1,000 units to enter and 1,100 to leave. That hysteresis keeps entities near the
edge from flickering in and out. The encoded delta Snapshot stays below 1,200 bytes, including
header and removal records. The scheduler fills the peer's allowance greedily by priority:
importance (player 10, projectile 8, monster 4), plus Ticks since the entity was last sent, less
a distance penalty, plus a bonus for changes. The Arena is only 2,000 × 2,000 units. In the local pre-fix 50-bot tally, a bot saw on average **about 42% of the
entities** in the Instance. If that fraction holds as N grows, the model stays on the N² branch.
The tally alone gives one point on that curve. [Wire-format research][wire-tally].

### Where the bytes go

This local tally used 50 default bots on pre-fix commit `62fbfc3`. It counts downstream
application payload. The reported shares describe that build and workload. Packet field widths
still apply. Per-message byte shares for the October fixed build and the certified build remain
**[MEASURE]**. [Wire-format research][wire-tally].

| Per bot per second, downstream payload | B/s | Share |
|---|---:|---:|
| Delta Snapshots (avg 384 B) | 11,410 | 83.4% |
| · projectile records | 7,466 | **54.5%** |
| · player records | 3,399 | 24.8% |
| ActionConfirm (16 B per Tick) | 475 | 3.5% |
| Game events (132 per second) | 1,627 | 11.9% |
| · `PROJECTILE_FIRED`, every shot in the Instance | 1,125 | 8.2% |
| Total | **13,687** | |

[Appendix B.8](omega-load-testing.appendices.md#b8-historical-payload-tally) shows the historical tally as a stacked bar (F4).

Check: 16 B + (16.7 player records × 54.7 b + 37.1 projectile records × 54.2 b + 0.27 monster
records × 53 b) / 8 ≈ **383 B**, against 384.1 B measured.

1. **Moving projectiles dominate this tally.** At 400 u/s a projectile moves about 13.3 u per
   Tick, above the 0.05 u change threshold. A 54-bit position-only record at 30 Hz costs
   **202.5 B/s per viewer** if sent every Tick. The historical build sent both the reliable
   `PROJECTILE_FIRED` Game event and position records as the bullet moved.
2. **Every peer paid for every shot in this build.** The broadcast fire event added an O(N)
   per-recipient term even when the AoI culled position records. Before certification, Change A
   limited fire-event recipients to the shooter's AoI and put player fire on unreliable ch0.
   Monster fire stayed reliable and can replay owner information when a peer first sees the
   projectile. Position records still replicate through Snapshots.
   [Certified revision wire contract][wire-certified].
3. **About 1 kB/s per player is fixed** in the fitted model: the Snapshot header, the 16-byte
   ActionConfirm, the player's own record, and a 1 Hz metrics packet.

For that pre-fix tally the model adds about **16%** to downstream payload for ENet and IP overhead.
A reliable 12-byte `PROJECTILE_FIRED` carries a 6-byte ENet command header and needs an 8-byte ACK
from the client. [Wire-format research][wire-tally].

**D8, the pre-fix cost model [D].** Fitting coefficients to that run:

```
R(N) ≈ 1.3 kB/s + 0.42·(N−1)·157 + 0.42·N·1.7·209 + 30·N  ≈  1.3 kB/s + ~245 B/s · N    per recipient
E(N) = N · R(N)   → quadratic before the Snapshot budget binds
```

The 0.42 is the visible fraction, 157 B/s a visible player, 1.7 the average number of live
projectiles per player, 209 B/s a visible projectile, and 30 B/s the fitted global event cost
each player adds for every recipient. Holding those inputs fixed, modeled Snapshot demand reaches
the 1,200 B budget around **165 players**:
(1200 − 16) / ((0.42 × 157 + 0.42 × 1.7 × 209) / 30). A scheduler then has to defer records.
The historical global event term would continue growing. Change A changes that term, so this
model supplies no certified-build byte forecast.

---

## 4. How we load-tested it

### We found the wall, then found our test was part of it

The October matrix paired two CAX11 hosts in the same zone, one for the Arena Instance and one for
`omega-load-test`. The bots link the same `protocol` and `sim_core` crates as the game, encode
inputs, and predict movement. Strategy bots pick targets, orbit, aim, dodge, sprint, and dash.
The Arena used unsigned dev tickets, disabled the Go API and persistence, and restricted UDP to
the bot host. October cells targeted 30 Hz input and used a 100 ms join stagger, 60 seconds of
warmup, and one 300-second measurement window. The matrix checked achieved population, Tick
cadence, UDP errors, input cadence offered and on the wire (at least 29.7 Hz per bot), delivery,
and received AoI. [Original campaign][october-campaign] · [October audit][audit].

**First, prove the generator can offer the load.** The original Strategy 150 bot host used about
98% of a core and offered about 18 inputs per second instead of 30. A cheaper target search
restored offered cadence to 29.993–30.000 Hz in the matched diagnostic. On a reproduced Strategy
200 ramp, all 172,927 game-host receive-buffer errors matched the game socket's drop counter.
The generator also recorded drops. An instrumented control saw read gaps grow from about 26 ms
to 443 ms and reliable retry bytes grow about 100× across equal nine-second windows. A 2 MiB
receive-buffer request, 4 MiB effective on Linux, absorbed enough of the burst to reach 200 in
another diagnostic before that run collapsed with 159,266 game socket drops. The captures
show where drops landed. The initiating stall remained unresolved. [UDP diagnosis][udp-diagnosis].

**Then, prove what the checker measures.** The correctness campaign fixed Snapshot budget
accounting, exact Baseline ACK gating, old delta handling, capped Baselines, and AoI-scoped
recovery. We also fixed a bot AoI check that used an observer position from a different instant
and a Tick-rate estimator that counted part of the join phase. The campaign spent 23 attempts
and launched 20 workloads to obtain 10 clean cells out of 12 planned. Strategy 150 passed its
matrix gates. The fixed-build Strategy 200 overload run lost packets on both hosts and aborted
before measurement, so it couldn't isolate a server limit. [Correctness fixes][pr44] · [October audit][audit].

**Finally, put the latency gate on a path that can pass it.** The next harness held 200 for
1,800 consecutive Ticks with a Mac mini driving the bots. It passed four of six gates: 5,656
socket drops and 221 ms ENet RTT p95 failed the other two. The idle Mac-to-Europe path was
already about 208 ms, above the 150 ms RTT gate. We kept that gate and used a Frankfurt generator
for certification. Its three-bot smoke connected all three and recorded 7 ms ENet RTT p95.
The certification used the serial Arena Tick on the CAX11 and a separate four-worker Linux
swarm. It kept generator validity separate from the six server/run gates.
[Mac mini rung][mac-rung] · [Certification report][certification].

> **Sidebar: a number that lied.** `[AUTHOR: keep or cut]`
> An early report said the server ran at **32.9 Hz**. It runs a fixed 30 Hz accumulator; the
> estimator divided a Tick span that included the spawn phase by a fixed 120 s run:
> 30 × 131.6 / 120 = 32.9. The fixed estimator pairs each Snapshot Tick span with its server-clock
> span, and on the clean Strategy 150 cell reports **29.99998120034632 Hz**, which *fails* the
> unchanged `>= 30` criterion because of the 1 ms clock resolution, while the Tick log shows exactly
> 9,000 Ticks in 300 s. We kept both and didn't round the failure into a pass. The original
> 32.9 Hz report is now recovered ([recovery record](../netcode/perf-notes/load-test-reports/2026-06-recovered/SUMMARY.md)); 131.6 s is an explanatory
> reconstruction, not a recovered timing trace. Raw Tick-span endpoints are absent.

---

## 5. Results

### Certified at 200 under the six gates

The certified build is `020393345ce32a05e62b218e1e06550628aacfda`, with Change A and the
Snapshot pipeline changes from the Tick-work climb. One Falkenstein CAX11 ran the 30 Hz Arena.
A four-vCPU DigitalOcean Droplet in Frankfurt generated the Strategy workload. The harness
requested **2 MiB** for the game socket's UDP receive buffer. Linux reported **4 MiB effective**.
This was a test setting. The production Instance configs omit it.
[Certification setup][certification] · [Production Arena config][arena-config] · [Production Sanctuary config][sanctuary-config].

Each run had to hold **full authenticated population**, record **zero bot errors**, keep
**fewer than 1% of selected Ticks over 33.3 ms**, record **zero server receive-buffer errors**
over the run, keep **ENet RTT p95 below 150 ms**, and keep **ENet-reported loss below 2%**. Short
runs score Tick work on the first 1,800 consecutive Ticks at full population. The five-minute
confirmations also require at least 300 seconds and 9,000 consecutive Ticks at full population,
with fewer than 1% overruns across that interval. Generator validity required
each worker to stay below 85% of one vCPU in sampled intervals and zero increase in generator
Linux UDP error counters. The generator passed in all 13 runs and peaked at 35.93% of one vCPU.
[Certification scoring and per-run evidence][certification].

| Population | Window | Runs passing all six gates | Tick work evidence |
|---:|---|---:|---|
| 200 | Short | **5/5** | Median run p95 16.87 ms, range 16.43–18.17 ms |
| 200 | Five-minute confirmation | **3/3** | Overrun rates 0.087%, 0.022%, and 0.022% across the full-population intervals |
| 225 | Short | **4/5** | Median run p95 22.15 ms, range 20.48–25.32 ms |

![F6. At a fixed 225 players, median run Tick work p95 fell from 35.89 to 23.53 ms in the Mac mini climb. In the separate Frankfurt runs, 200 players passed five of five short runs and three of three five-minute confirmations. At 225, four of five passed.](html/assets/F6-certification.png)

*F6. The Mac mini panel compares run medians across separate sessions at 225 players. The Frankfurt panel shows which runs passed all six gates. The marked run missed the Tick overrun and receive-drop gates. [Hill-climb report][hill-climb] · [Certification report][certification].*

ENet RTT p95 was 14 ms in every short 200-player run and 15–77 ms across the 225-player runs.
Server `SndbufErrors` ranged from 3,284 to 105,163 across the scored runs. That send-side
pressure is outside the receive-drop gate, which kept its original definition.
[Certification report][certification].

### How Tick work fell at a fixed 225

Before Frankfurt, the Mac mini climb compared a frozen baseline against tuning changes at the
same requested and achieved 225 players within the selected windows. The median of per-run Tick
work p95 dropped from **35.89 ms to 23.53 ms (−34.4%)**. The baseline pools 15 runs and the final
build has five, across separate sessions. The two matched five-versus-five comparisons are in
the [certification evidence appendix](omega-load-testing.appendices.md#c1-tick-work-climb-and-certification).
The final five Mac mini runs passed all gates except absolute RTT. They showed about **68% of
one core** on the tuned build, with about **219 ms RTT p95** on the long route. The 22.15 ms
Frankfurt median at 225 comes from a different build and generator path.
[Hill-climb report][hill-climb] · [Certification report][certification].

### Recovered June history

The original reports have now been recovered from this computer. The remote runs used bots
on the author's computer against the then-current DigitalOcean server in Singapore; fourteen
other reports target localhost. The [recovery record](../netcode/perf-notes/load-test-reports/2026-06-recovered/SUMMARY.md) inventories all nineteen files,
preserves their hashes and reconciles the original summaries.

| Remote report (19 June) | Requested / connected bots | Server players | Recorded duration | Last reported Tick avg / max | RTT avg / p95 |
|---|---|---|---|---|---|
| 17:06:20 baseline | 50 / 50 | 51 | 120 s | 3.00 / 4.11 ms | 44.1 / 47 ms |
| 17:24:02 stress attempt | 200 / 99 | 100 | 300 s | 11.70 / 17.41 ms | 46.8 / 49 ms |

These are historical observations, not clean capacity results or a controlled comparison with
CAX11. The Tick numbers are the latest rolling server metrics, not full-run averages/maxima.
The stress report records 101 reason-2 disconnects; the old note attributes them to the
100-player admission cap. Its “50.5% crash rate” counted rejected/disconnected bots, not observed
server crashes. Neither report pins the binaries, configuration or generator utilization.
The recovered note's extrapolated player ceilings remain unsupported; we do not import them
into the capacity figures or use cumulative server counters as measured run egress.

### October campaigns, before the climb

The **original build** (game `b1266c1`, 14 Oct 2026) used 512 KiB effective game socket buffers.
The **October fixed build** (game SHA-256 `de92e120…`, 22–24 Oct 2026) used 4 MiB effective game
buffers. The clean cells below use the October campaign binary. The later climb and certification
have their own builds and scoring. [October audit][audit].

**Fixed build, clean cells**, one 300-second observation each, all at 30.0 Ticks per second
([accepted audit][audit]):

| Workload | 50, Tick-work p99 | 100 | 150 |
|---|---:|---:|---:|
| Idle | — | 8.02 ms | not clean |
| Movement | 5.56 ms | 9.54 ms | 13.61 ms |
| Combat | 6.74 ms | 14.61 ms | — |
| Clustered | 7.19 ms | — | — |
| Strategy | 6.88 ms | 14.15 ms | **26.25 ms** |

**Strategy 150**: all 150 authenticated for 300 seconds, 9,000 Ticks, p99 **26.25 ms** of 33.33,
ten Ticks over budget, every peer passing wire cadence (29.81–29.99 Hz), delivery and received AoI
across 203,603,817 matched positions, and zero measured correctness or UDP errors. The legacy
bandwidth and exact estimated Tick-rate criteria still failed. The living population ranged from
102 to 143, and the median monster count was zero. This was one clean matrix observation.
[Strategy 150 cell report][clean-strategy].

**[D] The tail grows faster than N, sometimes.** Strategy p99 grew × 2.06 from 50 to 100 players and
× 1.86 from 100 to 150. Fitting p99 ∝ N^a to each step gives a ≈ 1.04, then a ≈ 1.53; Movement gives
0.78, then 0.88. Single observations of a tail percentile are a hint, not a cost curve.

**The original ladder** for comparison: Movement passed 50/100/150; Combat passed 50/100 and
Combat 150 failed (a ~99% CPU episode for about 11 seconds, then 135 bots disconnected); Clustered
passed 50 and failed at 75 with kernel UDP errors; Strategy passed 50/100, while 125 and 150 failed
offered-load validation because of the generator, so they say nothing about the server. Original
Strategy 100 ran 30.000 Ticks per second, 29.981 Hz wire input, Tick-work p99 15.96 ms, game CPU
mean 39.7% of one core.

**D9, the N² in our bytes [D]**, original build:

| Strategy | Outbound IP B/s | Per player-second |
|---:|---:|---:|
| 50 | 1,093,347.36 | 21,866.95 |
| 100 | 3,670,419.81 | 36,704.20 |

Doubling N grew per-player bytes **× 1.68** and total egress **× 3.36**, against × 2 and × 4 for pure
N − 1 visibility; fixed per-player costs are the likely reason it's less [D, not isolated].

Both rows are from the original build. The capture counts outbound recovery traffic and comes
from before the 16 B Snapshot budget accounting fix. [Original campaign][october-campaign].

**Pre-fix model against original-build measurement [D].** The cost model predicts about 26 KB/s of payload per client at
N = 100, or about 30.2 KB/s with wire overhead, against 36.7 KB/s measured: 22% higher. Candidate
reasons, none isolated: the model was fitted to default bots, not Strategy bots that dodge, sprint
and use abilities; the original build sent extra FULL recovery records; outbound IP bytes include
reliable retries and Baselines. The order of magnitude holds; the gap is **unexplained**.

**Overload, original build**:

| Requested | Players at first receive errors | Game CPU then | Ramp peak |
|---:|---:|---:|---:|
| 200 | 131–139 | 56.8% | 191 |
| 250 | 157–164 | 69.0% | 185 |
| 500 | 156–162 | 76.2% | 176 |
| 750 | 132–140 | 58.1% | 180 |
| 999 | 150–157 | 64.1% | 190 |

CPU here is a one-second average, so a shorter stall or burst can overflow a queue while that
second still averages under 100%. The first interval with game CPU ≥ 95% came later, at 176–191
players.

The [original campaign CPU report](../netcode/perf-notes/load-test-reports/2026-10-14-one-pass/CPU.md)
includes the CPU-versus-requested-population plot (F5).

**October fixed-build Strategy 200** reached 200, fell to about 80 and was collector-invalid, with
135,913 game-host and 299 bot-host receive errors before the measurement window. With both hosts
losing packets, it can't isolate a server ceiling. And **Idle 150** didn't pass: every bot offered the right input rate, but 113 of
150 fell below the 29.7 Hz gate on the wire, while Strategy 150 passed. Cause **unknown**; both
follow-ups stopped at their local gates ([Idle150][issue45], [overload][issue46]).

**Yardstick [D, inference].** Riot's Valorant figures work out to 3,840 player-Ticks per core-second.
Original Strategy 100 ran 3,000 player-Ticks per second at 39.7% of a core, a naive 7,560 per
core-second; fixed Strategy 150 ran 4,500 per second on one serial loop. Same order of magnitude,
from a 2D sim with no animation or 3D traces. The comparison is loose: Riot's figure is a
provisioning target across a whole host, ours is one process's average or one thread's wall clock.

### Transfer and cost from the October fixed build

Stage 4 matched outbound game-host IP bytes and authenticated player-seconds across **299
complete common wire seconds** inside each 300-second Tick window. Strategy at 50, 100, and
150 players measured **21,986**, **36,132**, and **46,236 B/player-s**, respectively. The legacy
39.66 kB/s figure for Strategy 150 sums both directions and uses a different measurement. See
the [ten-cell table and arithmetic](omega-load-testing.appendices.md#a1-october-fixed-build-transfer-and-cost).

At 150 continuous Strategy players, the observed rate projects to **18.58 TB** for a 31-day
month, about **92.9%** of the modeled 20 TB allowance. Stage 4's retained price assumptions
put one CAX11 at **$7.59/month or $91.08/year** before tax and the two-host test pair at
**$15.18/month or $182.16/year**. These are conditional projections from same-zone IP volume.
The provider's billed byte layer and external settlement at those populations remain
**[MEASURE]**. The certified build's transfer rate, a validated 1,000-CCU forecast, controlled
impairment comparisons, and Snapshot15/AoI600 savings also remain **[MEASURE]**.
[Stage 4 evidence][stage4].

---

## 6. Which wall did we hit?

**Tail Tick time and the receive queue.** The original ramps first showed drops while the
one-second CPU samples were below one core. Frankfurt reproduced the combination of a long
stall and receive drops on a short network path. In the failed 225-player run, **37/1,800 Ticks
(2.06%)** exceeded the Tick budget, the server logged **14,800** receive-buffer errors, and the
per-socket drop count grew by the same amount. Three `service_and_route` calls ran over 100 ms
and the longest interval between socket reads was 406.11 ms. All 225 stayed connected and the
generator had clean UDP counters. The capture identifies a pause on the game-host side and
leaves its cause open across the server process, guest scheduling, and host network.
[Certification stall evidence][certification].

At 30 Hz, the serial loop must service ENet, simulate, encode, and flush within a budget of
about 33.3 ms per Tick. A long pause lets incoming datagrams accumulate until the socket is
serviced again. Larger buffers buy room for bursts. Faster Snapshot work buys time inside the
Tick. The climb demonstrated both levers under its own conditions. The certification checked
whether all six gates could hold together on the short route.
[Server design][server-design] · [Hill-climb report][hill-climb] · [Certification report][certification].

The 200 result applies to this Instance, build, Strategy workload, bot topology, buffer setting,
and test duration. The five runs at 225 show a marginal rung. Long-run stability and the
500–1,000-player goal remain unmeasured. The egress arithmetic in Part 1 gives ways to reason
about those loads, and a capacity claim would require a new test at the attempted population.

---

## 7. Conclusion

One single-threaded server core held **200 realtime players at 30 Hz** under the six gates in
this Arena test, including three five-minute confirmations. The failed 225-player run shows
why average CPU alone can miss the limit: the relevant failure arrived in bursts of Tick
overruns and receive drops.

The lesson is to verify the load along the whole path. The October generator initially couldn't
offer enough inputs, a later overload lost packets on both hosts, and the Mac mini's idle path already
exceeded the RTT gate. The capacity number only became defensible once the generator, wire
measurements, and scoring agreed about what the run actually did.

## Appendices

Shared: [`omega-load-testing.appendices.md`](omega-load-testing.appendices.md) (A formula sheet,
B bit layouts, C reproduce, D sources).

[strategy-ext]: ../netcode/perf-notes/load-test-reports/2026-10-14-one-pass/STRATEGY-EXTENSION.md
[audit]: https://github.com/Operatorr/godot-networking-poc/issues/31#issuecomment-6382173465
[pr44]: https://github.com/Operatorr/godot-networking-poc/pull/44
[issue45]: https://github.com/Operatorr/godot-networking-poc/issues/45
[issue46]: https://github.com/Operatorr/godot-networking-poc/issues/46
[october-campaign]: ../netcode/perf-notes/load-test-reports/2026-10-14-one-pass/README.md
[udp-diagnosis]: ../netcode/perf-notes/load-test-reports/2026-10-21-udp-diagnosis/CONCLUSION.md
[clean-strategy]: https://github.com/Operatorr/godot-networking-poc/blob/fcf4f62c3d625a24caf8c462e186c8887fa98ce9/docs/netcode/perf-notes/load-test-reports/2026-10-22-clean-runs/clean-strategy150-r2-20261022.md
[mac-rung]: https://github.com/Operatorr/godot-networking-poc/issues/53#issuecomment-6570416251
[hill-climb]: https://github.com/Operatorr/godot-networking-poc/blob/5d7e0c167a12c671e8367df8deadc376542abc7e/docs/netcode/perf-notes/hill-climb/cax11-tick-climb-20261103.md
[certification]: https://github.com/Operatorr/godot-networking-poc/blob/4aa1fd06a1f50716b6e0f5912c0f4d4549f3ef57/docs/netcode/perf-notes/hill-climb/cax11-europe-certification-20261202.md
[stage4]: https://github.com/Operatorr/godot-networking-poc/blob/89e2efeb7ace91aadf36b34b8e0ecc36a6758629/docs/netcode/perf-notes/load-test-reports/2026-11-04-stage4-evidence/COVERAGE.md
[wire-tally]: ../research/omega-wire-format-and-cost.md
[wire-certified]: https://github.com/Operatorr/godot-networking-poc/blob/020393345ce32a05e62b218e1e06550628aacfda/docs/server/contract.md#channels
[server-design]: https://github.com/Operatorr/godot-networking-poc/blob/020393345ce32a05e62b218e1e06550628aacfda/docs/server/design.md
[arena-config]: https://github.com/Operatorr/godot-networking-poc/blob/020393345ce32a05e62b218e1e06550628aacfda/deployment/server_config.arena.json
[sanctuary-config]: https://github.com/Operatorr/godot-networking-poc/blob/020393345ce32a05e62b218e1e06550628aacfda/deployment/server_config.sanctuary.json
