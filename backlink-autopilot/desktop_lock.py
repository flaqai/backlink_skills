"""设备级桌面动作锁。

Skydive 和 Computer Use 使用前台输入时必须持有该锁。Playwright/CDP
只读核验可以在锁期间继续，任何前台点击、窗口切换和视觉操作都必须等待。
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path


class DesktopLockBusy(RuntimeError):
    pass


class DesktopLock:
    def __init__(self, path: str | Path, owner: str, brand: str, site: str):
        self.path = Path(path)
        self.owner = owner
        self.brand = brand
        self.site = site
        self.handle = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.handle.close()
            self.handle = None
            raise DesktopLockBusy("设备桌面正在被其它视觉任务占用") from exc
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(json.dumps({
            "owner": self.owner,
            "brand": self.brand,
            "site": self.site,
            "pid": os.getpid(),
            "acquired_at": time.time(),
        }, ensure_ascii=False))
        self.handle.flush()

    def release(self) -> None:
        if self.handle is None:
            return
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


__all__ = ["DesktopLock", "DesktopLockBusy"]
