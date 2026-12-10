"""Redis-backed one-time registration confirmation codes."""

import secrets

import redis
from django.conf import settings


_KEY_PREFIX = "accounts:registration-confirmation:"
_CONSUME_SCRIPT = """
local stored_code = redis.call('GET', KEYS[1])
if stored_code and stored_code == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def get_redis_client():
    return redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)


def _key_for_user(user_id):
    return f"{_KEY_PREFIX}{user_id}"


def create_confirmation_code(user):
    code = f"{secrets.randbelow(1_000_000):06d}"
    get_redis_client().set(
        _key_for_user(user.pk),
        code,
        ex=settings.CONFIRMATION_CODE_TTL,
    )
    return code


def consume_confirmation_code(user, code):
    """Check and delete a matching code in one Redis operation."""
    return bool(
        get_redis_client().eval(
            _CONSUME_SCRIPT,
            1,
            _key_for_user(user.pk),
            code,
        )
    )


def discard_confirmation_code(user):
    get_redis_client().delete(_key_for_user(user.pk))


def cleanup_expired_confirmation_codes():
    """Remove confirmation keys whose Redis expiry has reached zero.

    Redis TTL normally removes expired keys itself. This scheduled sweep is a
    defensive cleanup for keys Redis still reports at the exact expiry
    boundary; keys with a positive TTL or no TTL are left untouched.
    """
    client = get_redis_client()
    deleted = 0
    for key in client.scan_iter(match=f"{_KEY_PREFIX}*", count=100):
        if client.pttl(key) == 0:
            deleted += client.delete(key)
    return deleted
