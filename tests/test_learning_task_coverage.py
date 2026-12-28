"""Catalog coverage of a new task proposal, using local synthetic results only."""
import json
from unittest import TestCase
from unittest.mock import patch

from tests import test_learning_task_review as fixtures
from scripts import learning, learning_after_turn, learning_dispatch, learning_reflection
from scripts.utils import write_json


class TaskCoverageTests(TestCase):
    def prepare(self, count=1, *, mode='covered', create=True, improve=True, retry=True, target=-1, padding=''):
        f = fixtures.TaskReviewTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.f = f
        self.names = [f'guide-{i:03d}' for i in range(count)]
        self.target = self.names[target]
        self.pages = []
        self.paths = {}
        self.change = None
        self.answer = None
        for name in self.names:
            path = f.skill.parent / name / 'SKILL.md'
            path.parent.mkdir(parents=True)
            description = 'Process daily records.'
            body = 'Translate vocabulary.'
            if name == self.target:
                if mode == 'related':
                    description = 'Write a report of current owners from a ledger.'
                if mode in ('covered', 'related', 'gap'):
                    body = f.old + (' ' + f.step if mode != 'gap' else '')
                if mode == 'near':
                    description = 'Translate ledger terms.'
            path.write_text(f'---\nname: {name}\ndescription: {description}\n---\n{body}\n{padding}')
            self.paths[name] = path
        f.policy['automation'].update(create=create, improve=improve, auto_apply=False,
                                      periodic_review={'enabled': False},
                                      continuous_learning={'reconsider_on_new_evidence': retry})
        f.enable(case_name=self.target)
        for label in ('west', 'east', 'north'):
            f.capture(label)
        self.enterContext(patch('scripts.runtime.run_model', side_effect=self.propose))
        return f

    def propose(self, prompt, output, model, **kwargs):
        self.assertTrue(kwargs['text_only'])
        self.assertNotIn('supplied ledger: held.', prompt)
        self.assertNotIn('Owner notes.', prompt)
        self.assertLessEqual(len(prompt.encode()), 256_000)
        data, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"turns":'):])
        self.assertLessEqual(len(data['catalog']), learning_reflection.MAX_CATALOG)
        if 'coverage' in data:
            if not self.f.policy['automation']['improve']:
                self.assertFalse(any(entry['editable'] for entry in data['catalog']))
        bodies = {e['name']: part['excerpt'] for e in data['catalog']
                  for part in e['skills'] if part.get('complete')}
        self.pages.append(list(bodies))
        if self.change:
            self.change(len(self.pages))
        f = self.f
        matched = f.old in bodies.get(self.target, '')
        covered = matched and f.step in bodies[self.target]
        examples = [dict(id=t['id'], input=t['request'].split(': ')[-1].rstrip('.'),
                         result='The report matched the ledger.', failure='', basis='native') for t in data['turns']]
        reply = dict(decision='skip' if covered else 'draft', reason='already_covered' if covered else 'Missing step.',
                     rule=f.step, applies_when='When reporting owners from a ledger.',
                     source_ids=[item['id'] for item in examples], examples=[] if covered else examples,
                     matches=[self.target] if matched else [], name='' if matched else 'report-owners',
                     skill_md='' if matched else f.document(f.step), old_text=f.old if matched else '',
                     new_text=f.old + ' ' + f.step if matched else '')
        if self.answer:
            self.answer(reply, len(self.pages))
        output.mkdir(parents=True)
        write_json(output / 'response.txt', reply)
        return {'status': 'completed'}

    def finish(self, f, expected):
        f.batch()
        self.assertEqual([(c['name'], c['kind']) for c in learning.staged_candidates(f.config['state'])], expected)
        self.assertEqual(f.calls, [])
        return f.lesson()

    def test_incomplete_catalog_cannot_establish_absence_of_a_covering_rule(self):
        for count in (80, 81, 101):
            with self.subTest(count=count):
                f = self.prepare(count)
                lesson = self.finish(f, [])
                self.assertEqual('nothing_to_save', lesson['status'])
                self.assertEqual(self.pages[0], [])
                self.assertEqual([k for page in self.pages[1:] for k in page], self.names)
                self.assertEqual(len(self.pages), 2 if count == 80 else 3)

    def test_first_cover_stops_early_and_priority_description_can_match_on_first_call(self):
        for mode, calls in (('covered', 2), ('related', 1)):
            with self.subTest(mode=mode):
                f = self.prepare(81, mode=mode, target=0 if mode == 'covered' else -1)
                self.assertEqual('nothing_to_save', self.finish(f, [])['status'])
                self.assertEqual(len(self.pages), calls)
                self.assertIn(self.target, self.pages[-1])

    def test_update_without_creation_and_no_write_without_approval(self):
        f = self.prepare(mode='gap', create=False)
        before = self.paths[self.target].read_bytes()
        self.assertEqual('awaiting_checks', self.finish(f, [(self.target, 'revision')])['status'])
        self.assertEqual(before, self.paths[self.target].read_bytes())
        self.assertEqual(self.pages, [[], [self.target]])

    def test_similar_description_does_not_prevent_a_new_procedure(self):
        f = self.prepare(81, mode='near')
        self.assertEqual('awaiting_checks', self.finish(f, [('report-owners', 'new')])['status'])
        self.assertEqual(self.pages[1][0], self.target)
        self.assertCountEqual([k for page in self.pages for k in page], self.names)
        f.batch()
        self.assertEqual(len(self.pages), 3)

    def test_no_retry_or_unavailable_instructions_do_not_clear_a_new_draft(self):
        for options in ({'retry': False}, {'padding': 'a' * 160_001}):
            with self.subTest(option=next(iter(options))):
                f = self.prepare(**options)
                self.assertEqual('needs_review', self.finish(f, [])['status'])
                self.assertEqual(self.pages, [[]])

    def test_changed_sources_never_authorize_creation_or_revision(self):
        for change_at in (1, 2):
            with self.subTest(change_at=change_at):
                f = self.prepare(mode='near')
                path = self.paths[self.target]
                self.change = lambda i: path.write_text(path.read_text() + f.step) if i == change_at else None
                self.assertEqual('needs_review', self.finish(f, [])['status'])
                self.assertEqual(len(self.pages), change_at)

    def test_unrelated_response_or_unavailable_model_keeps_the_decision_open(self):
        for bad in ({'name': 'something-else'}, {'matches': ['unavailable']}, {'source_ids': []}):
            with self.subTest(bad=bad):
                f = self.prepare(mode='near')
                self.answer = lambda reply, n: reply.update(bad) if n == 2 else None
                self.assertEqual('needs_review', self.finish(f, [])['status'])
                self.assertEqual(len(self.pages), 2)

    def dispatched(self, *, interrupt=None, before_page=None):
        from scripts import learning_priority, runtime
        from scripts.utils import digest

        def client(command, request, output, model, **kwargs):
            if before_page and output.name.startswith('reflector-page-'):
                before_page()
            learning_dispatch.current().grant(lambda: (output / 'request.pending.json').replace(output / 'request.json'))
            self.propose(request['prompt'], output / 'fixture', model, text_only=request['text_only'])
            (output / 'fixture/response.txt').replace(output / 'response.txt')
            receipt = {key: request[key] for key in ('run_id', 'harness', 'model', 'mode')}
            receipt.update(status='completed', evidence_hashes={'response.txt': digest(output / 'response.txt')})
            write_json(output / 'run.json', receipt)
            return None, '', 1

        def run(*args, **kwargs):
            kwargs.pop('retry_transient', None)
            result = runtime._run_once(*args, **kwargs)
            self.assertEqual('completed', result['status'])
            if len(self.pages) == interrupt:
                raise KeyboardInterrupt
            return result

        f = self.f
        with (learning_dispatch.automatic(f.config, f.db, background=True),
              patch.object(learning_priority, 'foreground', return_value=set()),
              patch.dict('os.environ', SKILLCRAFT_TEMP=str(f.project.parent)),
              patch.object(learning_dispatch, 'run', side_effect=client),
              patch.object(runtime, 'run_model', side_effect=run)):
            return f.batch()

    def test_budget_resume_rechecks_only_a_changed_entry_and_counts_every_call(self):
        from scripts import learning_scheduler

        f = self.prepare(81, mode='near')
        with patch.object(learning_after_turn, 'MAX_ATTEMPTS_PER_WINDOW', 1):
            with self.assertRaisesRegex(learning_dispatch.Deferred, 'deferred_budget'):
                self.dispatched()
            self.assertEqual(len(self.pages), 2)
            self.assertIsNotNone(learning_scheduler._dispatch_budget_at(f.db, None))
            self.assertFalse(learning_scheduler.ready(f.db, f.config))
            self.assertFalse(learning.staged_candidates(f.config['state']))
            self.assertEqual(learning_after_turn.status(f.db)['attempts_24h'], 1)
        changed = self.names[5]
        file = self.paths[changed]
        file.write_text(file.read_text() + 'Keep the accents.\n')
        report = self.dispatched()
        self.assertEqual(f.lesson()['status'], 'awaiting_checks')
        self.assertEqual(len(self.pages), 3)
        self.assertCountEqual(self.pages[2], [changed, self.names[-2]])
        self.assertEqual(learning_after_turn.status(f.db)['attempts_24h'], 2)
        self.assertEqual(report['resources']['phases']['catalog-coverage']['model_runs'], 2)

    def test_completed_page_is_resumed_once_and_reuses_the_original_request(self):
        f = self.prepare(81, mode='near')
        with self.assertRaises(KeyboardInterrupt):
            self.dispatched(interrupt=2)
        self.assertEqual(len(self.pages), 2)
        self.dispatched()
        self.assertEqual(len(self.pages), 3)
        self.assertEqual(self.pages[2], [self.names[-2]])
        self.assertEqual(f.lesson()['status'], 'awaiting_checks')
        self.assertEqual(len(learning.staged_candidates(f.config['state'])), 1)

    def test_description_change_during_budget_pause_does_not_repeat_the_whole_search(self):
        f = self.prepare(81, mode='near')
        with patch.object(learning_after_turn, 'MAX_ATTEMPTS_PER_WINDOW', 1):
            with self.assertRaisesRegex(learning_dispatch.Deferred, 'deferred_budget'):
                self.dispatched()
        changed = self.names[5]
        file = self.paths[changed]
        file.write_text(file.read_text().replace('Process daily records.', 'Process shipment labels.'))
        self.dispatched()
        self.assertEqual(len(self.pages), 3)
        self.assertCountEqual(self.pages[2], [changed, self.names[-2]])
        self.assertEqual('awaiting_checks', f.lesson()['status'])
        self.assertEqual(f.db.execute('SELECT COUNT(*) FROM learning_catalog_progress').fetchone()[0], 0)

    def test_new_skill_while_waiting_is_checked_without_starting_over(self):
        f = self.prepare(81, mode='near')
        with patch.object(learning_after_turn, 'MAX_ATTEMPTS_PER_WINDOW', 1):
            with self.assertRaisesRegex(learning_dispatch.Deferred, 'deferred_budget'):
                self.dispatched()
        self.target = 'added-guide'
        path = f.skill.parent / self.target / 'SKILL.md'
        path.parent.mkdir()
        path.write_text(f'---\nname: {self.target}\ndescription: Check rows.\n---\n{f.old} {f.step}\n')
        self.dispatched()
        self.assertEqual(len(self.pages), 3)
        self.assertCountEqual(self.pages[2], [self.target, self.names[-2]])
        self.assertEqual(f.lesson()['status'], 'nothing_to_save')
        self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_omitted_personal_skill_never_enters_the_project_as_a_local_target(self):
        f = self.prepare(80, mode='near')
        path = f.project.parent / '.agents/skills/zz-private/SKILL.md'
        path.parent.mkdir(parents=True)
        path.write_text(f'---\nname: zz-private\ndescription: Check rows.\n---\n{f.old} {f.step}\n')
        self.target = 'zz-private'
        self.assertEqual('awaiting_checks', self.finish(f, [('report-owners', 'new')])['status'])
        self.assertCountEqual(self.names, [n for page in self.pages for n in page])

    def test_change_in_home_eligibility_does_not_restart_the_project_search(self):
        import io
        from contextlib import redirect_stdout

        f = self.prepare(2, mode='near', padding='n' * 105_000)
        home = f.project.parent
        source = home / '.agents/skills/personal-guide/SKILL.md'
        source.parent.mkdir(parents=True)
        source.write_text('---\nname: personal-guide\ndescription: Report owners in the ledger.\n---\nOwner notes.\n')
        owner = {'schema_version': 1, 'selection': 'all', 'enabled': True, 'scope': 'home',
                 'automation': {'reflect': True, 'improve': True, 'auto_apply': False,
                                'ab_before_apply': False, 'harnesses': f.policy['automation']['harnesses']}}
        write_json(home / learning.CONFIG, owner)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(learning.main(['enable', str(home)]), 0)
        with patch.object(learning_after_turn, 'MAX_ATTEMPTS_PER_WINDOW', 1):
            with self.assertRaisesRegex(learning_dispatch.Deferred, 'deferred_budget'):
                self.dispatched()
        original, = (f.config['state'] / 'batches').glob('*/*/reflector/request.json')
        prompt = json.loads(original.read_text())['prompt']
        self.assertIn('"home_review": true', prompt)
        self.assertNotIn('Owner notes.', prompt)
        write_json(home / learning.CONFIG, {**owner, 'enabled': False})
        self.assertEqual(self.dispatched()['status'], 'awaiting_checks')
        self.assertEqual(f.lesson()['status'], 'awaiting_checks')
        self.assertCountEqual([n for page in self.pages for n in page], self.names)
        self.assertEqual(source.read_text().splitlines()[-1], 'Owner notes.')

    def test_removing_the_last_skills_during_a_budget_pause_keeps_the_original_receipt(self):
        f = self.prepare(2, mode='near', padding='n' * 105_000)
        with patch.object(learning_after_turn, 'MAX_ATTEMPTS_PER_WINDOW', 1):
            with self.assertRaisesRegex(learning_dispatch.Deferred, 'deferred_budget'):
                self.dispatched()
        for name, file in self.paths.items():
            file.parent.rename(f.project / name)
        self.assertEqual(learning.config_for(f.project)['skills'], {})
        self.dispatched()
        self.assertEqual(len(self.pages), 2)
        self.assertEqual(f.lesson()['status'], 'awaiting_checks')
        self.assertEqual(len(learning.staged_candidates(f.config['state'])), 1)
        self.assertEqual(f.db.execute('SELECT COUNT(*) FROM learning_catalog_progress').fetchone()[0], 0)

    def test_a_quoted_holdout_file_cannot_clear_a_draft_through_the_catalog(self):
        for mode, padding in (('related', ''), ('near', ''), ('near', 'x' * 52_000)):
            with self.subTest(mode=mode, size=len(padding)):
                f = self.prepare(mode=mode, padding=padding)
                path = self.paths[self.target]
                example = (f.project / 'evals/held.json').read_text().strip()
                path.write_text(path.read_text() + f'\nExample: {example}\nEnd of example.')
                f.batch()
                self.assertEqual(self.pages, [[]])
                self.assertEqual(f.lesson()['status'], 'needs_review')
                self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_check_decoded_descriptions_and_quoted_examples_before_showing_them(self):
        for style in ('description', 'blockquote', 'indented'):
            with self.subTest(style=style):
                f = self.prepare(mode='near')
                path = self.paths[self.target]
                sample = (f.project / 'evals/held.json').read_text().splitlines()
                text = path.read_text()
                if style == 'description':
                    block = '|\n' + '\n'.join('  ' + line for line in sample)
                    text = text.replace('Translate ledger terms.', block)
                else:
                    prefix = '> ' if style == 'blockquote' else '    '
                    text += '\n'.join(prefix + line for line in sample)
                path.write_text(text)
                seen = []

                def record(prompt, *args, **kwargs):
                    seen.append('held-last' in prompt)
                    return self.propose(prompt, *args, **kwargs)

                with patch('scripts.runtime.run_model', side_effect=record):
                    f.batch()
                self.assertEqual(seen, [False])
                self.assertEqual(f.lesson()['status'], 'needs_review')
                self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_quoting_preserves_the_indentation_and_values_of_a_holdout_file(self):
        from hashlib import sha256
        from scripts.learning_tasks import catalog_guard

        f = self.prepare(mode='near')
        path = self.paths[self.target]
        fixture = f.project / 'evals/shape.yaml'
        for data, changed in (('  targets:\n  limit: 2', 'targets:\n  limit: 2'),
                              ('  targets:\n    limit: 2', '    targets:\n    limit: 2'),
                              ('targets:\n  limit: 2', 'targets:\n  limit: 20'),
                              ('label: item', 'label: items')):
            fixture.write_text(data)
            item = {'path': 'evals/shape.yaml', 'split': 'holdout', 'sha256': sha256(fixture.read_bytes()).hexdigest()}
            guard = catalog_guard({'root': f.project, 'approval': {self.target: {'fixtures': [item]}}})
            for prefix in ('', '    ', '> ', '> > '):
                with self.subTest(data=data, prefix=prefix):
                    quoted = '\n'.join(prefix + line for line in data.splitlines())
                    independent = '\n'.join(prefix + line for line in changed.splitlines())
                    self.assertTrue(guard(path, quoted.encode()))
                    self.assertFalse(guard(path, independent.encode()))

    def test_a_partial_word_match_does_not_hide_the_next_complete_example(self):
        from scripts.learning_tasks import _catalog_fixture

        self.assertTrue(_catalog_fixture('cargo go go', 'go go'))
        self.assertFalse(_catalog_fixture('cargo go gone', 'go go'))

    def test_a_similar_independent_example_still_allows_catalog_comparison(self):
        f = self.prepare(mode='near')
        path = self.paths[self.target]
        example = (f.project / 'evals/held.json').read_text().replace('held-last', 'different')
        path.write_text(path.read_text() + f'\n```json\n{example}```\n')
        self.assertEqual(self.finish(f, [('report-owners', 'new')])['status'], 'awaiting_checks')
        self.assertEqual(self.pages, [[], [self.target]])

    def test_an_existing_or_newly_protected_example_stops_catalog_comparison(self):
        for late in (False, True):
            with self.subTest(late=late):
                f = self.prepare(mode='near')
                file = self.paths[self.target]
                file.write_text(file.read_text() + 'Mark only checked sample records. [redacted] Finish with a summary.')

                def protect():
                    prompt = 'Mark only checked sample records. <password>example</password> Finish with a summary.'
                    f.db.execute('INSERT INTO protected_session_cases VALUES(?,?,?,?)',
                                 ('reports', 'v1', 'case', json.dumps({'id': 'checked-summary', 'prompt': prompt})))

                if not late:
                    protect()
                self.dispatched(before_page=protect if late else None)
                self.assertEqual(self.pages, [[]])
                self.assertEqual(f.lesson()['status'], 'needs_review')
                self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_a_different_procedure_or_condition_cannot_confirm_the_original_draft(self):
        for field in ('rule', 'applies_when'):
            with self.subTest(field=field):
                f = self.prepare(mode='near')
                self.answer = lambda reply, n: reply.update({field: 'Translate vocabulary.'}) if n == 2 else None
                self.assertEqual(self.finish(f, [])['status'], 'needs_review')
                self.assertEqual(len(self.pages), 2)

    def test_approval_is_rechecked_at_the_actual_page_dispatch(self):
        for changed in ('instruction', 'task'):
            with self.subTest(changed=changed):
                f = self.prepare(mode='near')

                def before_page():
                    if changed == 'instruction':
                        path = self.paths[self.target]
                        path.write_text(path.read_text() + 'Keep accents.')
                    else:
                        f.db.execute("UPDATE observations SET excerpt='Superseded outcome'")

                self.dispatched(before_page=before_page)
                self.assertEqual(self.pages, [[]])
                self.assertEqual(learning_after_turn.status(f.db)['attempts_24h'], 0)
                self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_expired_evidence_never_clears_an_incomplete_catalog(self):
        for change_at in (1, 2):
            with self.subTest(change_at=change_at):
                f = self.prepare(mode='near')

                def expire(i):
                    if i == change_at:
                        f.db.execute("UPDATE observations SET excerpt='Superseded outcome'")

                self.change = expire
                lesson = self.finish(f, [])
                self.assertEqual(lesson['status'], 'needs_review')
                self.assertEqual(len(self.pages), change_at)

    def test_a_change_on_an_earlier_page_invalidates_a_late_skip_or_edit(self):
        for mode in ('covered', 'gap'):
            with self.subTest(mode=mode):
                f = self.prepare(101, mode=mode)
                first = self.paths[self.names[0]]
                self.change = lambda i: first.write_text(first.read_text() + 'Keep accents.') if i == 3 else None
                lesson = self.finish(f, [])
                self.assertEqual(list(map(len, self.pages)), [0, 80, 21])
                self.assertEqual((lesson['status'], lesson['catalog_issue']), ('needs_review', 'version'))

    def test_create_only_can_compare_approved_bodies_without_granting_an_edit(self):
        for mode, status in (('near', 'awaiting_checks'), ('covered', 'nothing_to_save'), ('gap', 'needs_review')):
            with self.subTest(mode=mode):
                f = self.prepare(mode=mode, improve=False)
                expected = [('report-owners', 'new')] if mode == 'near' else []
                self.assertEqual(self.finish(f, expected)['status'], status)
                self.assertEqual(self.pages, [[], [self.target]])

    def test_catalog_page_allows_a_distinct_new_procedure_and_keeps_real_skips_final(self):
        f = self.prepare(mode='near')
        self.answer = lambda reply, n: reply.update(decision='skip', reason='no_reusable_change') if n == 2 else None
        self.assertEqual(self.finish(f, [])['status'], 'nothing_to_save')
        self.assertEqual(len(self.pages), 2)

    def test_a_failed_or_changed_primary_receipt_cannot_resume_a_scan(self):
        f = self.prepare(81, mode='near')
        with patch.object(learning_after_turn, 'MAX_ATTEMPTS_PER_WINDOW', 1):
            with self.assertRaisesRegex(learning_dispatch.Deferred, 'deferred_budget'):
                self.dispatched()
        response, = (f.config['state'] / 'batches').glob('*/*/reflector/response.txt')
        response.write_text('{}')
        self.assertEqual(self.dispatched()['status'], 'blocked')
        self.assertEqual(len(self.pages), 2)
        self.assertFalse(learning.staged_candidates(f.config['state']))

    def test_pages_obey_the_shared_body_limit(self):
        f = self.prepare(2, mode='near', padding='n' * 105_000)
        self.assertEqual('awaiting_checks', self.finish(f, [('report-owners', 'new')])['status'])
        self.assertEqual(self.pages, [[], [self.target], [self.names[0]]])

    def test_request_overhead_splits_pages_before_spending_an_attempt(self):
        f = self.prepare(2, mode='near', padding='n' * 45_000)
        with patch('scripts.learning_task_target.MAX_PROMPT_BYTES', 80_000):
            self.assertEqual('awaiting_checks', self.finish(f, [('report-owners', 'new')])['status'])
        self.assertEqual(self.pages, [[], [self.target], [self.names[0]]])

    def test_revoked_approval_during_comparison_blocks_further_calls_and_creation(self):
        for change_at in (1, 2):
            with self.subTest(change_at=change_at):
                f = self.prepare(81, mode='near')

                def revoke(i):
                    if i == change_at:
                        f.policy['automation']['reflect'] = False
                        write_json(f.project / learning.CONFIG, f.policy)

                self.change = revoke
                self.assertEqual(self.finish(f, [])['status'], 'needs_review')
                self.assertEqual(len(self.pages), change_at)

    def test_a_late_conflict_or_invalid_confirmation_stops_before_another_page(self):
        for bad in ({'decision': 'conflict'}, {'examples': []}, {'old_text': 'another skill'}):
            with self.subTest(field=next(iter(bad))):
                f = self.prepare(81, mode='near')
                self.answer = lambda reply, n: reply.update(bad) if n == 2 else None
                self.assertEqual(self.finish(f, [])['status'], 'needs_review')
                self.assertEqual(len(self.pages), 2)

    def test_no_follow_up_for_a_withheld_example_or_a_malformed_draft(self):
        for bad in ({'examples': []}, {'decision': 'conflict'},
                    {'rule': 'Write a report of account owners from the supplied ledger: held.'}):
            with self.subTest(field=next(iter(bad))):
                f = self.prepare(mode='near')
                self.answer = lambda reply, n: reply.update(bad) if n == 1 else None
                self.assertEqual(self.finish(f, [])['status'], 'needs_review')
                self.assertEqual(self.pages, [[]])
