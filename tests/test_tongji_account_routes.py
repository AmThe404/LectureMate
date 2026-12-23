import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.look_service import LookAuthError, LookService
from services.tongji_account_service import TongjiAccountService


class CredentialStore:
    def __init__(self):
        self.values = {}

    def set(self, key, value): self.values[key] = value
    def get(self, key): return self.values.get(key)
    def delete(self, key): self.values.pop(key, None)


class Look:
    def login(self, username, password):
        if password != "secret": raise LookAuthError("invalid")
    def get_courses(self): return []


class TongjiAccountRouteTests(unittest.TestCase):
    def setUp(self):
        import app as app_module
        self.workspace = tempfile.TemporaryDirectory()
        self.manager = TongjiAccountService(
            accounts_file=Path(self.workspace.name) / "tongji_accounts.json",
            credential_store=CredentialStore(),
            look_service_factory=lambda _owner, _account: Look(),
        )
        self.app = app_module.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="tongji-account-route-test")

    def tearDown(self):
        self.workspace.cleanup()

    def client_for(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["username"] = user_id
        return client

    @patch("routes.look_routes.get_tongji_account_service")
    def test_bind_response_hides_password_and_other_users_are_rejected(self, get_service):
        get_service.return_value = self.manager
        owner = self.client_for("owner")
        bound = owner.post("/api/look/accounts", json={"username": "22500001", "password": "secret"})
        account = bound.get_json()["data"]

        self.assertEqual(bound.status_code, 201)
        self.assertNotIn("password", bound.get_data(as_text=True))
        self.assertNotIn("credential", bound.get_data(as_text=True))

        other = self.client_for("other")
        for response in (
            other.get(f"/api/look/accounts/{account['id']}/courses"),
            other.delete(f"/api/look/accounts/{account['id']}"),
            other.post(f"/api/look/accounts/{account['id']}/reauth", json={"password": "secret"}),
            other.post(f"/api/look/accounts/{account['id']}/default"),
        ):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.get_json()["data"]["code"], "account_not_found")

    @patch("routes.look_routes.get_tongji_account_service")
    @patch("routes.look_routes.course_result_payloads")
    def test_rebinding_restores_course_result_access_under_the_original_account_id(self, course_results, get_service):
        get_service.return_value = self.manager
        owner = self.client_for("owner")
        credentials = {"username": "22500001", "password": "secret"}
        original = owner.post("/api/look/accounts", json=credentials).get_json()["data"]
        account_id = original["id"]
        account_url = f"/api/look/accounts/{account_id}"
        course_url = f"/api/look/courses/course-1/lecture-results?account_id={account_id}"

        self.assertEqual(owner.delete(account_url).status_code, 200)
        self.manager.deduplicate_accounts()
        self.assertEqual(owner.get("/api/look/accounts").get_json()["data"]["accounts"], [])
        self.assertEqual(owner.get(course_url).status_code, 404)
        self.assertEqual(owner.post(f"{account_url}/default").status_code, 404)
        self.assertEqual(owner.post(f"{account_url}/reauth", json=credentials).status_code, 404)
        course_results.assert_not_called()
        failed = owner.post("/api/look/accounts", json={**credentials, "password": "wrong"})
        self.assertEqual(failed.status_code, 400)
        self.assertEqual(failed.get_json()["data"]["code"], "invalid_credentials")
        self.assertEqual(owner.get(course_url).status_code, 404)

        rebound = owner.post("/api/look/accounts", json=credentials).get_json()["data"]
        self.assertEqual(rebound["id"], account_id)
        self.assertTrue(rebound["is_default"])
        course_results.return_value = {"lecture-1": {"note_id": "original-note"}}
        response = owner.get(course_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["results"]["lecture-1"]["note_id"], "original-note")
        course_results.assert_called_once_with("owner", account_id, "course-1")

    @patch("routes.look_routes.get_tongji_account_service")
    @patch("playwright.sync_api.sync_playwright")
    def test_browser_launch_failure_reports_service_unavailable(self, playwright, get_service):
        from playwright.sync_api import Error

        get_service.return_value = self.manager
        owner = self.client_for("owner")
        credentials = {"username": "22500001", "password": "secret"}
        bound = owner.post("/api/look/accounts", json=credentials).get_json()["data"]
        self.manager.look_service_factory = lambda _owner, _account: LookService()
        chromium = playwright.return_value.__enter__.return_value.chromium
        chromium.launch.side_effect = Error("Executable doesn't exist at private path")

        for response in (
            owner.post("/api/look/accounts", json=credentials),
            owner.post(f"/api/look/accounts/{bound['id']}/reauth", json={"password": "secret"}),
        ):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.get_json()["data"]["code"], "look_browser_unavailable")
            self.assertNotIn("private path", response.get_data(as_text=True))
        self.assertEqual(self.manager.get_owned_account("owner", bound["id"])["auth_status"], "valid")


if __name__ == "__main__":
    unittest.main()
