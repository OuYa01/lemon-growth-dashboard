"""Public routing is exercised with synthetic data, an isolated SQLite DB and no network."""
from contextlib import closing
from copy import deepcopy
import json
import importlib.util
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ingestion import TAILNET_CAPABILITY, commit_snapshot
from scope_store import change_writer
from test_ingestion import SCOPE, TOKEN, snapshot


class PublicDashboardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'shared-test.sqlite3'
        self.batch = snapshot()
        commit_snapshot(self.db, self.batch)
        commit_snapshot(self.db, snapshot(experiment_id='other-run'))

    def app(self, *, public=True, provenance='synthetic', **configuration):
        # Supply the same writer configuration deliberately; public must ignore it.
        env = dict(LEMON_MODE='direct', LEMON_PUBLIC_READ_ONLY=str(int(public)),
                   LEMON_INGEST_DB=str(self.db), LEMON_INGEST_TOKEN=TOKEN,
                   LEMON_DEVICE_ID=SCOPE['device_id'], LEMON_INGEST_DEVICE_ID=SCOPE['device_id'],
                   LEMON_EXPERIMENT_ID=SCOPE['experiment_id'], LEMON_INGEST_EXPERIMENT_ID=SCOPE['experiment_id'],
                   LEMON_DATA_PROVENANCE=provenance, LEMON_INGEST_DATASET_PROVENANCE='synthetic')
        env.update(configuration)
        spec = importlib.util.spec_from_file_location('public_test_server', Path(__file__).with_name('server.py'))
        server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, env, clear=True):
            spec.loader.exec_module(server)
        return server.app

    def test_public_serves_only_the_allowlisted_routes(self):
        app = self.app()
        app.add_url_rule('/future', view_func=lambda: 'must never be served publicly')
        self.assertNotIn('/api/ingest', {rule.rule for rule in app.url_map.iter_rules()})
        before = self.db.read_bytes()
        with app.test_client() as client:
            for route in ('/', '/api/data', '/api/anomalies', '/static/dashboard.js', '/static/style.css'):
                self.assertEqual(client.get(route).status_code, 200, route)
                self.assertEqual(client.head(route).status_code, 200, route)
                for method in ('POST', 'OPTIONS', 'PUT', 'DELETE'):
                    self.assertEqual(client.open(route, method=method).status_code, 404, route)
            for route in ('/api/ingest', '/api/status', '/api/download', '/static/private.txt', '/future'):
                for method in ('GET', 'HEAD', 'POST'):
                    self.assertEqual(client.open(route, method=method).status_code, 404, route)
            payload = client.get('/api/data').json
            self.assertEqual(payload['latest_dist'], [6.2])
            self.assertEqual(payload['_meta']['rows_raw'], 1)
            self.assertEqual(payload['_meta']['scope'], SCOPE)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_public_refresh_reflects_private_ingestion_but_cannot_write(self):
        private = self.app(public=False).test_client()
        public = self.app().test_client()
        revision = deepcopy(self.batch)
        revision.update(batch_id=snapshot()['batch_id'], revision=2)
        revision['measurements'][0].update(diameter_cm=7, median_cm=7)
        message = {'op': 'submit_daily', 'token': TOKEN, 'snapshot': revision}
        self.assertEqual(public.post('/api/ingest', json=message).status_code, 404)
        self.assertEqual(public.get('/api/data').json['latest_dist'], [6.2])
        self.assertEqual(private.post('/api/ingest', json=message).status_code, 200)
        self.assertEqual(public.get('/api/data').json['latest_dist'], [7])

    def test_public_rejects_nonsynthetic_configuration_and_mixed_database(self):
        with self.assertRaises(ValueError):
            self.app(provenance='operator_provided')
        client = self.app().test_client()
        self.assertEqual(client.get('/api/data').status_code, 200)
        commit_snapshot(self.db, snapshot(dataset_provenance='operator_provided'))
        self.assertEqual(client.get('/api/data').status_code, 503)
        self.assertEqual(client.get('/api/anomalies').status_code, 503)

    def test_public_sees_only_committed_rows_during_rollback_journal_write(self):
        client = self.app().test_client()
        revised = deepcopy(self.batch)
        revised['measurements'][0].update(diameter_cm=7.2, median_cm=7.2)
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
            writer.execute('BEGIN IMMEDIATE')
            writer.execute('UPDATE daily_batches SET snapshot_json = ? WHERE batch_id = ?',
                           (json.dumps(revised), revised['batch_id']))
            self.assertTrue(Path(str(self.db) + '-journal').is_file())
            self.assertEqual(client.get('/api/data').json['latest_dist'], [6.2])
            writer.commit()
        self.assertEqual(client.get('/api/data').json['latest_dist'], [7.2])

    def test_approved_research_reflects_committed_revisions_and_hides_other_data(self):
        scope = {**SCOPE, 'experiment_id': 'approved-research', 'dataset_provenance': 'operator_provided'}
        private_db = self.db.parent / 'private.sqlite3'
        approval = self.db.parent / 'approval.json'
        approval.write_text(json.dumps(scope))
        for experiment in (scope, {**scope, 'experiment_id': 'other-research'}):
            change_writer(private_db, 'provision', experiment, reader_logins=['reader@example.invalid'])
            commit_snapshot(private_db, snapshot(**experiment))
        private = self.app(public=False, LEMON_EXPERIMENT_DB=str(private_db),
                           LEMON_PUBLICATION_FILE=str(approval), LEMON_INGEST_AUTH="tailnet").test_client()
        public = self.app(provenance='operator_provided', LEMON_PUBLIC_RESEARCH='1',
                          LEMON_EXPERIMENT_ID=scope['experiment_id']).test_client()
        posted = []

        class LocalConnection:
            def __init__(self, host, port, timeout):
                if (host, port) != ('127.0.0.1', 8787):
                    raise AssertionError('Unexpected publication destination')

            def request(self, method, path):
                posted.append((method, path))
                self.response = private.open(path, method=method, base_url='http://127.0.0.1:8787')

            def getresponse(self):
                from io import BytesIO
                response = BytesIO(self.response.get_data())
                response.status = self.response.status_code
                return response

            def close(self):
                pass

        self.assertIn('Laboratory research measurements', public.get('/').get_data(as_text=True))
        self.assertEqual(private.get('/internal/published-research').status_code, 404)
        self.assertEqual(private.get('/internal/published-research?scope=other',
                                     base_url='http://127.0.0.1:8787').status_code, 404)
        self.assertEqual(private.get('/internal/published-research', base_url='http://127.0.0.1:8787',
                                     environ_overrides={'REMOTE_ADDR': '192.0.2.10'}).status_code, 404)
        before = private_db.read_bytes()
        with patch.dict(public.application.view_functions['api_data'].__globals__,
                        {'HTTPConnection': LocalConnection}):
            first = public.get('/api/data')
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json['latest_dist'], [6.2])
            self.assertEqual(first.json['_meta']['scope'], scope)
            self.assertFalse(first.json['_meta']['demo'])
            self.assertIn('no-store', first.headers['Cache-Control'])
            self.assertNotIn('other-research', first.get_data(as_text=True))
            self.assertEqual(public.get('/api/data?scope=other-research').status_code, 404)
            for path in ('/api/ingest', '/api/download', '/api/status',
                         '/internal/published-research', '/static/config.json'):
                self.assertEqual(public.get(path).status_code, 404)
                self.assertEqual(public.post(path).status_code, 404)
            self.assertEqual(private_db.read_bytes(), before)

            updated = snapshot(**scope, revision=2)
            updated['measurements'][0].update(diameter_cm=8, median_cm=8)
            uploaded = private.post('/api/ingest', json={'op': 'submit_daily', 'snapshot': updated},
                                    headers={'Tailscale-App-Capabilities': json.dumps({TAILNET_CAPABILITY: [scope]})})
            self.assertEqual(uploaded.status_code, 200)
            self.assertEqual(public.get('/api/data').json['latest_dist'], [8])
            self.assertEqual(public.get('/api/anomalies').status_code, 200)

            exported = private.get('/internal/published-research', base_url='http://127.0.0.1:8787')
            self.assertEqual(exported.json, {'scope': scope, 'rows': [['2026-12-12', 7, 8, .95]]})
            approval.write_text(json.dumps({**scope, 'experiment_id': 'other-research'}))
            self.assertEqual(public.get('/api/data').status_code, 503)
            approval.unlink()
            self.assertEqual(public.get('/api/data').status_code, 503)
        self.assertTrue(all(call == ('GET', '/internal/published-research') for call in posted))

    def test_public_fails_closed_if_journal_mode_changes_to_wal(self):
        public = self.app().test_client()
        private = self.app(public=False).test_client()
        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        self.assertEqual(public.get('/api/data').status_code, 503)
        self.assertEqual(private.get('/api/data').status_code, 200)
