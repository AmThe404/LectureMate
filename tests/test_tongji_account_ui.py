import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.look_service import LookAuthError
from services.tongji_account_service import TongjiAccountService


class CredentialStore:
    def __init__(self):
        self.values = {}

    def set(self, key, value):
        self.values[key] = value

    def get(self, key):
        return self.values.get(key)

    def delete(self, key):
        self.values.pop(key, None)


class Look:
    def __init__(self):
        self.authenticated = False

    def login(self, username, password):
        if password != "secret":
            raise LookAuthError("invalid")
        self.authenticated = True

    def get_courses(self):
        if not self.authenticated:
            raise LookAuthError("expired")
        return [{"id": "course-1", "name": "测试课程"}]


class TongjiAccountUiTests(unittest.TestCase):
    def setUp(self):
        import app as app_module

        self.workspace = tempfile.TemporaryDirectory()
        self.looks = {}
        self.manager = TongjiAccountService(
            accounts_file=Path(self.workspace.name) / "tongji_accounts.json",
            credential_store=CredentialStore(),
            look_service_factory=self.look_for,
        )
        self.app = app_module.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="tongji-account-ui-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "user-a"
            session["username"] = "user-a"

    def tearDown(self):
        self.workspace.cleanup()

    def look_for(self, _owner, account_id):
        return self.looks.setdefault(account_id, Look())

    @patch("routes.look_routes.get_tongji_account_service")
    def test_navigation_and_account_management_page_are_separate_from_look(self, get_service):
        get_service.return_value = self.manager

        page = self.client.get("/settings/tongji-accounts").get_data(as_text=True)
        look = self.client.get("/look").get_data(as_text=True)
        self.assertNotIn("个性化设置", page)
        self.assertIn("已绑定账号", page)
        self.assertIn('type="password"', page)
        self.assertNotIn("lookAccountSelect", look)
        self.assertNotIn("lookBindForm", look)
        self.assertIn("lookAccountState", look)
        # The search snapshot is scoped to one backend run, so the page must
        # carry that run's id for the script to compare against.
        self.assertIn('data-look-runtime="', look)
        script = Path("static/js/look.js").read_text(encoding="utf-8")
        self.assertIn("前往同济账号管理", script)
        self.assertIn('"reauth_required"', script)
        account_script = Path("static/js/tongji_accounts.js").read_text(encoding="utf-8")
        self.assertIn("submit.disabled = true", account_script)

    @patch("routes.look_routes.get_tongji_account_service")
    def test_look_reports_missing_or_invalid_active_account_for_management(self, get_service):
        get_service.return_value = self.manager

        unbound = self.client.get("/api/look/active-account")
        self.assertEqual(unbound.status_code, 409)
        self.assertEqual(unbound.get_json()["data"]["code"], "no_bound_account")

        account = self.manager.bind("user-a", "22500001", "secret")
        stored = self.manager.get_owned_account("user-a", account["id"])
        stored["is_default"] = False
        self.manager._write([stored])
        inactive = self.client.get("/api/look/active-account")

        self.assertEqual(inactive.status_code, 409)
        self.assertEqual(inactive.get_json()["data"]["code"], "no_active_account")

    @patch("routes.look_routes.get_tongji_account_service")
    def test_account_management_lists_accounts_and_switches_persisted_active_account(self, get_service):
        get_service.return_value = self.manager
        first = self.manager.bind("user-a", "22500001", "secret")
        second = self.manager.bind("user-a", "22500002", "secret")

        accounts = self.client.get("/api/look/accounts").get_json()["data"]["accounts"]
        self.assertEqual([item["username"] for item in accounts], ["22500001", "22500002"])
        response = self.client.post(f"/api/look/accounts/{second['id']}/default")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["is_default"])
        self.assertEqual(self.manager.list_accounts("user-a")[0]["id"], second["id"])
        self.assertFalse(self.manager.get_owned_account("user-a", first["id"])["is_default"])

    @patch("routes.look_routes.get_tongji_account_service")
    def test_look_courses_uses_current_account_without_exposing_account_selector(self, get_service):
        get_service.return_value = self.manager
        account = self.manager.bind("user-a", "22500001", "secret")

        response = self.client.get("/api/look/courses")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["courses"][0]["id"], "course-1")
        self.assertTrue(self.manager.get_owned_account("user-a", account["id"])["is_default"])


if __name__ == "__main__":
    unittest.main()
