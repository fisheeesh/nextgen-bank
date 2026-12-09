import re

from pydantic import BaseModel

from ..config import settings


class RateLimitConfig(BaseModel):
    max_requests: int
    window_seconds: int
    block_on_exceed: bool = True


API = settings.API_V1_STR

ROUTE_RATE_LIMITS: dict[str, RateLimitConfig] = {
    f"{API}/auth/login/request-otp": RateLimitConfig(max_requests=10, window_seconds=300),
    f"{API}/auth/register": RateLimitConfig(max_requests=3, window_seconds=3600),
    f"{API}/auth/request-password-reset": RateLimitConfig(max_requests=3, window_seconds=3600),
    f"{API}/auth/reset-password/{{token}}": RateLimitConfig(max_requests=5, window_seconds=3600),
    f"{API}/bank-account/transfer/initiate": RateLimitConfig(max_requests=10, window_seconds=3600),
    f"{API}/bank-account/withdraw": RateLimitConfig(max_requests=10, window_seconds=3600),
    f"{API}/bank-account/deposit": RateLimitConfig(max_requests=20, window_seconds=3600),
    f"{API}/bank-account/statement/generate": RateLimitConfig(max_requests=5, window_seconds=3600),
    f"{API}/virtual-card/create": RateLimitConfig(max_requests=5, window_seconds=3600),
    f"{API}/virtual-card/{{card_id}}/top-up": RateLimitConfig(max_requests=20, window_seconds=3600),
    f"{API}/profile/upload/{{image_type}}": RateLimitConfig(max_requests=10, window_seconds=3600),
}

DEFAULT_RATE_LIMIT = RateLimitConfig(max_requests=100, window_seconds=60, block_on_exceed=False)

RATE_LIMIT_WHITELIST = {"/health"}

# * route templates like /virtual-card/{card_id}/top-up become regexes so path params still match
_ROUTE_PATTERNS = [
    (re.compile("^" + re.sub(r"\\\{[^/]+?\\\}", "[^/]+", re.escape(route)) + "$"), route, limit)
    for route, limit in ROUTE_RATE_LIMITS.items()
]


def resolve_rate_limit(path: str) -> tuple[str, RateLimitConfig]:
    for pattern, route, limit in _ROUTE_PATTERNS:
        if pattern.match(path):
            return route, limit
    return path, DEFAULT_RATE_LIMIT
