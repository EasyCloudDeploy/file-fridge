import os
import time
from collections import defaultdict
from collections.abc import Callable
from functools import wraps

from fastapi import HTTPException, Request


class RateLimiter:
    """Simple in-memory rate limiter using token bucket algorithm."""

    def __init__(self, requests_per_minute: int = 60):
        self.requests_per_minute = requests_per_minute
        self.requests = defaultdict(list)
        self.cleanup_interval = 60  # Clean up old records every minute
        self.last_cleanup = time.time()
        self.is_testing = os.environ.get("TESTING", "").lower() == "true"

    def is_allowed(self, identifier: str) -> bool:
        """Check if request is allowed for given identifier."""
        if self.is_testing and os.environ.get("DISABLE_RATE_LIMIT", "true").lower() == "true":
            return True

        now = time.time()

        # Clean up old records periodically
        if now - self.last_cleanup > self.cleanup_interval:
            self._cleanup(now)

        # Get requests for this identifier
        user_requests = self.requests[identifier]

        # Remove requests older than 1 minute
        cutoff = now - 60
        user_requests[:] = [t for t in user_requests if t > cutoff]

        # Check if under limit
        if len(user_requests) < self.requests_per_minute:
            user_requests.append(now)
            return True
        return False

    def _cleanup(self, now: float):
        """Remove stale records from all users."""
        cutoff = now - 60
        stale_users = []
        for user_id, timestamps in self.requests.items():
            timestamps[:] = [t for t in timestamps if t > cutoff]
            if not timestamps:
                stale_users.append(user_id)

        for user_id in stale_users:
            del self.requests[user_id]

        self.last_cleanup = now


# Global rate limiter instance
_remote_rate_limiter = RateLimiter(requests_per_minute=100)

# Global rate limiter for login
_login_rate_limiter = RateLimiter(requests_per_minute=5)


def get_rate_limit_key(request: Request) -> str:
    """Extract rate limit key from request."""
    # SECURITY: Always use the direct client IP (request.client.host) to prevent
    # rate limit bypass via spoofed X-Forwarded-For or X-Instance-UUID headers.
    # The ASGI server (Uvicorn) should be configured to handle trusted proxies
    # and populate request.client.host correctly.
    client_ip = request.client.host if request.client else "unknown"
    return f"ip:{client_ip}"


def check_rate_limit(request: Request) -> None:
    """Check rate limit and raise HTTPException if exceeded."""
    key = get_rate_limit_key(request)
    if not _remote_rate_limiter.is_allowed(key):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Please try again later.",
            headers={"Retry-After": "60"},
        )


def check_login_rate_limit(request: Request) -> None:
    """Check login rate limit and raise HTTPException if exceeded."""
    key = get_rate_limit_key(request)
    if not _login_rate_limiter.is_allowed(key):
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Please try again later.",
            headers={"Retry-After": "60"},
        )


def rate_limit(requests_per_minute: int = 60):
    """Decorator to rate limit an endpoint."""
    limiter = RateLimiter(requests_per_minute=requests_per_minute)

    def decorator(func: Callable):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            request = None
            for arg in args:
                if isinstance(arg, Request):
                    request = arg
                    break
            for arg in kwargs.values():
                if isinstance(arg, Request):
                    request = arg
                    break

            if request:
                key = get_rate_limit_key(request)
                if not limiter.is_allowed(key):
                    raise HTTPException(
                        status_code=429,
                        detail="Rate limit exceeded. Please try again later.",
                        headers={"Retry-After": "60"},
                    )

            return await func(*args, **kwargs)

        return wrapper

    return decorator


def rate_limit_dependency(requests_per_minute: int = 60):
    """
    Factory to create a FastAPI dependency for rate limiting.
    A reasonable default: 20 requests per minute per IP for /identity,
    5 requests per minute per IP for /connection-request.
    """
    limiter = RateLimiter(requests_per_minute=requests_per_minute)

    def _check_rate_limit(request: Request) -> None:
        key = get_rate_limit_key(request)
        if not limiter.is_allowed(key):
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please try again later.",
                headers={"Retry-After": "60"},
            )

    return _check_rate_limit
