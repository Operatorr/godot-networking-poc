# DigitalOcean test session `do-cap-c-sgp-amd-2v2g-r2-20261129`

**No capacity established: the batch stopped (stopped_inconclusive_evidence). The highest one-minute pass was 125, with 150 failing above it; it stays an exploratory observation.**

DigitalOcean evidence only. It is not a CAX11 result, satisfies no part of the historical CAX11 gate and shows nothing about ARM versus x86.

Condition `do-sgp-premium-amd-2vcpu-2g-public-7e8d2ac563c3-do-cap-c-sgp-amd-2v2g-r2-20261129`. Game `s-2vcpu-2gb-amd` (2 vCPU, 2048 MiB) and bot `s-4vcpu-8gb-amd` (4 vCPU, 8192 MiB) in `sgp1`, over `public-ipv4`.
Source `7e8d2ac563c307f15cfe93c3797f7a5497c5132e`, controller `2cd76d5a8282e44340569f090675eeef875ae4b5`, adapter `2cd76d5a8282e44340569f090675eeef875ae4b5`.

| Result | Status |
| --- | --- |
| Measurement | `stopped_inconclusive_evidence` |
| Evidence | `complete` (436 files, 23284234 bytes) |
| Cleanup | `clean` |

Every owned resource was verified absent through authenticated provider reads.

**Correction.** This generation re-renders `gen-0002` from the same retained evidence and the same `SHA256SUMS` (sha256 `c42b340bf954ffdd0854bf1a038f400a658eacf486e49a49f95a995d59490889`) to add each run's achieved population. Nothing was measured again. The `gen-0002` text stays published unchanged (`summary.md` sha256 `76b27d607200e90398a0c1d2f98b0d6806a3814f27c8d4e62e14945f1a5d009b`, `summary.json` sha256 `b810f9ba378142648df7f014f8e185d62db3676372c9754080ef7182631f8ec4`).

Achieved is how many players the window proof shows authenticated in every Tick of the scored window. It is unknown wherever the proof is not complete or the run's evidence is not verified. Target is what the trial requested, and offered load is the scorer's verdict on whether the bots sent what they were scheduled to send.

| # | Phase | Target | Achieved | Rep | Hold (s) | Outcome | Offered load | Verified | Tick p95 (ns) | RTT p95 (ms) | Loss est. per-second mean peak | Loss est. peer peak (bot) | Game CPU %core | Game tx B/s/player |
| ---: | --- | ---: | ---: | ---: | ---: | --- | --- | --- | ---: | ---: | ---: | --- | ---: | ---: |
| 1 | coarse | 25 | 25 | 1 | 60 | PASS | valid | yes | 927480 | 3.0 | 0.0 | 0.0 (bot 25) | 6.19 | 14570.324589 |
| 2 | coarse | 50 | 50 | 1 | 60 | PASS | valid | yes | 2214883 | 3.0 | 7.62939453125e-06 | 0.0003814697265625 (bot 9) | 9.556 | 21210.14891 |
| 3 | coarse | 75 | 75 | 1 | 60 | PASS | valid | yes | 3872749 | 3.0 | 0.000101318359375 | 0.0003814697265625 (bot 69) | 13.683 | 27197.810823 |
| 4 | coarse | 100 | 100 | 1 | 60 | PASS | valid | yes | 5772480 | 3.0 | 0.000223236083984375 | 0.0007171630859375 (bot 30) | 18.381 | 31243.637403 |
| 5 | coarse | 125 | 125 | 1 | 60 | PASS | valid | yes | 7703520 | 4.0 | 0.0002332763671875 | 0.001007080078125 (bot 55) | 23.683 | 35795.412645 |
| 6 | coarse | 150 | 150 | 1 | 60 | FAIL | valid | yes | 10302781 | 4.0 | 0.0003203328450520833 | 0.0010986328125 (bot 77) | 29.413 | 38663.100205 |
| 7 | refine | 130 | 130 | 1 | 60 | INCONCLUSIVE | valid | yes | 9088309 | 6.0 | 0.00020963228665865383 | 0.000762939453125 (bot 119) | 25.619 | 36137.881753 |

**Gates.** Fewer than 1% of Ticks above 33300000 ns, pooled RTT p95 strictly below 150 ms, ENet loss estimate per-second mean strictly below 2/100, and zero game socket drops, unexpected disconnects and bot errors.

**Cost.** Nominal game tier $21.0/month, unknown confirmed players per monthly game-host dollar. Both-host session estimate, not an invoice: 0.068833 USD over 1654.091 s. Admission reserved 2.8829 USD. Management host $4.0/month, disclosed separately and in none of these. No provider invoice is on record. Nothing in this report is an invoice.

**Raw evidence.** Raw evidence is never published. The author keeps it privately on one laptop disk (a single copy, by accepted risk) indefinitely, and it is available on request, verifiable against this SHA256 inventory. If that disk is lost, these hashes point at evidence that no longer exists. Inventory: `SHA256SUMS` (sha256 `c42b340bf954ffdd0854bf1a038f400a658eacf486e49a49f95a995d59490889`, 436 files, 23284234 bytes).

CPU, memory, gaps, bandwidth and cost are diagnostics and add no gate. ENet loss is a smoothed estimate, not a measured fraction of datagrams dropped.
