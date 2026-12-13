"""Test isolated backup and locality settings without registering a task."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from deploy.windows import run_dashboard

SCHEMA = 'CREATE TABLE daily_batches (batch_id TEXT PRIMARY KEY)'


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'source.sqlite3'
        self.target = self.root / 'backup.sqlite3'

    def test_online_backup_includes_committed_wal_rows(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute(SCHEMA)
            db.execute("INSERT INTO daily_batches VALUES ('synthetic')")
            db.commit()
            self.assertEqual(run_dashboard.backup_database(self.source, self.target), 1)
            self.assertEqual(db.execute('SELECT * FROM daily_batches').fetchall(), [('synthetic',)])
        with closing(sqlite3.connect(self.target)) as saved:
            self.assertEqual(saved.execute('SELECT * FROM daily_batches').fetchall(), [('synthetic',)])

    def test_backup_refuses_to_overwrite_and_rejects_unrelated_database(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute(SCHEMA)
        self.target.write_bytes(b'existing')
        with self.assertRaises(FileExistsError):
            run_dashboard.backup_database(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b'existing')
        with self.assertRaises(FileExistsError):
            run_dashboard.backup_database(self.source, self.source)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute('DROP TABLE daily_batches')
        self.target.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            run_dashboard.backup_database(self.source, self.target)
        self.assertFalse(self.target.exists())

    def test_public_runner_does_not_open_writer_token(self):
        import os
        import sys
        from types import SimpleNamespace
        (self.root / 'logs').mkdir()
        (self.root / 'config.json').write_text(
            '{"device_id":"demo","experiment_id":"run","provenance":"synthetic"}', encoding='utf-8')
        observed = []

        def listener(app, **options):
            observed.append((options, dict(os.environ)))

        with patch.object(run_dashboard, 'ROOT', self.root), \
                patch.object(run_dashboard, 'read_token', side_effect=AssertionError('credential read')) as token, \
                patch.object(run_dashboard.logging, 'basicConfig') as log, \
                patch.object(sys, 'path', list(sys.path)), \
                patch.dict(sys.modules, {'server': SimpleNamespace(app=object()),
                                         'waitress': SimpleNamespace(serve=listener)}), \
                patch.dict(os.environ, {'LEMON_INGEST_TOKEN': 'dummy'}, clear=True):
            try:
                self.assertEqual(run_dashboard.serve(public=True), 1)
            finally:
                log.call_args_list[0].kwargs['handlers'][0].close()
        token.assert_not_called()
        self.assertEqual(len(observed), 1)
        options, env = observed[0]
        self.assertEqual(options['listen'], '127.0.0.1:8788')
        self.assertEqual(env['LEMON_PUBLIC_READ_ONLY'], '1')
        self.assertEqual(env['LEMON_INGEST_DB'],
                         str(self.root.parent / 'LemonDashboard' / 'state' / 'ingestion.sqlite3'))
        self.assertNotIn('LEMON_INGEST_TOKEN', env)

    def test_service_uses_loopback_and_clears_secret_before_serving(self):
        import os
        import sys
        from types import SimpleNamespace
        (self.root / 'logs').mkdir()
        (self.root / 'config.json').write_text(
            '{"device_id":"demo","experiment_id":"run","provenance":"synthetic"}', encoding='utf-8')
        dummy = 'x' * 32
        app = object()

        observed = []

        def listener(application, **options):
            observed.append((application, options, dict(os.environ)))

        with patch.object(run_dashboard, 'ROOT', self.root), \
                patch.object(run_dashboard, 'read_token', return_value=dummy), \
                patch.object(run_dashboard.logging, 'basicConfig') as log, \
                patch.object(sys, 'path', list(sys.path)), \
                patch.dict(sys.modules, {'server': SimpleNamespace(app=app),
                                         'waitress': SimpleNamespace(serve=listener)}), \
                patch.dict(os.environ, {'LEMON_CSV': 'unrelated'}, clear=True):
            try:
                self.assertEqual(run_dashboard.serve(), 1)
            finally:
                log.call_args_list[0].kwargs['handlers'][0].close()
        self.assertEqual(len(observed), 1)
        application, options, environ = observed[0]
        self.assertIs(application, app)
        self.assertEqual(options['listen'], '127.0.0.1:8787')
        self.assertEqual(options['max_request_body_size'], 1_000_000)
        self.assertNotIn('LEMON_INGEST_TOKEN', environ)
        self.assertEqual(environ['LEMON_MODE'], 'direct')
        self.assertNotIn('LEMON_CSV', environ)


if __name__ == '__main__':
    unittest.main()
