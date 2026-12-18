# q.py -- 有界线程安全队列。MicroPython 标准库无 queue，这里自给。
#
# 满时丢弃最旧元素，保证生产者永不阻塞（线程里不能长时间卡住）。

import _thread


class Queue:
    def __init__(self, maxlen=32):
        self._items = []
        self._max = maxlen
        self._lock = _thread.allocate_lock()

    def put(self, item):
        with self._lock:
            if len(self._items) >= self._max:
                self._items.pop(0)
            self._items.append(item)

    def get(self):
        with self._lock:
            if not self._items:
                return None
            return self._items.pop(0)

    def clear(self):
        with self._lock:
            self._items = []

    def __len__(self):
        with self._lock:
            return len(self._items)
