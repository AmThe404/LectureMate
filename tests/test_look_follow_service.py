import unittest

from services.look_follow_service import (
    follow_course,
    is_followed,
    list_follows,
    unfollow_course,
)
from utils.config import LOOK_FOLLOWS_FILE


class LookFollowServiceTests(unittest.TestCase):
    def setUp(self):
        if LOOK_FOLLOWS_FILE.exists():
            LOOK_FOLLOWS_FILE.unlink()

    def test_follow_list_and_unfollow_are_scoped_to_the_account(self):
        course = {"id": "52000", "name": "线性代数B", "teacher": "张甲",
                  "code": "01008", "semester": {"id": "20261", "label": "2026 年秋季学期"}}
        created = follow_course("alice", "account-a", course)
        follow_course("alice", "account-b", {**course, "id": "52001"})
        follow_course("bob", "account-a", {**course, "id": "52002"})

        self.assertEqual(created["course_id"], "52000")
        self.assertEqual([item["course_id"] for item in list_follows("alice", "account-a")], ["52000"])
        self.assertEqual([item["course_id"] for item in list_follows("alice", "account-b")], ["52001"])
        self.assertTrue(is_followed("alice", "account-a", "52000"))
        self.assertFalse(is_followed("alice", "account-b", "52000"))

        self.assertTrue(unfollow_course("alice", "account-a", "52000"))
        self.assertFalse(unfollow_course("alice", "account-a", "52000"))
        self.assertEqual(list_follows("alice", "account-a"), [])
        # Removing one account's follow leaves the other account and user alone.
        self.assertEqual(len(list_follows("alice", "account-b")), 1)
        self.assertEqual(len(list_follows("bob", "account-a")), 1)

    def test_repeated_follow_refreshes_metadata_without_reordering(self):
        first = follow_course("alice", "account-a", {"id": "52000", "name": "旧名"})
        follow_course("alice", "account-a", {"id": "52001", "name": "另一班"})
        updated = follow_course("alice", "account-a", {"id": "52000", "name": "新名"})

        self.assertEqual(updated["course_name"], "新名")
        self.assertEqual(updated["created_at"], first["created_at"])
        self.assertEqual([item["course_id"] for item in list_follows("alice", "account-a")],
                         ["52001", "52000"])

    def test_invalid_identity_is_rejected(self):
        with self.assertRaises(ValueError):
            follow_course("alice", "account-a", {"id": "bad id"})
        with self.assertRaises(ValueError):
            follow_course("alice", "../escape", {"id": "52000"})


if __name__ == "__main__":
    unittest.main()
