# -*- coding: utf-8 -*-
"""
读微信库省 CPU、省硬盘（2026-12-11）。wechatauto 原来的做法：
  * 监听每秒把每个聊天在所有分片库里查一遍，库没变也查；
  * 库一有变化就把整个库重新解密、再整库校验两遍（265 MB 的库约 2.8 秒，还重写一遍硬盘）。
这里改成：
  * 监听：库文件（和 -wal）没变就不查，变了只查变的那个分片；每 SWEEP 秒仍全查一遍兜底；
  * 解密副本：只更新变了的页。副本每页末尾 80 字节的保留区（SQLite 不看）原样留着加密页的 IV + HMAC，
    拿它和原库比就知道哪页变了；要写进副本的页先用 HMAC 核对，读的途中原库又变了就重来。
    改副本时拿着 SQLite 的独占锁，别的线程、别的程序正在读就等它读完。
  * 有任何一点不确定（没有副本、没有 stamp、变得太多、锁不上、核对不过）就退回 wechatauto 原来的整库重做。
"""
import contextlib
import hashlib
import hmac
import logging
import os
import sqlite3
import struct
import threading
import time

log = logging.getLogger('dbfast')

PAGE, TAIL = 4096, 80
WAL_HEAD, FRAME = 32, 24 + PAGE
MOST = 8000                      # 一次变了这么多页（约 32 MB）就不如整库重做
SWEEP = 60                       # 监听：没变化也隔这么久全查一遍
CHECK_EVERY = 1800               # 只更新变了的页：隔这么久整库校验一次
STATS = {'same': 0, 'patched': 0, 'full': 0, 'pages': 0, 'skipped': 0, 'polled': 0}
_here = threading.local()        # only：这个线程只看哪几个分片；stale：这次用了旧副本
_checked = {}


def note_stale():
    """这次没能更新副本、先用了旧的：监听下一秒要再查。"""
    _here.stale = True


class _No(Exception):
    """走不了省事的办法，用原来的。"""


def _stat(db, rel):
    src = db._db_path(rel)
    a = os.stat(src)
    try:
        w = os.stat(src + '-wal')
        return (a.st_mtime, a.st_size, w.st_mtime, w.st_size)
    except OSError:
        return (a.st_mtime, a.st_size, 0.0, 0)


def _read_stamp(path):
    """(版本, (主库时间, 大小, wal 时间, 大小), 当时 wal 的 salt)；没有或看不懂返回 None。"""
    try:
        with open(path) as f:
            p = f.read().split(',')
        if int(p[5]) < 0:                            # wechatauto 那次没合进 WAL：副本缺最近的消息，不能当成最新
            return int(p[0]), (0.0, 0, 0.0, 0), ''
        return int(p[0]), (float(p[1]), int(p[2]), float(p[3]), int(p[4])), p[6] if len(p) > 6 else ''
    except (OSError, ValueError, IndexError):
        return None


def _write_stamp(path, ver, sig, salt):
    tmp = '%s.%d.%x' % (path, os.getpid(), threading.get_ident())
    with open(tmp, 'w') as f:
        f.write('%d,%r,%d,%r,%d,%d,%s' % (ver, sig[0], sig[1], sig[2], sig[3], 0, salt))
    os.replace(tmp, path)


def _wal_head(path):
    try:
        with open(path, 'rb') as f:
            return f.read(WAL_HEAD)
    except OSError:
        return b''


def _read_wal(path):
    """现在这一代 WAL 里已经提交的页：({页号: 加密页}, 库一共几页)。没有提交的、上一代剩下的都不要。"""
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except OSError:
        return {}, 0
    if len(data) < WAL_HEAD + FRAME:
        return {}, 0
    salt, wait, done, pages = data[16:24], {}, {}, 0
    for off in range(WAL_HEAD, len(data) - FRAME + 1, FRAME):
        if data[off + 8:off + 16] != salt:
            break
        no, commit = struct.unpack_from('>II', data, off)
        wait[no] = off + 24
        if commit:
            done.update(wait)
            wait, pages = {}, commit
    return {no: data[o:o + PAGE] for no, o in done.items()}, pages


class _Key:
    def __init__(self, key, salt):
        self.key = key
        self.mac = hashlib.pbkdf2_hmac('sha512', key, bytes(b ^ 0x3A for b in salt), 2, 32)

    def good(self, page, no):
        h = hmac.new(self.mac, page[16 if no == 1 else 0:PAGE - 64], hashlib.sha512)
        h.update(struct.pack('<I', no))
        return h.digest() == page[PAGE - 64:]


def _scan(src, dst, skip):
    """主库里和副本不一样的页：{页号: 加密页}。skip：WAL 里有更新的，不用看。"""
    out, no, block = {}, 1, PAGE * 1024
    with open(src, 'rb') as a, open(dst, 'rb') as b:
        while True:
            x, y = a.read(block), b.read(block)
            if not x:
                return out
            if len(x) % PAGE:
                raise _No('主库大小不是整页')
            for o in range(PAGE - TAIL, len(x), PAGE):
                if x[o:o + TAIL] != y[o:o + TAIL] and no not in skip:
                    out[no] = x[o + TAIL - PAGE:o + TAIL]
                    if len(out) > MOST:
                        raise _No('变的页太多')
                no += 1


def _changes(db, rel, src, dst, old, salt0):
    """要写进副本的页。返回 (原库当时的样子, wal 的 salt, {页号: 加密页}, 库一共几页)；途中又变了返回 None。"""
    sig, head = _stat(db, rel), _wal_head(src + '-wal')
    salt = head[16:24].hex()
    main = {}
    if sig[:2] != old[:2] or salt != salt0:          # 主库动过（或 WAL 换了一代）：和副本逐页比
        main = _scan(src, dst, ())
    wal, pages = _read_wal(src + '-wal')             # 一定在主库之后读：主库里刚搬进去的页，WAL 里都还有
    if _stat(db, rel)[:2] != sig[:2] or _wal_head(src + '-wal') != head:
        return None
    main = {no: p for no, p in main.items() if no not in wal}
    pages = pages or sig[1] // PAGE
    main = {no: p for no, p in main.items() if no <= pages}
    new = {}
    with open(dst, 'rb') as f:
        for no, p in wal.items():
            f.seek(no * PAGE - TAIL)
            if no <= pages and f.read(TAIL) != p[-TAIL:]:
                new[no] = p
    new.update(main)
    if len(new) > MOST:
        raise _No('变的页太多')
    return sig, salt, new, pages


def _patch(W, db, rel, key, dst):
    """把副本更新到最新。返回 True；不行就抛 _No 或别的错，由调用的改用原来的办法。"""
    src, stamp = db._db_path(rel), dst + '.stamp'
    if len(key) != 32 or not os.path.exists(dst):
        raise _No('没有副本')
    for side in ('-wal', '-shm'):                    # 以前的副本是 WAL 模式，留下的空文件
        with contextlib.suppress(FileNotFoundError):
            if side == '-wal' and os.path.getsize(dst + side):
                raise _No('副本有自己的 WAL')
            os.remove(dst + side)
    lock = sqlite3.connect(dst, timeout=10, isolation_level=None, check_same_thread=False)
    try:
        if lock.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
            raise _No('副本还是 WAL 模式')
        lock.execute('BEGIN EXCLUSIVE')
        old = _read_stamp(stamp)                     # 等锁的时候别的程序可能已经更新过了
        if old is None or old[0] != W.STAMP_VERSION:
            raise _No('没有 stamp')
        if old[1] == _stat(db, rel):
            return True
        for wait in (0, 0.05, 0.2, 0.5):
            time.sleep(wait)
            got = _changes(db, rel, src, dst, old[1], old[2])
            if got is None:
                continue
            sig, salt, new, pages = got
            with open(src, 'rb') as f:
                k = _Key(key, f.read(16))
            if all(k.good(p, no) for no, p in new.items()):
                break
        else:
            raise _No('微信一直在写，没读到完整的')
        plain = {no: W._decrypt_page(key, p, no) for no, p in new.items()}
        if 1 in plain and (plain[1][16:18] != b'\x10\x00' or plain[1][20] != TAIL):
            raise _No('库的格式没见过')
        size = os.path.getsize(dst)
        if new or size != pages * PAGE:
            os.remove(stamp)                         # 写到一半出事：没有 stamp，下次整库重做
            with open(dst, 'r+b') as f:
                for no in sorted(plain):
                    f.seek((no - 1) * PAGE)
                    f.write(plain[no])
                f.truncate(pages * PAGE)
        now = time.time()
        if now - _checked.setdefault(dst, now) > CHECK_EVERY:
            lock.execute('COMMIT')
            if not db._check_merged(dst):
                with contextlib.suppress(OSError):
                    os.remove(stamp)
                raise _No('整库校验没过')
            _checked[dst] = now
        _write_stamp(stamp, old[0], sig, salt)
        STATS['pages'] += len(new)
        return True
    finally:
        lock.close()


def _connect(W, dst):
    conn = sqlite3.connect('file:%s?mode=ro' % dst, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.text_factory = W._sqlite_text_factory
    return conn


def _poll(W, orig, li):
    """监听每秒一次。水位、分派都用 wechatauto 原来的，这里只决定要不要查、查哪几个分片。"""
    db = li.db
    if getattr(li, '_discover_new', False) or not hasattr(db, '_message_dbs'):
        return orig(li)
    now, users = time.monotonic(), tuple(sorted(li._callbacks))
    sig = {rel: _stat(db, rel) for rel in db._message_dbs()}
    st = li.__dict__.setdefault('_fast', {'seen': {}, 'users': None, 'at': 0.0})
    if users != st['users'] or now - st['at'] > SWEEP:
        st.update(seen={}, users=users, at=now)
    todo = {rel for rel, s in sig.items() if st['seen'].get(rel) != s}
    if not todo:
        STATS['skipped'] += 1
        return None
    STATS['polled'] += 1
    _here.only, _here.stale, _here.many = todo, False, False
    try:
        orig(li)
    finally:
        _here.only = None
    if _here.stale or _here.many:                    # 用了旧副本、一次没取完：下一秒接着查
        return None
    for rel in todo:
        s = _read_stamp(os.path.join(db.workdir, rel.replace(os.sep, '__')) + '.stamp')
        if s is not None and s[1] == sig[rel]:
            st['seen'][rel] = sig[rel]
    return None


def gate(db, st, run, clock=time.monotonic):
    """防撤回每两秒把每个聊天重读一遍（v2026.12.23.7 量到占机器人三成多 CPU）：库没变就不读，变了只读变的分片，SWEEP 秒全看一遍兜底。
    st 由调用的留着（一个 dict）；run() 真去读。返回 run 的结果，没读返回 0。"""
    if not hasattr(db, '_message_dbs'):
        return run()
    now = clock()
    sig = {rel: _stat(db, rel) for rel in db._message_dbs()}
    if now - st.get('at', -SWEEP) >= SWEEP:
        st.update(at=now, seen={})
    todo = {rel for rel, s in sig.items() if st['seen'].get(rel) != s}
    if not todo:
        return 0
    _here.only, _here.stale = todo, False
    try:
        got = run()
    finally:
        _here.only = None
    if not _here.stale:                              # 用了旧副本：下一轮再读
        for rel in todo:
            s = _read_stamp(os.path.join(db.workdir, rel.replace(os.sep, '__')) + '.stamp')
            if s is not None and s[1] == sig[rel]:
                st['seen'][rel] = sig[rel]
    return got


def install():
    """换掉 wechatauto 的三处。装过就不再装；wechatauto 换了版本、对不上就不装，照旧能用。"""
    try:
        from wechatauto import db as W
        if getattr(W, '_wb_fast', False):
            return True
        if (W.PAGE_SZ, W.RESERVE_SZ, W.WeChatDB.WAL_HEADER_SZ, W.WeChatDB.WAL_FRAME_SZ) != (PAGE, TAIL, WAL_HEAD, FRAME) or W.STAMP_VERSION not in (3, 4):
            raise ValueError('wechatauto 的库格式变了')
        page_, open_, list_, poll_, new_ = (W._decrypt_page, W.WeChatDB._open_unlocked, W.WeChatDB._message_dbs, W.Listener._poll_once,
                                            W.WeChatDB.get_new_messages)
    except Exception as e:
        log.warning('读库加速没装上，照旧用原来的办法：%s', e)
        return False

    def _decrypt_page(key, page, no):
        """保留区留着加密页的 IV + HMAC，以后比得出哪页变了；副本改成普通模式（不是 WAL），锁才管用。"""
        out = page_(key, page, no)
        if len(key) != 32 or len(page) != PAGE or len(out) != PAGE:
            return out
        if no == 1:
            out = out[:18] + b'\x01\x01' + out[20:]
        return out[:PAGE - TAIL] + page[PAGE - TAIL:]

    def _open_unlocked(self, rel):
        key = self._keys.get(rel)
        if key is None:
            return open_(self, rel)
        dst = os.path.join(self.workdir, rel.replace(os.sep, '__'))
        try:
            s = _read_stamp(dst + '.stamp')
            if s is not None and s[0] == W.STAMP_VERSION and s[1] == _stat(self, rel) and os.path.exists(dst):
                STATS['same'] += 1
            else:
                _patch(W, self, rel, key, dst)
                STATS['patched'] += 1
            return _connect(W, dst)
        except (_No, OSError, sqlite3.Error, struct.error) as e:
            STATS['full'] += 1
            log.debug('%s 整库重做：%s', rel, e)
        return open_(self, rel)

    def _message_dbs(self):
        got, only = list_(self), getattr(_here, 'only', None)
        return got if only is None else [r for r in got if r in only]

    def get_new_messages(self, user, since_seq=0, limit=200):
        got = new_(self, user, since_seq, limit)
        if limit and len(got) >= limit:
            _here.many = True
        return got

    try:
        # 1.3.0.12 自己也有一套读 WAL 的：每次复制整个库、整库校验，比这里慢；它还会改第 1 页的页数，和这里的比对撞车。
        # 关掉它，整库重做时走原来的合并。没提交的、上一代剩下的，_read_wal 本来就不要。
        from wechatauto import wal_fastpath
        wal_fastpath.scan_committed_ex = lambda *a, **k: None
    except ImportError:
        pass
    W._decrypt_page = _decrypt_page
    W.WeChatDB._open_unlocked = _open_unlocked
    W.WeChatDB._message_dbs = _message_dbs
    W.WeChatDB.get_new_messages = get_new_messages
    W.Listener._poll_once = lambda self: _poll(W, poll_, self)
    W._wb_fast = True
    return True