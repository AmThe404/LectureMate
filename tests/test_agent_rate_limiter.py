import io
import unittest
from unittest.mock import patch

from app import app
from services.agent_rate_limiter import AgentRateLimiter, RateLimitExceeded, rate_limiter


class _Clock:
    def __init__(self):
        self.value = 0

    def __call__(self):
        return self.value


class AgentRateLimiterTests(unittest.TestCase):
    def test_user_and_ip_window_and_expiry(self):
        clock = _Clock()
        limiter = AgentRateLimiter(clock)
        limiter.limits["agent"] = 1
        first = limiter.acquire("agent", "alice", "127.0.0.1")
        first.release()
        with self.assertRaises(RateLimitExceeded):
            limiter.acquire("agent", "alice", "127.0.0.1")
        clock.value = 61
        lease = limiter.acquire("agent", "alice", "127.0.0.1")
        lease.release()

    def test_concurrency_lease_is_idempotent_and_releases_on_failure(self):
        limiter = AgentRateLimiter(_Clock())
        limiter.concurrent_limits["agent"] = 1
        lease = limiter.acquire("agent", "alice", "127.0.0.1")
        with self.assertRaises(RateLimitExceeded):
            limiter.acquire("agent", "alice", "127.0.0.1")
        lease.release()
        lease.release()
        limiter.acquire("agent", "alice", "127.0.0.1").release()

    def test_route_returns_429_and_retry_after(self):
        app.config.update(TESTING=True, SECRET_KEY="rate-limit-test")
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        old_limit = rate_limiter.limits["agent"]
        rate_limiter.reset()
        rate_limiter.limits["agent"] = 1
        try:
            with patch("routes.voice_agent_routes.run_voice_agent", return_value=("回答", None)):
                self.assertEqual(client.post("/api/voice-agent/query", json={"text": "一次"}).status_code, 200)
                response = client.post("/api/voice-agent/query", json={"text": "二次"})
            self.assertEqual(response.status_code, 429)
            self.assertGreaterEqual(int(response.headers["Retry-After"]), 1)
        finally:
            rate_limiter.limits["agent"] = old_limit
            rate_limiter.reset()

    def test_transcribe_uses_separate_bucket(self):
        app.config.update(TESTING=True, SECRET_KEY="rate-limit-asr-test")
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        old_limit = rate_limiter.limits["asr"]
        rate_limiter.reset()
        rate_limiter.limits["asr"] = 1
        try:
            with patch("routes.voice_agent_routes.transcribe_agent_audio", return_value="文字"):
                payload = {"audio": (io.BytesIO(b"audio"), "voice.webm")}
                self.assertEqual(client.post("/api/voice-agent/transcribe", data=payload).status_code, 200)
                response = client.post("/api/voice-agent/transcribe", data={"audio": (io.BytesIO(b"audio"), "voice.webm")})
            self.assertEqual(response.status_code, 429)
        finally:
            rate_limiter.limits["asr"] = old_limit
            rate_limiter.reset()


if __name__ == "__main__":
    unittest.main()
