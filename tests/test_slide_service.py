import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from services.slide_service import SlideService, replay_slide_times


class SlideTimingTests(unittest.TestCase):
    def test_new_index_distinguishes_explicit_zero_from_missing_invalid_and_boolean(self):
        look = Mock()
        look.get_ppt_snapshots.return_value = [
            {"image_url": f"https://example.test/{i}.jpg", "created_sec": seconds}
            for i, seconds in enumerate([0, None, "bad", False, -3, 13.25])
        ]
        look.download_snapshot.return_value = b"fixture"
        with tempfile.TemporaryDirectory() as directory:
            index = SlideService().download(look, "course", "lecture", Path(directory))
            items = json.loads(index.read_text(encoding="utf-8"))["items"]
        self.assertEqual([item["timestamp"] for item in items], [0, None, None, None, None, 13.25])
        self.assertEqual([item["timestamp_valid"] for item in items], [True, False, False, False, False, True])
        self.assertEqual([(i, timestamp) for i, _, timestamp in replay_slide_times(items, set())], [(1, 0), (6, 13.25)])
