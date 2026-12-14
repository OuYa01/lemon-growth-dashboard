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

    def test_migration_backup_preserves_replays_and_detects_rollback_divergence(self):
        from ingestion import commit_snapshot
        from test_ingestion import snapshot

        batch = snapshot()
        self.assertIsNone(commit_snapshot(self.source, batch))
        deployment = self.root / 'Citrus Growth Monitor' / 'LemonDashboard' / 'state'
        deployment.mkdir(parents=True)
        installed = deployment / 'ingestion.sqlite3'
        expected = run_dashboard.database_manifest(self.source)
        self.assertEqual(run_dashboard.backup_database(self.source, installed), 1)
        self.assertEqual(run_dashboard.database_manifest(installed), expected)
        self.assertIsNone(commit_snapshot(installed, batch))
        self.assertEqual(run_dashboard.database_manifest(installed), expected)
        self.assertEqual(run_dashboard.backup_database(installed, self.target), 1)
        self.assertEqual(run_dashboard.database_manifest(self.target), expected)
        self.assertIsNone(commit_snapshot(installed, snapshot(revision=2)))
        self.assertNotEqual(run_dashboard.database_manifest(installed), expected)
        self.assertEqual(run_dashboard.database_manifest(self.source), expected)

    def test_installed_create_experiment_retries_and_reports_safe_diagnostics(self):
        import shutil
        import subprocess
        import sys

        app = self.root / 'app'
        app.mkdir()
        repo = Path(__file__).resolve().parent
        for name in ('scope_store.py', 'daily_contract.py', 'ingestion.py'):
            shutil.copyfile(repo / name, app / name)
        shutil.copyfile(run_dashboard.__file__, app / 'run_dashboard.py')
        config = self.root / 'config.json'
        config.write_text('{"device_id":"audit-pi","experiment_id":"audit-10d","provenance":"synthetic"}')
        command = [sys.executable, '-I', '-B', str(app / 'run_dashboard.py'), 'writer',
                   'provision', 'audit-pi', 'automation-test-01', 'synthetic']

        def invoke():
            return subprocess.run(command, capture_output=True, text=True, timeout=10)

        missing = invoke()
        self.assertEqual(missing.returncode, 2)
        self.assertIn('Expected the existing private experiment storage', missing.stderr)
        state = self.root / 'experiment-state'
        state.mkdir()
        first = invoke()
        self.assertEqual(first.returncode, 0, first.stderr)
        prior = run_dashboard.database_manifest(state / 'experiments.sqlite3')
        repeated = invoke()
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(run_dashboard.database_manifest(state / 'experiments.sqlite3'), prior)

        database = state / 'experiments.sqlite3'
        database.unlink()
        database.write_bytes(b'corrupt-sqlite-fixture')
        invalid = invoke()
        self.assertEqual(invalid.returncode, 2)
        self.assertIn('SQLITE_NOTADB', invalid.stderr)
        self.assertNotIn('corrupt-sqlite-fixture', invalid.stderr)

    def test_public_runner_does_not_open_writer_token(self):
        import os
        import sys
        from types import SimpleNamespace
        root = self.root / 'Citrus Growth Monitor' / 'LemonDashboardPublic'
        (root / 'logs').mkdir(parents=True)
        (root / 'config.json').write_text(
            '{"device_id":"demo","experiment_id":"run","provenance":"synthetic"}', encoding='utf-8')
        observed = []

        def listener(app, **options):
            observed.append((options, dict(os.environ)))

        with patch.object(run_dashboard, 'ROOT', root), \
                patch.object(run_dashboard, 'read_token', side_effect=AssertionError('credential read')) as token, \
                patch.object(run_dashboard.logging, 'basicConfig') as log, \
                patch.object(sys, 'path', list(sys.path)), \
                patch.dict(sys.modules, {'server': SimpleNamespace(app=object()),
                                         'waitress': SimpleNamespace(serve=listener)}), \
                patch.dict(os.environ, {'LEMON_INGEST_TOKEN': 'dummy', 'LEMON_EXPERIMENT_DB': 'private'}, clear=True):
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
                         str(root.parent / 'LemonDashboard' / 'state' / 'ingestion.sqlite3'))
        self.assertNotIn('LEMON_INGEST_TOKEN', env)
        self.assertNotIn('LEMON_EXPERIMENT_DB', env)

    def test_public_research_runner_receives_no_database_or_private_settings(self):
        import os
        import sys
        from types import SimpleNamespace
        (self.root / 'logs').mkdir()
        (self.root / 'config.json').write_text(
            '{"device_id":"demo","experiment_id":"run","provenance":"operator_provided","publish_research":true}')
        observed = []

        def listener(app, **options):
            observed.append((dict(os.environ), options))

        with patch.object(run_dashboard, 'ROOT', self.root), \
                patch.object(run_dashboard, 'read_token', side_effect=AssertionError('credential read')), \
                patch.object(run_dashboard.logging, 'basicConfig') as log, \
                patch.object(sys, 'path', list(sys.path)), \
                patch.dict(sys.modules, {'server': SimpleNamespace(app=object()),
                                         'waitress': SimpleNamespace(serve=listener)}), \
                patch.dict(os.environ, {'LEMON_INGEST_TOKEN': 'dummy', 'LEMON_EXPERIMENT_DB': 'private',
                                        'LEMON_PUBLICATION_FILE': 'private'}, clear=True):
            try:
                self.assertEqual(run_dashboard.serve(public=True), 1)
            finally:
                log.call_args_list[0].kwargs['handlers'][0].close()
        env, options = observed[0]
        self.assertEqual(options['listen'], '127.0.0.1:8788')
        self.assertEqual(env['LEMON_PUBLIC_RESEARCH'], '1')
        for key in ('LEMON_INGEST_TOKEN', 'LEMON_EXPERIMENT_DB', 'LEMON_INGEST_DB', 'LEMON_PUBLICATION_FILE'):
            self.assertNotIn(key, env)

    def test_public_install_preflight_uses_readonly_uri_with_windows_path_characters(self):
        import subprocess
        import sys
        database = self.root / 'laboratory #1 100%.sqlite3'
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('CREATE TABLE daily_batches (dataset_provenance TEXT)')
            db.execute("INSERT INTO daily_batches VALUES ('synthetic')")
        before = database.read_bytes()
        connect = sqlite3.connect

        def require_uri(filename, **options):
            # Reproduce the reported failure even if this SQLite build parses URI names by default.
            if not options.get('uri'):
                raise sqlite3.OperationalError('unable to open database file')
            self.assertEqual(filename, database.resolve().as_uri() + '?mode=ro')
            connection = connect(filename, **options)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                connection.execute('DELETE FROM daily_batches')
            return connection

        with patch.object(run_dashboard.sqlite3, 'connect', side_effect=require_uri):
            run_dashboard.check_public_database(database)
        argv = [sys.executable, '-I', '-B', str(Path(run_dashboard.__file__)), 'check-public', str(database)]
        subprocess.run(argv, check=True, capture_output=True, timeout=10)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [database])

    def test_public_preflight_refuses_wal_without_switching_journal_mode(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            db.execute('CREATE TABLE daily_batches (dataset_provenance TEXT)')
        with self.assertRaisesRegex(ValueError, 'rollback-journal'):
            run_dashboard.check_public_database(self.source)
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_private_service_uses_loopback_and_does_not_read_the_legacy_writer(self):
        import os
        import sys
        from types import SimpleNamespace
        (self.root / 'logs').mkdir()
        (self.root / 'config.json').write_text(
            '{"device_id":"demo","experiment_id":"run","provenance":"synthetic"}', encoding='utf-8')
        app = object()

        observed = []

        def listener(application, **options):
            observed.append((application, options, dict(os.environ)))

        with patch.object(run_dashboard, 'ROOT', self.root), \
                patch.object(run_dashboard, 'read_token', side_effect=AssertionError('legacy token read')), \
                patch.object(run_dashboard.logging, 'basicConfig') as log, \
                patch.object(sys, 'path', list(sys.path)), \
                patch.dict(sys.modules, {'server': SimpleNamespace(app=app),
                                         'waitress': SimpleNamespace(serve=listener)}), \
                patch.dict(os.environ, {'LEMON_CSV': 'unrelated', 'LEMON_INGEST_TOKEN': 'ignored'}, clear=True):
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
        self.assertEqual(environ['LEMON_INGEST_AUTH'], 'tailnet')
        self.assertNotIn('LEMON_CSV', environ)


if __name__ == '__main__':
    unittest.main()
