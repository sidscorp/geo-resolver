from collections import OrderedDict
from copy import deepcopy
from threading import Lock
from time import monotonic


class Cache:
    def __init__(self, size, ttl):
        if size < 0 or ttl < 0:
            raise ValueError("Negative cache configuration")
        self.size, self.ttl = size, ttl
        self.entries = OrderedDict()
        self.lock = Lock()

    def clear(self):
        with self.lock:
            self.entries.clear()

    def get(self, key):
        with self.lock:
            entry = self.entries.get(key)
            if not entry:
                return None
            if entry[0] <= monotonic():
                del self.entries[key]
                return None
            self.entries.move_to_end(key)
        return deepcopy(entry[1])

    def put(self, key, value):
        if not self.size or not self.ttl:
            return
        clone = deepcopy(value)
        with self.lock:
            self.entries[key] = (monotonic() + self.ttl, clone)
            self.entries.move_to_end(key)
            if len(self.entries) > self.size:
                self.entries.popitem(last=False)
