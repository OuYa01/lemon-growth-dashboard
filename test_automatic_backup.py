"""Automatic backup tests use temporary copies and synthetic snapshots."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from deploy.windows import automatic_backup as backup
from deploy.windows.run_dashboard import database_manifest
from ingestion import commit_snapshot
from scope_store import change_writer
from test_ingestion import SCOPE, snapshot


class AutomaticBackupTests(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 22, tzinfo=timezone.utc)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='Lemon backups test ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / 'Backups' / 'Automatic'
        self.output.mkdir(parents=True)
        self.original = self.root / backup.SOURCES['ingestion.sqlite3']
        self.experiments = self.root / backup.SOURCES['experiments.sqlite3']
        self.experiments.parent.mkdir(parents=True)
        scope = {**SCOPE, 'experiment_id': 'another-synthetic-test'}
        change_writer(self.experiments, 'provision', scope)
        commit_snapshot(self.original, snapshot())
        commit_snapshot(self.experiments, snapshot(**scope))

    def test_verifies_pair_preserves_scope_registry_and_expires_only_managed_old_sets(self):
        expired = backup.create_backup_set(self.root, self.NOW - timedelta(days=31))
        retained = backup.create_backup_set(self.root, self.NOW - timedelta(days=30))
        unexpected = self.output / (self.NOW - timedelta(days=40)).strftime(backup.SET_FORMAT)
        unexpected.mkdir()
        shutil.copyfile(self.original, unexpected / 'ingestion.sqlite3')
        shutil.copyfile(self.experiments, unexpected / 'experiments.sqlite3')
        (unexpected / 'README.txt').write_text('unmanaged evidence')
        pending = self.output / '.pending-old'
        pending.mkdir()

        expected = {name: database_manifest(self.root / source) for name, source in backup.SOURCES.items()}
        with self.assertLogs(backup.LOG, level='INFO') as messages:
            latest = backup.create_backup_set(self.root, self.NOW)

        self.assertFalse(expired.exists())
        self.assertTrue(retained.exists())
        self.assertTrue(unexpected.exists())
        self.assertTrue(pending.exists())
        self.assertIn('Verified', '\n'.join(messages.output))
        self.assertIn('Removed expired set', '\n'.join(messages.output))
        for name, source in backup.SOURCES.items():
            self.assertEqual(database_manifest(latest / name), expected[name])
            self.assertEqual(database_manifest(self.root / source), expected[name])
        self.assertEqual(backup.verify_latest(self.output),
                         (latest.name, {'ingestion.sqlite3': 1, 'experiments.sqlite3': 1}))

    def test_second_backup_failure_leaves_expired_pair_untouched(self):
        previous = backup.create_backup_set(self.root, self.NOW - timedelta(days=31))
        self.experiments.write_bytes(b'invalid database fixture')
        with self.assertLogs(backup.LOG, level='INFO') as messages:
            with self.assertRaises(sqlite3.DatabaseError):
                backup.create_backup_set(self.root, self.NOW)
        self.assertEqual(list(self.output.iterdir()), [previous])
        self.assertIn('SQLITE_NOTADB', '\n'.join(messages.output))
        self.assertIn('failed', '\n'.join(messages.output))

    def test_installed_cli_works_in_isolated_python(self):
        runner_dir = Path(backup.__file__).parent
        for name in ('automatic_backup.py', 'run_dashboard.py'):
            shutil.copyfile(runner_dir / name, self.output / name)
        command = [sys.executable, '-I', '-B', str(self.output / 'automatic_backup.py')]
        subprocess.run(command, check=True, timeout=15)
        result = subprocess.run(command + ['verify'], check=True, capture_output=True, text=True, timeout=15)
        self.assertIn('Verified backup-', result.stdout)
        self.assertIn('Verified backup-', (self.output / 'backup.log').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
