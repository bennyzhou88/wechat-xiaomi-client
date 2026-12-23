# -*- coding: utf-8 -*-
"""
被控端：让主控远程查问题用的（2026-12-14）。全部只看不改：

    report   体检：版本、微信窗口、锁屏、内存硬盘、网络、正在做什么、最近慢的和没做成的
    logs     翻日志：14 天内按词找
    files    看 logs / work / update 里有什么、取一个文件回来
    screen   截微信窗口（或整个屏幕）
    stacks   每个线程停在程序的哪一行（查卡住用）

config.json（有连接码）、点开头的文件夹（插件的登录信息）、别的地方的文件一律不给。
config.json 里写 "allow_look": false，就不许看文件和屏幕。
"""
import collections
import contextlib
import ctypes
import glob
import json
import logging
import os
import platform
import re
import shutil
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOTS = ('logs', 'work', 'update')
MAX_FILE = 50 * 1024 * 1024
_HEAD = re.compile(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d')
_SECRET = re.compile(r'(\bwx[a-z]{1,3}\d-|\bsk-|\bBearer\s+)[\w\-.+/=]{12,}')
# 断线重连、刚启动时微信还没接好：会自己好，体检时不算毛病
_USUAL = re.compile('没连上主控|连接断了，重连中|正在接微信')
_PACKAGES = ('wechatauto-replica', 'websockets', 'pillow', 'openpyxl', 'python-docx', 'onnxruntime', 'psutil')


def hide(text):
    """连接码、Key 打上星号。"""
    return _SECRET.sub(lambda m: m.group(1) + '***', str(text))


# ====================================================================== 日志
class Quiet(logging.Filter):
    """每次启动每个聊天一行「谁是我」，几十行把有用的都挤没了：判得出来的不记。"""

    def filter(self, r):
        return not (r.name.startswith('wechatauto') and '的「我」= sender_id' in str(r.msg) + r.getMessage()
                    and '未判出' not in r.getMessage())


def _records(path):
    """一条日志（带着后面没有时间的几行，比如报错详情）算一条。"""
    buf = []
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            if _HEAD.match(line) and buf:
                yield ''.join(buf)
                buf = []
            buf.append(line)
    if buf:
        yield ''.join(buf)


def logs(lines=300, word='', days=1, folder=None):
    """最近几天日志的最后几条。word：要含的词，空格隔开的都要有；「报错」= 只看警告和错误。"""
    folder = folder or os.path.join(HERE, 'logs')
    days, lines = max(1, min(int(days), 14)), max(1, min(int(lines), 3000))
    old = sorted(p for p in glob.glob(os.path.join(folder, 'client.log.*')) if re.search(r'\d{4}-\d\d-\d\d$', p))
    paths = (old[-(days - 1):] if days > 1 else []) + [os.path.join(folder, 'client.log')]
    words = [w.lower() for w in str(word or '').split()]
    out = collections.deque(maxlen=lines)
    for p in paths:
        with contextlib.suppress(OSError):
            if not words:
                with open(p, encoding='utf-8', errors='replace') as f:
                    out.extend(f)
                continue
            for r in _records(p):
                low = r.lower()
                if all((re.search(r'\] (warning|error|critical) ', low) is not None) if w == '报错' else w in low for w in words):
                    out.append(r)
    return hide(''.join(out))


# ====================================================================== 文件
def _inside(here, rel):
    parts = [p for p in str(rel or '').replace('\\', '/').split('/') if p]
    if not parts or parts[0] not in ROOTS or any(p.startswith('.') or p != p.strip() or re.search(r'[:*?"<>|\x00-\x1f]', p) for p in parts):
        raise ValueError('只能看 %s 里的，点开头的不给' % '、'.join(ROOTS))
    p = os.path.realpath(os.path.join(here, *parts))
    if os.path.commonpath([p, os.path.realpath(os.path.join(here, parts[0]))]) != os.path.realpath(os.path.join(here, parts[0])):
        raise ValueError('这个不在允许看的文件夹里')
    return p


def files(rel='', here=None, limit=500):
    """[[名字, 大小（文件夹是 -1）, 改动时间]]，新的在前。"""
    here = here or HERE
    if not str(rel or '').strip('/\\ '):
        return [[r, -1, int(os.path.getmtime(os.path.join(here, r)))] for r in ROOTS if os.path.isdir(os.path.join(here, r))]
    out = []
    with os.scandir(_inside(here, rel)) as it:
        for e in it:
            if not e.name.startswith('.'):
                with contextlib.suppress(OSError):
                    st = e.stat()
                    out.append([e.name, -1 if e.is_dir() else st.st_size, int(st.st_mtime)])
    return sorted(out, key=lambda x: -x[2])[:limit]


def copy(rel, tmp, here=None):
    """要取走的文件先复制一份（日志正在写，直接传会变）。"""
    p = _inside(here or HERE, rel)
    if not os.path.isfile(p):
        raise FileNotFoundError('没有这个文件：%s' % rel)
    if os.path.getsize(p) > MAX_FILE:
        raise ValueError('文件太大（超过 50 MB）')
    os.makedirs(tmp, exist_ok=True)
    return shutil.copyfile(p, os.path.join(tmp, os.path.basename(p)))


# ====================================================================== 屏幕
def locked():
    """锁屏了没有（锁着发不了消息）。"""
    u = ctypes.WinDLL('user32', use_last_error=True)
    u.OpenInputDesktop.restype = ctypes.c_void_p
    u.CloseDesktop.argtypes = [ctypes.c_void_p]
    h = u.OpenInputDesktop(0, False, 0x0100)          # 0x0100 = DESKTOP_SWITCHDESKTOP：锁屏时打不开
    if h:
        u.CloseDesktop(h)
    return not h


def screen(what, tmp):
    """what：'all' 整个屏幕（几个显示器连在一起），别的 = 微信窗口那一块（盖在上面的弹窗也会拍到）。返回图片路径。"""
    from PIL import ImageGrab
    if locked():
        raise RuntimeError('那台电脑锁屏了，截不到')
    box = None
    if what != 'all':
        import wechat_accounts as WA
        wins = [r for _pid, (_h, r) in WA.main_windows().items()]
        if not wins:
            raise RuntimeError('没找到微信窗口（没开、没登录，或者收进托盘了）')
        box = max(wins, key=lambda r: (r[2] - r[0]) * (r[3] - r[1]))
        if box[2] <= -30000 or box[0] <= -30000:
            raise RuntimeError('微信窗口最小化了，截不到；可以看整个屏幕')
    img = ImageGrab.grab(bbox=tuple(box) if box else None, all_screens=True).convert('RGB')
    if not any(hi for _lo, hi in img.getextrema()):
        raise RuntimeError('截到的是全黑的（显示器关着，或者远程桌面断开了）')
    img.thumbnail((2400, 2400))
    os.makedirs(tmp, exist_ok=True)
    p = os.path.join(tmp, 'screen.jpg')
    img.save(p, quality=82)
    return p


# ====================================================================== 体检
def stacks():
    names = {t.ident: t.name for t in threading.enumerate()}
    out = []
    for tid, frame in sys._current_frames().items():
        if tid != threading.get_ident():
            out.append('【%s】\n%s' % (names.get(tid, tid), ''.join(traceback.format_stack(frame)[-8:])))
    return hide('\n'.join(out))


def span(sec):
    sec = int(sec)
    if sec < 60:
        return '%d 秒' % sec
    if sec < 3600:
        return '%d 分钟' % (sec // 60)
    return '%d 小时 %d 分' % (sec // 3600, sec % 3600 // 60) if sec < 86400 else '%d 天 %d 小时' % (sec // 86400, sec % 86400 // 3600)


def _settings(here):
    """config.json 里写了什么。只给认得的几项，连接码不给。"""
    with open(os.path.join(here, 'config.json'), encoding='utf-8-sig') as f:
        cfg = json.load(f)
    show = {k: cfg[k] for k in ('name', 'account', 'rhythm', 'allow_tools', 'allow_update', 'allow_look', 'codebuddy', 'workbuddy_home') if k in cfg}
    return json.dumps(show, ensure_ascii=False)


def _packages():
    from importlib import metadata
    out = []
    for n in _PACKAGES:
        try:
            out.append('%s %s' % (n, metadata.version(n)))
        except metadata.PackageNotFoundError:
            out.append('%s 没装' % n)
    return '，'.join(out)


def _wechat():
    import psutil
    import wechat_accounts as WA
    out = []
    for pid, (_h, r) in WA.main_windows().items():
        ver = ''
        with contextlib.suppress(Exception):
            import win32api
            p = psutil.Process(pid).exe()
            v = win32api.GetFileVersionInfo(p, '\\')
            ver = '%d.%d.%d.%d' % (v['FileVersionMS'] >> 16, v['FileVersionMS'] & 65535, v['FileVersionLS'] >> 16, v['FileVersionLS'] & 65535)
        out.append('版本 %s，窗口 %s' % (ver or '查不到', '最小化了' if r[0] <= -30000 else '位置 %d,%d 大小 %d×%d' % (r[0], r[1], r[2] - r[0], r[3] - r[1])))
    return '；'.join(out) or '没找到微信窗口'


def _controls():
    """程序认得出微信界面上哪些东西：聊天列表都没有 = 发不出去，多半要重开微信。只看，不点。"""
    import uiautomation
    import wechat_accounts as WA
    from wechatauto import uia_driver as U
    out = []
    with uiautomation.UIAutomationInitializerInThread():
        for _pid, (h, _r) in WA.main_windows().items():
            win = uiautomation.ControlFromHandle(h)
            has = lambda f: U._find_by(win, f, max_depth=30, deadline=time.monotonic() + 5) is not None          # noqa: E731
            got = [('聊天列表', has(lambda c: U._aid_hit(c.AutomationId, U.SESSION_LIST_AIDS))),
                   ('左边的图标', has(lambda c: (c.ClassName or '') == U.MAIN_TAB_BAR_CLS)),
                   ('输入框', has(lambda c: U._aid_hit(c.AutomationId, U.CHAT_INPUT_AIDS)))]
            out.append('%s（%s，里面一层 %d 个）' % ('，'.join(n + (' 有' if ok else ' 没有') for n, ok in got), win.ClassName, len(win.GetChildren())))
    return '；'.join(out) or '没找到微信窗口'


def _front():
    import psutil
    u = ctypes.windll.user32
    h = u.GetForegroundWindow()
    buf, pid = ctypes.create_unicode_buffer(200), ctypes.c_ulong()
    u.GetWindowTextW(h, buf, 200)
    u.GetWindowThreadProcessId(h, ctypes.byref(pid))
    name = ''
    with contextlib.suppress(Exception):
        name = psutil.Process(pid.value).name()
    return '%s（%s）' % (buf.value or '没有标题', name or '?')


def _children():
    import psutil
    rows = []
    for p in psutil.Process().children(recursive=True):
        with contextlib.suppress(psutil.Error):
            rows.append('%s %d MB，开了 %s' % (p.name(), p.memory_info().rss >> 20, span(time.time() - p.create_time())))
    return '；'.join(rows[:20]) or '没有'


def _missed():
    import album
    return album.missed()


def _hungry():
    """最占内存的几个程序（同名的加在一起）。"""
    import psutil
    got = {}
    for p in psutil.process_iter(['name', 'memory_info']):
        with contextlib.suppress(psutil.Error, AttributeError):
            n = p.info['name'] or '?'
            a = got.setdefault(n, [0, 0])
            a[0] += p.info['memory_info'].rss
            a[1] += 1
    rows = sorted(got.items(), key=lambda x: -x[1][0])[:8]
    return '；'.join('%s %.1f GB%s' % (n, b / 2 ** 30, '（%d 个）' % k if k > 1 else '') for n, (b, k) in rows) or '查不到'


def _codebuddy(exe):
    """命令行 CodeBuddy 的版本：看它旁边安装包里写的，不用启动它。"""
    if not exe:
        return '没装'
    d = os.path.dirname(exe)
    for p in (os.path.join(d, 'node_modules', '@tencent-ai', 'codebuddy-code', 'package.json'),
              os.path.join(os.path.dirname(d), 'lib', 'node_modules', '@tencent-ai', 'codebuddy-code', 'package.json')):
        with contextlib.suppress(OSError, ValueError):
            with open(p, encoding='utf-8') as f:
                return '%s（%s）' % (json.load(f).get('version') or '?', exe)
    return '版本查不到（%s）' % exe


def _workbuddy():
    import win32api
    for base in (os.environ.get('ProgramFiles', ''), os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs')):
        # 新版装在 versions/<版本>/ 里，外面那个启动程序的版本号不跟着变（2026-12-14 实机）
        with contextlib.suppress(OSError):
            got = [n for n in os.listdir(os.path.join(base, 'WorkBuddy', 'versions')) if re.fullmatch(r'\d+(\.\d+)+', n)]
            if got:
                return max(got, key=lambda n: [int(x) for x in n.split('.')])
        p = os.path.join(base, 'WorkBuddy', 'WorkBuddy.exe')
        if os.path.isfile(p):
            v = win32api.GetFileVersionInfo(p, '\\')
            return '%d.%d.%d' % (v['FileVersionMS'] >> 16, v['FileVersionMS'] & 65535, v['FileVersionLS'] >> 16)
    return '没找到'


def _startup():
    d = os.path.join(os.environ.get('APPDATA', ''), r'Microsoft\Windows\Start Menu\Programs\Startup')
    return '、'.join(n for n in os.listdir(d) if n.lower() != 'desktop.ini') or '空的'


def report(agent, here=None):
    """{'at', 'rows': [[哪一类, 名字, 内容]], 'bad': [要注意的]}。哪一样查不到就写查不到，不影响别的。"""
    import psutil
    here = here or HERE
    rows, bad = [], []

    def put(kind, name, fn):
        try:
            rows.append([kind, name, hide(fn())])
        except Exception as e:
            rows.append([kind, name, '查不到：%s' % str(e)[:120]])
    st = agent.status()
    put('被控端', '版本', lambda: '%s，已经开了 %s' % (st['ver'], span(time.time() - st['started'])))
    put('被控端', '设置', lambda: _settings(here))
    put('被控端', '更新', lambda: '%s %s' % ((st['update'] or {}).get('state') or '没更新过', (st['update'] or {}).get('why') or (st['update'] or {}).get('text') or ''))
    put('被控端', '正在做', lambda: '；'.join('%s 做了 %s' % (n, span(time.time() - t)) for n, t in list(agent.doing.values())) or '闲着')
    put('被控端', '最近慢的、没做成的', lambda: '\n'.join(list(agent.notable)[-15:]) or '没有')
    put('被控端', '主控', lambda: agent.hub or '没连上')
    put('被控端', '这台的网页', lambda: 'http://127.0.0.1:%s/' % agent.web.port if agent.web and agent.web._server else '没开')
    put('微信', '接上了吗', lambda: ('好，监听 %d 个聊天' % st['listen']) if st['ready'] else st['why'])
    put('微信', '最近收发', lambda: '收到 %s，发出 %s' % tuple(span(time.time() - t) + '前' if t else '这次启动后还没有' for t in (st['last_in'], st['last_out'])))
    put('微信', '窗口', _wechat)
    put('微信', '界面控件', _controls)
    put('电脑', '系统', lambda: '%s，Python %s，开机 %s' % (platform.platform(), platform.python_version(), span(time.time() - psutil.boot_time())))
    put('电脑', '锁屏', lambda: '锁着' if locked() else '没锁')
    put('电脑', '最前面的窗口', _front)
    mem, disk = psutil.virtual_memory(), shutil.disk_usage(here)
    put('电脑', '占用', lambda: 'CPU %d%%，内存 %d%%（还剩 %.1f GB），硬盘还剩 %.0f GB' % (psutil.cpu_percent(0.5), mem.percent, mem.available / 2 ** 30, disk.free / 2 ** 30))
    put('电脑', '最占内存的', lambda: '共 %.0f GB；%s' % (mem.total / 2 ** 30, _hungry()))
    put('电脑', '没存成的照片', _missed)
    put('电脑', '开机自动运行', _startup)
    put('电脑', '依赖', _packages)
    if agent.experts:
        put('专家', 'CodeBuddy', lambda: _codebuddy(agent.experts.exe()))
        put('专家', 'WorkBuddy', _workbuddy)
        put('专家', '开着的程序', _children)
    with contextlib.suppress(Exception):
        if locked():
            bad.append('电脑锁屏了，发不了消息')
    if not st['ready']:
        bad.append('微信没接上：' + st['why'])
    if any(n == '界面控件' and 'mmui' in v and '聊天列表 没有' in v and '图标 没有' in v for _k, n, v in rows):       # 微信刚重开、还没动过它时是 Qt 的空壳，一用就好
        bad.append('微信界面的控件没了，发不了消息：在那台电脑上把微信退出重开')
    if mem.percent >= 92:
        bad.append('内存快用完了（%d%%）' % mem.percent)
    if disk.free < 5 * 2 ** 30:
        bad.append('硬盘只剩 %.1f GB' % (disk.free / 2 ** 30))
    with contextlib.suppress(Exception):
        wrong = logs(200, '报错', 1, os.path.join(here, 'logs'))
        wrong = [x for x in wrong.splitlines() if _HEAD.match(x) and not _USUAL.search(x)]
        if wrong:
            bad.append('今天日志里有 %d 条警告或报错，最近一条：%s' % (len(wrong), wrong[-1][:200]))
    return {'at': time.time(), 'rows': rows, 'bad': bad}
