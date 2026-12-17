"""Run the repository test suite with isolated runtime storage."""

import os
import sys
import tempfile
import unittest
import hashlib
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
PROTECTED_DATA_FILES = (ROOT / "data" / "notes.json", ROOT / "data" / "folders.json")


def protected_file_hash(path):
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    before = {path: protected_file_hash(path) for path in PROTECTED_DATA_FILES}
    result = None
    with tempfile.TemporaryDirectory() as workspace:
        os.environ["VOICE_NOTE_USE_APPDATA"] = "true"
        os.environ["VOICE_NOTE_USER_DATA_DIR"] = workspace
        sys.path.insert(0, str(ROOT))
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    after = {path: protected_file_hash(path) for path in PROTECTED_DATA_FILES}
    changed = [str(path) for path in PROTECTED_DATA_FILES if before[path] != after[path]]
    if changed:
        print("Protected business data changed during tests:")
        print("\n".join(changed))
        return 2
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
