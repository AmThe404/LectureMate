import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.storage_service import atomic_write_text


class AtomicStorageTests(unittest.TestCase):
    def test_failed_atomic_text_write_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as workspace:
            path = Path(workspace) / "artifact.txt"
            path.write_text("previous", encoding="utf-8")

            with patch("services.storage_service.os.replace", side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    atomic_write_text(path, "new value")

            self.assertEqual(path.read_text(encoding="utf-8"), "previous")
            self.assertFalse(list(Path(workspace).glob(".*.tmp")))


if __name__ == "__main__":
    unittest.main()
