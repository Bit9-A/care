from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase

from care.utils.lock import Lock, MultipleItemsLock, ObjectLocked


class SubclassWithoutSuperInitLock(Lock):
    def __init__(self, key):
        self.key = f"lock:sub:{key}"
        self.timeout = 60


class LockTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_release_does_not_delete_other_workers_lock_after_expiry(self):
        lock_a = Lock("inventory-item-1", timeout=60)
        lock_a.acquire()

        # Simula que expiró el lock_a y otro worker adquirió la misma clave
        cache.delete(lock_a.key)
        lock_b = Lock("inventory-item-1", timeout=60)
        lock_b.acquire()

        # Worker A termina tarde y libera: NO debe borrar el lock de Worker B
        self.assertFalse(lock_a.release())
        with self.assertRaises(ObjectLocked):
            Lock("inventory-item-1", timeout=60).acquire()

        self.assertTrue(lock_b.release())

    def test_release_without_acquire_or_double_release_is_safe(self):
        lock = Lock("inventory-item-2", timeout=60)
        self.assertFalse(lock.release())
        lock.acquire()
        self.assertTrue(lock.release())
        self.assertFalse(lock.release())

    def test_subclass_without_super_init_release_before_acquire_is_safe(self):
        sub_lock = SubclassWithoutSuperInitLock("order-1")
        self.assertFalse(sub_lock.release())

    def test_multiple_items_lock_deduplicates_orders_and_rolls_back(self):
        existing = Lock("item-b", timeout=60)
        existing.acquire()

        multi = MultipleItemsLock(["item-c", "item-a", "item-b", "item-a"], timeout=60)
        self.assertEqual(multi.keys, ["lock:item-a", "lock:item-b", "lock:item-c"])

        with self.assertRaises(ObjectLocked):
            multi.acquire()

        # item-a fue liberado en rollback, pero item-b sigue bloqueado por existing
        reacquire_a = Lock("item-a", timeout=60)
        reacquire_a.acquire()
        reacquire_a.release()
        with self.assertRaises(ObjectLocked):
            Lock("item-b", timeout=60).acquire()

    def test_release_uses_lua_eval_with_encoded_token_and_respects_ignore_exceptions(
        self,
    ):
        fake_redis = MagicMock()
        fake_redis.eval.return_value = 0
        fake_client = MagicMock()
        fake_client.encode.side_effect = lambda val: f"enc:{val}"
        fake_client.get_client.return_value = fake_redis

        fake_cache = MagicMock()
        fake_cache.add.return_value = True
        fake_cache.make_key.side_effect = lambda key: f":1:{key}"
        fake_cache.client = fake_client
        fake_cache._ignore_exceptions = True
        del fake_cache.delete_if_equals

        with patch("care.utils.lock.cache", fake_cache):
            lock = Lock("redis-key", timeout=30)
            lock.acquire()
            token = lock.token
            self.assertFalse(lock.release())
            fake_redis.eval.assert_called_once()
            args = fake_redis.eval.call_args[0]
            self.assertEqual(args[1], 1)
            self.assertEqual(args[2], ":1:lock:redis-key")
            self.assertEqual(args[3], f"enc:{token}")

            # Error de Redis con _ignore_exceptions=True no rompe __exit__
            fake_redis.eval.side_effect = ConnectionError("redis down")
            lock.acquire()
            self.assertFalse(lock.release())
