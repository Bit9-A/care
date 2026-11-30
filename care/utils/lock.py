import logging
import uuid

from django.conf import settings
from django.core.cache import cache
from rest_framework.exceptions import APIException

logger = logging.getLogger(__name__)

_RELEASE_LUA_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


class ObjectLocked(APIException):
    status_code = 423
    default_detail = "The resource you are trying to access is locked"
    default_code = "object_locked"


def _acquire_key(key: str, timeout: int) -> str:
    token = uuid.uuid4().hex
    if not cache.add(key, token, timeout=timeout):
        raise ObjectLocked
    return token


def _release_key(key: str, token: str) -> bool:
    if hasattr(cache, "delete_if_equals"):
        return bool(cache.delete_if_equals(key, token))

    client_wrapper = getattr(cache, "client", None)
    if client_wrapper is not None and hasattr(client_wrapper, "get_client"):
        try:
            redis_key = cache.make_key(key)
            encoded_token = client_wrapper.encode(token)
            redis_client = client_wrapper.get_client(write=True)
            return bool(
                redis_client.eval(_RELEASE_LUA_SCRIPT, 1, redis_key, encoded_token)
            )
        except Exception:
            if getattr(cache, "_ignore_exceptions", False) or getattr(
                client_wrapper, "_ignore_exceptions", False
            ):
                logger.warning(
                    "Ignored cache exception while releasing lock %s", key, exc_info=True
                )
                return False
            raise

    if cache.get(key) == token:
        return bool(cache.delete(key))
    return False


class Lock:
    token: str | None = None

    def __init__(self, key, timeout=settings.LOCK_TIMEOUT):
        self.key = f"lock:{key}"
        self.timeout = timeout
        self.token = None

    def acquire(self):
        self.token = _acquire_key(self.key, self.timeout)

    def release(self):
        if self.token is None:
            return False
        token = self.token
        self.token = None
        return _release_key(self.key, token)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False


class MultipleItemsLock:
    def get_key(self, key):
        return f"lock:{key}"

    def __init__(self, keys, timeout=settings.LOCK_TIMEOUT):
        self.keys = sorted({self.get_key(key) for key in keys})
        self.aquired_keys = []
        self.acquired_tokens: dict[str, str] = {}
        self.timeout = timeout

    def acquire(self):
        for key in self.keys:
            try:
                token = _acquire_key(key, self.timeout)
            except Exception:
                self.release()
                raise
            self.aquired_keys.append(key)
            self.acquired_tokens[key] = token

    def release(self):
        try:
            for key in reversed(self.aquired_keys):
                token = self.acquired_tokens.pop(key, None)
                if token is not None:
                    try:
                        _release_key(key, token)
                    except Exception:
                        logger.warning(
                            "Failed to release lock %s", key, exc_info=True
                        )
        finally:
            self.aquired_keys = []
            self.acquired_tokens.clear()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False
