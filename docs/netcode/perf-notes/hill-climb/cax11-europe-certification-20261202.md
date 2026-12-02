# CAX11 certification with a European generator

[Certify the tuned CAX11 with a European bot server](https://github.com/Operatorr/godot-networking-poc/issues/82)

## Setup

- **Arena** — one Hetzner CAX11 in Falkenstein (fsn1), aarch64, Ubuntu 26.04.1 LTS. The
  benchmark used an isolated unsigned Arena, limited to the generator's IPv4. The
  base load-test config changed only `udp_receive_buffer_bytes` to 2,097,152. Linux
  reported an effective 4,194,304-byte receive buffer. The send buffer remained at
  524,288 effective bytes.
- **Generator** — one temporary DigitalOcean `s-4vcpu-8gb-amd` in Frankfurt (fra1),
  x86_64, Ubuntu 24.04 LTS. Four shared vCPUs, four configured swarm threads.
  This was a short public route between providers. Initial idle ICMP was 10/10 replies
  at 5.414/5.650/6.883 ms min/mean/max. The 20-second smoke connected 3/3 with
  zero bot errors and 7.0 ms ENet RTT p95.
- **Build** — both release binaries used Rust 1.95.0 and locked dependencies at
  merged `master` commit `020393345ce32a05e62b218e1e06550628aacfda`, including the
  Change A and the CAX11 Tick work PR. The rebuilt GDExtension passed the windowed
  Godot 4.7.2 ENet smoke against the same source revision locally. It authenticated,
  received five Snapshots and received an input confirmation.
- **SHA-256** — `omega-server` `3e5920e6902877b6b343bd7b900c7582162f7ab3e0dee354fb61705add9dff4d`;
  `omega-load-test` `b8e32a946d1f2b1dd2abad51629869557691183242a4c7c7409b1d339f3ffdd1`.
  Base config `631e90552c786a8ca34357b8db6825d4a9fdd3b323db2020f1797f5ff28e98f6`;
  run config `642b257dc4248a24286132facbca1c9994dfef69b7d380c9da38caff08819183`.

## Scoring

The `quick` scenario used 70 seconds after joining, seed 1 and 100 ms stagger.
Each short run used the first 1,800 consecutive Ticks at target population for
Tick work. The run passed with full population, zero bot errors, fewer than 1%
of selected Ticks over 33.3 ms, zero server `RcvbufErrors` across the run, ENet RTT
p95 below 150 ms and ENet loss below 2%. Per-socket receive drops and
`SndbufErrors` are reported alongside the [original gate](https://github.com/Operatorr/godot-networking-poc/issues/78#issuecomment-6576194917).
Generator validity requires every swarm worker below 85% of one vCPU in the
sampled intervals and zero increase in generator Linux UDP error counters.

The first smoke launch exited before connecting any bots because ANSI escapes
separated the buffer field and its value. After stripping them in preflight,
the smoke passed. A separate scoring correction restored the historical
receive-drop gate after the first two 200-player runs. Their provisional
summaries had included send-buffer errors. We retained the original raw captures,
rescored both through the unchanged historical analyzer and kept both budget
slots. Acquisition and workload settings stayed the same for all scored runs.

Raw evidence is retained locally in `loadtest-runs/cax11-europe/`, with the
preliminary freezes and summaries kept alongside the final ones. The controller
SHA-256 before the scoring correction was
`3b2398d9223987a3714320503b462800670f9aefe4e9e500df78f5f9a0190a31`.
The final frozen controller SHA-256 is
`09c6acd0009528a0d96120ec77e07c5ed3735008bb257d581732ca9e9170e779`.
The shared analyzer SHA-256 is
`047e20f45c3c9e6abb6ab8875e33dcf034597e6e1504bd7428c8b337782c0816`.

## Short runs

| Population | Full 1,800 Ticks | Zero bot errors | Tick overrun gate | Zero receive drops | RTT gate | Loss gate | All six |
|---|---:|---:|---:|---:|---:|---:|---:|
| 200 | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | **5/5** |
| 225 | 5/5 | 5/5 | 4/5 | 4/5 | 5/5 | 5/5 | **4/5** |

Median Tick work p95 was 16.87 ms (16.43–18.17) at 200 and 22.15 ms
(20.48–25.32) at 225. The previous 225-player climb measured 23.53 ms.
That comparison is descriptive because the build and generator path both
changed. ENet RTT p95 was 14 ms in every short 200-player run and 15–77 ms
across the 225-player runs.

## The 225-player stall

In run `225-3`, all 225 bots stayed connected. The Arena recorded
37/1,800 Ticks over 33.3 ms (2.06%) and 14,800 receive-buffer errors. The
per-socket drop counter also rose by 14,800. The drops accumulated across four
1 Hz samples. Three `service_and_route` calls took over 100 ms (max 107.03 ms)
and three fell in the 50–100 ms bucket in that same burst. The longest gap
between server socket reads was 406.11 ms. The narrow 65–79 ms count for the
run is bounded at 0–3 by the surviving histogram, which lacks those exact
bucket edges. The generator peaked at 33.95% on its busiest worker and its
UDP error counters stayed flat.

This reproduced a server-side stall signature on the short route. It warrants
profiling on the game host in the next climb. The capture cannot attribute the
pause to the server process, guest scheduling, or the host network. The
aggregated Tick p95 can obscure these bursts, so the overrun rate and receive
drops remain important.

## Five-minute confirmation at 200

All three runs passed all six gates and held 200 authenticated players for at
least 300 seconds. The swarm ran for 305 seconds to give the server evidence
a small margin around the 9,000-Tick target. The overrun rate below covers
each entire continuous full-population interval. The per-run Tick statistics
in the appendix still use the first 1,800 qualifying Ticks.

| Run | Full-population seconds | Consecutive Ticks | Ticks over 33.3 ms | All six gates |
|---|---:|---:|---:|---:|
| 200-confirm-1 | 305.00 | 9,151 | 0.087% | Pass |
| 200-confirm-2 | 304.97 | 9,150 | 0.022% | Pass |
| 200-confirm-3 | 305.00 | 9,151 | 0.022% | Pass |

The SSH control channel failed after the third confirmation's bot report was
written. The complete bot report and worker counters, plus the server capture
with its flushed final row count and whole-run UDP counters, were collected
and scored offline with the frozen analyzer. No workload was restarted.

## Resolution

- Checked **Rung 200 on CAX11** and **5-minute confirmation**. The 225-player
  result stays at 4/5. All 13 scheduled runs were scored, with zero reruns.
- The generator was valid throughout. Peak sampled worker CPU was 35.93% of
  one vCPU. The generator recorded zero UDP errors and no bot had a connect
  timeout. Server `SndbufErrors` ranged from 3,284 to 105,163 across the scored
  runs. This send-side pressure is a separate observation under the original
  receive-drop gate.
- The [300-player climb](https://github.com/Operatorr/godot-networking-poc/issues/83)
  can start as written once its own go and generator are in place. Establish
  its fresh baseline and include the game-host stall in profiling. The 225
  case is a candidate for the contrasting workload.
- Verified that the Arena stopped, its temporary game-host firewall rule was
  removed, and DigitalOcean no longer listed the Frankfurt Droplet. The
  current release binary remains staged on the CAX11.
- Rechecked all raw captures with the shared analyzer. The local capture
  checksum index SHA-256 is
  `d05f0ff2e98bde2a46a343facdd743e6ec3e0dd1b671d31c99c21483160b06ba`.

## Per-run evidence

The drop columns show server kernel receive-buffer errors, socket receive
drops, and kernel send-buffer errors respectively. The stall counts are for
`service_and_route` across the captured run. The 65–79 ms column gives bounds
where the 50–100 ms histogram bucket cannot identify the exact count.

| Run | Result | Full-pop. Ticks | Bot errors / connect timeouts | Tick p95 ms | Ticks >33.3 ms | Server UDP rcv / socket / snd drops | ENet RTT p95 ms | ENet loss | Peak worker | 65–79 ms stalls | >50–100 ms / >100 ms | Route max ms |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 200-1 | PASS | 2101 | 0 / 0 | 17.22 | 0.000% | 0 / 0 / 5015 | 14.0 | 0.02% | 28.0% | 0 | 0 / 0 | 7.62 |
| 200-2 | PASS | 2100 | 0 / 0 | 16.87 | 0.056% | 0 / 0 / 19774 | 14.0 | 0.02% | 31.9% | 0 | 0 / 0 | 7.91 |
| 200-3 | PASS | 2101 | 0 / 0 | 16.43 | 0.000% | 0 / 0 / 13918 | 14.0 | 0.01% | 27.0% | 0 | 0 / 0 | 8.27 |
| 200-4 | PASS | 2100 | 0 / 0 | 16.47 | 0.000% | 0 / 0 / 10348 | 14.0 | 0.01% | 27.0% | 0 | 0 / 0 | 5.58 |
| 200-5 | PASS | 2100 | 0 / 0 | 18.17 | 0.000% | 0 / 0 / 6433 | 14.0 | 0.01% | 28.0% | 0 | 0 / 0 | 9.35 |
| 225-1 | PASS | 2101 | 0 / 0 | 20.82 | 0.000% | 0 / 0 / 17187 | 16.0 | 0.02% | 32.0% | 0 | 0 / 0 | 15.05 |
| 225-2 | PASS | 2101 | 0 / 0 | 22.39 | 0.056% | 0 / 0 / 15298 | 17.0 | 0.04% | 30.9% | 0 | 0 / 0 | 15.05 |
| 225-3 | FAIL | 2101 | 0 / 0 | 25.32 | 2.056% | 14800 / 14800 / 21817 | 77.0 | 0.15% | 33.9% | 0–3 | 3 / 3 | 107.03 |
| 225-4 | PASS | 2100 | 0 / 0 | 20.48 | 0.056% | 0 / 0 / 9418 | 15.0 | 0.01% | 31.0% | 0 | 0 / 0 | 7.56 |
| 225-5 | PASS | 2100 | 0 / 0 | 22.15 | 0.056% | 0 / 0 / 3284 | 16.0 | 0.01% | 35.9% | 0 | 0 / 0 | 9.60 |
| 200-confirm-1 | PASS | 9151 | 0 / 0 | 19.34 | 0.111% | 0 / 0 / 21301 | 14.0 | 0.02% | 34.9% | 0 | 0 / 0 | 9.84 |
| 200-confirm-2 | PASS | 9150 | 0 / 0 | 15.69 | 0.000% | 0 / 0 / 84205 | 14.0 | 0.01% | 32.0% | 0 | 0 / 0 | 7.64 |
| 200-confirm-3 | PASS | 9151 | 0 / 0 | 15.41 | 0.000% | 0 / 0 / 105163 | 14.0 | 0.05% | 31.0% | 0 | 0 / 0 | 9.31 |
