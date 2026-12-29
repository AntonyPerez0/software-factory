# accounts

`LoginLimiter` slows down password guessing. An account gets `limit` attempts in any `window` seconds. When older attempts fall out of the window, the account can try again.

Run the tests with `python3 -m unittest tests.test_limiter`.
