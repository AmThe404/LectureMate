import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.look_service import LookAuthError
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


if __name__ == "__main__":
    unittest.main()
