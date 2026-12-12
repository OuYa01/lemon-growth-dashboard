"""Dashboard synchronization tests. All exports and files are synthetic."""
import csv
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError

import server
import sync_measurements as sync

SCOPE = {'device_id': 'lab-test', 'experiment_id': 'run-A', 'dataset_provenance': 'synthetic'}
DAY = {'date': '2026-12-12', 'timezone': 'Africa/Casablanca',
       'batch_id': '3c6861b3-1bdd-4fa3-8587-2d9cd097c348', 'revision': 2,
       'measurements': [{'fruit_id': 4, 'diameter_cm': 6.2, 'model_confidence': .95}]}
URL = 'https://script.google.com/macros/s/example/exec'


class SyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'one-experiment.csv'
        self.reply = {'ok': True, 'v': 3, **SCOPE, 'days': [deepcopy(DAY)]}

    def synchronize(self, reply=None):
        return sync.synchronize(URL, 'r' * 32, SCOPE, self.path,
                                download=lambda *_: self.reply if reply is None else reply)

    def test_sync_scope_and_flask_api(self):
        self.assertEqual(self.synchronize(), 1)
        with self.path.open() as stream:
            row = next(csv.DictReader(stream))
        self.assertEqual({key: row[key] for key in SCOPE}, SCOPE)
        self.assertEqual((row['lemon_id'], row['diameter_cm'], row['revision']), ('4', '6.2', '2'))
        self.assertNotEqual(sync.csv_path(SCOPE), sync.csv_path({**SCOPE, 'dataset_provenance': 'operator_provided'}))
        with patch.multiple(server, CSV_PATH=self.path, REMOTE_SCOPE=SCOPE):
            client = server.app.test_client()
            reply = client.get('/api/data').get_json()
            self.assertEqual(reply['lemon_ids'], [4])
            self.assertEqual(reply['_meta']['scope'], SCOPE)
            self.assertTrue(reply['_meta']['demo'])
            self.assertIn(b'device_id,experiment_id,dataset_provenance', client.get('/api/download').data)

    def test_malformed_export_and_network_error_keep_previous_csv(self):
        self.synchronize()
        before = self.path.read_bytes()
        bad = deepcopy(self.reply)
        bad['days'][0]['measurements'].append(deepcopy(DAY['measurements'][0]))
        for reply in (bad, {**self.reply, 'experiment_id': 'other'}, {**self.reply, 'days': []}, {'ok': False}):
            with self.assertRaises(ValueError):
                self.synchronize(reply)
            self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaises(TimeoutError):
            sync.synchronize(URL, 'r' * 32, SCOPE, self.path, download=Mock(side_effect=TimeoutError))
        self.assertEqual(self.path.read_bytes(), before)

    def test_atomic_replace_failure_and_concurrent_sync(self):
        self.synchronize()
        before = self.path.read_bytes()
        self.reply['days'][0]['measurements'][0]['diameter_cm'] = 7
        with patch.object(sync.os, 'replace', side_effect=OSError):
            with self.assertRaises(OSError):
                self.synchronize()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.path.with_suffix('.lock').touch()
        with self.assertRaises(FileExistsError):
            self.synchronize()
        self.assertEqual(self.path.read_bytes(), before)

    def test_remote_missing_csv_and_health_only_day(self):
        with patch.multiple(server, CSV_PATH=self.path, REMOTE_SCOPE=SCOPE):
            client = server.app.test_client()
            self.assertEqual(client.get('/api/data').status_code, 503)
            self.reply['days'][0]['measurements'] = []
            self.assertEqual(self.synchronize(), 0)
            self.assertEqual(client.get('/api/data').get_json()['fleet_daily'], [])

    def test_demo_default_does_not_read_synchronized_csv(self):
        self.synchronize()
        with patch.multiple(server, CSV_PATH=str(sync.ROOT / 'data/lemon_measurements.csv'), REMOTE_SCOPE=None):
            data = server.app.test_client().get('/api/data').get_json()
        self.assertTrue(data['_meta']['demo'])
        self.assertIsNone(data['_meta']['scope'])

    def test_google_redirect_is_uncredentialed_get(self):
        redirect = 'https://script.googleusercontent.com/content'
        reply = MagicMock()
        reply.__enter__.return_value = reply
        reply.status = 200
        reply.read.return_value = b'{"ok":true}'
        opener = Mock()
        opener.open.side_effect = [HTTPError(URL, 302, 'redirect', {'Location': redirect}, None), reply]
        with patch.object(sync, 'build_opener', return_value=opener):
            self.assertEqual(sync.fetch(URL, {'token': 'r' * 32}), {'ok': True})
        opener.open.assert_called_with(redirect, timeout=20)


if __name__ == '__main__':
    unittest.main()
