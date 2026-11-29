"""The lifecycle checkpoint cannot open a capacity search or bypass explicit resume."""

import unittest

import admission
import fixture_support as fx
import manifest
import registry
import registry_client
import run_executor
import run_fixtures
import search
import session_clock
import session_export
import workload_plan


class LifecycleSmoke(unittest.TestCase):
    def setUp(self):
        self.sim = run_fixtures.RunSim(self, session_id='do-lifecycle-test', kind='lifecycle_smoke')
        self.sim.ready()
        self.first, self.second = workload_plan.smoke_trials(self.sim.session_id)
        self.arguments = dict(session_id=self.sim.session_id, manifest_sha256=self.sim.sha)

    def dispatch(self, trial, token=None):
        return self.sim.client.mutate('dispatch_run', **self.arguments, run_id=trial.run_id,
                                      fencing_token=token or self.sim.result.fencing_token,
                                      estimated_duration_s=admission.trial_duration(self.sim.manifest, trial)['total_s'],
                                      trial=trial.to_dict())

    def executor(self, outcome=search.PASS):
        return self.sim.executor(scorer=run_fixtures.scripted_scorer(default=outcome))

    def test_second_run_waits_for_a_new_controller_and_explicit_resume(self):
        first = self.executor().run_batch()
        self.assertEqual(first.status, run_executor.AWAITING_SMOKE_RESUME)
        self.assertEqual([r['run_id'] for r in self.sim.records()], [self.first.run_id])
        with self.assertRaises(registry_client.RegistryRejected) as denied:
            self.dispatch(self.second)
        self.assertEqual(denied.exception.code, 'lifecycle_resume_required')

        self.sim.sleep(registry.DEFAULT_LEASE_TTL_S + 1)
        resumed, acquired = self.sim.controller(takeover=False, scorer=run_fixtures.scripted_scorer())
        self.assertEqual(acquired['state'], registry.PAUSED)
        outcome = resumed.resume('operator: resume the second lifecycle run', acquired)
        self.assertTrue(outcome['resumed'], outcome)
        self.assertEqual(outcome['next_run_id'], self.second.run_id)
        result = resumed.run_batch()
        self.assertEqual((result.status, result.search_status), (run_executor.FINISHED, workload_plan.SMOKE_COMPLETE))
        rows = self.sim.records()
        self.assertEqual([r['run_id'] for r in rows], [self.first.run_id, self.second.run_id])
        self.assertLess(rows[0]['fencing_token'], rows[1]['fencing_token'])
        self.assertEqual(len(self.sim.guests.starts()), 4)
        self.assertEqual(self.sim.drive_cleanup()['cleanup']['outcome'], registry.VERIFIED_ABSENT)
        self.assertIsNone(session_export.export_session(self.sim.stack.root).generation)

    def test_smoke_refuses_a_capacity_trial_and_a_failed_predecessor_stops(self):
        capacity = search.next_trial(search.SearchState(self.sim.session_id))
        with self.assertRaises(registry_client.RegistryRejected) as denied:
            self.dispatch(capacity)
        self.assertEqual(denied.exception.code, 'illegal_trial')
        result = self.executor(search.FAIL).run_batch()
        self.assertEqual(result.status, run_executor.STOPPED)
        self.assertEqual([r['run_id'] for r in self.sim.records()], [self.first.run_id])
        self.assertEqual(self.sim.drive_cleanup()['cleanup']['outcome'], registry.VERIFIED_ABSENT)

    def test_pre_create_admission_includes_both_windows_and_the_checkpoint(self):
        state = search.SearchState(self.sim.session_id)
        now = session_clock.iso(self.sim.clock.wall())
        verdict = admission.admit(self.sim.manifest, self.sim.sha, state, now, fx.health(self.sim.sha))
        self.assertTrue(verdict.admitted, verdict.reasons)
        self.assertEqual(verdict.time['maximal_path']['run_ids'], [self.first.run_id, self.second.run_id])
        self.assertEqual(verdict.time['tail_terms']['lifecycle_checkpoint_s'], workload_plan.SMOKE_CHECKPOINT_S)


class SmokeManifest(unittest.TestCase):
    def test_freeze_does_not_accept_arbitrary_or_capacity_plans(self):
        conditions = fx.conditions()
        conditions['lifecycle_plan'] = dict(workload_plan.SMOKE_PLAN)
        with self.assertRaisesRegex(manifest.ManifestError, 'only a lifecycle smoke'):
            manifest.freeze_manifest(conditions, fx.preflight(), fx.FROZEN_AT)
        conditions['session']['kind'] = 'lifecycle_smoke'
        conditions['lifecycle_plan']['target'] = 25
        with self.assertRaisesRegex(manifest.ManifestError, 'supported two-run smoke plan'):
            manifest.freeze_manifest(conditions, fx.preflight(), fx.FROZEN_AT)
