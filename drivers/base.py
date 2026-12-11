# -*- coding: utf-8 -*-
"""界面锁：「激活窗口 → 写剪贴板 → 粘贴 → 回车」这几步会抢鼠标、键盘和剪贴板。
所有会动微信界面的操作都必须包在 ui_operation() 里，同一时刻只有一个在做。
（2026-12-09 删掉了企业微信那套驱动，只留这个锁。）
"""
import contextlib
import logging
import threading
import time

log = logging.getLogger('drivers')

# 全局界面锁，两层：
#   1. UI_LOCK（RLock）：同一个程序里的多个线程排队；同一线程套着拿不会自己卡死。
#   2. UI_MUTEX（Windows 命名互斥量）：同一台电脑上的多套微信小秘（各管一个微信号）之间排队。
#      wechatauto 自己的 @uilock 也换成它（install_wechatauto_lock），库内部的界面操作同样排队。
UI_LOCK = threading.RLock()
_SLOW_WAIT = 5.0     # 排队超过这么多秒就记一条日志，方便查卡顿
UI_MUTEX_NAME = 'Local\\WechatBot_UI'


class NamedMutex:
    """跨进程互斥量（同一线程可重入）。不是 Windows / 没装 pywin32 时什么都不做。"""

    def __init__(self, name):
        self.name = name
        self._h = None
        self._ok = True

    def _handle(self):
        if self._h is None and self._ok:
            try:
                import win32event
                self._h = win32event.CreateMutex(None, False, self.name)
            except Exception:
                self._ok = False
        return self._h

    def acquire(self, block=True, timeout=None):
        h = self._handle()
        if h is None:
            return True
        import win32event
        ms = win32event.INFINITE if (block and timeout is None) else int(max(0.0, timeout or 0) * 1000)
        r = win32event.WaitForSingleObject(h, ms)
        if r == win32event.WAIT_ABANDONED:
            log.warning('[界面锁] 另一套程序拿着界面锁时退出了，接着用')
        return r in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED)

    def release(self):
        h = self._handle()
        if h is not None:
            import win32event
            win32event.ReleaseMutex(h)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


UI_MUTEX = NamedMutex(UI_MUTEX_NAME)


def install_wechatauto_lock():
    """把 wechatauto 的 @uilock 进程锁换成跨程序的命名互斥量。"""
    try:
        from wechatauto.utils.lock import LockManager
    except Exception:
        return False
    LockManager.process_lock = UI_MUTEX
    return True


@contextlib.contextmanager
def ui_operation(what='', timeout=120.0):
    """独占鼠标/键盘/剪贴板。拿不到锁（超时）抛 TimeoutError，不会无限卡住。"""
    t0 = time.monotonic()
    if not UI_LOCK.acquire(timeout=timeout):
        raise TimeoutError('等界面锁超时（%s）' % what)
    left = max(0.0, timeout - (time.monotonic() - t0))
    if not UI_MUTEX.acquire(timeout=left):
        UI_LOCK.release()
        raise TimeoutError('等界面锁超时（%s，另一套程序一直在操作微信）' % what)
    waited = time.monotonic() - t0
    if waited > _SLOW_WAIT:
        log.info('[界面锁] %s 排队了 %.1f 秒', what, waited)
    try:
        yield
    finally:
        UI_MUTEX.release()
        UI_LOCK.release()
