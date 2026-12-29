"""Limits login attempts per account."""

import time
from collections import defaultdict, deque


class LoginLimiter:
    """Allows at most `limit` attempts per account in any `window` seconds."""

    def __init__(self, limit=5, window=60.0, clock=time.monotonic):
        self.limit = limit
        self.window = window
        self.clock = clock
        self.attempts = defaultdict(deque)

    def allow(self, account):
        q = self.attempts[account]
        if len(q) >= self.limit:
            return False
        n = self.clock()
        while q and n - q[0] >= self.window: q.popleft()
        q.append(n)
        return True
