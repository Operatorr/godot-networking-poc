"""The legal workload for a capacity or lifecycle-smoke session."""

import search


LIFECYCLE_SMOKE = 'lifecycle_smoke'
SMOKE_PHASE = 'smoke'
SMOKE_COMPLETE = 'lifecycle_smoke_complete'
SMOKE_CHECKPOINT_S = 300
SMOKE_PLAN = dict(schema='omega.do-session.lifecycle-smoke/1', target=4, hold_s=60,
                  runs=2, resume_before_run=2, checkpoint_reserve_s=SMOKE_CHECKPOINT_S)


def has_workload(manifest):
    kind = manifest['session']['kind']
    return kind == 'capacity' or (kind == LIFECYCLE_SMOKE and manifest.get('lifecycle_plan') == SMOKE_PLAN)


def checkpoint_ahead(paths):
    """Whether some legal remaining path still holds the run that must wait for the explicit resume."""
    return any(trial.phase == SMOKE_PHASE and trial.ordinal == SMOKE_PLAN['resume_before_run'] for path in paths for trial in path)


def smoke_trials(session_id):
    """One bot per generator thread and the shortest supported common window."""
    target = SMOKE_PLAN['target']
    first = search.Trial(search.run_id(session_id, 1, SMOKE_PHASE, target, 1),
                         1, SMOKE_PHASE, target, 1, SMOKE_PLAN['hold_s'], ())
    second = search.Trial(search.run_id(session_id, 2, SMOKE_PHASE, target, 2),
                          2, SMOKE_PHASE, target, 2, SMOKE_PLAN['hold_s'], (first.run_id,))
    return first, second


def derive(manifest, state):
    if manifest['session']['kind'] != LIFECYCLE_SMOKE:
        return search.derive(state)

    trials = smoke_trials(state.condition_id)
    view = dict(result=None, candidate=None, bracket=None, counts=dict(total=len(state.records)), next=None)
    if len(state.records) > len(trials) or any(record.trial != trial for record, trial in zip(state.records, trials)):
        raise search.SearchError('recorded lifecycle run is outside the frozen plan')
    if state.stop_reason:
        return dict(view, status='stopped_lifecycle_smoke', detail=str(state.stop_reason))
    for index, record in enumerate(state.records):
        if record.outcome is None and index == len(state.records) - 1:
            return dict(view, status='lifecycle_smoke_pending', detail='the dispatched lifecycle run has no outcome')
        if record.outcome != search.PASS or not record.evidence_ref:
            if index != len(state.records) - 1:
                raise search.SearchError('lifecycle work followed an unsuccessful predecessor')
            return dict(view, status='stopped_lifecycle_smoke', detail='a lifecycle run did not pass with sealed evidence')
    if len(state.records) == len(trials):
        return dict(view, status=SMOKE_COMPLETE, detail='both lifecycle runs passed')
    return dict(view, status='lifecycle_smoke_in_progress', detail='the next frozen lifecycle run',
                next=trials[len(state.records)])


def legal_paths(manifest, state, derived):
    if manifest['session']['kind'] == LIFECYCLE_SMOKE:
        return [smoke_trials(state.condition_id)[len(state.records):]] if derived['next'] is not None else []
    return search.legal_paths(state)
