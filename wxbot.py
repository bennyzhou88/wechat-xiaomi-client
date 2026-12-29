# -*- coding: utf-8 -*-
"""
wxbot —— 兼容层
让 WeChatBot 项目无需 wxautox4_wechatbot 即可运行。

用法：把 bot.py 顶部的导入
    from wxautox4_wechatbot import WeChat
改成
    from wxbot import WeChat

底层由 wechatauto 驱动：数据库监听接收 + 坐标/OCR 界面发送，
适配当前微信 4.x 自绘渲染（wxautox 旧版依赖的 x11 window 结构已不存在）。

差异说明：
  * 消息接收走本地数据库轮询（每秒一次），延迟约 1~2 秒。
  * 发送走坐标/OCR（打开会话 -> 输入 -> 回车），比旧版稍慢；
    默认用本项目的 balanced 拟人节奏档（见下方 WECHAT_RHYTHM）。
  * 语音转文字、合并转发解析在兼容层不支持，会安全降级
    （返回空值/记录日志），不影响其它功能；语音取不到时用
    WxMessage.voice_note() 说明原因（没在微信里播放过 vs 库/索引问题）。
  * 拍一拍/撤回/语音通话已接上 wechatauto（UIA 热激活 + OCR），
    分别对应 WxMessage.tickle() / select_option('撤回') / WeChat.VoiceCall()。
  * 群消息发送者身份来自 wechatauto 1.2.4.1：WxMessage.sender_wxid 是真 wxid，
    WxMessage.sender 是备注/昵称，群里的图片/文件/语音同样能认出人。
  * 新增纯读库能力（都不驱动界面）：WeChat.GetGroupMembers() 群成员、
    GetRecalled() 撤回记录（配 StartRecallGuard()）、
    GetMoments() / GetNewMoments() / GetMomentInteractions() 朋友圈。
"""

import contextlib
import difflib
import ctypes
import glob
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time

# 拟人节奏（防风控）。wechatauto 的每次点击/按键/发送都走 wechatauto.rhythm：
# 鼠标弧线轨迹、控件内随机落点、等待加随机、两次发送最小间隔、2 分钟内发送次数上限。
# 档位：fast（最快，光标近乎瞬移）< balanced（默认）< natural < calm（最保守）；off = 关掉。
# 在 config.py 里设 WECHAT_RHYTHM；同名环境变量 WECHATAUTO_RHYTHM 优先。
import wxutil   # noqa: F401  要在 wechatauto 前面（缺 mfc140u.dll 的电脑，见 wxutil.without_mfc）
from wechatauto import rhythm as _rhythm

# 本项目自己加的一档：鼠标走 8~16 步的平滑弧线（fast 只有 3~6 步，接近瞬移），
# 连发间隔 1.2~3 秒，2 分钟内超过 15 次才冷却 10~25 秒（一次转发 9 张图 + 文字不会触发）。
# 实测每条消息只比 fast 多约 0.4 秒；客户应答本来就随机等 10~25 秒，感觉不到。
try:
    _rhythm.PROFILES.setdefault("balanced", _rhythm.Profile(
        "balanced", nap=(1.0, 1.25), gap=(1.2, 3.0), burst=15, window=120.0,
        cooloff=(10.0, 25.0), steps=(8, 16), type_gap=(0.05, 0.12), key_hold=(0.05, 0.10)))
    DEFAULT_RHYTHM = "balanced"
except TypeError:            # 旧版 wechatauto 的档位字段不一样：退回原来的 fast，不影响启动
    DEFAULT_RHYTHM = "fast"


def configured_rhythm():
    """config.py 里的 WECHAT_RHYTHM；没写或写错用 balanced。"""
    try:
        import config as _cfg
        name = str(getattr(_cfg, "WECHAT_RHYTHM", "") or "").strip().lower()
    except Exception:
        name = ""
    return name if name in _rhythm.PROFILES else DEFAULT_RHYTHM


os.environ.setdefault("WECHATAUTO_RHYTHM", configured_rhythm())

from wechatauto.wx import WeChat as _BaseWeChat
from wechatauto.wx import Chat as _BaseChat
from wechatauto import MediaDownloader
from wechatauto.moment import MomentDB
from wechatauto.param import WxParam, WxResponse
from wechatauto import wxlog

import wxport
from wxutil import (is_wechat_asset_url, collapse_repeated_sentences, dedupe_repeated_parts,   # noqa: F401
                    acquire_instance_lock, release_instance_lock)
import dbfast
from drivers.base import install_wechatauto_lock, ui_operation


WxParam.ENABLE_FILE_LOGGER = False
WxParam.FORCE_MESSAGE_XBIAS = True


def _install_db_replace_retry():
    """wechatauto 刷新解密副本时用 os.replace 覆盖旧副本；别的线程正开着旧副本时 Windows 会报
    [WinError 5] 拒绝访问（测试机日志「读取聊天记录失败 … message_0.db.xxx.tmp -> message_0.db」）。
    这里包一层：撞上就清掉这次的中间文件、稍等重试一次；还不行就先用上一份副本（可能少最近几秒的消息），
    下次读库会再刷新。"""
    try:
        from wechatauto import db as _wdb
        cls = _wdb.WeChatDB
        orig = cls._open_unlocked
    except Exception:
        return
    if getattr(orig, "_wb_retry", False):
        return

    def _cleanup(dst):
        for p in glob.glob(dst + ".%d.%x.tmp*" % (os.getpid(), threading.get_ident())):
            try:
                os.remove(p)
            except OSError:
                pass

    def _open_unlocked(self, rel):
        dst = os.path.join(self.workdir, rel.replace(os.sep, "__"))
        try:
            return orig(self, rel)
        except PermissionError:
            _cleanup(dst)
            time.sleep(0.5)
        try:
            return orig(self, rel)
        except PermissionError as e:
            _cleanup(dst)
            if not os.path.exists(dst):
                raise
            log.debug("解密副本被占用，先用上一份副本（%s）：%s", rel, e)
            dbfast.note_stale()
            conn = sqlite3.connect("file:%s?mode=ro" % dst, uri=True)
            conn.row_factory = sqlite3.Row
            tf = getattr(_wdb, "_sqlite_text_factory", None)
            if tf is not None:
                conn.text_factory = tf
            return conn

    _open_unlocked._wb_retry = True
    cls._open_unlocked = _open_unlocked


_install_db_replace_retry()
dbfast.install()            # 库没变就不查，变了只更新变的页


def _install_single_paste():
    """发图片/表情包时，wechatauto 粘贴后读输入框确认「附件草稿」，没认出来就再按一次 Ctrl+V，
    但不先清空——GIF 表情常常认得慢，第二次粘贴时第一张其实已经在框里了，回车就连发两张一样的
    （2026-12-06 实机：陪聊连发两个相同表情包）。这里改成每次粘贴前先清空输入框，
    三次都没认出来就清空后放弃（不留草稿，免得跟着下一句话一起发出去）。"""
    try:
        from wechatauto import guia as _g
        cls = next(c for c in vars(_g).values()
                   if isinstance(c, type) and hasattr(c, "_paste_attachment_and_send_uia"))
    except Exception:
        return
    if getattr(cls._paste_attachment_and_send_uia, "_wb_single", False):
        return

    def _paste(self, edit, path):
        if not self.copy_files_to_clipboard([path]):
            return False
        time.sleep(0.3)
        try:
            edit.SetFocus()
            for attempt in range(3):
                edit.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
                edit.SendKeys("{Ctrl}v", waitTime=0.1)
                if self._uia_has_draft(edit, wait=4.0 + attempt * 2):
                    break
                log.debug("附件草稿第 %d 次没认出来，清空后重贴", attempt + 1)
            else:
                edit.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
                log.warning("粘贴附件 3 次都没认出草稿，已清空输入框、不发送：%s", path)
                return False
        except Exception as exc:
            log.debug("UIA 粘贴投递失败：%s", exc)
            return False
        _rhythm.gate("send-file")
        try:
            edit.SendKeys("{Enter}", waitTime=0.1)       # 按下去之前 _Guard 会再看一眼开着的是谁
        except _Stop as e:
            if e.chat:                                    # 开着的是别人：图还在他的框里，清掉
                with _GUARD.pause():
                    edit.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
            raise
        _rhythm.nap(1.5)
        return True

    _paste._wb_single = True
    cls._paste_attachment_and_send_uia = _paste


_install_single_paste()


def same_chat(a, b):
    """两个聊天名是不是同一个：只比字和数字（表情、空格、标点界面上常显示不全），不认「包含」。"""
    x, y = (re.sub(r"\W", "", str(s or "")).lower() for s in (a, b))
    return x == y if x or y else str(a or "").strip() == str(b or "").strip()


def _other_chat(gui):
    """界面上开着的不是要发的人：返回现在开着谁；对得上、读不到都返回空。"""
    want, now = getattr(gui, "_want", None), _open_now(gui)
    return now if want and now and not same_chat(want, now) else ""


def _open_now(gui):
    """界面上现在开着谁的聊天；读不到返回 None。"""
    try:
        uia = gui._get_uia()
        return (uia.current_chat() or None) if uia is not None else None
    except Exception:
        return None


def _install_right_chat():
    """发错聊天（2026-12-11 实机：发给群的话进了当前开着的文件传输助手）。wechatauto 记着「上次打开的是谁」
    （_current_chat），目标和它一样就不看界面、直接往框里贴；可它用另一条路切换聊天时不改这个记录，
    于是「@群 A → 发给 B → 再发群 A」的第三条进了 B。这里：
    * 按回车前再看一眼现在开着的是不是要发的人（gui._want），不是就清空、不发；
    * 认聊天要名字一样，不认「包含」；面板里有东西不算打开了；切不过去就不贴附件。"""
    try:
        from wechatauto import guia as _g
        cls = _g.WeChatGUI
    except Exception:
        return
    if getattr(cls.click_send, "_wb_right", False):
        return
    old_send, old_paste = cls.click_send, cls._paste_attachment_and_send
    old_is, old_sure = cls._chat_is_open, cls._chat_open_confirmed

    def wrong(gui):
        want, now = getattr(gui, "_want", None), _open_now(gui)
        if not want or not now or same_chat(want, now):
            return False
        log.error("要发给「%s」，界面上开着的却是「%s」，没有发", want, now)
        return True

    def click_send(self, *a, **kw):
        if wrong(self):
            self._send_attempted, self._pending_text = False, None
            self._current_chat = None
            _clear_box(self)
            return False
        return old_send(self, *a, **kw)

    def paste(self, *a, **kw):
        return False if wrong(self) else old_paste(self, *a, **kw)

    def is_open(self, name):
        now = _open_now(self)
        return same_chat(now, name) if now else old_is(self, name)

    def confirmed(self, name):
        ok = old_sure(self, name)
        now = _open_now(self) if ok else None
        return ok and (not now or same_chat(now, name))

    def settle(self, who):
        for _ in range(2):                  # 以前试 5 遍：找不到时要折腾好几分钟
            opened = self.open_chat(who)
            time.sleep(1.2)
            if opened and self.get_input_box():
                return True
        return False

    click_send._wb_right = True
    cls.click_send, cls._paste_attachment_and_send = click_send, paste
    cls._chat_is_open, cls._chat_open_confirmed, cls._open_chat_and_settle = is_open, confirmed, settle


def _clear_box(gui):
    """把输入框里我们打的字清掉，别留成草稿。"""
    from wechatauto import guia as _g
    try:
        box = gui.get_input_box()
        if box and gui.focus_input(box):
            gui._input.key(_g.VK_A, ctrl=True)
            gui._input.key(_g.VK_DELETE)
    except Exception as e:
        log.warning("清空输入框失败: %s", e)


_install_right_chat()


def _install_tidy_send():
    """界面控件那条路（平常都走它）：贴好字、按回车前停下来的话，把我们贴的字从框里收走。
    2026-12-28 实机：人在贴字和回车之间点开了别的聊天，本来发给同事的话进了客户的框；以前这条路回车前不核对。"""
    try:
        from wechatauto import uia_driver as _u
        cls = _u.WeChatUIA
    except Exception:
        return
    if getattr(cls.send_text, "_wb_tidy", False):
        return
    old, front = cls.send_text, cls._force_foreground

    def send_text(self, text):
        try:
            return old(self, text)
        except _Stop as e:
            self._send_attempted = False
            _take_back(self, text, e.chat)
            raise

    def force(hwnd):
        _GUARD.before()                       # 人在用电脑：别把微信抢到最前面
        return front(hwnd)

    send_text._wb_tidy = True
    cls.send_text, cls._force_foreground = send_text, staticmethod(force)


def _take_back(uia, text, chat=""):
    """现在开着的聊天，框里要是我们刚贴的那段字就清掉（人自己打的不动）。不用按键，不抢鼠标。"""
    norm = getattr(uia, "_compare_norm", None) or (lambda a: re.sub(r"\s", "", a))
    same = lambda a: norm(str(a or ""))       # noqa: E731
    try:
        box = uia._chat_input()
        got = same(uia._read_edit_value(box)) if box is not None else ""
        if not got or got != same(text):
            return
        uia._set_text(box, "")
        if same(uia._read_edit_value(box)) == got:
            if chat:                           # 写不进去，又是别人的框：只好按键清
                with _GUARD.pause():
                    box.SendKeys("{Ctrl}a{Delete}", waitTime=0.05)
            else:
                log.warning("停下来了，但贴进去的字没收走，下次发之前会先清空")
    except Exception as e:
        log.warning("收回贴进去的字失败：%s", e)


_ROW = "session_item_"           # 会话列表每一行的 AutomationId = 这个 + 聊天名
_NOT_CHAT = ("公众号", "服务号", "订阅号", "聊天记录", "收藏", "功能", "小程序", "最近使用过的小程序", "视频号", "朋友圈", "搜索网络结果")
_LIST_PAGES = 6                  # 看得见的没有：往下翻几屏再去搜


def _list_row(uia, U, name):
    """会话列表里这个聊天的那一行 → (行控件, 这一屏有哪些聊天)。一样名字的不止一个、被挡住一半的不算找到。"""
    box = U._find_by(uia._win, lambda c: U._aid_hit(c.AutomationId, U.SESSION_LIST_AIDS), max_depth=30)
    if box is None:
        return None, None, []
    rows = [(c, c.AutomationId[len(_ROW):]) for c in box.GetChildren() if (c.AutomationId or "").startswith(_ROW)]
    hit = [c for c, n in rows if n == name] or [c for c, n in rows if same_chat(n, name)]
    if len(hit) == 1:
        a, r = box.BoundingRectangle, hit[0].BoundingRectangle
        if r.top >= a.top - 4 and r.bottom <= a.bottom + 4:
            return hit[0], box, [n for _c, n in rows]
    return None, box, [n for _c, n in rows]


def _open_from_list(uia, U, name, sleep=time.sleep):
    """直接点左边会话列表里的那一行：不用搜，也不靠截图认字。打开的真是它才返回 True。"""
    def click(row):
        if not uia._click_ctrl(row):
            return False
        for _ in range(8):
            sleep(0.25)
            if same_chat(uia.current_chat(), name):
                return True
        return False

    row, box, seen = _list_row(uia, U, name)
    if row is not None:
        return click(row)
    if box is None:
        return False
    r = box.BoundingRectangle
    x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
    for step in [120 * 40] + [-120 * 4] * _LIST_PAGES:          # 先回到最上面，再一屏一屏往下
        uia._wheel_at(x, y, step)
        sleep(0.5)
        before = seen
        row, box, seen = _list_row(uia, U, name)
        if row is not None:
            return click(row)
        if box is None or (step < 0 and seen == before):         # 到底了
            return False
    return False


def _blind(uia, U):
    """微信主窗口还在，里面的控件整片没了：会话列表、左边那排图标都读不到（2026-12-23 实机：点开原图以后就这样，
    窗口看着是好的，收起再放回来、重开被控端都没用，只有重开微信）。"""
    return uia._win.ClassName in U.MAIN_CLASSES and U._find_by(
        uia._win, lambda c: U._aid_hit(c.AutomationId, U.SESSION_LIST_AIDS) or (c.ClassName or "") == U.MAIN_TAB_BAR_CLS, max_depth=30) is None


def _install_open_chat():
    """打开聊天（2026-12-22 实机：发给一个群找了七分钟，还点进了名字相近的服务号）。wechatauto 一上来就搜索，
    而新版微信的搜索入口不是按钮，它认不出，只好截图认字：那条路专门跳过群，又只比名字前两个字。这里：
    * 先在会话列表里按名字找，看不见就往下翻几屏；
    * 列表里没有才搜索，结果要名字一样，公众号、服务号、聊天记录这些不算；
    * 截图认字的那条也要整个名字像才点，群也认。"""
    try:
        from wechatauto import guia as _g
        from wechatauto import uia_driver as U
        cls, gui = U.WeChatUIA, _g.WeChatGUI
        old_open, old_collect, old_button = cls.open_chat, cls._collect_results, cls._search_button
    except Exception as e:
        log.warning("按名字找聊天没装上，照旧用搜索：%s", e)
        return
    if getattr(old_open, "_wb_list", False):
        return

    def open_chat(self, keyword, index=None, section=None, retries=2):
        try:
            if index is None and section is None and self.ensure_window() and self._win.ClassName in U.MAIN_CLASSES:
                if _blind(self, U):
                    return False
                if _open_from_list(self, U, keyword):
                    return True
                log.info("会话列表里没找到「%s」，改用搜索", keyword)
        except Exception as e:
            log.debug("在会话列表里找聊天时出错：%s", e)
        return old_open(self, keyword, index=index, section=section, retries=retries)

    def collect(self, keyword, settle=1.5):
        end = time.time() + 3
        while True:
            got = [r for r in old_collect(self, keyword, settle)
                   if r.get("section") not in _NOT_CHAT and same_chat(re.sub(r"[（(]\d+[）)]$", "", r["name"]), keyword)]
            if got or time.time() >= end:
                break
            time.sleep(0.3)
        for i, r in enumerate(got):
            r["index"] = i
        return got

    def button(win):
        return old_button(win) or U._find_by(
            win, lambda c: c.ControlTypeName == "GroupControl" and (c.Name or "").strip() == U.SEARCH_EDIT_NAME and not cls._in_chat_scope(c))

    def search(self, name):
        """截图认字的搜索（控件树那条搜不到时才走到）：挑整个名字最像的那一行。"""
        uia = self._get_uia()
        at = uia.search_box_rect() if uia is not None else None
        if not at:                           # 别按比例猜：新版微信那个位置是「小微」AI 的图标，点开就把聊天列表挡住了
            return False
        for _ in range(2):
            self.wx_click(*_g.rhythm.point(at))
            time.sleep(0.4)
            self._input.key(_g.VK_A, ctrl=True)
            self._input.key(_g.VK_DELETE)
            if self.set_clipboard(name) is False:
                return False
            self._input.key(_g.VK_V, ctrl=True)
            time.sleep(1.2)
            if self._typed_into_chat_input(name):
                return False
            hit = best_row(self.ocr_zoomed((_g.SIDEBAR_LEFT, int(self.render_h * 0.08), self.sidebar_right, self.render_h), scale=2), name)
            if hit:
                x, y, w, h = hit
                self.wx_click(*_g.rhythm.point((self.origin_x + x, self.origin_y + y, self.origin_x + x + w, self.origin_y + y + h)))
                time.sleep(0.8)
                return True
        return False

    old_gui_open = gui.open_chat

    def gui_open(self, name, *a, **kw):
        uia = self._get_uia()
        try:
            gone = uia is not None and uia.ensure_window() and _blind(uia, U)
        except Exception as e:
            log.debug("看微信的控件在不在时出错：%s", e)
            gone = False
        if gone:                             # 截图认字也没法核对开着的是谁：不试了，以前每条要折腾两分多钟
            log.error("打不开「%s」：微信界面的控件没了，现在发不了消息，在那台电脑上把微信退出重开就好", name)
            return False
        return old_gui_open(self, name, *a, **kw)

    open_chat._wb_list = True
    gui.open_chat = gui_open
    cls.open_chat, cls._collect_results, cls._search_button = open_chat, collect, staticmethod(button)
    gui._search_chat = search


def best_row(rows, name):
    """认出来的几行字 [(字, x, y, 宽, 高)] 里哪一行是这个聊天；公众号、服务号、聊天记录那几段不看，不够像返回 None。"""
    want, skip, best = re.sub(r"\W", "", name).lower(), False, (0.0, None)
    for t, x, y, w, h in sorted(rows, key=lambda r: (r[2], r[1])):
        raw = (t or "").strip()
        got = re.sub(r"\W", "", raw).lower()
        if raw in ("联系人", "群聊", "最常使用", "最近使用", "企业微信联系人", "企业微信"):
            skip = False
        elif raw in _NOT_CHAT or raw.startswith(("搜索", "搜一搜")):
            skip = True
        elif got and not skip and "包含" not in raw:
            cut = raw.endswith(("…", "...")) and len(got) >= max(3, len(want) // 2) and want.startswith(got)      # 名字太长，界面上截断了
            like = 1.0 if cut or got == want else difflib.SequenceMatcher(None, got, want).ratio()
            if like > best[0]:
                best = (like, (x, y, w, h))
    return best[1] if best[0] >= 0.85 else None


_install_open_chat()


def _install_all_screens_grab():
    """wechatauto 截屏用 ImageGrab.grab(bbox)，默认只截主屏：微信窗口在副屏时截到的是全黑
    （2026-12-07 测试机两个屏幕，表情被认成「黑屏」）。给了区域就改成从所有屏幕里截。"""
    try:
        from PIL import ImageGrab
    except ImportError:
        return
    old = ImageGrab.grab
    if getattr(old, "_all_screens", False):
        return

    def grab(bbox=None, include_layered_windows=False, all_screens=False, *args, **kw):
        return old(bbox, include_layered_windows, all_screens or bbox is not None, *args, **kw)

    grab._all_screens = True
    ImageGrab.grab = grab


_install_all_screens_grab()

# wechatauto 的 @uilock 换成跨程序的命名互斥量：两套微信小秘（各管一个号）不会同时抢鼠标/剪贴板
install_wechatauto_lock()

log = logging.getLogger("wxbot")

_IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
_URL_RE = re.compile(r"https?://[^\s\"'<>\[\]]+")

def _first_http_url(text):
    """从 XML 里取第一个**像网页**的 http(s) 链接，资源地址一律不要。"""
    for m in _URL_RE.finditer(text or ""):
        u = m.group(0)
        if not is_wechat_asset_url(u):
            return u
    return ""


def _tag_val(text, *names):
    """取 <name>…</name> 或 <name xxx="…" /> 里的文本；CDATA 剥掉。取不到返回 ''。"""
    for name in names:
        m = re.search(r"<%s>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</%s>" % (name, name),
                      text or "", re.S)
        if m:
            v = _strip_tags(m.group(1))
            if v:
                return v
        # 属性形式：<location label="xx" /> / <name title="xx">
        for attr in ("label", "title", "poiname", "desc", "showmsg", "content", "name"):
            m = re.search(r"<%s\b[^>]*\b%s=\"([^\"]+)\"" % (name, attr), text or "")
            if m:
                v = _strip_tags(m.group(1))
                if v:
                    return v
        m = re.search(r"<%s\b[^/>]*>(.*?)" % name, text or "", re.S)
        if m:
            v = _strip_tags(re.sub(r"<[^>]+>", "", m.group(1)))
            if v:
                return v
    return ""


def _looks_like_xml(text):
    t = (text or "").lstrip()
    return t.startswith("<?xml") or (t.startswith("<") and (">" in t[:200] or "/>" in t[:200]))


def _split_sender_prefix(text):
    """群消息正文常是「发送者:\\n真身」。前缀不一定是 wxid_ 或纯数字，也可能是别名。

    返回 (前缀或None, 剩下的部分)。只有当剩下的部分明显是 XML 卡面时才剥，
    免得把「备注: 我今天很忙」这种正常文本也剁一截。
    """
    if not text:
        return None, text
    m = re.match(r"^[^\n:]{1,40}:\n", text)
    if m and _looks_like_xml(text[m.end():].lstrip()):
        return m.group(0).rstrip(":\n"), text[m.end():]
    return None, text


_MERGE_ITEM_RE = re.compile(r"<item\b([^>]*?)(?:/>|>(.*?)</item>)", re.S)
_MERGE_ATTR_RE = re.compile(r'([\w:]+)\s*=\s*"([^"]*)"')
_MERGE_SENDER_KEYS = ("sname", "sendernickname", "sendername", "sender")
_MERGE_TEXT_KEYS = ("msg", "msgdata", "content", "title", "digest")
_MERGE_TIME_KEYS = ("asmantime", "time", "timestamp", "createtime")
_MERGE_ENTITIES = (("&quot;", '"'), ("&apos;", "'"), ("&lt;", "<"),
                   ("&gt;", ">"), ("&#x0a;", "\n"), ("&#10;", "\n"), ("&amp;", "&"))


# ---------------------------------------------------------------- 合并转发（聊天记录卡片）
# 2026-12-08 实机：现在的微信把合并转发写成 appmsg type 19 → <recorditem> 里（CDATA/转义）的
# <recordinfo><datalist><dataitem datatype="N">…；以前只认 <item>，真实记录一条都拆不出来，
# 交给专家/模型的只有「[合并转发消息]:」这几个字。
# 里面的图片：微信收到时多半只存了预览图，打开过才有大图，都在
#   msg/attach/<md5(会话)>/<YYYY-MM>/Rec/<16 位编号>/Img/<这条在 datalist 里的序号>（大图）、…_t（预览图）
# 文件夹编号怎么算的不知道，按大小 + 解密后的 md5 对 dataitem 的 fullmd5/thumbfullmd5 认（开发机真实数据核对过 17 张）。
_REC_KIND = {"2": "图片", "3": "语音", "4": "视频", "15": "视频", "6": "位置", "8": "文件", "17": "聊天记录"}


def find_video_thumb(video_dir, vid, wait=0.0):
    """msg/video 下按月分的文件夹里找 <vid>_thumb.jpg（开发机 6 万多张，只看一层，新的月份先看）。"""
    name = vid + "_thumb.jpg"
    end = time.time() + max(0.0, wait)
    while True:
        try:
            months = sorted((d for d in os.listdir(video_dir) if os.path.isdir(os.path.join(video_dir, d))), reverse=True)
        except OSError:
            months = []
        for d in months:
            p = os.path.join(video_dir, d, name)
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                return p
        if time.time() >= end:
            return None
        time.sleep(1.0)


def _balanced(text, tag, start=0, end=None):
    """text[start:end] 里第一段完整的 <tag …>…</tag>（算嵌套），返回 (开头, 结尾) 或 None。"""
    end = len(text) if end is None else end
    open_re = re.compile(r"<%s\b[^>]*?(/?)>" % tag)
    close = "</%s>" % tag
    m = open_re.search(text, start, end)
    if not m:
        return None
    if m.group(1) == "/":
        return m.start(), m.end()
    depth, pos = 1, m.end()
    while depth:
        o = open_re.search(text, pos, end)
        c = text.find(close, pos, end)
        if c < 0:
            return None
        if o and o.start() < c:
            if o.group(1) != "/":
                depth += 1
            pos = o.end()
        else:
            depth -= 1
            pos = c + len(close)
    return m.start(), pos


def _rec_unescape(s):
    import html as _html
    s = (s or "").replace("<![CDATA[", "").replace("]]>", "")
    for _ in range(2):          # 有的版本转义了两层
        if "&lt;" in s or "&#" in s or "&amp;" in s or "&quot;" in s:
            s = _html.unescape(s)
    return s


def _rec_stamp(body):
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})", _tag_val(body, "sourcetime"))
    if m:
        return "%02d-%02d %02d:%s" % (int(m.group(2)), int(m.group(3)), int(m.group(4)), m.group(5))
    ts = _tag_val(body, "srcMsgCreateTime")
    return time.strftime("%m-%d %H:%M", time.localtime(int(ts))) if ts.isdigit() else ""


def _rec_items(info, depth=0):
    """<recordinfo> 文本 → 顶层 dataitem 列表（嵌套的聊天记录放 children）。"""
    out = []
    pos, idx = 0, 0
    while True:
        span = _balanced(info, "dataitem", pos)
        if not span:
            break
        seg = info[span[0]:span[1]]
        pos = span[1]
        head = re.match(r"<dataitem\b([^>]*)>", seg)
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', head.group(1) if head else ""))
        body = seg[head.end():] if head else seg
        children = []
        flat = body
        for tag in ("recordxml", "recordinfo"):
            sub = _balanced(flat, tag)
            if sub:
                if depth < 3:
                    inner = _balanced(flat, "recordinfo", sub[0], sub[1])
                    if inner:
                        children = _rec_items(flat[inner[0]:inner[1]], depth + 1)
                flat = flat[:sub[0]] + flat[sub[1]:]
                break
        num = lambda k: int(_tag_val(flat, k)) if _tag_val(flat, k).isdigit() else None
        out.append({
            "idx": idx, "type": attrs.get("datatype", ""),
            "sender": _rec_unescape(_tag_val(flat, "sourcename")).strip(),
            "time": _rec_stamp(flat),
            "desc": _rec_unescape(_tag_val(flat, "datadesc")).strip(),
            "title": _rec_unescape(_tag_val(flat, "datatitle")).strip(),
            "link": _rec_unescape(_tag_val(flat, "link", "weburl")).strip(),
            "fullmd5": _tag_val(flat, "fullmd5").lower(), "datasize": num("datasize"),
            "thumbmd5": _tag_val(flat, "thumbfullmd5").lower(), "thumbsize": num("thumbsize"),
            "thumbsize2": num("thumbfiletypesize"),      # 微信有时存的是这个大小的预览图
            "children": children,
        })
        idx += 1
    return out


def parse_record(blob):
    """合并转发消息的 XML → (标题, 条目列表)；不是新格式返回 ('', [])。"""
    if not blob or "recorditem" not in blob and "recordinfo" not in blob and "&lt;recordinfo" not in blob:
        return "", []
    title = _rec_unescape(_tag_val(blob, "title")).strip()
    text = blob
    if "<recordinfo" not in text:
        text = _rec_unescape(text)
    else:
        text = text.replace("<![CDATA[", "").replace("]]>", "")
        if "&lt;dataitem" in text:
            text = _rec_unescape(text)
    span = _balanced(text, "recordinfo")
    if not span:
        return title, []
    return title, _rec_items(text[span[0]:span[1]])


def record_line_text(it, note=None):
    """一条 dataitem 的内容（不含时间和人）。note：给图片/文件加的说明（比如存成了哪个文件）。"""
    t = it.get("type")
    kind = _REC_KIND.get(t)
    if t == "1" or (not kind and it.get("desc") and not it.get("title")):
        text = it.get("desc") or ""
    elif t == "5" or (not kind and it.get("title")):
        text = " ".join(x for x in ("[链接]", it.get("title") or it.get("desc"), it.get("link")) if x)
    elif t == "8":
        text = "[文件 %s]" % (it.get("title") or "")
    elif t == "17":
        text = "[聊天记录 %s]" % (it.get("title") or "")
    elif t == "6":
        text = "[位置] %s" % (it.get("desc") or it.get("title") or "")
    elif kind:
        text = "[%s]" % kind
    else:
        text = it.get("desc") or it.get("title") or "[消息]"
    if note:
        text = text[:-1] + "，" + note + "]" if text.endswith("]") else text + "（" + note + "）"
    return text.strip()


def record_rows(items, notes=None, indent=""):
    """条目 → bot 用的 [[发送者, 内容, 时间], ...]（嵌套的聊天记录展开，名字前加缩进）。"""
    out = []
    for it in items:
        note = (notes or {}).get(it["idx"]) if not indent else None
        out.append([indent + (it.get("sender") or "未知"), record_line_text(it, note), it.get("time") or ""])
        if it.get("children"):
            out.extend(record_rows(it["children"], None, indent + "　"))
    return out


def _parse_merge_records(blob):
    """合并转发拆成 ``[[发送者, 内容, 时间], ...]``：先认现在的 recordinfo/dataitem 格式，
    认不出再试旧的 ``<record>`` 里的 ``<item>``（下面）。"""
    _title, items = parse_record(blob)
    if items:
        return record_rows(items)
    return _parse_merge_items(blob)


def _parse_merge_items(blob):
    """合并转发（``<record>`` 里的 ``<item>``）拆成 ``[[发送者, 内容, 时间], ...]``。

    bot 侧按三元素列表消费（``bot.py`` 的 ``msgtype == 'merge'`` 分支）。各版本属性名
    不一致，所以每个字段给一串候选键；整条解析不出来返回 ``[]``。以前 ``_merge``
    从没被赋过值，``get_messages()`` 永远返回 None —— 合并转发的内容对模型就是空的。
    """
    out = []
    for m in _MERGE_ITEM_RE.finditer(blob or ""):
        attrs = {k.lower(): v for k, v in _MERGE_ATTR_RE.findall(m.group(1) or "")}
        inner = m.group(2) or ""
        sender = next((attrs[k] for k in _MERGE_SENDER_KEYS if attrs.get(k)), "")
        text = next((attrs[k] for k in _MERGE_TEXT_KEYS if attrs.get(k)), "")
        text = text or _tag_val(inner, "title", "msg", "content", "desc")
        for a, b in _MERGE_ENTITIES:
            text = text.replace(a, b)
            sender = sender.replace(a, b)
        ts = next((attrs[k] for k in _MERGE_TIME_KEYS if attrs.get(k)), "")
        stamp = time.strftime("%m-%d %H:%M", time.localtime(int(ts))) if ts.isdigit() else ""
        text = _strip_tags(text or "").strip()
        if text:
            out.append([sender or "未知", text, stamp])
    return out


def _fold_xml_content(text, type_cn):
    """把消息正文里的整坨 XML 折成一行人类可读的话。

    兼容层的 content 会直接喂给模型、并被 bot 的链接正则扫一遍，所以这里
    返回 XML 原文等于同时污染提示词和制造「莫名识别到链接」。非 XML 原样返回。
    """
    if not text or "<" not in text:
        return text
    # 「发送者:\n<?xml…」这种形状：前缀不是 wxid_/纯数字时 _clean_content 那步剥不掉，
    # 于是 XML 整坨留在正文里（实测合并转发卡片就是这么漏网的）。
    _p, rest = _split_sender_prefix(text)
    text = rest
    if not _looks_like_xml(text):
        head = text[:300]
        if not (head.lstrip().startswith("<?xml") or "<appmsg" in head or "<emoji" in head
                or "<msg" in head):
            return text
    if type_cn == "动画表情":
        return "[动画表情]"
    if type_cn == "图片":
        return ""          # 图片正文本来就没人看，交给识图流程
    if type_cn == "视频":
        return "[视频]"
    if type_cn == "语音":
        return ""          # 语音走 voice_note() 说明可用性
    if type_cn == "位置":
        place = _tag_val(text, "location", "label", "poiname", "title")
        return ("[位置] " + place).strip()
    if type_cn == "红包":
        return "[红包] " + (_tag_val(text, "title", "showmsg") or "恭喜发财")
    if type_cn == "音视频通话":
        return "[语音/视频通话] " + _tag_val(text, "content", "title")
    if type_cn == "系统消息":
        plain = _strip_tags(text)
        return plain or "[系统消息]"
    # 文件/链接/卡片：按卡面类型分别折
    if "<refermsg" in text:
        return "[引用消息] " + (_tag_val(text, "title", "content") or "")
    if "<record" in text:
        return "[合并转发的聊天记录]"
    if "<findernamecard" in text or "<finder" in text:
        return "[视频号视频] " + _tag_val(text, "title", "desc")
    if "<wefilename" in text or "<appmsg" in text and "<cdnattachurl" in text:
        return "[文件] " + _tag_val(text, "wefilename", "title")
    title = _tag_val(text, "title")
    if title:
        # 拍一拍、公众号文章分享、小程序卡片等：只留标题，链接另由 _classify 判
        return "[卡片] " + title
    return "[卡片消息]"


# wechatauto 4.x 的消息正文列可能是 zstd 帧（首字节 28 B5 2F FD），
# get_messages 的摘要列已经解过，但 get_message_row 的原始列没有 —— 不解就
# 永远抽不到 URL，「链接/引用/合并转发」这套判据等于死代码（实测 336/336 是帧）。
def _decode_cell(value):
    if isinstance(value, (bytes, bytearray)):
        head = bytes(value[:4])
        if head == b"\x28\xb5\x2f\xfd":
            try:
                from wechatauto.db import _get_zstd_module, _zstd_decompress
                zstd = _get_zstd_module()
                if zstd is not None:
                    out = _zstd_decompress(zstd, bytes(value))
                    if out:
                        return out
            except Exception as e:  # 换版本/缺库时退回原值，别把整条消息判死
                log.debug("zstd 解压失败: %s" % e)
        return _to_text(value)
    return value


# wechatauto 语音可用性的 reason -> 说明（见 MediaDownloader.list_voice_status）
_VOICE_REASON_ZH = {
    "audio_not_downloaded": "微信没把这段音频存到本地（要在微信里播放过一次才有）",
    "audio_missing_from_media_db": "音频索引里查不到这段音频",
    "session_not_in_media_index": "这个会话不在音频索引里",
    "no_server_id": "这条语音没有服务端 ID",
    "empty_blob": "音频数据是空的",
}

# 微信数据库中文类型 -> bot 使用的英文类型
_TYPE_MAP = {
    "文本": "text",
    "图片": "image",
    "语音": "voice",
    "视频": "video",
    "动画表情": "emotion",
    "表情": "emotion",
    "位置": "location",
    "文件/链接/卡片": "file",
    "系统消息": "system",
    "引用消息": "quote",
    "撤回消息": "recall",
}


def _to_text(x):
    if x is None:
        return ""
    if isinstance(x, bytes):
        try:
            return x.decode("utf-8", "ignore")
        except Exception:
            return ""
    return str(x)


def _strip_tags(text):
    text = re.sub(r"<[^>]+>", " ", text)
    for a, b in (
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&amp;", "&"),
        ("&quot;", '"'),
        ("&apos;", "'"),
        ("&#10;", "\n"),
        ("&nbsp;", " "),
    ):
        text = text.replace(a, b)
    return re.sub(r"\s+", " ", text).strip()


def _extract_url(blob):
    m = _URL_RE.search(blob)
    return m.group(0) if m else None


def read_history_text(who, limit=30, max_chars=4000, db=None):
    """纯读库版聊天记录（不启动 GUI/UIA），配置编辑器用这个。

    和 :meth:`WeChat.GetHistoryText` 同一套格式化逻辑，只是不依赖界面，
    每次自己开一个 :class:`WeChatDB`（传 ``db`` 可复用已有实例）。

    Returns:
        (username, text)：解析不到会话是 (None, "")；读库失败时 username
        有值、text 为空串，调用方据此区分「没这个人」和「读不到」。
    """
    from wechatauto.db import WeChatDB

    if db is None:
        try:
            db = WeChatDB()
        except Exception as e:
            wxlog.warning("打开微信数据库失败: %s" % e)
            return None, ""
    text_db = db
    uname = None
    name = (who or "").strip()
    if not name:
        # 空名字绝不能往下走：search_contact("") 会命中昵称为空的
        # notifymessage 会话，读出来是「有 username 但没内容」的假成功。
        return None, ""
    if name.endswith("@chatroom") or name.startswith(("wxid_", "gh_")):
        uname = name
    elif name in ("filehelper", "文件传输助手"):
        uname = "filehelper"
    else:
        for _ in range(5):
            try:
                for hit in text_db.search_contact(name):
                    if name in (hit.get("nick_name"), hit.get("remark")):
                        uname = hit["username"]
                        break
                break
            except (sqlite3.DatabaseError, sqlite3.OperationalError) as e:
                log.warning("数据库暂不可用(解析会话): %s", e)
                time.sleep(1.5)
        if uname is None:
            # 群不在 search_contact 的覆盖范围里（实测 5/5 个群按群名读不到，
            # 按 xxx@chatroom 才读到），拿 nickname_map 反查一次。
            try:
                for u, n in (text_db.nickname_map() or {}).items():
                    if n == name:
                        uname = u
                        break
            except Exception as e:
                log.warning("按昵称反查会话失败: %s" % e)
        if uname is None:
            # 也可能直接传了个 username 进来
            uname = name
    if not uname:
        return None, ""

    def nick_of(wxid):
        try:
            return text_db.nickname_map().get(wxid, "") or ""
        except Exception:
            return ""

    try:
        rows = text_db.get_messages(uname, limit=max(1, _as_int(limit, 30)))
    except Exception as e:
        wxlog.warning("读取聊天记录失败 (%s): %s" % (who, e))
        return uname, ""
    is_group = uname.endswith("@chatroom")
    # 群里的"对方"不是一个人：正文里没有 wxid 前缀的那几条（图片/表情/语音）
    # 只能标成一个不带名字的群成员，别拿串号的名字冒充，也别写成"对方"骗模型是一对一。
    peer_nick = "群成员" if is_group else (nick_of(uname) or uname)
    return uname, format_history_rows(rows, nick_of, peer_nick=peer_nick,
                                       max_chars=_as_int(max_chars, 0),
                                       self_ids=(resolve_self_ids(text_db, uname, rows) if is_group
                                                 else private_self_ids(text_db, uname, rows)))


def _pb_fields(buf):
    """极简 protobuf 解析：返回 [(字段号, 线型, 值)]；值是 int 或 bytes。解析不了返回已解析的部分。"""
    out, i, n = [], 0, len(buf)

    def varint(j):
        shift, val = 0, 0
        while j < n:
            b = buf[j]
            j += 1
            val |= (b & 0x7F) << shift
            if not b & 0x80:
                return val, j
            shift += 7
            if shift > 63:
                break
        raise ValueError("bad varint")

    try:
        while i < n:
            key, i = varint(i)
            field, wire = key >> 3, key & 7
            if wire == 0:
                val, i = varint(i)
            elif wire == 2:
                ln, i = varint(i)
                if i + ln > n:
                    break
                val, i = bytes(buf[i:i + ln]), i + ln
            elif wire == 1:
                val, i = bytes(buf[i:i + 8]), i + 8
            elif wire == 5:
                val, i = bytes(buf[i:i + 4]), i + 4
            else:
                break
            out.append((field, wire, val))
    except ValueError:
        pass
    return out


def voice_transcript(packed_info):
    """微信「语音自动转文字」的结果：存在消息行 packed_info_data 的第 5 号字段里
    （子消息 {1: 状态, 2: 文字}）。没转写过返回空串。"""
    if isinstance(packed_info, str):
        packed_info = packed_info.encode("latin-1", "ignore")
    if not isinstance(packed_info, (bytes, bytearray)) or not packed_info:
        return ""
    for field, wire, val in _pb_fields(bytes(packed_info)):
        if field == 5 and wire == 2:
            for f2, w2, v2 in _pb_fields(val):
                if f2 == 2 and w2 == 2:
                    try:
                        return v2.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        return ""
    return ""


_EMOJI_URL_RE = re.compile(r'(?:cdnurl|thumburl|externurl)\s*=\s*"(https?://[^"]+)"', re.I)


def _download_emoji(full_row, save_dir, local_id):
    """动画表情：消息 XML 里有表情图的 CDN 地址，下载下来当图片发。取不到返回 None。"""
    import tempfile
    import urllib.request
    blob = "\n".join(_to_text(v) for v in (full_row or {}).values() if isinstance(v, (str, bytes)))
    m = _EMOJI_URL_RE.search(blob)
    if not m:
        return None
    url = m.group(1).replace("&amp;", "&")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = r.read(10 * 1024 * 1024)
    if data[:3] == b"GIF":
        ext = "gif"
    elif data[:4] == b"\x89PNG":
        ext = "png"
    elif data[:2] == b"\xff\xd8":
        ext = "jpg"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = "webp"
    else:
        return None     # 加密的表情或不是图片，放弃（转发时会写成文字标记）
    save_dir = save_dir or tempfile.gettempdir()
    os.makedirs(save_dir, exist_ok=True)
    path = os.path.join(save_dir, "emoji_%s.%s" % (local_id, ext))
    with open(path, "wb") as f:
        f.write(data)
    return path


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


_XML_SELF_RE = re.compile(r'fromusername\s*=\s*["\']?\s*([A-Za-z0-9_\-@]+)')
_MSG_TABLE_RE = re.compile(r'^Msg_[0-9a-f]{32}$')
_SENDER_PREFIX_RE = re.compile(r"^(wxid_[^\s:\n]+|gh_[^\s:\n]+|\d{6,}):\n")

# 「把同一句话再说一遍」这种指令。风格档案是模型从聊天记录总结出来、又原样当
# system prompt 用的：记录里只要出现过连发的同一句（旧版发送重试会把一条消息
# 发两遍），总结就会写成「偶尔回同一句话刷几遍」，AI 于是真的开始复读。
_REPEAT_HINTS = ("同一句", "复读", "刷屏", "刷几遍", "说两遍", "发两遍",
                 "重复一遍", "重复这句", "再发一遍")
_CLAUSE_SEP = re.compile(r"[，,；;、]")
_SENT_END = re.compile(r"[。！？!?]")


def sanitize_history_profile(text):
    """删掉风格档案里教模型「重复/连发同一句」的子句，其余原样保留。

    只处理命中的行：按句号/分号/逗号切开，丢掉含重复暗示的子句再拼回去。
    生成端（config_editor 的 PROFILE_PROMPT_HEADER）已经加了禁令，这里是为了
    兜住用户机器上**已经生成好**的档案——重新生成之前它们还在生效。
    """
    if not isinstance(text, str) or not text:
        return text

    def _hit(seg):
        return any(h in seg for h in _REPEAT_HINTS)

    lines = []
    changed = 0
    for line in text.splitlines():
        if not _hit(line):
            lines.append(line)
            continue
        changed += 1
        sentences = []
        for sent in _SENT_END.split(line):
            kept = [c.strip() for c in _CLAUSE_SEP.split(sent)
                    if c.strip() and not _hit(c)]
            if not kept:
                continue
            merged = "，".join(kept)
            # 只剩一个列表序号（"3."）就没有保留价值
            if not re.sub(r"^\s*\d+[.、]\s*", "", merged).strip("，。 "):
                continue
            sentences.append(merged + "。")
        if sentences:
            lines.append("".join(sentences))
    if changed:
        log.info("风格档案里删掉了 %d 行「重复同一句」的指令（多半是发送重试留下的假风格）",
                 changed)
    return "\n".join(lines)


def status_votes(db, username, since=0, until=0, cap=0):
    """``{sender_id: [条数, 其中 status==2 的条数]}``。

    ``status`` 不在 ``get_messages()`` 的返回里，只能自己开分片读；读不到就回空表，
    调用方退到「只看 XML」这一条证据上。

    窗口参数是给热路径留的：历史格式化只查被格式化的那批消息的时间跨度
    （``since``/``until``），实时判定只看这个会话最近的 ``cap`` 条 ——
    一个几万条的群全表扫一遍是不能放在收消息的循环里的。
    """
    out = {}
    try:
        conns = db._msg_conns(username)
    except Exception as e:
        wxlog.warning("读 status 失败（只用 XML 证据判定「我」）: %s" % e)
        return {}
    try:
        for conn, table in conns or []:
            if not _MSG_TABLE_RE.match(str(table)):      # 表名进 SQL 前先卡死格式
                continue
            sql = 'SELECT real_sender_id, status FROM "%s"' % table
            args = []
            if since and until:
                sql += " WHERE create_time BETWEEN ? AND ?"
                args += [int(since), int(until)]
            if cap:
                sql += " ORDER BY sort_seq DESC LIMIT ?"
                args.append(int(cap))
            try:
                for sid, st in conn.execute(sql, args):
                    v = out.setdefault(str(sid), [0, 0])
                    v[0] += 1
                    if st == 2:
                        v[1] += 1
            except Exception as e:
                wxlog.warning("分片 %s 读 status 失败: %s" % (table, e))
    finally:
        # _msg_conns 的 docstring 写着「调用方负责 close 连接」——不关的话，
        # Windows 上这几个句柄会让缓存重建的 os.replace 一直失败（PermissionError 13），
        # 监听轮询和防撤回扫描从此每轮报错、也再收不到新消息。2.2.8 就是这么炸的。
        for conn, _table in conns or []:
            try:
                conn.close()
            except Exception:
                pass
    return out


def classify_senders(rows, own_wxid, votes):
    """这个会话里哪些 ``sender_id`` 是「我」，返回 ``(self_ids, 证据列表)``。

    ``real_sender_id`` 是**分片内**的短编号，同一个人换个分片就换个号：本机实测
    2025-07~2026-02 自己是 4、2026-06 之后是 2，所以 ``== 2`` 会把整段旧历史里的
    我算成对方（风格档案于是描述的是对方的口吻）。只认两条正向证据：
    ① ``status == 2``（微信给自己发的消息打的标，跨分片稳）；
    ② 表情/图片 XML 里的 ``fromusername`` == 本机 wxid。
    整场都没有正向证据才退回 ``== 2``；只要判得出「我」，剩下的 id 一律算对方
    —— 群里十几个成员编号，不该有一个靠 ``== 2`` 混进来。
    """
    win, xml = {}, {}
    for r in rows or []:
        sid = str(r.get("sender_id"))
        win[sid] = win.get(sid, 0) + 1
        m = _XML_SELF_RE.search(_to_text(r.get("content")))
        if m and own_wxid and m.group(1) == own_wxid:
            xml[sid] = xml.get(sid, 0) + 1
    self_ids, ev = set(), []

    def positive(sid):
        n, st2 = votes.get(sid, [0, 0])
        return st2 >= max(1, int(0.3 * n)) or bool(xml.get(sid))

    decided = any(positive(s) for s in set(list(win) + list(votes)))
    for sid in sorted(set(list(win) + list(votes))):
        n, st2 = votes.get(sid, [0, 0])
        x = xml.get(sid, 0)
        if st2 >= max(1, int(0.3 * n)):
            is_self, how = True, "status=2 占 %d/%d" % (st2, n)
        elif x:
            is_self, how = True, "表情 XML 里 fromusername 是本机号，%d 条" % x
        elif not decided and sid == "2":
            is_self, how = True, "整场都没有正向证据，退回 sender_id==2"
        else:
            is_self, how = False, "无正向证据（status=2 只有 %d/%d）" % (st2, n)
        if is_self:
            self_ids.add(sid)
        ev.append((sid, win.get(sid, 0), is_self, how))
    return self_ids, ev


def resolve_self_ids(db, username, rows=None, cap=0):
    """历史/实时两条路共用的入口：拿本机 wxid + status 证据，判出「我」的编号集合。"""
    try:
        own = (getattr(db, "wxid", "") or "").strip()
    except Exception:
        own = ""
    since = until = 0
    if rows:
        ts = [_as_int(r.get("create_time")) for r in rows if _as_int(r.get("create_time"))]
        if ts:
            since, until = min(ts), max(ts)
    try:
        votes = status_votes(db, username, since=since, until=until, cap=cap)
    except Exception as e:
        wxlog.warning("判定「我」的 sender_id 失败（退回 sender_id==2）: %s" % e)
        votes = {}
    ids, _ev = classify_senders(rows or [], own, votes)
    return ids


NOBODY = {"__nobody__"}   # 「谁都不是我」；传空集合会被当成「按 2 兜底」


def private_self_ids(db, username, rows=None):
    """私聊里判「我」：在 resolve_self_ids 的基础上，用最近 400 条的 status 证据兜一层。

    只看几条消息时（新客户刚说一句「你好」、应答语还没发出去），没有任何「我」的证据，
    resolve_self_ids 就会退回 ``sender_id == 2``——而新分片里客户的编号恰好可能就是 2，
    转给同事的记录于是变成「我：你好」（2026-12-02 实测）。
    所以：最近 400 条里我一条都没发过 → 谁都不是「我」；
    发过 → 用这 400 条的证据判，不再退回 2。
    """
    try:
        votes = status_votes(db, username, cap=400)
    except Exception:
        votes = None
    if votes and not any(v[1] for v in votes.values()):
        return set(NOBODY)
    if votes:
        mine = {sid for sid, (n, st2) in votes.items() if st2 >= max(1, int(0.3 * n))}
        if mine:
            return mine      # 400 条里有明确证据，以它为准（不会再退回 2）
    return resolve_self_ids(db, username, rows, cap=400)


def format_history_rows(rows, nick_of=None, self_nick="我", peer_nick="",
                        max_chars=0, self_ids=None):
    """把 ``db.get_messages()`` 的消息行转成可读文本，用于喂给模型。

    每行 ``[月-日 时:分] 名字：内容``。行序按 ``sort_seq``（同值时按 ``local_id``）
    **升序**排好 —— ``WeChatDB.get_messages()`` 返回的是「最近 N 条、新的在前」，
    直接顺着读会变成倒着说话。名字的取法：自己发的用 ``self_nick``，
    群里其它人优先用真实 wxid 换备注/昵称（wechatauto 1.2.4.1 的
    ``sender_username``），私聊用 ``peer_nick``。非文本消息只写类型
    （``[图片]`` 等），系统/撤回消息丢掉——它们对「模仿说话风格」没用，
    还会把微信自己的文案带进上下文。

    Args:
        rows: ``WeChatDB.get_messages()`` 返回的行。
        nick_of: ``wxid -> 备注/昵称`` 的函数，缺省就不换名。
        self_nick: 账号主人这一方显示成什么，默认「我」。
        peer_nick: 私聊对方的名字；群聊里用不到（按每条消息的发送者取名）。
        max_chars: >0 时从**头部**截断（保留最近的对话）。
    """
    ordered = sorted(rows or [], key=lambda r: (_as_int(r.get("sort_seq")),
                                                _as_int(r.get("local_id"))))
    self_ids = self_ids if self_ids else {"2"}
    lines = []
    for row in ordered:
        type_cn = row.get("type") or ""
        if type_cn in ("系统消息", "撤回消息"):
            continue
        content = _to_text(row.get("content")).strip()
        m = _SENDER_PREFIX_RE.match(content)
        if type_cn and type_cn != "文本":
            # 语音/图片/表情这些没有可直接模仿的文字，只留类型标记
            content = "[%s]" % type_cn
        else:
            content = (content[m.end():] if m else content).strip()
        if not content:
            continue
        sender_id = row.get("sender_id")
        if str(sender_id) in self_ids:
            who = self_nick
        elif m:
            # 群里：正文前缀里的 wxid 才是发送者。sender_username 拿的是
            # message_resource 的全局 rowid，跨分片会串号，不能用来认人。
            who = (nick_of(m.group(1)) if nick_of else "") or m.group(1)
        else:
            who = peer_nick or "对方"
        ts = _as_int(row.get("create_time"))
        stamp = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "时间未知"
        lines.append("[%s] %s：%s" % (stamp, who, content))
    text = "\n".join(lines)
    if max_chars and len(text) > max_chars:
        text = text[-max_chars:]
    return text


_transcriber = None


def set_transcriber(get):
    """业务那边告诉这里怎么把语音转成文字：get() 返回「wav 路径 → 文字」的函数，关着或没装返回 None。"""
    global _transcriber
    _transcriber = get


class WxMessage:
    """bot 兼容消息对象（对齐 wxautox4_wechatbot 的消息接口）"""

    def __init__(self, row, chat, db, media, self_wxid, self_ids=None):
        self._row = row
        self._chat = chat
        self._db = db
        self._media = media
        self._self_wxid = self_wxid or ""
        self.local_id = row.get("local_id")
        self.create_time = row.get("create_time")
        self.sort_seq = row.get("sort_seq")

        type_cn = row.get("type") or ""
        self._type_cn = type_cn
        self.type = _TYPE_MAP.get(type_cn, "text")

        sender_id = row.get("sender_id")
        self._is_group = bool(
            self._chat
            and str(getattr(self._chat, "_wxid", "")).endswith("@chatroom")
        )
        # self_ids 由调用方按 status/XML 证据判好传进来（一个会话算一次，见
        # WeChat._make_listen_cb）。real_sender_id 是分片内的短编号，写死 ==2
        # 在换过分片编号的机器上会把"我"当成"对方"，于是自己回复自己。
        is_self = str(sender_id) in (self_ids or {"2"})
        # 行里有真实微信号就以它为准：编号每个分片不一样，老聊天跨很多分片时按编号会把自己说的
        # 认成对方说的（2026-12-06 实机：「我」在最新分片里是 1，按旧分片的证据判成了 2、3）
        su = str(row.get("sender_username") or "").strip()
        peer = str(getattr(self._chat, "_wxid", "") or "")
        if su and su == self._self_wxid:
            is_self = True
        elif su and (su == peer or (self._is_group and self._self_wxid)):
            is_self = False
        self.attr = "self" if is_self else "friend"

        content = _to_text(row.get("content"))
        prefix = self._extract_prefix_sender(content)
        if prefix is None and self._is_group and self.attr != "self":
            # 自己改过的微信号（如 abc12345）不是 wxid_ 开头，上面的规则认不出，
            # 前缀「abc12345:\n」会留在正文里，挡住「@机器人」和「跟单文员：」（2026-12-04 实机）
            su = str(row.get("sender_username") or "").strip()
            if su and content.startswith(su + ":\n"):
                prefix = su
            elif not su:
                m = re.match(r"^([A-Za-z][A-Za-z0-9_-]{5,19}):\n", content)
                prefix = m.group(1) if m else None
        self.sender_wxid = self._resolve_sender_wxid(row, prefix)
        self.sender = self._resolve_sender(sender_id, prefix)
        self.content = self._clean_content(content, prefix, type_cn)

        self.quote_content = None
        self._link_url = None
        self._merge = None
        self._file_path = None
        self._file_name = None
        self._cached_full = None
        self._classify()

    # ---------------------------------------------------------------- 内部

    def _full_row(self):
        if self._cached_full is None:
            try:
                if (
                    self._chat
                    and getattr(self._chat, "_wxid", None)
                    and self.local_id is not None
                ):
                    # local_id 在不同分片里会重号：知道分片就带上，否则可能读到别的分片的同号行
                    shard = (self._row or {}).get("shard") if isinstance(self._row, dict) else None
                    if shard:
                        full = self._db.get_message_row(
                            self._chat._wxid, self.local_id, shard=shard) or {}
                    else:
                        full = self._db.get_message_row(self._chat._wxid, self.local_id) or {}
                    # 原始列可能是 zstd 帧，不解的话判据永远拿到空串
                    self._cached_full = {
                        k: _decode_cell(v) for k, v in full.items()
                    }
                else:
                    self._cached_full = {}
            except Exception:
                self._cached_full = {}
        return self._cached_full

    # ---------------------------------------------------------------- 给业务代码用（见 wxport.MESSAGE）

    @property
    def shard(self):
        """这条消息在哪个分片；local_id 在不同分片里会重号，要一起当编号用。"""
        return self._shard()

    @property
    def merge_items(self):
        """合并转发的聊天记录里的每一句；不是的话是空列表。"""
        return getattr(self, "_merge_items", None) or []

    def raw_content(self):
        """微信原样存的内容（表情、卡片的 xml）；没有返回空串。"""
        for getter in (self._full_row, lambda: self._row):
            try:
                row = getter()
            except Exception:
                row = None
            if isinstance(row, dict):
                c = row.get("content") or row.get("message_content") or ""
                if c:
                    return c
        return ""

    def msg_source(self):
        """消息附带的 source（群里 @ 了谁在这里面）；没有返回空串。"""
        src = (self._full_row() or {}).get("source") or ""
        return src.decode("utf-8", "replace") if isinstance(src, bytes) else str(src)

    def save_emoji(self, folder):
        """把这个表情的原图存进 folder；取不到返回 None。"""
        return _download_emoji(self._full_row(), folder, self.local_id)

    @staticmethod
    def _extract_prefix_sender(content):
        # 企业微信成员在群里的正文前缀是「数字@openim:\n」
        m = re.match(r"^(wxid_[^\s:\n]+|gh_[^\s:\n]+|[\w.-]+@openim|\d{6,}):\n", content)
        return m.group(1) if m else None

    def _resolve_sender_wxid(self, row, prefix):
        """真实发送者 wxid（wechatauto 1.2.4.1 起由 db 层把 real_sender_id 换好）。

        纯数字要丢掉：1.2.4 之前那套兜底会把数字 rowid 冒充成用户名。
        拿不到时退正文前缀（文本消息里才有），再拿不到就是空字符串。
        """
        if self.attr == "self":
            return self._self_wxid
        value = str(row.get("sender_username") or "").strip()
        if value and not value.isdigit():
            return value
        return prefix or ""

    _nick_refreshed = {}     # id(db) -> 上次刷新昵称表的时间

    def _nickname_of(self, wxid):
        """wxid -> 备注/昵称（进程内缓存，逐条查 contact.db 太贵）。

        缓存是启动时读的：机器人运行中新进群的人、新建的群里的人不在里面，
        查不到时重新读一次昵称表（最多 60 秒一次）。
        """
        if not wxid:
            return ""
        try:
            name = self._db.nickname_map().get(wxid, "") or ""
            if name:
                return name
            key = id(self._db)
            now = time.time()
            if now - WxMessage._nick_refreshed.get(key, 0) >= 60:
                WxMessage._nick_refreshed[key] = now
                name = self._db.nickname_map(refresh=True).get(wxid, "") or ""
            return name
        except Exception:
            return ""

    def _resolve_sender(self, sender_id, prefix):
        # 微信4.x 数据库里 real_sender_id 只是短数字ID，不能当 wxid 用。
        if self.attr == "self":
            try:
                return self._db.get_self_info().get("nick_name") or "我"
            except Exception:
                return "我"
        if self._is_group:
            # 群里先用真 wxid 换名字：图片/文件/语音这些类型正文里没有
            # "wxid_xxx:\n" 前缀，旧实现只能回落到一个无意义的数字。
            name = self._nickname_of(self.sender_wxid) or self._nickname_of(prefix)
            return name or ("群成员%s" % sender_id if str(sender_id).isdigit() else str(sender_id))
        # 私聊：对方就是聊天窗口本身
        try:
            return self._chat.who or "对方"
        except Exception:
            return "对方"

    @staticmethod
    def _clean_content(content, prefix, type_cn=""):
        if prefix:
            content = re.sub(r"^" + re.escape(prefix) + r":\n", "", content)
        content = content.replace("[文本]", "").strip()
        return _fold_xml_content(content, type_cn)

    def _classify(self):
        if self._type_cn == "文件/链接/卡片":
            full = self._full_row()
            raw = _to_text(full.get("content"))
            packed = _to_text(full.get("packed_info"))
            summary = _to_text(self._row.get("content"))
            # 摘要列(get_messages)通常是解开的 XML，原始列解压后字段更全；
            # 两边都看一眼，取信息多的那份。
            blob = "\n".join(t for t in (raw, packed, summary) if t)
            title = _tag_val(blob, "title")

            if "<refermsg" in blob:
                self.type = "quote"
                self.quote_content = (
                    _tag_val(blob, "content") or title or self.content or "[引用消息]"
                )
                return
            if "<record" in blob:
                self.type = "merge"
                self._merge_title, self._merge_items = parse_record(blob)
                self._merge = (record_rows(self._merge_items) if self._merge_items
                               else _parse_merge_items(blob))
                return

            # 链接卡片：只认卡面 <url> 里的网页地址。以前是「blob 里有 http 就算链接」，
            # 于是视频号/表情卡片的 stodownload 资源地址被当成网页链接送去抓取。
            url = _first_http_url(_tag_val(blob, "url")) or _first_http_url(_tag_val(blob, "linkurl"))
            if not url and "<findernamecard" not in blob and "<wefilename" not in blob:
                # 公众号文章一类会把链接直接写在正文里，过滤掉资源域名后仍可接受
                url = _first_http_url(_strip_tags(blob))
            if url:
                self.type = "link"
                self._link_url = url
                return

            if "<wefilename" in blob or "<md5" in blob and "<appmsg" not in blob:
                self.type = "file"
                self._file_name = _tag_val(blob, "wefilename", "title")
                return
            self.type = "file"
        elif self._type_cn == "系统消息":
            if "拍了拍" in self.content:
                self.attr = "tickle"

    # ------------------------------------------------------------- 对外接口

    def to_text(self):
        if self.type == "voice":
            return ""
        return self.content

    def get_url(self):
        return self._link_url

    def get_messages(self):
        return self._merge or []

    def merge_title(self):
        return getattr(self, "_merge_title", "") or ""

    def merge_lines(self, notes=None):
        """合并转发拆成一行一句「[时间] 名字: 内容」。notes {序号: 说明} 写在对应图片/文件后面。"""
        items = getattr(self, "_merge_items", None) or []
        rows = record_rows(items, notes) if items else (self._merge or [])
        return ["[%s] %s: %s" % (ts, who, text) if ts else "%s: %s" % (who, text)
                for who, text, ts in rows]

    def merge_media(self, save_dir, limit=9):
        """合并转发里的图片、文件存到 save_dir（只读本机，不动界面）。

        返回 {序号: (路径, 说明)}，序号对应 merge_lines 的 notes。图片有大图给大图，只有预览图给预览图
        （说明写「只有预览图」）；微信本机没有的不在结果里。最多 limit 张图片。"""
        items = getattr(self, "_merge_items", None) or []
        uname = str(getattr(self._chat, "_wxid", "") or "")
        if not items or not uname or self._media is None:
            return {}
        os.makedirs(save_dir, exist_ok=True)
        got = {}
        imgs = [it for it in items if it["type"] == "2"][:max(limit, 0)]
        if imgs:
            try:
                got.update(self._merge_images(uname, imgs, save_dir))
            except Exception as e:
                wxlog.warning("取合并转发里的图片失败：%s" % e)
        if any(it["type"] == "8" for it in items):
            try:
                shard = (self._row or {}).get("shard")
                r = self._media.download_forward_files(uname, self.local_id, save_dir, shard=shard) or {}
                by_title = {}
                for f in r.get("files") or []:
                    by_title.setdefault(f.get("title"), []).append(f.get("path"))
                for it in items:
                    if it["type"] != "8":
                        continue
                    name = (it.get("title") or "").replace("\\", "/").split("/")[-1]
                    paths = by_title.get(name) or []
                    if paths:
                        got[it["idx"]] = (paths.pop(0), "")
            except Exception as e:
                wxlog.warning("取合并转发里的文件失败：%s" % e)
        return got

    def merge_missing(self, limit=9):
        """合并转发里前 limit 张图片，本机还没有大图的有几张（只看文件大小，很快，点开图片时反复问）。"""
        items = getattr(self, "_merge_items", None) or []
        uname = str(getattr(self._chat, "_wxid", "") or "")
        imgs = [it for it in items if it["type"] == "2"][:max(limit, 0)]
        folders = self._merge_folders(uname)
        n = 0
        for it in imgs:
            if not it["datasize"]:
                continue
            ps = [os.path.join(f, "%d" % it["idx"]) for f in folders]
            if not any(os.path.isfile(p) and abs(os.path.getsize(p) - it["datasize"]) <= 64 for p in ps):
                n += 1
        return n

    def _merge_folders(self, uname):
        """这个会话、这条消息前后两个月里放合并转发图片的文件夹，最新的在前。"""
        import hashlib
        db = getattr(self._media, "db", None) or self._db
        base = os.path.join(getattr(db, "account_dir", "") or "", "msg", "attach",
                            hashlib.md5(uname.encode("utf-8")).hexdigest())
        if not os.path.isdir(base):
            return []
        t = time.localtime(self.create_time or time.time())
        months = ["%04d-%02d" % (t.tm_year, t.tm_mon),
                  "%04d-%02d" % ((t.tm_year, t.tm_mon - 1) if t.tm_mon > 1 else (t.tm_year - 1, 12))]
        folders = []
        for mth in months:
            rec = os.path.join(base, mth, "Rec")
            if os.path.isdir(rec):
                folders += [os.path.join(rec, k, "Img") for k in os.listdir(rec)]
        folders = [f for f in folders if os.path.isdir(f)]
        folders.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return folders

    def _merge_images(self, uname, imgs, save_dir):
        import hashlib
        folders = self._merge_folders(uname)
        out = {}
        for it in imgs:
            for suffix, md5, sizes, note in (
                    ("", it["fullmd5"], [it["datasize"]], ""),
                    ("_t", it["thumbmd5"], [it["thumbsize"], it.get("thumbsize2")], "只有预览图")):
                sizes = [x for x in sizes if x]
                if not sizes:
                    continue
                data = None
                for f in folders:
                    p = os.path.join(f, "%d%s" % (it["idx"], suffix))
                    try:
                        if not os.path.isfile(p):
                            continue
                        extra = [os.path.getsize(p) - x for x in sizes]
                        if min(abs(x) for x in extra) > 64:
                            continue
                        b = self._media.decrypt_image(p)
                    except Exception:
                        continue
                    # 加密后正好多 31 字节（真实数据核对过）就是它：解密时有的会裁掉末尾 24 字节页脚，
                    # md5 对不上；以前只认 md5，明明在本机的图也当没有（2026-12-08 实机）
                    if not b or (md5 and 31 not in extra and hashlib.md5(b).hexdigest() != md5):
                        continue
                    data = b
                    break
                if data is None:
                    continue
                ext = ".png" if data[:4] == b"\x89PNG" else ".gif" if data[:4] == b"GIF8" else ".jpg"
                dst = os.path.join(save_dir, "合并转发%s_%d%s%s" % (self.local_id, it["idx"] + 1,
                                                                 "_预览" if suffix else "", ext))
                with open(dst, "wb") as fh:
                    fh.write(data)
                out[it["idx"]] = (dst, note)
                break
        return out

    def voice_status(self):
        """这条语音的音频到底在不在本地（委托 wechatauto 的 voice_status）。

        取不到音频时 `download_voice()` 只返回 None，调用方分不清「微信本地
        根本没存这段音频」和「库读挂了」；这里给出 reason。非语音/查不到返回 {}。
        """
        if self.type != "voice" or not self._chat or self.local_id is None:
            return {}
        wxid = getattr(self._chat, "_wxid", None)
        if not wxid:
            return {}
        try:
            return self._media.voice_status(wxid, self.local_id) or {}
        except Exception as e:
            wxlog.debug("语音状态查询失败: %s" % e)
            return {}

    def voice_text(self):
        """微信「语音转文字」的文字（电脑微信里设置了自动转文字才有）。没有返回空串。"""
        if self.type != "voice" or not self._chat or self.local_id is None:
            return ""
        wxid = getattr(self._chat, "_wxid", None)
        if not wxid:
            return ""
        try:
            row = self._db.get_message_row(wxid, self.local_id, local_type=34,
                                           shard=self._row.get("shard") or None) or {}
        except TypeError:   # 老版本底层库没有 local_type/shard 参数
            row = self._db.get_message_row(wxid, self.local_id) or {}
        except Exception as e:
            log.debug("读语音转文字失败: %s", e)
            return ""
        return voice_transcript(row.get("packed_info") or row.get("packed_info_data"))

    def local_voice_text(self):
        """自己转文字（怎么转由 set_transcriber 定；没装、关了、取不到语音返回空串）。"""
        wxid = getattr(self._chat, "_wxid", None) if self._chat else None
        if self.type != "voice" or not wxid or self.local_id is None:
            return ""
        if getattr(self, "_local_voice", ""):
            return self._local_voice
        tmp = None
        try:
            fn = _transcriber() if _transcriber else None
            if fn is None:
                return ""
            tmp = tempfile.mkdtemp(prefix="wechatbot_voice_")
            p = wxport.Media.wrap(self._media).voice(wxid, self._shard(), self.local_id, tmp)
            self._local_voice = fn(p) if p else ""
            return self._local_voice
        except Exception as e:
            log.warning("语音转文字失败: %s", e)
            return ""
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)

    def voice_note(self):
        """语音可用性的一句话说明（供拼进模型上下文）。非语音返回空串。"""
        if self.type != "voice":
            return ""
        text = self.voice_text() or self.local_voice_text()
        if text:
            return "语音转文字：" + text
        status = self.voice_status()
        reason = status.get("reason")
        if reason == "ok":
            return "音频在本地，但本兼容层不做语音转文字"
        if reason:
            return _VOICE_REASON_ZH.get(reason, "音频不可用 (%s)" % reason)
        return "音频不可用"

    def download(self):
        if (
            self.type == "image"
            and self._chat
            and getattr(self._chat, "_wxid", None)
            and self.local_id is not None
        ):
            try:
                # 带分片：local_id 在不同分片里会重号（测试机实测「local_id=7 在 2 个分片都有」）
                p = self._media.download_image(self._chat._wxid, self.local_id,
                                               shard=self._shard())
                if p:
                    return p
            except Exception as e:
                log.warning("图片下载失败: %s", e)
            # 原图未下载到本地时，回退到缩略图 _t.dat，图片识别仍可用
            try:
                return self._download_thumbnail()
            except Exception as e:
                log.warning("缩略图下载失败: %s", e)
        return None

    def file_name(self):
        """文件消息的文件名（取不到返回空串）。"""
        name = getattr(self, "_file_name", "") or ""
        if not name and self.type == "file":
            m = re.match(r"^\[文件\]\s*(.+)$", (self.content or "").strip())
            name = m.group(1).strip() if m else ""
        return name

    def local_file_path(self):
        """收到的文件在本机的位置（微信 4.x 存在 <账号目录>/msg/file/<年-月>/ 下）。

        微信只自动下载较小的文件；没下载过的找不到，返回 None ——
        这时需要人在微信里点开一次。同名文件取最新修改的那个。
        """
        name = self.file_name()
        if not name:
            return None
        try:
            base = os.path.join(self._db.account_dir, "msg", "file")
            stem, ext = os.path.splitext(name)
            pats = [os.path.join(base, "**", glob.escape(name)),
                    os.path.join(base, "**", glob.escape(stem) + "(*)" + glob.escape(ext))]
            hits = []
            for p in pats:
                hits.extend(glob.glob(p, recursive=True))
            return max(hits, key=os.path.getmtime) if hits else None
        except Exception as e:
            log.warning("查找收到的文件失败 (%s): %s", name, e)
            return None

    def _shard(self):
        return (self._row or {}).get("shard") if isinstance(self._row, dict) else None

    def _download_thumbnail(self):
        row = self._db.get_message_row(self._chat._wxid, self.local_id, shard=self._shard())
        if not row:
            return None
        md5 = self._media._img_md5(row)
        if not md5:
            return None
        base = os.path.join(self._db.account_dir, "msg", "attach")
        hits = glob.glob(os.path.join(base, "**", md5 + "_t.dat"), recursive=True)
        if not hits:
            return None
        data = self._media.decrypt_image(hits[0])
        if not data:
            return None
        if data[:4] == b"\x89PNG":
            ext = "png"
        elif data[:3] == b"GIF":
            ext = "gif"
        else:
            ext = "jpg"
        out = os.path.join(
            self._media.save_dir, "%s_%s_thumb.%s" % (self._chat._wxid, self.local_id, ext)
        )
        os.makedirs(self._media.save_dir, exist_ok=True)
        with open(out, "wb") as f:
            f.write(data)
        return out

    def video_thumbnail(self, wait=6.0):
        """视频消息的预览图（第一帧）在本机的位置；没有返回 None（2026-12-11）。

        微信 4.x 收到视频就存 msg/video/<年-月>/<视频编号>_thumb.jpg（普通 jpg，没加密；视频本身没点开不下载），
        编号是消息行 packed_info 里那串 32 位十六进制（和 wechatauto download_video 认 mp4 的一样）。
        预览图可能比消息晚一点落盘，最多等 wait 秒。"""
        if self.type != "video" or self.local_id is None or not getattr(self._chat, "_wxid", None):
            return None
        try:
            row = self._db.get_message_row(self._chat._wxid, self.local_id, shard=self._shard())
        except Exception as e:
            log.warning("读视频消息失败: %s", e)
            return None
        pi = (row or {}).get("packed_info")
        m = re.search(rb"([0-9a-fA-F]{32})", pi) if isinstance(pi, bytes) else None
        if not m:
            return None
        return find_video_thumb(os.path.join(self._db.account_dir, "msg", "video"),
                                m.group(1).decode().lower(), wait)

    def capture(self, save_dir: str = None):
        """截取当前表情消息画面，返回图片路径；失败返回 None。

        委托 wechatauto 的 EmojiMessage.capture()：打开会话 → 滚动到底 →
        对最后一条消息区域截图并自动裁剪。非表情消息返回 None。
        """
        if self.type != "emotion":
            return None
        if wxport.blocked("ui", "capture", getattr(self._chat, "who", "")):
            return None
        try:
            from wechatauto.wx import _db_row_to_message

            # 兼容层把 "表情"/"动画表情" 都归一为 emotion，但 wechatauto
            # 的消息工厂只认 "动画表情"，这里统一后再委托。
            row = dict(self._row)
            if row.get("type") == "表情":
                row["type"] = "动画表情"
            msg = _db_row_to_message(row, self._chat, self._self_wxid)
            return _give_way("截表情", lambda: msg.capture(save_dir), optional=True, fail=None)
        except Exception as e:
            log.warning("表情截图失败: %s", e)
            return None

    def tickle(self, who: str = None) -> bool:
        """对消息所在会话的对方发起「拍一拍」。

        委托 wechatauto 的 Chat.Poke（右键对方头像 + OCR 菜单）。返回
        是否成功。不指定 who 时拍当前会话对象。
        """
        if wxport.blocked("send", "tickle", who or getattr(self._chat, "who", "")):
            return False
        try:
            chat = self._chat
            if chat is None:
                log.warning("拍一拍失败: 无会话对象")
                return False
            resp = _give_way("拍一拍", lambda: chat.Poke(who or getattr(chat, "who", None)), optional=True, fail=None)
            return bool(resp and resp.get("status") in ("成功",))
        except Exception as e:
            log.warning("拍一拍失败: %s", e)
            return False

    def select_option(self, option: str, **kwargs) -> bool:
        """对消息所在会话执行菜单操作（当前支持「撤回」）。

        委托 wechatauto 的 Chat.RecallLastMessage。返回是否成功。
        """
        if option not in ("撤回", "recall"):
            log.info("select_option(%s) 暂不支持，已忽略", option)
            return False
        if wxport.blocked("send", "select_option", getattr(self._chat, "who", ""), option):
            return False
        try:
            chat = self._chat
            if chat is None:
                log.warning("撤回失败: 无会话对象")
                return False
            with _polite("撤回"):
                resp = chat.RecallLastMessage(getattr(chat, "who", None))
            return bool(resp and resp.get("status") in ("成功",))
        except Exception as e:
            log.warning("撤回失败: %s", e)
            return False

    def __str__(self):
        return "<WxMessage %s from %s: %s>" % (self.type, self.sender, self.content[:50])


def find_listen_alias(listen, uname):
    """在 ``wx.listen`` 里找已经订阅了 ``uname`` 的键（同一会话的另一个名字）。"""
    if not uname:
        return None
    for name, entry in (listen or {}).items():
        chat = entry[0] if isinstance(entry, tuple) else entry
        if getattr(chat, "_wxid", None) == uname:
            return name
    return None


class WeChat(_BaseWeChat):
    """兼容层主类：在 wechatauto.wx.WeChat 之上补齐 bot 需要的接口。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        p = _rhythm.profile()
        log.info("拟人节奏档位：%s（鼠标 %s~%s 步，连发间隔 %s~%s 秒，2 分钟内最多 %s 条）",
                 p.name, p.steps[0], p.steps[1], p.gap[0], p.gap[1], p.burst or "不限")
        self._media = MediaDownloader(self._db)
        self.reader = wxport.Reader(self._db)      # 只读地看这个号（联系人、会话、聊天记录）
        self._recall_guard = None
        self._moment_db_cache = None

    # ------------------------------------------------------------- 消息监听

    def _make_listen_cb(self, chat, callback):
        self_wxid = ""
        try:
            self_wxid = self._db.get_self_info()["username"]
        except Exception:
            pass
        # 一个会话只判一次（订阅时），不放在每条消息的回调里。cap=400：只看这个
        # 会话最近的几百条，几万条的群不做全表扫。
        wxid = str(getattr(chat, "_wxid", "") or "")
        self_ids = resolve_self_ids(self._db, wxid, cap=400) if wxid else set()
        if wxid:
            wxlog.info("会话 %s 的「我」= sender_id %s"
                       % (wxid, "、".join(sorted(self_ids)) or "（未判出，按 2 兜底）"))

        def _wrapper(row, listener):
            try:
                msg = WxMessage(row, chat, self._db, self._media, self_wxid, self_ids)
                callback(msg, chat)
            except Exception:
                import traceback

                wxlog.debug("wxbot 监听回调错误:\n%s" % traceback.format_exc())

        return _wrapper

    def AddListenChat(self, nickname=None, callback=None, **kwargs):
        """校验昵称确实存在后再监听；找不到返回失败（falsy），供 bot 退出。

        相比基类更稳健：
          * 微信写库瞬间会抛 sqlite "database disk image is malformed"，这里做重试；
          * 预先设置水位后再注册回调，避免水位初始化失败导致旧消息洪泛。
        """
        if not nickname:
            return WxResponse.failure("昵称为空")
        if nickname in self.listen:
            return WxResponse.failure("该聊天已监听")
        uname = self._resolve_uname(nickname)
        if uname is None:
            return WxResponse.failure("找不到聊天窗口: %s" % nickname)
        # 同一个会话可能被两个名字（备注/昵称）各订阅一次：监听器按 wxid 分发，
        # 两个回调都会触发，于是每条消息各回一遍。只登记别名，不重复注册。
        alias = find_listen_alias(self.listen, uname)
        if alias is not None:
            existing_chat = self.listen[alias]
            existing_chat = existing_chat[0] if isinstance(existing_chat, tuple) else existing_chat
            wrapper = self._listen_wrappers.get(alias)
            self.listen[nickname] = (existing_chat, callback)
            if wrapper is not None:
                self._listen_wrappers[nickname] = wrapper
            wxlog.warning("会话 %s 已经以「%s」监听，新增的「%s」只登记别名，不重复订阅",
                          uname, alias, nickname)
            return existing_chat
        if not self._listener_is_listening:
            self._listener_start()  # 首次调用，listen 为空，仅启动监听线程
        chat = _BaseChat(nickname, self._gui, self._db)
        if uname != chat._wxid:
            chat._wxid = uname
        self.listen[nickname] = (chat, callback)
        self._listen_wrappers[nickname] = self._make_listen_cb(chat, callback)
        listener = self._listener
        if listener is None:
            return WxResponse.failure("监听器未启动: %s" % nickname)
        # 先设水位（带重试），再注册回调
        for attempt in range(5):
            try:
                msgs = self._db.get_messages(uname, limit=1)
                listener._watermark[uname] = msgs[0]["sort_seq"] if msgs else 0
                listener.add_listener(uname, self._listen_wrappers[nickname])
                return chat
            except (sqlite3.DatabaseError, sqlite3.OperationalError) as e:
                log.warning("数据库暂不可用(第%d次, %s): %s", attempt + 1, nickname, e)
                time.sleep(1.5)
        return WxResponse.failure("监听失败: %s" % nickname)

    def _resolve_uname(self, nickname):
        """昵称 -> username；数据库瞬时不可用时重试。找不到返回 None。"""
        if nickname in ("filehelper", "文件传输助手"):
            return "filehelper"
        for _ in range(5):
            try:
                for hit in self._db.search_contact(nickname):
                    if nickname in (hit.get("nick_name"), hit.get("remark")):
                        return hit["username"]
                return None
            except (sqlite3.DatabaseError, sqlite3.OperationalError) as e:
                log.warning("数据库暂不可用(解析昵称): %s", e)
                time.sleep(1.5)
        return None

    # --------------------------------------------------------------- 发送

    def _display_name(self, who):
        """who 可能是昵称，也可能是 username(wxid/@chatroom)，统一转成界面显示名。"""
        if not who:
            return who
        if who in ("filehelper", "文件传输助手"):
            return "文件传输助手"
        try:
            nick = self._db.get_nickname(who)
            if nick and nick != who:
                return nick
        except Exception:
            pass
        return who

    # 发送会动鼠标/键盘/剪贴板：拿全局界面锁，和企业微信驱动排队（drivers/base.py）
    def SendMsg(self, msg, who=None, **kwargs):
        """发出去了返回 True，没发返回 False；按了回车又说不清成没成抛 wxport.Uncertain（不许自动重发）。"""
        who = self._display_name(who)
        at = kwargs.pop("at", None)
        why = wxport.blocked("send", "SendMsg", who, msg)
        if why:
            log.info("没发给 %s（%s）：%s", who, why, str(msg)[:60])
            return False
        since = time.time()

        def landed():
            if self._landed(who, msg, since):
                return True
            raise wxport.Uncertain("按了发送，但没看到消息出去，请到微信里看一眼")
        return _give_way("发消息", lambda: self._send_once(msg, who, at, kwargs), after_enter=landed)

    def _send_once(self, msg, who, at, kwargs):
        with self._aim(who):
            since = time.time()
            if at:
                member = at[0] if isinstance(at, (list, tuple)) else at
                ok = self._send_at(str(member), msg, who)
            else:
                got = super().SendMsg(msg, who=who, **kwargs)
                ok = None if not got and "已尝试发送" in str((got or {}).get("message")) else bool(got)
                if ok is False:
                    log.warning("没发给 %s：%s", who, (got or {}).get("message"))
            if ok is None:
                if not self._landed(who, msg, since):
                    raise wxport.Uncertain("按了发送，但没看到消息出去，请到微信里看一眼")
                ok = True
            return ok

    @contextlib.contextmanager
    def _aim(self, who):
        """每次发送前后：忘掉 wechatauto 记的「上次打开的是谁」，逼它看界面；发送时记着要发给谁。"""
        gui = self._gui
        gui._want, gui._current_chat, gui._last_input_box = who, None, None
        _GUARD.wrong = lambda: _other_chat(gui)
        try:
            yield
        except _Stop:
            gui._pending_text, gui._last_visible_ok = None, False        # 再来一次时重新认一遍界面
            raise
        finally:
            _GUARD.wrong = None
            gui._want = gui._current_chat = gui._last_input_box = None

    def IdleSeconds(self):
        """人有多少秒没动过这台电脑的鼠标键盘（程序自己发消息时的点击不算）。"""
        return _HANDS.look()

    def ReleaseWindow(self):
        """发完了：微信不再压在最前面，刚才最小化的窗口照原来的样子放回去。返回放回了几个。"""
        gui = self._gui
        with ui_operation("放回窗口"):
            saved, gui._blocked_minimized = list(getattr(gui, "_blocked_minimized", None) or []), []
            gui._last_visible_ok = False                  # 下次发要重新把微信放到前面
            with contextlib.suppress(Exception):
                gui.restore_zorder()
            return _put_back(saved)

    def _landed(self, who, text, since, wait=4.0):
        """聊天记录里有没有刚发的这句。"""
        tail = re.sub(r"\W", "", str(text or ""))[-30:]
        end = time.time() + wait
        while True:
            try:
                for x in self.GetRecentItems(who, since - 3, 20) or []:
                    if x.get("self") and tail and tail in re.sub(r"\W", "", x.get("text") or ""):
                        return True
            except Exception as e:
                log.debug("核对发出去没有时读库失败：%s", e)
            if time.time() >= end:
                return False
            time.sleep(0.6)

    def _send_at(self, member, text, who):
        """群里真 @ 某人再发文字。

        wechatauto 自带的 at_member 选中成员后，粘贴正文前会按 Ctrl+A、Delete 清空输入框，
        把刚选好的「@某人」也删掉了，结果发出去的消息没有 @（2026-12-03 实机发现）。
        这里自己做：清空 → 打「@」→ 在弹出的成员列表里 OCR 找到这个人点一下 → 直接粘贴正文（不清空）→ 回车。
        找不到这个人、没切到这个群、没发出去时抛 RuntimeError，输入框收拾干净，调用方改成文字「@名字」再发。
        返回 True = 发了；None = 按了回车但框没清空，要到聊天记录里核对。
        """
        from wechatauto import guia as _g
        from wechatauto import rhythm as _rhythm
        gui = self._gui
        if not gui.ensure_visible():
            raise RuntimeError("微信窗口不可见（可能锁屏）")
        if who:
            if not gui.open_chat(who):
                raise RuntimeError(f"没能切到「{who}」")
            time.sleep(0.8)
        now = _open_now(gui)
        if who and now and not same_chat(now, who):
            raise RuntimeError(f"没能切到「{who}」，现在开着的是「{now}」")
        box = gui.get_input_box()
        if not box or not gui.focus_input(box):
            raise RuntimeError("找不到输入框")
        gui._input.key(_g.VK_A, ctrl=True)      # 先清掉框里残留的东西
        gui._input.key(_g.VK_DELETE)
        gui._input.type_unicode("@")
        time.sleep(0.9)
        popup = (gui.right_pane_left, max(80, box[1] - 500), gui.render_w, box[1])
        target = None
        for t, x, yy, w, h in gui.ocr(popup):
            t = (t or "").strip()
            if t and (member in t or t.startswith(member)):
                target = _rhythm.point((x, yy, x + w, yy + h))
                break
        if not target:
            gui._input.key(_g.VK_ESCAPE)          # 关掉成员列表，删掉打出来的「@」
            time.sleep(0.2)
            gui.focus_input(box)
            gui._input.key(_g.VK_A, ctrl=True)
            gui._input.key(_g.VK_DELETE)
            raise RuntimeError(f"成员列表里没找到「{member}」")
        gui.wx_click(gui.origin_x + target[0], gui.origin_y + target[1])
        time.sleep(0.6)
        if text:
            if gui.set_clipboard(text) is False:
                raise RuntimeError("剪贴板写入失败")
            gui._input.key(_g.VK_V, ctrl=True)    # 不按 Ctrl+A：保留前面的「@某人」
            time.sleep(0.6)
        gui._pending_text = None                  # 框里是「@某人 正文」，跳过逐字比对
        gui._last_input_box = box
        if gui.click_send():
            return True
        if getattr(gui, "_send_attempted", False):
            return None
        _clear_box(gui)
        raise RuntimeError("没发出去")          # 2026-12-11 实机：以前不看结果，没发也当成发了

    def SendFiles(self, filepath, who=None, **kwargs):
        who = self._display_name(who)
        why = wxport.blocked("send", "SendFiles", who, filepath)
        if why:
            log.info("没发文件给 %s（%s）：%s", who, why, filepath)
            return False
        def unsure():
            raise wxport.Uncertain("按了发送后停下来了，不确定文件发出去没有，请到微信里看一眼")
        return _give_way("发文件", lambda: self._send_file_once(filepath, who, kwargs), after_enter=unsure)

    def _send_file_once(self, filepath, who, kwargs):
        with self._aim(who):
            if isinstance(filepath, str) and filepath.lower().endswith(_IMG_EXTS):
                try:
                    return bool(self._gui.send_image(filepath, who))
                except Exception as e:
                    log.warning("send_image 失败，回退为文件发送: %s", e)
            self._gui._current_chat = None
            return bool(super().SendFiles(filepath, who=who, **kwargs))

    # ----------------------------------------------------------- 会话/窗口

    def GetListenChatType(self, nickname):
        """直接从已注册的监听对象读取聊天类型，避免全量扫描会话。

        返回 "group"/"friend"；未监听该昵称时返回 None。
        """
        if not nickname:
            return None
        entry = self.listen.get(nickname)
        if not entry:
            return None
        chat = entry[0] if isinstance(entry, tuple) else entry
        try:
            info = chat.ChatInfo()
        except Exception as e:
            log.warning("GetListenChatType(%s) 失败: %s", nickname, e)
            return None
        return info.get("chat_type")

    def GetAllSubWindow(self):
        """返回所有会话的 Chat 实例（用于 bot 判断群聊/私聊）。

        会话上限从 50 提到 500：wechatauto 自己的监听发现用的就是 500，
        50 会让「最近 50 个会话之外」的群聊判不出类型（get_chat_type_info
        的回退路径依赖这个列表）。
        """
        subs = []
        try:
            for row in self._db.get_sessions(limit=500):
                username = row.get("username")
                if not username:
                    continue
                name = username
                try:
                    nick = self._db.get_nickname(username)
                    if nick and nick != username:
                        name = nick
                except Exception:
                    pass
                chat = _BaseChat(name, self._gui, self._db)
                if username != chat._wxid:
                    chat._wxid = username
                subs.append(chat)
        except Exception as e:
            log.warning("GetAllSubWindow 失败: %s", e)
        return subs

    def _as_session_username(self, name):
        """把会话标识统一成 username。

        传进来的可能已经是 username（`xxx@chatroom` / `wxid_xxx`），这时不能
        再走一遍通讯录搜索——`_resolve_uname` 是按昵称/备注匹配的，对群 wxid
        会返回 None，于是「按 wxid 查群成员」会查不到。
        """
        if not name:
            return None
        text = str(name)
        if text.endswith("@chatroom") or text.startswith(("wxid_", "gh_")):
            return text
        if text in ("filehelper", "文件传输助手"):
            return "filehelper"
        try:
            return self._resolve_uname(text)
        except Exception:
            return None

    # --------------------------------------------------------------- 群成员

    def GetGroupMembers(self, nickname):
        """群成员列表（静态读库，不点界面）。

        每条含 username / nick_name / remark / is_owner。wechatauto 的
        GetGroupMembers 只对 `@chatroom` 生效，配合监听回调里的
        `msg.sender_wxid` 能认出「不在通讯录里的人」。非群聊/找不到返回 []。
        """
        uname = self._as_session_username(nickname or "")
        if not uname or not uname.endswith("@chatroom"):
            return []
        try:
            return self._db.get_group_members(uname) or []
        except Exception as e:
            wxlog.warning("群成员查询失败 (%s): %s" % (nickname, e))
            return []

    # ------------------------------------------------------------ 防撤回

    def GetNickname(self, user):
        """wxid/username -> 备注或昵称（拿不到就返回空串，不抛异常）。

        朋友圈动态只给发布者 wxid，要对上「用户列表」里填的名字就得用它。
        """
        if not user:
            return ""
        try:
            name = self._db.nickname_map().get(user, "")
            if name:
                return name
        except Exception:
            pass
        try:
            name = self._db.get_nickname(user)
            return "" if name == user else (name or "")
        except Exception:
            return ""

    def StartRecallGuard(self, backfill=50, scan_interval=None, scan_limit=None):
        """挂上 wechatauto 的 RecallGuard（镜像 + 媒体备份 + 撤回复原）。

        只读微信库、只写自己的镜像目录（默认 ~/Documents/wechatauto_recall），
        不驱动界面。覆盖范围是当前**已监听**的会话：传 users=None 给底层会
        监听全部会话，轮询成本随会话数线性涨。

        Args:
            backfill: 启动时把每个会话最近多少条历史消息补进镜像（0 表示不补）。
            scan_interval: 撤回轮询间隔秒数，None 用底层默认 2.0。
            scan_limit: 每会话每轮重读最近多少条，None 用底层默认 30。

        返回是否挂载成功。重复调用是幂等的。
        """
        if self._recall_guard is not None:
            return True
        if self._listener is None:
            wxlog.warning("RecallGuard 未启动：监听器尚未启动")
            return False
        users = []
        for name in list(self.listen.keys()):
            try:
                uname = self._resolve_uname(name)
            except Exception:
                uname = None
            if uname and uname not in users:
                users.append(uname)
        if not users:
            wxlog.warning("RecallGuard 未启动：监听列表为空")
            return False
        kwargs = {}
        try:
            if scan_interval:
                kwargs["scan_interval"] = max(0.5, float(scan_interval))
            if scan_limit:
                kwargs["scan_limit"] = max(1, int(scan_limit))
        except (TypeError, ValueError):
            kwargs = {}
        try:
            from wechatauto.recall import RecallGuard

            guard = RecallGuard(self._db, downloader=self._media, **kwargs)
            scan, seen, db = guard.scan_now, {}, self._db
            guard.scan_now = lambda users=None: scan(users) if users is not None else dbfast.gate(db, seen, scan)   # 库没变就不重读
            guard.watch(self._listener, users=users, backfill=int(backfill or 0))
        except Exception as e:
            wxlog.warning("RecallGuard 启动失败: %s" % e)
            return False
        self._recall_guard = guard
        log.info("防撤回已挂载，覆盖 %d 个会话", len(users))
        return True

    def StopRecallGuard(self):
        guard, self._recall_guard = self._recall_guard, None
        if guard is not None:
            try:
                guard.close()
            except Exception as e:
                wxlog.debug("RecallGuard 关闭异常: %s" % e)

    def GetRecalled(self, chat=None, limit=20):
        """撤回事件记录（新的在前）：chat/revoke_time/revoker/original_content。

        chat 传昵称或 username，留空为全部会话。original_content 是监听期间
        存进镜像的原文；监听之前就被撤回的救不回来，这一条会是空串。
        未挂 RecallGuard 时返回 []。
        """
        if self._recall_guard is None:
            return []
        uname = self._as_session_username(chat) if chat else None
        try:
            return self._recall_guard.get_recalled(uname, limit=limit) or []
        except Exception as e:
            wxlog.warning("读取撤回记录失败: %s" % e)
            return []

    # ------------------------------------------------------------- 聊天记录

    def ResolveSession(self, nickname):
        """昵称/备注/username -> 会话 username；找不到返回 None。纯读库。"""
        return self._as_session_username(nickname or "")

    def GetRecentItems(self, who, since_ts=0, limit=300, offset=0):
        """读某个私聊或群 ``since_ts``（时间戳）之后的消息，按时间先后返回结构化列表（纯读库）。

        offset：从最新的往前跳过几条再取 limit 条（分页读全部历史用）。

        每项：{'time': 时间戳, 'self': 是否账号自己发的, 'kind': text/image/video/voice/
        emotion/link/file/quote/merge/location…, 'text': 可读文字, 'url': 链接地址,
        'file_name': 文件名, 'local_id': 消息编号, 'sender': 群里说话人的名字（私聊为空）}。
        系统消息、撤回消息不返回。
        """
        import types as _types
        uname = self._as_session_username(who)
        if not uname:
            return []
        try:
            off = max(0, _as_int(offset, 0))
            if off:
                rows = self._db.get_messages(uname, limit=max(1, _as_int(limit, 300)), offset=off) or []
            else:
                rows = self._db.get_messages(uname, limit=max(1, _as_int(limit, 300))) or []
        except Exception as e:
            wxlog.warning("读取聊天记录失败 (%s): %s" % (who, e))
            return []
        # 判「我」用时间过滤之前的整段记录，见 private_self_ids；群聊用 resolve_self_ids
        is_group = uname.endswith("@chatroom")
        self_ids = (resolve_self_ids(self._db, uname, rows) if is_group
                    else private_self_ids(self._db, uname, rows))
        rows = [r for r in rows if _as_int(r.get("create_time")) > _as_int(since_ts)]
        rows.sort(key=lambda r: (_as_int(r.get("sort_seq")), _as_int(r.get("local_id"))))
        self_wxid = ""
        try:
            self_wxid = self._db.get_self_info()["username"]
        except Exception:
            pass
        chat = _types.SimpleNamespace(_wxid=uname, who=who)
        items = []
        for row in rows:
            if (row.get("type") or "") in ("系统消息", "撤回消息"):
                continue
            try:
                m = WxMessage(row, chat, self._db, self._media, self_wxid, self_ids)
            except Exception as e:
                log.debug("解析消息失败: %s", e)
                continue
            items.append(self._item_of(m, is_group))
        return items

    def MyRecallSince(self, who, since_ts=0, limit=15):
        """这个聊天最近有没有「你撤回了一条消息」（本号自己撤回的，不管撤的是谁发的）发生在 since_ts 之后。纯读库。
        微信撤回是把原来那行改成系统消息、不是新增一行，监听收不到，所以要主动查（2026-12-12 实机：撤回在日志里看不到）。"""
        uname = self._as_session_username(who)
        if not uname:
            return False
        try:
            rows = self._db.get_messages(uname, limit=max(1, _as_int(limit, 15))) or []
        except Exception as e:
            wxlog.debug("查撤回失败 (%s): %s" % (who, e))
            return False
        for row in rows:
            if (row.get("type") or "") not in ("系统消息", "撤回消息"):
                continue
            if _as_int(row.get("create_time")) <= _as_int(since_ts):
                continue
            text = _strip_tags(_to_text(_decode_cell(row.get("content")))).strip()
            if text.startswith("你撤回了一条消息"):
                return True
        return False

    @staticmethod
    def _item_of(m, is_group):
        text = (m.content or "").strip()
        if m.type == "voice":
            text = m.voice_text()     # 微信自动转的文字，没有就是空串
        return {
            "time": _as_int(m.create_time),
            "self": m.attr == "self",
            "kind": m.type,
            "text": text,
            "url": m.get_url() or "",
            "file_name": m.file_name() if m.type == "file" else "",
            "local_id": m.local_id,
            # 群聊里是谁说的（备注优先）；私聊里就是对方的名字
            "sender": m.sender if is_group else "",
            "sender_wxid": m.sender_wxid if is_group else "",
            "_msg": m,
        }

    def GetQuotedItem(self, who, item, scan=1500):
        """「引用」消息引用的那条图片/文件/视频，按 GetRecentItems 的格式返回；不是引用、引用的是文字、
        或在最近 ``scan`` 条里找不到时返回 None。按引用里记的 svrid 对消息的 server_id（纯读库）。"""
        m = item.get("_msg")
        if item.get("kind") != "quote" or m is None:
            return None
        blob = _to_text((m._full_row() or {}).get("content"))
        ref = re.search(r"<refermsg>(.*?)</refermsg>", blob or "", re.S)
        if not ref:
            return None
        svrid = _as_int(_tag_val(ref.group(1), "svrid"))
        rtype = _as_int(_tag_val(ref.group(1), "type"))
        if not svrid or rtype not in (3, 43, 49):        # 3 图片 / 43 视频 / 49 文件等
            return None
        uname = self._as_session_username(who)
        if not uname:
            return None
        want = None                                      # (local_id, shard)
        try:
            if rtype == 3:
                for r in self._db.get_image_rows(uname, limit=scan) or []:
                    if _as_int(r.get("server_id")) == svrid:
                        want = (r.get("local_id"), r.get("shard"))
                        break
        except Exception as e:
            log.debug("按 svrid 找图片失败: %s", e)
        try:
            rows = self._db.get_messages(uname, limit=scan) or []
        except Exception as e:
            wxlog.warning("读取聊天记录失败 (%s): %s" % (who, e))
            return None
        hit = None
        if want:
            hit = next((r for r in rows if (r.get("local_id"), r.get("shard")) == want), None)
        else:
            kinds = ("视频",) if rtype == 43 else ("文件/链接/卡片",)
            for r in rows:
                if r.get("type") not in kinds:
                    continue
                try:
                    full = self._db.get_message_row(uname, r.get("local_id"), shard=r.get("shard")) or {}
                except Exception:
                    continue
                if _as_int(full.get("server_id")) == svrid:
                    hit = r
                    break
        if hit is None:
            return None
        is_group = uname.endswith("@chatroom")
        self_ids = (resolve_self_ids(self._db, uname, rows) if is_group
                    else private_self_ids(self._db, uname, rows))
        self_wxid = ""
        try:
            self_wxid = self._db.get_self_info()["username"]
        except Exception:
            pass
        import types as _types
        chat = _types.SimpleNamespace(_wxid=uname, who=who)
        try:
            return self._item_of(WxMessage(hit, chat, self._db, self._media, self_wxid, self_ids), is_group)
        except Exception as e:
            log.debug("解析被引用的消息失败: %s", e)
            return None

    def DownloadItemMedia(self, who, item, save_dir=None, prefer_full=False):
        """把 GetRecentItems 的一项（图片/视频/文件/表情）取到本地，返回文件路径；取不到返回 None。

        prefer_full：图片本机有大图就先给大图（只读本地，不动界面）——给专家看的图要用它，
        否则拿到的常是缩略图，专家会自己去微信缓存目录找原图，那在专家的文件夹外面，会被拒绝。"""
        m = item.get("_msg")
        kind = item.get("kind")
        uname = self._as_session_username(who)
        lid = item.get("local_id")
        if not uname or lid is None:
            return None
        if kind == "image" and prefer_full:
            p = self._local_full_image(uname, item, save_dir)
            if p:
                return p
        try:
            if kind == "image":
                p = m.download() if m is not None else None
                return p or self._media.download_image(uname, lid, save_dir)
            if kind == "video":
                return self._media.download_video(uname, lid, save_dir)
            if kind == "file":
                return (m.local_file_path() if m is not None else None) or \
                    self._media.download_file(uname, lid, save_dir)
            if kind == "emotion" and m is not None:
                return _download_emoji(m._full_row(), save_dir, lid)
        except Exception as e:
            log.warning("取消息附件失败 (%s #%s %s): %s", who, lid, kind, e)
        return None

    def FetchImageOriginal(self, who, item, save_dir=None, chat_name=None, timeout=30.0):
        """图片要给专家看：本机只有缩略图时，驱动界面点开这张图把原图下下来（会动微信界面，
        调用方要拿着发送锁）。本机已有正常大图就直接给，不碰界面。拿不到返回 None。"""
        if item.get("kind") != "image":
            return None
        uname = self._as_session_username(who)
        lid = item.get("local_id")
        m = item.get("_msg")
        shard = (getattr(m, "_row", None) or {}).get("shard") if m is not None else None
        if not uname or lid is None:
            return None
        p = self._local_full_image(uname, item, save_dir)
        if p:
            return p
        if wxport.blocked("ui", "FetchImageOriginal", chat_name or who):
            return None
        try:
            p = _give_way("点开原图", lambda: self._open_original(
                uname, lid, save_dir, chat_name or who, shard, timeout), optional=True, fail=None)
        except Exception as e:
            log.warning("点开原图失败 (%s #%s): %s", chat_name or who, lid, e)
            p = None
        # 点开后原图可能晚几秒才落到本机：没等到就再读一次本地
        return p or self._local_full_image(uname, item, save_dir)

    def _open_original(self, uname, lid, save_dir, chat_name, shard, timeout):
        """点开这张图，大图一下载完就收工（点开后一般一两秒）。wechatauto 自己的做法有两个毛病：
        以前留在屏幕上的看图窗会挡住要点的地方、还让它认不出新点开的（12-28 供应商的价格表只拿到小图）；
        它只等「原件」那一档，点开后先下来的大图（.dat）不算，每次都等满 30 秒。
        所以先关掉留着的看图窗，每次它去看有没有窗口时顺便看大图到了没有，到了就停，最后把看图窗关上。"""
        md = self._media

        def go():
            return md.download_image_original(uname, lid, save_dir, chat_name=chat_name, shard=shard, timeout=timeout)
        windows, wait = getattr(md, "_preview_windows", None), getattr(md, "_wait_tier", None)
        row = md.db.get_message_row(uname, lid, local_type=3, shard=shard) if windows and wait else None
        md5 = md._img_md5(row) if row else None
        if not md5:
            return go()
        last = {}

        def loaded():
            files = md._image_files(uname, md5)
            for t in ("original", "mid"):
                size = (files.get(t) or (0, 0))[1]
                if size >= 1024 and last.get(t) == size:       # 两次一样大 = 下完了
                    return True
                last[t] = size
            return False

        def look(*a, **k):
            if loaded():
                raise _Loaded()
            return windows(*a, **k)

        self._close_previews(windows)
        md._preview_windows = look
        md._wait_tier = lambda *a, **k: wait(*a, **dict(k, tiers=("original", "mid")))
        t0 = time.monotonic()
        try:
            p = go()
        except _Loaded:
            p = None                       # 大图已经在本机了，调用的人接着读本机的
            log.info("点开图片，大图已经下好（%.1f 秒）", time.monotonic() - t0)
        finally:
            del md._preview_windows, md._wait_tier
        self._close_previews(windows)      # 人动了鼠标（_Stop）时走不到这里，不去关他的窗口
        return p

    def _close_previews(self, windows, wait=2.0):
        """关掉这个微信开着的看图窗。返回关了几个。"""
        try:
            u, pid = ctypes.windll.user32, int(getattr(self._gui, "pid", 0) or 0)

            def mine():
                out = []
                for h, _w in windows(recheck=False):
                    p = ctypes.c_ulong()
                    u.GetWindowThreadProcessId(ctypes.c_void_p(h), ctypes.byref(p))
                    if pid and p.value == pid and h != getattr(self._gui, "main_hwnd", None):
                        out.append(h)
                return out
            found = mine()
            for h in found:
                u.PostMessageW(ctypes.c_void_p(h), 0x0010, 0, 0)       # WM_CLOSE
            end = time.monotonic() + wait
            while found and time.monotonic() < end and mine():
                time.sleep(0.2)
            return len(found)
        except Exception as e:
            log.debug("看图窗没关掉：%s", e)
            return 0

    def OpenMergeImages(self, who, msg, limit=9):
        """合并转发里的图片本机没有大图：在微信里点开这段聊天记录、逐张点成大图让微信下载（会动界面，
        调用方要拿着发送锁）。返回还缺几张；走不通返回 None。"""
        if wxport.blocked("ui", "OpenMergeImages", who):
            return None
        left = msg.merge_missing(limit)
        title = msg.merge_title()
        if not left or not title:
            return left
        try:
            import uiautomation
            import record_opener
            from wechatauto.uia_driver import WeChatUIA
            name = self._display_name(who)
        except Exception as e:
            log.warning("点开聊天记录里的图片失败（%s）：%s", who, e)
            return None

        def go():
            with uiautomation.UIAutomationInitializerInThread():
                if not self.ChatWith(name):
                    log.warning("点开聊天记录：打不开和「%s」的聊天", name)
                    return None
                time.sleep(0.8)
                WeChatUIA().ensure_materialized()
                s = record_opener.Screen(self._gui.main_hwnd, self._gui.pid)
                n = sum(1 for it in msg._merge_items if it["type"] == "2")
                return record_opener.open_and_load(s, name, title, min(n, limit), lambda: msg.merge_missing(limit),
                                                   is_self=getattr(msg, "attr", "") == "self")
        try:
            return _give_way("点开聊天记录里的图片", go, optional=True, fail=None)
        except Exception as e:
            log.warning("点开聊天记录里的图片失败（%s）：%s", who, e)
            return None

    def _local_full_image(self, uname, item, save_dir=None):
        """本机已有的大图（压缩版或原图）存到 save_dir，没有返回 None。只读，不动界面。"""
        m = item.get("_msg")
        shard = (getattr(m, "_row", None) or {}).get("shard") if m is not None else None
        try:
            return self._media.download_image(uname, item.get("local_id"), save_dir,
                                              tier="full", shard=shard) or None
        except Exception as e:
            log.debug("读本机大图失败 (%s #%s): %s", uname, item.get("local_id"), e)
            return None

    def GetHistoryText(self, who, limit=30, max_chars=4000):
        """读某个会话最近的聊天记录并转成文本（纯读库，不驱动界面）。

        Args:
            who: 昵称、备注或 username。
            limit: 读最近多少条消息（非文本只留类型标记）。
            max_chars: 文本上限，超出从头部截断（保留最近的）。

        Returns:
            (username, text)：解析不到会话时是 (None, "")；读库失败时
            username 有值、text 为空串，调用方据此区分「没这个人」和「读不到」。
        """
        return read_history_text(who, limit=limit, max_chars=max_chars, db=self._db)

    # ------------------------------------------------------------ 朋友圈

    def _moment_db(self):
        if self._moment_db_cache is None:
            self._moment_db_cache = MomentDB(self._db)
        return self._moment_db_cache

    def GetMoments(self, who=None, limit=5):
        """读某人最近的朋友圈动态（纯读库，不驱动界面）。

        who 传昵称/username；留空读自己的。返回 feed 列表，每条含
        tid / nickname / text / create_time / images / videos / likes / comments。
        """
        try:
            username = self._as_session_username(who) if who else None
            return self._moment_db().get_moments(
                username=username or self._db.wxid, limit=limit
            ) or []
        except Exception as e:
            wxlog.warning("读取朋友圈失败 (%s): %s" % (who, e))
            return []

    def GetNewMoments(self, since_tid=None, limit=200):
        """增量拉取比 since_tid 新的动态，返回 (feeds, new_latest_tid)。

        适合自己写「有新朋友圈就处理」的轮询：无新动态时 feeds 为空、
        new_latest_tid 为 None（水位不用推进）。

        水位要用返回的 new_latest_tid（int），别用 feed['tid']：1.3.0.13 以前那里是发布者的 wxid。
        """
        try:
            return self._moment_db().get_moments_since(since_tid, limit=limit)
        except Exception as e:
            wxlog.warning("增量读取朋友圈失败: %s" % e)
            return [], None

    def _moment_tids(self):
        conn = self._moment_db()._open_sns()
        try:
            return {r[0] for r in conn.execute("SELECT tid FROM SnsTimeLine")}
        finally:
            conn.close()

    def RefreshMoments(self, pages=3, idle=0):
        """在微信里点开朋友圈、往下翻几屏，让微信把新动态下载到本机（不点开它不会下载），再切回聊天页。
        会动界面十几秒；idle：键盘鼠标要这么多秒没动过才点（有人在用就不抢）。返回 {'ok': 点开了没有, 'new': 本机多了几条, 'why': 没成的原因}。"""
        import uiautomation
        from wechatauto.moment import Moment
        from wechatauto.uia_driver import WeChatUIA
        if idle and _idle_seconds() < idle:
            return {"ok": False, "new": 0, "why": "有人正在用那台电脑，过一会儿再点"}
        why = wxport.blocked("ui", "RefreshMoments")
        if why:
            return {"ok": False, "new": 0, "why": why}
        why = ""
        before = self._moment_tids()
        with ui_operation("翻朋友圈"), uiautomation.UIAutomationInitializerInThread():
            hwnd = self._gui.main_hwnd
            try:
                m = Moment(self)
                if not self.SwitchToMoments() or not m._ensure_window_foreground():
                    why = "没点开朋友圈"
                else:
                    time.sleep(4)
                    m._scroll_to_top()
                    time.sleep(2)
                    for _ in range(max(0, min(int(pages), 20))):
                        if not m._scroll(-120, 8):
                            why = "翻不动（微信窗口被挡住了）"
                            break
                        time.sleep(2)
            except Exception as e:
                why = "点开朋友圈时出错：%s" % e
                log.warning("翻朋友圈失败：%s", e)
            finally:
                self._gui._current_chat = None         # 换过页了，下次发消息要重新认一遍聊天
                try:
                    if not WeChatUIA(hwnd=hwnd).back_to_chat_tab():
                        log.warning("翻完朋友圈没切回聊天页，下次发消息时会再试")
                except Exception as e:
                    log.warning("翻完朋友圈没切回聊天页：%s", e)
        new = len(self._moment_tids() - before)
        return {"ok": not why, "new": new, "why": why}

    def GetMomentInteractions(self, only_unread=False, limit=50):
        """他人对我朋友圈的点赞/评论通知（SnsMessage_tmp3，纯读库）。

        每条含 type(1=赞/2=评论)、from_nickname、content、create_time、unread。
        """
        try:
            return self._moment_db().get_interactions(
                limit=limit, only_unread=only_unread
            ) or []
        except Exception as e:
            wxlog.warning("读取朋友圈互动失败: %s" % e)
            return []

    # ------------------------------------------------------------ 通话/撤回

    def VoiceCall(self, user_id=None, **kwargs):
        """发起语音通话（委托 wechatauto 的 Chat.VoiceCall）。

        需 UIA 驱动可用（热激活后生效）；失败时返回 False 由调用方降级。
        """
        if wxport.blocked("send", "VoiceCall", user_id):
            return False
        try:
            with ui_operation("个微语音通话"):      # 和发消息共用界面锁，别同时点
                chat = _BaseChat(user_id, self._gui, self._db)
                resp = chat.VoiceCall(video=bool(kwargs.get("video", False)))
            return bool(resp and resp.get("status") in ("成功",))
        except Exception as e:
            wxlog.warning("VoiceCall 失败 (%s): %s", user_id, e)
            return False


def _idle_seconds():
    """键盘鼠标多少秒没动过。"""
    class Info(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    i = Info(ctypes.sizeof(Info), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(i)):
        return 1e9
    return ((ctypes.windll.kernel32.GetTickCount() - i.dwTime) & 0xFFFFFFFF) / 1000


class _Hands:
    """人最后一次动鼠标键盘是什么时候。程序自己点的也会算进系统的「最后一次输入」，要分开。"""

    def __init__(self, idle=None, clock=time.time):
        self.idle, self.clock = idle or _idle_seconds, clock
        self.person, self.ours = 0.0, 0.0            # 人最后一次动、我们最后一次操作完

    def look(self):
        now = self.clock()
        last = now - self.idle()
        if last > self.ours + 0.5:
            self.person = last
        return max(0.0, now - self.person)

    def done(self):
        self.ours = self.clock()


_HANDS = _Hands()

HANDS_IDLE = 3.0          # 人停手这么多秒才动鼠标键盘（0 = 不等）
HANDS_MAX = 60.0          # 最多等这么久，到了照做（客户还等着）


def _hands_cfg():
    """(停手几秒, 最多等几秒)。环境变量 WB_HANDS_IDLE / WB_HANDS_MAX（被控端从 config.json 来），再是 config.py 的
    WECHAT_HANDS_IDLE_SECONDS / WECHAT_HANDS_MAX_SECONDS，都没写用上面两个数。"""
    out = []
    for env, key, default in (("WB_HANDS_IDLE", "WECHAT_HANDS_IDLE_SECONDS", HANDS_IDLE),
                              ("WB_HANDS_MAX", "WECHAT_HANDS_MAX_SECONDS", HANDS_MAX)):
        v = os.environ.get(env)
        if v in (None, ""):
            try:
                import config as _cfg
                v = getattr(_cfg, key, None)
            except Exception:
                v = None
        try:
            out.append(max(0.0, float(v)) if v not in (None, "") else default)
        except (TypeError, ValueError):
            out.append(default)
    return out[0], out[1]


def _wait_hands(what="", hands=None, cfg=None, sleep=time.sleep, clock=time.monotonic):
    """人正在打字、动鼠标：等到停手 need 秒再动；最多等 most 秒。返回等了几秒。"""
    hands = hands or _HANDS
    try:
        need, most = (cfg or _hands_cfg)()
    except Exception:
        need, most = HANDS_IDLE, HANDS_MAX
    if need <= 0 or most <= 0:
        return 0.0
    t0 = clock()
    while True:
        try:
            idle = hands.look()
        except Exception:
            return clock() - t0                      # 看不出来就不等
        waited = clock() - t0
        if idle >= need:
            if waited >= 1:
                log.info("[让路] %s：等人停手等了 %.0f 秒", what, waited)
            return waited
        if waited >= most:
            log.info("[让路] %s：等了 %.0f 秒人还在用电脑，不再等", what, waited)
            return waited
        sleep(min(0.5, max(0.1, need - idle)))


@contextlib.contextmanager
def _polite(what=""):
    """只在开始前等人停手、做的时候不停下来的（撤回：做一半停下再来一次会多撤一条）。别的都用 _give_way。"""
    _wait_hands(what)
    try:
        yield
    finally:
        if not _GUARD.ready:
            _HANDS.done()


class _Stop(BaseException):
    """做到一半要停下来：人动了鼠标键盘，或者（chat）开着的是别人的聊天。不是 Exception：
    wechatauto 里到处是 except Exception，不能让它们吞掉。只在 _give_way 里面出现。"""

    def __init__(self, why, chat=""):
        super().__init__(why)
        self.chat = chat


class _Guard:
    """程序发出每一下鼠标、键盘之前都过这里（install 换掉 user32 的四个函数，wechatauto、uiautomation 都走它们）：
    * 离我们自己上一下之后，系统记的「最后一次输入」又新了、或者鼠标不在我们放的地方 = 人动了 → 抛 _Stop，这一下不发；
    * 要按回车时再看一眼开着的是不是要发的人（wrong，由 WeChat._aim 给）。
    自己按着的键没松开时不停（不然 Ctrl 会一直按着）。每一下发完记时间，_HANDS 才分得清哪些是我们点的。"""
    SLACK = 250                # 毫秒：我们自己的输入系统可能晚一点才记上
    MOVED = 4                  # 像素

    def __init__(self, tick=None, last=None, pos=None, hands=None):
        self.tick, self.last, self.pos = tick or _tick, last or _last_input_tick, pos or _cursor
        self.hands = hands
        self.ready, self.owner, self.watch = False, None, False
        self.wrong, self.entered, self.held = None, False, set()
        self.stamp, self.at = 0, None

    @contextlib.contextmanager
    def on(self, watch=True, need=0.0):
        self.owner, self.watch, self.entered = threading.get_ident(), watch, False
        self.held.clear()
        self.stamp, self.at = self.tick(), self.pos()
        try:
            if watch and need and (self.hands or _HANDS).look() < need:
                raise _Stop("等界面锁的时候人又开始用电脑了")
            yield
        finally:
            self.owner, self.watch = None, False

    @contextlib.contextmanager
    def pause(self):
        """里面几下照发，不停（清掉贴错地方的字）。"""
        was, self.watch = self.watch, False
        old, self.wrong = self.wrong, None
        try:
            yield
        finally:
            self.watch, self.wrong = was, old

    def touched(self):
        late = ((self.last() - self.stamp + 0x80000000) & 0xFFFFFFFF) - 0x80000000
        if late > self.SLACK:
            return "按了键或点了鼠标（%d 毫秒后）" % late
        now = self.pos()
        if self.at and now and max(abs(now[0] - self.at[0]), abs(now[1] - self.at[1])) > self.MOVED:
            return "移了鼠标"
        return ""

    def _look(self):
        why = self.watch and self.touched()
        if why:
            h = self.hands or _HANDS
            h.person = h.clock()
            raise _Stop("人" + why)

    def before(self, enter=False):
        if threading.get_ident() != self.owner or self.held:
            return
        self._look()
        if enter:
            chat = self.wrong() if self.wrong else ""
            if chat:
                raise _Stop("开着的是「%s」" % chat, chat=chat)
            self._look()                       # 看开着谁要一点时间，再确认一次人没动
            self.entered = True

    def after(self, down=(), up=()):
        self.held.update(down)
        self.held.difference_update(up)
        self.stamp, self.at = self.tick(), self.pos()
        (self.hands or _HANDS).done()

    def install(self, u):
        """u = ctypes.windll.user32（整个程序共用一个对象，换上去别的库也跟着用）。"""
        if self.ready:
            return
        cursor, mouse, key, send = u.SetCursorPos, u.mouse_event, u.keybd_event, u.SendInput

        def put(fn, args, events):
            """events：[(哪个键, 按下 True / 松开 False / 别的 None, 是不是回车)]。"""
            if not events or any(d is not False for _, d, _ in events):
                self.before(any(e and d for _, d, e in events))
            try:
                return fn(*args)
            finally:
                self.after([k for k, d, _ in events if d], [k for k, d, _ in events if d is False])

        def buttons(flags):
            return [(n, bool(flags & dn), False) for n, dn, up in (("左", 2, 4), ("右", 8, 16), ("中", 32, 64)) if flags & (dn | up)]

        u.SetCursorPos = lambda *a: put(cursor, a, [])
        num = lambda x: int(getattr(x, "value", x))        # noqa: E731
        u.mouse_event = lambda *a: put(mouse, a, buttons(num(a[0])))
        u.keybd_event = lambda *a: put(key, a, [(num(a[0]), not num(a[2]) & 2, num(a[0]) == 13)])

        u.SendInput = lambda *a: put(send, a, _events(*a, buttons=buttons))
        with contextlib.suppress(Exception):
            import win32api
            back = win32api.SetCursorPos

            def put_back(p):                   # 做完把鼠标放回原处：人已经在动了就别放
                if threading.get_ident() == self.owner and self.watch and self.touched():
                    return None
                r = back(p)
                self.after()
                return r
            win32api.SetCursorPos = put_back
        self.ready = True


def _events(n, ptr, size, buttons):
    """SendInput 的参数里是哪些键、鼠标键。看不懂的当成别的输入。"""
    out = []
    try:
        obj = getattr(ptr, "_obj", ptr)
        size = int(getattr(size, "value", size))
        raw = bytes(obj)
        for i in range(int(n)):
            one = raw[i * size:(i + 1) * size]
            kind = int.from_bytes(one[:4], "little")
            if kind == 0:
                out += buttons(int.from_bytes(one[20:24], "little"))
            elif kind == 1:
                vk, scan, flags = (int.from_bytes(one[a:b], "little") for a, b in ((8, 10), (10, 12), (12, 16)))
                out.append(((vk, scan), not flags & 2, vk == 13))
    except Exception:
        return []
    return out


def _tick():
    return ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF


def _last_input_tick():
    """系统记的最后一次输入是什么时候（和 _tick 同一个钟）；读不到就当没人动。"""
    class Info(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    i = Info(ctypes.sizeof(Info), 0)
    return i.dwTime if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(i)) else 0


def _cursor():
    from ctypes import wintypes
    p = wintypes.POINT()
    return (p.x, p.y) if ctypes.windll.user32.GetCursorPos(ctypes.byref(p)) else None


_GUARD = _Guard()
try:
    _GUARD.install(ctypes.windll.user32)
except Exception as _e:
    log.warning("让路没装上，只在开始前等人停手：%s", _e)

class _Loaded(BaseException):
    """要的大图已经下到本机了（BaseException：wechatauto 的 except Exception 接不住，马上停）。"""


GIVE_WAY_TIMES = 5             # 一件事最多停下来重来这么多次


def _give_way(what, do, optional=False, fail=False, after_enter=None, cfg=None, wait=None, hands=None, guard=None):
    """会动鼠标键盘的事都包在这里：等人停手 → 拿界面锁 → 做；做到一半人动了就停下，等停手了从头再来。
    等的时间加起来到上限（_hands_cfg，60 秒）：要紧的（发消息、发文件）照做，只核对开着的是不是要发的人；
    optional（点开原图、拍一拍、截表情）= 停下来就算了，返回 fail，不再来。
    已经按过发送才停下来的不重做，交给 after_enter 去核对。"""
    hands, guard = hands or _HANDS, guard or _GUARD
    try:
        need, left = (cfg or _hands_cfg)()
    except Exception:
        need, left = HANDS_IDLE, HANDS_MAX
    care = need > 0 and left > 0
    n = 0
    while True:
        force = not care
        if care:
            left -= (wait or _wait_hands)(what, hands=hands, cfg=lambda: (need * (n + 1), max(0.0, left)))
            busy = False
            with contextlib.suppress(Exception):
                busy = hands.look() < need
            if busy and optional:
                log.info("[让路] %s：人一直在用电脑，这次不做了", what)
                return fail
            force = busy or left <= 0 or n >= GIVE_WAY_TIMES
        try:
            with ui_operation(what), guard.on(watch=not force, need=need):
                return do()
        except _Stop as e:
            if guard.entered:
                if after_enter:
                    return after_enter()
                return fail
            if force or optional:
                log.warning("[让路] %s：%s，停下来了，这次没做成", what, e)
                return fail
            n += 1
            log.info("[让路] %s：%s，先停下来（第 %d 次），等停手了再从头来", what, e, n)


_install_tidy_send()


def _put_back(windows, u=None):
    """把最小化的窗口放回去：先放底下的、最后放最上面的；原来最大化的还是最大化。"""
    from ctypes import wintypes
    u, n = u or ctypes.windll.user32, 0

    class Place(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint), ("showCmd", ctypes.c_uint),
                    ("ptMin", wintypes.POINT), ("ptMax", wintypes.POINT), ("rc", wintypes.RECT)]
    for h in reversed(windows):
        try:
            if u.IsWindow(h) and u.IsIconic(h):       # 人已经自己点开的不动
                p = Place(length=ctypes.sizeof(Place))
                u.GetWindowPlacement(h, ctypes.byref(p))
                u.ShowWindow(h, 9 if p.flags & 2 else 4)           # 2 = 原来是最大化的
                n += 1
        except Exception as e:
            log.debug("窗口没放回去：%s", e)
    return n


# ---------------------------------------------------------------- 绑定指定的微信号
def create_wechat(target=""):
    """按 config.py 的 WECHAT_ACCOUNT 绑定一个微信号：窗口和数据库都只认这个号。

    电脑上开了多个微信时，旧做法（WeChat()）是窗口挑最大的、数据库挑最近有消息的，
    两边可能是不同的号。这里按「窗口 → 进程 → 进程打开的数据库 → 账号」一一对应，
    认不准就抛 RuntimeError（附上所有正在运行的号），不拿错号收发。
    """
    import wechat_accounts as WA
    from wechatauto.guia import WeChatGUI

    acc, err, accounts = WA.pick(target)       # 尽量只给要管的号建库（少扫微信内存）
    if not accounts and not str(target or "").strip():
        # 新方法一个号都没认出来（窗口标题不一样等），又没要求指定号：按原来的方式启动，不因为新代码起不来
        log.warning("没能按账号识别微信窗口，按原来的方式自动连接（电脑上只开一个微信时没问题）")
        wx = WeChat()
        wx.account = WA.Account(pid=0, hwnd=0, account=getattr(wx._db, "account", ""), db_root="",
                                wxid=wx._wxid, nickname=wx.nickname)
        return wx
    if acc is None:
        raise RuntimeError(err)
    if not WA.claim(acc):
        raise RuntimeError("%s 已经被另一套微信小秘管着。一个微信号只能由一套程序管理，"
                           "请检查两套程序 config.py 里的 WECHAT_ACCOUNT 是不是写成了同一个号。"
                           % acc.label())
    gui = WeChatGUI(hwnd=acc.hwnd)
    db = acc.extra.get("db") or WA.db_for(acc)
    if db.account != acc.account:
        raise RuntimeError("数据库账号（%s）和微信窗口账号（%s）对不上" % (db.account, acc.account))
    # 微信重启后重新找窗口：只找这个号的窗口，不会挂到另一个号上
    gui._find_main_window = lambda title=None: WA.find_window_for_account(acc.account)

    def _bound_db():
        # 发送后回读确认：直接用绑定的库（不再用 open_files 猜，那个在部分电脑上会报拒绝访问）
        if not gui.pid or WA.account_of_pid(gui.pid) not in (None, (acc.db_root, acc.account)):
            raise RuntimeError("微信窗口已经不是 %s 的了，请重启机器人" % acc.label())
        return db
    gui._get_db = _bound_db
    # 发送频率按号分开计算（两个号各自的节奏，互不占用额度）
    _rhythm.STATE_FILE = os.path.join(_rhythm.STATE_DIR, "rhythm_%s.json" % acc.account)
    wx = WeChat(gui=gui, db=db)
    wx.account = acc
    log.info("本程序管理的微信：%s（账号目录 %s，进程 %s）；电脑上共 %d 个微信在运行",
             acc.label(), acc.account, acc.pid, len(accounts))
    return wx