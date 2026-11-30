"""Fresh-process test runs on a ready pair, and the explicit resume of untouched work (handoff slice 4, issue #67).

    one trial
      admit legal remaining paths -> publish the selection -> preflight both hosts (a dirty host stops here, untouched)
      dispatch_run (durable intent) -> launching (last fenced check) -> game, wait for its new socket -> bot -> running
      watch, keeping the lease -> stop -> seal both hosts -> fetch to .partial -> durable guard -> compare by hash -> execution.json -> sealed
      classification.json -> record_run_outcome -> planner journal mirror

The registry is the record of what was dispatched. A crash anywhere after ``dispatch_run`` leaves that run touched for
good: it cannot be dispatched again, and on return it is stopped, sealed and classified from what it actually left.

No process starts on a guest on this controller's word alone. Each start is a durable, single-use grant: the guest mints its identity
and starts its clock, the registry journals the intent (``authorize_guest_action``), and the guest burns it under its host lock and
refuses it past its elapsed window. A takeover or cleanup that commits while a grant is outstanding is ``revocation-pending`` until that
grant is resolved, acknowledged by the guest's fence or conclusively expired; only then does it take effect. See ``registry.pending_revocation``.

Workload processes stop by themselves, through the guest's supervisor, by ``launch_by + estimate`` less the time export
needs. This controller only ends them sooner. ``measurement_window`` proves or refuses the common scored interval from the sealed files, and
``capacity_scorer`` decides gates and validity from those same files. Both are retained with the run, each create-only and hash-bound, and held against the
execution facts by ``run_checks.apply_scorer``. A returning controller reuses what is retained once it is shown to be this run's own, so a crash can move no verdict and only the frozen revision can make a new one, unless a stop fact
is on record. That outranks any decision not yet committed, and stops the session past one that was.
"""
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import pathlib
import re
import tempfile

import admission
import capacity_report
import capacity_scorer
import cleanup_provider
import do_session
import guest_agent
import guest_runner
import manifest as manifest_mod
import measurement_window
import provisioner
import readiness
import registry
import registry_client
import run_checks
import run_plan
import search
import session_access
import session_clock
import session_export
import ssh_access
import workload_plan

ROLES = ('game', 'bot')
EVIDENCE_FAILURE_SCHEMA = 'omega.do-session.evidence-failure/1'
EVIDENCE_FAILURE_NAME = 'evidence-failure-%04d.json'
EVIDENCE_FAILURE_PATTERN = re.compile(r'evidence-failure-(\d{4,})\.json')
EVIDENCE_REPORT_WINDOW_S = 10.0     # a registry that cannot be told in this long is asked again later: this is on disk, and the transfers must not wait for it
RUNNER_SOURCE = pathlib.Path(guest_runner.__file__)
FINISHED, STOPPED, PARTIAL, CONTROL_LOST, CLEANUP_STARTED, REFUSED = ('search_finished', 'stopped', 'partial_search', 'control_lost', 'cleanup_started', 'refused')
NOT_LAUNCHED = 'not_launched'
SOURCE_CHANGED = 'source_changed'
AWAITING_SMOKE_RESUME = 'awaiting_lifecycle_resume'
RESUME_UNACKNOWLEDGED = 'resume_unacknowledged'
# A lifecycle smoke has one resume. These refusals say it can never happen, whoever asks again: the plan is over, and its owner collects and asks for deletion.
# ``headroom_exhausted`` is one only when the time is short, and then the refusal itself says so: an unhealthy watchdog may recover.
SMOKE_DEFINITIVE_REFUSALS = frozenset(('lifecycle_checkpoint_missing', 'lifecycle_resume_consumed', 'no_eligible_untouched_work', 'no_untouched_work', 'terminal_failure'))
TERMINAL_FACT_UNACKNOWLEDGED = 'terminal_fact_unacknowledged'
STOP_RECORD_UNVERIFIED = 'stop_record_unverified'
DIRECTORY_NOT_DURABLE = 'directory_not_durable'
RUN_DIRECTORY_LOST = 'run_directory_lost'
CORRUPT_EVIDENCE_DIR = capacity_scorer.CORRUPT_EVIDENCE_DIR
ADAPTER_PATH = 'scripts/do_session/run_plan.py'
LOCAL_FAILURES = (OSError, ValueError, KeyError, TypeError, RecursionError)
STALE_CODES = ('stale_fencing_token', 'lease_expired', 'control_held')
CLEANUP_CODES = ('cleanup_in_progress', 'deadline_reached', 'clock_unverifiable')
GRANT_STILL_USABLE = ('lock_timeout', 'bad_request')     # the only refusals that come before the guest burns or outlaws a grant
CLOCK_ATTEMPTS = 3     # the narrowest wins, because a slow login only widens that one reading
SEARCH_ENDINGS = ('confirmed', 'confirmed_search_cap_reached', 'no_passing_target', 'unconfirmed_variable', 'unconfirmed_partial')


@dataclasses.dataclass(frozen=True)
class Policy:
    """Local waits. Each one ends in a stop, and none of them moves a deadline."""
    poll_s: float = 10.0                # slow on purpose: every poll is an SSH login on the host being measured
    guest_step_timeout_s: float = 30.0
    stop_wait_s: float = 20.0
    stop_grace_s: float = 5.0
    game_start_wait_s: float = 15.0
    game_start_poll_s: float = 1.0
    guest_loss_tolerance_s: float = 45.0
    renew_every_s: float = 30.0
    transfer_timeout_s: float = 60.0
    recovery_poll_s: float = 15.0


@dataclasses.dataclass
class BatchResult:
    status: str
    search_status: str = None
    code: str = None
    detail: str = None
    runs: list = dataclasses.field(default_factory=list)
    wrap_up_error: str = None
    wrap_up_errors: list = dataclasses.field(default_factory=list)
    evidence_export: dict = None    # the generation this wrap-up wrote and what it says. Nothing here can stand for the registry's word on cleanup, which comes later


class ControlLost(Exception):
    """A newer controller, a lapsed lease or a fence refusal. This controller must stop acting, and it records nothing further."""

    def __init__(self, code, detail=''):
        super().__init__('%s: %s' % (code, detail))
        self.code = code
        self.detail = str(detail)


class CleanupStarted(Exception):
    """Cleanup or C took over. The token is still ours, so measurement facts can still be recorded."""

    def __init__(self, detail=''):
        super().__init__(str(detail))
        self.detail = str(detail)


class GuestLost(Exception):
    """A command's result is unknown. It may have happened, which is exactly why nothing is retried blindly."""


class RunAborted(Exception):
    def __init__(self, kind, reason):
        super().__init__(reason)
        self.kind = kind
        self.reason = reason


class BatchStop(Exception):
    def __init__(self, status, code, detail, search_status=None):
        super().__init__('%s: %s' % (code, detail))
        self.status = status
        self.code = code
        self.detail = str(detail)
        self.search_status = search_status


class ResumeRefused(Exception):
    def __init__(self, code, detail='', definitive=False):
        super().__init__('%s: %s' % (code, detail))
        self.code = code
        self.definitive = definitive     # no retry can change it: the time is gone, or the plan's state forbids it
        self.detail = str(detail)


@dataclasses.dataclass
class RunContext:
    trial: search.Trial
    grant: dict
    launch_deadline: float
    stop_by: float
    workload_ends: float
    plans: dict = dataclasses.field(default_factory=dict)
    summaries: dict = dataclasses.field(default_factory=dict)
    sealed: dict = dataclasses.field(default_factory=dict)
    ledgers: dict = dataclasses.field(default_factory=dict)
    problems: dict = dataclasses.field(default_factory=lambda: {run_checks.INFRASTRUCTURE: [], run_checks.GENERATOR: [], run_checks.GAME: []})
    interrupted: str = None
    launched: bool = False
    exported: dict = dataclasses.field(default_factory=dict)
    uncertain: list = dataclasses.field(default_factory=list)   # problems of contact, which say nothing about what happened on the host
    retained_record: dict = None                                # the execution record a controller that watched this run left before crashing
    carried: list = dataclasses.field(default_factory=list)     # where each fact carried from an earlier generation of records came from
    demonstrated: dict = None                                   # an outcome the host's own evidence settled, in this or an earlier generation


@dataclasses.dataclass
class Validation:
    """One acknowledged guard, held while a role's transferred bytes are compared. ``retained`` falls when what a comparison found could not be written down durably, and then only the registry's word can end it."""
    path: pathlib.Path
    retained: bool = True


def _time_short(result):
    return any('maximal legal remaining path' in reason for reason in result.reasons)


def _only_time_short(result):
    """Whether an admission refused for want of time and nothing else. Time only runs out, so no retry undoes it. An unhealthy watchdog, say, may recover."""
    return bool(result.reasons) and all('maximal legal remaining path' in reason for reason in result.reasons)


def publish_new(source, target):
    """Promote a verified file, refusing to overwrite anything already there. ``os.rename`` would overwrite."""
    os.link(str(source), str(target))
    os.unlink(str(source))


def sha256_path(path):
    digest = hashlib.sha256()
    with open(str(path), 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def state_from_records(session_id, records):
    rows = []
    for row in records:
        if row.get('trial') is None:
            raise ValueError('run %s has no trial on record' % row['run_id'])
        rows.append(search.TrialRecord(search.trial_from_dict(row['trial']), row['outcome'], row['evidence_ref']))
    rows.sort(key=lambda record: record.trial.ordinal)
    return search.SearchState(session_id, rows)


class GuestReadiness:
    """Full readiness again, by the same pure rules as first provisioning, against the state recorded at ``mark_ready``."""

    def __init__(self, executor):
        self.executor = executor

    def problems(self, report):
        executor = self.executor
        found = []
        for role in ROLES:
            observation = executor._agent(role, 'probe', '--role', role)
            image = executor.provider.image(executor.manifest['roles'][role]['image_id'])
            found += readiness.observation_problems(executor.manifest, role, observation, (image or {}).get('name'))
            found += readiness.clock_problems(role, executor._measure_clock(role))
            found += readiness.sampler_problems(role, executor._granted_agent(role, 'sampler'))
            recorded = report['roles'][role]['observation']
            if (observation.get('clock') or {}).get('boot_id') != (recorded.get('clock') or {}).get('boot_id'):
                found.append(role + ': the host rebooted since readiness')
            if observation.get('kernel') != recorded.get('kernel'):
                found.append(role + ': the kernel changed since readiness')
            if (observation.get('packages') or {}).get('sha256') != (recorded.get('packages') or {}).get('sha256'):
                found.append(role + ': the package inventory changed since readiness')
        addresses = executor.addresses
        probe = executor._agent('bot', 'tcp_probe', '--host', addresses['game'], '--port', session_access.SSH_PORT)
        found += readiness.enforcement_problems(probe)
        found += readiness.smoke_problems(*self._smoke())
        return found

    def _smoke(self):
        """The start is inside the ``try``: a lost reply may still mean a running server, and only the stop can settle that.

        If this controller vanishes as well, the guest's helper ends the server at the end of its lifetime.
        """
        executor = self.executor
        executor.smokes += 1
        smoke = ['--smoke-id', '%d-%d' % (executor.token, executor.smokes)]
        started = bot = None
        try:
            started = executor._granted_agent('game', 'smoke_game_start', *smoke, '--lifetime-s', executor._smoke_lifetime())
            executor._keepalive(force=True)     # the authority may have gone while that was in flight, and the bot has not started
            bot = executor._granted_agent('bot', 'smoke_bot', '--server', executor.addresses['game'] + ':' + session_access.GAME_PORT, '--timeout-s', 60, timeout_s=90)
        finally:
            stopped = executor._stop_smoke(smoke)
        return started, bot, stopped


class RunExecutor:
    def __init__(self, client, guests, provider, manifest, sha, session_dir, fencing_token, sleep, monotonic, wall, scorer=capacity_scorer.score, adapter=None, policy=None,
                 failpoint=None, source_problems=None, readiness_problems=None, require_counters=True, window_prover=measurement_window.prove, boot_id=None):
        self.client = client
        self.guests = guests
        self.provider = provider
        self.manifest = manifest
        self.sha = sha
        self.session_dir = pathlib.Path(session_dir)
        self.token = fencing_token
        self.sleep = sleep
        self.monotonic = monotonic
        self.wall = wall
        self.boot_id = boot_id or session_clock.controller_boot_id     # whose monotonic origin ``monotonic`` counts from, so that a later process can tell whether a reading of it still means anything
        self.scorer = scorer        # None or a scripted stand-in only in fixtures. Neither can produce what ``capacity_scorer`` admits.
        self.adapter = adapter or run_plan.ReleaseAdapter()
        self.policy = policy or Policy()
        self.failpoint = failpoint or (lambda name: None)
        self.source_problems = source_problems
        self.readiness_problems = readiness_problems or GuestReadiness(self).problems
        self.require_counters = require_counters
        self.window_prover = window_prover  # None only in fixtures whose fake guests write no recorder files
        self.session_id = manifest['session']['id']
        self.lifecycle_smoke = manifest['session'].get('kind') == workload_plan.LIFECYCLE_SMOKE
        self.lifecycle_resumed = False
        self.timing = {name: manifest['timing_basis'][name]['seconds'] for name in ('process_reset_s', 'recorder_finalization_s', 'per_trial_export_s')}
        self.evidence = provisioner.Evidence(self.session_dir / 'execution', wall)
        self.runner_sha256 = sha256_path(RUNNER_SOURCE)
        self.runner_path = run_plan.runner_remote_path(self.runner_sha256)
        self.next_renew = None
        self.lease_good_until = None
        self.collecting = False     # stopping and sealing whatever was left must carry on through cleanup
        self.work_cutoff = None     # local monotonic form of C less the delete margin
        self.in_recovery = False    # an evidence recovery episode has its own deadline, up to C itself
        self.recovery_ends = None   # local monotonic form of min(first failure + grace, C)
        self.smokes = 0
        self.fences_closed = False
        self.never_created = set()  # (run_id, role): a plan went out, and the host says no such run ever existed
        self.evidence_episode = None        # the failed-transfer episode this controller is bound by: dict(ends=monotonic, since=monotonic of the failure or None, observed=wall or None, where, heard)
        self.episode_restored = False       # a returning controller reads what the last one left before its first transfer
        self.settling = False               # looking again at committed runs on the way back into a batch: what fails here says nothing and ends nothing
        self.dispatches_seen = None         # runs on record, as last read
        self.terminal_facts_found = set()   # (run_id, role): corrupt bytes this controller already wrote down, so a repeated sweep does not write them again
        self.stops_heard = set()            # (run_id, record): stop facts the registry acknowledged to this controller
        self.stops_unheard = {}             # (run_id, record): stop facts it did not, each kept until it does. Nothing more runs while one is here
        self.addresses = None
        self.report = None
        self.prepared = False
        self.outcomes = []

    # ---- control -----------------------------------------------------------------------------

    def _note(self, kind, **data):
        """Local trail only. A failed write here must not change what happens to a workload."""
        try:
            self.evidence.event(kind, **data)
        except Exception:   # OSError, a full disk, a value that will not serialize: none of them may change what happens next
            pass

    def _keepalive(self, force=False):
        """Called from every wait, including SSH commands in flight. Raises when control or the session is gone."""
        now = self.monotonic()
        if not force and self.next_renew is not None and now < self.next_renew:
            return
        try:
            self.client.call('renew_control', session_id=self.session_id, fencing_token=self.token)
            status = self.client.call('status', session_id=self.session_id)
        except registry_client.RegistryRejected as rejection:
            if rejection.code in STALE_CODES:
                raise ControlLost(rejection.code, rejection.message)
            raise
        except registry_client.RegistryUnavailable as error:
            if self.lease_good_until is not None and now >= self.lease_good_until:
                raise ControlLost('lease_unverifiable', error)
            self.next_renew = now + min(5.0, self.policy.renew_every_s)
            return
        self.next_renew = now + self.policy.renew_every_s
        self.lease_good_until = now + registry.DEFAULT_LEASE_TTL_S
        if not self.collecting and (status['state'] in (registry.DELETING, registry.CLOSED) or status['cleanup']['requested_at'] is not None):
            raise CleanupStarted(status['cleanup']['reason'] or status['state'])

    def _quiet_keepalive(self):
        """For stopping and sealing, which must finish even after the session has moved on."""
        try:
            self._keepalive()
        except (ControlLost, CleanupStarted, registry_client.RegistryRejected):
            pass

    def _wait_callback(self):
        return self._recovery_wait if self.in_recovery else self._quiet_keepalive

    def _recovery_wait(self):
        """Inside an episode a callback may not outlast it, and a slow registry may not hold a transfer past its timeout."""
        remaining = self.recovery_ends - self.monotonic() if self.recovery_ends is not None else 0
        if remaining <= 0:
            raise GuestLost('the evidence recovery episode is over')
        if self.next_renew is not None and self.monotonic() < self.next_renew:
            return
        try:
            self.client.within(remaining).call('renew_control', session_id=self.session_id, fencing_token=self.token)
        except registry_client.RegistryRejected as rejection:
            if rejection.code in STALE_CODES:
                raise ControlLost(rejection.code, rejection.message)
        except registry_client.RegistryUnavailable:
            pass
        self.next_renew = self.monotonic() + self.policy.renew_every_s

    def _status(self):
        return self.client.call('status', session_id=self.session_id)

    def _records(self):
        rows = self.client.call('run_records', session_id=self.session_id)
        self.dispatches_seen = len(rows)
        return rows

    # ---- guests ------------------------------------------------------------------------------

    def _guest_timeout(self, seconds):
        """No guest command starts at or past the cutoff, and none is allowed to outlast it. An episode has a cutoff of its own."""
        cutoff = self.recovery_ends if self.in_recovery else self.work_cutoff
        if cutoff is None:
            return seconds
        remaining = cutoff - self.monotonic()
        if remaining <= 0:
            raise GuestLost('past the controller work cutoff')
        return min(seconds, remaining)

    def _set_work_cutoff(self, status):
        asked = self.monotonic()
        now = session_clock.parse(self.client.call('health', session_id=self.session_id)['evaluated_at'])
        self.work_cutoff = asked + session_clock.parse(status['cleanup_c_utc']) - registry.DELETE_MARGIN_S - now
        if status.get('recovery_deadline_utc') and self.evidence_episode is None:     # an episode already fixed binds every transfer from here, whatever this controller remembers
            self.evidence_episode = dict(ends=asked + session_clock.parse(status['recovery_deadline_utc']) - now, since=None, observed=None, where='the recovery episode on record', heard=True)

    def _runner(self, role, command, *arguments, timeout_s=None, on_wait=None):
        argv = ['python3', self.runner_path, command] + [str(a) for a in arguments]
        result = self.guests.run(role, argv, self._guest_timeout(timeout_s or self.policy.guest_step_timeout_s), on_wait or self._keepalive)
        if result.returncode != 0:
            raise GuestLost('%s %s exited %s: %s' % (role, command, result.returncode, cleanup_provider.redact(result.stderr)))
        try:
            document = json.loads(result.stdout)
        except ValueError:
            raise GuestLost('%s %s printed no JSON document' % (role, command))
        if not isinstance(document, dict) or document.get('schema') != guest_runner.SCHEMA:
            raise GuestLost('%s %s printed an unknown document' % (role, command))
        if manifest_mod.scan_for_secrets(document):
            raise RunAborted(run_checks.INFRASTRUCTURE, '%s %s reported a credential value' % (role, command))
        if document.get('ok') is not True and document.get('code') == 'stale_fence':
            raise ControlLost('stale_fence', '%s: %s' % (role, document.get('detail')))
        return document

    def _agent(self, role, step, *arguments, timeout_s=None, on_wait=None):
        argv = ['python3', provisioner.AGENT_REMOTE, step] + [str(a) for a in arguments]
        result = self.guests.run(role, argv, self._guest_timeout(timeout_s or self.policy.guest_step_timeout_s), on_wait or self._keepalive)
        if result.returncode != 0:
            raise GuestLost('%s %s exited %s' % (role, step, result.returncode))
        try:
            document = json.loads(result.stdout)
        except ValueError:
            raise GuestLost('%s %s printed no JSON document' % (role, step))
        if manifest_mod.scan_for_secrets(document):
            raise RunAborted(run_checks.INFRASTRUCTURE, '%s %s reported a credential value' % (role, step))
        if document.get('ok') is False and 'code' in document:
            code, detail = document['code'], '%s: %s' % (role, document.get('detail'))
            refusal = CleanupStarted(detail) if code == 'session_closed' else ControlLost(code, detail) if code in guest_agent.FENCE_CODES else None
            if refusal is not None:
                refusal.from_guest = True   # the guest's own word, unlike the same exception raised by a lease check while waiting on it
                raise refusal
            raise GuestLost('%s %s refused: %s %s' % (role, step, code, document.get('detail')))
        return document

    def _fence_arguments(self):
        return ['--session', self.session_id, '--token', self.token]

    def _report_fence(self, role, fenced, closed=False):
        """The guest has answered under its host lock, which ends every older grant for that host. If this report is lost, their expiry does the same."""
        try:
            self.client.mutate('report_guest_fence', session_id=self.session_id, fencing_token=self.token, role=role, closed=closed, consumed=fenced.get('grants_consumed') or [])
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            self._note('fence_report_lost', role=role, detail=cleanup_provider.redact(error))

    def _prepare_grant(self, role, tool):
        """The guest's half first, so its clock for this grant is running before the registry's commit. A refusal ends here."""
        document = tool(role, 'grant_prepare', *self._fence_arguments())
        if document.get('ok') is False:
            if document.get('code') == 'session_closed':
                raise CleanupStarted('%s: %s' % (role, document.get('detail')))
            raise RunAborted(run_checks.INFRASTRUCTURE, '%s refused a grant: %s %s' % (role, document.get('code'), document.get('detail')))
        return document['grant_id']

    def _authorize(self, action, role, run_id=None, tool=None):
        """One fresh grant, immediately before a process start. Unthrottled, and worth seconds."""
        self._guest_timeout(1.0)    # no authorization is even requested past the cutoff
        tool = tool or self._agent
        try:
            return self.client.guest_grant(self.session_id, self.token, action, role, lambda: self._prepare_grant(role, tool), self.sleep, run_id=run_id)
        except registry_client.RegistryRejected as rejection:
            if rejection.code in STALE_CODES:
                raise ControlLost(rejection.code, rejection.message)
            if rejection.code in CLEANUP_CODES:
                raise CleanupStarted(rejection.message)
            raise

    def _resolve_grant(self, grant, resolution, detail=None):
        """A fact the guest gave us. Losing it costs only the wait until the grant's own expiry."""
        try:
            self.client.mutate('resolve_guest_grant', session_id=self.session_id, grant_id=grant['grant_id'], resolution=resolution, detail=detail)
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            self._note('grant_answer_lost', grant_id=grant['grant_id'], detail=cleanup_provider.redact(error))

    def _authorized_arguments(self, role, grant=None):
        grant = grant or self._authorize('smoke', role)
        return self._fence_arguments() + ['--not-after-wall', session_clock.parse(grant['authorized_until']), '--grant-id', grant['grant_id'], '--grant-ttl-s', grant['ttl_s']]

    def _granted_agent(self, role, step, *arguments, timeout_s=None):
        grant = self._authorize('smoke', role)
        try:
            document = self._agent(role, step, *self._authorized_arguments(role, grant), *arguments, timeout_s=timeout_s)
        except (ControlLost, CleanupStarted) as refused:
            # Only a refusal from the guest settles the grant. A lease check failing mid-command says nothing about whether it landed.
            if getattr(refused, 'from_guest', False):
                self._resolve_grant(grant, 'refused', getattr(refused, 'code', 'session_closed'))
            raise
        self._resolve_grant(grant, 'started')
        return document

    def _smoke_lifetime(self):
        """The server's own end: the longest smoke there can be, and never past this controller's cutoff."""
        if self.work_cutoff is None:
            return guest_agent.SMOKE_GAME_LIFETIME_S
        return max(1.0, min(guest_agent.SMOKE_GAME_LIFETIME_S, self.work_cutoff - self.monotonic()))

    def _stop_smoke(self, smoke, on_wait=None):
        """On the way out of a smoke, so it never raises. A controller that can no longer stop it leaves that to the helper's lifetime."""
        try:
            return self._agent('game', 'smoke_game_stop', *self._fence_arguments(), *smoke, on_wait=on_wait or self._quiet_keepalive)
        except (GuestLost, ControlLost, CleanupStarted, RunAborted) as error:
            self._note('smoke_stop_failed', detail=cleanup_provider.redact(error))
            return None

    def _close_fences(self, reason):
        """Nothing may start on these hosts again, whatever is still in flight. Only a controller can carry this, so it is best effort."""
        failures = []
        if self.fences_closed or not self.prepared:
            return failures
        closed = 0
        for role in ROLES:
            try:
                fenced = self._runner(role, 'fence', '--session', self.session_id, '--token', self.token, '--close', str(reason)[:200], on_wait=self._quiet_keepalive)
                self._report_fence(role, fenced, closed=True)
                closed += 1
            except (GuestLost, ControlLost, RunAborted) + LOCAL_FAILURES as error:
                # A local fault on one host costs that host's fence, and never the other's or the cleanup behind it.
                self._note('fence_not_closed', role=role, detail='%s: %s' % (type(error).__name__, cleanup_provider.redact(error)))
                failures.append('%s fence not closed: %s' % (role, type(error).__name__))
        self.fences_closed = closed == len(ROLES)
        return failures

    def _measure_clock(self, role):
        before = self.wall()
        reading = self._agent(role, 'clock')
        after = self.wall()
        wall_ns = reading.get('wall_ns')
        if not isinstance(wall_ns, int):
            return None
        return dict(offset_s=wall_ns / 1e9 - (before + after) / 2, uncertainty_s=(after - before) / 2)

    # ---- the pair ----------------------------------------------------------------------------

    def _clock_bracket(self, label):
        """Raw readings of each host's wall clock, bracketed by this controller's. A host that cannot answer leaves no reading, and the proof says so.

        Never allowed to stop what is happening: a measured run is stopped and sealed whether or not its clocks could be read.
        """
        document = dict(schema='omega.do-session.clock-bracket/1', label=label, roles={})
        for role in ROLES:
            attempts = document['roles'][role] = []
            for _ in range(CLOCK_ATTEMPTS):
                before = self.wall()
                try:
                    reading = self._runner(role, 'clock', on_wait=self._quiet_keepalive)
                except (GuestLost, RunAborted, ControlLost, CleanupStarted) as error:
                    document.setdefault('errors', []).append('%s: %s' % (role, type(error).__name__))
                    break
                after = self.wall()
                if reading.get('ok') is True and isinstance(reading.get('wall_ns'), int):
                    attempts.append(dict(before_ns=int(before * 1e9), guest_wall_ns=reading['wall_ns'], guest_monotonic_ns=reading.get('monotonic_ns'), after_ns=int(after * 1e9), boot_id=reading.get('boot_id')))
        return document

    def _retain_bracket(self, run_id, label, document):
        try:
            do_session.write_new(self._run_dir(run_id) / ('clock-%s.json' % label), json.dumps(document, indent=2, sort_keys=True) + '\n')
        except OSError as error:
            self._note('clock_bracket_not_retained', run_id=run_id, label=label, detail=type(error).__name__)

    def _load_readiness(self):
        """The record ``mark_ready`` bound by hash. Anything else is not the readiness this session was granted."""
        ready = self.client.call('ready_record', session_id=self.session_id)
        reference = ready.get('ready_evidence_ref') or ''
        path = self.session_dir / 'provisioning' / 'readiness.json'
        try:
            digest = sha256_path(path)
            report = json.loads(path.read_text())
        except (OSError, ValueError):
            raise ResumeRefused('readiness_record_unavailable', str(path))
        if not reference.endswith('#sha256:' + digest):
            raise ResumeRefused('readiness_record_changed', 'the retained report does not match %s' % reference)
        self.report = report
        return report

    def _recorded_pair(self, status):
        droplets, firewalls = {}, [r for r in status['resources'] if r['kind'] == 'firewall']
        for role in ROLES:
            matches = [r for r in status['resources'] if r['kind'] == 'droplet' and r['name'] == self.session_id + '-' + role]
            if len(matches) != 1:
                raise ResumeRefused('pair_changed', 'the registry does not hold exactly one %s droplet' % role)
            droplets[role] = matches[0]['provider_id']
        if len(firewalls) != 1:
            raise ResumeRefused('pair_changed', 'the registry does not hold exactly one firewall')
        return droplets, firewalls[0]['provider_id']

    def _pair_problems(self, status):
        """The same pair, as the provider says it is now: exact ids, plan, ownership, routes and firewall. Read only."""
        droplets, firewall_id = self._recorded_pair(status)
        tag = self.manifest['session']['ownership_tags']['session']
        listed = self.provider.list_droplets_by_tag(tag)
        problems, addresses = [], {}
        extras = sorted({d['id'] for d in listed} - set(droplets.values()))
        if extras:
            problems.append('droplets carry the session tag that the registry does not hold: %s' % extras)
        for role in ROLES:
            droplet = next((d for d in listed if d['id'] == droplets[role]), None)
            if droplet is None:
                problems.append('%s droplet %s is gone or lost its session tag' % (role, droplets[role]))
                continue
            conflict = provisioner.droplet_conflict(self.manifest, droplets[role], droplet)
            if conflict is not None:
                provisioner.report_conflict(self.client, self.session_id, conflict, self._note)
                problems += conflict.problems
            problems += readiness.droplet_problems(self.manifest, role, droplet)
            addresses[role] = (droplet.get('public_ipv4') or [None])[0]
            recorded = ((self.report or {}).get('roles') or {}).get(role, {}).get('host_key', {}).get('address')
            if addresses[role] != recorded:
                problems.append('%s droplet moved from %s to %s' % (role, recorded, addresses[role]))
            if self.provider.droplet_firewall_ids(droplets[role]) != [firewall_id]:
                problems.append('%s droplet is not under exactly the session firewall' % role)
        if 'bot' in addresses and addresses['bot']:
            problems += self._firewall_problems(firewall_id, addresses['bot'])
        self.addresses = addresses
        return problems

    def _firewall_problems(self, firewall_id, bot_address):
        actual = self.provider.get_firewall(firewall_id)
        if actual is None:
            return ['the session firewall is gone']
        allowlists = self.manifest['access_allowlists']
        desired = session_access.firewall_request(self.manifest, allowlists['ssh_sources'], allowlists['operator_udp_sources'], bot_address)
        conflict = provisioner.current_firewall_conflict(self.manifest, firewall_id, actual, desired)
        if conflict is not None:
            provisioner.report_conflict(self.client, self.session_id, conflict, self._note)
            return list(conflict.problems)
        problems = session_access.applied_problems(actual)
        game_rules = [r for r in actual.get('inbound_rules') or [] if r.get('protocol') == 'udp']
        sources = {address.split('/')[0] for rule in game_rules for address in (rule.get('sources') or {}).get('addresses') or []}
        if bot_address not in sources:
            problems.append('the game port no longer admits the bot address')
        return problems

    def prepare(self, status=None):
        """Once per controller: the exact pair, pins from the first contact, this runner on both hosts, and the fence raised."""
        if self.prepared:
            return
        self._require_durable_session()
        status = status or self._status()
        for name, seconds in self.timing.items():
            if not isinstance(seconds, (int, float)):
                raise BatchStop(REFUSED, 'timing_basis_invalid', name)
        needed = self.policy.game_start_wait_s + 2 * self.policy.stop_grace_s + run_plan.SWARM_TAIL_S
        if self.timing['process_reset_s'] < needed:
            raise BatchStop(REFUSED, 'timing_basis_too_small', 'process_reset_s must cover the game start wait, two stop graces and the swarm\'s publish lead, end guard and drain: %s s' % needed)
        self._set_work_cutoff(status)
        self._load_readiness()
        problems = self._pair_problems(status)
        if problems:
            raise BatchStop(STOPPED, 'pair_changed', '; '.join(problems))
        self.guests.restore_pins(self.addresses)
        for role in ROLES:
            copied = self.guests.put(role, str(RUNNER_SOURCE), self.runner_path, self._guest_timeout(self.policy.transfer_timeout_s), self._keepalive)
            if copied.returncode != 0:
                raise GuestLost('%s runner upload failed: %s' % (role, cleanup_provider.redact(copied.stderr)))
            fenced = self._runner(role, 'fence', '--session', self.session_id, '--token', self.token)
            if fenced.get('ok') is not True:
                raise BatchStop(STOPPED, 'fence_refused', '%s: %s %s' % (role, fenced.get('code'), fenced.get('detail')))
            self._report_fence(role, fenced)
        self.prepared = True

    # ---- planning ----------------------------------------------------------------------------

    def _search_state(self, records=None):
        return state_from_records(self.session_id, self._records() if records is None else records)

    def _admit(self, state, resume=False):
        health = self.client.call('health', session_id=self.session_id)
        status = self._status()
        result = admission.admit(self.manifest, self.sha, state, health['evaluated_at'], health, phase='pair_ready', t0=status['t0_utc'], resume_requested=resume,
                                 checkpoint_passed=self.lifecycle_resumed)
        do_session.persist_admission(self.session_dir, result, 'resume' if resume else 'dispatch')
        return result

    def _journal_kinds(self):
        path = self.session_dir / do_session.JOURNAL
        selected, outcomes = set(), set()
        if path.exists():
            for line in path.read_text().splitlines():
                entry = json.loads(line) if line.strip() else {}
                if entry.get('kind') == 'selected':
                    selected.add(entry['trial']['run_id'])
                elif entry.get('kind') == 'outcome':
                    outcomes.add(entry['run_id'])
        return selected, outcomes

    def _sync_planner_journal(self, records=None):
        """The registry decides; this file is its local mirror, repaired after any crash between the two writes."""
        records = self._records() if records is None else records
        selected, outcomes = self._journal_kinds()
        for row in sorted(records, key=lambda item: item['trial']['ordinal']):
            run_id = row['run_id']
            if run_id not in selected:
                do_session.append_journal(self.session_dir, dict(kind='selected', manifest_sha256=self.sha, selected_at=row['dispatched_at'], trial=row['trial'],
                                                                 predecessor_evidence=[], admission_decision='repaired_from_registry', resume=False))
            if row['outcome'] is not None and run_id not in outcomes:
                do_session.append_journal(self.session_dir, dict(kind='outcome', manifest_sha256=self.sha, run_id=run_id, outcome=row['outcome'],
                                                                 evidence_ref=row['evidence_ref'], recorded_at=row['finished_at']))

    def _publish_selection(self, state, result):
        selected, _ = self._journal_kinds()
        if result.next_run['run_id'] in selected:
            return      # selected by a controller that crashed before dispatching it: still untouched
        do_session.publish_selection(self.session_dir, self.sha, state, result, self.lifecycle_resumed)

    def _run_dir(self, run_id):
        return self.session_dir / 'runs' / run_id

    def _require_durable_session(self):
        """Before anything else this controller does. A directory that is merely there may be all a crash left of one that was never made durable, so existing proves nothing and this is asked again. A disk that cannot answer says nothing about any host, so this stops the work and leaves the session recoverable. Stopping and collecting what is already running goes on regardless."""
        try:
            do_session.make_session_durable(self.session_dir)
        except OSError as error:
            if self.collecting:
                self._note('session_directory_not_durable', detail=type(error).__name__)
                return
            raise BatchStop(STOPPED, DIRECTORY_NOT_DURABLE, 'the session directory could not be made durable: ' + type(error).__name__, search.STOPPING[search.INCONCLUSIVE])

    def _under_durable_directories(self, path, write):
        """Every write this controller depends on. The directories above it are made durable from this session's root on every write, whoever created them, before the writer's own commit means anything.

        A failure there still raises, because this write is then not durable, and it comes after the write: what a process crash would otherwise take from the next controller is on disk for it to read, and only a power cut can still take it, which is what the caller was told.
        """
        trouble = None
        try:
            do_session.make_directory_durable(pathlib.Path(path).parent, self.session_dir)
        except OSError as error:
            trouble = error
        write()
        if trouble is not None:
            raise trouble

    def _write_durable_bytes(self, path, data):
        self._under_durable_directories(path, lambda: do_session.write_new_durable_bytes(path, data))

    def _write_durable(self, path, text):
        self._under_durable_directories(path, lambda: do_session.write_new_durable(path, text))

    def _require_durable_run_dir(self, run_id):
        """Before the run is dispatched. Every stop record that run can leave lives under this name, and no guest should start on the word of a directory a power cut can take back."""
        try:
            do_session.make_directory_durable(self._run_dir(run_id), self.session_dir)
        except OSError as error:
            raise BatchStop(STOPPED, DIRECTORY_NOT_DURABLE, 'the directory of run %s could not be made durable: %s' % (run_id, type(error).__name__), search.STOPPING[search.INCONCLUSIVE])

    def _plan(self, trial, role, launch_not_after_wall=0.0, bound_s=0.0, stop_by_wall=0.0, minimum_bound_s=0.0):
        sampler_sha256 = self.report['roles'][role]['observation']['release']['sample_host.py']
        return run_plan.role_plan(self.adapter, self.manifest, self.sha, trial, role, self.addresses, sampler_sha256, self.token, self.guests.UNIT_MODE,
                                  launch_not_after_wall, bound_s, stop_by_wall, self.policy.stop_grace_s, minimum_bound_s)

    def _expected_boot(self, role):
        return self.report['roles'][role]['observation']['clock']['boot_id']

    def _host_problems(self, trial, ledgers=None):
        """Both hosts, before anything is touched. A dirty host is a failure of the batch, not of a run."""
        problems = []
        for role in ROLES:
            plan = self._plan(trial, role)
            facts = self._runner(role, 'preflight', '--plan-json', json.dumps(plan, sort_keys=True))
            if facts.get('ok') is not True:
                problems.append('%s preflight refused: %s %s' % (role, facts.get('code'), facts.get('detail')))
                continue
            source_sha = self.manifest['source']['benchmark_sha'] if role == 'bot' else None
            problems += ['%s: %s' % (role, problem) for problem in run_checks.host_problems(plan, facts, self._expected_boot(role), self.runner_sha256, source_sha)]
            if ledgers is not None:
                ledgers[role] = facts.get('ledger') or []
        return problems

    # ---- one run -----------------------------------------------------------------------------

    def run_batch(self):
        """Run until the search or the session ends, then collect and hand over to cleanup.

        A stale controller does neither, and nor does code other than the frozen revision: it changes nothing, and C still arrives.
        """
        result = self.execute()
        if result.status in (CONTROL_LOST, AWAITING_SMOKE_RESUME) or result.code == SOURCE_CHANGED:
            return result
        self.wrap_up(result)
        return result

    def execute(self):
        """Run the legal remaining trials. Assumes this controller holds the session in ``ready``."""
        try:
            self._require_frozen_source()
            self.prepare()
            while True:
                self._keepalive(force=True)
                records = self._records()
                self._sync_planner_journal(records)
                if any(row['outcome'] is None for row in records):
                    self._require_no_open_stop()     # a run left undecided must not read as a search with nothing more to do
                state = self._search_state(records)
                result = self._admit(state)
                if result.decision == admission.NO_REMAINING_WORK:
                    label = result.search['status']
                    finished = label in SEARCH_ENDINGS or label == workload_plan.SMOKE_COMPLETE
                    return BatchResult(FINISHED if finished else STOPPED, search_status=label, detail=result.search['detail'], runs=self.outcomes)
                if not result.admitted:
                    return self._refused_admission(result)
                if self.lifecycle_smoke and result.next_run['ordinal'] == 2 and not self.lifecycle_resumed:
                    self._note('lifecycle_checkpoint', next_run_id=result.next_run['run_id'])
                    return BatchResult(AWAITING_SMOKE_RESUME, detail='the second lifecycle run requires explicit resume', runs=self.outcomes)
                self._one_run(state, result)
        except ControlLost as lost:
            self._note('control_lost', code=lost.code, detail=lost.detail)
            return BatchResult(CONTROL_LOST, code=lost.code, detail=lost.detail, runs=self.outcomes)
        except CleanupStarted as cleanup:
            self._note('cleanup_started', detail=cleanup.detail)
            return BatchResult(CLEANUP_STARTED, detail=cleanup.detail, runs=self.outcomes)
        except BatchStop as stop:
            self._note('batch_stop', status=stop.status, code=stop.code, detail=stop.detail)
            return BatchResult(stop.status, search_status=stop.search_status, code=stop.code, detail=stop.detail, runs=self.outcomes)
        except (registry_client.RegistryUnavailable, registry_client.RegistryRejected) as error:
            return self._registry_failed(error)
        except GuestLost as lost:
            return self._batch_failed('guest_unreachable', cleanup_provider.redact(lost))
        except (cleanup_provider.ProviderError, ResumeRefused, ssh_access.HostVerificationFailed) as error:
            return self._batch_failed('pair_unverifiable', cleanup_provider.redact(error))
        except RunAborted as aborted:
            return self._batch_failed('guest_report_refused', aborted.reason)
        except LOCAL_FAILURES as error:
            # A defect or a full disk here must not hide behind a clean-looking return. C still arrives.
            return self._batch_failed('controller_failure', type(error).__name__)

    def _frozen_source_problems(self):
        """Whether this code is the frozen controller. No check supplied means no proof, and so does a check that fails. On the path to cleanup, it must answer rather than raise."""
        try:
            return list(self.source_problems()) if self.source_problems is not None else ['no controller source check was supplied']
        except Exception as error:     # whatever it was, nothing here can be shown to be frozen
            return ['the controller source could not be checked: ' + type(error).__name__]

    def _require_frozen_source(self):
        """Before any guest is touched, on the first run as on a resume. Stopping and collecting what is already running needs no such proof: making a new decision from it does, and ``_score`` enforces that."""
        problems = self._frozen_source_problems()
        if problems:
            raise BatchStop(REFUSED, SOURCE_CHANGED, '; '.join(problems))

    def _refused_admission(self, result):
        if _time_short(result):
            do_session.append_journal(self.session_dir, dict(kind='stop', manifest_sha256=self.sha, reason='time_exhausted',
                                                             stopped_at=result.evaluated_at))
            return BatchResult(PARTIAL, search_status='partial_time_exhausted', code='time_exhausted', detail='; '.join(result.reasons), runs=self.outcomes)
        return BatchResult(STOPPED, search_status=result.search.get('status'), code='admission_refused', detail='; '.join(result.reasons), runs=self.outcomes)

    def _registry_failed(self, error):
        code = getattr(error, 'code', 'registry_unavailable')
        detail = cleanup_provider.redact(error)
        self._note('registry_failed', code=code, detail=detail)
        if code in STALE_CODES:
            return BatchResult(CONTROL_LOST, code=code, detail=detail, runs=self.outcomes)
        if code in CLEANUP_CODES:
            return BatchResult(CLEANUP_STARTED, code=code, detail=detail, runs=self.outcomes)
        return BatchResult(STOPPED, code=code, detail=detail, runs=self.outcomes)

    def _batch_failed(self, code, detail):
        """An infrastructure failure with no run to carry it. It must survive this process, so resume cannot walk past it."""
        self._note('batch_failed', code=code, detail=detail)
        try:
            self.client.mutate('record_batch_stop', session_id=self.session_id, outcome=search.INFRASTRUCTURE_FAILURE, fencing_token=self.token, detail=code + ': ' + detail)
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            self._note('batch_stop_unrecorded', detail=cleanup_provider.redact(error))
        return BatchResult(STOPPED, search_status=search.STOPPING[search.INFRASTRUCTURE_FAILURE], code=code, detail=detail, runs=self.outcomes)

    def _one_run(self, state, result):
        self._require_no_open_stop()
        trial = search.trial_from_dict(result.next_run)
        self._require_durable_run_dir(trial.run_id)
        self._publish_selection(state, result)
        self.failpoint('after_selection')
        ledgers = {}
        problems = self._host_problems(trial, ledgers)
        if problems:
            stopped = self._batch_failed('host_not_reset', '; '.join(problems))
            raise BatchStop(STOPPED, stopped.code, stopped.detail, stopped.search_status)
        estimate = result.next_run['estimate']['total_s']
        bracket = self._clock_bracket('before') if self.window_prover is not None else None
        asked = self.monotonic()
        self.failpoint('before_dispatch_commit')
        grant = self._dispatch(trial, estimate)
        self.dispatches_seen = None if self.dispatches_seen is None else self.dispatches_seen + 1
        self.evidence_episode, self.episode_restored = None, True     # the registry heard this and let go of any open failure: the batch moved past it, and a later failure is its own
        self.failpoint('after_dispatch_commit')
        run_dir = self._run_dir(trial.run_id)
        self._write_durable(run_dir / 'grant.json', json.dumps(grant, indent=2, sort_keys=True) + '\n')
        if bracket is not None:
            self._retain_bracket(trial.run_id, 'before', bracket)
        # ``asked`` is before the grant existed, so these local limits can only err early.
        launch_deadline = asked + session_clock.parse(grant['launch_by']) - session_clock.parse(grant['granted_at'])
        stop_by = launch_deadline + estimate
        context = RunContext(trial, grant, launch_deadline, stop_by, stop_by - self.timing['recorder_finalization_s'] - self.timing['per_trial_export_s'], ledgers=ledgers)
        self._drive(context)

    def _dispatch(self, trial, estimate):
        try:
            grant = self.client.mutate('dispatch_run', 'dispatch:%s:%s:%d' % (self.session_id, trial.run_id, self.token), session_id=self.session_id, run_id=trial.run_id,
                                       fencing_token=self.token, manifest_sha256=self.sha, estimated_duration_s=estimate, trial=trial.to_dict())
        except registry_client.RegistryRejected as rejection:
            if rejection.code in STALE_CODES:
                raise ControlLost(rejection.code, rejection.message)
            if rejection.code in CLEANUP_CODES:
                raise CleanupStarted(rejection.message)
            if rejection.code == 'does_not_fit':
                do_session.append_journal(self.session_dir, dict(kind='stop', manifest_sha256=self.sha, reason='time_exhausted', stopped_at=session_clock.iso(self.wall())))
                raise BatchStop(PARTIAL, 'time_exhausted', rejection.message, 'partial_time_exhausted')
            raise BatchStop(STOPPED, rejection.code, rejection.message)
        if grant.get('authorized') is not True:
            raise BatchStop(STOPPED, 'dispatch_not_authorized', trial.run_id)
        return grant

    def _drive(self, context):
        """Launch, watch and stop. Whatever happens here, every process is stopped and the evidence sealed before anything is claimed."""
        cleanup = None
        try:
            self._launch(context)
            self._watch(context)
        except RunAborted as aborted:
            context.problems.setdefault(aborted.kind, []).append(aborted.reason)
            context.interrupted = aborted.reason
        except GuestLost as lost:
            context.problems[run_checks.INFRASTRUCTURE].append(cleanup_provider.redact(lost))
            context.interrupted = 'guest_lost'
        except ControlLost as lost:
            self._stop_after_control_loss(context, lost)
            raise
        except CleanupStarted as started:
            cleanup = started
            context.interrupted = 'cleanup_started'
        except registry_client.RegistryRejected as rejection:
            if rejection.code in STALE_CODES:
                lost = ControlLost(rejection.code, rejection.message)
                self._stop_after_control_loss(context, lost)
                raise lost
            if rejection.code == 'launch_window_closed':
                context.problems.setdefault(NOT_LAUNCHED, []).append(rejection.code)
            elif rejection.code in CLEANUP_CODES:
                cleanup = CleanupStarted(rejection.message)
            context.interrupted = rejection.code
        except registry_client.RegistryUnavailable as error:
            # Stopping comes first. If the registry stays away the commits below raise, with the processes already stopped.
            context.interrupted = 'registry_unavailable'
            self._note('registry_unavailable_during_run', run_id=context.trial.run_id, detail=cleanup_provider.redact(error))
        except LOCAL_FAILURES as error:
            context.problems[run_checks.INFRASTRUCTURE].append('the controller failed locally: ' + type(error).__name__)
            context.interrupted = 'controller_failure'
        if cleanup is not None:
            for problem in self._close_fences('cleanup: ' + cleanup.detail):
                self._note('fence_close_failed', detail=problem)
        self._finish_run(context)
        if cleanup is not None:
            raise cleanup

    def _stop_after_control_loss(self, context, lost):
        """Best effort, by this run's id only. A newer fence refuses it, and then the new controller already owns the run."""
        self._note('run_control_lost', run_id=context.trial.run_id, code=lost.code)
        for role in ('bot', 'game'):
            try:
                self._runner(role, 'stop', '--run-id', context.trial.run_id, '--role', role, '--token', self.token, '--reason', 'control_lost',
                             '--wait-s', 5, on_wait=lambda: None)
            except (ControlLost, GuestLost, RunAborted):
                pass

    def _launch(self, context):
        trial = context.trial
        if self.monotonic() >= context.launch_deadline:
            raise RunAborted(NOT_LAUNCHED, 'the grant expired before launch')
        self.client.mutate('record_run_progress', session_id=self.session_id, run_id=trial.run_id, phase='launching', fencing_token=self.token)
        self.failpoint('after_launching_commit')
        must_stop_by = session_clock.parse(context.grant['must_stop_by'])
        reserved = self.timing['recorder_finalization_s'] + self.timing['per_trial_export_s']
        grace = self.policy.stop_grace_s
        launch_by = session_clock.parse(context.grant['launch_by'])
        whole = run_plan.swarm_bound_s(trial)
        granted = self._authorize('launch_run', 'game', trial.run_id, self._runner)
        game = self._plan(trial, 'game', session_clock.parse(granted['authorized_until']), max(1.0, context.stop_by - self.monotonic() - reserved - grace), must_stop_by - reserved - grace, whole)
        self.failpoint('after_game_authorized')
        self._start_role(context, game, granted)
        self.failpoint('after_game_start')
        self._await_game_socket(context, game)
        bound = context.stop_by - self.monotonic() - reserved - 2 * grace
        if bound < whole:
            raise RunAborted(NOT_LAUNCHED, 'too little of the grant is left for the whole workload: %.1f s' % bound)
        granted = self._authorize('launch_run', 'bot', trial.run_id, self._runner)
        bot = self._plan(trial, 'bot', min(session_clock.parse(granted['authorized_until']), launch_by + self.policy.game_start_wait_s), bound, must_stop_by - reserved - 2 * grace, whole)
        self.failpoint('after_bot_authorized')
        self._start_role(context, bot, granted)
        self.failpoint('after_bot_start')
        self.client.mutate('record_run_progress', session_id=self.session_id, run_id=trial.run_id, phase='running', fencing_token=self.token,
                           execution_ref='plans:' + run_plan.plan_digest(context.plans))
        self.failpoint('after_running_commit')

    def _start_role(self, context, plan, granted):
        role = plan['role']
        plan = dict(plan, grant=dict(id=granted['grant_id'], ttl_s=granted['ttl_s']))
        run_dir = self._run_dir(plan['run_id'])
        do_session.write_new(run_dir / ('plan-%s.json' % role), json.dumps(plan, indent=2, sort_keys=True) + '\n')
        context.plans[role] = plan
        document = self._runner(role, 'start', '--plan-json', json.dumps(plan, sort_keys=True))
        if document.get('ok') is not True:
            code, detail = document.get('code'), document.get('detail')
            if code not in GRANT_STILL_USABLE:
                self._resolve_grant(granted, 'refused', code)
            if code == 'launch_window_closed':
                raise RunAborted(NOT_LAUNCHED, '%s start arrived after its grant' % role)
            if code == 'session_closed':
                raise CleanupStarted('%s start refused: %s' % (role, detail))
            raise RunAborted(run_checks.INFRASTRUCTURE, '%s start refused: %s %s' % (role, code, detail))
        self._resolve_grant(granted, 'started')
        context.launched = True
        context.summaries[role] = document
        problems = run_checks.launch_problems(plan, document, self._ledger_without(context.ledgers.get(role), plan['run_id']))
        if problems:
            raise RunAborted(run_checks.INFRASTRUCTURE, '%s: %s' % (role, '; '.join(problems)))
        # The authority may have gone while the start was in flight. This is the end of that race: the process stops now.
        self._keepalive(force=True)

    @staticmethod
    def _ledger_without(ledger, run_id):
        return [entry for entry in ledger or [] if entry.get('run_id') != run_id]

    def _await_game_socket(self, context, plan):
        deadline = self.monotonic() + self.policy.game_start_wait_s
        while True:
            summary = self._runner('game', 'status', '--run-id', plan['run_id'], '--role', 'game')
            if summary.get('ok') is True:
                context.summaries['game'] = summary
                if summary.get('result') is not None:
                    raise RunAborted(run_checks.INFRASTRUCTURE, 'the game ended during startup, before any load: %s' % json.dumps(summary['result'], sort_keys=True))
                if summary.get('socket') is not None:
                    problems = run_checks.socket_problems(plan, summary, self._ledger_without(context.ledgers.get('game'), plan['run_id']), self.require_counters)
                    if problems:
                        raise RunAborted(run_checks.INFRASTRUCTURE, '; '.join(problems))
                    return
            if self.monotonic() >= deadline:
                raise RunAborted(run_checks.INFRASTRUCTURE, 'the game never opened its socket')
            self.sleep(self.policy.game_start_poll_s)
            self._keepalive()

    def _watch(self, context):
        run_id = context.trial.run_id
        last_seen = {role: self.monotonic() for role in ROLES}
        while True:
            self._keepalive()
            finished = False
            for role in ROLES:
                try:
                    summary = self._runner(role, 'status', '--run-id', run_id, '--role', role)
                except GuestLost as lost:
                    if self.monotonic() - last_seen[role] > self.policy.guest_loss_tolerance_s:
                        raise RunAborted(run_checks.INFRASTRUCTURE, 'lost contact with the %s host: %s' % (role, cleanup_provider.redact(lost)))
                    continue
                if summary.get('ok') is not True:
                    raise RunAborted(run_checks.INFRASTRUCTURE, '%s status refused: %s' % (role, summary.get('code')))
                last_seen[role] = self.monotonic()
                context.summaries[role] = summary
                if summary.get('result') is not None:
                    finished = finished or role == 'bot'
                    continue
                if not (summary.get('supervisor') or {}).get('alive'):
                    raise RunAborted(run_checks.INFRASTRUCTURE, 'the %s supervisor is gone with no result' % role)
                if summary.get('stopping') is None and ((summary.get('processes') or {}).get('sampler') or {}).get('alive') is not True:
                    raise RunAborted(run_checks.INFRASTRUCTURE, 'the %s sampler is gone while the run continues' % role)
            if finished:
                return
            # Each supervisor has already stopped its own processes by now, so still running here means it failed.
            if self.monotonic() >= context.workload_ends:
                raise RunAborted(run_checks.INFRASTRUCTURE, 'the workload outlived every process bound')
            self.sleep(min(self.policy.poll_s, max(0.01, context.workload_ends - self.monotonic())))

    def _stop_role(self, context, role, reason):
        document = self._runner(role, 'stop', '--run-id', context.trial.run_id, '--role', role, '--token', self.token, '--reason', reason,
                                '--wait-s', self.policy.stop_wait_s, timeout_s=self.policy.stop_wait_s + self.policy.guest_step_timeout_s, on_wait=self._quiet_keepalive)
        if document.get('ok') is not True:
            return document.get('code')
        context.summaries[role] = document
        return None if document.get('stopped') is True else 'still_running'

    def _finish_run(self, context):
        """Stop, seal and export. Each host independently: a dead game host must not cost the swarm's evidence."""
        run_id = context.trial.run_id
        reason = context.interrupted or 'workload_finished'
        for role in ('bot', 'game'):
            try:
                failure = self._stop_role(context, role, reason)
            except GuestLost as lost:
                self._note_uncertain(context, '%s could not be stopped: %s' % (role, cleanup_provider.redact(lost)))
                continue
            if failure not in (None, 'unknown_run'):
                context.problems[run_checks.INFRASTRUCTURE].append('%s could not be stopped: %s' % (role, failure))
        self.failpoint('after_stop')
        self._safe_progress(run_id, 'stopped')
        if self.window_prover is not None and context.launched:
            self._retain_bracket(run_id, 'after', self._clock_bracket('after'))
        for role in ROLES:
            self._seal_role(context, role)
        self.failpoint('after_seal')
        self._export(context)
        execution = self._write_execution(context, 'execution.json')
        self._safe_progress(run_id, 'sealed', execution['ref'])
        self.failpoint('after_execution_record')
        verdict = self._classify(context, execution)
        self._commit_outcome(context, verdict)

    def _safe_progress(self, run_id, phase, execution_ref=None):
        try:
            self.client.mutate('record_run_progress', session_id=self.session_id, run_id=run_id, phase=phase, fencing_token=self.token, execution_ref=execution_ref)
        except registry_client.RegistryRejected as rejection:
            if rejection.code in STALE_CODES:
                raise ControlLost(rejection.code, rejection.message)
            if rejection.code != 'phase_regressed':
                raise

    def _seal_role(self, context, role):
        run_id = context.trial.run_id
        arguments = ['--run-id', run_id, '--role', role, '--token', self.token]
        if context.interrupted:
            arguments += ['--interrupted', context.interrupted]
        try:
            sealed = self._runner(role, 'seal', *arguments, timeout_s=max(self.policy.guest_step_timeout_s, self.timing['recorder_finalization_s']), on_wait=self._quiet_keepalive)
        except GuestLost as lost:
            self._note_uncertain(context, '%s could not be sealed: %s' % (role, cleanup_provider.redact(lost)))
            return
        if sealed.get('ok') is not True:
            if sealed.get('code') != 'unknown_run':
                context.problems[run_checks.INFRASTRUCTURE].append('%s could not be sealed: %s' % (role, sealed.get('code')))
            return
        context.sealed[role] = sealed
        context.summaries[role] = sealed

    @staticmethod
    def _note_uncertain(context, problem):
        """Infrastructure on an uninterrupted run. To a controller coming back after a crash, only a failure of contact, which proves nothing."""
        context.problems[run_checks.INFRASTRUCTURE].append(problem)
        context.uncertain.append(problem)

    def _export(self, context):
        for role, sealed in context.sealed.items():
            exported = context.exported[role] = self._export_role(context.trial.run_id, role, sealed)
            if not exported['complete']:
                problem = '%s evidence was not fully exported: %s' % (role, exported['failed'])
                # A failed transfer or this controller's own disk say nothing about the bytes on the host. Only a digest mismatch does, and only one that what is on record supports.
                corrupt = [item for item in exported['failed'] if item['kind'] not in ('transfer', 'local')]
                unsupported = capacity_scorer.corrupt_receipt_problems(self._run_dir(context.trial.run_id), role, corrupt, self.token, self._expected(context.trial.run_id))
                if unsupported:
                    self._note('corrupt_receipt_unsupported', run_id=context.trial.run_id, role=role, problems=unsupported)
                if unsupported or not corrupt:
                    self._note_uncertain(context, problem)
                else:
                    context.problems[run_checks.INFRASTRUCTURE].append(problem)

    def _observe_evidence_failure(self, run_id, role, path, kind):
        """A transfer or this disk just failed, and no other transfer starts until this is on record. That moment fixes the recovery episode, however long the rest of the work takes to reach its end.

        On this disk first, so that a registry that cannot be told, or a controller that dies, leaves it for the next one. Then the registry, whose answer stands. A failure while settling committed runs on the way back into a batch says nothing and ends nothing, so it starts nothing.
        """
        if self.settling:
            return
        self._restore_evidence_episode()
        if self.evidence_episode is None:
            where = '%s of run %s' % (role, run_id)
            self._open_evidence_episode(0.0, where, self.wall())
            self._retain_evidence_failure(run_id, role, path, kind, where)
        self._report_evidence_failure(self.client.within(EVIDENCE_REPORT_WINDOW_S))

    def _open_evidence_episode(self, age, where, observed):
        """``age``: how long ago, on this boot's monotonic clock, the failure was seen. Never a wall-clock difference alone, which a stepped clock can make as short as it likes."""
        since = self.monotonic() - age
        self.evidence_episode = dict(ends=since + self.manifest['limits']['evidence_recovery_grace_s'], since=since, observed=observed, where=where, heard=False)

    def _retain_evidence_failure(self, run_id, role, path, kind, where):
        document = dict(schema=EVIDENCE_FAILURE_SCHEMA, session_id=self.session_id, manifest_sha256=self.sha, run_id=run_id, role=role, path=cleanup_provider.redact(path), kind=kind, where=where, observed_at=session_clock.iso(self.evidence_episode['observed']), observed_monotonic_s=self.evidence_episode['since'], controller_boot_id=self.boot_id(), fencing_token=self.token, dispatches=self.dispatches_seen)
        try:
            for attempt in range(10000):
                target = self.evidence.root / (EVIDENCE_FAILURE_NAME % attempt)
                if not target.exists():
                    self._write_durable(target, json.dumps(document, indent=2, sort_keys=True) + '\n')
                    return
        except OSError as error:     # this disk's trouble may be what failed. The registry can still be told, and the transfer loop still goes on
            self._note('evidence_failure_not_retained', detail=type(error).__name__)

    def _report_evidence_failure(self, client):
        """The episode to the registry, as old as it really is, with the registry's own answer taken over if that is earlier. A lost acknowledgement only means asking again: only the first report counts there."""
        episode = self.evidence_episode
        if episode is None or episode['heard']:
            return
        asked = self.monotonic()
        # Elapsed on this boot's monotonic clock, which no wall step moves. A wall clock that says it is older still counts, as that can only make the episode end sooner.
        age = max(0.0, asked - episode['since'], self.wall() - episode['observed'] if episode['observed'] is not None else 0.0)
        try:
            answer = client.mutate('record_evidence_failure', session_id=self.session_id, fencing_token=self.token, detail=episode['where'], observed_age_s=age)
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            self._note('evidence_failure_unreported', detail=cleanup_provider.redact(error))
            return
        episode['heard'] = True
        episode['ends'] = min(episode['ends'], asked + session_clock.parse(answer['recovery_deadline_utc']) - session_clock.parse(answer['evaluated_at']))

    def _restore_evidence_episode(self):
        """What the last controller saw and may not have got to say. Before this controller's first transfer, so that a retry cannot read as a first failure.

        A record stands until a run is dispatched after it. Then the batch moved past it, and the registry let go of it at that dispatch. Records are numbered as they are written, so one a run was dispatched after says the same of every record before it, whether or not that one can still be read.

        A record that cannot be read, or listed, or whose age this boot's monotonic clock cannot vouch for, may be the current episode, and of an unknown age. That is never taken for no episode, nor for a new one: it is taken as already over, so no transfer starts under it and stopping, sealing and cleanup go on. The record stays where it is.
        """
        if self.episode_restored:
            return
        self.episode_restored = True
        if self.evidence_episode is not None:
            return
        try:
            self._restore_evidence_records()
        except LOCAL_FAILURES + (ArithmeticError,) as error:
            # CLI collection may catch a local error and reuse this executor in
            # wrap_up. Never leave its once-only restoration flag without a bound.
            self._unknowable_episode('earlier failure records could not be restored (%s)' % type(error).__name__, None)

    def _restore_evidence_records(self):
        try:
            names = sorted((name for name in os.listdir(self.evidence.root) if EVIDENCE_FAILURE_PATTERN.fullmatch(name)), key=lambda name: int(EVIDENCE_FAILURE_PATTERN.fullmatch(name).group(1)))
        except FileNotFoundError:
            return
        except OSError as error:     # not ``glob``, which takes a directory it cannot list for an empty one
            self._note('evidence_failure_not_read', detail=type(error).__name__)
            self._unknowable_episode('the records of earlier failures could not be listed (%s)' % type(error).__name__, None)
            return
        if not names:
            return
        try:
            count = len(self._records())
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            self._note('evidence_failure_not_compared', detail=cleanup_provider.redact(error))
            count = None
        readings = [self._read_evidence_failure(name, count) for name in names]
        passed = max((index for index, (kind, _) in enumerate(readings) if kind == 'passed'), default=-1)
        for kind, document in readings[passed + 1:]:
            if kind == 'foreign':
                continue
            if kind == 'unknown':
                self._unknowable_episode('a record of an earlier failure could not be read (%s)' % document, None)
                return
            observed = session_clock.parse(document['observed_at'])
            age = self._recorded_age(document, observed)
            if age is None:
                self._unknowable_episode('%s, whose age this boot cannot vouch for' % document.get('where'), observed)
                return
            self._open_evidence_episode(age, str(document.get('where')), observed)
            self._report_evidence_failure(self.client)
            return

    def _read_evidence_failure(self, name, count):
        """(kind, what) for one record: ``current`` and its document, ``passed`` (a run was dispatched after it), ``foreign`` (whole, and another session's), or ``unknown`` and why."""
        try:
            text = (self.evidence.root / name).read_text()
        except (OSError, UnicodeError) as error:
            self._note('evidence_failure_unreadable', path=name, detail=type(error).__name__)
            return 'unknown', type(error).__name__
        try:
            document = json.loads(text)
            if not isinstance(document, dict) or document.get('schema') != EVIDENCE_FAILURE_SCHEMA:
                raise ValueError('not an evidence failure record')
            session_clock.parse(document['observed_at'])
        except (TypeError, KeyError, ValueError, RecursionError) as error:
            self._note('evidence_failure_unreadable', path=name, detail=type(error).__name__)
            return 'unknown', 'unparseable'
        if document.get('session_id') != self.session_id or document.get('manifest_sha256') != self.sha:
            self._note('evidence_failure_foreign', path=name)
            return 'foreign', document
        dispatches = document.get('dispatches')
        if count is not None and isinstance(dispatches, int) and not isinstance(dispatches, bool) and dispatches < count:
            return 'passed', document
        return 'current', document

    def _recorded_age(self, document, observed):
        """Seconds since a recorded failure, from the monotonic reading taken with it, on this same boot only. A wall clock that says it is older still counts. None when nothing can say: another or an unknown boot, or no reading kept."""
        boot = document.get('controller_boot_id')
        since = document.get('observed_monotonic_s')
        now = self.monotonic()
        if (not isinstance(boot, str) or boot == session_clock.UNKNOWN_BOOT or boot != self.boot_id() or isinstance(since, bool)
                or not isinstance(since, (int, float)) or not math.isfinite(since) or since > now):
            return None
        return max(now - since, self.wall() - observed)

    def _unknowable_episode(self, where, observed):
        """An episode that may be under way and of no knowable age is over: no transfer starts under it. The registry is told it is the whole grace old, which can only end its episode sooner, and keeps an earlier first failure it already heard."""
        grace = self.manifest['limits']['evidence_recovery_grace_s']
        self._note('evidence_failure_age_unknown', detail=where)
        self._open_evidence_episode(max(grace, self.wall() - observed if observed is not None else 0.0), where + '; its age is unknown, so it is taken as over', observed)
        self._report_evidence_failure(self.client)

    def _transfer_timeout(self):
        """No evidence transfer starts at or past the end of the episode a failure started, and none may outlast it. Stopping and sealing are not transfers, and keep to the work cutoff."""
        self._restore_evidence_episode()
        seconds = self._guest_timeout(self.policy.transfer_timeout_s)
        if self.evidence_episode is None:
            return seconds
        remaining = self.evidence_episode['ends'] - self.monotonic()
        if remaining <= 0:
            raise GuestLost('the evidence recovery episode is over')
        return min(seconds, remaining)

    def _set_aside(self, partial):
        """A new attempt never overwrites an earlier one's bytes. The ``.partial`` it would have replaced keeps a name of its own, and a failure to do that costs this attempt rather than that evidence.

        Bytes already kept under an earlier attempt's name say nothing new, so a transfer that keeps failing the same way inside one bounded episode does not fill this disk with copies of itself.
        """
        if not partial.exists():
            return
        digest = sha256_path(partial)
        for attempt in range(1, 10000):
            aside = partial.with_name('%s.%d' % (partial.name, attempt))
            if not aside.exists():
                publish_new(partial, aside)
                return
            if sha256_path(aside) == digest:
                partial.unlink()
                return
        raise OSError('no free name beside ' + partial.name)

    def _export_role(self, run_id, role, sealed):
        """Through ``.partial`` and SHA256, as the lifecycle contract asks. A file that fails stays partial and is never promoted.

        Everything is fetched first and compared afterwards, so the guard over the comparison is only ever open across this disk's own work and a transfer that dies leaves nothing to answer for.
        """
        target = self._run_dir(run_id) / role
        remote = guest_runner.DEFAULT_ROOT + '/runs/' + run_id + '/' + role + '/'
        wanted = [(item['path'], item['sha256']) for item in sealed['seal']['files']] + [(guest_runner.SEAL, sealed['seal_sha256'])]
        refused = capacity_scorer.seal_reply_problems(self._run_dir(run_id), role, sealed['seal_sha256'], sealed['seal'], self.token, self._expected(run_id))
        if refused:
            self._note('seal_reply_refused', run_id=run_id, role=role, problems=refused)
            self._observe_evidence_failure(run_id, role, guest_runner.SEAL, 'transfer')
            return dict(complete=False, failed=[dict(path=relative, kind='transfer', reason='the reply it would be held to contradicts what is on record') for relative, _ in wanted], files=len(wanted), copied=0)
        self._retain_seal_receipt(run_id, role, sealed['seal_sha256'], sealed['seal'])
        try:
            do_session.make_directory_durable(target, self.session_dir)
        except OSError as error:     # this disk's trouble, which says nothing about the bytes on the host, and must not keep them from being compared
            self._note('role_directory_not_durable', run_id=run_id, role=role, detail=type(error).__name__)
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError:
                self._observe_evidence_failure(run_id, role, role, 'local')
                return dict(complete=False, failed=[dict(path=relative, kind='local', reason=type(error).__name__) for relative, _ in wanted], files=len(wanted), copied=0)
        failed, received = [], []
        for relative, digest in wanted:
            try:
                local = target / relative
                if local.exists() and sha256_path(local) == digest:
                    continue
                local.parent.mkdir(parents=True, exist_ok=True)
                partial = local.with_name(local.name + '.partial')
                seconds = self._transfer_timeout()
                self._set_aside(partial)
                result = self.guests.get(role, remote + relative, str(partial), seconds, self._wait_callback())
                self._note('evidence_transfer', run_id=run_id, role=role, path=relative, returncode=result.returncode, expected_sha256=digest)
                if result.returncode != 0:
                    failed.append(dict(path=relative, kind='transfer', reason=cleanup_provider.redact(result.stderr)))
                    self._observe_evidence_failure(run_id, role, relative, 'transfer')
                else:
                    received.append((relative, digest, local, partial))
            except GuestLost as lost:
                failed.append(dict(path=relative, kind='transfer', reason=cleanup_provider.redact(lost)))
                self._observe_evidence_failure(run_id, role, relative, 'transfer')
            except OSError as error:
                # One file's local failure costs that file. An existing file with other bytes is never overwritten.
                failed.append(dict(path=relative, kind='local', reason=type(error).__name__))
                self._observe_evidence_failure(run_id, role, relative, 'local')
        copied = self._compare_received(run_id, role, received, failed) if received else 0
        if failed:     # a comparison is the first anyone can know of a digest mismatch, and of a guard that could not be had
            self._observe_evidence_failure(run_id, role, failed[0]['path'], failed[0]['kind'])
        return dict(complete=not failed, failed=failed, files=len(wanted), copied=copied)

    def _compare_received(self, run_id, role, received, failed):
        """Each transferred file against its digest, under one guard. Returns how many were promoted. With no guard nothing is compared, so nothing can be found and then forgotten: the bytes stay in ``.partial``, unjudged, for a later attempt."""
        validation = self._begin_validation(run_id, role)
        if validation is None:
            failed.extend(dict(path=relative, kind='local', reason='no validation guard could be established') for relative, _, _, _ in received)
            return 0
        copied = 0
        for relative, digest, local, partial in received:
            try:
                if sha256_path(partial) == digest:
                    publish_new(partial, local)
                    copied += 1
                    continue
            except OSError as error:     # nothing was found of these bytes, or they were good and this disk would not take them
                failed.append(dict(path=relative, kind='local', reason=type(error).__name__))
                continue
            try:
                failed.append(self._corrupt_receipt(run_id, role, relative, partial, digest, validation))
            except OSError as error:     # found, and gone from under it
                validation.retained = False
                failed.append(dict(path=relative, kind='local', reason=type(error).__name__))
        self._end_validation(validation)
        return copied

    def _begin_validation(self, run_id, role):
        """On disk, and acknowledged, before any transferred byte is compared. A comparison can find a failure, and the writes that keep that failure share one directory, whose sync can fail. Nothing short of this would let a returning controller tell that comparison from one that never happened. The guard sits outside that directory, so its fate is not theirs.

        It ends when what the comparison found is retained or the registry has acknowledged a stop. If it is still here on a return, the result is unknown and no later comparison can settle it: ``capacity_scorer.stop_records`` reports it as unverified, which holds back successors and any claim, with nothing irreversible said. An operator who has looked removes it.

        Failing to establish one means no comparison. It stops this controller with the session recoverable, since this disk's trouble says nothing about any host. Collecting and recovery return None instead, so that nothing stands between a batch and its cleanup.
        """
        directory = self.session_dir / capacity_scorer.VALIDATION_GUARD_DIR
        document = capacity_scorer.validation_guard(self.session_id, self.sha, run_id, role, self.token, session_clock.iso(self.wall()))
        path = None
        try:
            do_session.make_directory_durable(directory, self.session_dir)
            for attempt in range(1000):
                path = directory / capacity_scorer.validation_guard_name(run_id, role, self.token, attempt)
                if not path.exists():
                    break
            do_session.write_new_durable(path, json.dumps(document, indent=2, sort_keys=True) + '\n')
        except OSError as error:
            self._note('validation_guard_not_established', run_id=run_id, role=role, detail=type(error).__name__)
            if path is not None and not isinstance(error, FileExistsError):
                with contextlib.suppress(OSError):     # no comparison followed it, so it must not say that one may have
                    path.unlink()
            if self.collecting or self.in_recovery:
                return None
            raise BatchStop(STOPPED, DIRECTORY_NOT_DURABLE, 'no comparison of %s of run %s could be guarded: %s' % (role, run_id, type(error).__name__), search.STOPPING[search.INCONCLUSIVE])
        self.failpoint('after_validation_guard')
        return Validation(path)

    def _end_validation(self, validation):
        """Only when what the comparison found is retained. Otherwise the guard stays, for the stop that says it to the registry to end, or for the next controller to refuse on."""
        self.failpoint('before_validation_end')
        if validation.retained:
            self._clear_guard(validation.path)

    def _clear_guard(self, path):
        """A guard that a failed sync or a power cut brings back only refuses again, so this errs the safe way."""
        try:
            path.unlink()
            do_session.make_name_durable(path, self.session_dir)
        except FileNotFoundError:
            pass
        except OSError as error:
            self._note('validation_guard_not_cleared', guard=path.name, detail=type(error).__name__)

    def _clear_guards_of(self, run_id):
        """The registry has acknowledged a stop for this run, which says more than any comparison could have, and it cannot be walked past."""
        try:
            paths = capacity_scorer.validation_guards(self._run_dir(run_id))
        except OSError as error:
            self._note('validation_guard_not_cleared', run_id=run_id, detail=type(error).__name__)
            return
        for path in paths:
            self._clear_guard(path)

    def _retain_seal_receipt(self, run_id, role, seal_sha256, seal=None):
        """What a guest's own reply said this role sealed, on disk before any byte of it is judged, so a mismatch found later is held to something older than itself.

        ``seal`` is the sealed document when the reply carried it or its bytes have passed their hash: a status reply only names the digest. A reply of another run or of no shape makes no receipt, and an observation with no receipt proves nothing.
        Failing to keep this never stops the transfer. It only means that a crash from here on leaves an observation that refuses instead of one that replays.
        """
        files = capacity_scorer.seal_inventory(seal, run_id, role)
        if not capacity_scorer.is_digest(seal_sha256) or (seal is not None and files is None):
            self._note('seal_receipt_not_retained', run_id=run_id, role=role, detail='its reply cannot be held to this run')
            return
        path = self._run_dir(run_id) / capacity_scorer.seal_receipt_name(self.token, role, seal_sha256, files)
        try:
            if not path.exists():
                document = capacity_scorer.seal_receipt(self.session_id, self.sha, run_id, role, seal_sha256, files, self.token, session_clock.iso(self.wall()))
                self._write_durable(path, json.dumps(document, indent=2, sort_keys=True) + '\n')
        except OSError as error:
            self._note('seal_receipt_not_retained', run_id=run_id, role=role, detail=type(error).__name__)

    def _corrupt_receipt(self, run_id, role, relative, source, expected, validation):
        """Bytes failed their hash, and from here on no later transfer may unsay it. Each step is on disk before the next begins, and each crash between them leaves something ``capacity_scorer.stop_records`` reads before any recovery or admission:

          0. the seal receipt that says what ``expected`` was, already written by the caller before this transfer began. Without it the observation below only has its own word, and refuses
          1. the observation, naming this run and both hashes. Nothing is on disk but a ``.writing`` file until it is whole, so a crash here is an interrupted write, or nothing at all
          2. the bytes, under a name no later transfer writes to, keyed by their hash. A crash before they land leaves an observation short of them, which refuses as unverified
          3. the caller's outcome or terminal fact, and then the registry. A crash before those leaves an observation with its bytes, which is a fact in its own right and is replayed

        Failing to keep any of it never stops the rest: the receipt still goes up with both hashes, this controller holds to what it knows, and cleanup is unaffected. It does leave ``validation`` open: the guard is what says this was found when a power cut takes what could not be kept.

        A name already here may be what an earlier failed sync left, so it is committed again before it counts as kept.
        """
        actual = sha256_path(source)
        receipt = dict(path=relative, kind='corrupt', reason='hash mismatch', expected_sha256=expected, actual_sha256=actual, retained_as=None)
        run_dir = self._run_dir(run_id)
        observation = run_dir / capacity_scorer.corrupt_observation_name(self.token, role, relative, actual)
        try:
            if observation.exists():
                do_session.make_name_durable(observation, self.session_dir)
            else:
                document = capacity_scorer.corrupt_observation(self.session_id, self.sha, run_id, role, relative, expected, actual, self.token, session_clock.iso(self.wall()))
                self._write_durable(observation, json.dumps(document, indent=2, sort_keys=True) + '\n')
        except OSError as error:
            validation.retained = False
            self._note('corrupt_observation_not_retained', run_id=run_id, role=role, path=relative, detail=type(error).__name__)
        self.failpoint('after_corrupt_observation')
        name = capacity_scorer.corrupt_evidence_name(role, relative, actual)
        target = run_dir / name
        try:
            if target.exists():
                receipt['retained_as'] = name
                do_session.make_name_durable(target, self.session_dir)
            else:
                self._write_durable_bytes(target, pathlib.Path(source).read_bytes())
                receipt['retained_as'] = name
        except OSError as error:     # the hashes still say what was found
            validation.retained = False
            self._note('corrupt_bytes_not_retained', run_id=run_id, role=role, path=relative, detail=type(error).__name__)
        self.failpoint('after_corrupt_bytes')
        return receipt

    def _write_execution(self, context, name, writer='run'):
        """The boundary between running and scoring: what happened, bound by hash. Create-only, like every run file.

        ``writer`` says whose view this is: the controller that watched the run, or one that came back and saw only what was left.
        """
        ledgers = {role: self._ledger_without(context.ledgers.get(role), context.trial.run_id) for role in ROLES}
        problems = dict(context.problems)
        if context.plans and set(context.plans) == set(ROLES):
            found = run_checks.execution_problems(context.plans, context.summaries, context.sealed, ledgers, self.require_counters)
            for kind, items in found.items():
                problems[kind] = list(problems.get(kind, [])) + items
        hard = {kind: [item for item in items if item not in context.uncertain] for kind, items in context.problems.items()}
        document = dict(schema='omega.do-session.run-execution/1', session_id=self.session_id, manifest_sha256=self.sha, run_id=context.trial.run_id, trial=context.trial.to_dict(),
                        writer=writer, fencing_token=self.token, grant=context.grant, demonstrated_problems=hard, uncertain=list(context.uncertain), carried_from=context.carried,
                        demonstrated_outcome=context.demonstrated, plan_digests={role: run_plan.plan_digest(plan) for role, plan in context.plans.items()},
                        launched=context.launched, interrupted=context.interrupted, problems=problems, runner_sha256=self.runner_sha256,
                        roles={role: dict(identity=dict(supervisor=summary.get('supervisor'), processes=summary.get('processes'), invocation_id=summary.get('invocation_id')),
                                          result=summary.get('result'), socket=summary.get('socket'), sampler=summary.get('sampler'), seal_sha256=summary.get('seal_sha256'))
                               for role, summary in context.summaries.items()},
                        exported=context.exported)
        path = self._run_dir(context.trial.run_id) / name
        text = json.dumps(document, indent=2, sort_keys=True) + '\n'
        if manifest_mod.scan_for_secrets(document):
            raise RunAborted(run_checks.INFRASTRUCTURE, 'the execution record held a credential value and was not written')
        self._write_durable(path, text)
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        return dict(document=document, sha256=digest, ref='runs/%s/%s#sha256:%s' % (context.trial.run_id, name, digest), path=path)

    @staticmethod
    def _settled_verdict(problems, interrupted):
        """What execution facts alone decide, with no scorer. ``None`` means only a scorer could say more."""
        if problems.get(NOT_LAUNCHED):
            return dict(outcome=search.INCOMPLETE, reasons=problems[NOT_LAUNCHED], scored=False)
        if interrupted and not problems.get(run_checks.INFRASTRUCTURE):
            return dict(outcome=search.INCOMPLETE, reasons=[interrupted], scored=False)
        settled = run_checks.disposition(problems)
        return None if settled['scorable'] else dict(outcome=settled['outcome'], reasons=settled['reasons'], scored=False)

    def _classify(self, context, execution):
        problems = execution['document']['problems']
        proof = self._window_proof(context, execution)
        verdict = self._settled_verdict(problems, context.interrupted)
        if verdict is not None:
            return verdict
        settled = run_checks.disposition(problems)
        answer = self._score(context, execution, proof)
        self.failpoint('after_score_retained')
        return run_checks.apply_scorer(settled, answer, proof)

    def _window_proof(self, context, execution):
        """Whether the sealed files prove the common interval. Create-only and computed once: the bytes it read cannot change, so a returning controller reuses it.

        A prover that fails proves nothing, which is inconclusive. It never stops the path to the outcome commit.
        """
        if self.window_prover is None:
            return None
        run_id = context.trial.run_id
        path = self._run_dir(run_id) / 'window-proof.json'
        retained = measurement_window.load_json(path)[0]
        if isinstance(retained, dict) and retained.get('run_id') == run_id and not capacity_scorer.proof_shape_problems(retained):
            return retained
        if path.exists():
            return dict(schema=measurement_window.PROOF_SCHEMA, run_id=run_id, status=measurement_window.INCONCLUSIVE, reasons=[dict(code='proof_unreadable', category=measurement_window.EVIDENCE, detail='window-proof.json')])
        problems = self._frozen_source_problems()
        if problems:
            # Not retained: a proof made by code nobody froze must not be there for the frozen controller to reuse.
            return dict(schema=measurement_window.PROOF_SCHEMA, run_id=run_id, status=measurement_window.INCONCLUSIVE, reasons=[dict(code='prover_failed', category=measurement_window.EVIDENCE, detail='; '.join(problems))])
        roles = execution['document'].get('roles') or {}
        identities = {role: (view.get('identity') or {}).get('processes') or {} for role, view in roles.items()}
        brackets = {label: guest_runner.read_json(self._run_dir(run_id) / ('clock-%s.json' % label)) for label in ('before', 'after')}
        prior = {}
        for role, ledger in context.ledgers.items():
            processes, inodes, _ = run_checks.prior_identities(self._ledger_without(ledger, run_id))
            prior[role] = dict(processes=processes, inodes=inodes)
        try:
            proof = self.window_prover(self._run_dir(run_id), context.trial.to_dict(), self.manifest['workload'], identities, brackets, telemetry_schema=self.manifest.get('telemetry_schema') or {},
                                       require_counters=self.require_counters, prior=prior)
            if manifest_mod.scan_for_secrets(proof):
                raise ValueError('the proof held a credential value')
        except Exception as error:     # a defect in a parser or a surprising file: the run still needs its outcome committed
            proof = dict(schema=measurement_window.PROOF_SCHEMA, run_id=run_id, status=measurement_window.INCONCLUSIVE, reasons=[dict(code='prover_failed', category=measurement_window.EVIDENCE, detail=type(error).__name__)])
        try:
            self._write_durable(path, json.dumps(proof, indent=2, sort_keys=True, default=sorted) + '\n')
        except OSError as error:
            self._note('window_proof_not_retained', run_id=run_id, detail=type(error).__name__)
        return proof

    def _evidence_for_scorer(self, context, execution, proof=None):
        """Everything a scorer may read: verified local files, the sealed execution facts and the window proof. Nothing live."""
        path = self._run_dir(context.trial.run_id) / 'window-proof.json'
        return dict(run_id=context.trial.run_id, session_id=self.session_id, manifest_sha256=self.sha, controller_sha=self._controller_sha(), trial=context.trial.to_dict(), root=str(self._run_dir(context.trial.run_id)), execution=execution['document'],
                    execution_sha256=execution['sha256'], execution_ref=execution['ref'], window_proof=proof, window_proof_sha256=sha256_path(path) if path.exists() else None,
                    workload=self.manifest.get('workload'), telemetry_schema=self.manifest.get('telemetry_schema'))

    def _score(self, context, execution, proof):
        """The scorer's answer, retained before anything acts on it. Create-only and computed once, so a returning controller reads the verdict this one reached.

        Every new decision is made here, by whichever path got here, so here is where the frozen revision is enforced. A retained score was made under it and is only read. Without a scorer
        a run establishes nothing. A scorer that breaks is inconclusive, like a prover that breaks, and never stops the path to the outcome commit.
        """
        if self.scorer is None:
            return None
        run_id = context.trial.run_id
        retained = self._retained_score(context, execution)
        if retained is not None:
            return retained
        problems = self._frozen_source_problems()
        if problems:
            self._note('scoring_refused', run_id=run_id, detail='; '.join(problems))
            return dict(outcome=search.INCONCLUSIVE, evidence_ref=execution['ref'], scorer='capacity_scorer', reasons=['nothing was scored, because this controller is not the frozen revision: ' + '; '.join(problems)], source_refused=True)
        try:
            answer = self.scorer(self._evidence_for_scorer(context, execution, proof))
        except Exception as error:     # a defect in a parser or a surprising file: the run still needs its outcome committed
            self._note('scorer_failed', run_id=run_id, detail=type(error).__name__)
            return dict(outcome=search.INCONCLUSIVE, evidence_ref=execution['ref'], scorer='capacity_scorer', reasons=['the scorer failed: ' + type(error).__name__])
        document = answer.get('score') if isinstance(answer, dict) else None
        if document is None:
            return answer
        answer = {key: value for key, value in answer.items() if key != 'score'}
        if manifest_mod.scan_for_secrets(document):
            return dict(answer, outcome=search.INCONCLUSIVE, generator_failure_attributed_to_server=False, reasons=['the score held a credential value and was not retained'])
        document = capacity_scorer.seal(document)
        text = capacity_scorer.canonical(document)
        run_dir = self._run_dir(run_id)
        try:
            self._write_durable(run_dir / capacity_report.SCORE_FILE, text)
        except FileExistsError:
            return self._retained_score(context, execution) or dict(answer, outcome=search.INCONCLUSIVE, generator_failure_attributed_to_server=False, reasons=['a retained score could not be read back'])
        except OSError as error:
            self._note('score_not_retained', run_id=run_id, detail=type(error).__name__)
            return dict(answer, outcome=search.INCONCLUSIVE, generator_failure_attributed_to_server=False, reasons=['the score could not be retained: ' + type(error).__name__])
        self._retain_run_report(run_id, document)
        return dict(answer, evidence_ref=self._score_ref(run_id, text))

    def _retain_run_report(self, run_id, document):
        """Only a rendering of a retained decision, so losing it costs a convenience and decides nothing."""
        path = self._run_dir(run_id) / capacity_report.RUN_REPORT_FILE
        try:
            if not path.exists():
                do_session.write_new(path, capacity_report.render_run(document))
        except (OSError, KeyError, TypeError, ValueError) as error:
            self._note('run_report_not_retained', run_id=run_id, detail=type(error).__name__)

    @staticmethod
    def _score_ref(run_id, text):
        return 'runs/%s/%s#sha256:%s' % (run_id, capacity_report.SCORE_FILE, hashlib.sha256(text.encode('utf-8')).hexdigest())

    def _controller_sha(self):
        return (self.manifest.get('source') or {}).get('controller_sha')

    def _retained_expectation(self, context):
        return capacity_scorer.retained_expectation(self._run_dir(context.trial.run_id), context.trial.to_dict(), self.session_id, self.sha, self._controller_sha())

    def _retained_score(self, context, execution):
        """The answer a retained score stands for, once it is shown to be this run's own. Read and never recomputed, so it survives a host going away and a controller other than the frozen one.

        A score that cannot be shown to be this run's own is refused, with the hash of the refused bytes on record, and never replaced. It proves nothing either way, so it is inconclusive.
        """
        run_id = context.trial.run_id
        path = self._run_dir(run_id) / capacity_report.SCORE_FILE
        if not path.exists():
            return None
        document, problems = capacity_scorer.bound_score(path, self._retained_expectation(context))
        if problems or document.get('outcome') not in run_checks.SCORER_OUTCOMES:
            refused = capacity_scorer.file_sha256(path)     # the file may be anything at all, and a read that fails is one more reason to refuse it
            self._note('retained_score_refused', run_id=run_id, sha256=refused, problems=problems[:5])
            return dict(outcome=search.INCONCLUSIVE, evidence_ref=execution['ref'], scorer='capacity_scorer', reasons=['the retained score was refused and nothing was recomputed: ' + '; '.join(problems[:5] or ['its outcome is unknown']), 'the refused file has sha256 %s' % refused], retained_refused=True)
        self._retain_run_report(run_id, document)
        return dict(outcome=document['outcome'], evidence_ref=self._score_ref(run_id, path.read_text()), scorer=document.get('scorer'), reasons=list(document.get('reasons') or ()),
                    generator_failure_attributed_to_server=document['outcome'] == search.FAIL)

    def _retained_classification(self, context):
        """(verdict, refused reasons). A classification is the last thing written before the commit, so it is reused rather than reached again, once it is shown to be this run's own."""
        path = self._run_dir(context.trial.run_id) / 'classification.json'
        if not path.exists():
            return None, None
        document = measurement_window.load_json(path)[0]
        problems = capacity_scorer.classification_problems(document, self._retained_expectation(context), require_score=self.scorer is capacity_scorer.score)
        if problems:
            refused = capacity_scorer.file_sha256(path)
            self._note('retained_classification_refused', run_id=context.trial.run_id, sha256=refused, problems=problems[:5])
            return None, ['the retained classification was refused and nothing was recomputed: ' + '; '.join(problems[:5]), 'the refused file has sha256 %s' % refused]
        return document['verdict'], None

    def _commit_outcome(self, context, verdict):
        run_id = context.trial.run_id
        document = dict(schema='omega.do-session.run-classification/1', run_id=run_id, verdict=verdict)
        if manifest_mod.scan_for_secrets(document):
            document = dict(document, verdict=dict(outcome=search.INCONCLUSIVE, reasons=['the classification held a credential value and was replaced'], scored=False))
            verdict = document['verdict']
        text = json.dumps(document, indent=2, sort_keys=True) + '\n'
        name = 'classification.json'
        attempt = 0
        while (self._run_dir(run_id) / name).exists():      # only ever a refused one: it stays as it is, and the outcome's hash says which file decided
            attempt += 1
            name = 'classification-reconciled-%04d-%d.json' % (self.token, attempt)
        self._write_durable(self._run_dir(run_id) / name, text)
        reference = 'runs/%s/%s#sha256:%s' % (run_id, name, hashlib.sha256(text.encode('utf-8')).hexdigest())
        self.failpoint('before_outcome_commit')
        self._record_outcome(run_id, verdict['outcome'], reference)
        self.failpoint('after_outcome_commit')
        self._sync_planner_journal()
        self.failpoint('after_journal_mirror')
        self.outcomes.append(dict(run_id=run_id, outcome=verdict['outcome'], reasons=verdict.get('reasons')))

    def _record_outcome(self, run_id, outcome, reference):
        try:
            self.client.mutate('record_run_outcome', 'outcome:%s:%s:%d' % (self.session_id, run_id, self.token), session_id=self.session_id, run_id=run_id, outcome=outcome,
                               fencing_token=self.token, evidence_ref=reference)
        except registry_client.RegistryRejected as rejection:
            if rejection.code in STALE_CODES:
                raise ControlLost(rejection.code, rejection.message)
            if rejection.code != 'outcome_recorded':
                raise
            return
        if outcome in search.STOPPING:
            self._clear_guards_of(run_id)

    # ---- coming back after an interruption ---------------------------------------------------

    def reconcile(self, reason='controller_replaced'):
        """Stop and preserve whatever the last controller left, and classify each unfinished run from what it left.

        No run is restarted or continued. A run with no proof of its result is INCOMPLETE, and its dependent path stays stopped.
        Returns the host problems found, for the caller to judge.
        """
        records = self._records()
        self._restore_evidence_episode()
        lost = [row['run_id'] for row in records if not self._run_dir(row['run_id']).is_dir()]
        if lost and self.collecting:
            self._note('run_directories_lost', run_ids=lost)     # nothing more runs either way, and whatever is still running must still be stopped
        elif lost:
            # Each of these names went durably onto disk before its run was dispatched, so no crash took it, and whatever it held may have said a run failed. Making it again would make that impossible to see.
            raise BatchStop(STOPPED, RUN_DIRECTORY_LOST, 'the directories of dispatched runs are gone, with whatever they held: %s' % ', '.join(lost), search.STOPPING[search.INCONCLUSIVE])
        unfinished = [r for r in records if r['outcome'] is None]
        known = {r['run_id'] for r in records}
        problems = []
        inventories = {}
        for role in ROLES:
            try:
                inventories[role] = self._runner(role, 'inspect')
            except GuestLost as lost:
                problems.append('%s could not be inspected: %s' % (role, cleanup_provider.redact(lost)))
        for role, view in inventories.items():
            for entry in view.get('runs') or []:
                if entry.get('run_id') not in known:
                    # Selected and started by nobody we recorded: it still must not run on, and it is never ours to claim.
                    self._retire_unknown(role, entry, reason)
                    problems.append('%s holds run %s that the registry never dispatched' % (role, entry.get('run_id')))
        if 'game' in inventories:
            # A smoke the last controller never got to stop. Its own lifetime would end it anyway, and this frees the port now.
            self._stop_smoke(['--smoke-id', 'retire-%d' % self.token])
        for row in unfinished:
            self._reconcile_run(row, reason, inventories)
        self._settle_committed_runs(records, inventories)
        self._sync_planner_journal()
        return problems

    def _settle_committed_runs(self, records, inventories):
        """An outcome is immutable once committed, and a failure found after it still stops what depends on it. Facts already on record count, and so do the bytes an advancing outcome stood on.

        A file that cannot be fetched now says nothing, so it stays a note and costs a committed decision nothing.
        """
        self._replay_retained_stops(records)
        self.settling = not self.collecting
        try:
            for row in records:
                if row['outcome'] not in search.ADVANCING:
                    continue
                run_id = row['run_id']
                for role in inventories:
                    try:
                        if self._role_inventory(run_id, role)['status'] not in ('verified', 'never_created') and not self._recover_role(run_id, role, self._quiet_keepalive):
                            self._note('committed_evidence_unverified', run_id=run_id, role=role)
                    except LOCAL_FAILURES as error:     # a surprising seal on one committed run must not cost the return, and it proves nothing about what the run decided
                        self._note('committed_evidence_unverified', run_id=run_id, role=role, detail=type(error).__name__)
        finally:
            self.settling = False

    def _expected(self, run_id):
        return dict(session_id=self.session_id, manifest_sha256=self.sha, run_id=run_id, current_token=self.token)

    def _stop_records(self, run_id):
        return capacity_scorer.stop_records(self._run_dir(run_id), self._expected(run_id))

    def _unresolved_validations(self, run_id):
        return [item for item in self._stop_records(run_id)[1] if capacity_scorer.is_validation_guard(item)]

    def _replay_retained_stops(self, records):
        """Tells the registry of every stop fact this run directory holds beside an outcome that does not itself stop, so a fact a crash left written down and unheard is finished here. Returns what could not be held to this run.

        A run with no outcome yet is left for ``reconcile`` to decide. All that can still be on record once that has had its turn is what it refused to decide past, and that holds everything back too.
        """
        unverified = []
        for row in records:
            if row['outcome'] in search.STOPPING:
                continue
            run_id = row['run_id']
            facts, foreign = self._stop_records(run_id)
            unverified += [dict(item, run_id=run_id) for item in foreign]
            if row['outcome'] is None:
                continue
            for fact in facts:
                self._record_terminal_fact(run_id, fact['outcome'], 'run %s holds %s beside its committed %s: %s' % (run_id, fact['record'], row['outcome'], '; '.join(str(item) for item in fact['details'])[:400]), fact['record'])
        for item in unverified:
            self._note('stop_record_unverified', run_id=item['run_id'], record=item['record'], sha256=item['sha256'], problems=item['problems'])
        return unverified

    def _retain_terminal_fact(self, run_id, role, failed):
        """Corrupt bytes found for a run whose outcome is already committed. Written down first, so a crash before the registry hears of it leaves the next controller to finish the job."""
        for attempt in range(100):
            name = 'terminal-fact-%04d-%d.json' % (self.token, attempt)
            if not (self._run_dir(run_id) / name).exists():
                break
        details = ['%s evidence was not fully exported: %s' % (role, failed)]
        document = dict(schema=capacity_scorer.TERMINAL_FACT_SCHEMA, session_id=self.session_id, manifest_sha256=self.sha, run_id=run_id, role=role, outcome=search.INFRASTRUCTURE_FAILURE, details=details, fencing_token=self.token, found_at=session_clock.iso(self.wall()),
                        receipts=[item for item in failed if item.get('kind') == 'corrupt'])
        try:
            self._write_durable(self._run_dir(run_id) / name, json.dumps(document, indent=2, sort_keys=True) + '\n')
        except OSError as error:     # this disk's trouble must not keep the session from hearing of it
            self._note('terminal_fact_not_retained', run_id=run_id, detail=type(error).__name__)
        self.failpoint('after_terminal_fact')
        self._record_terminal_fact(run_id, search.INFRASTRUCTURE_FAILURE, 'run %s: %s' % (run_id, details[0]), name)

    def _record_terminal_fact(self, run_id, outcome, detail, record):
        """The run keeps its outcome, and the session stops. It must survive this process, so a resume cannot walk past it. Whether the registry heard is kept, and ``_require_no_open_stop`` holds all further work to it."""
        key = (run_id, record)
        if key in self.stops_heard or key in self.stops_unheard:
            return
        self._note('terminal_fact', run_id=run_id, outcome=outcome, detail=detail)
        digest = capacity_scorer.file_sha256(self._run_dir(run_id) / record)
        self.stops_unheard[key] = dict(outcome=outcome, detail=detail, evidence_ref='runs/%s/%s%s' % (run_id, record, '#sha256:' + digest if digest else ''))
        self._send_stop(key)

    def _send_stop(self, key):
        """The same request each time: an acknowledgement lost on the way back is replayed by the registry, and a stop it never received is applied."""
        pending = self.stops_unheard[key]
        try:
            self.client.mutate('record_batch_stop', 'stop:%s:%s:%s:%d' % (self.session_id, key[0], key[1], self.token), session_id=self.session_id, outcome=pending['outcome'], fencing_token=self.token, detail=pending['detail'], evidence_ref=pending['evidence_ref'])
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            pending['code'] = getattr(error, 'code', 'registry_unavailable')
            self._note('batch_stop_unrecorded', code=pending['code'], detail=cleanup_provider.redact(error))
            return False
        del self.stops_unheard[key]
        self.stops_heard.add(key)
        self._clear_guards_of(key[0])
        return True

    def _require_no_open_stop(self):
        """Nothing more runs, and no resume stands, past a stop fact this controller knows of. Failing to tell the registry is not permission to carry on, and neither is the registry's silence.

        Asked again here so that a registry back from a moment's trouble hears of it now. Each fact stays in its file for the next controller, whose first look replays it before any work, and every path to cleanup is unaffected.
        An unverifiable record stops this controller too, without an irreversible word to the registry: it is not this session's demonstrated failure, and an operator can look at it.
        """
        unverified = self._replay_retained_stops(self._records())
        for key in list(self.stops_unheard):
            self._send_stop(key)
        if self.stops_unheard:
            (run_id, record), pending = next(iter(self.stops_unheard.items()))
            detail = 'run %s holds a stop fact the registry has not acknowledged (%s): %s' % (run_id, record, pending['detail'])
            if pending.get('code') in STALE_CODES:
                raise ControlLost(pending['code'], detail)
            raise BatchStop(STOPPED, TERMINAL_FACT_UNACKNOWLEDGED, detail, search.STOPPING[pending['outcome']])
        status = self._status()
        if status['terminal_failure'] is not None and status['cleanup']['requested_at'] is None:
            raise BatchStop(STOPPED, 'terminal_failure', status['terminal_failure'], search.STOPPING[status['terminal_failure']])
        if unverified:
            raise BatchStop(STOPPED, STOP_RECORD_UNVERIFIED, '; '.join('%s of run %s: %s' % (item['record'], item['run_id'], '; '.join(item['problems'])) for item in unverified)[:800], search.STOPPING[search.INCONCLUSIVE])

    def _retire_unknown(self, role, entry, reason):
        run_id = entry['run_id']
        try:
            self._runner(role, 'stop', '--run-id', run_id, '--role', role, '--token', self.token, '--reason', reason, on_wait=self._quiet_keepalive)
            self._runner(role, 'seal', '--run-id', run_id, '--role', role, '--token', self.token, '--interrupted', reason, on_wait=self._quiet_keepalive)
        except GuestLost as lost:
            self._note('unknown_run_not_retired', role=role, run_id=run_id, detail=cleanup_provider.redact(lost))

    def _reconcile_run(self, row, reason, inventories):
        trial = search.trial_from_dict(row['trial'])
        run_dir = self._run_dir(trial.run_id)
        try:
            do_session.make_directory_durable(run_dir, self.session_dir)
        except OSError as error:
            if not self.collecting:
                raise
            self._note('run_directory_not_durable', run_id=trial.run_id, detail=type(error).__name__)
        grant = dict(launch_by=row['launch_by'], must_stop_by=row['must_stop_by'], interrupted_reason=row['interrupted_reason'])
        now = self.monotonic()
        context = RunContext(trial, grant, now, now, now, interrupted=row['interrupted_reason'] or reason)
        self._carry_retained_record(context, run_dir)
        reachable = True
        for role in ROLES:
            plan_path = run_dir / ('plan-%s.json' % role)
            if plan_path.exists():
                context.plans[role] = json.loads(plan_path.read_text())
            if role not in inventories:
                reachable = False
                continue
            context.ledgers[role] = inventories[role].get('ledger') or []
            if any(entry.get('run_id') == trial.run_id and entry.get('role') == role for entry in inventories[role].get('runs') or []):
                self._reconcile_role(context, role, reason)
        boots = {role: self._expected_boot(role) for role in ROLES} if self.report else {}
        shown = run_checks.interrupted_outcome(context.plans, context.summaries, boots)
        if not self.collecting and shown is None and self._stop_fact(context, self._retained_settled(context)) is None and self._unresolved_validations(trial.run_id):
            # Stopped and sealed, so nothing is left running. A verdict made now would be immutable, and could only rest on a later look at bytes an unfinished comparison may have condemned. ``_require_no_open_stop`` holds everything else back.
            self._note('run_held_for_unresolved_validation', run_id=trial.run_id)
            return
        if self.window_prover is not None and context.plans and reachable and not (run_dir / 'clock-after.json').exists():
            self._retain_bracket(trial.run_id, 'after', self._clock_bracket('after'))
        self._export(context)
        # Create-only: each writer's view is kept, in token order, and the glob above reads them all.
        name = 'execution.json'
        attempt = 0
        while (run_dir / name).exists():
            attempt += 1
            name = 'execution-reconciled-%04d-%d.json' % (self.token, attempt)
        context.demonstrated = run_checks.interrupted_outcome(context.plans, context.summaries, boots) or context.demonstrated
        execution = self._write_execution(context, name, writer='reconcile')
        self.failpoint('after_reconcile_record')
        if set(context.sealed) == set(ROLES):
            self._safe_progress(trial.run_id, 'sealed', execution['ref'])
        verdict = self._interrupted_verdict(context, execution, reachable)
        self._commit_interrupted(context, verdict, execution)

    def _carry_retained_record(self, context, run_dir):
        """What any earlier generation wrote down as demonstrated stays true. A second look at a host cannot unsay it.

        Records exist per generation, whichever controller wrote them: a ``run`` writer's problems are what it was about to decide on, and
        a ``reconcile`` writer's hard facts are kept apart from what it merely could not reach. Contact uncertainty is about that moment and
        is not carried, so a later generation that reaches the host can settle it. A record that can no longer be read proves nothing either
        way, so it blocks any claim that needs it.
        """
        for path in sorted(run_dir.glob('execution*.json'), key=lambda item: (item.name != 'execution.json', item.name)):
            record, problem = measurement_window.load_json(path)
            if problem or capacity_scorer.execution_record_problems(record):
                context.uncertain.append('earlier record %s could not be read' % path.name)
                continue
            if (record.get('session_id'), record.get('manifest_sha256'), record.get('run_id')) != (self.session_id, self.sha, context.trial.run_id):
                context.uncertain.append('earlier record %s is not this run\'s' % path.name)     # nothing it says is carried, and ``_require_no_open_stop`` holds what it claims against any more work
                continue
            record, unsupported = capacity_scorer.supported_execution(run_dir, record, self._expected(context.trial.run_id))
            if unsupported:
                context.uncertain.append('earlier record %s tells of corrupt bytes that what is on record does not support' % path.name)     # ``_require_no_open_stop`` holds it against any more work, and only what else it says is carried
            if record.get('writer') == 'run':
                context.retained_record = record
                carried = record['problems']
            else:
                carried = record.get('demonstrated_problems') or {}
                context.demonstrated = context.demonstrated or record.get('demonstrated_outcome')
            kept = {kind: [item for item in items if item not in context.problems.get(kind, [])] for kind, items in carried.items() if items}
            for kind, items in kept.items():
                context.problems.setdefault(kind, [])
                context.problems[kind] += items
            if any(kept.values()) or record.get('demonstrated_outcome'):
                context.carried.append(dict(record=path.name, sha256=sha256_path(path), writer=record.get('writer'), fencing_token=record.get('fencing_token'), problems=kept,
                                            demonstrated_outcome=record.get('demonstrated_outcome')))
        self._carry_retained_stops(context)

    def _carry_retained_stops(self, context):
        """A stop fact outside the execution records, such as corrupt bytes a controller wrote down and died before saying more about, is demonstrated like any other. This run has no outcome yet, so it can still take this one. What cannot be held to this run is left to ``_require_no_open_stop``, and costs the run nothing."""
        facts, _ = self._stop_records(context.trial.run_id)
        for fact in facts:
            if not fact['record'].startswith('execution'):
                context.demonstrated = context.demonstrated or dict(outcome=fact['outcome'], reasons=list(fact['details']))

    def _reconcile_role(self, context, role, reason):
        run_id = context.trial.run_id
        try:
            stopped = self._runner(role, 'stop', '--run-id', run_id, '--role', role, '--token', self.token, '--reason', reason, '--wait-s', self.policy.stop_wait_s,
                                   timeout_s=self.policy.stop_wait_s + self.policy.guest_step_timeout_s, on_wait=self._quiet_keepalive)
            if stopped.get('ok') is True:
                context.summaries[role] = stopped
        except GuestLost as lost:
            self._note_uncertain(context, '%s could not be stopped: %s' % (role, cleanup_provider.redact(lost)))
            return
        self._seal_role(context, role)

    def _retained_settled(self, context):
        """Exactly what the controller that wrote the retained record would have decided next, had it not died first."""
        if context.retained_record is None:
            return None
        return self._settled_verdict(context.retained_record.get('problems') or {}, context.retained_record.get('interrupted'))

    def _stop_fact(self, context, settled):
        """A stop fact that any generation or this return demonstrated, or None. What a host only failed to answer is not one, so a healthy retained decision outlives an unreachable host."""
        if context.demonstrated is not None:
            return dict(context.demonstrated, scored=False)
        if settled is not None and settled['outcome'] in search.STOPPING:
            return settled
        if ((context.retained_record or {}).get('problems') or {}).get(NOT_LAUNCHED):
            return None     # nothing ran, so all that is on record is what a start that never happened could not show
        definite = [p for p in context.problems[run_checks.INFRASTRUCTURE] if p not in context.uncertain]
        return dict(outcome=search.INFRASTRUCTURE_FAILURE, reasons=definite, scored=False) if definite else None

    def _decisions_on_record(self, run_id):
        """What this run's retained decision files said, by file and hash. They stay on disk as they were, as history."""
        found = []
        for name in ('classification.json', capacity_report.SCORE_FILE):
            path = self._run_dir(run_id) / name
            if path.exists():
                document = measurement_window.load_json(path)[0] or {}
                verdict = document.get('verdict') if isinstance(document.get('verdict'), dict) else {}
                outcome = verdict.get('outcome') if name == 'classification.json' else document.get('outcome')
                found.append(dict(file=name, sha256=capacity_scorer.file_sha256(path), outcome=outcome if isinstance(outcome, str) else None))
        return found

    def _interrupted_verdict(self, context, execution, reachable):
        """A crash just before the commit keeps the verdict already reached, and one earlier keeps the facts already written down.

        A stop fact comes first, from every generation of records and from this return, whatever an earlier decision says: until an outcome is committed it is not settled, and an intact retained decision
        must not authorize more work past a failure that is on record. That decision's files stay as they were, as history, and the new verdict names them. INCOMPLETE is for what really is unknown: a run that
        was cut short, or that could not be reached. It never replaces a failure that was demonstrated, with or without a scorer.
        """
        retained, refused = self._retained_classification(context)
        settled = self._retained_settled(context)
        stop = self._stop_fact(context, settled)
        if stop is None:
            unresolved = self._unresolved_validations(context.trial.run_id)     # only ever reached while collecting, when no decision can wait
            stop = dict(outcome=search.INCOMPLETE, reasons=[problem for item in unresolved for problem in item['problems']], scored=False) if unresolved else None
        if stop is not None:
            if retained is not None and retained['outcome'] in search.STOPPING:
                return dict(retained, reused=True)     # a terminal verdict stays what it is, and the fact beside it stays on record
            decisions = [item for item in self._decisions_on_record(context.trial.run_id) if item['outcome'] != stop['outcome']]
            if decisions:
                stop = dict(stop, supersedes=decisions, reasons=list(stop.get('reasons') or ()) + ['%s says %s, and is kept as history: it does not stand beside this failure' % (item['file'], item['outcome']) for item in decisions])
            return stop
        if retained is not None:
            return dict(retained, reused=True)
        if settled is not None:
            return settled
        if refused:
            # Short of a terminal fact, what this run decided is not known, and it must not be decided again from files that already disagree.
            return dict(outcome=search.INCONCLUSIVE, reasons=refused, scored=False)
        if context.retained_record is not None:
            # The score was retained from verified local files, so losing a host now cannot unsay it.
            answer = self._retained_score(context, execution)
            if answer is not None:
                return run_checks.apply_scorer(run_checks.disposition(context.retained_record.get('problems') or {}), answer, self._window_proof(context, execution))
        problems = execution['document']['problems']
        if not reachable or set(context.sealed) != set(ROLES) or not run_checks.finished_naturally(context.plans, context.summaries) or context.uncertain:
            return dict(outcome=search.INCOMPLETE, reasons=['interrupted: ' + str(context.interrupted)] + context.uncertain, scored=False)
        settled = run_checks.disposition(problems)
        if not settled['scorable']:
            return dict(outcome=settled['outcome'], reasons=settled['reasons'], scored=False)
        proof = self._window_proof(context, execution)
        if self.scorer is None:
            return dict(outcome=search.INCOMPLETE, reasons=['the run ended by itself, but nothing has scored it: ' + '; '.join(settled['reasons'])] + run_checks.window_reasons(proof), scored=False)
        answer = self._score(context, execution, proof)
        if isinstance(answer, dict) and answer.get('source_refused'):
            # The measurement is whole and preserved. This controller may stop and collect it, and may not be the one that decides it.
            return dict(outcome=search.INCOMPLETE, reasons=list(answer['reasons']) + list(settled['reasons']) + run_checks.window_reasons(proof), scored=False)
        verdict = run_checks.apply_scorer(settled, answer, proof)
        if not verdict.get('scored'):
            return dict(outcome=search.INCOMPLETE, reasons=verdict['reasons'], scored=False)
        return verdict

    def _commit_interrupted(self, context, verdict, execution):
        run_id = context.trial.run_id
        path = self._run_dir(run_id) / 'classification.json'
        if verdict.get('reused'):
            text = path.read_text()
            reference = 'runs/%s/classification.json#sha256:%s' % (run_id, hashlib.sha256(text.encode('utf-8')).hexdigest())
            self._record_outcome(run_id, verdict['outcome'], reference)
            self.outcomes.append(dict(run_id=run_id, outcome=verdict['outcome'], reasons=verdict.get('reasons'), reused=True))
            return
        self._commit_outcome(context, verdict)

    # ---- explicit resume ---------------------------------------------------------------------

    def resume(self, operator_request_ref, control):
        """Revalidate everything, or refuse. ``control`` is the acquisition this controller just made. Returns the checks."""
        checks = dict(manifest_sha256=self.sha, control_exclusive=False, manifest_unchanged=False, pair_unchanged=False, source_unchanged=False,
                      readiness_revalidated=False, processes_reset=False, headroom_admitted=False, interrupted_preserved=False, next_run_id=None)
        history = dict(requested_at=session_clock.iso(self.wall()), operator_request_ref=operator_request_ref, fencing_token=self.token, checks=checks)
        try:
            self._resume_checks(control, checks)
            self._record_resume(operator_request_ref, checks)
            self.lifecycle_resumed = self.lifecycle_smoke
            history.update(decision='resumed')
            return dict(resumed=True, checks=checks, next_run_id=checks['next_run_id'])
        except ResumeRefused as refused:
            history.update(decision='refused', code=refused.code, detail=refused.detail)
            outcome = dict(resumed=False, code=refused.code, detail=refused.detail, checks=checks)
            if refused.definitive:
                outcome['definitive'] = True
            return outcome
        except registry_client.RegistryRejected as rejection:
            history.update(decision='refused', code=rejection.code, detail=str(rejection.message))
            return dict(resumed=False, code=rejection.code, detail=str(rejection.message), checks=checks)
        except (registry_client.RegistryUnavailable, GuestLost, cleanup_provider.ProviderError, BatchStop, RunAborted, ControlLost, CleanupStarted) as error:
            code = getattr(error, 'code', type(error).__name__)
            history.update(decision='refused', code=code, detail=cleanup_provider.redact(error))
            return dict(resumed=False, code=code, detail=cleanup_provider.redact(error), checks=checks)
        except LOCAL_FAILURES as error:
            history.update(decision='refused', code='controller_failure', detail=type(error).__name__)
            return dict(resumed=False, code='controller_failure', detail=type(error).__name__, checks=checks)
        finally:
            self._note('resume_request', **history)

    def _record_resume(self, operator_request_ref, checks):
        """One request id per fence, so a lost acknowledgment replays the resume this controller made instead of asking for another one.

        The client already retries under that id. One more explicit replay follows a reply that never came, and if that is lost too the outcome is
        unknown: it is reported as such, and nothing here assumes either answer. The registry allows a lifecycle smoke one resume only.
        """
        arguments = dict(session_id=self.session_id, fencing_token=self.token, operator_request_ref=operator_request_ref, checks=checks)
        if not self.lifecycle_smoke:
            return self.client.mutate('record_resume', **arguments)
        request_id = 'resume:%s:%d' % (self.session_id, self.token)
        try:
            return self.client.mutate('record_resume', request_id, **arguments)
        except registry_client.RegistryUnavailable as error:
            self._note('resume_unacknowledged', detail=cleanup_provider.redact(error))
        try:
            return self.client.mutate('record_resume', request_id, **arguments)
        except registry_client.RegistryUnavailable as error:
            raise ResumeRefused(RESUME_UNACKNOWLEDGED, 'the registry did not acknowledge the resume, and whether it was recorded is unknown: ' + cleanup_provider.redact(error))

    def conclude_refused_resume(self, outcome):
        """A lifecycle smoke whose one resume was definitively refused under this controller's own fence cannot go on, so it is collected and handed to deletion now rather than left paused until C.

        Only the refusals that no retry can change qualify. An uncertain, stale or possibly passing condition leaves the session paused as before, with the watchdog still deleting by C.
        A capacity session is never concluded here: its operator chooses between ``resume`` and ``collect``. Returns the wrapped-up result, or None when nothing was done.
        """
        definitive = outcome.get('code') in SMOKE_DEFINITIVE_REFUSALS or outcome.get('definitive') is True
        if not self.lifecycle_smoke or outcome.get('resumed') or not definitive or (outcome.get('checks') or {}).get('control_exclusive') is not True:
            return None
        self._note('lifecycle_smoke_ended', code=outcome.get('code'))
        self.collecting = True
        if not self.prepared:
            try:
                self.prepare()
                self.reconcile('lifecycle_resume_refused')
            except (BatchStop, GuestLost, ControlLost, ResumeRefused, RunAborted, CleanupStarted, ssh_access.HostVerificationFailed, cleanup_provider.ProviderError,
                    registry_client.RegistryRejected, registry_client.RegistryUnavailable) + LOCAL_FAILURES as error:
                self._note('lifecycle_smoke_reconcile_failed', detail=type(error).__name__ + ': ' + cleanup_provider.redact(error))     # the cleanup request below still goes out
        result = BatchResult(STOPPED, search_status='stopped_lifecycle_smoke', code='lifecycle_resume_refused', detail='%s: %s' % (outcome.get('code'), outcome.get('detail')), runs=self.outcomes)
        self.wrap_up(result)
        return result

    def _require_smoke_checkpoint(self, records):
        """The first window's PASS must have been committed by the controller that ran it, before anything interrupted it. A verdict reached later from what was left is kept, and authorizes nothing."""
        first = next((row for row in records if (row.get('trial') or {}).get('ordinal') == 1), None)
        if first is None or first['outcome'] != search.PASS or not first['evidence_ref']:
            raise ResumeRefused('lifecycle_checkpoint_missing', 'the first lifecycle run has no committed PASS')
        if first.get('interrupted_at') is not None:
            raise ResumeRefused('lifecycle_checkpoint_missing', 'the first lifecycle run was interrupted (%s) before its verdict was committed; its evidence is kept and cannot authorize the second window' % first.get('interrupted_reason'))

    def _require_resumable(self, status):
        """What an interruption can never excuse. All of it comes from the registry, none from local files."""
        if status['cleanup']['requested_at'] is not None or status['state'] in (registry.DELETING, registry.CLOSED):
            raise ResumeRefused('cleanup_in_progress', status['cleanup']['reason'] or status['state'])
        if status['terminal_failure'] is not None:
            raise ResumeRefused('terminal_failure', status['terminal_failure'])
        # A revocation still pending takes effect once this controller's fences are reported, and record_resume will not pass before it does.
        effective_state = status['revocation']['target_state'] if status['state'] == registry.REVOCATION_PENDING else status['state']
        if effective_state != registry.PAUSED:
            raise ResumeRefused('not_paused', effective_state)

    def _resume_checks(self, control, checks):
        status = self._status()
        if status['fencing_token'] != self.token or control.get('fencing_token') != self.token:
            raise ResumeRefused('control_not_exclusive', 'this controller does not hold the current fence')
        checks['control_exclusive'] = True
        self._require_resumable(status)
        if status['manifest_sha256'] != self.sha:
            raise ResumeRefused('manifest_changed', 'the registry holds a different manifest')
        manifest_mod.verify_manifest(self.manifest, self.sha)
        checks['manifest_unchanged'] = True
        if self.lifecycle_smoke and any(event['kind'] == 'resumed' for event in self.client.call('journal', session_id=self.session_id)):
            raise ResumeRefused('lifecycle_resume_consumed', 'this lifecycle smoke already used its one resume')
        now = session_clock.parse(self.client.call('health', session_id=self.session_id)['evaluated_at'])
        if now >= session_clock.parse(status['cleanup_c_utc']):     # the registry's clock, never this machine's
            raise ResumeRefused('deadline_reached', status['cleanup_c_utc'])
        try:
            self._require_frozen_source()
        except BatchStop as stop:
            raise ResumeRefused(stop.code, stop.detail)
        self.prepared = False
        try:
            self.prepare(status)
        except BatchStop as stop:
            raise ResumeRefused(stop.code, stop.detail)
        checks['pair_unchanged'] = True
        unknown = self.reconcile()
        checks['interrupted_preserved'] = True
        try:
            self._require_no_open_stop()
        except BatchStop as stop:
            self._require_resumable(self._status())     # what an interruption can never excuse keeps its own name
            raise ResumeRefused(stop.code, stop.detail)
        if unknown:
            raise ResumeRefused('unknown_run_on_host', '; '.join(unknown))
        status = self._status()
        self._require_resumable(status)
        records = self._records()
        if self.lifecycle_smoke:
            self._require_smoke_checkpoint(records)
        state = self._search_state(records)
        first = self._admit(state, resume=True)
        if first.decision == admission.NO_REMAINING_WORK:
            raise ResumeRefused('no_eligible_untouched_work', first.search['status'] + ': ' + first.search['detail'])
        if not first.admitted:
            raise ResumeRefused('headroom_exhausted', '; '.join(first.reasons), definitive=_only_time_short(first))
        trial = search.trial_from_dict(first.next_run)
        checks['next_run_id'] = trial.run_id
        problems = self.readiness_problems(self.report)
        if problems:
            raise ResumeRefused('readiness_failed', '; '.join(problems))
        checks['readiness_revalidated'] = True
        dirty = self._host_problems(trial)
        if dirty:
            raise ResumeRefused('host_not_reset', '; '.join(dirty))
        checks['source_unchanged'] = True
        checks['processes_reset'] = True
        # Revalidation took time, and only an admission after it can answer for what is left.
        final = self._admit(state, resume=True)
        if not final.admitted:
            raise ResumeRefused('headroom_exhausted', '; '.join(final.reasons), definitive=_only_time_short(final))
        checks['headroom_admitted'] = True

    # ---- the end of a batch ------------------------------------------------------------------

    def wrap_up(self, result, request_cleanup=True):
        """Stop means collect and delete, and no failure on the way stands between a finished batch and its cleanup request.

        Every step is independent, and the request itself sits in the ``finally``, so a fault while closing a fence, collecting, logging or even in
        this method still reaches it. Failures are kept in order on ``result``: the first in ``wrap_up_error``, all of them in ``wrap_up_errors``.
        A stale controller is still refused, by the registry, for the same token rule as any other write.
        """
        label = result.search_status or result.code or result.status
        try:
            self._finalize(result, label, request_cleanup)
        except Exception as error:
            self._wrap_up_failed(result, error)
        finally:
            if request_cleanup:
                self._request_cleanup(result, label)
        return result

    def _finalize(self, result, label, request_cleanup):
        evidence_status, inventory_ref = 'partial', None
        if request_cleanup:
            try:
                for problem in self._close_fences('batch ended: ' + str(label)):
                    self._wrap_up_problem(result, problem)
            except Exception as error:
                self._wrap_up_failed(result, error)
        try:
            # Whatever a crash left written down and unheard. A batch that ended before any dispatch asked has its one chance here.
            self._replay_retained_stops(self._records())
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) + LOCAL_FAILURES as error:
            self._note('stop_replay_failed', detail=cleanup_provider.redact(error))
        try:
            status = self._status()
            state = status['revocation']['target_state'] if status['state'] == registry.REVOCATION_PENDING else status['state']
            if state in (registry.READY, registry.PAUSED, registry.EVIDENCE_RECOVERY):
                self.client.mutate('begin_collection', session_id=self.session_id, fencing_token=self.token)
            missing = self._collect_missing()
            if missing:
                self._recover_evidence(missing)
        except registry_client.RegistryRejected as rejection:
            self._note('wrap_up_rejected', code=rejection.code, detail=str(rejection.message))
        except registry_client.RegistryUnavailable as error:
            self._note('wrap_up_unacknowledged', detail=cleanup_provider.redact(error))
        except (ControlLost, GuestLost, RunAborted, CleanupStarted, BatchStop) + LOCAL_FAILURES as error:
            self._wrap_up_failed(result, error)
        try:
            inventory = self._evidence_inventory()
            evidence_status = self._evidence_status(inventory)
            inventory_ref = self._retain_inventory(inventory)
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            self._note('wrap_up_unacknowledged', detail=cleanup_provider.redact(error))
        except LOCAL_FAILURES + (provisioner.Stop,) as error:
            evidence_status = 'missing'
            self._wrap_up_failed(result, error)
        for key in list(self.stops_unheard):
            if not self._send_stop(key):     # its file stays for the next controller, and the cleanup below still goes ahead
                self._wrap_up_problem(result, 'run %s: the registry has not acknowledged the stop fact %s' % key)
        if not self.lifecycle_smoke:
            self._retain_capacity_report()
        try:
            self.client.mutate('record_measurement', session_id=self.session_id, fencing_token=self.token, outcome=label, ref='execution/journal.ndjson')
        except registry_client.RegistryRejected as rejection:
            self._note('wrap_up_rejected', code=rejection.code, detail=str(rejection.message))
        except registry_client.RegistryUnavailable as error:
            self._note('wrap_up_unacknowledged', detail=cleanup_provider.redact(error))
        if self.lifecycle_smoke:
            evidence_status, inventory_ref = self._verify_smoke_evidence(result, evidence_status, inventory_ref)
        else:
            evidence_status, inventory_ref = self._export_session(result, evidence_status, inventory_ref)
        try:
            self.client.mutate('record_evidence', session_id=self.session_id, fencing_token=self.token, status=evidence_status, ref=inventory_ref or 'no session export was written')
        except registry_client.RegistryRejected as rejection:
            self._note('wrap_up_rejected', code=rejection.code, detail=str(rejection.message))
        except registry_client.RegistryUnavailable as error:
            self._note('wrap_up_unacknowledged', detail=cleanup_provider.redact(error))

    def _export_session(self, result, status, reference):
        """The session's inventory and reports, whatever they turn out to say. Only a whole, written generation can say ``complete``, so a failure here leaves the conservative word from the run-level inventory. Nothing here stands between a batch and its cleanup."""
        try:
            exported = session_export.export_session(self.session_dir, client=self.client, runs=self._runs_on_record(), token=self.token, never_created=self.never_created, failpoint=self.failpoint)
        except Exception as error:     # a defect in a report must cost that report and nothing else
            self._note('session_export_failed', detail=type(error).__name__)
            self._wrap_up_problem(result, 'no session export was written: ' + type(error).__name__)
            return status, reference
        self._note('session_exported', generation=exported.generation, status=exported.status, problems=exported.problems[:20])
        result.evidence_export = dict(status=exported.status, generation=exported.generation, ref=exported.ref, problems=exported.problems[:20], publication_refused=exported.publication_refused[:20])
        if exported.publication_refused:
            self._note('publication_refused', reasons=exported.publication_refused[:20])
        if exported.generation is None:
            self._wrap_up_problem(result, 'no session export was written: ' + '; '.join(exported.problems)[:400])
            return status, reference
        return exported.status, exported.ref

    def _verify_smoke_evidence(self, result, status, reference):
        """A lifecycle smoke keeps its private run evidence and makes no capacity export. Only the private verifier's whole verdict can say ``complete``, from a document kept create-only;
        anything less keeps the worse of its word and the run-level inventory's. Nothing here stands between a batch and its cleanup."""
        try:
            records = self._records()
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            self._note('smoke_evidence_without_registry', detail=cleanup_provider.redact(error))
            return status, reference
        try:
            document = session_export.smoke_evidence(self.session_dir, records=records, snapshot=session_export.registry_snapshot(self.client, self.session_id), token=self.token,
                                                     never_created=self.never_created)
            verdict = document['status']
            for attempt in range(100):
                name = 'smoke-evidence-token%d-%d.json' % (self.token, attempt)
                if not (self.evidence.root / name).exists():
                    path = self.evidence.artifact(name, document)
                    break
            else:
                raise ValueError('too many wrap-ups under one token')
        except Exception as error:     # a defect in the verifier must cost its verdict and nothing else
            self._note('smoke_evidence_failed', detail=type(error).__name__)
            self._wrap_up_problem(result, 'the lifecycle smoke evidence was not verified: ' + type(error).__name__)
            return status, reference
        self._note('smoke_evidence_verified', status=verdict, problems=document['problems'][:20])
        if verdict == 'complete':
            return verdict, 'execution/%s#sha256:%s' % (name, sha256_path(path))
        return session_export._worse(status, verdict), reference

    def _runs_on_record(self):
        """With no registry to ask, the search journal and the directories are what is left, and an export over those is still worth having."""
        try:
            return [row['run_id'] for row in self._records()]
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            self._note('session_export_without_registry', detail=cleanup_provider.redact(error))
            return None

    def _request_cleanup(self, result, label):
        try:
            self.client.mutate('request_cleanup', session_id=self.session_id, fencing_token=self.token, reason='batch ended: ' + str(label))
        except (registry_client.RegistryRejected, registry_client.RegistryUnavailable) as error:
            # The watchdog still deletes by C.
            self._note('cleanup_request_unacknowledged', detail=cleanup_provider.redact(error))
        except Exception as error:
            self._wrap_up_failed(result, error)

    def _wrap_up_failed(self, result, error):
        self._wrap_up_problem(result, '%s: %s' % (type(error).__name__, cleanup_provider.redact(error)))

    def _wrap_up_problem(self, result, detail):
        self._note('wrap_up_failed', detail=detail)
        result.wrap_up_errors.append(detail)
        result.wrap_up_error = result.wrap_up_error or detail

    # ---- what actually arrived ---------------------------------------------------------------

    def _role_inventory(self, run_id, role):
        """One role's files as they are on this disk, each held to the seal. A seal says what should be here, not that it is, and what is on record says what the seal should be."""
        if (run_id, role) in self.never_created:
            return dict(run_id=run_id, role=role, status='never_created', files=[], required_absent=[], partial_retained=[], problems=[])
        return session_export.role_inventory(self._run_dir(run_id), run_id, role, self.session_id, self.sha, self.manifest, self.token)

    def _evidence_inventory(self):
        """Every role of every run that the records here say was meant for a host. A plan that has gone proves nothing by itself, so a role is only left out when nothing on record shows it went."""
        inventory = []
        for row in self._records():
            run_dir = self._run_dir(row['run_id'])
            for role in ROLES:
                try:
                    went = any(session_export.role_reach(run_dir, row['run_id'], role))
                except OSError:
                    went = True
                if went:
                    inventory.append(self._role_inventory(row['run_id'], role))
        return inventory

    @staticmethod
    def _evidence_status(inventory):
        statuses = {entry['status'] for entry in inventory}
        if 'corrupt' in statuses:
            return 'corrupt'
        return 'missing' if 'missing' in statuses else 'partial'

    def _retain_capacity_report(self):
        """One per wrap-up, create-only. It only renders retained decisions, so failing to write it costs a convenience: ``capacity_report`` regenerates it from the same files."""
        try:
            self._sync_planner_journal()
            report = capacity_report.build(self.session_dir)
            if manifest_mod.scan_for_secrets(report):
                raise ValueError('the report held a credential value')
            for attempt in range(100):
                stem = 'capacity-report-token%d-%d' % (self.token, attempt)
                if not (self.evidence.root / (stem + '.json')).exists():
                    do_session.write_new(self.evidence.root / (stem + '.json'), capacity_report.canonical(report))
                    do_session.write_new(self.evidence.root / (stem + '.md'), capacity_report.render_search(report))
                    return
        except Exception as error:     # nothing that goes wrong rendering a report may stand between a finished batch and its cleanup
            self._note('capacity_report_not_retained', detail=type(error).__name__)

    def _retain_inventory(self, inventory):
        """Create-only, like all evidence, and one per wrap-up. Names and statuses only, with no bytes from any host."""
        for attempt in range(100):
            name = 'evidence-inventory-token%d-%d.json' % (self.token, attempt)
            if not (self.evidence.root / name).exists():
                self.evidence.artifact(name, dict(schema='omega.do-session.run-evidence-inventory/1', session_id=self.session_id, roles=inventory))
                return 'execution/' + name
        raise ValueError('too many wrap-ups under one token')

    def _collect_missing(self):
        """Every (run, role) with a file not yet verified. Reads only: a sealed tree cannot change, so this can retry safely."""
        return [(entry['run_id'], entry['role']) for entry in self._evidence_inventory() if entry['status'] not in ('verified', 'never_created')]

    def _recover_evidence(self, missing):
        """One bounded episode. It ends at the registry's own deadline, and a reconnect never reopens it. What this controller or the last one saw is told first, so the deadline is the first failure's, and it binds this controller even if the registry never hears."""
        self._restore_evidence_episode()
        self._report_evidence_failure(self.client)
        try:
            episode = self.client.mutate('begin_evidence_recovery', session_id=self.session_id, fencing_token=self.token)
        except registry_client.RegistryRejected as rejection:
            self._note('recovery_refused', code=rejection.code)
            return missing
        asked = self.monotonic()
        now = session_clock.parse(self.client.call('health', session_id=self.session_id)['evaluated_at'])
        self.recovery_ends = asked + session_clock.parse(episode['recovery_deadline_utc']) - now
        if self.evidence_episode is not None:
            self.recovery_ends = min(self.recovery_ends, self.evidence_episode['ends'])
        self.in_recovery = True
        try:
            missing = self._recovery_sweeps(missing)
        except ControlLost as lost:
            self._note('recovery_control_lost', code=lost.code)
        finally:
            self.in_recovery = False
        for run_id, role in missing:
            self._note('evidence_unrecovered', run_id=run_id, role=role)
        try:
            self.client.mutate('begin_collection', session_id=self.session_id, fencing_token=self.token)
        except registry_client.RegistryRejected as rejection:
            self._note('collection_not_reopened', code=rejection.code)
        return missing

    def _recovery_sweeps(self, missing):
        while missing and self.monotonic() < self.recovery_ends:
            remaining = []
            for run_id, role in missing:
                if not self._recover_role(run_id, role):
                    remaining.append((run_id, role))
            missing = remaining
            left = self.recovery_ends - self.monotonic()
            if missing and left > 0:
                self.sleep(min(self.policy.recovery_poll_s, left))
                try:
                    self._recovery_wait()
                except GuestLost:
                    break
        return missing

    def _recover_role(self, run_id, role, on_wait=None):
        """Each read has the time that is left and no more. Past the end of the episode nothing is even asked. Bytes that fail their hash are a demonstrated failure, the seal's as much as any other's, and a transfer that could not run says nothing."""
        on_wait = on_wait or self._recovery_wait
        try:
            sealed = self._runner(role, 'status', '--run-id', run_id, '--role', role, on_wait=on_wait)
            if sealed.get('code') == 'unknown_run':
                self.never_created.add((run_id, role))     # the start was refused before any directory existed
                return True
            if sealed.get('ok') is not True or sealed.get('sealed') is not True:
                return False
            digest = sealed.get('seal_sha256')
            if (sealed.get('session_id'), sealed.get('run_id'), sealed.get('role')) != (self.session_id, run_id, role):
                self._note('seal_reply_refused', run_id=run_id, role=role, problems=['it is not a reply about this run and role'])
                return False
            refused = capacity_scorer.seal_reply_problems(self._run_dir(run_id), role, digest, None, self.token, self._expected(run_id))
            if refused:     # a stale or wrong reply says nothing about the host's seal, and no byte may be judged against it
                self._note('seal_reply_refused', run_id=run_id, role=role, problems=refused)
                return False
            remote_seal = guest_runner.DEFAULT_ROOT + '/runs/' + run_id + '/' + role + '/' + guest_runner.SEAL
            with tempfile.TemporaryDirectory() as temporary:
                local = pathlib.Path(temporary) / guest_runner.SEAL
                result = self.guests.get(role, remote_seal, str(local), self._transfer_timeout(), on_wait)
                if result.returncode != 0:
                    self._observe_evidence_failure(run_id, role, guest_runner.SEAL, 'transfer')
                    return False     # no bytes: this says nothing about the host's seal
                self._retain_seal_receipt(run_id, role, digest)
                validation = self._begin_validation(run_id, role)
                if validation is None:
                    return False
                try:
                    good = sha256_path(local) == digest
                except OSError:     # a claimed success with no file: no bytes were judged, and there is nothing to answer for
                    self._end_validation(validation)
                    return False
                if not good:
                    self._retain_corrupt(run_id, role, [self._corrupt_receipt(run_id, role, guest_runner.SEAL, local, digest, validation)])
                self._end_validation(validation)
                if not good:
                    return False
                seal = json.loads(local.read_text())
            exported = self._export_role(run_id, role, dict(seal=seal, seal_sha256=digest))
            self._retain_corrupt(run_id, role, [item for item in exported['failed'] if item['kind'] == 'corrupt'])
            return exported['complete']
        except (GuestLost, RunAborted, OSError, ValueError):
            return False

    def _retain_corrupt(self, run_id, role, corrupt):
        """A permanent stop, so only over a hash that what is on record supports. What it does not support stays what its observation already is: unverified, and an operator's to look at."""
        if corrupt and (run_id, role) not in self.terminal_facts_found:
            unsupported = capacity_scorer.corrupt_receipt_problems(self._run_dir(run_id), role, corrupt, self.token, self._expected(run_id))
            if unsupported:
                self._note('corrupt_receipt_unsupported', run_id=run_id, role=role, problems=unsupported)
                return
            self.terminal_facts_found.add((run_id, role))
            self._retain_terminal_fact(run_id, role, corrupt)


def source_identity_problems(manifest, repository, runner=None):
    """This controller's own code against the frozen revision. Each of these is a change the batch never reviewed."""
    import subprocess
    run = runner or (lambda argv: subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False))
    head = run(['git', '-C', str(repository), 'rev-parse', 'HEAD'])
    dirty = run(['git', '-C', str(repository), 'status', '--porcelain', '--', 'scripts/do_session'])
    problems = []
    if head.returncode != 0 or head.stdout.decode().strip() != manifest['source']['controller_sha']:
        problems.append('the controller checkout is not the frozen controller revision')
    if dirty.returncode != 0 or dirty.stdout.strip():
        problems.append('the controller code has uncommitted changes')
    # The adapter is what turns a trial into arguments, so the file in use must be the one frozen as the adapter revision.
    adapter = run(['git', '-C', str(repository), 'rev-parse', manifest['source']['adapter_sha'] + ':' + ADAPTER_PATH])
    current = run(['git', '-C', str(repository), 'rev-parse', 'HEAD:' + ADAPTER_PATH])
    if adapter.returncode != 0 or current.returncode != 0 or adapter.stdout.strip() != current.stdout.strip():
        problems.append('the adapter is not the frozen adapter revision')
    return problems
