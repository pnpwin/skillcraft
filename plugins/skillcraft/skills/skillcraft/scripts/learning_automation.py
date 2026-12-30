"""Configuration and input approval for opt-in scheduled SkillCraft Learning."""
from hashlib import sha256
from pathlib import Path
import re

from scripts.learning import dataset_snapshot, local_path
from scripts.learning_defaults import DEFAULT_MAX_CANDIDATES_PER_BATCH
from scripts.inputs import input_specs
from scripts.utils import digest

SKILL_NAME = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')


CONTINUOUS_DEFAULTS = {
    'after_turn': {'enabled': True, 'tool_iterations': 10, 'on_correction': True,
                   'on_verified_repair': True, 'on_skill_gap': True},
    'scheduler': {'enabled': True, 'idle_minutes': 15, 'drain_queue': True, 'retry_transient_errors': True},
    'continuous_learning': {'semantic_grouping': True, 'reconsider_on_new_evidence': True,
                            'track_reuse_after_patch': True, 'detect_regressions': True, 'curator': True,
                            'archive_unused_after_days': None, 'merge_covered_skills': False,
                            'rollback_on_regression': False, 'optimize_description': False},
}


AUTOMATIC_CONTINUOUS = {
    **CONTINUOUS_DEFAULTS['continuous_learning'],
    'archive_unused_after_days': 90,
    'merge_covered_skills': True,
    'rollback_on_regression': True,
    'optimize_description': True,
}
AUTOMATIC_PERIODIC = {'mode': 'improve', 'adaptive_interval': True, 'max_skills_per_batch': 10}


def options(policy, section):
    defaults = CONTINUOUS_DEFAULTS[section]
    value = policy.get(section, {})
    if not isinstance(value, dict) or set(value) - defaults.keys():
        raise ValueError(f'Unsupported automation.{section} settings')
    for key, setting in value.items():
        default = defaults[key]
        if default is None and setting is None:
            continue
        if type(default) is bool:
            if type(setting) is bool:
                continue
        elif type(setting) is int and 1 <= setting <= 365000:
            continue
        raise ValueError(f'Invalid automation.{section}.{key}')
    return {**defaults, **value}


def default_automation(harnesses):
    """The default Learning policy for an owner-activated installation."""
    return {
        'reflect': True, 'create': True, 'improve': True, 'auto_apply': True,
        'ab_before_apply': False, 'interval_days': 1,
        'max_candidates_per_batch': DEFAULT_MAX_CANDIDATES_PER_BATCH,
        'harnesses': harnesses,
        **{key: dict(values) for key, values in CONTINUOUS_DEFAULTS.items()},
        'continuous_learning': dict(AUTOMATIC_CONTINUOUS),
        'periodic_review': dict(AUTOMATIC_PERIODIC),
    }


def automatic_policy(scope, harness, model):
    from scripts.harness import model_ref

    model_ref(model, harness)
    return {
        'schema_version': 1, 'enabled': True, 'scope': scope, 'selection': 'all',
        'sources': ['sessions', 'evals'],
        'automation': default_automation({harness: {'model': model}}),
    }


def selection_mode(raw):
    """Default to dynamic local discovery, preserving v1 source allowlists."""
    if 'selection' in raw:
        return raw['selection']
    skills = raw.get('skills')
    # A v1 policy with an explicit source list could already be approved.
    # Never expand that grant to other directories after an upgrade.
    if isinstance(skills, dict) and any(isinstance(item, dict) and 'source' in item
                                        for item in skills.values()):
        return 'explicit'
    return 'all'


PERMISSIONS = ('capture', 'background', 'comparison', 'publication')
# One text-only comparison (up to three solvers and one blind grader).
# Seal the limits with the grant so an upgrade cannot silently raise them.
FOLLOWUP_LIMITS = {'max_calls_24h': 4, 'max_input_bytes_24h': 512_000}


def permission_settings(value):
    if (not isinstance(value, dict) or value.keys() - set(PERMISSIONS)
            or any(type(flag) is not bool for flag in value.values())):
        raise ValueError('Learning permissions accept boolean capture, background, comparison and publication')
    return value


def permits(config, action):
    """Unmodified v1 callers still perform their existing operation-specific checks."""
    if action == 'comparison':
        policy = config.get('automation') or {}
        return bool(policy.get('ab_before_apply') is True
                    and policy.get('permissions', {}).get('comparison', True))
    return config.get('learning_permissions', {}).get(action, True)


def capture_tasks(policy):
    """Full task retention used to be implicit only in the no-A/B Reflect workflow."""
    return bool(policy and policy.get('reflect') and (policy.get('create') or policy.get('improve'))
                and policy.get('permissions', {}).get('capture', policy.get('ab_before_apply') is False))


def apply_permissions(config, raw):
    """Resolve after checking the original policy and marker. Never rewrite a v1 grant."""
    policy = config['automation']
    if policy is None:
        # A collection-only marker must still honor an authored intake denial.
        if (config.get('automation_needs_approval') and isinstance(raw.get('automation'), dict)
                and permission_settings(raw['automation'].get('permissions', {})).get('capture') is False):
            config['sources'] = []
        return config
    requested = policy.get('permissions', {})
    capture = bool(config['sources']) and requested.get('capture', True)
    background = requested.get('background', True)
    compare = permits(config, 'comparison')
    publish = (requested.get('publication', True) and policy['auto_apply']
               and (not policy['ab_before_apply'] or compare))
    config['learning_permissions'] = {
        'capture': capture, 'background': background, 'comparison': compare, 'publication': publish,
    }
    config['permission_source'] = ('managed' if config['managed_defaults'] else
                                   'explicit' if 'permissions' in raw['automation'] else 'legacy')
    if not capture:
        config['configured_sources'] = config['sources']
        config['sources'] = []
    if not publish:
        policy['auto_apply'] = False
    return config


def permission_status(config):
    """Report the scope ceiling separately from per-skill and per-operation checks."""
    policy = config.get('automation') or {}
    if not policy:
        return {'source': 'approval_required' if config.get('automation_needs_approval') else 'checkpoints',
                'capture': bool(config['sources'])}
    flags = config['learning_permissions']
    reasons = {}
    for action, allowed in flags.items():
        if not allowed:
            reasons[action] = 'disabled_by_policy'
    if not policy['ab_before_apply']:
        reasons['comparison'] = 'ab_before_apply_false'
    elif not flags['comparison']:
        reasons['publication'] = 'required_comparison_disabled'
    if not flags['background']:
        reasons['worker'] = 'background_disabled'
    return {'source': config['permission_source'], **flags,
            'requested': policy.get('permissions', {}),
            'task_content': bool(flags['capture'] and 'sessions' in config['sources'] and capture_tasks(policy)),
            'requires_ab': policy['ab_before_apply'], 'reasons': reasons}


def benefit_budget(policy):
    """Only explicit, bounded, separately approved requests can use a judge."""
    settings = policy.get('benefit_judge', {})
    limits = ('max_calls_24h', 'max_input_bytes_24h')
    if (not isinstance(settings, dict) or set(settings) - {'enabled', *limits}
            or type(settings.get('enabled', False)) is not bool
            or any(type(settings[k]) is not int or not 1 <= settings[k] < 2**63 for k in limits if k in settings)
            or (settings.get('enabled') and any(k not in settings for k in limits))):
        raise ValueError('automation.benefit_judge needs boolean enabled and positive integer budgets '
                         'max_calls_24h and max_input_bytes_24h when enabled')
    return settings if settings.get('enabled') else {}


def parse_automation(raw):
    if 'automation' not in raw:
        return None
    value = raw['automation']
    defaults = raw.get('defaults', {})
    if not isinstance(value, dict) or not isinstance(defaults, dict):
        raise ValueError('automation must be an object')
    flags = {'create', 'improve', 'auto_apply', 'reflect', 'ab_before_apply', 'followup_comparisons'}
    for section in CONTINUOUS_DEFAULTS:
        if section in value:
            options(value, section)
    permission_settings(value.get('permissions', {}))
    benefit_budget(value)
    accepted = flags | CONTINUOUS_DEFAULTS.keys() | {'permissions', 'interval_days', 'max_candidates_per_batch',
                'cases', 'harnesses', 'periodic_review', 'benefit_judge'}
    if set(value) - accepted:
        raise ValueError('Unsupported automation settings')
    selection = selection_mode(raw)
    # Only an enabled implicit-all scope gets the new default. Standalone
    # automation fragments and previously valid v1 policies stay strict.
    implicit_all = raw.get('enabled') is True and 'selection' not in raw and selection == 'all'
    policy = {'create': False, 'improve': False, 'auto_apply': False, 'ab_before_apply': not implicit_all,
              'interval_days': 1 if value.get('reflect') is True else 7,
              'max_candidates_per_batch': DEFAULT_MAX_CANDIDATES_PER_BATCH,
              'cases': {}, 'harnesses': defaults.get('harnesses', {}),
              **value}
    if any(type(policy[key]) is not bool for key in flags if key in policy):
        raise ValueError('automation.create, improve, auto_apply, reflect, ab_before_apply and '
                         'followup_comparisons must be booleans')
    if policy.get('reflect') and not (policy['create'] or policy['improve']):
        raise ValueError('automation.reflect requires create or improve')
    if any(type(policy[key]) is not int or policy[key] < 1
           for key in ('interval_days', 'max_candidates_per_batch')):
        raise ValueError('automation interval and candidate limit must be positive integers')
    if policy['create'] and selection != 'all':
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
    # Inherit the existing runner, consent and scope. No new runner or
    # dataset may be supplied by an implicit schedule.
    inherited = 'periodic_review' not in value and policy.get('reflect') and policy['improve']
    periodic_raw = AUTOMATIC_PERIODIC if inherited else value.get('periodic_review')
    if inherited or 'periodic_review' in value:
        if not isinstance(periodic_raw, dict):
            raise ValueError('automation.periodic_review must be an object')
        periodic_keys = {'enabled', 'include_existing', 'mode', 'interval_days', 'adaptive_interval',
                         'max_skills_per_batch',
                         'harnesses', 'optimizer'}
        if set(periodic_raw) - periodic_keys:
            raise ValueError('Unsupported automation.periodic_review settings')
        for flag in ('enabled', 'include_existing', 'adaptive_interval'):
            if flag in periodic_raw and type(periodic_raw[flag]) is not bool:
                raise ValueError(f'automation.periodic_review.{flag} must be boolean')
        # A switch on its own overrides the inherited Improve preset. Keep
        # the previous interpretation of custom policies (including {}).
        if (policy.get('reflect') and policy['improve'] and periodic_raw
                and periodic_raw.keys() <= {'enabled', 'include_existing'}):
            periodic_raw = {**AUTOMATIC_PERIODIC, **periodic_raw}
        daily_improve = (periodic_raw.get('adaptive_interval') is True
                         and periodic_raw.get('mode') == 'improve' and not policy['ab_before_apply'])
        periodic = {'mode': 'audit', 'interval_days': 1 if daily_improve else 7,
                    'max_skills_per_batch': 3, **periodic_raw}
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
        if periodic.get('enabled', True):
            policy['periodic_review'] = periodic
        else:
            policy.pop('periodic_review', None)
    cases = policy['cases']
    if not isinstance(cases, dict):
        raise ValueError('automation.cases must map topics to train and holdout paths')
    for name, paths in cases.items():
        if (not SKILL_NAME.fullmatch(name) or len(name) > 64 or not isinstance(paths, dict)
                or set(paths) != {'train', 'holdout'} or not all(isinstance(path, str) for path in paths.values())):
            raise ValueError('automation.cases requires a safe topic and train and holdout paths')
    return policy


def automation_approval(config, *, recheck=None):
    from scripts.approved_binary import describe
    from scripts.grade import FIXTURE_MULTISET_CHECK, check_input_name, check_snapshot, read_verified_check_file

    root = config['root']
    automation = config['automation']
    cases = {}
    for name, splits in automation['cases'].items():
        approved = cases[name] = {}
        for split, relative in splits.items():
            if recheck:
                recheck()
            path = local_path(root, relative)
            contents, rows = dataset_snapshot(path)
            fixtures = {}
            row_digests = set()
            for row in rows:
                if recheck and row.get('files'):
                    recheck()
                specs = input_specs(row.get('files', []), root)
                for entry in specs:
                    if recheck:
                        recheck()
                    source = Path(entry['source'])
                    if not source.resolve(strict=True).is_relative_to(root):
                        raise ValueError('Automation fixtures must be within the approved scope')
                    fixtures[source.relative_to(root).as_posix()] = digest(source)
                checks = row.get('checks')
                if isinstance(checks, list):
                    by_name = {spec['destination']: spec for spec in specs if spec['role'] != 'artifact'}
                    for check in checks:
                        if not isinstance(check, dict) or check.get('type') != FIXTURE_MULTISET_CHECK or 'row_fields' not in check:
                            continue
                        name = check_input_name(check)
                        if name not in by_name:
                            raise ValueError('A projected check requires an approved non-artifact fixture')
                        if recheck:
                            recheck()
                        source = Path(by_name[name]['source'])
                        data = read_verified_check_file(source, fixtures[source.relative_to(root).as_posix()])
                        result = check_snapshot(check, None, inputs={name: data}, include_input_identity=True)
                        row_digests.add(result['input_rows_sha256'])
            approved[split] = {'path': relative, 'sha256': sha256(contents).hexdigest(), 'fixtures': fixtures}
            if row_digests:
                approved[split]['input_rows_sha256'] = sorted(row_digests)
            if split == 'train':
                native_cases = [row['id'] for row in rows if row.get('native_artifact') is True]
                if native_cases:
                    approved[split]['native_artifacts'] = native_cases
    codex = automation['harnesses'].get('codex', {})
    if recheck and 'binary' in codex:
        recheck()
    result = {'cases': cases, 'binary': describe(codex['binary']) if 'binary' in codex else None}
    if automation.get('followup_comparisons') is True:
        result['followup_comparisons'] = dict(FOLLOWUP_LIMITS)
    periodic = automation.get('periodic_review')
    # Existing owner approvals bind the authored policy and its runner.
    # An inherited schedule adds no new runner, optimizer, or case inputs.
    if periodic is not None and not config.get('periodic_inherited'):
        result['periodic_review'] = periodic
    return result


def projected_splits_overlap(approved):
    train = (approved.get('train') or {}).get('input_rows_sha256', ())
    holdout = (approved.get('holdout') or {}).get('input_rows_sha256', ())
    return not set(holdout).isdisjoint(train)
