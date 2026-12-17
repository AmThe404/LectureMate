"""Time-window transcript reading without external services."""

import json
import unittest

from services.lecture_transcript_search import transcript_window


def segments(count, seconds_each=10, text="课堂内容"):
    return [{"text": text, "start": index * seconds_each, "end": (index + 1) * seconds_each}
            for index in range(count)]


class TranscriptWindowTests(unittest.TestCase):
    def test_default_window_stops_after_five_minutes(self):
        window = transcript_window(segments(100))
        self.assertEqual((window["start_seconds"], window["end_seconds"]), (0.0, 300.0))
        self.assertEqual(len(window["segments"]), 30)
        self.assertEqual(window["duration_seconds"], 1000.0)
        self.assertEqual(window["next_start_seconds"], 300.0)
        self.assertFalse(window["truncated"])
        self.assertFalse(window["window_capped"])

    def test_explicit_window_returns_only_overlapping_segments(self):
        window = transcript_window(segments(10), 25, 45)
        self.assertEqual([row["start_seconds"] for row in window["segments"]], [20.0, 30.0, 40.0])
        self.assertEqual([row["end_seconds"] for row in window["segments"]], [30.0, 40.0, 50.0])
        self.assertEqual((window["start_seconds"], window["end_seconds"]), (25.0, 45.0))
        self.assertEqual(window["next_start_seconds"], 45.0)

    def test_window_longer_than_ten_minutes_is_capped(self):
        window = transcript_window(segments(200), 0, 1800)
        self.assertEqual(window["end_seconds"], 600.0)
        self.assertTrue(window["window_capped"])
        self.assertEqual(window["next_start_seconds"], 600.0)

    def test_character_budget_truncates_and_points_to_the_next_segment(self):
        window = transcript_window(segments(20, text="讲" * 500), 0, 200)
        self.assertEqual(len(window["segments"]), 11)
        self.assertTrue(window["truncated"])
        self.assertEqual(window["next_start_seconds"], 110.0)

    def test_range_beyond_the_transcript_is_empty_not_an_error(self):
        window = transcript_window(segments(10), 500)
        self.assertEqual(window["segments"], [])
        self.assertEqual(window["duration_seconds"], 100.0)
        self.assertIsNone(window["next_start_seconds"])

    def test_reversed_range_is_rejected(self):
        with self.assertRaises(ValueError):
            transcript_window(segments(10), 90, 60)

    def test_result_limit_drops_whole_trailing_segments(self):
        dense = segments(120, seconds_each=1, text="密集" * 20)
        window = transcript_window(dense, 0, 120, result_limit=4000)
        self.assertTrue(window["segments"])
        self.assertTrue(window["truncated"])
        self.assertLessEqual(len(json.dumps(window, ensure_ascii=False)), 4000)
        self.assertEqual(window["end_seconds"], 120.0)
        self.assertEqual(window["covered_until_seconds"], window["segments"][-1]["end_seconds"])
        self.assertEqual(window["text_characters"],
                         sum(len(row["text"]) + 1 for row in window["segments"]))

    def test_next_start_resumes_at_the_first_unread_segment(self):
        dense = [{"text": f"第{index}段", "start": index + 0.7, "end": index + 1.7}
                 for index in range(120)]
        window = transcript_window(dense, 0, 120, result_limit=4000)
        cursor = window["next_start_seconds"]
        self.assertIsInstance(cursor, int)
        self.assertLessEqual(cursor, window["covered_until_seconds"])
        resumed = transcript_window(dense, cursor, 120, result_limit=4000)
        first_unread = dense[len(window["segments"])]["text"]
        self.assertIn(first_unread, [row["text"] for row in resumed["segments"]])

    def test_single_segment_over_the_budget_is_reported_instead_of_skipped(self):
        huge = [{"text": "长" * 9000, "start": 0, "end": 5},
                {"text": "后面的内容", "start": 605, "end": 610}]
        window = transcript_window(huge, 0, 600, result_limit=4000)
        self.assertEqual(window["segments"], [])
        self.assertTrue(window["truncated"])
        self.assertEqual(window["covered_until_seconds"], 0.0)
        self.assertEqual(window["next_start_seconds"], 0)
        self.assertEqual(window["unread_segment"],
                         {"start_seconds": 0.0, "end_seconds": 5.0, "text_characters": 9000})
        retry = transcript_window(huge, window["next_start_seconds"], 600, result_limit=4000)
        self.assertEqual(retry["unread_segment"], window["unread_segment"])

    def test_result_limit_does_not_trim_a_window_that_already_fits(self):
        window = transcript_window(segments(60), 0, 300, result_limit=7600)
        self.assertEqual(len(window["segments"]), 30)
        self.assertFalse(window["truncated"])
        self.assertEqual(window["next_start_seconds"], 300)

    def test_cursor_continues_without_repeating_or_skipping(self):
        dense = [{"text": f"第{index}段", "start": index, "end": index + 1} for index in range(50)]
        first = transcript_window(dense, 0, 50, result_limit=800)
        cursor = first["next_cursor"]
        self.assertEqual(cursor, len(first["segments"]))
        second = transcript_window(dense, 0, 50, result_limit=800, cursor=cursor)
        self.assertEqual(second["resumed_from_seconds"], float(cursor))
        self.assertEqual(second["segments"][0]["text"], dense[cursor]["text"])
        self.assertEqual([row["text"] for row in second["segments"]],
                         [f"第{index}段" for index in range(cursor, cursor + len(second["segments"]))])

    def test_invalid_cursor_is_rejected(self):
        with self.assertRaises(ValueError):
            transcript_window(segments(10), 0, 100, cursor=11)
        with self.assertRaises(ValueError):
            transcript_window(segments(10), 0, 100, cursor="3")


if __name__ == "__main__":
    unittest.main()
