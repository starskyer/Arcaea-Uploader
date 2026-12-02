import base64
from copy import deepcopy
import json
from pathlib import Path
import unittest

from arcaea_uploader.planner import PlanError, digest, read_json
from arcaea_uploader.publishing import tree_hashes
from arcaea_uploader.rebase import ABSENT, analyze_rebase, finish_rebase, merge_document, save_choice
from arcaea_uploader.workspaces import list_workspaces
import test_publishing as fixtures


class MergeTests(unittest.TestCase):
    def test_deletions_additions_and_null_remain_distinct(self):
        base = {'keep': 1, 'remove': 2, 'nullable': 3, 'other': 1}
        work = {'keep': 1, 'nullable': None, 'other': 1}
        active = {**base, 'keep': 2, 'new': 4}
        result, conflicts = merge_document(base, active, work)
        self.assertEqual(result, {'keep': 2, 'nullable': None, 'other': 1, 'new': 4})
        self.assertFalse(conflicts)
        result, conflicts = merge_document(base, {'keep': 1, 'remove': 9}, work)
        conflict = next(c for c in conflicts if c['path'] == ['remove'])
        self.assertFalse(conflict['workspace']['present'])
        result, conflicts = merge_document(base, {'keep': 1, 'remove': 9}, work,
                                          {conflict['id']: {'side': 'workspace'}})
        self.assertNotIn('remove', result)

    def test_keyed_song_and_difficulty_merge_and_delete_modify_conflict(self):
        base = {'songs': [{'id': 'a', 'idx': 0, 'bg': 'day', 'difficulties': [
            {'ratingClass': 2, 'rating': 9}, {'ratingClass': 3, 'rating': 10}]}]}
        active = deepcopy(base)
        active['songs'][0]['bg'] = 'night'
        active['songs'][0]['difficulties'].reverse()
        work = deepcopy(base)
        work['songs'][0]['difficulties'][0]['rating'] = 10
        result, conflicts = merge_document(base, active, work)
        self.assertFalse(conflicts)
        self.assertEqual(result['songs'][0]['bg'], 'night')
        self.assertEqual({d['ratingClass']: d['rating'] for d in result['songs'][0]['difficulties']}, {2: 10, 3: 10})
        result, conflicts = merge_document(base, active, {'songs': []})
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]['path'], ['songs', {'id': 'a'}])


class RebaseTests(unittest.TestCase):
    setUp = fixtures.PublishingTests.setUp
    tearDown = fixtures.PublishingTests.tearDown
    prepare = fixtures.PublishingTests.prepare
    publish = fixtures.PublishingTests.publish

    def analyze(self, batch):
        return analyze_rebase(batch.parent, batch, self.settings, self.root)

    def finish(self, batch):
        return Path(finish_rebase(batch.parent, batch, self.settings, self.root))

    def test_rebase_keeps_outside_song_review_protected_when_later_imported(self):
        fixtures.PublishingTests.add_existing_song(self)
        _, batch = self.prepare()
        review = batch / 'prepared/active/songs/songlist'
        document = read_json(review)
        old = next(row for row in document['songs'] if row['id'] == 'old')
        old['title_localized']['en'] = 'Reviewed old title'
        del old['artist']
        review.write_text(json.dumps(document), encoding='utf-8')
        active = read_json(self.assets / 'songs/songlist')
        active['songs'][0]['bpm'] = '150'
        (self.assets / 'songs/songlist').write_text(json.dumps(active), encoding='utf-8')
        self.assertEqual(self.analyze(batch)['unresolved'], 0)
        new = self.finish(batch)
        # Rebase updates plan.json to the merged document, so remembered review
        # paths must survive even though the next append sees no new edits.
        protected = read_json(new / 'publish.json')['review_protected_paths']['old']
        self.assertIn(['artist'], protected)
        self.assertIn(['title_localized', 'en'], protected)
        source = self.root / 'incoming-old/old'
        source.mkdir(parents=True)
        for name in ('2.aff', 'base.ogg', 'base.jpg'):
            (source / name).write_bytes((self.package / name).read_bytes())
        (source / 'songlist').write_text(json.dumps(dict(self.row, id='old', purchase='old')), encoding='utf-8')
        self.settings['local']['input_root'] = str(source.parent)
        from arcaea_uploader.publishing import prepare_update
        result = prepare_update(self.settings, self.root, resume_from=new)
        self.assertTrue(result['valid'], result['errors'])
        merged = next(row for row in read_json(new / 'prepared/active/songs/songlist')['songs'] if row['id'] == 'old')
        self.assertEqual(merged['title_localized']['en'], 'Reviewed old title')
        self.assertNotIn('artist', merged)
        self.assertEqual(merged['bpm'], '150')

    def test_rebase_preserves_both_sides_deletion_history_and_stage03_drafts_then_publishes(self):
        (self.assets / 'obsolete.jpg').write_bytes(b'old')
        _, batch = self.prepare()
        work = batch / 'prepared/active'
        (work / 'obsolete.jpg').unlink()
        (work / 'manual.txt').write_bytes(b'review edit')
        (self.assets / 'new.txt').write_bytes(b'new active edit')
        history = read_json(self.assets / 'metadata.oldjson')
        history.append({'applicationVersionNumber': '7.0.256', 'versionNumber': '7.0.256.5'})
        (self.assets / 'metadata.oldjson').write_text(json.dumps(history), encoding='utf-8')
        # Add an unrelated song in the latest active, with an idx now used by the import.
        document = {'songs': [{'id': 'existing', 'idx': 0, 'difficulties': [{'ratingClass': 2, 'rating': 9}]}]}
        (self.assets / 'songs/songlist').write_text(json.dumps(document), encoding='utf-8')
        task = read_json(batch / 'server-task.json')
        task['constants']['validid']['2'] = 9.8
        task['purchase_overrides']['validid'] = {'mode': 'skip'}
        (batch / 'server-task.json').write_text(json.dumps(task), encoding='utf-8')
        original, reviewed = tree_hashes(self.assets), tree_hashes(work)
        session = self.analyze(batch)
        self.assertEqual(session['unresolved'], 0)
        new = self.finish(batch)
        self.assertNotEqual(new, batch)
        self.assertEqual(tree_hashes(self.assets), original)
        self.assertEqual(tree_hashes(work), reviewed)
        self.assertEqual((new / 'prepared/active/new.txt').read_bytes(), b'new active edit')
        self.assertEqual((new / 'prepared/active/manual.txt').read_bytes(), b'review edit')
        self.assertFalse((new / 'prepared/active/obsolete.jpg').exists())
        rows = read_json(new / 'prepared/active/songs/songlist')['songs']
        self.assertEqual([(r['id'], r['idx']) for r in rows], [('existing', 0), ('validid', 1)])
        self.assertEqual(read_json(new / 'server-task.json')['constants']['validid']['2'], 9.8)
        self.assertEqual(read_json(new / 'server-task.json')['purchase_overrides']['validid'], {'mode': 'skip'})
        self.assertIsNone(read_json(new / 'server-task.json')['publication'])
        self.assertEqual(read_json(new / 'server-task.json')['progress'], {})
        self.assertTrue(next(row for row in list_workspaces(batch.parent) if row['path'] == str(batch))['superseded'])
        self.assertEqual(self.publish(new)['version'], '7.0.256.6')

    def test_field_conflicts_can_resume_and_accept_custom_results(self):
        _, batch = self.prepare()
        # Both parties add the same root metadata field differently.
        for folder, value in ((self.assets, 1), (batch / 'prepared/active', 2)):
            path = folder / 'songs/songlist'
            document = read_json(path)
            document['revision'] = value
            path.write_text(json.dumps(document), encoding='utf-8')
        first = self.analyze(batch)
        self.assertEqual(first['unresolved'], 1)
        with self.assertRaisesRegex(PlanError, '冲突'):
            self.finish(batch)
        conflict = first['conflicts'][0]
        self.assertEqual(conflict['path'], ['revision'])
        saved = save_choice(batch.parent, batch, conflict['id'], 'custom', 3)
        self.assertEqual(saved['unresolved'], 0)
        task = read_json(batch / 'server-task.json')
        task['revision'] += 1
        task['updated_at'] = 'a later save without content changes'
        (batch / 'server-task.json').write_text(json.dumps(task), encoding='utf-8')
        self.assertEqual(self.analyze(batch)['choices'], saved['choices'])
        new = self.finish(batch)
        self.assertEqual(read_json(new / 'prepared/active/songs/songlist')['revision'], 3)

    def test_delete_modify_binary_conflict_is_explicit(self):
        (self.assets / 'cover.jpg').write_bytes(b'original')
        _, batch = self.prepare()
        (batch / 'prepared/active/cover.jpg').unlink()
        (self.assets / 'cover.jpg').write_bytes(b'new cover')
        session = self.analyze(batch)
        conflict = session['conflicts'][0]
        self.assertFalse(conflict['workspace']['present'])
        save_choice(batch.parent, batch, conflict['id'], 'workspace')
        new = self.finish(batch)
        self.assertFalse((new / 'prepared/active/cover.jpg').exists())
        self.assertEqual((self.assets / 'cover.jpg').read_bytes(), b'new cover')

    def test_changed_input_invalidates_choices_and_finish(self):
        _, batch = self.prepare()
        self.analyze(batch)
        (self.assets / 'later.txt').write_bytes(b'later')
        with self.assertRaises(PlanError):
            self.finish(batch)
        self.assertEqual(len(list(batch.parent.glob('preprocessed-*'))), 1)
        self.analyze(batch)
        task = read_json(batch / 'server-task.json')
        task['constants']['validid']['2'] = 9.1
        (batch / 'server-task.json').write_text(json.dumps(task), encoding='utf-8')
        with self.assertRaisesRegex(PlanError, '草稿'):
            self.finish(batch)

    def test_rebased_workspace_can_append_without_losing_reviewed_fields(self):
        _, batch = self.prepare()
        path = batch / 'prepared/active/songs/songlist'
        document = read_json(path)
        document['songs'][0]['version'] = 'reviewed-version'
        document['songs'][0]['difficulties'][2]['chartDesigner'] = 'Reviewed designer'
        path.write_text(json.dumps(document), encoding='utf-8')
        (self.assets / 'new.txt').write_bytes(b'latest')
        self.analyze(batch)
        new = self.finish(batch)
        from arcaea_uploader.publishing import prepare_update
        result = prepare_update(self.settings, self.root, resume_from=new)
        self.assertTrue(result['valid'], result['errors'])
        row = read_json(new / 'prepared/active/songs/songlist')['songs'][0]
        self.assertEqual(row['version'], 'reviewed-version')
        self.assertEqual(row['difficulties'][2]['chartDesigner'], 'Reviewed designer')
        self.assertEqual((new / 'prepared/active/new.txt').read_bytes(), b'latest')

    def test_legacy_missing_ancestor_requires_a_whole_document_choice(self):
        _, batch = self.prepare()
        record = read_json(batch / 'publish.json')
        record.pop('baseline_documents')
        (batch / 'publish.json').write_text(json.dumps(record), encoding='utf-8')
        document = read_json(self.assets / 'songs/songlist')
        document['later'] = True
        (self.assets / 'songs/songlist').write_text(json.dumps(document), encoding='utf-8')
        session = self.analyze(batch)
        self.assertEqual(session['unresolved'], 1)
        self.assertEqual(session['conflicts'][0]['path'], [])
        self.assertIn('原始基线不可用', session['conflicts'][0]['base']['value'])

    def test_legacy_recovers_exact_ancestor_from_a_local_bundle(self):
        original = (self.assets / 'songs/songlist').read_bytes()
        _, batch = self.prepare()
        record = read_json(batch / 'publish.json')
        record.pop('baseline_documents')
        (batch / 'publish.json').write_text(json.dumps(record), encoding='utf-8')
        folder = self.database / 'bundle'
        folder.mkdir()
        (folder / 'old.cb').write_bytes(b'prefix' + original)
        (folder / 'old.json').write_text(json.dumps({'added': [{'path': 'songs/songlist',
            'byteOffset': 6, 'length': len(original),
            'sha256HashBase64Encoded': base64.b64encode(bytes.fromhex(record['baseline']['songs/songlist'])).decode()}]}), encoding='utf-8')
        document = read_json(self.assets / 'songs/songlist')
        document['later'] = True
        (self.assets / 'songs/songlist').write_text(json.dumps(document), encoding='utf-8')
        self.assertEqual(self.analyze(batch)['unresolved'], 0)
        # An entry claiming the right hash with corrupt bytes must not be trusted.
        (folder / 'old.cb').write_bytes(b'prefix' + b'x' * len(original))
        self.assertEqual(self.analyze(batch)['unresolved'], 1)

    def test_built_and_pending_workspaces_cannot_rebase(self):
        _, batch = self.prepare()
        record = read_json(batch / 'publish.json')
        for field, value in (('build', {'version': '7.0.256.5'}), ('pending_append', {'input_root': 'pending'})):
            modified = {**record, field: value}
            (batch / 'publish.json').write_text(json.dumps(modified), encoding='utf-8')
            with self.assertRaisesRegex(PlanError, '未打包'):
                self.analyze(batch)


if __name__ == '__main__':
    unittest.main()
