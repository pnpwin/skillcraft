"""Repeated quality and native selection checks for Curator retirement plans."""

from contextlib import ExitStack
from hashlib import sha256
from io import DEFAULT_BUFFER_SIZE
import os
from pathlib import Path
import re
import stat
from tempfile import mkdtemp

from scripts import learning_curator as curator
from scripts.learning import SECRET, approval_still_current, read_regular, relative_path, require_model_approval
from scripts.learning_candidates import _evaluation_hash
from scripts.learning_experience import holdout_resource_guard
from scripts.learning_observations import _open_artifact_directories
from scripts.learning_periodic_evaluation import review_inputs
from scripts.learning_promotion import tree_modes
from scripts.learning_resources import _attempts, _eval_attempts
from scripts.learning_script_ab import MAX_FIXTURE_FILE, _checks, _snapshot_skill, evaluate_static_pair
from scripts.learning_worker import approved_runner, families, fingerprint
from scripts.run_eval import run_eval
from scripts.runtime import guard_model_input, model_inputs, require_model_consent
from scripts.utils import copy_tree, digest, read_json


def _stream_digest(stream, size):
    checksum = sha256()
    while size:
        block = stream.read(min(size, DEFAULT_BUFFER_SIZE))
        if not block:
            raise ValueError('Curator evidence shortened while reading')
        checksum.update(block)
        size -= len(block)
    return checksum.hexdigest()


def _evidence_digest(path, expected_size=None, *, kind='approved input'):
    """Hash a regular file through pinned directories without loading it into memory."""
    if (not path.is_absolute() or '..' in path.parts or not path.name
            or not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_DIRECTORY')
            or os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd
            or os.stat not in os.supports_follow_symlinks):
        raise ValueError('Curator needs a pinned evidence path')
    with ExitStack() as descriptors:
        parent = _open_artifact_directories(path.parent.parts, descriptors)
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError('Curator needs a regular evidence file')
            if expected_size is not None and before.st_size != expected_size:
                raise ValueError(f'Curator {kind} changed size during archival')
            result = _stream_digest(stream, before.st_size)
            current = _open_artifact_directories(path.parent.parts, descriptors)
            after = os.stat(path.name, dir_fd=current, follow_symlinks=False)
            if (not os.path.samestat(before, after) or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
                raise ValueError('Curator evidence changed while reading')
            return result, before.st_size


def approved_skill_files(entry):
    """Project files pinned by a skill's approval record."""
    yield from entry.get('datasets', {}).values()
    yield from entry.get('fixtures', ())


def _probes(cases):
    positive = [{**{key: case[key] for key in ('prompt', 'files', 'preparation', 'group') if key in case},
                 'id': f'positive-{index}', 'should_trigger': True}
                for index, case in enumerate(cases, 1)]
    negatives = {}
    for case in cases:
        prompts = case.get('trigger_negatives', [])
        if not isinstance(prompts, list) or any(not isinstance(value, str) or not value.strip() for value in prompts):
            raise ValueError('Curator needs nonempty approved close-negative prompts')
        for prompt in prompts:
            negatives[prompt.strip()] = None
    if not negatives:
        raise ValueError('Curator needs approved close-negative prompts in each split')
    return positive + [{'id': f'negative-{index}', 'prompt': prompt, 'should_trigger': False}
                       for index, prompt in enumerate(negatives, 1)]


def _inputs(config, db, items, directory):
    groups = {'train': set(), 'holdout': set()}
    roles = []
    for item in items:
        live = curator._inside_no_links(config['root'], Path(item['source']))
        if (curator._package_hash(live), tree_modes(live)) != (item['version'], item['modes']):
            raise ValueError('Curator package changed before evaluation')
        base = directory / item['name']
        base.mkdir()
        splits, fixtures = review_inputs(config, db, item['name'], live, item['version'], base)
        probes = {}
        for phase, cases in splits.items():
            probes[phase] = _probes(cases)
            for case in cases:
                _checks(case)
            if any(SECRET.search(probe['prompt']) for probe in probes[phase]):
                raise ValueError('A Curator probe contains material ineligible for model evaluation')
            groups[phase].update(families(probes[phase]))
            positive, negative = (
                {prompt for kind, prompt in families(row for row in probes[phase] if row['should_trigger'] is value)
                 if kind == 'prompt'} for value in (True, False)
            )
            if positive & negative:
                raise ValueError('A Curator probe has contradictory selection expectations')
        settings = config['skills'][item['name']]
        options = (config['automation']['periodic_review'].get('harnesses') or settings.get('harnesses')
                   or config['automation']['harnesses'])
        repeats, timeout = settings.get('repeats', 3), settings.get('timeout', 180)
        if not options or type(repeats) is not int or repeats < 1:
            raise ValueError('Curator needs approved evaluation harnesses and positive repeats')
        roles.append({'item': item, 'live': live, 'base': base, 'splits': splits, 'fixtures': fixtures,
                      'probes': probes, 'options': options, 'repeats': max(3, repeats), 'timeout': timeout})
    if groups['train'] & groups['holdout']:
        raise ValueError('Curator train and holdout overlap across the two skills')
    return roles, groups


def _input_identity(roles):
    return fingerprint([
        ({phase: [{**case, 'files': [{key: value for key, value in spec.items() if key != 'source'}
                                     for spec in case['files']]} for case in rows]
          for phase, rows in role['splits'].items()},
         role['fixtures'], role['options'], role['repeats'], role['timeout'])
        for role in roles
    ])


def guard_independent_inputs(config, roles, holdout_prompts, *, recheck=None):
    protected = holdout_resource_guard(config, recheck=recheck)
    holdout_hashes = {value for role in roles for case in role['splits']['holdout']
                      for value in role['fixtures'][case['id']].values()}
    for role in roles:
        for case in role['splits']['train']:
            for fixture in case['files']:
                if recheck is not None:
                    recheck()
                saved = read_regular(Path(fixture['source']), max_bytes=MAX_FIXTURE_FILE, missing_ok=recheck is None)
                if saved is None:
                    raise ValueError('Training fixture exceeds the isolated evaluation limit')
                contents = ' ' + re.sub(r'\W+', ' ', saved[0].decode('utf-8').casefold()).strip() + ' '
                if (role['fixtures'][case['id']][fixture['destination']] in holdout_hashes
                        or any(f' {prompt} ' in contents for prompt in holdout_prompts if prompt)
                        or protected(None, saved[0])):
                    raise ValueError('Training fixtures overlap an approved holdout')
        if recheck is not None:
            recheck()
        for relative, content in _snapshot_skill(role['snapshot'], recheck=recheck).items():
            text = ' ' + re.sub(r'\W+', ' ', content.casefold()).strip() + ' '
            if recheck is not None:
                recheck()
            if (digest(role['snapshot'] / relative) in holdout_hashes
                    or protected(role['live'] / relative, content.encode('utf-8'))
                    or any(f' {prompt} ' in text for prompt in holdout_prompts if prompt)):
                raise ValueError('A skill snapshot contains approved holdout material')


def _quality(config, role, candidate, phase, workspace, harness, models, guard):
    cases = role['splits'][phase]
    repeats = role['repeats']
    versions = {'with_skill': candidate, 'previous_skill': role['snapshot'], 'without_skill': None}
    fixtures = {case['id']: role['fixtures'][case['id']] for case in cases}
    raw = evaluate_static_pair(config, role['item']['name'], versions, cases, workspace, harness, models,
                               repeats=repeats, timeout=role['timeout'], fixture_base=role['base'],
                               before_model=guard, expected_fixture_hashes=fixtures)
    pairs = repeats * len(cases)
    checks = {(case['id'], check['text']) for case in cases for check in case['checks']}
    comparisons = raw.get('comparisons', {})
    if (raw.get('complete') is not True or raw.get('environment_consistent') is not True
            or set(comparisons) != {'previous_skill', 'without_skill'}
            or raw.get('repeats') != repeats or raw.get('fixture_hashes') != fixtures
            or raw.get('snapshot_hashes') != {arm: curator._package_hash(snapshot) if snapshot else None
                                              for arm, snapshot in versions.items()}):
        raise ValueError('Curator quality A/B was incomplete')
    failed = False
    for comparison in comparisons.values():
        rows = comparison['checks']
        if (comparison['paired'] != pairs or comparison['expected'] != pairs or len(rows) != len(checks)
                or {(row['case_id'], row['check']) for row in rows} != checks
                or any(row['deterministic'] is not True or type(row['active_passes']) is not int
                       or type(row['baseline_passes']) is not int
                       or not 0 <= row['active_passes'] <= repeats or not 0 <= row['baseline_passes'] <= repeats
                       for row in rows)):
            raise ValueError('Curator quality A/B did not grade the full matrix')
        failed |= any(row['active_passes'] < repeats for row in rows)
    return not failed, {'report': raw['report'], 'sha256': raw['report_hash'], 'paired': pairs}


def _selection(config, role, skill, phase, workspace, harness, models, guard):
    probes = role['probes'][phase]
    repeats = role['repeats']
    fixtures = {f'positive-{index}': role['fixtures'][case['id']]
                for index, case in enumerate(role['splits'][phase], 1)}
    fixtures.update({probe['id']: {} for probe in probes if not probe['should_trigger']})
    guard()
    require_model_consent()
    with approved_runner(config, harness, models, skill_name=role['item']['name']):
        raw = run_eval(skill, probes, workspace, models['model'], repeats=repeats,
                       timeout=role['timeout'], harness=harness, selection_only=True, expected_fixture_hashes=fixtures)
    summary = raw.get('summary', {})
    results = raw.get('results', [])
    expected = {(probe['id'], repeat): probe['should_trigger']
                for probe in probes for repeat in range(1, repeats + 1)}
    manifest = read_json(workspace / 'manifest.json')
    if (summary.get('controlled') is not True or summary.get('errors') != 0
            or summary.get('valid') != len(expected) or len(results) != len(expected)
            or {(row.get('eval_id'), row.get('repeat')): row.get('should_trigger') for row in results} != expected
            or any(row.get('status') != 'completed' or type(row.get('triggered')) is not bool for row in results)
            or not manifest.get('selection_entry_hash') or manifest.get('fixture_hashes') != fixtures
            or manifest.get('snapshot_hash') != curator._package_hash(skill)):
        raise ValueError('Curator native selection A/B was incomplete')
    path = workspace / 'trigger-results.json'
    counts = {key: summary[key] for key in ('tp', 'tn', 'fp', 'fn', 'valid')}
    passed = all(row['should_trigger'] is row['triggered'] for row in results)
    environment = results[0]['environment']
    signature = {key: environment[key] for key in ('server_version', 'configuration_fingerprint',
                                                  'background', 'plugins', 'controlled')}
    return passed, {'report': str(path), 'sha256': digest(path), 'environment': signature, **counts}


class MergeEvaluation:
    """Freeze both roles and evaluate exactly one proposed replacement."""

    def __init__(self, config, db, item, replacement, directory, guard, report):
        self.config, self.db, self.items = config, db, (item, replacement)
        self.directory, self.report = directory, report

        def check_approvals():
            # The worker reloads consent and verifies the original approval map.
            # Recheck the approved files of both roles against that map as well.
            guard()
            for name, approval in self._skill_approvals():
                if not approval_still_current(config, approval, name=name):
                    raise ValueError('Curator skill approval changed during evaluation')

        self.guard = check_approvals
        self.guard()
        inputs = directory / 'inputs'
        inputs.mkdir()
        self.roles, self.groups = _inputs(config, db, self.items, inputs)
        self.identity = _input_identity(self.roles)
        report.update(input_hash=self.identity, phases={})
        for role in self.roles:
            path = role['live']
            role['snapshot'] = directory / 'snapshots' / path.name
            copy_tree(path, role['snapshot'], skill=True)
            if (curator._package_hash(path), tree_modes(path)) != (role['item']['version'], role['item']['modes']):
                raise ValueError('Curator source changed while taking its snapshot')
            if curator._package_hash(role['snapshot']) != _evaluation_hash(path):
                raise ValueError('Curator evaluation snapshot differs from its source')

    def evaluate(self, phase):
        records = self.report['phases'][phase] = []
        passed = True
        destination = self.roles[1]['snapshot']
        with model_inputs():
            guard_model_input(lambda _: self.guard())
            for role in self.roles:
                name = role['item']['name']
                for harness, models in role['options'].items():
                    stage = self.directory / phase / name / harness
                    result = {'skill': name, 'harness': harness, 'model': models['model'],
                              'repeats': role['repeats'], 'results': {}}
                    records.append(result)
                    for key in ('quality', 'selection_before', 'selection_after'):
                        workspace = stage / key
                        result['results'][key] = {'workspace': str(workspace)}
                        if key == 'quality':
                            good, receipt = _quality(self.config, role, destination, phase, workspace,
                                                     harness, models, self.guard)
                        else:
                            original = key == 'selection_before'
                            skill = role['snapshot'] if original else destination
                            good, receipt = _selection(self.config, role, skill, phase, workspace,
                                                       harness, models, self.guard)
                        result['results'][key].update(receipt)
                        if key != 'selection_before':
                            passed &= good
                    receipts = result['results']
                    if receipts['selection_before']['environment'] != receipts['selection_after']['environment']:
                        raise ValueError('Curator native selection environment changed across arms')
        return passed

    def _skill_approvals(self):
        for item in self.items:
            name = item['name']
            if {'train', 'holdout'} <= self.config['skills'][name].keys():
                yield name, require_model_approval(self.config, name=name)

    def _approved_inputs(self):
        for name, approval in self._skill_approvals():
            for record in approved_skill_files(approval[name]):
                yield self.config['root'] / relative_path(record['path']), record['sha256']

    def _pin_evidence(self, path, expected, kind):
        checksum, size = _evidence_digest(path)
        if checksum != expected:
            raise ValueError(f'Curator {kind} changed during evaluation')
        self._checked_files[path] = (checksum, size, kind)

    def verify_after_move(self):
        # The source is no longer at its old path. Recheck only the pinned
        # inputs and reports, using the lengths verified before moving.
        for path, (expected, size, kind) in self._checked_files.items():
            if _evidence_digest(path, size, kind=kind)[0] != expected:
                raise ValueError(f'Curator {kind} changed during archival')

    def verify_current(self):
        self.guard()
        fresh = Path(mkdtemp(prefix='recheck-', dir=self.directory))
        roles, _ = _inputs(self.config, self.db, self.items, fresh)
        if _input_identity(roles) != self.identity:
            raise ValueError('Curator inputs changed after evaluation')
        self._checked_files = {}
        for path, expected in self._approved_inputs():
            self._pin_evidence(path, expected, 'approved input')
        reports = {}
        for records in self.report['phases'].values():
            for record in records:
                for result in record['results'].values():
                    path = Path(result['report'])
                    if path.parent != Path(result['workspace']) or not path.is_relative_to(self.directory):
                        raise ValueError('Curator evaluation receipt is outside its workspace')
                    self._pin_evidence(path, result['sha256'], 'evaluation receipt')
                    reports[str(path)] = result['sha256']
        return {'input_hash': self.identity, 'reports': reports}


def require_independent_plans(evaluations):
    # A fallback cannot validate on prompts or fixture data used to choose it.
    train = set().union(*(evaluation.groups['train'] for evaluation in evaluations))
    holdout = set().union(*(evaluation.groups['holdout'] for evaluation in evaluations))
    if train & holdout:
        raise ValueError('Curator alternative plans share training and holdout cases')
    roles = [role for evaluation in evaluations for role in evaluation.roles]
    guard_independent_inputs(evaluations[0].config, roles, {prompt for kind, prompt in holdout if kind == 'prompt'})


def resource_attempts(curator_report, state):
    for attempt in curator_report.get('merge_evaluations', []):
        for phase, records in attempt.get('phases', {}).items():
            for record in records:
                harness = record['harness']
                for mode, result in record['results'].items():
                    workspace = Path(result['workspace'])
                    if mode == 'quality':
                        for marker in (workspace / 'runs').glob('*/*/*/run.json'):
                            yield from _attempts(marker.parent, state, f'curator.{phase}.quality', harness)
                    else:
                        for sample in _eval_attempts(workspace, state, harness, trigger=True):
                            yield {**sample, 'stage': f'curator.{phase}.{sample["stage"]}'}
