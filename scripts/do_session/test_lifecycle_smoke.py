"""The lifecycle checkpoint cannot open a capacity search or bypass explicit resume."""

import json
import unittest

import admission
import fixture_support as fx
import manifest
import registry
import registry_client
import run_cli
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


class LosingReplies:
    """The registry hears and commits the request; its reply is lost on the way back, ``losses`` times."""

    def __init__(self, registry, method, losses):
        self.registry, self.method, self.losses = registry, method, losses

    def __call__(self, request):
        response = self.registry.rpc(request)
        if request['method'] == self.method and self.losses > 0:
            self.losses -= 1
            raise registry_client.TransportError('the reply was lost')
        return response


class SmokeCheckpointAndResume(unittest.TestCase):
    """Review fixes B1, B2 and P1: the checkpoint reserve, private completeness, and the one resume after a committed first verdict."""

    def setUp(self):
        self.sim = run_fixtures.RunSim(self, session_id='do-lifecycle-test', kind='lifecycle_smoke')
        self.sim.ready()
        self.first, self.second = workload_plan.smoke_trials(self.sim.session_id)

    def scorer(self, outcome=search.PASS):
        return run_fixtures.scripted_scorer(default=outcome)

    def first_window(self):
        result = self.sim.executor(scorer=self.scorer()).run_batch()
        self.assertEqual(result.status, run_executor.AWAITING_SMOKE_RESUME)
        self.sim.sleep(registry.DEFAULT_LEASE_TTL_S + 1)
        return result

    def controller(self, client=None, name='controller-b'):
        client = client or registry_client.RegistryClient(registry_client.LocalTransport(self.sim.stack.registry), name, attempts=1, retry_delay_s=0,
                                                          sleep=lambda _: None, monotonic=self.sim.monotonic)
        control = client.acquire(self.sim.session_id, takeover=True)
        return self.sim.executor(client=client, token=control['fencing_token'], scorer=self.scorer()), control, client

    def admit(self, **flags):
        records = self.sim.records()
        health = self.sim.client.call('health', session_id=self.sim.session_id)
        return admission.admit(self.sim.manifest, self.sim.sha, run_executor.state_from_records(self.sim.session_id, records), health['evaluated_at'], health,
                               phase='pair_ready', t0=self.sim.status_now()['t0_utc'], **flags)

    def resumed_events(self):
        return [event for event in self.sim.stack.registry.journal(self.sim.session_id) if event['kind'] == 'resumed']

    def dispatch_second(self, token):
        return self.sim.stack.registry.dispatch_run(self.sim.session_id, self.second.run_id, token, self.sim.sha,
                                                    admission.trial_duration(self.sim.manifest, self.second)['total_s'], trial=self.second.to_dict())

    # ---- B1 ----------------------------------------------------------------------------------

    def test_the_checkpoint_is_reserved_only_while_it_is_still_ahead(self):
        self.first_window()
        ahead, at_resume, after = self.admit(), self.admit(resume_requested=True), self.admit(checkpoint_passed=True)
        self.assertEqual(ahead.time['tail_terms']['lifecycle_checkpoint_s'], workload_plan.SMOKE_CHECKPOINT_S)
        self.assertTrue(ahead.time['lifecycle_checkpoint_outstanding'])
        for verdict in (at_resume, after):
            self.assertNotIn('lifecycle_checkpoint_s', verdict.time['tail_terms'])
            self.assertFalse(verdict.time['lifecycle_checkpoint_outstanding'])
            self.assertEqual(verdict.time['maximal_path']['run_ids'], [self.second.run_id])
            self.assertAlmostEqual(verdict.time['slack_s'], ahead.time['slack_s'] + workload_plan.SMOKE_CHECKPOINT_S)
        self.assertEqual(set(at_resume.time['tail_terms']), {'collection_export_s', 'evidence_recovery_grace_s', 'delete_issue_margin_s'}, 'every other reserve stays')

    def test_a_late_resume_with_room_for_the_second_window_alone_is_admitted_and_finishes(self):
        self.first_window()
        self.sim.sleep(self.admit(resume_requested=True).time['slack_s'] - 150)
        self.assertLess(self.admit().time['slack_s'], 0, 'with the checkpoint charged again it would not fit')
        executor, control, _ = self.controller()
        outcome = executor.resume('operator: resume late', control)
        self.assertTrue(outcome['resumed'], outcome)
        result = executor.run_batch()
        self.assertEqual((result.status, result.search_status), (run_executor.FINISHED, workload_plan.SMOKE_COMPLETE))
        self.assertEqual([row['outcome'] for row in self.sim.records()], [search.PASS, search.PASS])

    def test_too_little_time_for_the_second_window_ends_the_smoke_and_asks_for_cleanup(self):
        self.first_window()
        self.sim.sleep(self.admit(resume_requested=True).time['slack_s'] + 10)
        _, control, client = self.controller()
        outcome, result = run_cli.resume_and_run(client, self.sim.session_id, lambda token: self.sim.executor(client=client, token=token, scorer=self.scorer()), 'operator: resume', takeover=True)
        self.assertEqual((outcome['resumed'], outcome['code'], outcome.get('definitive')), (False, 'headroom_exhausted', True))
        self.assertEqual((result.status, result.code), (run_executor.STOPPED, 'lifecycle_resume_refused'))
        self.assertIsNotNone(self.sim.status_now()['cleanup']['requested_at'])
        self.assertEqual([row['run_id'] for row in self.sim.records()], [self.first.run_id])

    # ---- P1 ----------------------------------------------------------------------------------

    def test_a_crash_before_the_first_verdict_keeps_the_evidence_and_never_opens_the_second_window(self):
        with self.assertRaises(run_fixtures.SimulatedCrash):
            self.sim.executor(scorer=self.scorer(), failpoint=run_fixtures.crash_at('before_outcome_commit')).run_batch()
        self.assertIsNone(self.sim.records()[0]['outcome'])
        _, _, client = self.controller(name='controller-probe')     # a fresh fence first, as a returning controller takes one
        outcome, result = run_cli.resume_and_run(client, self.sim.session_id, lambda token: self.sim.executor(client=client, token=token, scorer=self.scorer()), 'operator: resume', takeover=True)
        self.assertEqual((outcome['resumed'], outcome['code']), (False, 'lifecycle_checkpoint_missing'))
        row = self.sim.records()[0]
        self.assertEqual(row['outcome'], search.PASS, 'what was left is still decided and kept')
        self.assertIsNotNone(row['interrupted_at'])
        self.assertEqual(result.code, 'lifecycle_resume_refused')
        self.assertIsNotNone(self.sim.status_now()['cleanup']['requested_at'])
        self.assertEqual(len(self.sim.records()), 1)

    def test_the_registry_alone_refuses_a_resume_on_a_verdict_reached_after_an_interruption(self):
        with self.assertRaises(run_fixtures.SimulatedCrash):
            self.sim.executor(scorer=self.scorer(), failpoint=run_fixtures.crash_at('before_outcome_commit')).run_batch()
        executor, control, _ = self.controller()
        executor.prepare()
        executor.reconcile()
        checks = {name: True for name in registry.RESUME_REQUIRED_CHECKS}
        checks.update(manifest_sha256=self.sim.sha, next_run_id=self.second.run_id)
        with self.assertRaises(registry.Rejection) as refused:
            self.sim.stack.registry.record_resume(self.sim.session_id, control['fencing_token'], 'operator: bypass the controller', checks)
        self.assertEqual(refused.exception.code, 'lifecycle_checkpoint_missing')
        self.assertEqual(self.resumed_events(), [])

    def test_one_resume_only_even_after_the_resuming_controller_is_lost(self):
        self.first_window()
        resumed, control, _ = self.controller()
        self.assertTrue(resumed.resume('operator: resume', control)['resumed'])
        self.sim.sleep(registry.DEFAULT_LEASE_TTL_S + 1)     # it never dispatched the second window
        _, later, client = self.controller(name='controller-c')
        with self.assertRaises(registry.Rejection) as denied:
            self.dispatch_second(later['fencing_token'])
        self.assertEqual(denied.exception.code, 'bad_state', 'a returning controller finds the session paused')

        def unexpected_readiness_probe(_report):
            self.fail('a consumed resume must be refused before running readiness probes')

        def returning_executor(token):
            return self.sim.executor(client=client, token=token, scorer=self.scorer(), readiness_problems=unexpected_readiness_probe)

        outcome, result = run_cli.resume_and_run(client, self.sim.session_id, returning_executor, 'operator: resume again', takeover=True)
        self.assertEqual((outcome['resumed'], outcome['code']), (False, 'lifecycle_resume_consumed'))
        self.assertEqual(result.code, 'lifecycle_resume_refused')
        self.assertEqual(len(self.resumed_events()), 1)
        self.assertEqual([row['run_id'] for row in self.sim.records()], [self.first.run_id])
        self.assertIsNotNone(self.sim.status_now()['cleanup']['requested_at'])

    def test_a_lost_resume_acknowledgment_replays_the_same_resume(self):
        self.first_window()
        client = registry_client.RegistryClient(LosingReplies(self.sim.stack.registry, 'record_resume', 1), 'controller-b', attempts=1, retry_delay_s=0,
                                                sleep=lambda _: None, monotonic=self.sim.monotonic)
        executor, control, _ = self.controller(client=client)
        outcome = executor.resume('operator: resume', control)
        self.assertTrue(outcome['resumed'], outcome)
        self.assertEqual(len(self.resumed_events()), 1)
        result = executor.run_batch()
        self.assertEqual(result.search_status, workload_plan.SMOKE_COMPLETE)

    def test_a_resume_whose_every_reply_is_lost_is_uncertain_and_left_for_the_watchdog(self):
        self.first_window()
        client = registry_client.RegistryClient(LosingReplies(self.sim.stack.registry, 'record_resume', 2), 'controller-b', attempts=1, retry_delay_s=0,
                                                sleep=lambda _: None, monotonic=self.sim.monotonic)
        executor, control, _ = self.controller(client=client)
        outcome = executor.resume('operator: resume', control)
        self.assertEqual((outcome['resumed'], outcome['code']), (False, run_executor.RESUME_UNACKNOWLEDGED))
        self.assertIsNone(executor.conclude_refused_resume(outcome), 'an unknown outcome is not a definitive refusal')
        self.assertIsNone(self.sim.status_now()['cleanup']['requested_at'])
        self.assertEqual(len(self.resumed_events()), 1, 'it was in fact recorded, once')

    def test_a_capacity_session_keeps_its_resume_semantics(self):
        sim = run_fixtures.RunSim(self, session_id='do-cap-resume-test')
        sim.ready()
        executor = sim.executor(scorer=self.scorer(), failpoint=run_fixtures.crash_at('after_outcome_commit'))
        with self.assertRaises(run_fixtures.SimulatedCrash):
            executor.run_batch()
        for name in ('controller-b', 'controller-c'):
            controller, control = sim.controller(name=name, scorer=self.scorer(), failpoint=run_fixtures.crash_at('after_outcome_commit'))
            outcome = controller.resume('operator: resume', control)
            self.assertTrue(outcome['resumed'], outcome)
            self.assertIsNone(controller.conclude_refused_resume(dict(outcome, resumed=False, code='lifecycle_resume_consumed')), 'never for a capacity session')
            with self.assertRaises(run_fixtures.SimulatedCrash):
                controller.run_batch()
        self.assertEqual(len([e for e in sim.stack.registry.journal(sim.session_id) if e['kind'] == 'resumed']), 2)

    # ---- B2 ----------------------------------------------------------------------------------

    def finished(self):
        self.first_window()
        executor, control, _ = self.controller()
        self.assertTrue(executor.resume('operator: resume', control)['resumed'])
        return executor

    def test_two_whole_windows_are_complete_private_evidence_and_still_no_capacity_export(self):
        self.finished().run_batch()
        evidence = self.sim.status_now()['evidence']
        self.assertEqual(evidence['status'], 'complete')
        self.assertTrue(evidence['ref'].startswith('execution/smoke-evidence-token'))
        document = json.loads((self.sim.stack.root / evidence['ref'].split('#')[0]).read_text())
        self.assertEqual((document['status'], document['capacity_claim'], document['runs']), ('complete', None, [self.first.run_id, self.second.run_id]))
        self.assertEqual(self.sim.drive_cleanup()['overall'], 'clean')
        self.assertFalse((self.sim.stack.root / 'export').exists())
        self.assertIsNone(session_export.export_session(self.sim.stack.root).generation)
        with self.assertRaises(ValueError):
            import capacity_report
            capacity_report.build(self.sim.stack.root)

    def test_a_corrupt_or_missing_artifact_is_never_complete(self):
        executor = self.finished()
        result = executor.execute()
        self.assertEqual(result.search_status, workload_plan.SMOKE_COMPLETE)
        records = self.sim.records()
        self.assertEqual(session_export.smoke_evidence(self.sim.stack.root, records)['status'], 'complete')
        sealed = next(path for path in sorted((self.sim.run_dir(self.second.run_id) / 'game').rglob('*')) if path.is_file() and path.name != 'seal.json')
        sealed.chmod(0o640)
        sealed.write_bytes(sealed.read_bytes() + b'x')
        self.assertEqual(session_export.smoke_evidence(self.sim.stack.root, records)['status'], 'corrupt')
        executor.wrap_up(result)
        self.assertNotEqual(self.sim.status_now()['evidence']['status'], 'complete')
        decision = self.sim.stack.root / records[0]['evidence_ref'].split('#')[0]
        decision.chmod(0o640)
        decision.unlink()
        verdict = session_export.smoke_evidence(self.sim.stack.root, records)
        self.assertEqual(verdict['status'], 'corrupt')
        self.assertTrue(any('classification' in item for item in verdict['problems']))

    def test_a_missing_decision_alone_reads_missing(self):
        executor = self.finished()
        executor.execute()
        records = self.sim.records()
        decision = self.sim.stack.root / records[0]['evidence_ref'].split('#')[0]
        decision.chmod(0o640)
        decision.unlink()
        self.assertEqual(session_export.smoke_evidence(self.sim.stack.root, records)['status'], 'missing')

    def test_a_smoke_that_stopped_after_one_window_is_partial(self):
        result = self.sim.executor(scorer=self.scorer(search.FAIL)).run_batch()
        self.assertEqual(result.status, run_executor.STOPPED)
        self.assertEqual(self.sim.status_now()['evidence']['status'], 'partial')
        verdict = session_export.smoke_evidence(self.sim.stack.root, self.sim.records())
        self.assertEqual(verdict['status'], 'partial')
        self.assertIn('run %s of the frozen smoke plan was never dispatched' % self.second.run_id, verdict['problems'])
