# DigitalOcean cold-bootstrap calibration

**Calibration completed.** Gate A authorized one Singapore pair and only the built-in two-bot, five-second ENet readiness probe. This report contains no capacity measurement.

- Game host `s-1vcpu-1gb-amd`, 1 vCPU, 1 GiB RAM.
- Bot and build host `s-4vcpu-8gb-amd`, 4 vCPU, 8 GiB RAM.
- Official Ubuntu 24.04 x64 image `255376831`, Singapore, public IPv4 game route.
- Benchmark source `6906206e5433864a2d1b7755e8c1182e16a804c8`, controller `57a1e0a65f1ab7cb616b9240ac53f9b32df54633`, Rust 1.95.0, locked release build.
- Immutable session cap 90 minutes. Estimate at the full cap $0.200625 against the $0.25 admission ceiling. The management host is a separate $4/month expense.

| Observation | Elapsed |
| --- | --- |
| Arm to game create response | 12.72 s |
| Arm to bot create response | 16.53 s |
| Game create response to verified active record | 28.46 s |
| Bot create response to verified active record | 39.42 s |
| Bot SSH pin to source/build completion | 171.58 s |
| Build completion to verified release relay | 17.71 s |
| Release relay to readiness | 44.66 s |
| Arm to readiness | 353.25 s |
| Artifact collection and checks | 16.88 s |
| Arm to verified resource closure | 434.76 s |

Provisioning returned `ready`. Verified transfer bytes were 18908. Cleanup reported `verified_absent`. Independent authenticated reads verified 6 exact session resource records and reconciled the session tag and firewall name. Management resources were preserved. There were 0 recorded session incidents.

The result describes this one attempt. Any unmeasured phase retains its declared conservative budget until measured. The author retains the raw evidence privately and makes it available on request. The SHA256 inventory allows readers to verify received files.

## Recorded readiness and next-session estimates

The readiness probe connected 2/2 bots and reported 0 errors. The guest build log covered 138.00 s from birth to last modification. The source/build interval in the table also includes source fetch, toolchain handling and controller communication.

| Target | Observed binary SHA256 |
| --- | --- |
| Game server | `07ad6ba4aaabd4e623cca89d004d2839514bf129805bafe99afc61241c62cd2f` |
| Bot generator | `e0c22543f1e815bf265b93cb4aaf8f1d5d45ba5b97da73f27ad1db60197343d7` |

For a follow-on lifecycle smoke at this exact condition, the conservative planning values are 900 s for cold bootstrap, 180 s for access and readiness, and 240 s for the same small readiness-artifact collection. Each uses at least twice the observed interval plus a phase margin and retains a minimum allowance. These values come from one cold sample. The raw export volume was measured for readiness artifacts only. A larger telemetry export requires its own estimate.
