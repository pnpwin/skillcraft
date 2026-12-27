"""Check withheld local task instructions before accepting a new-skill proposal."""
from hashlib import sha256
import json

from scripts import learning_dispatch, learning_task_review, learning_tasks
from scripts.learning import read_regular, sanitize
from scripts.learning_after_turn import reserve_attempt
from scripts.learning_automation import options
from scripts.learning_history import _excerpt
from scripts.learning_profile import reflection_harnesses, reflection_optimizer, reload_policy
from scripts.learning_task_target import (
    HOME_REVIEW_HINT, PageTooLarge, focused_proposal, has_targeted_edit, instruction_destinations,
)
from scripts.learning_worker import source_identity
from scripts.runtime import ModelLaunchDenied, guard_model_input, model_inputs, require_model_consent
from scripts.utils import tree_hash


REASONS = {
    'policy': 'Approval does not permit comparing the remaining instructions. Check Learning scope and model.',
    'context': 'Some local instructions are unavailable within the approved catalog limits. Check skill visibility.',
    'version': 'Catalog inputs changed during comparison. Verify the current skills before reconsidering this task.',
    'decision': 'A catalog comparison did not establish coverage. Review the procedure and its existing owner.',
}

# Store no conversation, proposal, paths or instructions here. The ordinary
# batch owns the exact runner receipts. The checked set is a resumable cursor.
_PROGRESS = """CREATE TABLE IF NOT EXISTS learning_catalog_progress (
    lesson_id TEXT PRIMARY KEY, inputs TEXT NOT NULL, listing TEXT NOT NULL, checked TEXT NOT NULL,
    prompt_hash TEXT NOT NULL
)"""


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class CatalogScan:
    def __init__(self, db, lesson_id):
        self.rank = {}
        self.omitted = {}
        self.started = False
        self.prior = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_catalog_progress'").fetchone():
            saved = db.execute('SELECT prompt_hash FROM learning_catalog_progress WHERE lesson_id=?',
                               (lesson_id,)).fetchone()
            if saved:
                self.prior = saved[0]

    def resume_prompt(self, attempt, prompt, material):
        """Recover the verified first proposal, never a comparison for a different version."""
        if not self.prior:
            return prompt
        self.pending = True
        if _digest(prompt) == self.prior:
            return prompt
        # The catalog can change while a batch waits for budget. Reconstruct
        # the old request with its catalog and the corresponding Home hint.
        # completed_optimizer still verifies the exact request and response.
        if attempt.resolve() != attempt:
            raise ValueError('Unverified catalog request')
        saved = read_regular(attempt / 'request.json')
        request = json.loads(saved[0]) if saved else None
        old = request.get('prompt') if isinstance(request, dict) else None
        prefix, marker, suffix = prompt.partition(json.dumps(material, ensure_ascii=False))
        if not marker or not isinstance(old, str) or _digest(old) != self.prior or not old.startswith(prefix):
            raise ValueError('Catalog request changed')
        original, end = json.JSONDecoder().raw_decode(old, len(prefix))
        if not isinstance(original, dict) or {**original, 'catalog': material['catalog']} != material:
            raise ValueError('Catalog evidence changed')
        # The hint is conditional on the visible catalog. It cannot grant
        # Home access when the project rechecks the remaining entries.
        if old[end:].replace(HOME_REVIEW_HINT, '', 1) != suffix.replace(HOME_REVIEW_HINT, '', 1):
            raise ValueError('Catalog instructions changed')
        return old

    def first(self, config, catalog, gaps, receipts, targets, unresolved):
        from scripts.learning_reflection import MAX_CATALOG

        ordered = sorted(catalog, key=lambda n: self.rank.get(n, (True, 0)))
        self.entries = {n: catalog[n] for n in ordered}
        self.local = {n: s for n, s in config['skills'].items()
                      if 'linked_target' not in s and n not in config.get('excluded_skills', ())}
        self.unknown = bool(unresolved) or not self.local.keys() <= catalog.keys()
        self.gaps = {**gaps, **self.omitted}
        self.complete = {n: r for n, r in receipts.items()
                         if n in self.local and any(e.get('complete') for e in catalog[n]['skills'])}
        self.first_names = set(ordered[:MAX_CATALOG])
        self.pending = (self.unknown or len(ordered) > MAX_CATALOG
                        or not self.local.keys() <= self.complete.keys())
        for name in ordered[MAX_CATALOG:]:
            targets.pop(name, None)
            receipts.pop(name, None)
            if name not in self.local:
                # Extra pages do not acquire a grant to read another owner's body.
                self.entries[name] = {**catalog[name], 'editable': False, 'skills': []}
        return {name: catalog[name] for name in ordered[:MAX_CATALOG]}

    def _versions(self, config):
        keys = {}
        for name, entry in self.entries.items():
            if name not in self.local:
                # The ordinary catalog may show a name without giving this
                # project permission to read the owner's instructions.
                keys[name] = _digest(entry)
                continue
            source, linked = source_identity(config, self.local[name])
            if linked:
                return {}, 'policy'
            if name in self.complete:
                original, version = self.complete[name]
                if source != original:
                    return {}, 'version'
            else:
                gap = self.gaps[name]
                if gap.source is None:
                    return {}, 'policy' if gap.kind == 'policy' else 'context'
                if source != gap.source or not gap.unchanged():
                    return {}, 'version'
                version = tree_hash(source)
            keys[name] = _digest([name, source, version])
        return keys, None

    def _current(self, config, keys):
        current = reload_policy(config)
        if (not current or current.get('automation_needs_approval')
                or current.get('learning_permissions', {}).get('background') is False
                or any(current.get(k) != config.get(k) for k in
                       ('root', 'state', 'fingerprint', 'approval', 'automation_inputs', 'skills'))):
            return False
        for name in keys:
            if name in self.local:
                source, linked = source_identity(current, self.local[name])
                if linked or _digest([name, source, tree_hash(source)]) != keys[name]:
                    return False
        return True

    def compare(self, db, config, rows, material, proposal, examples, catalog, targets, valid_proposal, *, prompt,
                attempt, harness, settings, model, timeout, lesson_id, batch_id, now, resume_only,
                protected, protect_text, codex_only):
        from scripts.learning_reflection import (
            FIELDS, MAX_CATALOG, RESPONSE_SCHEMA, _catalog, _contains_holdout_text, _holdout_cases, _holdout_text_matches,
        )

        def stop(reason):
            return proposal, examples, reason

        if self.unknown:
            return stop('context')
        if resume_only or not options(config['automation'], 'continuous_learning')['reconsider_on_new_evidence']:
            return stop('policy')
        suggested = {k: proposal[k] for k in ('name', 'rule', 'applies_when', 'source_ids')}
        if any(sanitize(suggested[k], limit=limit) != suggested[k] or _excerpt(suggested[k], limit=limit) != suggested[k]
               or '[redacted]' in suggested[k]
               for k, limit in (('rule', 700), ('applies_when', 350), ('name', 64))):
            return stop('policy')
        require_model_consent()
        if not self._current(config, ()):
            return stop('policy')
        versions, issue = self._versions(config)
        if issue:
            return stop(issue)
        inputs = _digest([attempt, config['fingerprint'], material['turns'], proposal, examples, model, harness])
        db.execute(_PROGRESS)
        listing = _digest(list(versions.items()))
        previous = db.execute('SELECT inputs,checked,prompt_hash,listing FROM learning_catalog_progress '
                              'WHERE lesson_id=?', (lesson_id,)).fetchone()
        if previous:
            if previous[0] != inputs or previous[2] != _digest(prompt):
                return stop('version')
            checked = set(json.loads(previous[1]))
            if previous[3] != listing:
                checked.intersection_update(versions.values())
        else:
            checked = {versions[n] for n in self.first_names if n in self.complete or n not in self.local}

        def remember():
            self.started = True
            db.execute('INSERT OR REPLACE INTO learning_catalog_progress VALUES(?,?,?,?,?)',
                       (lesson_id, inputs, listing, json.dumps(sorted(checked)), _digest(prompt)))
            db.commit()

        remember()
        pending = [n for n, key in versions.items() if key not in checked]
        width = MAX_CATALOG
        while pending:
            names = pending[:width]
            local = [n for n in names if n in self.local]
            if any(reflection_harnesses(config, self.local[n], skill_name=n) != reflection_harnesses(config, {})
                   or reflection_optimizer(config, self.local[n], skill_name=n) is not None for n in local):
                return stop('policy')
            learning_tasks.validate(db, config, rows)
            # _catalog supplies a fresh version receipt for each body below.
            if not self._current(config, ()):
                return stop('version')
            missing, receipts = {}, {}
            page, available, incomplete = _catalog(
                config, {}, material['turns'], tasks=True, page=local, codex_only=codex_only, protected=protected,
                protect_text=protect_text, task_gaps=missing, source_receipts=receipts)
            if incomplete or page.keys() != set(local):
                return stop('context')
            for n in local:
                if n not in receipts:
                    if missing.get(n) and missing[n].source is not None:
                        # Fits individually but the previous bodies filled this page.
                        page.pop(n)
                        continue
                    return stop('context')
                if _digest([n, *receipts[n]]) != versions[n]:
                    return stop('version')
            entries = {n: page[n] if n in page else self.entries[n]
                       for n in names if n in page or n not in self.local}
            if not entries:
                return stop('context')
            destinations = (instruction_destinations(config, entries, available, {}, {})
                            if config['automation']['improve'] else {})
            compared = {n: versions[n] for n in entries}
            page_id = _digest([inputs, compared])
            # This is an open coverage decision, not a choice between existing
            # targets. Only the exact eligible edit destinations stay writable.
            payload = {'turns': material['turns'],
                       'catalog': [{**entry, 'editable': n in destinations} for n, entry in entries.items()],
                       'coverage': suggested}
            if _contains_holdout_text(payload, protect_text):
                return stop('policy')
            folder = attempt.with_name('reflector-page-' + page_id)
            learning_dispatch.retire_prepared(folder)

            def reserve():
                status = reserve_attempt(db, 'catalog:' + page_id, batch_id, now=now)
                if status == 'limit':
                    raise learning_dispatch.Deferred('deferred_budget')
                return status == 'reserved'

            def recheck(_):
                # Automatic admission can wait for foreground work. Check the
                # exact inputs again when the runner is about to send them.
                try:
                    learning_tasks.validate(db, config, rows)
                    withheld, _ = _holdout_text_matches(_holdout_cases(config, db), task_text=True)
                    if not _contains_holdout_text(payload, withheld) and self._current(config, compared):
                        return
                except (OSError, KeyError, TypeError, ValueError) as error:
                    raise ModelLaunchDenied('Cannot verify task catalog inputs') from error
                raise ModelLaunchDenied('Task catalog inputs changed before dispatch')

            try:
                with model_inputs():
                    guard_model_input(recheck)
                    answer = focused_proposal(
                        config, payload, learning_task_review.with_examples(RESPONSE_SCHEMA), folder, harness,
                        settings, model, timeout=min(timeout, 180), skill_name=None, lesson_id=lesson_id, reserve=reserve,
                        task_rows=rows)
            except PageTooLarge:
                if len(names) == 1:
                    return stop('context')
                width = len(names) // 2
                continue
            width = MAX_CATALOG
            quotes = answer.pop('examples', None) if isinstance(answer, dict) else None
            if not valid_proposal(answer, {frozenset(FIELDS)}, entries):
                return stop('decision')
            edit = answer['decision'] == 'draft' and has_targeted_edit(answer, destinations)
            final = answer['decision'] in ('skip', 'conflict') or edit
            require_model_consent()
            if not self._current(config, versions if final else compared):
                return stop('version')
            if final:
                learning_tasks.validate(db, config, rows)
                if edit:
                    catalog.update(entries)
                    targets.update(available)
                return answer, quotes, None
            if (answer['matches'] or answer['old_text'] or answer['new_text']
                    or any(answer[k] != proposal[k] for k in ('name', 'rule', 'applies_when'))
                    or set(answer['source_ids']) != set(proposal['source_ids'])):
                return stop('decision')
            try:
                learning_task_review.check_examples(rows, answer, quotes)
            except ValueError:
                return stop('decision')
            checked.update(compared.values())
            remember()
            pending = [n for n in pending if n not in entries]

        learning_tasks.validate(db, config, rows)
        if not self._current(config, versions):
            return stop('version')
        return proposal, examples, None
