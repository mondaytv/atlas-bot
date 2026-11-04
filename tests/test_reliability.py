"""Offline fault-injection tests. No production state or market calls."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from atlas_safe_push import safe_push
from atlas_storage import atomic_write_text


class AtomicStorageTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(self.scratch.cleanup)
        self.path = Path(self.scratch.name) / "account.json"
        self.old = '{"cash": 1000, "note": "EUR €"}\n'
        self.path.write_text(self.old, encoding="utf-8")
        self.old_bytes = self.path.read_bytes()

    def test_bytes_and_return_value_match_original_writer(self):
        text = json.dumps({"cash": 900.2, "positions": {"BTC": {"qty": .001}}, "note": "€"}, indent=2, ensure_ascii=False) + "\n"
        reference = self.path.with_name("reference.json")
        expected_count = reference.write_text(text, encoding="utf-8")
        self.assertEqual(atomic_write_text(self.path, text), expected_count)
        self.assertEqual(self.path.read_bytes(), reference.read_bytes())
        self.assertEqual(list(self.path.parent.glob("*.atlas-tmp")), [])

    def test_sync_failure_preserves_last_complete_state(self):
        with patch("atlas_storage.os.fsync", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                atomic_write_text(self.path, '{"cash":0}')
        self.assertEqual(self.path.read_bytes(), self.old_bytes)
        self.assertEqual(list(self.path.parent.glob("*.atlas-tmp")), [])

    def test_replace_failure_preserves_state_and_cleans_temporary(self):
        with patch("atlas_storage.os.replace", side_effect=PermissionError("replace denied")):
            with self.assertRaises(PermissionError):
                atomic_write_text(self.path, '{"cash":0}')
        self.assertEqual(self.path.read_bytes(), self.old_bytes)
        self.assertEqual(list(self.path.parent.glob("*.atlas-tmp")), [])

    def test_process_termination_does_not_promote_partial_checkpoint(self):
        code = (
            "import os,sys;sys.path.insert(0,sys.argv[1]);"
            "import atlas_storage;"
            "atlas_storage.os.replace=lambda *args:os._exit(23);"
            "atlas_storage.atomic_write_text(sys.argv[2], 'new checkpoint')"
        )
        result = subprocess.run([sys.executable, "-c", code, str(ROOT), str(self.path)], capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 23)
        self.assertEqual(self.path.read_bytes(), self.old_bytes)
        self.assertEqual(len(list(self.path.parent.glob("*.atlas-tmp"))), 1)
        # A later valid write never adopts the abandoned temporary payload.
        atomic_write_text(self.path, self.old)
        self.assertEqual(self.path.read_bytes(), self.old_bytes)
        self.assertIn("*.atlas-tmp", (ROOT / ".gitignore").read_text())

    def test_new_parent_directory_and_unicode(self):
        target = self.path.parent / "new" / "payload.json"
        atomic_write_text(target, '{"asset":"€","value":null}\n')
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"asset": "€", "value": None})

    @unittest.skipUnless(hasattr(os, "O_DIRECTORY"), "POSIX directory sync only")
    def test_directory_sync_failure_is_not_a_failed_checkpoint(self):
        with patch("atlas_storage.os.fsync", side_effect=[None, OSError("directory sync unavailable")]):
            self.assertEqual(atomic_write_text(self.path, self.old), len(self.old))
        self.assertEqual(self.path.read_bytes(), self.old_bytes)

    @unittest.skipIf(os.name == "nt", "Concurrent replace semantics verified on Linux CI")
    def test_concurrent_reader_sees_complete_old_or_new_json(self):
        first = json.dumps({"value": "a" * 10000})
        second = json.dumps({"value": "b" * 10000})
        atomic_write_text(self.path, first)
        failures, done = [], threading.Event()
        def reader():
            while not done.is_set():
                try:
                    value = self.path.read_text(encoding="utf-8")
                    if value not in {first, second}:
                        failures.append(value[:50])
                    json.loads(value)
                except Exception as error:
                    failures.append(type(error).__name__)
        worker = threading.Thread(target=reader)
        worker.start()
        try:
            for index in range(30):
                atomic_write_text(self.path, first if index % 2 else second)
        finally:
            done.set()
            worker.join(timeout=5)
        self.assertEqual(failures, [])


class SafePushTests(unittest.TestCase):
    def fake_git(self, responses):
        commands = []
        def runner(arguments, **kwargs):
            commands.append(arguments)
            self.assertEqual(arguments[0], "git")
            self.assertTrue(kwargs["capture_output"])
            self.assertLessEqual(kwargs["timeout"], 45)
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return subprocess.CompletedProcess(arguments, item[0], stdout=item[1], stderr="sensitive transport text")
        return runner, commands

    def run_case(self, replies):
        runner, commands = self.fake_git(replies)
        sleeps = []
        result = safe_push("main", runner=runner, sleep=sleeps.append)
        self.assertEqual(replies, [])
        self.assertFalse(any(any(word in {"--force", "--force-with-lease", "pull", "rebase", "merge", "reset"} for word in command) for command in commands))
        return result, commands, sleeps

    def test_normal_publish(self):
        result, commands, sleeps = self.run_case([(0, "local\n"), (0, "parent\n"), (0, "parent\trefs/heads/main\n"), (0, "")])
        self.assertEqual(result, 0)
        self.assertEqual(commands[-1], ["git", "push", "origin", "HEAD:main"])
        self.assertEqual(sleeps, [])

    def test_remote_divergence_never_pushes_old_state(self):
        result, commands, _ = self.run_case([(0, "local"), (0, "parent"), (0, "newer\trefs/heads/main")])
        self.assertEqual(result, 1)
        self.assertFalse(any("push" in command for command in commands))

    def test_lost_acknowledgement_is_not_a_second_push(self):
        result, commands, _ = self.run_case([(0, "local"), (0, "parent"), (0, "parent\trefs/heads/main"),
                                              subprocess.TimeoutExpired("git", 45), (0, "local\trefs/heads/main")])
        self.assertEqual(result, 0)
        self.assertEqual(sum("push" in command for command in commands), 1)

    def test_transient_failure_retries_same_commit_only(self):
        result, commands, sleeps = self.run_case([(0, "local"), (0, "parent"), (0, "parent\trefs/heads/main"), (1, ""),
                                                   (0, "parent\trefs/heads/main"), (0, "")])
        self.assertEqual(result, 0)
        self.assertEqual(sum("push" in command for command in commands), 2)
        self.assertEqual(sleeps, [2])

    def test_unavailable_remote_fails_after_bounded_attempts(self):
        result, commands, sleeps = self.run_case([(0, "local"), (0, "parent"), (1, ""), (1, ""), (1, "")])
        self.assertEqual(result, 1)
        self.assertFalse(any("push" in command for command in commands))
        self.assertEqual(sleeps, [2, 2])

    def test_invalid_branch_is_not_passed_to_git(self):
        self.assertEqual(safe_push("--delete main", runner=lambda *a, **kw: self.fail("Git invoked")), 2)


if __name__ == "__main__":
    unittest.main()
