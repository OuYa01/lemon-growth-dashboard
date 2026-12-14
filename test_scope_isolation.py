"""Exercise experiment separation using only temporary SQLite databases."""
from contextlib import closing
from email.header import Header
import json
import importlib.util
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from deploy.windows import run_dashboard
import ingestion
from scope_store import change_writer, readers, token_digest
from test_direct_dashboard import batch
from test_ingestion import SCOPE, TOKEN


TRIAL = {**SCOPE, 'experiment_id': 'synthetic-trial'}
RESEARCH = {**TRIAL, 'dataset_provenance': 'operator_provided'}
TRIAL_WRITER = 'd' * 64
RESEARCH_WRITER = 'e' * 64
RESEARCH_LOGIN = 'reader@example.invalid'


class ExperimentIsolation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.original = self.root / 'shared' / 'legacy.sqlite3'
        self.additional = self.root / 'private experiments' / 'experiments.sqlite3'
        self.additional.parent.mkdir()
        self.client = self.dashboard()
        self.public = self.dashboard(public=True)
        self.trial = change_writer(self.additional, 'create', TRIAL, token_digest(TRIAL_WRITER))
        self.research = change_writer(self.additional, 'create', RESEARCH, token_digest(RESEARCH_WRITER),
                                      reader_logins=[RESEARCH_LOGIN])

    def dashboard(self, *, public=False, dir_config=None, auth='token'):
        env = {f'LEMON_INGEST_{key.upper()}': value for key, value in SCOPE.items()}
        env.update(LEMON_MODE='direct', LEMON_INGEST_AUTH=auth, LEMON_PUBLIC_READ_ONLY=str(int(public)), LEMON_INGEST_TOKEN=TOKEN,
                   LEMON_INGEST_DB=str(self.original), LEMON_EXPERIMENT_DB=str(dir_config or self.additional),
                   LEMON_DEVICE_ID=SCOPE['device_id'], LEMON_EXPERIMENT_ID=SCOPE['experiment_id'],
                   LEMON_DATA_PROVENANCE=SCOPE['dataset_provenance'])
        spec = importlib.util.spec_from_file_location('scoped_server', Path(__file__).with_name('server.py'))
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, env, clear=True):
            spec.loader.exec_module(module)
        return module.app.test_client()

    def post(self, token, value, *, client=None):
        return (client or self.client).post('/api/ingest', json={'op': 'submit_daily', 'token': token, 'snapshot': value})

    def test_distinct_writers_are_bound_to_all_three_fields(self):
        original_batch = batch()
        trial_batch = batch(**TRIAL)
        research_batch = batch(**RESEARCH)
        for token, target in [(TOKEN, trial_batch), (TRIAL_WRITER, original_batch),
                              (TRIAL_WRITER, research_batch), (RESEARCH_WRITER, trial_batch),
                              (TRIAL_WRITER, batch(**{**TRIAL, 'device_id': 'other-device'}))]:
            self.assertEqual(self.post(token, target).status_code, 403)
        self.assertEqual(self.post('9' * 64, trial_batch).status_code, 401)
        self.assertFalse(self.original.exists())
        for token, value in [(TOKEN, original_batch), (TRIAL_WRITER, trial_batch), (RESEARCH_WRITER, research_batch)]:
            first = self.post(token, value)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json['batch_id'], value['batch_id'])
            self.assertEqual(self.post(token, value).json, first.json)
        self.assertEqual(run_dashboard.database_manifest(self.original)['batches'], 1)
        self.assertEqual(run_dashboard.database_manifest(self.additional)['batches'], 2)
        self.assertNotIn(TRIAL_WRITER.encode(), self.additional.read_bytes())
        self.assertNotIn(RESEARCH_WRITER.encode(), self.additional.read_bytes())

    def test_research_selection_status_download_and_anomalies_require_a_granted_reader(self):
        self.post(TOKEN, batch(diameter=6))
        self.post(TRIAL_WRITER, batch(diameter=8, **TRIAL))
        self.post(RESEARCH_WRITER, batch(diameter=11, **RESEARCH))
        self.post(RESEARCH_WRITER, batch(day='2026-12-13', diameter=14, **RESEARCH))
        self.assertIn(self.trial, self.client.get('/').get_data(as_text=True))
        self.assertNotIn(self.research, self.client.get('/').get_data(as_text=True))
        research = f'?scope={self.research}'
        for path in ('/', '/api/data', '/api/status', '/api/download', '/api/anomalies'):
            self.assertEqual(self.client.get(path + research).status_code, 404)
            self.assertEqual(self.client.get(path + research, headers={'Tailscale-User-Login': 'other@example.invalid'}).status_code, 404)
        login = {'Tailscale-User-Login': RESEARCH_LOGIN}
        self.assertEqual(self.client.get('/api/data' + research, headers=login,
                                        environ_overrides={'REMOTE_ADDR': '192.0.2.10'}).status_code, 404)
        response = self.client.get('/api/data' + research, headers=login)
        self.assertEqual(response.json['_meta']['scope'], RESEARCH)
        self.assertEqual(response.json['latest_dist'], [14])
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        self.assertIn(self.research, self.client.get('/', headers=login).get_data(as_text=True))
        self.assertEqual(self.client.get('/api/status' + research, headers=login).json['total_rows'], 2)
        csv_text = self.client.get('/api/download' + research, headers=login).get_data(as_text=True)
        self.assertIn('operator_provided', csv_text)
        self.assertNotIn('synthetic\n', csv_text)
        anomaly = self.client.get('/api/anomalies' + research + '&threshold=2', headers=login).json
        self.assertEqual(anomaly['anomalies'][0]['delta'], 3)
        self.assertEqual(self.client.get('/api/data').json['latest_dist'], [6])
        self.assertEqual(self.client.get('/api/data?scope=' + self.trial).json['latest_dist'], [8])
        self.assertEqual(self.client.get('/api/data?scope=' + self.trial + '&scope=' + self.research).status_code, 404)
        change_writer(self.additional, 'readers', RESEARCH)
        self.assertEqual(self.client.get('/api/data' + research, headers=login).status_code, 404)

    def test_public_pins_original_data_even_with_private_configuration_and_identity(self):
        self.post(TOKEN, batch(diameter=6))
        self.post(TRIAL_WRITER, batch(diameter=8, **TRIAL))
        self.post(RESEARCH_WRITER, batch(diameter=12, **RESEARCH))
        login = {'Tailscale-User-Login': RESEARCH_LOGIN}
        self.assertEqual(self.public.get('/api/data', headers=login).json['latest_dist'], [6])
        self.assertNotIn('experiment-scope', self.public.get('/', headers=login).get_data(as_text=True))
        for key in (self.trial, self.research):
            for route in ('/', '/api/data', '/api/anomalies', '/api/download', '/api/status'):
                self.assertEqual(self.public.get(f'{route}?scope={key}', headers=login).status_code, 404)
        self.assertEqual(self.post(RESEARCH_WRITER, batch(**RESEARCH), client=self.public).status_code, 404)
        with self.assertRaisesRegex(ValueError, 'separate database'):
            self.dashboard(dir_config=self.original)

    def test_rotation_revocation_and_race_do_not_need_restart(self):
        value = batch(**TRIAL)
        replacement = 'a' * 64
        self.assertEqual(self.post(TRIAL_WRITER, value).status_code, 200)
        change_writer(self.additional, 'rotate', TRIAL, token_digest(replacement))
        self.assertEqual(self.post(TRIAL_WRITER, value).status_code, 401)
        self.assertEqual(self.post(replacement, value).status_code, 200)
        original_commit = ingestion.commit_snapshot

        def revoke_before_commit(path, value, **options):
            change_writer(self.additional, 'revoke', TRIAL)
            return original_commit(path, value, **options)

        with patch.object(ingestion, 'commit_snapshot', side_effect=revoke_before_commit):
            self.assertEqual(self.post(replacement, batch(**TRIAL, revision=2)).status_code, 401)
        self.assertEqual(self.post(replacement, value).status_code, 401)
        self.assertIn(self.trial, readers(self.additional))
        self.assertEqual(self.client.get('/api/status?scope=' + self.trial).json['total_rows'], 1)

    def test_research_requires_explicit_readers_and_writer_digest_cannot_be_shared(self):
        other = {**RESEARCH, 'experiment_id': 'other'}
        with self.assertRaises(ValueError):
            change_writer(self.additional, 'create', other, 'f' * 64)
        with self.assertRaises(sqlite3.IntegrityError):
            change_writer(self.additional, 'create', other, token_digest(RESEARCH_WRITER),
                          reader_logins=[RESEARCH_LOGIN])
        self.assertEqual(set(readers(self.additional, RESEARCH_LOGIN)), {self.trial, self.research})

    def test_tailnet_mode_requires_proxy_grant_and_exact_registered_scope(self):
        client = self.dashboard(auth='tailnet')
        value = batch(**TRIAL)
        raw = json.dumps({ingestion.TAILNET_CAPABILITY: [TRIAL]})
        header = {'Tailscale-App-Capabilities': raw}
        body = {'op': 'submit_daily', 'snapshot': value}
        call = lambda **options: client.post('/api/ingest', json=body, **options)
        self.assertEqual(call().status_code, 401)
        self.assertEqual(self.post(TRIAL_WRITER, value, client=client).status_code, 401)
        self.assertEqual(call(headers={'Tailscale-User-Login': RESEARCH_LOGIN}).status_code, 401)
        self.assertEqual(call(headers=header, environ_overrides={'REMOTE_ADDR': '192.0.2.10'}).status_code, 401)
        for malformed in ('{', '[]', json.dumps({ingestion.TAILNET_CAPABILITY: ['*']})):
            self.assertEqual(call(headers={'Tailscale-App-Capabilities': malformed}).status_code, 401)
        self.assertEqual(client.post('/api/ingest', headers=header, json={**body, 'token': TOKEN}).status_code, 400)
        unknown = {**TRIAL, 'experiment_id': 'not-provisioned'}
        for denied in (RESEARCH, SCOPE, {**TRIAL, 'device_id': 'other-device'}):
            wrong = {**body, 'snapshot': batch(**denied)}
            self.assertEqual(client.post('/api/ingest', json=wrong, headers=header).status_code, 403)
        unknown_headers = {'Tailscale-App-Capabilities': json.dumps({ingestion.TAILNET_CAPABILITY: [unknown]})}
        self.assertEqual(client.post('/api/ingest', json={**body, 'snapshot': batch(**unknown)},
                                     headers=unknown_headers).status_code, 403)
        encoded = {'Tailscale-App-Capabilities': Header(raw, 'utf-8').encode(linesep=' ')}
        first = call(headers=encoded)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json['batch_id'], value['batch_id'])
        self.assertEqual(call(headers=header).json, first.json)
        self.assertEqual(self.public.post('/api/ingest', json=body, headers=header).status_code, 404)
        self.assertFalse(self.original.exists())
        self.assertEqual(run_dashboard.database_manifest(self.additional)['batches'], 1)

    def test_tokenless_provision_and_legacy_replay_keep_stores_separate(self):
        new_scope = {**TRIAL, 'experiment_id': 'tokenless'}
        change_writer(self.additional, 'provision', new_scope)
        self.assertIn(new_scope, readers(self.additional).values())
        legacy_value = batch()
        prior = self.post(TOKEN, legacy_value)
        before = run_dashboard.database_manifest(self.original)
        auth = self.dashboard(auth='tailnet')
        header = {'Tailscale-App-Capabilities': json.dumps({ingestion.TAILNET_CAPABILITY: [SCOPE, new_scope]})}
        replay = auth.post('/api/ingest', json={'op': 'submit_daily', 'snapshot': legacy_value}, headers=header)
        self.assertEqual(replay.json, prior.json)
        self.assertEqual(run_dashboard.database_manifest(self.original), before)
        fresh = auth.post('/api/ingest', json={'op': 'submit_daily', 'snapshot': batch(**new_scope)}, headers=header)
        self.assertEqual(fresh.status_code, 200)
        self.assertEqual(run_dashboard.database_manifest(self.additional)['batches'], 1)

    def test_provision_retry_preserves_writer_and_refuses_reader_changes(self):
        expected = run_dashboard.database_manifest(self.additional)
        self.assertEqual(change_writer(self.additional, 'provision', TRIAL), self.trial)
        self.assertEqual(change_writer(self.additional, 'provision', RESEARCH,
                                       reader_logins=[RESEARCH_LOGIN]), self.research)
        with self.assertRaisesRegex(ValueError, 'different reader grants'):
            change_writer(self.additional, 'provision', RESEARCH, reader_logins=['other@example.invalid'])
        self.assertEqual(run_dashboard.database_manifest(self.additional), expected)

    def test_backup_restore_preserves_data_and_grants_and_refuses_overwrite(self):
        self.post(RESEARCH_WRITER, batch(**RESEARCH))
        self.post(TRIAL_WRITER, batch(**TRIAL))
        expected = run_dashboard.database_manifest(self.additional)
        backup = self.root / 'consistent backup.sqlite3'
        restored = self.root / 'restored database.sqlite3'
        run_dashboard.backup_database(self.additional, backup)
        run_dashboard.restore_experiments(backup, restored)
        self.assertEqual(run_dashboard.database_manifest(restored), expected)
        with self.assertRaises(FileExistsError):
            run_dashboard.restore_experiments(backup, restored)
        self.assertEqual(run_dashboard.database_manifest(restored), expected)
        change_writer(restored, 'revoke', TRIAL)
        self.assertNotEqual(run_dashboard.database_manifest(restored), expected)
        with closing(sqlite3.connect(backup)) as db, db:
            db.execute("UPDATE daily_batches SET experiment_id = 'unknown'")
        invalid = self.root / 'invalid restore.sqlite3'
        with self.assertRaises(ValueError):
            run_dashboard.restore_experiments(backup, invalid)
        self.assertFalse(invalid.exists())


if __name__ == '__main__':
    unittest.main()
