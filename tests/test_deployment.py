"""Publication destinations: no incidental SSH or local server requirement."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

import test_publishing as fixtures
from arcaea_uploader.deployment import receipt_complete
from arcaea_uploader.planner import PlanError, read_json
from arcaea_uploader.publishing import prepare_update, publish_update, tree_hashes
from arcaea_uploader.settings import normalize_settings
from arcaea_uploader.server_tasks import load_task, run_task, save_task
from arcaea_uploader.workspaces import commit_workspace, verify_workspace_publication, workspace_settings


class Remote:
    files = {}
    reads = []
    fail_after = None

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def song_hashes(self, ids, **kwargs):
        prefixes = tuple('songs/' + sid + '/' for sid in ids)
        return {name: sha256(content).hexdigest() for name, content in self.files.items() if name.startswith(prefixes)}

    def snapshot_songs(self, ids, root, **kwargs):
        type(self).reads.append(sorted(ids))
        for name in self.song_hashes(ids):
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.files[name])

    def publish(self, batch, entries, **kwargs):
        for entry in entries:
            current = sha256(self.files[entry['path']]).hexdigest() if entry['path'] in self.files else None
            if current not in {entry['existing_sha256'], entry['sha256']}:
                raise PlanError('remote conflict')
        for i, entry in enumerate(entries):
            if self.fail_after == i:
                raise OSError('disconnected')
            self.files[entry['path']] = Path(entry['source']).read_bytes()


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PublishingTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.settings = self.fixture.settings
        self.root = self.fixture.root
        Remote.files, Remote.reads, Remote.fail_after = {}, [], None

    def remote_only(self):
        self.settings['deployment']['mode'] = 'remote'
        self.settings['local']['server_project_root'] = ''
        self.settings['local']['placeholder_aff'] = ''
        shutil.rmtree(self.fixture.database.parent.parent)

    def prepare(self):
        plan = prepare_update(self.settings, self.root, transport_factory=Remote)
        self.assertTrue(plan['valid'], plan['errors'])
        return Path(plan['batch_root'])

    def publish(self, batch):
        return publish_update(self.settings, self.root, batch, transport_factory=Remote)

    def commit(self, result, batch):
        task = load_task(result['server_task_file'])
        task['options'] = {key: False for key in task['options']}
        run_task(task, None, persist=lambda task: save_task(result['server_task_file'], task))
        return read_json(commit_workspace(self.root / 'releases', batch))

    def test_local_end_to_end_without_ssh_including_stage03_commit(self):
        self.settings['deployment']['mode'] = 'local'
        self.settings['ssh'].update(host='', username='', server_project_root='')
        batch = self.prepare()
        with patch('arcaea_uploader.ssh_upload.SSHUpload.__enter__', side_effect=AssertionError('no SSH')):
            result = publish_update(self.settings, self.root, batch)
        self.assertFalse(result['receipt']['remote_verified'])
        self.assertTrue(result['receipt']['local_database_verified'])
        self.assertTrue((self.fixture.database / 'bundle/7.0.256.5.json').is_file())
        history = self.commit(result, batch)
        self.assertEqual(history['deployment_mode'], 'local')
        self.assertFalse(history['remote_verified'])
        self.assertFalse(batch.exists())

    def test_remote_end_to_end_without_local_server_including_commit(self):
        self.remote_only()
        batch = self.prepare()
        self.assertEqual(Remote.reads, [['validid']])
        result = self.publish(batch)
        self.assertTrue(result['receipt']['remote_verified'])
        self.assertFalse(result['receipt']['local_database_verified'])
        self.assertIn('songs/validid/2.aff', Remote.files)
        self.assertFalse((self.root / 'server').exists())
        self.assertTrue((self.fixture.assets / 'songs/dl_validid/preview.ogg').exists())
        history = self.commit(result, batch)
        self.assertEqual(history['deployment_mode'], 'remote')
        self.assertFalse(history['local_database_verified'])

    def test_remote_partial_update_reuses_real_chart_and_audio_from_remote(self):
        self.remote_only()
        Remote.files.update({'songs/validid/3.aff': fixtures.REAL.encode(),
                             'songs/validid/base.ogg': b'remote existing audio'})
        # Existing master + resources permit an update that only adds a chart.
        row = deepcopy(self.fixture.row)
        row['difficulties'].append({'ratingClass': 3, 'rating': 10})
        row.update(idx=0, remote_dl=True, version='old')
        (self.fixture.assets / 'songs/songlist').write_text(__import__('json').dumps({'songs': [row]}))
        (self.fixture.package / 'base.ogg').unlink()
        batch = self.prepare()
        record = read_json(batch / 'publish.json')
        self.assertEqual(record['actual']['validid'], [2, 3])
        self.assertEqual((batch / 'prepared/database/songs/validid/base.ogg').read_bytes(), b'remote existing audio')
        result = self.publish(batch)
        self.assertTrue(receipt_complete(result['receipt']))
        self.assertEqual(Remote.files['songs/validid/3.aff'], fixtures.REAL.encode())

    def test_remote_baseline_drift_stops_before_build_and_local_active_changes(self):
        self.remote_only()
        batch = self.prepare()
        before = tree_hashes(self.fixture.assets)
        Remote.files['songs/validid/4.aff'] = fixtures.REAL.encode()
        with self.assertRaisesRegex(PlanError, '基线发生变化'):
            self.publish(batch)
        self.assertFalse((batch / 'bundle').exists())
        self.assertEqual(tree_hashes(self.fixture.assets), before)

    def test_remote_failure_retries_same_build_and_does_not_require_local_server(self):
        self.remote_only()
        batch = self.prepare()
        Remote.fail_after = 1
        with self.assertRaises(OSError):
            self.publish(batch)
        before = tree_hashes(batch / 'bundle')
        Remote.fail_after = None
        with patch('arcaea_uploader.publishing.build_configured_bundle', side_effect=AssertionError('reuse')):
            result = self.publish(batch)
        self.assertEqual(tree_hashes(batch / 'bundle'), before)
        self.assertEqual(result['version'], '7.0.256.5')

    def test_remote_append_and_rebase_keep_original_mode_and_manual_review(self):
        self.remote_only()
        batch = self.prepare()
        document = read_json(batch / 'prepared/active/songs/songlist')
        document['songs'][0]['artist'] = 'Manual review'
        (batch / 'prepared/active/songs/songlist').write_text(__import__('json').dumps(document))
        plan = prepare_update(self.settings, self.root, resume_from=batch, transport_factory=Remote)
        self.assertTrue(plan['valid'])
        self.assertEqual(read_json(Path(plan['review_songlist']))['songs'][0]['artist'], 'Manual review')
        from arcaea_uploader.rebase import analyze_rebase, finish_rebase
        (self.fixture.assets / 'new.txt').write_text('another active edit')
        session = analyze_rebase(self.root / 'releases', batch, self.settings, self.root, transport_factory=Remote)
        self.assertEqual(session['unresolved'], 0)
        new = Path(finish_rebase(self.root / 'releases', batch, self.settings, self.root, transport_factory=Remote))
        restored = workspace_settings(new.parent, new, self.settings, self.root)
        self.assertEqual(restored['deployment']['mode'], 'remote')
        self.assertEqual(restored['local']['server_project_root'], '')
        self.assertEqual(read_json(new / 'prepared/active/songs/songlist')['songs'][0]['artist'], 'Manual review')
        self.publish(new)

    def test_mode_switch_does_not_retarget_an_existing_workspace(self):
        self.settings['deployment']['mode'] = 'local'
        batch = self.prepare()
        self.settings['deployment']['mode'] = 'both'
        with self.assertRaisesRegex(PlanError, '配置或本地路径发生变化'):
            self.publish(batch)

    def test_remote_target_switch_is_rejected_before_build(self):
        self.remote_only()
        batch = self.prepare()
        self.settings['ssh']['host'] = 'another.example.test'
        with self.assertRaisesRegex(PlanError, '配置或本地路径发生变化'):
            self.publish(batch)
        self.assertFalse((batch / 'bundle').exists())

    def test_active_may_be_inside_the_project_but_outside_database(self):
        self.settings['deployment']['mode'] = 'local'
        assets = self.fixture.database.parent.parent / 'active'
        self.fixture.assets.rename(assets)
        self.settings['local']['assets_root'] = str(assets)
        batch = self.prepare()
        result = self.publish(batch)
        self.assertTrue(result['receipt']['local_database_verified'])
        self.assertTrue((assets / 'songs/dl_validid/preview.ogg').is_file())

    def test_receipt_cannot_claim_a_remote_workspace_is_local_only(self):
        self.remote_only()
        batch = self.prepare()
        result = self.publish(batch)
        receipt = result['receipt']
        receipt.update(deployment_mode='local', remote_verified=False, local_database_verified=True)
        (batch / 'receipt.json').write_text(__import__('json').dumps(receipt))
        with self.assertRaises(PlanError):
            verify_workspace_publication(batch.parent, batch, load_task(result['server_task_file']))

    def test_legacy_config_keeps_both_and_unknown_modes_are_rejected(self):
        values = deepcopy(self.settings)
        values.pop('deployment')
        self.assertEqual(normalize_settings(values, self.root)['deployment']['mode'], 'both')
        values['deployment'] = {'mode': 'invalid'}
        with self.assertRaises(PlanError):
            normalize_settings(values, self.root)

    def test_receipt_requires_the_exact_destinations_and_accepts_legacy_both(self):
        legacy = {'local_verified': True, 'remote_verified': True}
        self.assertTrue(receipt_complete(legacy))
        for selected in ('local', 'remote', 'both'):
            receipt = dict(legacy, deployment_mode=selected, local_database_verified=selected != 'remote',
                           remote_verified=selected != 'local')
            self.assertTrue(receipt_complete(receipt))
            for field in ('local_verified', 'local_database_verified', 'remote_verified'):
                changed = dict(receipt, **{field: not receipt[field]})
                self.assertFalse(receipt_complete(changed))
        self.assertFalse(receipt_complete(dict(legacy, deployment_mode={})))

