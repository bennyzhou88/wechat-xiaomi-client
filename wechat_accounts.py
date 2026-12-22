# -*- coding: utf-8 -*-
"""电脑上开了几个个人微信时，认清「哪个窗口是哪个号」，并让这套程序只管配置里写的那一个。

怎么认：每个微信主窗口属于一个 Weixin.exe 进程；这个进程打开着自己账号的数据库文件
（…\\<账号目录>\\db_storage\\*.db）。所以「窗口 → 进程 → 打开的数据库 → 账号」是确定的，
不靠窗口标题（两个都叫「微信」），也不靠「哪个号最近有消息」去猜。

config.py 的 WECHAT_ACCOUNT 填这套程序要管的号：微信昵称、wxid、或账号目录名都行。
  * 只开一个微信时可以不填；
  * 开了多个微信却没填、填的号没在运行、填的名字对上了多个号 —— 一律拒绝启动并列出所有号，
    宁可不启动，也不拿错号收发消息。
"""
import ctypes
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from wxutil import (display_name, is_wecom_id, search_people, search_groups,   # noqa: F401
                    prefix_group_members)

log = logging.getLogger('wechatbot.accounts')

MAIN_TITLES = ('微信', 'Weixin', 'WeChat')
MIN_SIDE = 300


@dataclass
class Account:
    pid: int
    hwnd: int
    account: str                  # 账号目录名（如 wxid_abc123_1a2b）
    db_root: str                  # 账号目录的上一级（xwechat_files）
    rect: Tuple[int, int, int, int] = (0, 0, 0, 0)
    wxid: str = ''
    nickname: str = ''
    remark: str = ''
    extra: Dict = field(default_factory=dict)

    def label(self):
        name = self.nickname or '（昵称未读到）'
        return f'{name}（{self.wxid or self.account}）'

    def describe(self):
        l, t, r, b = self.rect
        return (f'{self.label()}  账号目录={self.account}  进程={self.pid}  '
                f'窗口位置=({l},{t}) 大小 {r - l}×{b - t}')


# ------------------------------------------------------------------ 找窗口
def _proc_name(pid):
    try:
        import psutil
        return psutil.Process(pid).name().lower()
    except Exception:
        return ''


def main_windows():
    """所有个人微信主窗口：{pid: (hwnd, rect)}，每个进程取面积最大的那个。"""
    user32 = ctypes.windll.user32
    found = {}
    names = {}

    def cb(h, _):
        if not user32.IsWindowVisible(h):
            return True
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(h, buf, 256)
        if buf.value.strip() not in MAIN_TITLES:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        pid = int(pid.value)
        if pid not in names:
            names[pid] = _proc_name(pid)
        if names[pid] != 'weixin.exe':
            return True
        r = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(r))
        rect = (r.left, r.top, r.right, r.bottom)
        w, ht = r.right - r.left, r.bottom - r.top
        iconic = bool(user32.IsIconic(h))
        if not iconic and max(w, ht) < MIN_SIDE:
            return True
        area = 1 if iconic else w * ht
        if pid not in found or area > found[pid][2]:
            found[pid] = (int(h), rect, area)
        return True

    CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows(CB(cb), 0)
    return {pid: (h, rect) for pid, (h, rect, _a) in found.items()}


_DB_PATH = re.compile(r'^(?P<root>.+)[\\/](?P<acc>[^\\/]+)[\\/]db_storage[\\/]', re.I)


def accounts_from_open_files(paths):
    """进程打开的文件路径 → {(数据根目录, 账号目录名)}。"""
    out = set()
    for p in paths:
        m = _DB_PATH.match(p or '')
        if m:
            out.add((os.path.normpath(m.group('root')), m.group('acc')))
    return out


def open_file_paths(pid):
    """进程打开的文件路径。

    psutil.Process.open_files() 会对每个路径做 os.stat，遇到系统文件（C:\\$Extend\\$Deleted\\…）
    拒绝访问就整个失败（2026-12-02 本机实测），所以先用它底层的原始列表，不做 stat。
    """
    import psutil
    try:
        from psutil import _psplatform as P
        return [P.convert_dos_path(p) for p in P.cext.proc_open_files(pid)]
    except Exception:
        pass
    try:
        return [f.path for f in psutil.Process(pid).open_files()]
    except Exception:
        return []


def account_of_pid(pid):
    """进程正在用的账号 (根目录, 账号目录名)；认不出或不止一个返回 None。"""
    hits = accounts_from_open_files(open_file_paths(pid))
    return next(iter(hits)) if len(hits) == 1 else None


def wxid_of(account_dir):
    """账号目录名去掉末尾 4 位哈希后缀（和 wechatauto 的规则一致）。"""
    return re.sub(r'_\w{4}$', '', account_dir or '')


# ------------------------------------------------------------------ 少扫微信内存（2026-12-06）
# wechatauto 每新建一个 WeChatDB 都会读一次微信进程内存取图片密钥种子（数据库密钥本来就有 keys.json 缓存）。
# 以前启动机器人、打开配置页「微信账号」、配置页每 10 分钟选人，都会给电脑上每个微信号各扫一次。
# 现在：① 种子按「进程号 + 进程启动时间」记下来（内存 + 按 Windows 用户加密的文件，机器人和配置页共用），
# 同一个微信没重启就不再扫；② 每个号的 WeChatDB 在本进程里只建一次（微信重启 = 进程号变了才重建）；
# ③ WECHAT_ACCOUNT 写的是 wxid / 账号目录时，只给这一个号建库，不连带别的号。
# 另外（2026-12-09）：取到的图片种子 / 主密钥还按「账号目录」长期存一份（SEED_FILE 里 acct: 开头的条目，
# 不随进程清理）。微信升级后那几个版本相关的内存地址偏了、内存里取不到时，就回退用这份长期缓存——
# 种子和主密钥都是跟着这台电脑的安装走、不跟微信二进制走的，所以在能取到的版本上取过一次，以后升级也不断。
SEED_FILE = os.path.join(tempfile.gettempdir(), 'wechatauto_db', 'image_seed_cache.bin')
MISS_RETRY_SECONDS = 3600         # 这个进程上次没扫到（多半是微信的子进程），多久后才再试
YOUNG_SECONDS = 300               # 微信进程刚起来几分钟内（可能还在登录）没扫到的，只隔 1 分钟再试、不写文件
_seed_lock = threading.RLock()     # 种子扫不到时库会再调 cfg 主密钥那个函数（也被包了），要能重入
_seed_mem = {}                    # '函数|pid:启动时间' → {'v': 结果} 或 {'miss': 时间}
_orig = {}
SCANS = {}                        # 实际扫了几次（测试、日志用）
_DBS = {}                         # (账号目录, pid) → WeChatDB
_db_lock = threading.Lock()
# 要缓存的 wechatauto.db 里的读内存函数（参数都是一个 pid）：图片密钥种子、老版本 cfg 主密钥。
# 后者在种子没取到时会把微信的 9 个进程挨个扫一遍（2026-12-06 开发机实测：库默认拿第一个
# Weixin.exe 取种子，那是个子进程，永远取不到，于是每建一次 WeChatDB 都全扫一遍）。
# 2026-12-14 用户定：尽量少读微信内存，读多了容易被封号。所以
#   图片种子：用硬盘上的图片算（imgkey.py），不读内存；wechatauto 1.3.0.5 起新加的整机扫描一律不做。
#   数据库密钥：存着的都能用就一点不读；真缺了才整机扫一遍，扫过没有的不反复扫（_may_scan）。
SCAN_FUNCS = ('scan_cfg_dword_by_wxid', 'scan_cfg_dword_by_xor')
CACHED_FUNCS = ('extract_master_key_from_cfg',)
MASTER_FUNC = 'extract_master_key_from_cfg'
IMAGE_FUNC = 'extract_image_key_seed'
IMAGE_RETRY_SECONDS = 86400       # 图片种子没算出来，多久后再算
MAIN_DBS = ('message', 'session', 'contact')      # 缺了就收不到消息的库：扫不到隔一小时可以再扫
_image_lock = threading.Lock()
_image_seen = {}                  # 账号目录 → 上次看过的时间（别每张解不开的图都去翻文件）


def _proc_key(pid):
    try:
        import psutil
        return '%d:%.1f' % (int(pid), psutil.Process(int(pid)).create_time())
    except Exception:
        return None


def _load_seed_file():
    try:
        from wechatauto.db import _unprotect_key_cache
        with open(SEED_FILE, 'rb') as f:
            data = json.loads(_unprotect_key_cache(f.read()) or b'{}')
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_seed_file(data):
    try:
        from wechatauto.db import _protect_key_cache     # 按 Windows 用户加密（和 keys.json 一样）
        os.makedirs(os.path.dirname(SEED_FILE), exist_ok=True)
        tmp = SEED_FILE + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(_protect_key_cache(json.dumps(data).encode('utf-8')))
        os.replace(tmp, SEED_FILE)
    except Exception:
        pass


def _fresh(entry):
    if not isinstance(entry, dict):
        return False
    if 'v' in entry:
        return True
    wait = 60 if entry.get('young') else MISS_RETRY_SECONDS
    return time.time() - float(entry.get('miss') or 0) < wait


def _passes(validate, hit):
    """wechatauto 1.3.0.3 起取主密钥会带 validate（拿库校验是不是这个号的密钥）。"""
    if validate is None or not hit or 'v' not in hit or hit.get('bad'):
        return True           # bad：带着校验重扫过也对不上，别每次再扫
    try:
        return bool(validate(hit['v'][0]))
    except Exception:
        return False


ACCT_PREFIX = 'acct:'     # 按账号长期存的种子/主密钥的键尾（2026-12-09）：不随进程清理，微信升级也不丢


def _acct_key(name, pid):
    """这个进程属于哪个账号 → 'name|acct:<账号目录>'；认不出返回 None。"""
    try:
        hit = account_of_pid(pid)              # (根目录, 账号目录名)
    except Exception:
        hit = None
    return (name + '|' + ACCT_PREFIX + hit[1]) if hit else None


def _prune(disk):
    """存盘前清掉已退出进程的条目；按账号长期存的（acct:）一律保留。"""
    out = {}
    for k, v in disk.items():
        tail = k.split('|')[-1]
        if tail.startswith(ACCT_PREFIX):
            out[k] = v
        elif _proc_key(tail.split(':')[0]) == tail:
            out[k] = v
    return out


def _cached_call(name, pid, validate=None):
    kw = {'validate': validate} if validate is not None else {}
    pk = _proc_key(pid)
    if pk is None:
        SCANS[name] = SCANS.get(name, 0) + 1
        return _orig[name](pid, **kw)
    key = name + '|' + pk
    with _seed_lock:
        hit = _seed_mem.get(key)
        if _fresh(hit) and _passes(validate, hit):
            return tuple(hit['v']) if 'v' in hit else None
        disk = _load_seed_file()
        hit = disk.get(key)
        if _fresh(hit) and _passes(validate, hit):
            _seed_mem[key] = hit
            return tuple(hit['v']) if 'v' in hit else None
        # 缓存里没有、或对不上这个号的库：重新从内存取
        akey = _acct_key(name, pid)
        SCANS[name] = SCANS.get(name, 0) + 1
        got = _orig[name](pid, **kw)
        young = time.time() - float(pk.split(':')[1]) < YOUNG_SECONDS
        if got:
            hit = {'v': list(got)}
            if not _passes(validate, hit):
                hit['bad'] = True
        else:
            # 内存里取不到（多半是微信升级后那几个地址偏了）：退回按账号长期存的种子/主密钥
            acct_hit = disk.get(akey) if akey else None
            if acct_hit and 'v' in acct_hit and _passes(validate, acct_hit):
                _seed_mem[key] = acct_hit
                log.info('[密钥] 内存取不到，改用长期缓存（%s）', akey.split(ACCT_PREFIX)[-1])
                return tuple(acct_hit['v'])
            hit = {'miss': time.time(), 'young': young}
        if got or not young:
            live = _prune(disk)
            live[key] = hit
            if got and akey and 'v' in hit and not hit.get('bad'):
                acct = akey.split(ACCT_PREFIX)[-1]       # 校验通过、真取到的，按账号长期存一份
                live[akey] = {'v': list(got), 'acct': acct, 'wxid': wxid_of(acct), 't': int(time.time())}
            _save_seed_file(live)       # 已退出的微信进程不留；按账号的长期保留
        _seed_mem[key] = hit
        return tuple(hit['v']) if 'v' in hit else None


def _make_cached(name):
    def f(pid, validate=None):
        return _cached_call(name, pid, validate)
    f._wechatbot_cached = True
    f.__name__ = name
    return f


def _nothing(*a, **kw):
    """整个扫一遍微信内存：不做。"""
    return None


def stored_seed(acct):
    """这个号存着的图片种子 (种子, 摘要)；没有返回 None。"""
    hit = _load_seed_file().get(IMAGE_FUNC + '|' + ACCT_PREFIX + acct)
    v = hit.get('v') if isinstance(hit, dict) else None
    return (v[0], v[1] if len(v) > 1 else None) if v and v[0] else None


def _seed_of_pid(pid, *a, **kw):
    """代替 wechatauto 的 extract_image_key_seed：只给存着的，不读内存。"""
    hit = account_of_pid(pid)
    return stored_seed(hit[1]) if hit else None


_seed_of_pid._wechatbot_cached = True


def image_seed(db):
    """这个号的图片种子：存着的能解开最近的图片就用它，不然用图片文件算一次并存下来。没有返回 None。"""
    import imgkey
    acct = db.account
    with _image_lock:
        have = stored_seed(acct)
        if time.time() - _image_seen.get(acct, 0) < 600:
            return have[0] if have else None
        _image_seen[acct] = time.time()
        found = imgkey.samples(db.account_dir)
        if not found or (have and imgkey.check(have[0], db.wxid, found)):
            return have[0] if have else None
        key = 'image_calc|' + ACCT_PREFIX + acct
        start = time.time()
        try:
            seed = imgkey.from_files(db.wxid, found, db.account_dir)
        except Exception as e:
            log.warning('[密钥] 看微信的统计文件出错：%s', type(e).__name__)
            seed = None
        if not seed:
            miss = (_load_seed_file().get(key) or {}).get('miss') or 0
            if time.time() - miss < IMAGE_RETRY_SECONDS:
                return None
            log.info('[密钥] 第一次解这个号的图片，用本机的图片算密钥（不读微信内存，约一分钟）')
            try:
                seed = imgkey.find(db.wxid, found)
            except Exception as e:
                log.warning('[密钥] 算图片密钥出错：%s', type(e).__name__)
        with _seed_lock:
            disk = _load_seed_file()
            if seed:
                disk.pop(key, None)
                disk[IMAGE_FUNC + '|' + ACCT_PREFIX + acct] = {'v': [seed, None], 'acct': acct, 'wxid': wxid_of(acct),
                                                              't': int(time.time())}
                log.info('[密钥] 图片密钥找到了，用了 %.0f 秒，以后不用再找', time.time() - start)
            else:
                disk[key] = {'miss': time.time()}
                log.warning('[密钥] 图片密钥没算出来，图片暂时解不开，明天再试')
            _save_seed_file(disk)
        return seed


_templates = {}                      # {账号目录: (什么时候找的, [缩略图])}
_templates_lock = threading.Lock()


def _new_templates(self, limit=32, keep=16):
    """最近的几张缩略图：从最新的月份往前找，够了就停，一小时只找一次（原来每次把十几万张全列出来比时间）。"""
    import glob
    with _templates_lock:
        at, got = _templates.get(self.db.account_dir, (0, []))
        if time.time() - at > 3600:
            months = glob.glob(os.path.join(glob.escape(self.db.account_dir), 'msg', 'attach', '*', '*', 'Img'))
            months.sort(key=lambda p: os.path.basename(os.path.dirname(p)), reverse=True)
            got = []
            for d in months:
                got += glob.glob(os.path.join(glob.escape(d), '*_t.dat'))
                if len(got) >= max(limit, keep):
                    break
            _templates[self.db.account_dir] = (time.time(), got)
        return got[:keep]


def _install_image_files(M):
    """找一张图的几档副本：直接去每个月的 Img 里看有没有这个名字，不把这个聊天的附件全列一遍。"""
    walk = M._image_files

    def image_files(self, user, md5):
        base = os.path.join(self.db.account_dir, 'msg', 'attach', self._chat_md5(user))
        out, normal = {}, False
        try:
            months = sorted(os.listdir(base), reverse=True)
        except OSError:
            return {}
        for month in months:
            if re.fullmatch(r'\d{4}-\d{2}', month):
                normal = True
            for tier, tail in (('original', '_h.dat'), ('mid', '.dat'), ('thumb', '_t.dat')):
                p = os.path.join(base, month, 'Img', md5 + tail)
                if tier not in out:
                    try:
                        out[tier] = (p, os.path.getsize(p))
                    except OSError:
                        pass
            if out:
                return out
        # 这个聊天的附件是按月份放的：没有就是没有，不再全翻一遍（一张没有的旧图要翻好几秒）
        return {} if normal else walk(self, user, md5)
    M._image_files = image_files


def _install_image_key():
    """解图片：密钥只用存着的和算出来的，找不到也不扫内存。"""
    from wechatauto.media import MediaDownloader as M
    orig = M._derive_cfg_key
    if getattr(orig, '_wechatbot_cached', False):
        return

    def derive(self, probe=None):
        got = orig(self, probe)
        if got:
            return got
        seed = image_seed(self.db)
        if not seed or seed == getattr(self.db, 'cfg_dword', None):
            return None
        self.db.cfg_dword, self.db.image_digest = seed, None
        return orig(self, probe)
    derive._wechatbot_cached = True
    M._derive_cfg_key = derive

    def install_xor(self, probe=None):
        """异或值：种子的低字节。这张图的钥匙对不上（搬过家的旧图）也用它，不为了它去翻缩略图（2026-12-19）。"""
        if self._xor_key is None:
            got, seed = self._derive_cfg_key(probe), getattr(self.db, 'cfg_dword', None)
            x = got[1] if got else seed & 0xFF if seed else self._get_xor_key(self._collect_templates())
            self._xor_key = 0x88 if x is None else x
        return self._xor_key
    M._install_xor_key = install_xor
    M._collect_templates = _new_templates
    _install_image_files(M)
    M._scan_aes_key = _nothing
    persist = M._persist_key

    def persist_key(self, aes_key, xor_key=None):
        """照旧只存密钥：1.3.0.10 起连异或值存成一组，退回旧版会读不了；异或值我们从种子取，用不着存。"""
        return persist(self, aes_key)
    M._persist_key = persist_key
    if hasattr(M, '_scan_cfg_dword'):
        M._scan_cfg_dword = _nothing


def _missing(db):
    return [rel for rel, _p, _s in db._db_files if not db._key_works(rel)]


def _main_pid(db):
    """这个号的微信主进程；认不出就用第一个。"""
    for pid in main_windows():
        hit = account_of_pid(pid)
        if hit and hit[1] == db.account:
            return pid
    pids = db._find_weixin_pids()
    return pids[0] if pids else None


def _may_scan(db, kind, missing):
    """为了这几个库能不能整机扫一遍微信内存。扫过还没有的：主要的库隔一小时，别的等微信重启。"""
    pid = _main_pid(db)
    pk = _proc_key(pid) if pid else None
    if pk is None:
        return False
    parts = []
    for rel in sorted(missing):
        try:
            with open(db._db_path(rel), 'rb') as f:
                parts.append(rel + f.read(16).hex())          # 库重建过（开头变了）算新的
        except Exception:
            parts.append(rel)
    key = '|'.join((kind, db.account, hashlib.sha1('\n'.join(parts).encode('utf-8')).hexdigest()[:16], pk))
    main = any(re.split(r'[\\/]', rel)[0] in MAIN_DBS for rel in missing)
    with _seed_lock:
        disk = _load_seed_file()
        hit = _seed_mem.get(key) or disk.get(key)
        if hit and (_fresh(hit) or not (main or hit.get('young'))):
            return False
        hit = _seed_mem[key] = {'miss': time.time(), 'young': time.time() - float(pk.split(':')[1]) < YOUNG_SECONDS}
        live = _prune(disk)
        live[key] = hit
        _save_seed_file(live)                     # 先记下再扫：中途出错也不会接着又扫
        SCANS[kind] = SCANS.get(kind, 0) + 1
    log.warning('[密钥] 缺 %d 个库的钥匙（%s），读一遍微信内存找', len(missing), '、'.join(sorted(missing)[:3]))
    return True


def _install_key_guard():
    """数据库密钥：存着的都能用就不读内存；缺了先试存着的主密钥，再不行才扫。"""
    from wechatauto.db import WeChatDB as C
    if getattr(C.extract_keys, '_wechatbot_cached', False):
        return
    load, keys, master, cands = C._load_or_extract_keys, C.extract_keys, C.extract_master_key, C._all_key_candidates

    def extract_keys(self):
        missing = _missing(self)
        return keys(self) if missing and _may_scan(self, 'db_scan', missing) else {}

    def extract_master_key(self):
        if not _missing(self):
            return None                            # 只是来要图片种子的：那个不从内存取
        hit = _load_seed_file().get(MASTER_FUNC + '|' + ACCT_PREFIX + self.account) or {}
        if hit.get('v') and self._master_key_works(hit['v'][0]):
            return tuple(hit['v'])
        return master(self)

    def _all_key_candidates(self):
        missing = _missing(self)                   # 一把能用的都没有才值得再换个办法扫（认错账号目录时）
        if len(missing) < len(self._db_files) or not _may_scan(self, 'db_scan_all', missing):
            return set()
        return cands(self)

    def _load_or_extract_keys(self, master_key=None):
        load(self, master_key=master_key)
        if not self.cfg_dword:
            seed = stored_seed(self.account)
            if seed:
                self.cfg_dword, self.image_digest = seed
    extract_keys._wechatbot_cached = True
    C.extract_keys, C.extract_master_key = extract_keys, extract_master_key
    C._all_key_candidates, C._load_or_extract_keys = _all_key_candidates, _load_or_extract_keys


def install_seed_cache():
    try:
        import wechatauto.db as D
    except Exception:
        return False
    for name in CACHED_FUNCS:
        fn = getattr(D, name, None)
        if fn is None or getattr(fn, '_wechatbot_cached', False):
            continue
        _orig[name] = fn
        setattr(D, name, _make_cached(name))
    setattr(D, IMAGE_FUNC, _seed_of_pid)
    for name in SCAN_FUNCS:
        if hasattr(D, name):
            setattr(D, name, _nothing)
    _install_image_key()
    _install_key_guard()
    return True


install_seed_cache()


# ------------------------------------------------------------------ 密钥备份：导出 / 导入（2026-12-09）
# 机器人读微信要两类密钥，都导出成一个用口令加密的备份文件，换电脑、重装系统时导入：
#   ① 数据库密钥：wechatauto 自己存的 keys.json（每个库一把，稳定副本在 %LOCALAPPDATA%\wechatauto_keys\<账号>.json，
#      工作缓存在 %TEMP%\wechatauto_db\<账号>\keys.json）。4.2.1.x 起内存里取不到主密钥，读库全靠它。
#   ② 按账号长期存的图片种子 / 主密钥（SEED_FILE 里 acct: 条目）。
# ⚠ 密钥跟着「那份微信数据」走：搬整个微信数据文件夹、重装系统后数据还在——通用；
#   在新电脑上重新登录微信是一份新库、新密钥——不通用。所以导入时拿这台电脑的库逐个验，对不上的不导。
# 存盘是 DPAPI（按 Windows 用户）加密的，拷到别的电脑本来就解不开；备份文件改用口令 + AES-GCM，绝不明文。
EXPORT_FORMAT = 'wbkey1'
EXPORT_ITERS = 400_000
EXPORT_MIN_PASS = 8
VERIFY_MAX_FILES = 6           # 验主密钥最多试几个库（每个要 25 万次 PBKDF2，约半秒）


class BackupError(Exception):
    """口令不对、文件坏了、没东西可导……给用户看的中文原因。"""


def _split_key(k):
    """'函数名|acct:账号目录' → (函数名, 账号目录)；不是按账号的条目返回 (None, None)。"""
    name, _, tail = str(k).partition('|')
    if tail.startswith(ACCT_PREFIX):
        return name, tail[len(ACCT_PREFIX):]
    return None, None


def _stable_dir():
    """wechatauto 的稳定密钥副本目录（和 WeChatDB._stable_key_dirs 一样的规则）。"""
    env = os.environ.get('WECHATAUTO_KEYS_DIR')
    if env:
        return env
    base = os.environ.get('LOCALAPPDATA') or os.environ.get('USERPROFILE')
    return os.path.join(base, 'wechatauto_keys') if base else None


def _tmp_keys_root():
    return os.path.join(tempfile.gettempdir(), 'wechatauto_db')


def _ok_acct(acct):
    return bool(acct) and re.fullmatch(r'[\w.@-]{1,80}', acct) is not None   # 防 ../ 之类的路径


def _read_key_file(path):
    from wechatauto.db import _unprotect_key_cache
    try:
        with open(path, 'rb') as f:
            data = json.loads(_unprotect_key_cache(f.read()).decode('utf-8') or '{}')
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    out = {}
    for rel, hk in (data.items() if isinstance(data, dict) else ()):
        try:
            if len(bytes.fromhex(str(hk))) in (32, 48):
                out[str(rel)] = str(hk).lower()
        except ValueError:
            pass
    return out


def read_db_keys(acct):
    """这个号存下的数据库密钥 {库相对路径: hex}（稳定副本优先，再合并工作缓存和 .bak）。"""
    keys = {}
    paths = []
    sd = _stable_dir()
    if sd:
        paths.append(os.path.join(sd, acct + '.json'))
    tmp = os.path.join(_tmp_keys_root(), acct, 'keys.json')
    paths += [tmp, tmp + '.bak']
    for p in paths:
        for rel, hk in _read_key_file(p).items():
            keys.setdefault(rel, hk)
    return keys


def _db_key_accounts():
    found = set()
    sd = _stable_dir()
    for d, suffix in ((sd, '.json'), (_tmp_keys_root(), None)):
        if not d or not os.path.isdir(d):
            continue
        for n in os.listdir(d):
            if suffix and n.endswith(suffix):
                found.add(n[:-len(suffix)])
            elif not suffix and os.path.isfile(os.path.join(d, n, 'keys.json')):
                found.add(n)
    return {a for a in found if _ok_acct(a)}


def _write_db_keys(acct, keys):
    """合进稳定副本（已有的不动）。wechatauto 下次建库时会读它，并逐个校验，不对的自己丢掉。"""
    from wechatauto.db import _protect_key_cache
    sd = _stable_dir()
    if not sd or not keys:
        return 0
    path = os.path.join(sd, acct + '.json')
    have = _read_key_file(path)
    added = 0
    for rel, hk in keys.items():
        if rel not in have:
            have[rel] = hk
            added += 1
    if added:
        os.makedirs(sd, exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(_protect_key_cache(json.dumps(have, indent=2).encode('utf-8')))
        os.replace(tmp, path)
    return added


def seed_accounts(disk=None):
    """能导出的账号：[{account, wxid, image_seed, master_key, db_keys, t, imported}]。"""
    disk = _load_seed_file() if disk is None else disk
    out = {}

    def row(acct):
        return out.setdefault(acct, {'account': acct, 'wxid': wxid_of(acct), 'image_seed': False,
                                     'master_key': False, 'db_keys': 0, 't': 0, 'imported': False})
    for k, v in disk.items():
        name, acct = _split_key(k)
        if not acct or not isinstance(v, dict) or 'v' not in v:
            continue
        e = row(acct)
        if name == IMAGE_FUNC:
            e['image_seed'] = True
        elif name == MASTER_FUNC:
            e['master_key'] = True
        e['t'] = max(e['t'], int(v.get('t') or 0))
        e['imported'] = e['imported'] or bool(v.get('imported'))
    for acct in _db_key_accounts():
        n = len(read_db_keys(acct))
        if n:
            row(acct)['db_keys'] = n
    return sorted(out.values(), key=lambda e: e['account'])


def _derive(passphrase, salt, iters):
    import hashlib
    return hashlib.pbkdf2_hmac('sha256', passphrase.encode('utf-8'), salt, iters, dklen=32)


def export_seeds(passphrase, accounts=None):
    """导出成备份文件的内容（bytes）。accounts：只导这几个账号目录；None = 全部。"""
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    passphrase = str(passphrase or '')
    if len(passphrase) < EXPORT_MIN_PASS:
        raise BackupError(f'口令至少 {EXPORT_MIN_PASS} 位')
    want = set(accounts) if accounts else None
    with _seed_lock:
        disk = _load_seed_file()
    entries = {}
    for k, v in disk.items():
        _name, acct = _split_key(k)
        if acct and isinstance(v, dict) and 'v' in v and (want is None or acct in want):
            entries[k] = {'v': v['v'], 't': v.get('t', 0)}
    dbkeys = {}
    for acct in _db_key_accounts():
        if want is None or acct in want:
            keys = read_db_keys(acct)
            if keys:
                dbkeys[acct] = keys
    if not entries and not dbkeys:
        raise BackupError('这台电脑还没有存下的密钥（机器人连上微信、读过一次库才有）')
    payload = json.dumps({'exported': int(time.time()), 'entries': entries, 'dbkeys': dbkeys}).encode('utf-8')
    salt, nonce = os.urandom(16), os.urandom(12)
    ct = AESGCM(_derive(passphrase, salt, EXPORT_ITERS)).encrypt(nonce, payload, EXPORT_FORMAT.encode())
    return json.dumps({'format': EXPORT_FORMAT, 'iters': EXPORT_ITERS, 'salt': salt.hex(),
                       'nonce': nonce.hex(), 'ct': base64.b64encode(ct).decode()}).encode('utf-8')


def _open_backup(data, passphrase):
    import base64
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        box = json.loads(data.decode('utf-8') if isinstance(data, bytes) else data)
        if box.get('format') != EXPORT_FORMAT:
            raise ValueError
        iters = int(box.get('iters') or EXPORT_ITERS)
        if not 100_000 <= iters <= 5_000_000:
            raise ValueError
        salt, nonce = bytes.fromhex(box['salt']), bytes.fromhex(box['nonce'])
        ct = base64.b64decode(box['ct'])
    except Exception:
        raise BackupError('这不是密钥备份文件，或者文件坏了')
    try:
        raw = AESGCM(_derive(str(passphrase or ''), salt, iters)).decrypt(nonce, ct, EXPORT_FORMAT.encode())
    except InvalidTag:
        raise BackupError('口令不对')
    try:
        body = json.loads(raw.decode('utf-8'))
        entries, dbkeys = body.get('entries') or {}, body.get('dbkeys') or {}
        assert isinstance(entries, dict) and isinstance(dbkeys, dict)
        return entries, dbkeys
    except Exception:
        raise BackupError('备份文件内容不对')


def _account_base(account_dir, db_dir=None):
    from wechatauto.db import auto_detect_db_dir
    db_dir = db_dir or auto_detect_db_dir()
    base = os.path.join(db_dir or '', account_dir, 'db_storage')
    return base if db_dir and os.path.isdir(base) else None


def _page1(path):
    from wechatauto.db import PAGE_SZ
    try:
        with open(path, 'rb') as f:
            p = f.read(PAGE_SZ)
        return p if len(p) == PAGE_SZ else None
    except OSError:
        return None


def verify_master(account_dir, hex_key, db_dir=None):
    """这把主密钥能不能解开这台电脑上这个号的库。True / False / None（这台没有这个号的库，没法验）。

    只读库文件的第 1 页做 HMAC 校验；不读微信内存、不写任何缓存。"""
    from wechatauto.db import _pbkdf2, _verify_enc_key
    try:
        master = bytes.fromhex(str(hex_key))
    except ValueError:
        return False
    if len(master) != 32:
        return False
    base = _account_base(account_dir, db_dir)
    if not base:
        return None
    tried = 0
    for root, _dirs, names in os.walk(base):
        if os.path.normcase(os.path.relpath(root, base)).startswith('migrate'):
            continue
        for n in names:
            if not n.endswith('.db'):
                continue
            page1 = _page1(os.path.join(root, n))
            if page1 is None:
                continue
            if _verify_enc_key(_pbkdf2(master, page1[:16], 256000), page1):
                return True
            tried += 1
            if tried >= VERIFY_MAX_FILES:
                return False
    return False if tried else None


def verify_db_keys(account_dir, keys, db_dir=None):
    """数据库密钥逐个拿本机对应的库验：(能用的个数, 对不上的个数)。本机没有这个号的库 → (0, 0)。"""
    from wechatauto.db import _verify_enc_key
    base = _account_base(account_dir, db_dir)
    if not base:
        return 0, 0
    good = bad = 0
    for rel, hk in keys.items():
        path = os.path.normpath(os.path.join(base, rel))
        if not path.startswith(os.path.normpath(base) + os.sep):
            continue                                   # 不许跑到库目录外面
        page1 = _page1(path)
        if page1 is None:
            continue                                   # 这台没有这个库（没聊过 / 还没同步）
        try:
            ok = _verify_enc_key(bytes.fromhex(hk), page1)
        except ValueError:
            ok = False
        good, bad = (good + 1, bad) if ok else (good, bad + 1)
    return good, bad


def import_seeds(data, passphrase, verify=verify_master, verify_db=verify_db_keys):
    """导入备份。返回每个账号的结果 [{account, wxid, status, note}]，
    status：ok（验过能用）/ unverified（这台还没有这个号的库，先存着）/ mismatch（解不开，没导）/ exists（这台已有，没动）。"""
    entries, dbkeys = _open_backup(data, passphrase)
    by_acct = {}
    for k, v in entries.items():
        name, acct = _split_key(k)
        if _ok_acct(acct) and name in (MASTER_FUNC, IMAGE_FUNC) and isinstance(v, dict) and 'v' in v:
            by_acct.setdefault(acct, {'seeds': {}, 'db': {}})['seeds'][k] = v
    for acct, keys in dbkeys.items():
        if _ok_acct(acct) and isinstance(keys, dict):
            clean = {str(r): str(h) for r, h in keys.items() if isinstance(h, str)}
            if clean:
                by_acct.setdefault(acct, {'seeds': {}, 'db': {}})['db'] = clean
    if not by_acct:
        raise BackupError('备份里没有密钥')
    report = []
    with _seed_lock:
        disk = _load_seed_file()
        for acct, got in sorted(by_acct.items()):
            row = {'account': acct, 'wxid': wxid_of(acct)}
            have_db = read_db_keys(acct)
            if all(k in disk and 'v' in disk[k] for k in got['seeds']) and \
                    all(r in have_db for r in got['db']):
                report.append(dict(row, status='exists', note='这台电脑已经有这个号的密钥，没动'))
                continue
            checks = []
            master = got['seeds'].get(MASTER_FUNC + '|' + ACCT_PREFIX + acct)
            if master:
                try:
                    checks.append(verify(acct, master['v'][0]))
                except Exception as e:
                    log.warning('[密钥] 验证 %s 的主密钥出错：%s', acct, e)
            good = bad = 0
            if got['db']:
                try:
                    good, bad = verify_db(acct, got['db'])
                except Exception as e:
                    log.warning('[密钥] 验证 %s 的数据库密钥出错：%s', acct, e)
                checks.append(True if good else (False if bad else None))
            if True not in checks and False in checks:
                report.append(dict(row, status='mismatch',
                                   note='解不开这台电脑上这个号的库（多半是在这台重新登录过，密钥不一样），没导入'))
                continue
            now = int(time.time())
            for k, v in got['seeds'].items():
                if k not in disk or 'v' not in disk[k]:
                    disk[k] = {'v': v['v'], 'acct': acct, 'wxid': wxid_of(acct),
                               't': int(v.get('t') or now), 'imported': now}
            added = _write_db_keys(acct, got['db'])
            what = []
            if got['db']:
                what.append(f'数据库密钥 {len(got["db"])} 个' + (f'（新加 {added} 个）' if added != len(got['db']) else ''))
            if got['seeds']:
                what.append('图片种子 / 主密钥')
            ok = True in checks
            report.append(dict(row, status='ok' if ok else 'unverified',
                               note=('验过，能解开这台电脑的库' + (f'（{good} 个库对上）' if good else '')
                                     if ok else '这台电脑还没有这个号的库，没法验证；先存着，登录后自动用')
                               + '。导入了：' + '、'.join(what)))
        # 之前「取不到」的记录会挡住长期缓存一段时间：去掉，让下次重新试
        live = {k: v for k, v in _prune(disk).items() if isinstance(v, dict) and 'v' in v}
        _save_seed_file(live)
        _seed_mem.clear()
    return report


def hevc_stream(data):
    """微信 wxgf 图片里真正的画面（HEVC）从哪开始：认 VPS 头。

    wechatauto 找第一个 00 00 00 01，64～128KB 的图片里前面那个长度字段正好也长这样（2026-12-08 实机）。"""
    for head in (b'\x00\x00\x00\x01\x40\x01\x0c', b'\x00\x00\x00\x01\x40\x01', b'\x00\x00\x00\x01'):
        i = data.find(head)
        if i >= 0:
            return data[i:]
    return None


def install_wxgf_fix():
    try:
        from wechatauto.media import MediaDownloader
    except Exception:
        return False
    if not hasattr(MediaDownloader, '_extract_hevc'):
        return False
    MediaDownloader._extract_hevc = lambda self, data: hevc_stream(data)
    return True


install_wxgf_fix()


def db_for(acc):
    """这个号的 WeChatDB：本进程里同一个微信进程只建一次。"""
    key = (acc.account, acc.pid)
    with _db_lock:
        db = _DBS.get(key)
        if db is None:
            import dbfast
            from wechatauto.db import WeChatDB
            dbfast.install()               # 配置页也用同一份解密副本，两边的做法要一样
            db = WeChatDB(db_dir=acc.db_root, account=acc.account)
            for k in [k for k in _DBS if k[0] == acc.account]:     # 微信重启过：旧的不要了
                _DBS.pop(k, None)
            _DBS[key] = db
        return db


def _read_names(acc):
    """读这个号自己的昵称（要解密 contact.db，第一次几秒，之后有缓存）。"""
    try:
        db = db_for(acc)
        info = db.get_self_info() or {}
        acc.wxid = info.get('username') or acc.wxid
        acc.nickname = info.get('nick_name') or ''
        acc.remark = info.get('remark') or ''
        acc.extra['db'] = db
    except Exception as e:
        acc.extra['name_error'] = str(e)
    return acc


def running_accounts(with_names=True):
    """所有正在运行、已登录的个人微信号。"""
    out = []
    seen = set()
    for pid, (hwnd, rect) in sorted(main_windows().items()):
        hit = account_of_pid(pid)
        if not hit or hit in seen:
            continue
        seen.add(hit)
        root, acc_dir = hit
        acc = Account(pid=pid, hwnd=hwnd, account=acc_dir, db_root=root, rect=rect,
                      wxid=wxid_of(acc_dir))
        out.append(_read_names(acc) if with_names else acc)
    return out


# ------------------------------------------------------------------ 选号
def _norm(s):
    return re.sub(r'\s+', '', str(s or '')).lower()


def matches(acc, target):
    t = _norm(target)
    return bool(t) and t in {_norm(acc.account), _norm(acc.wxid), _norm(acc.nickname)} - {''}


def choose(accounts, target):
    """按 WECHAT_ACCOUNT 选号。返回 (Account, '') 或 (None, 给用户看的原因)。"""
    target = str(target or '').strip()
    listing = '\n'.join('  · ' + a.describe() for a in accounts) or '  （无）'
    if not accounts:
        return None, '没找到已登录的个人微信窗口：请先登录微信，并把主窗口打开（可以最小化，不要退出）。'
    if not target:
        if len(accounts) == 1:
            return accounts[0], ''
        return None, ('电脑上开着 %d 个微信，但 config.py 里没写这套程序管哪一个（WECHAT_ACCOUNT）。\n'
                      '正在运行的微信：\n%s\n请在配置页「微信账号」里选一个，或在 config.py 里写 '
                      "WECHAT_ACCOUNT = '昵称或 wxid'。" % (len(accounts), listing))
    hits = [a for a in accounts if matches(a, target)]
    if len(hits) == 1:
        return hits[0], ''
    if not hits:
        return None, ('config.py 里写的 WECHAT_ACCOUNT = %r 没有在运行（或没登录）。\n'
                      '正在运行的微信：\n%s' % (target, listing))
    return None, ('WECHAT_ACCOUNT = %r 同时对上了 %d 个号（昵称重名？），请改填 wxid。\n'
                  '正在运行的微信：\n%s' % (target, len(hits), listing))


def pick(target):
    """按 WECHAT_ACCOUNT 选号，尽量只给这一个号建库：写的是 wxid / 账号目录（配置页存的就是 wxid）、
    或者只开着一个微信时，不去读别的号；写的是昵称才把所有号的昵称都读出来比。
    返回 (Account 或 None, 原因, 所有号)。"""
    accounts = running_accounts(with_names=False)
    t = str(target or '').strip()
    one = None
    if t:
        hits = [a for a in accounts if matches(a, t)]
        one = hits[0] if len(hits) == 1 else None
    elif len(accounts) == 1:
        one = accounts[0]
    if one is not None:
        _read_names(one)
        return one, '', accounts
    accounts = [_read_names(a) for a in accounts]
    acc, err = choose(accounts, target)
    return acc, err, accounts


# ------------------------------------------------------------------ 一个号只能被一套程序管
_held = []


def _lock_name(account):
    return 'Local\\WechatBot_account_' + re.sub(r'[^0-9A-Za-z_]', '_', str(account))


def held(account):
    """这个号现在有没有程序管着（只看，不占）。"""
    import pywintypes
    import win32api
    import win32event
    try:
        win32api.CloseHandle(win32event.OpenMutex(0x00100000, False, _lock_name(account)))     # SYNCHRONIZE
        return True
    except pywintypes.error as e:
        return e.winerror != 2                      # 2 = 没有这个锁


def claim(acc):
    """用 Windows 命名互斥量占住这个号；已经被另一套程序占着返回 False。"""
    import win32api
    import win32event
    import winerror
    h = win32event.CreateMutex(None, False, _lock_name(acc.account))
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        win32api.CloseHandle(h)
        return False
    _held.append(h)       # 进程退出时系统自动释放
    return True


def find_window_for_account(account_dir):
    """按账号重新找主窗口（微信重启后窗口句柄会变）。找不到返回 0。"""
    for pid, (hwnd, _rect) in main_windows().items():
        hit = account_of_pid(pid)
        if hit and hit[1] == account_dir:
            return hwnd
    return 0


def describe_all():
    """给配置页列出来选：[{account, wxid, nickname, label, pid, x, y, w, h}]。"""
    out = []
    for a in running_accounts():
        x, y, r, b = a.rect
        out.append({'account': a.account, 'wxid': a.wxid, 'nickname': a.nickname, 'label': a.label(), 'pid': a.pid,
                    'x': x, 'y': y, 'w': r - x, 'h': b - y})
    return out


def is_target(item, target):
    """describe_all 里的这一个是不是设置里写的那个号。"""
    return matches(Account(pid=0, hwnd=0, account=item['account'], db_root='', rect=(0, 0, 0, 0), wxid=item['wxid'],
                           nickname=item['nickname']), target)


def flash(account_dir):
    """让这个号的微信窗口在任务栏闪几下（不点击、不切换焦点）。没找到窗口返回 False。"""
    hwnd = find_window_for_account(account_dir)
    if not hwnd:
        return False

    class FLASHWINFO(ctypes.Structure):
        _fields_ = [('cbSize', ctypes.c_uint), ('hwnd', ctypes.c_void_p), ('dwFlags', ctypes.c_uint),
                    ('uCount', ctypes.c_uint), ('dwTimeout', ctypes.c_uint)]
    info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 3, 6, 0)   # 3 = 标题栏 + 任务栏按钮
    ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
    return True


# ------------------------------------------------------------------ 从微信里挑人（配置页用）
def open_people_db(target):
    """配置页用：只读地打开这套程序管的那个号。返回 (wxport.Reader, 错误说明)。"""
    from wxport import Reader
    acc, err, accounts = pick(target)
    if acc is None:
        if not accounts and not str(target or '').strip():
            try:        # 认不出窗口时和机器人一样退回自动连接
                from wechatauto.db import WeChatDB
                return Reader(WeChatDB()), ''
            except Exception as e:
                return None, '读取微信数据失败：%s' % e
        return None, err
    db = acc.extra.get('db')
    if db is None:
        return None, '读取微信数据失败：%s' % acc.extra.get('name_error', '未知原因')
    return Reader(db), ''


def list_text(accounts: Optional[List[Account]] = None):
    accounts = running_accounts() if accounts is None else accounts
    if not accounts:
        return '没找到已登录的个人微信窗口。'
    return '\n'.join('%d. %s' % (i + 1, a.describe()) for i, a in enumerate(accounts))


if __name__ == '__main__':
    print('正在识别电脑上的个人微信（第一次要几秒）……')
    print(list_text())
