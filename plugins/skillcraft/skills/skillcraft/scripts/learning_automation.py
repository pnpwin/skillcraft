"""Configuration and input approval for opt-in scheduled SkillCraft Learning."""
from hashlib import sha256
from pathlib import Path
import re

from scripts.learning import dataset_snapshot, local_path
from scripts.inputs import input_specs
from scripts.utils import digest

SKILL_NAME = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')


def default_automation(harnesses):
    """The default Learning policy for an owner-activated installation."""
    return {
        'reflect': True, 'create': True, 'improve': True, 'auto_apply': True,
        'ab_before_apply': False, 'interval_days': 7, 'max_candidates_per_batch': 3,
        'harnesses': harnesses,
    }


def automatic_policy(scope, harness, model):
    from scripts.harness import model_ref

    model_ref(model, harness)
    return {
        'schema_version': 1, 'enabled': True, 'scope': scope, 'selection': 'all',
        'sources': ['sessions', 'evals'],
        'automation': default_automation({harness: {'model': model}}),
    }


def parse_automation(raw):
    if 'automation' not in raw:
        return None
    value = raw['automation']
    defaults = raw.get('defaults', {})
    if not isinstance(value, dict) or not isinstance(defaults, dict):
        raise ValueError('automation must be an object')
    flags = {'create', 'improve', 'auto_apply', 'reflect', 'ab_before_apply'}
    accepted = flags | {'interval_days', 'max_candidates_per_batch',
                'cases', 'harnesses', 'periodic_review'}
    if set(value) - accepted:
        raise ValueError('Unsupported automation settings')
    policy = {'create': False, 'improve': False, 'auto_apply': False, 'ab_before_apply': True, 'interval_days': 7,
              'max_candidates_per_batch': 3, 'cases': {}, 'harnesses': defaults.get('harnesses', {}),
              **value}
    if any(type(policy[key]) is not bool for key in flags if key in policy):
        raise ValueError('automation.create, improve, auto_apply, reflect and ab_before_apply must be booleans')
    if policy.get('reflect') and not (policy['create'] or policy['improve']):
        raise ValueError('automation.reflect requires create or improve')
    if any(type(policy[key]) is not int or policy[key] < 1
           for key in ('interval_days', 'max_candidates_per_batch')):
        raise ValueError('automation interval and candidate limit must be positive integers')
    if policy['create'] and raw.get('selection') != 'all':
        raise ValueError('Automatic creation requires selection all')
    # Before installation a draft has no per-skill settings to inherit from.
    policy['new_skill'] = {key: defaults[key] for key in ('repeats', 'timeout', 'editable') if key in defaults}
    if policy['auto_apply'] and not (policy['create'] or policy['improve']):
        raise ValueError('automation.auto_apply requires create or improve')
    if not isinstance(policy['harnesses'], dict) or set(policy['harnesses']) - {'codex', 'opencode', 'hermes'}:
        raise ValueError('automation.harnesses must contain supported harness settings')
    for settings in policy['harnesses'].values():
        if not isinstance(settings, dict) or not isinstance(settings.get('model'), str) or not settings['model']:
            raise ValueError('Each automation harness requires a model')
    periodic_raw = value.get('periodic_review')
    periodic = None
    if 'periodic_review' in value:
        if not isinstance(periodic_raw, dict):
            raise ValueError('automation.periodic_review must be an object')
        periodic_keys = {'mode', 'interval_days', 'max_skills_per_batch', 'harnesses', 'optimizer'}
        if set(periodic_raw) - periodic_keys:
            raise ValueError('Unsupported automation.periodic_review settings')
        periodic = {'mode': 'audit', 'interval_days': 7, 'max_skills_per_batch': 3, **periodic_raw}
        periodic['harnesses'] = policy['harnesses']
        if 'harnesses' in periodic_raw:
            requested = periodic_raw['harnesses']
            if (not isinstance(requested, dict) or set(requested) - {'codex', 'opencode', 'hermes'}
                    or any(not isinstance(settings, dict) for settings in requested.values())):
                raise ValueError('automation.periodic_review.harnesses must be an object')
            periodic['harnesses'] = {
                harness: {**policy['harnesses'].get(harness, {}), **settings}
                for harness, settings in requested.items()
            }
        if periodic['mode'] not in {'audit', 'improve'}:
            raise ValueError('automation.periodic_review.mode must be audit or improve')
        if any(type(periodic[key]) is not int or periodic[key] < 1
               for key in ('interval_days', 'max_skills_per_batch')):
            raise ValueError('automation.periodic_review interval and skill limit must be positive integers')
        if not isinstance(periodic['harnesses'], dict) or set(periodic['harnesses']) - {'codex', 'opencode', 'hermes'}:
            raise ValueError('automation.periodic_review.harnesses must contain supported harness settings')
        profile_fields = {'codex': {'codex_home', 'binary'}, 'opencode': {'server'},
                          'hermes': {'home', 'python'}}
        from scripts.harness import model_ref
        for harness, settings in periodic['harnesses'].items():
            if (not isinstance(settings, dict)
                    or set(settings) - ({'model', 'optimizer_model', 'judge_model'} | profile_fields[harness])
                    or not isinstance(settings.get('model'), str) or not settings['model']):
                raise ValueError('Each periodic review harness requires a model')
            model_ref(settings['model'], harness)
            for key in ('optimizer_model', 'judge_model'):
                if key in settings:
                    if not isinstance(settings[key], str) or not settings[key]:
                        raise ValueError(f'Periodic review {key} must be a nonempty string')
                    model_ref(settings[key], harness)
            for key in profile_fields[harness] & settings.keys():
                if not isinstance(settings[key], str) or not settings[key]:
                    raise ValueError(f'Periodic review {harness}.{key} must be a nonempty string')
                if key in {'codex_home', 'binary', 'home', 'python'} and not Path(settings[key]).expanduser().is_absolute():
                    raise ValueError(f'Periodic review {harness}.{key} must be absolute')
        if 'harnesses' in periodic_raw and 'codex' in periodic['harnesses']:
            nested_binary = periodic['harnesses']['codex'].get('binary')
            outer_binary = policy['harnesses'].get('codex', {}).get('binary')
            if nested_binary is not None and nested_binary != outer_binary:
                raise ValueError('Periodic Codex binary must use the already approved automation binary')
        optimizer = periodic.get('optimizer')
        if optimizer is not None:
            if not isinstance(optimizer, dict):
                raise ValueError('automation.periodic_review.optimizer must be an object')
            harness = optimizer.get('harness')
            allowed_profile = {
                'codex': {'codex_home'},
                'opencode': {'server'},
                'hermes': {'home', 'python'},
            }
            if harness not in allowed_profile or set(optimizer) - ({'harness', 'model'} | allowed_profile[harness]):
                raise ValueError('Periodic optimizer must contain a supported harness and its profile fields')
            if not isinstance(optimizer.get('model'), str) or not optimizer['model']:
                raise ValueError('Periodic optimizer requires a model')
            model_ref(optimizer['model'], harness)
            for key, setting in optimizer.items():
                if key not in {'harness', 'model'} and (not isinstance(setting, str) or not setting):
                    raise ValueError(f'Periodic optimizer {key} must be a nonempty string')
                if key in {'codex_home', 'home', 'python'} and not Path(setting).expanduser().is_absolute():
                    raise ValueError(f'Periodic optimizer {key} must be absolute')
        policy['periodic_review'] = periodic
    cases = policy['cases']
    if not isinstance(cases, dict):
        raise ValueError('automation.cases must map topics to train and holdout paths')
    for name, paths in cases.items():
        if (not SKILL_NAME.fullmatch(name) or len(name) > 64 or not isinstance(paths, dict)
                or set(paths) != {'train', 'holdout'} or not all(isinstance(path, str) for path in paths.values())):
            raise ValueError('automation.cases requires a safe topic and train and holdout paths')
    return policy


def automation_approval(config):
    from scripts.approved_binary import describe

    root = config['root']
    automation = config['automation']
    cases = {}
    for name, splits in automation['cases'].items():
        approved = cases[name] = {}
        for split, relative in splits.items():
            path = local_path(root, relative)
            contents, rows = dataset_snapshot(path)
            fixtures = {}
            for row in rows:
                for entry in input_specs(row.get('files', []), root):
                    source = Path(entry['source'])
                    if not source.resolve(strict=True).is_relative_to(root):
                        raise ValueError('Automation fixtures must be within the approved scope')
                    fixtures[source.relative_to(root).as_posix()] = digest(source)
            approved[split] = {'path': relative, 'sha256': sha256(contents).hexdigest(), 'fixtures': fixtures}
    codex = automation['harnesses'].get('codex', {})
    result = {'cases': cases, 'binary': describe(codex['binary']) if 'binary' in codex else None}
    periodic = automation.get('periodic_review')
    if periodic is not None:
        result['periodic_review'] = periodic
    return result
