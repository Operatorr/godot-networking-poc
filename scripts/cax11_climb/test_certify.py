"""Regressions for the remote generator and sustained confirmation gates."""
import unittest

from certify import CONFIRM_TICKS, confirmation_evidence, generator_evidence, stall_evidence


class CertificationTests(unittest.TestCase):
    def test_generator_requires_all_workers_and_strict_cpu_limit(self):
        counters = {"InErrors": 2, "RcvbufErrors": 2, "SndbufErrors": 0}
        sample = {"samples": [{"swarm-0": 84.9, "swarm-1": 40.0}],
                  "udp_before": counters, "udp_after": counters.copy()}
        self.assertTrue(generator_evidence(sample, 2)["valid"])
        self.assertFalse(generator_evidence(sample, 3)["valid"])
        sample["samples"].append({"swarm-0": 85.0})
        self.assertFalse(generator_evidence(sample, 2)["valid"])
        sample["samples"].pop()
        sample["udp_after"]["InErrors"] += 1
        self.assertFalse(generator_evidence(sample, 2)["valid"])

    def test_confirmation_needs_five_continuous_minutes(self):
        ticks = [{"tick": i, "authenticated": 200, "mono_ns": i * 1_000_000_000 // 30,
                  "work_ns": 33_000_000} for i in range(CONFIRM_TICKS + 1)]
        self.assertTrue(confirmation_evidence(ticks, 200)["pass"])
        self.assertFalse(confirmation_evidence(ticks[:-1], 200)["pass"])
        ticks[3000]["authenticated"] = 199
        self.assertFalse(confirmation_evidence(ticks, 200)["pass"])

    def test_confirmation_includes_overruns_past_first_minute(self):
        ticks = [{"tick": i, "authenticated": 225, "mono_ns": i * 1_000_000_000 // 30,
                  "work_ns": 34_000_000 if i >= CONFIRM_TICKS - 100 else 33_000_000}
                 for i in range(CONFIRM_TICKS + 1)]
        self.assertFalse(confirmation_evidence(ticks, 225)["pass"])

    def test_stall_counts_use_cumulative_deltas(self):
        def sample(broad_count, high_count, max_ms):
            return {"loop_phases": {"service_and_route": {
                "buckets": [0] * 8 + [broad_count, high_count],
                "max_ns": max_ms * 1_000_000,
            }}}

        rows = [sample(0, 0, 42), sample(2, 0, 70), sample(3, 0, 92), sample(4, 1, 110)]
        self.assertEqual(stall_evidence(rows), {
            "over_50_to_100_ms": 4, "over_100_ms": 1,
            "65_to_79_ms_min": 1, "65_to_79_ms_max": 3, "max_ms": 110.0,
        })


if __name__ == "__main__":
    unittest.main()
