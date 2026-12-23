import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import services.process_guard as process_guard
from services.process_guard import (SingleProcessConflict, acquire_single_process_lock,
                                    release_single_process_lock)


class ProcessGuardTests(unittest.TestCase):
    def test_lock_is_reentrant_and_releases(self):
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(process_guard, "_unlock", wraps=process_guard._unlock) as unlock:
                acquire_single_process_lock(root)
                acquire_single_process_lock(root)
                release_single_process_lock(root)
                unlock.assert_not_called()
                release_single_process_lock(root)
                unlock.assert_called_once()
            acquire_single_process_lock(root)
            release_single_process_lock(root)

    def test_second_process_cannot_use_same_data_root(self):
        with tempfile.TemporaryDirectory() as root:
            script = (
                "from services.process_guard import acquire_single_process_lock, SingleProcessConflict; "
                f"acquire_single_process_lock(r'{root}'); print('held', flush=True); import time; time.sleep(3)"
            )
            first = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(first.stdout.readline().strip(), "held")
                with self.assertRaises(SingleProcessConflict):
                    acquire_single_process_lock(root)
            finally:
                if first.poll() is None:
                    first.kill()
                    first.wait()
                first.stdout.close()
                first.stderr.close()

    def test_lock_file_stays_inside_data_root(self):
        with tempfile.TemporaryDirectory() as root:
            acquire_single_process_lock(root)
            self.assertTrue((Path(root) / ".lecturemate.single-process.lock").exists())
            release_single_process_lock(root)


if __name__ == "__main__":
    unittest.main()
