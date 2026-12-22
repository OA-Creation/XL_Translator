"""删除任务记录和复核数据的保存互斥。"""

from __future__ import annotations

import threading

#: 已结束任务的复核数据：保存（先确认任务还在，再写）和删除记录都拿着它，晚到的保存不会把目录又建回来。
DATA_LOCK = threading.RLock()
