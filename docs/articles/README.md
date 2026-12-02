# Article drafts: load testing Omega Realm & why realtime games cap at ~64–150 players

First drafts for [Write the full first draft of the article](https://github.com/Operatorr/godot-networking-poc/issues/33),
on the [Omega Realm roadmap](https://github.com/Operatorr/godot-networking-poc/issues/23).
Audience: gamedev engineers. The author rewrites by hand, so the drafts favour complete facts,
derivations and sources over polished prose.

## The three drafts

The first draft produced three versions for comparison. The author chose to rewrite
C1 and C2, ship Part 1 first, and assemble A from those rewrites. This branch refreshes
C2 and its shared evidence through the 200-player certification.
[Article shape and headline decision](https://github.com/Operatorr/godot-networking-poc/issues/51#issuecomment-7336321164).

| Draft | File | Shape | Body (prose / incl. tables & code) |
|---|---|---|---|
| **A** | [`omega-load-testing.A.md`](omega-load-testing.A.md) | One article, cold open on our wall: §0 cold open, §1 Omega, §2 industry + Battlefield, §3 math + Rust, §4 tab-target MMOs, §5 wire format, §6 method + fix-and-rerun loop, §7 results, §8 which wall `[PENDING]`, §9 conclusion | ~6.8k / ~8.9k words |
| **C1** | [`omega-load-testing.C1.md`](omega-load-testing.C1.md) | Part 1, "Why realtime games cap at ~64–150": new intro, A §2–§4 with cross-references adjusted, new conclusion handing off to Part 2 | ~3.5k / ~4.6k words |
| **C2** | [`omega-load-testing.C2.md`](omega-load-testing.C2.md) | Part 2, "One server core holds 200 realtime players at 30 Hz": wire format, test methodology, the October campaigns, the fixed-load climb, and the Frankfurt certification | see [reading manifest](html/manifest.json) |
| shared | [`omega-load-testing.appendices.md`](omega-load-testing.appendices.md) | A formula sheet and derived checks, B full bit layouts, C how to reproduce, D sources by section | outside budgets |

## Evidence rules the drafts follow

- **October classifications follow the accepted audit.** A retains the October results draft.
  C2 adds Stage 4, the Mac mini climb, and the Frankfurt certification. Its 200-player result
  applies to the tested 30 Hz Arena, workload, build, buffer setting, topology, and duration.
  [October audit](https://github.com/Operatorr/godot-networking-poc/issues/31#issuecomment-6382173465) · [Certification resolution](https://github.com/Operatorr/godot-networking-poc/issues/82#issuecomment-7335760337).
- **The October audit has two separate builds.**
  - *Original build*: game `b1266c1`, 14 Oct 2026 campaign, 512 KiB effective socket buffers. Source of
    the five failed Strategy ramps (191/185/176/180/190), the original ladder, Strategy 50/100 transfer.
  - *Fixed build*: game SHA-256 `de92e120…`, 22–24 Oct 2026 correctness campaign, 4 MiB effective game
    buffers. Source of the ten clean cells, including Strategy 150, and the Stage 4 transfer
    analysis. The later climb and certification have their own builds, conditions, and gates.
- Failed and invalid classifications stand: the ramps are **failed join ramps, not a capacity**;
  Idle150 is non-clean; fixed-build Strategy200 is collector-invalid; Strategy125/150 (original) are
  generator-invalid. Unknowns stay unknown.
- The wire-format byte breakdown comes from a local 50-bot tally on commit `62fbfc3`, before the
  correctness fixes. Layouts didn't change, so bit costs stand; byte shares are marked indicative.
- The "14.85 KB/s vs 5 KB/s" sidebar from the prototype outline is cut, as decided. The 32.9 Hz
  estimator story appears only as an optional "number that lied" sidebar, using the fixed
  estimator's behaviour, which the correctness work supports.
- Industry numbers carry the research notes' confidence tags: [P] primary, [S] first-party via press
  or mirror, [U] unverified (mostly cut), [O] observed third-party, [D] our arithmetic. Every [D] is
  reproduced in Appendix A.

## Markers

| Marker | Meaning | Where |
|---|---|---|
| `[MEASURE]` | In C2, open items include per-message byte shares, certified-build transfer, external billing reconciliation, a validated 1,000-CCU forecast, controlled impairment, and Snapshot15/AoI600 savings. Stage 4 supplies October fixed-build transfer and conditional costs in C2 and Appendix A.1. A retains its older markers until assembly. | A §5, §7; C2 §3, §5; Appendix A.1 |
| `[PENDING]` | Editorial markers carried over from the first drafts. C2 uses the decided headline about the scoped 200-player result and tail Tick time. | A title, §8, §9; C1 title |
| `[AUTHOR]` | A note or question for the rewrite (caveats to keep, sidebars to keep or cut) | all |
| `[FIGURE Fn — new]` | A figure still to render. F1 and F5 exist as campaign PNGs and are embedded | see below |

## Figures

| # | Figure | Status |
|---|---|---|
| F1 | CPU + population per Strategy ramp (original build) | exists: `strategy-extension-timelines.png`, embedded in A §0, C2 §0 |
| F2 | Server egress vs N, naive vs AoI-64, 30/60 Hz | **new**; data table in A §3 / C1 §2 |
| F3 | Snapshot bit layout | **new**; ASCII stand-in in A §5 / C2 §3 |
| F4 | Where the bytes go at 50 bots | **new**; data table in A §5 / C2 §3 |
| F5 | CPU vs requested population (original build) | exists: `cpu-vs-population.png`, embedded in A §7, C2 §5 |

## Follow-ups

- [Plan the network and transfer tests on the certified CAX11 build](https://github.com/Operatorr/godot-networking-poc/issues/85) tracks the deferred measurements.
- [Choose and render the article's figures for Part 1 and Part 2](https://github.com/Operatorr/godot-networking-poc/issues/96) tracks figure selection and placement.
- The author's rewrite, A assembly, and venue choice follow the evidence refresh.

## Historical recovery (2026-10-31)

[Retrieve historical load-test reports and incorporate them after the first draft](https://github.com/Operatorr/godot-networking-poc/issues/28): nineteen original JSON reports recovered, including the 32.9 Hz run. See the [complete recovery record](../netcode/perf-notes/load-test-reports/2026-06-recovered/SUMMARY.md) and SHA256 inventory. A, C2 and the appendices incorporate qualified historical evidence; HTML editions are regenerated. Raw files remain local and ignored. No new capacity claim or controlled DO/CAX11 comparison follows from recovery.
