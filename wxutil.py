# -*- coding: utf-8 -*-
"""机器人和微信底层都用得到、自己不碰微信的小函数（2026-12-11 从 wxbot.py 挪出来：主控上没装微信库也能用）。"""
import os
import re
import sys
import types


def without_mfc():
    """wechatauto 一导入就要 win32ui，它靠微软 VC++ 运行库里的 mfc140u.dll，没装过的电脑会整个读不了微信
    （2026-12-14 用户另一台电脑上碰到）。wechatauto 只在一个没人调用的截图函数里用它，所以缺了就放个空的顶上，
    真用到时再报清楚。**要在第一次导入 wechatauto 之前跑**（wxbot、wechat_accounts 都先导入本文件）。"""
    try:
        import win32ui   # noqa: F401
        return False
    except ImportError:
        pass
    fake = types.ModuleType('win32ui')

    def missing(name):
        if name.startswith('__'):
            raise AttributeError(name)
        raise RuntimeError('这台电脑缺微软 VC++ 运行库（mfc140u.dll），装上「Microsoft Visual C++ 2015-2022 x64」再试')
    fake.__getattr__ = missing
    sys.modules['win32ui'] = fake
    return True


without_mfc()

# 微信自己的资源域名：卡片 XML 里到处是这种 stodownload / 头像 / 客服链接，
# 它们是二进制资源的下载地址，**不是**网页链接。以前正文里只要出现这种串就被
# 当成「链接」送去抓取，结果必然是「非 HTML / 提取不到文本」。实测 5307 行里
# 有 478 次命中的是 vweixinf.tc.qq.com、184 次是 wxapp.tc.qq.com。
_ASSET_HOSTS = (
    "vweixinf.tc.qq.com", "wxapp.tc.qq.com", "wxwinstore.getweapp.com",
    "wctcn.bd.qq.com", "store.icf.mmweb.qq.com", "c.weixin.com",
    "wx.qlogo.cn", "mmbiz.qpic.cn", "mmbiz.qlogo.cn",
    "support.weixin.qq.com", "help.wechat.com", "open.weixin.qq.com",
    "wx.tenpay.com", "url.tenpay.com", "tenpay.com", "wxapp.tenpay.com",
    "dldir1.qq.com", "dldir1v6.qq.com",
)


def is_wechat_asset_url(url):
    """True = 这是微信客户端的资源地址，不该当网页链接抓。"""
    if not url:
        return False
    low = str(url).strip().lower()
    if not low.startswith(("http://", "https://")):
        return False
    host = re.sub(r"^https?://", "", low).split("/")[0]
    if any(host == h or host.endswith("." + h.lstrip(".")) for h in _ASSET_HOSTS if h):
        return True
    # 剩下的按路径特征兜一层：这些都是下载端点或错误占位页
    return any(p in low for p in ("/stodownload", "encfilekey=",
                                  "checkresupdate", "/mp/waerrpage"))


_ACTION_PARTS = ("[tickle]", "[tickle_self]", "[recall]")
_SENT_KEEP = re.compile(r"(?<=[。！？!?\n])")


def collapse_repeated_sentences(text, min_len=6):
    """把一段里**相邻且完全相同**的长句压成一句；短语气词（"哈哈。"）不动。"""
    if not isinstance(text, str) or not text:
        return text
    out = []
    for sent in _SENT_KEEP.split(text):
        core = sent.strip()
        if (out and core and len(core) >= int(min_len)
                and core == out[-1].strip() and out[-1].strip()):
            continue
        out.append(sent)
    return "".join(out)


def dedupe_repeated_parts(parts, min_sentence=6):
    """发送前去掉相邻重复的文本段。

    * 相邻两段完全相同（"晚安$晚安"）只留一段；
    * 一段内部相邻两句完全相同且够长，只留一句；
    * [tickle]/[tickle_self]/[recall] 是动作，不参与合并。
    """
    out = []
    for part in parts or []:
        if not isinstance(part, str) or not part.strip():
            continue
        if part in _ACTION_PARTS:
            out.append(part)
            continue
        part = collapse_repeated_sentences(part, min_sentence)
        if out and out[-1] not in _ACTION_PARTS and out[-1] == part:
            continue
        out.append(part)
    return out


def acquire_instance_lock(path):
    """同一目录只允许一个 bot 进程（返回 ``(句柄, 状态)``）。

    状态：``locked`` 拿到锁；``busy`` 已有实例在跑；``error:<原因>`` 锁文件都打不开
    （宁可放行也不要把程序挡死）。Windows 用 ``msvcrt`` 建议锁，进程崩溃由系统释放，
    不会留下"死锁文件"；句柄必须一直存活到进程退出。
    """
    try:
        fh = open(path, "a+b")
    except OSError as e:
        return None, "error:%s" % e
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            fh.close()
        except Exception:
            pass
        return None, "busy"
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(b"pid=%d\n" % os.getpid())
        fh.flush()
    except OSError:
        pass
    return fh, "locked"


def release_instance_lock(fh):
    """释放 :func:`acquire_instance_lock` 的锁（重启 execv 前必须调用）。"""
    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fh.close()
    except Exception:
        pass


# ---------------------------------------------------------------- 找人、找群（db 是 wxport.Reader）
def display_name(member):
    """机器人看到的名字：有备注用备注，没有用昵称（和 WxMessage.sender、聊天列表一致）。"""
    return str(member.get('remark') or member.get('nick_name') or '').strip()


def is_wecom_id(username):
    return str(username or '').lower().endswith('@openim')


def search_people(db, keyword, limit=30):
    """按名字搜联系人（好友、企业微信联系人）。返回 [{name, nick, wecom}]，name 是机器人看到的名字。"""
    keyword = str(keyword or '').strip()
    if not keyword:
        return []
    out, seen = [], set()
    for c in db.search_contact(keyword) or []:
        user = str(c.get('username') or '')
        name = display_name(c)
        if not name or user.endswith('@chatroom') or name in seen:
            continue
        seen.add(name)
        out.append({'name': name, 'nick': str(c.get('nick_name') or ''), 'wecom': is_wecom_id(user)})
        if len(out) >= limit:
            break
    return out


def search_groups(db, keyword, limit=30):
    """按名字搜群（名字里含这几个字，不分大小写）。返回 [{name}]。"""
    keyword = str(keyword or '').strip().lower()
    if not keyword:
        return []
    out = []
    for g in db.get_groups() or []:
        name = str(g.get('name') or '')
        if name and keyword in name.lower():
            out.append({'name': name, 'nick': '', 'wecom': False})
            if len(out) >= limit:
                break
    return out


def prefix_group_members(db, prefixes, self_wxid=''):
    """群名以这些前缀开头的群，以及群里的成员（不含自己）。

    返回 [{group, members: [{name, nick, wecom}]}]。
    """
    prefixes = [p for p in (prefixes or []) if p]
    if not prefixes:
        return []
    out = []
    for g in db.get_groups() or []:
        gname = str(g.get('name') or '')
        if not any(gname.startswith(p) for p in prefixes):
            continue
        members = g.get('members')
        if members is None:
            members = db.get_group_members(g.get('username')) or []
        people = []
        for m in members:
            user = str(m.get('username') or '')
            name = display_name(m)
            if not name or (self_wxid and user == self_wxid):
                continue
            people.append({'name': name, 'nick': str(m.get('nick_name') or ''), 'wecom': is_wecom_id(user)})
        people.sort(key=lambda p: (not p['wecom'], p['name']))
        out.append({'group': gname, 'members': people})
    out.sort(key=lambda x: x['group'])
    return out
