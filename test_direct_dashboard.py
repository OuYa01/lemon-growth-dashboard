"""Exercise direct dashboard routes against a real, isolated SQLite store."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
import io
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from flask import Flask

import server
from ingestion import SCHEMA, register_ingestion
from test_ingestion import SCOPE, TOKEN, snapshot


def batch(day='2026-12-12', diameter=6.2, confidence=.95, **changes):
    result = snapshot(date=day, **changes)
    result['measurements'][0].update(diameter_cm=diameter, median_cm=diameter,
                                      model_confidence=confidence)
    return result


class DirectDashboard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'test #ingestion.sqlite3'
        settings = patch.multiple(server, MODE='direct', REMOTE_SCOPE=SCOPE, DIRECT_DB=self.path)
        settings.start()
        self.addCleanup(settings.stop)
        self.writer = self.writer_for(SCOPE)
        self.reader = server.app.test_client()

    def writer_for(self, scope):
        app = Flask(__name__)
        config = {f'LEMON_INGEST_{key.upper()}': val for key, val in scope.items()}
        register_ingestion(app, {**config, 'LEMON_INGEST_TOKEN': TOKEN, 'LEMON_INGEST_DB': str(self.path)})
        return app

    def post(self, value, writer=None):
        with (writer or self.writer).test_client() as client:
            return client.post('/api/ingest', json={'op': 'submit_daily', 'token': TOKEN, 'snapshot': value})

    def download(self):
        response = self.reader.get('/api/download')
        self.assertEqual(response.status_code, 200)
        return list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))

    def assert_empty(self):
        response = self.reader.get('/api/data')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['fleet_daily'], [])
        self.assertEqual(response.json['_meta']['scope'], SCOPE)
        self.assertEqual(self.reader.get('/api/status').json['total_rows'], 0)
        self.assertEqual(self.reader.get('/api/anomalies').json['anomalies'], [])
        self.assertEqual(self.download(), [])

    def test_missing_and_initialized_empty_database_have_no_demo_rows(self):
        self.assert_empty()
        self.assertFalse(self.path.exists())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(SCHEMA)
        self.assert_empty()

    def test_ingested_data_visible_immediately_in_existing_api_shape(self):
        self.assert_empty()
        self.assertEqual(self.post(batch()).status_code, 200)
        result = self.reader.get('/api/data').json
        self.assertEqual(set(result), {'fleet_daily', 'lemon_daily', 'latest_dist', 'lemon_ids',
                                       'summary', '_meta'})
        self.assertEqual(result['lemon_daily'], {'7': [{'date': '2026-12-12', 'median': 6.2}]})
        self.assertEqual(result['latest_dist'], [6.2])
        self.assertEqual(result['_meta']['scope'], SCOPE)
        self.assertEqual(self.reader.get('/api/status').json['latest_date'], '2026-12-12')

    def test_latest_revision_drives_charts_download_and_anomalies(self):
        old = batch(diameter=5)
        newest = batch(diameter=8, revision=2)
        for value in (old, batch(day='2026-12-11', diameter=6), newest):
            self.assertEqual(self.post(value).status_code, 200)
        self.assertEqual(self.post(old).status_code, 200)
        result = self.reader.get('/api/data').json
        self.assertEqual(result['latest_dist'], [8])
        self.assertEqual(result['_meta']['rows_raw'], 2)
        rows = self.download()
        self.assertEqual([float(row['diameter_cm']) for row in rows], [6, 8])
        self.assertEqual(rows[-1]['batch_id'], newest['batch_id'])
        self.assertEqual(rows[-1]['revision'], '2')
        anomaly = self.reader.get('/api/anomalies').json['anomalies'][0]
        self.assertEqual((anomaly['prev_diameter'], anomaly['diameter'], anomaly['delta']), (6, 8, 2))

    def test_confidence_filter_applies_after_revision_selection(self):
        self.assertEqual(self.post(batch(confidence=.70)).status_code, 200)
        self.assertEqual(self.reader.get('/api/status').json['total_rows'], 1)
        self.assertEqual(self.post(batch(revision=2, confidence=.69)).status_code, 200)
        self.assert_empty()
        self.assertEqual(self.reader.get('/api/data').json['_meta']['filtered'], 1)

    def test_empty_new_revision_replaces_older_measurements(self):
        self.assertEqual(self.post(batch()).status_code, 200)
        health_only = batch(revision=2)
        health_only['measurements'] = []
        health_only['validation'].update(input_rows=0, valid_rows=0)
        self.assertEqual(self.post(health_only).status_code, 200)
        self.assert_empty()

    def test_device_experiment_and_provenance_do_not_cross_routes(self):
        self.assertEqual(self.post(batch()).status_code, 200)
        for key, value in [('device_id', 'other-pi'), ('experiment_id', 'other-run'),
                           ('dataset_provenance', 'operator_provided')]:
            scope = {**SCOPE, key: value}
            self.assertEqual(self.post(batch(diameter=9, **scope), self.writer_for(scope)).status_code, 200)
            self.assertEqual(self.post(batch(day='2026-12-13', diameter=14, **scope),
                                       self.writer_for(scope)).status_code, 200)
        result = self.reader.get('/api/data').json
        self.assertEqual(result['latest_dist'], [6.2])
        self.assertEqual(result['_meta']['rows_raw'], 1)
        self.assertEqual(self.reader.get('/api/anomalies').json['total'], 0)
        rows = self.download()
        self.assertEqual(len(rows), 1)
        self.assertEqual({key: rows[0][key] for key in SCOPE}, SCOPE)

    def test_concurrent_readers_see_only_complete_commits(self):
        self.assertEqual(self.post(batch(diameter=6)).status_code, 200)
        barrier = Barrier(3, timeout=5)

        def read():
            barrier.wait()
            with server.app.test_client() as client:
                for _ in range(12):
                    response = client.get('/api/data')
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(response.json['latest_dist'], ([6], [7]))
                    self.assertEqual(response.json['_meta']['rows_raw'], 1)

        with ThreadPoolExecutor(max_workers=3) as pool:
            readers = [pool.submit(read) for _ in range(2)]
            barrier.wait()
            self.assertEqual(self.post(batch(diameter=7, revision=2)).status_code, 200)
            for reader in readers:
                reader.result()
        self.assertEqual(self.reader.get('/api/data').json['latest_dist'], [7])

    def test_corrupt_store_returns_unavailable_instead_of_falling_back(self):
        self.path.write_text('not a database', encoding='utf-8')
        self.assertEqual(self.reader.get('/api/data').status_code, 503)

    def test_v3_dates_are_preserved_without_pandas_timestamp_limits(self):
        self.assertEqual(self.post(batch(day='2500-01-01')).status_code, 200)
        self.assertEqual(self.reader.get('/api/status').json['latest_date'], '2500-01-01')
        self.assertEqual(self.download()[0]['timestamp'], '2500-01-01')
        self.assertEqual(self.reader.get('/api/anomalies').status_code, 200)

    def test_extreme_finite_diameter_is_not_charted_or_exported(self):
        self.assertEqual(self.post(batch(diameter=1e308)).status_code, 200)
        for route in ('data', 'download', 'status', 'anomalies'):
            self.assertEqual(self.reader.get('/api/' + route).status_code, 503)

    def test_anomalies_reject_invalid_thresholds(self):
        for threshold in ('broken', 'NaN', 'inf', '0', '-1'):
            self.assertEqual(self.reader.get('/api/anomalies', query_string={'threshold': threshold}).status_code, 400)
