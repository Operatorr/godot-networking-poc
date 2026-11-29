#!/usr/bin/env python3
"""Offline planning/preflight CLI for a DigitalOcean test session (handoff slice 1).

    do_session.py freeze   --conditions c.json --preflight p.json --session-root loadtest-runs/digitalocean --now ISO
    do_session.py admit    --session-dir DIR --now ISO --infra-health h.json [--resume]
    do_session.py next-run --session-dir DIR --now ISO --infra-health h.json [--resume]
    do_session.py record   --session-dir DIR --run-id ID --outcome PASS|FAIL|... [--evidence-ref REF] --now ISO
    do_session.py mark-t0  --session-dir DIR --arm-ack ack.json    (or --now ISO, offline only)
    do_session.py mark-ready --session-dir DIR --now ISO --evidence-ref REF
    do_session.py stop     --session-dir DIR --reason time_exhausted --now ISO
    do_session.py paths    --session-dir DIR

Exit codes: 0 admitted/done, 2 rejected, 3 no remaining work. Nothing here talks to a
provider, SSH or the network; the session directory is the only side effect, and every
write is create-only or append-only.
"""
import argparse
import json
import os
import pathlib
import sys

import admission
import manifest as manifest_mod
import search
import workload_plan

JOURNAL = 'search_journal.ndjson'


def load_json(path):
    return json.loads(pathlib.Path(path).read_text())


def write_new(path, text):
    """Create-only write: an existing file is immutable evidence and is never overwritten."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as handle:
        handle.write(text)


WRITING = '.writing-'     # the temporary name beside a durable write, which a reader of stop records has to be able to see


def _fsync_directory(directory):
    handle = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def make_directory_durable(directory, root):
    """Every level of ``directory`` below ``root`` exists, and its name is on disk in its parent, when this returns.

    Creating a name does not persist it. That takes an fsync of the directory holding it, and an fsync of the child says nothing about the child's own name (fsync(2)). So every level is synced on every call, whoever made it and whenever:
    a directory that is merely there may be what a failed fsync or a dead process left, and nothing on disk can tell. ``root`` is where this claim stops. It must exist, and its own name is ``make_session_durable``'s to answer for.
    A failure raises OSError and nothing below that level has been promised.
    """
    directory, root = pathlib.Path(directory), pathlib.Path(root)
    current = root
    for part in directory.relative_to(root).parts:
        (current / part).mkdir(exist_ok=True)
        _fsync_directory(current)
        current = current / part


def make_name_durable(path, root):
    """A file already there, and every name above it down from ``root``. Finding a name proves nothing: it may be all that a failed directory sync left, so it is committed again by whoever goes on to depend on it."""
    path = pathlib.Path(path)
    make_directory_durable(path.parent, root)
    _fsync_directory(path.parent)


def _top_of_filesystem(directory):
    """The highest ancestor of an absolute ``directory`` on its own filesystem that this account can open. A name above that is on another filesystem, or is one this account did not make."""
    top = directory
    while not top.exists():
        top = top.parent
    device = top.stat().st_dev
    for parent in top.parents:
        if not os.access(str(parent), os.R_OK) or parent.stat().st_dev != device:
            break
        top = parent
    return top


def make_session_durable(session_dir):
    """The durable root of a session is its directory. This puts the directory's own name on disk, all the way up one path on one filesystem, and what is directly inside it too.

    Bounded by that one path, and only ever asked once per freeze and once per controller. Everything below the session directory is ``make_directory_durable``'s, with the session directory as its root.
    """
    absolute = pathlib.Path(session_dir).resolve()
    make_directory_durable(absolute, _top_of_filesystem(absolute))
    _fsync_directory(absolute)


def _make_parents_durable(directory):
    """A directory this write had to create is one more name that a crash could otherwise take away, with everything under it. It answers only for those: whoever holds a durable root calls ``make_directory_durable`` first, and the session's own writes do."""
    missing = []
    probe = directory
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    directory.mkdir(parents=True, exist_ok=True)
    for created in reversed(missing):
        _fsync_directory(created.parent)


def write_new_durable(path, text):
    write_new_durable_bytes(path, text.encode('utf-8'))


def write_new_durable_bytes(path, data):
    """Create-only and all-or-nothing: the bytes reach the disk under another name, and only a whole file can take the final one.

    An interrupted write leaves a ``.writing`` file that nothing promotes, and is kept like any other refused artifact. FileExistsError means the final name was already taken.
    The write has happened only once this returns: the directory fsync is the commit, and a later step of anything that depends on this one must not start before it.
    """
    path = pathlib.Path(path)
    _make_parents_durable(path.parent)
    for attempt in range(1000):
        temporary = path.with_name('%s%s%d-%d' % (path.name, WRITING, os.getpid(), attempt))
        try:
            handle = temporary.open('xb')
        except FileExistsError:
            continue
        break
    else:
        raise OSError('no free temporary name beside ' + path.name)
    with handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.link(str(temporary), str(path))
    temporary.unlink()
    _fsync_directory(path.parent)


def append_journal(session_dir, record):
    with (pathlib.Path(session_dir) / JOURNAL).open('a', encoding='utf-8') as handle:
        handle.write(manifest_mod.canonical_json(record))


def load_session(session_dir):
    """Return (manifest, sha256, state, journal_meta) after verifying the manifest hash."""
    session_dir = pathlib.Path(session_dir)
    manifest = load_json(session_dir / 'manifest.json')
    sha = (session_dir / 'manifest.sha256').read_text().split()[0]
    manifest_mod.verify_manifest(manifest, sha)
    condition_id = manifest['session']['id']
    state = search.SearchState(condition_id)
    meta = dict(t0=None, ready_at=None, phase='pre_create', manifest_sha256=sha)
    journal = session_dir / JOURNAL
    if journal.exists():
        for line in journal.read_text().splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get('manifest_sha256') not in (None, sha):
                raise manifest_mod.ManifestError(['journal entry was written against manifest '
                                                  + str(entry.get('manifest_sha256')) + ', not ' + sha])
            kind = entry['kind']
            if kind == 'selected':
                trial = search.Trial(**{k: (tuple(v) if k == 'predecessors' else v)
                                        for k, v in entry['trial'].items()
                                        if k in search.Trial.__dataclass_fields__})
                state = state.with_record(search.TrialRecord(trial))
            elif kind == 'outcome':
                state = search.record_outcome(state, entry['run_id'], entry['outcome'], entry.get('evidence_ref'))
            elif kind == 't0':
                if meta['t0'] is not None:
                    raise ValueError('duplicate t0 event; the original deadline is immutable')
                meta['t0'] = entry['t0_utc']
                admission.parse_utc(meta['t0'])
                meta['phase'] = 'provisioning'
            elif kind == 'pair_ready':
                validate_ready(meta, entry['ready_at'], entry.get('evidence_ref'))
                meta['ready_at'] = entry['ready_at']
                meta['phase'] = 'pair_ready'
            elif kind == 'stop':
                state.stop_reason = entry['reason']
    return manifest, sha, state, meta


def cmd_freeze(args):
    conditions = load_json(args.conditions)
    preflight = load_json(args.preflight)
    try:
        manifest, sha = manifest_mod.freeze_manifest(conditions, preflight, args.now)
    except manifest_mod.ManifestError as error:
        print(json.dumps(dict(frozen=False, reasons=error.reasons), indent=2))
        return 2
    session_dir = pathlib.Path(args.session_root) / manifest['session']['id']
    if (session_dir / 'manifest.json').exists():     # create-only, and a refusal leaves nothing behind it
        raise FileExistsError(str(session_dir / 'manifest.json'))
    make_session_durable(session_dir)
    write_new_durable(session_dir / 'manifest.json', manifest_mod.canonical_json(manifest))
    write_new_durable(session_dir / 'manifest.sha256', sha + '  manifest.json\n')
    print(json.dumps(dict(frozen=True, session_dir=str(session_dir), manifest_sha256=sha,
                          condition=manifest['session']['condition']['name']), indent=2))
    return 0


def evaluate(args, resume):
    manifest, sha, state, meta = load_session(args.session_dir)
    if meta['ready_at'] is not None and admission.parse_utc(args.now) < admission.parse_utc(meta['ready_at']):
        raise ValueError('admission time cannot precede recorded pair readiness')
    health = load_json(args.infra_health) if args.infra_health else None
    return manifest, sha, state, meta, admission.admit(
        manifest, sha, state, args.now, health, phase=meta['phase'], t0=meta['t0'],
        resume_requested=resume, current_limits=load_json(args.limits) if args.limits else None)


def persist_admission(session_dir, result, kind):
    stamp = result.evaluated_at.replace(':', '').replace('+0000', 'Z')
    path = pathlib.Path(session_dir) / 'admissions' / (stamp + '-' + kind + '.json')
    suffix = 0
    while path.exists():
        suffix += 1
        path = path.with_name(stamp + '-' + kind + '-' + str(suffix) + '.json')
    write_new(path, json.dumps(result.to_dict(), indent=2, sort_keys=True) + '\n')
    return path


def exit_code(result):
    return {admission.ADMITTED: 0, admission.NO_REMAINING_WORK: 3}.get(result.decision, 2)


def cmd_admit(args):
    _, _, _, _, result = evaluate(args, args.resume)
    persist_admission(args.session_dir, result, 'resume' if args.resume else 'admit')
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return exit_code(result)


def publish_selection(session_dir, sha, state, result, resume):
    """Persist the concrete selected trial and its predecessor evidence. Returns the record, journaled exactly once per call."""
    trial = search.trial_from_dict(result.next_run)
    record = dict(kind='selected', manifest_sha256=sha, selected_at=result.evaluated_at,
                  trial=trial.to_dict(), predecessor_evidence=[
                      dict(run_id=r.trial.run_id, outcome=r.outcome, evidence_ref=r.evidence_ref)
                      for r in state.records if r.trial.run_id in trial.predecessors],
                  admission_decision=result.decision, resume=resume)
    # A previous publication may have completed before its journal append failed. Re-admit
    # first, then reuse only an exact matching selection; never overwrite immutable evidence.
    path = pathlib.Path(session_dir) / 'runs' / trial.run_id / 'selected.json'
    if path.exists():
        original = load_json(path)
        identity = ('kind', 'manifest_sha256', 'trial', 'predecessor_evidence', 'admission_decision')
        if (not isinstance(original, dict) or set(original) != set(record) or
                any(original.get(key) != record[key] for key in identity)):
            raise ValueError('existing selection does not match the admitted manifest, trial and predecessor evidence')
        if (not isinstance(original.get('resume'), bool) or
                admission.parse_utc(original.get('selected_at')) > admission.parse_utc(result.evaluated_at)):
            raise ValueError('existing selection has invalid provenance or a future selection time')
        record = original
    else:
        write_new(path, json.dumps(record, indent=2, sort_keys=True) + '\n')
    append_journal(session_dir, record)
    return record


def cmd_next_run(args):
    manifest, sha, state, meta, result = evaluate(args, args.resume)
    persist_admission(args.session_dir, result, 'dispatch')
    if not result.admitted:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return exit_code(result)
    record = publish_selection(args.session_dir, sha, state, result, args.resume)
    print(json.dumps(dict(result.to_dict(), selected=record), indent=2, sort_keys=True))
    return 0


def cmd_record(args):
    manifest, sha, state, _ = load_session(args.session_dir)
    state = search.record_outcome(state, args.run_id, args.outcome, args.evidence_ref)
    append_journal(args.session_dir, dict(kind='outcome', manifest_sha256=sha, run_id=args.run_id,
                                          outcome=args.outcome, evidence_ref=args.evidence_ref,
                                          recorded_at=admission.parse_utc(args.now).isoformat()))
    derived = workload_plan.derive(manifest, state)
    print(json.dumps(dict(status=derived['status'], detail=derived['detail'], candidate=derived['candidate'],
                          counts=derived['counts'], result=derived['result']), indent=2, sort_keys=True))
    return 0


def t0_from_args(args, manifest, sha):
    """The registry's durable arm acknowledgement is the source of t0 whenever one exists."""
    if args.arm_ack:
        ack = load_json(args.arm_ack)
        admission.validate_arm_ack(ack, manifest, sha)
        return admission.parse_utc(ack['t0_utc']).isoformat()
    if not args.now:
        raise ValueError('mark-t0 needs --arm-ack, or --now for an offline plan')
    return admission.parse_utc(args.now).isoformat()


def cmd_mark_t0(args):
    manifest, sha, _, meta = load_session(args.session_dir)
    if meta['t0'] is not None:
        print(json.dumps(dict(error='t0 already recorded at ' + meta['t0'] + '; the deadline is immutable')))
        return 2
    t0 = t0_from_args(args, manifest, sha)
    append_journal(args.session_dir, dict(kind='t0', manifest_sha256=sha, t0_utc=t0))
    print(json.dumps(dict(t0_utc=t0)))
    return 0


def validate_ready(meta, ready_at, evidence_ref):
    if meta['t0'] is None:
        raise ValueError('pair readiness requires the original recorded t0')
    if meta['ready_at'] is not None:
        raise ValueError('pair readiness is already recorded')
    if not isinstance(evidence_ref, str) or not evidence_ref.strip():
        raise ValueError('pair readiness requires a nonempty evidence reference')
    if admission.parse_utc(ready_at) < admission.parse_utc(meta['t0']):
        raise ValueError('pair readiness cannot precede t0')


def cmd_mark_ready(args):
    _, sha, state, meta = load_session(args.session_dir)
    if state.stop_reason:
        raise ValueError('cannot mark a stopped session ready')
    ready_at = admission.parse_utc(args.now).isoformat()
    validate_ready(meta, ready_at, args.evidence_ref)
    append_journal(args.session_dir, dict(kind='pair_ready', manifest_sha256=sha,
                                          ready_at=ready_at, evidence_ref=args.evidence_ref))
    print(json.dumps(dict(ready_at=ready_at, t0_utc=meta['t0'])))
    return 0


def cmd_stop(args):
    _, sha, _, _ = load_session(args.session_dir)
    append_journal(args.session_dir, dict(kind='stop', manifest_sha256=sha, reason=args.reason,
                                          stopped_at=admission.parse_utc(args.now).isoformat()))
    print(json.dumps(dict(stopped=True, reason=args.reason)))
    return 0


def cmd_paths(args):
    manifest, _, state, _ = load_session(args.session_dir)
    if manifest['session']['kind'] != 'capacity':
        raise ValueError('capacity paths are unavailable for calibration or lifecycle smoke sessions')
    paths = search.legal_paths(state)
    summaries = [search.path_summary(p) for p in paths]
    longest = max(summaries, key=lambda s: s['scored_hold_s'])
    print(json.dumps(dict(legal_remaining_paths=len(paths),
                          max_trials=max(s['trials'] for s in summaries),
                          max_scored_hold_min=longest['scored_hold_min'],
                          longest_hold_path=longest), indent=2, sort_keys=True))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)

    freeze = sub.add_parser('freeze')
    freeze.add_argument('--conditions', required=True)
    freeze.add_argument('--preflight', required=True)
    freeze.add_argument('--session-root', default='loadtest-runs/digitalocean')
    freeze.add_argument('--now', required=True, help='controller UTC time, ISO-8601 with offset')
    freeze.set_defaults(func=cmd_freeze)

    for name, func in (('admit', cmd_admit), ('next-run', cmd_next_run)):
        command = sub.add_parser(name)
        command.add_argument('--session-dir', required=True)
        command.add_argument('--now', required=True)
        command.add_argument('--infra-health', required=True, help='registry/watchdog health JSON')
        command.add_argument('--limits', help='limits currently in force, to prove they are unchanged')
        command.add_argument('--resume', action='store_true', help='explicit operator resume request')
        command.set_defaults(func=func)

    record = sub.add_parser('record')
    record.add_argument('--session-dir', required=True)
    record.add_argument('--run-id', required=True)
    record.add_argument('--outcome', required=True, choices=search.OUTCOMES)
    record.add_argument('--evidence-ref')
    record.add_argument('--now', required=True)
    record.set_defaults(func=cmd_record)

    for name, func in (('mark-t0', cmd_mark_t0), ('mark-ready', cmd_mark_ready), ('stop', cmd_stop)):
        command = sub.add_parser(name)
        command.add_argument('--session-dir', required=True)
        command.add_argument('--now', required=name != 'mark-t0')
        if name == 'mark-t0':
            command.add_argument('--arm-ack', help='the registry arm acknowledgement holding the durable t0')
        if name == 'stop':
            command.add_argument('--reason', required=True,
                                 choices=('time_exhausted', 'spend_exhausted', 'operator_stop'))
        if name == 'mark-ready':
            command.add_argument('--evidence-ref', required=True, help='verified pair readiness evidence')
        command.set_defaults(func=func)

    paths = sub.add_parser('paths')
    paths.add_argument('--session-dir', required=True)
    paths.set_defaults(func=cmd_paths)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (manifest_mod.ManifestError, search.SearchError, OSError, ValueError) as error:
        print(json.dumps(dict(error=str(error))), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
