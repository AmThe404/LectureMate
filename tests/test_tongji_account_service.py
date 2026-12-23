import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
from time import sleep
from unittest.mock import patch

from services.look_service import LookAuthError


class FakeCredentialStore:
    def __init__(self):
        self.values = {}

    def set(self, key, password):
        self.values[key] = password

    def get(self, key):
        return self.values.get(key)

    def delete(self, key):
        self.values.pop(key, None)


class FakeLookService:
    def __init__(self, authenticated=False, login_error=None):
        self.authenticated = authenticated
        self.login_error = login_error
        self.login_calls = 0

    def login(self, username, password):
        self.login_calls += 1
        if self.login_error:
            raise self.login_error
        if password not in {"secret", "new-secret"}:
            raise LookAuthError("invalid")
        self.authenticated = True

    def get_courses(self):
        if not self.authenticated:
            raise LookAuthError("expired")
        return [{"id": "course-1", "name": "课程"}]


class TongjiAccountServiceTests(unittest.TestCase):
    def setUp(self):
        from services.tongji_account_service import TongjiAccountService

        self.workspace = tempfile.TemporaryDirectory()
        self.store = FakeCredentialStore()
        self.services = {}

        def factory(owner_id, account_id):
            return self.services.setdefault((owner_id, account_id), FakeLookService())

        self.service = TongjiAccountService(
            accounts_file=Path(self.workspace.name) / "tongji_accounts.json",
            credential_store=self.store,
            look_service_factory=factory,
        )

    def tearDown(self):
        self.workspace.cleanup()

    def test_binds_multiple_accounts_without_storing_password_in_json(self):
        first = self.service.bind("user-a", "22500001", "secret")
        second = self.service.bind("user-a", "22500002", "secret")

        accounts = self.service.list_accounts("user-a")
        serialized = self.service.accounts_file.read_text(encoding="utf-8")

        self.assertEqual([item["username"] for item in accounts], ["22500001", "22500002"])
        self.assertTrue(first["is_default"])
        self.assertFalse(second["is_default"])
        self.assertNotIn("secret", serialized)
        self.assertNotIn("credential_key", first)
        self.assertEqual(self.store.get(f"user-a:{first['id']}"), "secret")
        self.assertIsNot(self.services[("user-a", first["id"])], self.services[("user-a", second["id"])])

    def test_rebinding_same_username_is_idempotent_and_updates_credential(self):
        first = self.service.bind("user-a", "22500001", "secret")
        rebound = self.service.bind("user-a", "22500001", "new-secret")

        self.assertEqual(rebound["id"], first["id"])
        self.assertEqual(len(self.service.list_accounts("user-a")), 1)
        self.assertEqual(self.store.get(f"user-a:{first['id']}"), "new-secret")

    def test_repeated_bind_requests_keep_one_account(self):
        accounts = [self.service.bind("user-a", "22500001", "secret") for _ in range(5)]

        self.assertEqual({account["id"] for account in accounts}, {accounts[0]["id"]})
        self.assertEqual(len(self.service.list_accounts("user-a")), 1)

    def test_concurrent_bind_requests_keep_one_account(self):
        class SlowLook(FakeLookService):
            def login(self, username, password):
                sleep(0.02)
                super().login(username, password)

        self.service.look_service_factory = lambda owner_id, account_id: self.services.setdefault(
            (owner_id, account_id), SlowLook()
        )
        with ThreadPoolExecutor(max_workers=5) as executor:
            accounts = list(executor.map(lambda _index: self.service.bind("user-a", "22500001", "secret"), range(5)))

        self.assertEqual({account["id"] for account in accounts}, {accounts[0]["id"]})
        self.assertEqual(len(self.service.list_accounts("user-a")), 1)

    def test_allows_same_username_for_different_owners(self):
        first = self.service.bind("user-a", "22500001", "secret")
        second = self.service.bind("user-b", "22500001", "secret")

        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(len(self.service.list_accounts("user-a")), 1)
        self.assertEqual(len(self.service.list_accounts("user-b")), 1)

    def test_reauthentication_preserves_account_identity(self):
        account = self.service.bind("user-a", "22500001", "secret")
        reauthenticated = self.service.reauthenticate("user-a", account["id"], "new-secret")

        self.assertEqual(reauthenticated["id"], account["id"])
        self.assertEqual(len(self.service.list_accounts("user-a")), 1)
        self.assertEqual(self.store.get(f"user-a:{account['id']}"), "new-secret")

    def test_failed_reauthentication_preserves_existing_credential(self):
        from services.tongji_account_service import ReauthRequiredError

        account = self.service.bind("user-a", "22500001", "secret")
        with self.assertRaises(ReauthRequiredError):
            self.service.reauthenticate("user-a", account["id"], "wrong-password")

        stored = self.service.get_owned_account("user-a", account["id"])
        self.assertEqual(len(self.service.list_accounts("user-a")), 1)
        self.assertEqual(self.store.get(f"user-a:{account['id']}"), "secret")
        self.assertEqual(stored["auth_status"], "reauth_required")

    def test_failed_bind_does_not_create_or_damage_existing_account(self):
        from services.tongji_account_service import InvalidCredentialsError

        account = self.service.bind("user-a", "22500001", "secret")
        with self.assertRaises(InvalidCredentialsError):
            self.service.bind("user-a", "22500001", "wrong-password")
        with self.assertRaises(InvalidCredentialsError):
            self.service.bind("user-a", "22500002", "wrong-password")

        stored = self.service.get_owned_account("user-a", account["id"])
        self.assertEqual(len(self.service.list_accounts("user-a")), 1)
        self.assertEqual(self.store.get(f"user-a:{account['id']}"), "secret")
        self.assertEqual(stored["auth_status"], "valid")

    def test_set_default_and_delete_current_keep_exactly_one_current_account(self):
        first = self.service.bind("user-a", "22500001", "secret")
        second = self.service.bind("user-a", "22500002", "secret")

        self.service.set_default("user-a", second["id"])
        self.assertEqual([item["id"] for item in self.service.list_accounts("user-a") if item["is_default"]], [second["id"]])
        self.service.delete("user-a", second["id"])
        self.assertEqual([item["id"] for item in self.service.list_accounts("user-a") if item["is_default"]], [first["id"]])
        rebound = self.service.bind("user-a", "22500002", "new-secret")
        self.assertEqual(rebound["id"], second["id"])
        self.assertEqual(self.service.get_active_account("user-a")["id"], first["id"])

    def test_deduplicates_legacy_metadata_and_preserves_current_credential(self):
        canonical = {
            "id": "current", "owner_user_id": "user-a", "username": "22500001", "credential_key": "user-a:current",
            "auth_status": "valid", "created_at": "2026-01-01 00:00:00", "updated_at": "2026-01-01 00:00:00", "is_default": True,
        }
        duplicate = {
            "id": "newer", "owner_user_id": "user-a", "username": "22500001", "credential_key": "user-a:newer",
            "auth_status": "valid", "created_at": "2026-02-01 00:00:00", "updated_at": "2026-02-01 00:00:00", "is_default": False,
        }
        second_account = {
            "id": "second", "owner_user_id": "user-a", "username": "22500002", "credential_key": "user-a:second",
            "auth_status": "valid", "created_at": "2026-03-01 00:00:00", "updated_at": "2026-03-01 00:00:00", "is_default": False,
        }
        self.store.set("user-a:current", "secret")
        self.store.set("user-a:newer", "secret")
        self.store.set("user-a:second", "secret")
        self.service._write([canonical, duplicate, second_account])

        removed = self.service.deduplicate_accounts()
        accounts = self.service.list_accounts("user-a")

        self.assertEqual(removed, 1)
        self.assertEqual([item["id"] for item in accounts], ["current", "second"])
        self.assertEqual([item["id"] for item in accounts if item["is_default"]], ["current"])
        self.assertEqual(self.store.get("user-a:current"), "secret")
        self.assertEqual(self.store.get("user-a:newer"), "secret")

    def test_valid_session_does_not_login_and_expired_session_reauthenticates_once(self):
        account = self.service.bind("user-a", "22500001", "secret")
        look = self.services[("user-a", account["id"])]
        calls_after_bind = look.login_calls

        self.assertEqual(self.service.get_courses("user-a", account["id"])[0]["id"], "course-1")
        self.assertEqual(look.login_calls, calls_after_bind)

        look.authenticated = False
        self.assertEqual(self.service.get_courses("user-a", account["id"])[0]["id"], "course-1")
        self.assertEqual(look.login_calls, calls_after_bind + 1)

    def test_auto_reauthentication_releases_login_lock_before_account_status_update(self):
        account = self.service.bind("user-a", "22500001", "secret")
        look = self.services[("user-a", account["id"])]
        look.authenticated = False
        entering_status = Event()
        release_status = Event()
        original_set_status = self.service._set_status
        errors = []

        def mark_status(*args, **kwargs):
            entering_status.set()
            release_status.wait(2)
            return original_set_status(*args, **kwargs)

        def fetch_courses():
            try:
                self.service.get_courses("user-a", account["id"])
            except Exception as exc:
                errors.append(exc)

        with patch.object(self.service, "_set_status", side_effect=mark_status):
            thread = Thread(target=fetch_courses, daemon=True)
            thread.start()
            try:
                self.assertTrue(entering_status.wait(2))
                with self.service._lock:
                    login_lock = self.service._login_lock(account["id"])
                    acquired = login_lock.acquire(timeout=0.5)
                    if acquired:
                        login_lock.release()
            finally:
                release_status.set()
            thread.join(2)

        self.assertTrue(acquired, "account status update must not hold the login lock")
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_failed_auto_reauthentication_requires_user_action_once(self):
        from services.tongji_account_service import ReauthRequiredError

        account = self.service.bind("user-a", "22500001", "secret")
        look = self.services[("user-a", account["id"])]
        look.authenticated = False
        look.login_error = LookAuthError("invalid")

        with self.assertRaises(ReauthRequiredError):
            self.service.get_courses("user-a", account["id"])

        self.assertEqual(look.login_calls, 2)

    def test_owner_is_required_for_access_reauth_and_delete(self):
        from services.tongji_account_service import AccountNotFoundError

        account = self.service.bind("user-a", "22500001", "secret")

        for action in (
            lambda: self.service.get_courses("user-b", account["id"]),
            lambda: self.service.reauthenticate("user-b", account["id"], "secret"),
            lambda: self.service.delete("user-b", account["id"]),
        ):
            with self.assertRaises(AccountNotFoundError):
                action()

        self.service.delete("user-a", account["id"])
        self.assertIsNone(self.store.get(f"user-a:{account['id']}"))
        self.assertEqual(self.service.list_accounts("user-a"), [])
        stored = json.loads(self.service.accounts_file.read_text(encoding="utf-8"))
        self.assertEqual([(item["id"], item["auth_status"], item["is_default"]) for item in stored],
                         [(account["id"], "unbound", False)])


if __name__ == "__main__":
    unittest.main()
