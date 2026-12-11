# -*- coding: utf-8 -*-
"""在微信界面上点开一条合并转发（聊天记录），把里面的图片逐张点成大图，让微信下载到本机（2026-12-08 用户要求）。

微信收到合并转发时不下载里面的大图，要有人点开才有。这里只点开看：不打字、不发消息、不动输入框。
调用方要先把聊天切到 chat_name，并拿着界面锁（drivers.base.ui_operation）。

实机结构（微信 4.x，2026-12-08 开发机）：
  主窗 chat_input_field（Name = 当前聊天名）、chat_message_list；合并转发那行是 ChatBubbleItemView，Name 以「聊天记录<标题>」开头
  点开 → 顶层窗 mmui::RecordDetailWindow（Name = 标题），图片行 mmui::ChatImageItemView
  点图 → 顶层窗 mmui::PreviewWindow，工具栏有「下一张」
"""
import ctypes
import logging
import time
from ctypes import wintypes

log = logging.getLogger('wxbot.record')

RECORD_CLASS = 'mmui::RecordDetailWindow'
PREVIEW_CLASS = 'mmui::PreviewWindow'
IMAGE_CLASS = 'mmui::ChatImageItemView'
CARD_CLASS = 'mmui::ChatBubbleItemView'
WHEEL = 0x0800
WM_CLOSE = 0x0010


class Screen:
    """和真实界面打交道的部分（测试里换成假的）。"""
    def __init__(self, hwnd, pid):
        import uiautomation
        self.a = uiautomation
        self.u = ctypes.windll.user32
        self.hwnd, self.pid = hwnd, pid
        try:
            self.scale = max(1.0, (self.u.GetDpiForWindow(hwnd) or 96) / 96.0)
        except Exception:
            self.scale = 1.0

    def main(self):
        return self.a.ControlFromHandle(self.hwnd)

    def chat_input(self):
        c = self.main().EditControl(AutomationId='chat_input_field')
        return c if c.Exists(2, 0.3) else None

    def message_list(self):
        c = self.main().ListControl(AutomationId='chat_message_list')
        return c if c.Exists(2, 0.3) else None

    def tops(self, cls):
        out = []
        for w in self.a.GetRootControl().GetChildren():
            try:
                if w.ClassName == cls and w.ProcessId == self.pid:
                    out.append(w)
            except Exception:
                continue
        return out

    def rows(self, lst):
        out = []
        for c in lst.GetChildren():
            try:
                b = c.BoundingRectangle
                out.append((c.ClassName or '', c.Name or '', (b.left, b.top, b.right, b.bottom)))
            except Exception:
                continue
        return out

    @staticmethod
    def rect(c):
        b = c.BoundingRectangle
        return b.left, b.top, b.right, b.bottom

    def record_list(self, win):
        c = win.ListControl(ClassName='mmui::RecyclerListView')
        return c if c.Exists(3, 0.3) else None

    def next_button(self, win):
        c = win.ButtonControl(Name='下一张')
        return c if c.Exists(1, 0.2) else None

    def owns(self, x, y):
        """这个点上现在是不是微信（别点到压在上面的别的程序）。"""
        h = self.u.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        p = wintypes.DWORD()
        self.u.GetWindowThreadProcessId(h, ctypes.byref(p))
        return p.value == self.pid

    def click(self, x, y):
        from wechatauto.guia import WinInput
        WinInput().real_click(int(x), int(y))

    def wheel(self, x, y, notches):
        self.u.SetCursorPos(int(x), int(y))
        self.u.mouse_event(WHEEL, 0, 0, int(120 * notches), 0)

    def front(self, win):
        try:
            win.SetActive()
        except Exception:
            pass

    def close(self, win):
        try:
            self.u.PostMessageW(win.NativeWindowHandle, WM_CLOSE, 0, 0)
        except Exception:
            pass

    def sleep(self, s):
        time.sleep(s)


def _clip(r, box):
    """行在列表里露出来的那一段 (上, 下)；露得太少返回 None。"""
    top, bottom = max(r[1], box[1]), min(r[3], box[3])
    return (top, bottom) if bottom - top >= 40 else None


def _find_card(s, title):
    """在当前聊天里找标题是 title 的聊天记录（从最新往上翻），返回 (矩形, 露出来的上下) 或 None。"""
    lst = s.message_list()
    if lst is None:
        return None
    box = s.rect(lst)
    cx, cy = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
    last = None
    for _ in range(15):                      # 先回到最底下（平时打开就在最底下）
        rows = s.rows(lst)
        if rows == last or not s.owns(cx, cy):
            break
        last = rows
        s.wheel(cx, cy, -6)
        s.sleep(0.3)
    last = None
    for _ in range(40):
        rows = s.rows(lst)
        for cls, name, r in reversed(rows):
            if cls == CARD_CLASS and name.startswith('聊天记录' + title):
                seen = _clip(r, box)
                if seen:
                    return r, seen
        if rows == last or not s.owns(cx, cy):
            return None
        last = rows
        s.wheel(cx, cy, 2)
        s.sleep(0.45)
    return None


def _wait(s, fn, seconds):
    for _ in range(max(1, int(seconds / 0.5))):
        got = fn()
        if got:
            return got
        s.sleep(0.5)
    return None


def open_and_load(s, chat_name, title, count, missing, is_self=False):
    """点开聊天记录并逐张看大图，直到 missing() 为 0 或看完 count 张。返回还缺几张；界面走不通返回 None。

    count：记录里有几张图；missing()：本机还缺几张大图（读盘）。"""
    inp = s.chat_input()
    if inp is None or (inp.Name or '').strip() != chat_name:
        log.warning('点开聊天记录：当前聊天不是「%s」，不点', chat_name)
        return None
    s.front(s.main())
    s.sleep(0.3)
    for w in s.tops(RECORD_CLASS):           # 以前开着的聊天记录窗口会挡住或认混
        s.close(w)
    for w in s.tops(PREVIEW_CLASS):
        s.close(w)
    s.sleep(0.5)
    found = _find_card(s, title)
    if not found:
        log.warning('点开聊天记录：在「%s」里没找到「%s」', chat_name, title)
        return None
    r, (top, bottom) = found
    off = int(170 * s.scale)
    x = r[2] - off if is_self else r[0] + off
    y = (top + bottom) // 2
    if not s.owns(x, y):
        log.warning('点开聊天记录：微信窗口被挡住了，不点')
        return None
    record = preview = None
    try:
        s.click(x, y)
        record = _wait(s, lambda: next((w for w in s.tops(RECORD_CLASS) if (w.Name or '') == title), None), 6)
        if record is None:
            log.warning('点开聊天记录：窗口没出来')
            return None
        s.sleep(1.0)
        if not missing():
            return 0
        if not _click_first_image(s, record):
            log.warning('点开聊天记录：窗口里没点到图片')
            return missing()
        preview = _wait(s, lambda: next(iter(s.tops(PREVIEW_CLASS)), None), 6)
        if preview is None:
            log.warning('点开聊天记录：图片没点开')
            return missing()
        left = missing()
        for i in range(max(1, count)):
            for _ in range(16):              # 每张最多等 8 秒下载
                now = missing()
                if not now or now < left:
                    left = now
                    break
                s.sleep(0.5)
            if not left or i == count - 1:
                break
            b = s.next_button(preview)
            if b is None:
                break
            q = s.rect(b)
            bx, by = (q[0] + q[2]) // 2, (q[1] + q[3]) // 2
            if not s.owns(bx, by):
                break
            s.click(bx, by)
            s.sleep(0.5)
        return missing()
    finally:
        for w in s.tops(PREVIEW_CLASS) if record is not None else []:
            s.close(w)
        if record is not None:
            s.sleep(0.3)
            s.close(record)


def _click_first_image(s, record):
    s.front(record)
    lst = s.record_list(record)
    if lst is None:
        return False
    box = s.rect(lst)
    cx, cy = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
    last = None
    for _ in range(40):
        rows = s.rows(lst)
        for cls, _name, r in rows:
            seen = _clip(r, box)
            if cls == IMAGE_CLASS and seen:
                # 行的最上面是名字和时间，图片在下面：露出来的那段靠下一点的地方
                y = max(seen[0], r[1] + int(45 * s.scale)) + 12
                x = r[0] + int(100 * s.scale)
                if y < seen[1] and s.owns(x, y):
                    s.click(x, y)
                    return True
        if rows == last or not s.owns(cx, cy):
            return False
        last = rows
        s.wheel(cx, cy, -2)
        s.sleep(0.4)
    return False