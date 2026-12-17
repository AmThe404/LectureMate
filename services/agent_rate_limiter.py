import os
import threading
import time
from collections import defaultdict, deque


class RateLimitExceeded(RuntimeError):
    def __init__(self, retry_after):
        super().__init__("请求过于频繁，请稍后重试")
        self.retry_after = max(1, int(retry_after))


class _Lease:
    def __init__(self, limiter, kind, user_key):
        self.limiter, self.kind, self.user_key = limiter, kind, user_key
        self.released = False

    def release(self):
        if not self.released:
            self.released = True
            self.limiter._release(self.kind, self.user_key)


class AgentRateLimiter:
    def __init__(self, clock=None):
        self.clock = clock or time.monotonic
        self.window_seconds = self._env_int("VOICE_AGENT_RATE_WINDOW_SECONDS", 60)
        self.limits = {"agent": self._env_int("VOICE_AGENT_RATE_LIMIT", 60),
                       "asr": self._env_int("VOICE_ASR_RATE_LIMIT", 20)}
        self.concurrent_limits = {"agent": self._env_int("VOICE_AGENT_MAX_CONCURRENT", 2),
                                  "asr": self._env_int("VOICE_ASR_MAX_CONCURRENT", 2)}
        self._lock = threading.RLock()
        self._requests = defaultdict(deque)
        self._active = defaultdict(int)

    @staticmethod
    def _env_int(name, default):
        try:
            return max(1, int(os.getenv(name, default)))
        except (TypeError, ValueError):
            return default

    def acquire(self, kind, user_id, remote_addr):
        if kind not in self.limits:
            raise ValueError("unknown limiter kind")
        now = self.clock()
        user_key, ip_key = str(user_id), str(remote_addr or "unknown")
        with self._lock:
            retry_after = 0
            for scope, key in (("user", user_key), ("ip", ip_key)):
                bucket = self._requests[(kind, scope, key)]
                while bucket and bucket[0] <= now - self.window_seconds:
                    bucket.popleft()
                if len(bucket) >= self.limits[kind]:
                    retry_after = max(retry_after, self.window_seconds - (now - bucket[0]))
            if self._active[(kind, user_key)] >= self.concurrent_limits[kind]:
                raise RateLimitExceeded(1)
            if retry_after:
                raise RateLimitExceeded(retry_after)
            for scope, key in (("user", user_key), ("ip", ip_key)):
                self._requests[(kind, scope, key)].append(now)
            self._active[(kind, user_key)] += 1
            return _Lease(self, kind, user_key)

    def _release(self, kind, user_key):
        with self._lock:
            key = (kind, str(user_key))
            self._active[key] = max(0, self._active[key] - 1)

    def reset(self):
        with self._lock:
            self._requests.clear()
            self._active.clear()


rate_limiter = AgentRateLimiter()
