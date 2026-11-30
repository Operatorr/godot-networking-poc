# DigitalOcean test session `do-cap-c-sgp-amd-1v1g-r2-20261129`

**Candidate 100 is unconfirmed and variable: a valid confirmation failed. The bracket and every result are kept, with no replacement trial.**

DigitalOcean evidence only. It is not a CAX11 result, satisfies no part of the historical CAX11 gate and shows nothing about ARM versus x86.

Condition `do-sgp-premium-amd-1vcpu-1g-public-7e8d2ac563c3-do-cap-c-sgp-amd-1v1g-r2-20261129`. Game `s-1vcpu-1gb-amd` (1 vCPU, 1024 MiB) and bot `s-4vcpu-8gb-amd` (4 vCPU, 8192 MiB) in `sgp1`, over `public-ipv4`.
Source `7e8d2ac563c307f15cfe93c3797f7a5497c5132e`, controller `2cd76d5a8282e44340569f090675eeef875ae4b5`, adapter `2cd76d5a8282e44340569f090675eeef875ae4b5`.

| Result | Status |
| --- | --- |
| Measurement | `unconfirmed_variable` |
| Evidence | `complete` (552 files, 56910463 bytes) |
| Cleanup | `clean` |

Every owned resource was verified absent through authenticated provider reads.

**Correction.** This generation re-renders `gen-0002` from the same retained evidence and the same `SHA256SUMS` (sha256 `d4185ea7556d2b07bc8a172b5e4f7c89e0ff42eec1b0540df1d35895d44eaa47`) to add each run's achieved population. Nothing was measured again. The `gen-0002` text stays published unchanged (`summary.md` sha256 `3c4bb2db1e2acae46554461caf41f56c7cd71856aed6bba06df490dd50e8c808`, `summary.json` sha256 `f22428defd1643b3ee77efbbb89a31e3f0f226d16a8aaaf130d71ecf1390eea2`).

Achieved is how many players the window proof shows authenticated in every Tick of the scored window. It is unknown wherever the proof is not complete or the run's evidence is not verified. Target is what the trial requested, and offered load is the scorer's verdict on whether the bots sent what they were scheduled to send.

| # | Phase | Target | Achieved | Rep | Hold (s) | Outcome | Offered load | Verified | Tick p95 (ns) | RTT p95 (ms) | Loss est. per-second mean peak | Loss est. peer peak (bot) | Game CPU %core | Game tx B/s/player |
| ---: | --- | ---: | ---: | ---: | ---: | --- | --- | --- | ---: | ---: | ---: | --- | ---: | ---: |
| 1 | coarse | 25 | 25 | 1 | 60 | PASS | valid | yes | 855811 | 3.0 | 0.0 | 0.0 (bot 25) | 5.381 | 13627.003587 |
| 2 | coarse | 50 | 50 | 1 | 60 | PASS | valid | yes | 2478485 | 3.0 | 1.52587890625e-05 | 0.0003814697265625 (bot 31) | 8.877 | 21873.308113 |
| 3 | coarse | 75 | 75 | 1 | 60 | PASS | valid | yes | 4368775 | 5.0 | 7.527669270833334e-05 | 0.0003814697265625 (bot 48) | 12.683 | 26400.752298 |
| 4 | coarse | 100 | 100 | 1 | 60 | PASS | valid | yes | 6779978 | 3.0 | 9.9334716796875e-05 | 0.000579833984375 (bot 100) | 17.5 | 31224.154205 |
| 5 | coarse | 125 | 125 | 1 | 60 | FAIL | valid | yes | 10961278 | 6.0 | 0.000360107421875 | 0.0010528564453125 (bot 105) | 26.175 | 35907.276652 |
| 6 | refine | 105 | 105 | 1 | 60 | FAIL | valid | yes | 7784861 | 3.0 | 0.00018223353794642857 | 0.0010986328125 (bot 17) | 18.635 | 32951.797814 |
| 7 | confirm | 100 | 100 | 1 | 300 | PASS | valid | yes | 7077202 | 5.0 | 0.00019775390625 | 0.0008697509765625 (bot 73) | 18.396 | 32523.31386 |
| 8 | confirm | 100 | 100 | 2 | 300 | PASS | valid | yes | 8068099 | 7.0 | 0.00023101806640625 | 0.0008087158203125 (bot 28) | 19.508 | 32787.028204 |
| 9 | confirm | 100 | 100 | 3 | 300 | FAIL | valid | yes | 7644579 | 5.0 | 0.00024169921875 | 0.000762939453125 (bot 80) | 19.036 | 33147.938576 |

**Gates.** Fewer than 1% of Ticks above 33300000 ns, pooled RTT p95 strictly below 150 ms, ENet loss estimate per-second mean strictly below 2/100, and zero game socket drops, unexpected disconnects and bot errors.

**Cost.** Nominal game tier $7.0/month, unknown confirmed players per monthly game-host dollar. Both-host session estimate, not an invoice: 0.115446 USD over 2793.559 s. Admission reserved 2.77875 USD. Management host $4.0/month, disclosed separately and in none of these. No provider invoice is on record. Nothing in this report is an invoice.

**Raw evidence.** Raw evidence is never published. The author keeps it privately on one laptop disk (a single copy, by accepted risk) indefinitely, and it is available on request, verifiable against this SHA256 inventory. If that disk is lost, these hashes point at evidence that no longer exists. Inventory: `SHA256SUMS` (sha256 `d4185ea7556d2b07bc8a172b5e4f7c89e0ff42eec1b0540df1d35895d44eaa47`, 552 files, 56910463 bytes).

CPU, memory, gaps, bandwidth and cost are diagnostics and add no gate. ENet loss is a smoothed estimate, not a measured fraction of datagrams dropped.
