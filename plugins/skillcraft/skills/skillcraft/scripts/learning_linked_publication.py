"""Owner-authorized publication for exact linked skill sources."""
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from scripts.learning_promotion import (
    _changed_files, _matches_tree, promote, recover_exchange, requires_code_verification, rollback,
    tree_modes, write_recovery_record,
)
from scripts.utils import read_json, tree_hash

PROPOSAL = 'linked_proposal'
AUTO_APPLY = 'linked_auto_apply'


def validate_policy(value):
    if (not isinstance(value, dict) or set(value) - {'mode', 'target', 'patch_root'}
            or value.get('mode') not in (PROPOSAL, AUTO_APPLY)):
        raise ValueError('linked_publication requires mode linked_proposal or linked_auto_apply and an exact target')
    for key in ('target', 'patch_root'):
        if key == 'patch_root' and key not in value:
            continue
        path = value.get(key)
        if (not isinstance(path, str) or not path.isprintable()
                or not Path(path).is_absolute() or str(Path(path)) != path or '..' in Path(path).parts):
            raise ValueError(f'linked_publication.{key} must be a canonical absolute path')
    target = Path(value['target'])
    if 'patch_root' in value and not target.is_relative_to(Path(value['patch_root'])):
        raise ValueError('linked_publication.patch_root must contain the exact target')


def source_grant(settings):
    policy = settings.get('linked_publication')
    if not policy or settings.get('linked_target') != policy['target']:
        return None
    return {'source': settings['source'], **policy}


def _source_owner(config, name, source):
    """An exact publication grant cannot override the source project's own policy."""
    from scripts.learning import (approval_still_current, config_for, has_project_boundary,
                                  learning_policy_source, require_model_approval, skill_source)
    from scripts.learning_automation import automation_approval

    policy = learning_policy_source(source, allow_defaults=True)
    if (policy is None or policy[0] == config['root']
            or (policy[0] == Path.home().resolve() and has_project_boundary(source, policy[0]))):
        # An independently enrolled owner is optional for a plain source checkout.
        return None
    owner = config_for(source, trusted_internal=True)
    settings = owner.get('skills', {}).get(name) if owner else None
    if (not settings or owner['root'] != policy[0] or 'linked_target' in settings
            or name in owner.get('excluded_skills', ()) or not source.is_relative_to(owner['root'])
            or skill_source(owner, settings) != source or owner.get('automation_needs_approval')
            or (owner.get('automation') is not None and automation_approval(owner) != owner.get('automation_inputs'))):
        raise ValueError('The linked source owner has not approved this skill')
    approval = require_model_approval(owner, name=name)
    if (not approval_still_current(owner, approval, name=name)
            or ('holdout' in settings and not approval.get(name, {}).get('datasets', {}).get('holdout'))):
        raise ValueError('The linked source owner inputs changed')
    return owner


def _owner_inputs(owner):
    from contextlib import closing
    import sqlite3
    from scripts.learning_reflection import _holdout_cases

    if owner is None:
        return None, []
    journal = owner['state'] / 'journal.sqlite'
    if journal.is_symlink():
        raise ValueError('Linked owner journal must be local')
    if journal.exists():
        with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            cases = _holdout_cases(owner, db)
    else:
        cases = _holdout_cases(owner, None)
    return (owner['root'], owner['fingerprint'], owner['approval'], owner.get('automation_inputs')), cases


def owner_guard(config, name, source):
    from scripts.learning_reflection import _holdout_text_matches
    from scripts.learning_tasks import catalog_guard
    from scripts.runtime import guard_model_input

    owner = _source_owner(config, name, source)
    snapshot = _owner_inputs(owner)
    matches, _ = _holdout_text_matches(snapshot[1], task_text=True)
    protected = catalog_guard(owner) if owner else lambda path, data: False

    def check(prompt):
        # A new owner policy or a changed holdout invalidates the prepared input.
        # This also runs at the provider boundary and after retry backoff.
        if _owner_inputs(_source_owner(config, name, source)) != snapshot:
            raise PermissionError('Linked source owner approval changed before model launch')
        if prompt is not None and snapshot[1] and matches(prompt):
            raise PermissionError('Model input overlaps the linked source owner holdout')

    guard_model_input(check)
    return protected


def revision_guard(config, name, settings, source):
    from scripts.learning_experience import holdout_resource_guard

    protected = holdout_resource_guard(config)
    if not source_grant(settings):
        return protected
    owner = owner_guard(config, name, source)
    return lambda path, data: protected(path, data) or owner(path, data)


def current_source(config, name, settings):
    from scripts.learning import skill_source
    from scripts.learning_profile import reload_policy

    grant = source_grant(settings)
    current = reload_policy(config)
    if (not grant or not current or current['root'] != config['root']
            or current['state'] != config['state'] or current['fingerprint'] != config['fingerprint']
            or current['skills'].get(name) != config['skills'].get(name)
            or source_grant(current['skills'].get(name, {})) != grant
            or (current.get('linked_publication_approval') or {}).get(name) != grant):
        raise ValueError('The linked source or its owner publication approval changed; re-enable Learning')
    source = skill_source(current, settings)
    if any((source / marker).exists() or (source / marker).is_symlink()
           for marker in ('.git', '.arc', '.hg', '.svn')):
        raise ValueError('A linked publication target must be a skill directory inside its source checkout')
    return current, source, grant


def _check_snapshots(config, name, source, original, candidate, version, candidate_hash):
    from scripts.compliance import require_standard
    from scripts.learning_reflection import collision_roots

    if (not _matches_tree(source, version, tree_modes(original)) or tree_hash(original) != version
            or tree_hash(candidate) != candidate_hash or tree_modes(original) != tree_modes(candidate)):
        raise ValueError('Linked publication snapshots or file modes changed')
    if not _changed_files(original, candidate) or requires_code_verification(original, candidate):
        raise ValueError('Linked publication currently supports edits to existing text files')
    for snapshot in (original, candidate):
        if any(set(path.relative_to(snapshot).parts) & {'.git', '.arc', '.hg', '.svn'}
               for path in snapshot.rglob('*')):
            raise ValueError('Version control metadata is outside the linked skill package')
    require_standard(candidate)
    # The canonical source and its selected alias are both expected. A same-name
    # installation elsewhere must not turn a verified update into an ambiguous one.
    alias = config['root'] / config['skills'][name]['source']
    for root in collision_roots(config):
        for parent, directories, _ in os.walk(root, followlinks=False):
            for entry in directories:
                path = Path(parent) / entry
                if entry.casefold() == name.casefold() and path not in (source, alias):
                    raise ValueError(f'Linked skill has a competing same-name entry in {root}')


def _patch(directory, source, original, candidate, grant, candidate_hash):
    root = Path(grant.get('patch_root', str(source)))
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError('The approved patch root changed')
    relative = source.relative_to(root)
    with tempfile.TemporaryDirectory(prefix='patch-check-', dir=directory) as scratch:
        scratch = Path(scratch)
        clean, revised = scratch / 'a', scratch / 'b'
        shutil.copytree(original, clean / relative)
        shutil.copytree(candidate, revised / relative)
        # The checkout and the harness environment do not select executables
        # or supply credentials/configuration to this local snapshot check.
        system_path = os.pathsep.join(path for path in os.defpath.split(os.pathsep) if os.path.isabs(path))
        git = shutil.which('git', path=system_path)
        if not git:
            raise ValueError('Linked publication requires an installed system Git')
        git_env = {'PATH': system_path, 'HOME': str(scratch), 'LC_ALL': 'C',
                   'GIT_CEILING_DIRECTORIES': str(scratch), 'GIT_CONFIG_GLOBAL': os.devnull,
                   'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'}
        diff = subprocess.run(
            [git, 'diff', '--no-index', '--no-prefix', '--no-ext-diff', '--no-textconv',
             '--binary', '--', 'a', 'b'], cwd=scratch, env=git_env, capture_output=True, timeout=30,
        )
        if diff.returncode != 1 or not diff.stdout:
            raise ValueError('Could not generate an exact linked skill patch')
        result = subprocess.run([git, 'apply', '--whitespace=nowarn', '-'],
                                cwd=clean, env=git_env, input=diff.stdout, capture_output=True, timeout=30)
        if result.returncode or not _matches_tree(clean / relative, candidate_hash, tree_modes(candidate)):
            raise ValueError('The linked patch did not reconstruct the verified candidate')
    return diff.stdout


def _catalog(config, name, settings, source, harnesses, version):
    from scripts.learning_candidates import native_catalog_probe, verify_catalog
    from scripts.learning_worker import approved_runner

    catalogs = {}
    for harness, models in harnesses.items():
        with approved_runner(config, harness, models, skill_name=name):
            options = {'linked_alias': settings['source']} if harness == 'opencode' else {}
            probe = native_catalog_probe(config['root'], harness, {harness: models['model']}, **options)
            evidence = verify_catalog(source, harness=harness, catalog_probe=probe)
        if not evidence['verified'] or evidence['target_hash'] != version:
            raise ValueError(f'{harness} did not resolve the promoted linked version')
        catalogs[harness] = evidence
    return catalogs


def _auto_allowed(config, name, *, reflection=False):
    policy = config.get('automation') or {}
    return (not config.get('hermes') and not config.get('managed_defaults')
            and not config.get('automation_needs_approval')
            and config['skills'][name].get('auto_apply') is not False
            and policy.get('reflect' if reflection else 'improve') is True
            and policy.get('improve') is True and policy.get('auto_apply') is True)


def publish(config, name, settings, original, candidate, directory, *, version, candidate_hash,
            receipt, harnesses, verify_review, reflection=False, extra_check=None, proposal_only=False, rationale=None):
    """Make a replay-checked local patch and optionally activate its reviewed snapshot."""
    from scripts.learning import enrollment_lock
    from scripts.learning_automation import automation_approval

    if not harnesses:
        raise ValueError('Linked publication requires an independent review and approved harness')
    current, source, grant = current_source(config, name, settings)
    _check_snapshots(current, name, source, original, candidate, version, candidate_hash)
    verify_review(current, original, candidate, receipt)
    delta = _patch(directory, source, original, candidate, grant, candidate_hash)
    metadata = {'mode': grant['mode'], 'skill': name, 'alias': grant['source'], 'source': str(source),
                'patch_root': grant.get('patch_root', str(source)), 'source_hash': version,
                'candidate_hash': candidate_hash, 'patch_sha256': sha256(delta).hexdigest(),
                'source_modes': tree_modes(original), 'candidate_modes': tree_modes(candidate),
                'policy_hash': current['fingerprint'], 'review': receipt,
                'checks': ['skill_standard', 'unchanged_file_modes', 'independent_revision_review',
                           'patch_reconstructed_candidate']}
    # Keep the draft independent of private paths, evidence, and reviewer text.
    metadata['pull_request'] = {
        'title': f'Update {name} instructions',
        'body': (f'Apply the reviewed text changes for {name} from the attached change.patch.\n\n'
                 'Skill metadata and file modes were checked. An independent reviewer examined the change. '
                 'Replaying the patch on a clean source snapshot produced the reviewed candidate.\n\n'
                 f'Base skill hash `{version}`\n\nCandidate skill hash `{candidate_hash}`\n\n'
                 f'Patch SHA-256 `{metadata["patch_sha256"]}`\n\n'
                 'Please check the patch against the current checkout and run the repository acceptance checks.'),
    }
    if rationale:
        metadata['rationale'] = rationale
    result = {'status': 'linked_patch_ready', 'name': name,
              'patch': str(directory / 'change.patch'), 'proposal': str(directory / 'proposal.json')}

    def check_policy():
        live, target, _ = current_source(config, name, settings)
        if target != source or live.get('automation_inputs') != config.get('automation_inputs'):
            raise ValueError('The linked source changed during publication')
        if live.get('automation') is not None and automation_approval(live) != live.get('automation_inputs'):
            raise ValueError('Approved automation inputs changed during linked publication')
        protected = revision_guard(live, name, settings, source)
        for path in _changed_files(original, candidate):
            if any(protected(source / path, (tree / path).read_bytes()) for tree in (original, candidate)):
                raise ValueError('Linked publication overlaps a protected holdout')
        return live

    with enrollment_lock(config['root']):
        current = check_policy()
        if extra_check:
            extra_check()
        if not _matches_tree(source, version, metadata['source_modes']):
            raise ValueError('Linked source changed before proposal export')
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as patch_file:
            patch_file.write(delta)
            patch_file.flush()
            os.fsync(patch_file.fileno())
        os.replace(patch_file.name, directory / 'change.patch')
        write_recovery_record(directory / 'proposal.json', metadata)
        if proposal_only or grant['mode'] != AUTO_APPLY or not _auto_allowed(current, name, reflection=reflection):
            return result
        from scripts.learning_curator import SKILL_ROOTS, automatic_revision, pinned_source

        def pin_roots(scope):
            # Curator can pin a local package even without Learning enrollment.
            # Only native collection layouts (including one Hermes category)
            # identify an owner in an otherwise unmarked checkout.
            owner = _source_owner(scope, name, source)
            roots = {owner['root']} if owner else set()
            if source.is_relative_to(scope['root']):
                roots.add(scope['root'])
            for layout in SKILL_ROOTS:
                if source.parent.match(layout):
                    roots.add(source.parents[len(Path(layout).parts)])
            if source.parent.parent.match('.hermes/skills'):
                roots.add(source.parents[3])
            return sorted(roots)

        owner_roots = pin_roots(current)
        if any(pinned_source(root, source) for root in owner_roots):
            return {**result, 'reason': 'The source owner pinned this skill.'}
        if source.parent.stat().st_dev != config['state'].stat().st_dev:
            raise ValueError('Linked auto-apply requires the source and private state on the same filesystem')

        def before_write(live, staged):
            fresh = check_policy()
            if live != source or not _auto_allowed(fresh, name, reflection=reflection):
                raise ValueError('The linked source publication permission changed')
            verify_review(fresh, live, staged, receipt)
            if pin_roots(fresh) != owner_roots:
                raise ValueError('The linked source owner changed during publication')
            for root in owner_roots:
                pins.enter_context(automatic_revision(root, live))
            # At most one tree swap can be in flight under the scope's worker
            # lock. Retain the exact pre-authorized rollback even on unenrollment.
            if pending.exists() or pending.is_symlink():
                raise ValueError('Recover the previous linked publication before another swap')
            write_recovery_record(pending, {
                'root': str(current['root']), 'source': str(live),
                'record': directory.relative_to(current['state']).as_posix(),
                'proposal_sha256': sha256((directory / 'proposal.json').read_bytes()).hexdigest(),
            })

        pending = current['state'] / 'linked-pending.json'
        with ExitStack() as pins:
            promotion = promote(source, candidate, version, config['state'],
                                track_directory_identity=True,
                                expected_candidate_hash=candidate_hash,
                                expected_source_modes=metadata['source_modes'],
                                expected_candidate_modes=metadata['candidate_modes'],
                                record_path=directory / 'promotion.json', before_write=before_write)
        try:
            check_policy()
            catalogs = _catalog(current, name, settings, source, harnesses, candidate_hash)
            check_policy()
            if not recover_exchange(source, promotion, config['state'], require_directory_identity=True):
                raise ValueError('The linked skill changed during catalog verification')
            result.update(status='applied', catalogs=catalogs, promotion=promotion)
            write_recovery_record(directory / 'publication.json', result)
        except Exception as error:
            # Every failed verification (including malformed native receipts)
            # must restore the exact prior tree. Process loss is handled by resume.
            reverted = rollback(source, promotion, config['state'],
                                require_directory_identity=True,
                                record_path=directory / 'catalog-rollback.json')
            result.update(status='blocked', reason=str(error), rollback=reverted)
            write_recovery_record(directory / 'publication.json', result)
        pending.unlink(missing_ok=True)
    return result


def rollback_reflect(config, identity):
    from scripts.learning import enrollment_lock
    from scripts.learning_worker import project_lock

    if not re.fullmatch(r'[0-9a-f]{64}', identity):
        raise ValueError('Invalid linked Reflect publication ID')
    directory = config['state'] / 'linked-patches' / identity
    with project_lock(config), enrollment_lock(config['root']):
        return _rollback_record(config, directory)


def _rollback_record(config, directory, *, automatic=False):
    if directory.resolve(strict=True) != directory:
        raise ValueError('Linked rollback requires a private publication record')
    proposal_path = directory / 'proposal.json'
    if proposal_path.is_symlink() or not proposal_path.is_file():
        raise ValueError('No verified linked proposal was recorded')
    record = read_json(proposal_path)
    name = record['skill']
    settings = config['skills'][name]
    current, source, grant = current_source(config, name, settings)
    if grant['mode'] != AUTO_APPLY or str(source) != record['source'] or grant['source'] != record['alias']:
        raise ValueError('Linked rollback requires current approval for the original source')
    return _restore_snapshot(current, directory, source, record, automatic=automatic)


def _matches_proposal(proposal, promotion):
    return all(promotion.get(key) == proposal[field] for key, field in (
        ('source', 'source'), ('before_hash', 'source_hash'), ('after_hash', 'candidate_hash'),
        ('before_modes', 'source_modes'), ('after_modes', 'candidate_modes')))


def _restore_snapshot(current, directory, source, record, *, automatic=False, defer_owner_edit=False):
    promotion_path = directory / 'promotion.json'
    if promotion_path.is_symlink() or not promotion_path.is_file():
        raise ValueError('No linked publication swap was recorded')
    promotion = read_json(promotion_path)
    backup = Path(promotion['backup'])
    if (backup.parent != current['state'] / 'snapshots' or backup.resolve(strict=True) != backup
            or promotion['backup_hash'] != record['source_hash']):
        raise ValueError('Linked rollback backup is outside the verified private state')
    if not _matches_proposal(record, promotion):
        raise ValueError('Linked rollback record differs from the verified proposal')
    if _matches_tree(source, promotion['before_hash'], promotion['before_modes']):
        return {'status': 'already_restored', 'source': str(source)}
    if defer_owner_edit and promotion.get('directory_identity'):
        from scripts.learning_promotion import directory_identity

        if (directory_identity(source) != promotion['directory_identity']
                or not _matches_tree(source, promotion['after_hash'], promotion['after_modes'])):
            # The linked marker still prevents another swap. Leave this tree
            # alone while the worker handles separately authorized tasks.
            return None
    return rollback(source, promotion, current['state'], record_path=directory / 'rollback.json',
                    require_directory_identity=automatic)


def _read_linked_receipt(path):
    from scripts.learning_defaults import _owner_file

    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    contents = _owner_file(path) if info.st_nlink == 1 else None
    if contents is None:
        raise ValueError('Unsafe linked publication receipt')
    receipt = json.loads(contents[0])
    if not isinstance(receipt, dict):
        raise ValueError('Invalid linked publication receipt')
    return receipt


def terminal_publication(directory, proposal, promotion):
    """Verify a terminal linked result against its proposal and durable swaps."""
    result = _read_linked_receipt(directory / 'publication.json')
    if result is None:
        return None
    if (not proposal or proposal.get('mode') != AUTO_APPLY or not promotion
            or not promotion.get('directory_identity') or not _matches_proposal(proposal, promotion)):
        raise ValueError('Terminal linked publication has no matching promotion record')

    swap_fields = ('source', 'before_hash', 'after_hash', 'before_modes', 'after_modes',
                   'directory_identity', 'exchange_stage')
    source = promotion['source']
    after_hash = promotion['after_hash']
    if result.get('status') == 'applied':
        checked = result.get('promotion')
        catalogs = result.get('catalogs')
        if (isinstance(checked, dict) and all(checked.get(key) == promotion[key] for key in swap_fields)
                and isinstance(catalogs, dict) and catalogs
                and all(isinstance(item, dict) and item.get('harness') == harness
                        and item.get('verified') is True and item.get('target_path') == source
                        and item.get('target_hash') == after_hash and item.get('loaded_hash') == after_hash
                        for harness, item in catalogs.items())):
            return result
    if result.get('status') == 'blocked':
        restored = result.get('rollback')
        if isinstance(restored, dict) and restored.get('source') == source:
            if restored.get('status') == 'already_restored':
                target = Path(source)
                if (target.resolve(strict=True) == target
                        and _matches_tree(target, promotion['before_hash'], promotion['before_modes'])):
                    return result
            elif (restored.get('before_hash') == after_hash and restored.get('after_hash') == promotion['before_hash']
                  and restored.get('before_modes') == promotion['after_modes']
                  and restored.get('after_modes') == promotion['before_modes'] and restored.get('directory_identity')):
                for filename in ('catalog-rollback.json', 'rollback.json'):
                    saved = _read_linked_receipt(directory / filename)
                    if saved and all(restored.get(key) == saved[key] for key in swap_fields):
                        return result
    raise ValueError('Invalid terminal linked publication receipt')


def _pending_exchange(scope):
    from scripts.learning import learning_state
    from scripts.learning_defaults import _owner_file

    state = scope['state']
    pending = state / 'linked-pending.json'
    if not pending.is_file() or state != learning_state(scope['root']):
        return None
    intent = json.loads(_owner_file(pending)[0])
    directory = state / intent['record']
    if (intent['root'] != str(scope['root']) or directory.resolve(strict=True) != directory
            or not re.fullmatch(r'(?:linked-patches/[0-9a-f]{64}|revisions/[0-9]+/[a-z0-9-]+)', intent['record'])):
        raise ValueError('Invalid linked recovery scope')
    proposal = _owner_file(directory / 'proposal.json')[0]
    record = json.loads(proposal)
    if (sha256(proposal).hexdigest() != intent['proposal_sha256'] or record['mode'] != AUTO_APPLY
            or record['source'] != intent['source']):
        raise ValueError('Linked publication intent does not match the reviewed proposal')
    return directory, record


def _withheld(scope, directory, record):
    name = record['skill']
    if directory.parent.name != 'linked-patches' and directory.name != name:
        raise ValueError('Linked recovery skill differs from its revision')
    settings = scope.get('skills', {}).get(name)
    return ('skills' in scope and (scope.get('automation') or {}).get('auto_apply')
            and (settings is None or settings.get('auto_apply') is False))


def withdrawn_patch(scope):
    """Identify a withdrawn Reflect patch independently of scheduled revision rows."""
    exchange = _pending_exchange(scope)
    if exchange is not None:
        directory, record = exchange
        if directory.parent.name == 'linked-patches' and _withheld(scope, directory, record):
            return record['skill']
    return None


def recover_pending(scope):
    """Under the worker lock, only undo an unverified, previously authorized exchange."""
    exchange = _pending_exchange(scope)
    if exchange is None:
        return []
    directory, record = exchange
    pending = scope['state'] / 'linked-pending.json'
    publication = directory / 'publication.json'
    restored = []
    promotion = _read_linked_receipt(directory / 'promotion.json')
    if terminal_publication(directory, record, promotion) is None:
        source = Path(record['source'])
        if source.resolve(strict=True) != source:
            raise ValueError('Linked recovery source must remain canonical')
        if promotion is None:
            if not _matches_tree(source, record['source_hash'], record['source_modes']):
                raise ValueError('Missing linked exchange receipt for a changed source')
        else:
            deferred = _withheld(scope, directory, record)
            receipt = _restore_snapshot(scope, directory, source, record, automatic=True, defer_owner_edit=deferred)
            if receipt is None:
                return []
            write_recovery_record(publication, {'status': 'blocked', 'rollback': receipt,
                                                'reason': 'Interrupted linked publication restored the previous version'})
            restored.append(directory.name)
    pending.unlink(missing_ok=True)
    return restored


def resume(config, name, settings, directory):
    """Reuse a completed receipt or undo a swap with an incomplete catalog check."""
    from scripts.learning import enrollment_lock

    with enrollment_lock(config['root']):
        _, source, _ = current_source(config, name, settings)
        publication = directory / 'publication.json'
        if directory.resolve(strict=True) != directory:
            raise ValueError('Linked publication recovery requires a private record')
        proposal = _read_linked_receipt(directory / 'proposal.json')
        promotion = _read_linked_receipt(directory / 'promotion.json')
        result = terminal_publication(directory, proposal, promotion)
        if result is not None:
            if promotion['source'] != str(source) or (result['status'] == 'applied' and not recover_exchange(
                    source, promotion, config['state'], require_directory_identity=True)):
                raise ValueError('The completed linked publication is no longer active')
            return result
        restored = _rollback_record(config, directory, automatic=True)
        result = {'status': 'blocked', 'reason': 'Interrupted linked publication restored the previous version',
                  'rollback': restored}
        write_recovery_record(publication, result)
        return result


def _review_output(config, attempt, batch_id, slot):
    # A rejected or interrupted review has no published linked_id. Put the
    # runner receipt with its batch item so it can still be counted exactly once.
    if batch_id is None or slot is None:
        return attempt / 'review'
    if (type(batch_id) is not int or batch_id < 1 or not slot or slot in {'.', '..'}
            or Path(slot).name != slot):
        raise ValueError('Invalid linked review batch item')
    output = config['state'] / 'batches' / str(batch_id) / slot / 'linked-reviews' / attempt.name / 'review'
    if output.resolve() != output:
        raise ValueError('Linked review requires a private batch directory')
    return output


def reflect_linked(config, db, topic, rows, evidence, bound, identity, *,
                   early_witness=None, batch_id=None, slot=None, now=None):
    """Independently check an exact bound owner addition and prepare its publication."""
    from scripts.learning import SECRET
    from scripts.learning_basic import owner_bound_text
    from scripts.learning_observations import protected_session_cases
    from scripts.learning_profile import reflection_harnesses
    from scripts.learning_reflection import _publication_conflict
    from scripts.learning_worker import judge_revision, protected_success_cases, verify_revision_receipt
    from scripts.runtime import require_model_consent

    policy = config.get('automation') or {}
    if not (policy.get('reflect') and policy.get('improve')) or len(bound) != 1:
        return None
    name, version = next(iter(bound.items()))
    settings = config['skills'].get(name, {})
    if not source_grant(settings):
        return None
    cited = [item['id'] for item in evidence if item['kind'] == 'user_rule']
    if not cited:
        return None
    current, source, _ = current_source(config, name, settings)
    base = config['state'] / 'linked-patches'
    directory = base / identity
    if base.resolve() != base or directory.resolve() != directory:
        raise ValueError('Linked patches require a private local state directory')
    if (directory / 'promotion.json').is_file():
        return {**resume(config, name, settings, directory), 'linked_id': identity, 'source_ids': cited}
    if tree_hash(source) != version:
        raise ValueError('The linked source changed before Reflect')
    harnesses = reflection_harnesses(config, settings, skill_name=name)
    if not harnesses:
        raise ValueError('Linked Reflect requires an approved independent reviewer')
    require_model_consent()
    base.mkdir(mode=0o700, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix='reflect-', dir=directory))
    original, candidate = attempt / 'original' / name, attempt / 'candidate' / name
    shutil.copytree(source, original, symlinks=True)
    if tree_hash(original) != version or tree_modes(original) != tree_modes(source):
        raise ValueError('Linked source changed while taking the Reflect snapshot')
    source_md = original / 'SKILL.md'
    raw = source_md.read_bytes()
    if len(raw) > 48_000:
        raise ValueError('Linked instructions are too large for complete independent review')
    # Preserve the original line ending bytes and metadata of the exact source.
    revised, proof = owner_bound_text(rows, {'source_ids': cited}, name,
                                     original=raw.decode('utf-8'), version=version)
    shutil.copytree(original, candidate, symlinks=True)
    (candidate / 'SKILL.md').write_bytes(revised.encode('utf-8'))
    if SECRET.search(revised) or '[redacted]' in revised:
        raise ValueError('Linked Reflect requires text without sensitive values')
    candidate_hash = tree_hash(candidate)
    if early_witness:
        from scripts.learning_after_turn import reserve_attempt

        reservation = reserve_attempt(db, early_witness, batch_id, now=now)
        if reservation == 'limit':
            return {'status': 'deferred_budget', 'lesson_id': identity,
                    'reason': 'The rolling 24-hour Reflect model-attempt limit is full'}
        if reservation != 'reserved':
            return {'status': 'after_turn_attempt_used', 'lesson_id': identity,
                    'reason': 'This linked lesson already used its after-turn review attempt'}
    output = _review_output(config, attempt, batch_id, slot)
    receipt = judge_revision(current, name, settings, harnesses, original, candidate, output,
                             scheduled=False, supplied_paths={'SKILL.md'},
                             evidence=[proof['instruction']], text_only=True)

    def verify_review(live, prior, staged, review):
        verify_revision_receipt(live, settings, prior, staged, review, scheduled=False)

    def check_conflicts():
        lesson = {'name': name, 'topic': topic, 'source_ids': cited}
        reason = _publication_conflict(db, current, lesson, covered_ids=cited)
        if reason:
            raise ValueError(reason)

    needs_ab = (policy.get('ab_before_apply') is not False or protected_success_cases(db, name, version)
                or protected_session_cases(db, name, version))
    result = publish(config, name, settings, original, candidate, directory, version=version,
                     candidate_hash=candidate_hash, receipt=receipt, harnesses=harnesses,
                     verify_review=verify_review, reflection=True, extra_check=check_conflicts,
                     proposal_only=bool(needs_ab))
    if needs_ab:
        result['reason'] = 'Automatic activation requires an independent A/B run for this linked source'
    return {**result, 'linked_id': identity, 'source_ids': cited}


def publish_task_proposal(config, db, rows, lesson, target, proposal, *, batch_id=None, slot=None):
    """Export a reviewed instruction patch for verified ordinary Reflect evidence."""
    from scripts import learning_task_review, learning_tasks
    from scripts.learning import SECRET
    from scripts.learning_instruction_context import TASK_SKILL_BYTES, replace_normalized_text
    from scripts.learning_profile import reflection_harnesses
    from scripts.learning_worker import judge_revision, verify_revision_receipt
    from scripts.runtime import require_model_consent
    from scripts.utils import parse_frontmatter

    source, version = target
    name = source.name
    settings = config['skills'][name]
    current, live, _ = current_source(config, name, settings)
    if live != source or tree_hash(live) != version:
        raise ValueError('The linked source changed during task reflection')
    cited = [row for row in rows if row['id'] in lesson['source_ids']]
    if len(cited) < 2:
        raise ValueError('Linked task proposals require two verified independent native results')
    draft = {'name': name, 'kind': 'revision', 'source_hash': version}

    def check_results():
        learning_tasks.validate(db, current, cited)
        learning_task_review.check_examples(cited, lesson, lesson['task_evidence'])
        learning_task_review.validate_native(cited, lesson, draft)

    check_results()
    harnesses = reflection_harnesses(current, settings, skill_name=name)
    if not harnesses:
        raise ValueError('Linked task publication requires an approved independent reviewer')

    identity = lesson['lesson_id']
    directory = config['state'] / 'linked-patches' / identity
    if directory.resolve() != directory:
        raise ValueError('Linked patches require a private local state directory')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix='reflect-task-', dir=directory))
    original, candidate = attempt / 'original' / name, attempt / 'candidate' / name
    shutil.copytree(source, original, symlinks=True)
    if tree_hash(original) != version:
        raise ValueError('Linked source changed while taking the task snapshot')
    source_md = original / 'SKILL.md'
    raw = source_md.read_bytes()
    if len(raw) > TASK_SKILL_BYTES:
        raise ValueError('Linked instructions are too large for complete independent review')
    old, new = proposal['old_text'], proposal['new_text']
    original_text = raw.decode('utf-8')
    normalized = original_text.replace('\r\n', '\n').replace('\r', '\n')
    metadata, body = parse_frontmatter(normalized)
    if not old or old == new or body.count(old) != 1 or normalized.count(old) != 1:
        raise ValueError('Linked task proposals need one exact unique replacement in the skill body')
    start = normalized.index(old)
    revised = replace_normalized_text(original_text, start, start + len(old), new)
    if parse_frontmatter(revised)[0] != metadata or SECRET.search(revised) or '[redacted]' in revised:
        raise ValueError('Linked task proposals must preserve metadata and exclude sensitive values')
    protected = revision_guard(current, name, settings, source)
    if any(protected(source / 'SKILL.md', data) for data in (raw, revised.encode('utf-8'))):
        raise ValueError('The linked task proposal overlaps a protected holdout')
    shutil.copytree(original, candidate, symlinks=True)
    (candidate / 'SKILL.md').write_bytes(revised.encode('utf-8'))
    candidate_hash = tree_hash(candidate)
    require_model_consent()
    receipt = judge_revision(
        current, name, settings, harnesses, original, candidate, _review_output(config, attempt, batch_id, slot),
        scheduled=False, supplied_paths={'SKILL.md'}, text_only=True, task_lesson=True,
        evidence=learning_task_review.review_evidence(cited, lesson),
    )

    def verify_review(fresh, prior, staged, receipt):
        verify_revision_receipt(fresh, settings, prior, staged, receipt, scheduled=False)

    result = publish(config, name, settings, original, candidate, directory, version=version,
                     candidate_hash=candidate_hash, receipt=receipt, harnesses=harnesses,
                     verify_review=verify_review, proposal_only=True, extra_check=check_results,
                     rationale=lesson['reason'])
    return {**result, 'linked_id': identity}
