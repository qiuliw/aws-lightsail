from threading import Lock
from weakref import WeakValueDictionary

_locks = WeakValueDictionary()
_locks_guard = Lock()


def lock_for_instance(
    user_id: int, credential_id: int, region: str, name: str, account_id: str | None = None
):
    key = (account_id, region, name) if account_id else (user_id, credential_id, region, name)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = Lock()
            _locks[key] = lock
        return lock
