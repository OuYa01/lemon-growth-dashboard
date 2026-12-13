"""Ingestion tests use synthetic payloads and temporary databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from uuid import uuid4

from flask import Flask

from ingestion import MAX_BYTES, register_ingestion

TOKEN = 't' * 32  # Test-only dummy value.
SCOPE = dict(device_id='test-pi', experiment_id='run-01', dataset_provenance='synthetic')


def snapshot(**overrides):
    return {
        **SCOPE, 'v': 3, 'date': '2026-12-12', 'timezone': 'UTC',
        'processing_version': 'daily-aggregation-3.0',
        'calibration_provenance': {'kind': 'file_sha256', 'sha256': 'a' * 64},
        'source': {'measurements_sha256': 'b' * 64, 'health_sha256': 'c' * 64},
        'batch_id': str(uuid4()), 'revision': 1, 'full_snapshot': True,
        'measurements': [dict(fruit_id=7, diameter_cm=6.2, median_cm=6.2, mad_cm=0,
                              valid_session_count=1, model_confidence=.95, quality=.9,
                              scale_confidence=.9, raw_bbox_cm=6.5, raw_bbox_count=1,
                              method_counts=dict(mask=1, hsv_area=0, bbox=0, bbox_fallback=0, unknown=0))],
        'health': dict(sessions=1, sessions_ok=1, errors=0, markers_avg=2, oranges_avg=1,
                       cpu_temp_avg=40, disk_free_gb=12, last_error='', scale_flags=''),
        'validation': dict(input_rows=1, valid_rows=1, rejected_rows=0,
                           rejection_reasons=dict(confidence=0, quality=0, scale_conf=0,
                                                  diameter_cm=0, diameter_raw_cm=0, method=0),
                           defaulted_fields=dict(confidence=0, quality=0, scale_conf=0)),
        **overrides,
    }


class IngestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db_path = Path(temp.name) / 'ingestion.sqlite3'
        self.app = self.make_app()

    def make_app(self, provenance='synthetic', token=TOKEN):
        app = Flask(__name__)
        register_ingestion(app, {f'LEMON_INGEST_{key.upper()}': value for key, value in
                                {**SCOPE, 'dataset_provenance': provenance, 'token': token,
                                 'db': str(self.db_path)}.items()})
        return app

    def post(self, batch, token=TOKEN, app=None):
        return (app or self.app).test_client().post('/api/ingest', json={
            'op': 'submit_daily', 'token': token, 'snapshot': batch
        })

    def rows(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute('SELECT snapshot_json FROM daily_batches ORDER BY revision').fetchall()

    def test_valid_ingestion_keeps_complete_payload_and_receipt(self):
        batch = snapshot()
        reply = self.post(batch)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json, {'ok': True, 'v': 3, 'status': 'committed', **SCOPE,
                                      'date': batch['date'], 'batch_id': batch['batch_id'],
                                      'revision': 1, 'rows': 1})
        text = self.rows()[0][0]
        self.assertEqual(json.loads(text), batch)
        self.assertNotIn(TOKEN, text)

    def test_disabled_and_invalid_authentication(self):
        app = Flask(__name__)
        register_ingestion(app, {})
        self.assertEqual(self.post(snapshot(), app=app).status_code, 404)
        reply = self.post(snapshot(), 'wrong-token' * 3)
        self.assertEqual((reply.status_code, reply.json), (401, {'ok': False, 'code': 'unauthorized'}))
        self.assertFalse(self.db_path.exists())

    def test_invalid_contract_and_json_rejected(self):
        bad = snapshot()
        bad['measurements'][0]['valid_session_count'] = 2
        self.assertEqual(self.post(bad).status_code, 400)
        for batch in (snapshot(v=2), snapshot(revision=1 << 63), snapshot(token='extra')):
            self.assertEqual(self.post(batch).status_code, 400)
        client = self.app.test_client()
        self.assertEqual(client.post('/api/ingest', data='{"x":1,"x":2}',
                                     content_type='application/json').status_code, 400)
        self.assertEqual(client.post('/api/ingest', data='x' * (MAX_BYTES + 1),
                                     content_type='application/json').status_code, 413)
        self.assertFalse(self.db_path.exists())

    def test_idempotent_across_app_restart(self):
        batch = snapshot()
        original = self.post(batch)
        restarted = self.make_app()
        replay = self.post(dict(reversed(list(batch.items()))), app=restarted)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json, original.json)
        self.assertEqual(len(self.rows()), 1)

    def test_conflicting_duplicate_and_revision(self):
        batch = snapshot()
        self.assertEqual(self.post(batch).status_code, 200)
        conflict = self.post({**batch, 'processing_version': 'changed'})
        self.assertEqual((conflict.status_code, conflict.json['code']), (409, 'batch_conflict'))
        conflict = self.post(snapshot())
        self.assertEqual((conflict.status_code, conflict.json['code']), (409, 'revision_conflict'))
        self.assertEqual(len(self.rows()), 1)

    def test_newer_revision_and_stale_replay(self):
        old, new = snapshot(revision=2), snapshot(revision=4)
        self.assertEqual(self.post(old).status_code, 200)
        self.assertEqual(self.post(new).status_code, 200)
        self.assertEqual(self.post(old).status_code, 200)
        for stale in (1, 3):
            reply = self.post(snapshot(revision=stale))
            self.assertEqual((reply.status_code, reply.json['code']), (409, 'stale_revision'))
        self.assertEqual([json.loads(row[0])['revision'] for row in self.rows()], [2, 4])

    def test_scope_authorization_and_dataset_isolation(self):
        synthetic = snapshot()
        real = snapshot(dataset_provenance='operator_provided')
        self.assertEqual(self.post(real).status_code, 403)
        self.assertEqual(self.post(snapshot(device_id='elsewhere')).status_code, 403)
        self.assertEqual(self.post(snapshot(experiment_id='elsewhere')).status_code, 403)
        self.assertEqual(self.post(synthetic).status_code, 200)
        other_token = 'u' * 32
        other_app = self.make_app(provenance='operator_provided', token=other_token)
        self.assertEqual(self.post(synthetic, token=other_token, app=other_app).status_code, 403)
        self.assertEqual(self.post(real, token=other_token, app=other_app).status_code, 200)
        self.assertEqual({json.loads(row[0])['dataset_provenance'] for row in self.rows()},
                         {'synthetic', 'operator_provided'})

    def test_concurrent_retries_commit_once(self):
        batch = snapshot()
        barrier = Barrier(8, timeout=5)

        def post(_):
            barrier.wait()
            return self.post(batch)

        with ThreadPoolExecutor(max_workers=8) as threads:
            replies = list(threads.map(post, range(8)))
        self.assertTrue(all(reply.status_code == 200 for reply in replies))
        self.assertEqual(len(self.rows()), 1)

    def test_concurrent_distinct_batches_for_same_revision(self):
        barrier = Barrier(2, timeout=5)

        def post(batch):
            barrier.wait()
            return self.post(batch).status_code

        with ThreadPoolExecutor(max_workers=2) as threads:
            results = list(threads.map(post, [snapshot(), snapshot()]))
        self.assertEqual(sorted(results), [200, 409])
        self.assertEqual(len(self.rows()), 1)

    def test_storage_failure_does_not_acknowledge_or_leak_details(self):
        self.db_path.mkdir()
        reply = self.post(snapshot())
        self.assertEqual((reply.status_code, reply.json), (503, {'ok': False, 'code': 'storage_error'}))


if __name__ == '__main__':
    unittest.main()
