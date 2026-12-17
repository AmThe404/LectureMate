import unittest

from app import app


class CsrfProtectionTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, SECRET_KEY="csrf-test")
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="alice", username="alice", csrf_token="expected-token")

    def test_authenticated_state_change_requires_csrf_token(self):
        response = self.client.post("/api/voice-agent/conversations", auto_csrf=False)
        self.assertEqual(response.status_code, 403)

        response = self.client.post("/api/voice-agent/conversations", headers={"X-CSRF-Token": "wrong"}, auto_csrf=False)
        self.assertEqual(response.status_code, 403)

        response = self.client.post("/api/voice-agent/conversations", headers={"X-CSRF-Token": "expected-token"}, auto_csrf=False)
        self.assertEqual(response.status_code, 200)

    def test_origin_and_fetch_metadata_are_checked(self):
        headers = {"X-CSRF-Token": "expected-token", "Origin": "https://attacker.example"}
        self.assertEqual(self.client.post("/api/voice-agent/conversations", headers=headers, auto_csrf=False).status_code, 403)
        headers = {"X-CSRF-Token": "expected-token", "Sec-Fetch-Site": "cross-site"}
        self.assertEqual(self.client.post("/api/voice-agent/conversations", headers=headers, auto_csrf=False).status_code, 403)

    def test_login_and_register_are_public_entrypoint_exceptions(self):
        self.assertNotEqual(self.client.post("/api/auth/login", json={"username": "missing", "password": "missing"}, auto_csrf=False).status_code, 403)
        self.assertNotEqual(self.client.post("/api/auth/register", json={"username": "", "password": ""}, auto_csrf=False).status_code, 403)

    def test_logout_requires_csrf_after_login(self):
        self.assertEqual(self.client.post("/api/auth/logout", auto_csrf=False).status_code, 403)
        self.assertEqual(self.client.post("/api/auth/logout", headers={"X-CSRF-Token": "expected-token"}, auto_csrf=False).status_code, 200)


if __name__ == "__main__":
    unittest.main()
