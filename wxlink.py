# -*- coding: utf-8 -*-
"""
主控和被控端之间怎么说话（两边共用，2026-12-11）。

    机器人 / 配置页（app） ──► 主控上的 hub ◄── 被控端（client，主动连过来，家里不用开端口转发）

* 连接是 WebSocket。双方先用「连接码」里的口令互相验明身份（口令本身不在网上传）。
* 一帧 = 16 字节 app 编号 + 1 字节种类 + 内容：J = 一条 json，F = 一块文件，H = hub 自己的通知。
  hub 只看 app 编号转发，不看内容。
* 调用按编号去重：连接断了重连后会把没等到结果的调用再问一遍，被控端做过的不会再做一次（不会重复发消息）。
* 收到的微信消息带序号，主控确认过才从被控端删掉，断线期间的会补上。
* 被控端本机网页（2026-12-17）：app 编号 = ZERO、种类 P，内容 = pack() 压缩过的一段说明 + 原样的内容；
  被控端问、hub 答，按 id 对上。只传数据，网页本身存在被控端那台。
"""
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import secrets
import shutil
import struct
import threading
import time
import zlib

logging.getLogger('websockets').setLevel(logging.WARNING)      # 每次连上断开都记一行，太吵

PROTO = 1
ZERO = bytes(16)                       # 不属于任何 app：被控端报自己的状态
CHUNK = 256 * 1024
PING_EVERY, PING_WAIT = 20, 90         # 隔多久问一声、多久没回音才算断了。两地之间绕中转时，图片排在心跳前面，
                                       # 20 秒等不到很常见（2026-12-18 实机：49 秒断一次，图片永远传不完），别改小
MAX_FILE = 500 * 1024 * 1024
MAX_FRAME = 96 * 1024 * 1024           # 一次翻几千条聊天记录的 json 可能有十几 MB
FIRST_FRAME = 64 * 1024                # 口令没对上之前只收这么大：以前谁都能让这边先吃下 96 MB（2026-12-23）


class LinkError(RuntimeError):
    """连接上的问题（没连上、等不到回应、口令不对）。"""


class Incomplete(LinkError):
    """传文件时换了连接，只收到半截：重新传一次就好。"""


def drop(ws):
    """关掉已经被新连接顶替的旧连接。对方没了时要等好几秒，不能让新连接跟着等。"""
    def close():
        with contextlib.suppress(Exception):
            ws.close()
    threading.Thread(target=close, name='wxlink-drop', daemon=True).start()


# ---------------------------------------------------------------- 连接码
def new_token():
    return secrets.token_urlsafe(24)


def make_code(urls, token):
    """给用户复制粘贴的一串：主控的地址（可以好几个，挨个试）+ 口令。"""
    raw = json.dumps({'u': list(urls), 't': token}, separators=(',', ':')).encode()
    return 'wxm1-' + base64.urlsafe_b64encode(raw).decode().rstrip('=')


def read_code(code):
    s = re.sub(r'\s+', '', str(code or ''))
    if not s.startswith('wxm1-'):
        raise ValueError('连接码不对：应该是 wxm1- 开头的一长串，回主控的配置页重新复制')
    s = s[5:]
    try:
        d = json.loads(base64.urlsafe_b64decode(s + '=' * (-len(s) % 4)))
        urls, token = [str(u) for u in d['u']], str(d['t'])
    except Exception:
        raise ValueError('连接码不完整，回主控的配置页重新复制一遍')
    if not urls or len(token) < 16 or not all(re.match(r'wss?://', u) for u in urls):
        raise ValueError('连接码不完整，回主控的配置页重新复制一遍')
    return urls, token


# ---------------------------------------------------------------- 验明身份
def _mac(token, *parts):
    return hmac.new(token.encode(), '\n'.join(str(p) for p in parts).encode(), hashlib.sha256).hexdigest()


def greet(ws, token, role, name='', app='', ver=''):
    """连过去的一方（被控端、app）。不对抛 LinkError。"""
    first = json.loads(ws.recv(timeout=15))
    mine = secrets.token_hex(16)
    me = {'proto': PROTO, 'role': role, 'name': name, 'app': app, 'ver': ver, 'nonce': mine}
    me['mac'] = _mac(token, 'in', PROTO, role, name, app, first['nonce'], mine)
    ws.send(json.dumps(me))
    back = json.loads(ws.recv(timeout=15))
    if not back.get('ok'):
        raise LinkError(back.get('why') or '主控不让连')
    if not hmac.compare_digest(str(back.get('mac')), _mac(token, 'out', first['nonce'], mine)):
        raise LinkError('对方不是真的主控（口令对不上），已断开')
    return back


def open_up(ws):
    """口令对上了：这条连接以后可以收大的。"""
    p = getattr(ws, 'protocol', None)
    for k in ('max_message_size', 'max_size'):         # websockets 新、旧版的名字
        if hasattr(p, k):
            setattr(p, k, MAX_FRAME)


WRONG = '口令不对，用主控配置页上最新的连接码'
AGAIN = '主控上这台已经有自己的口令了。这台重装过的话：到主控的「被控端」页，在这台后面点「允许重新连」'


def _pad(token, run, nonce):
    return hmac.new(token.encode(), ('key\n%s\n%s' % (run, nonce)).encode(), hashlib.sha256).digest()


def wrap_key(token, run, new):
    """主控发给被控端一把新口令：用现在这把加密、签名（局域网里这条线是明文的）。"""
    nonce = secrets.token_hex(16)
    raw = new.encode()
    if len(raw) != 32:
        raise ValueError('口令长度不对')
    body = bytes(a ^ b for a, b in zip(raw, _pad(token, run, nonce))).hex()
    return nonce, body, _mac(token, 'key', run, nonce, body)


def unwrap_key(token, run, nonce, body, mac):
    if not hmac.compare_digest(str(mac), _mac(token, 'key', run, nonce, body)):
        raise ValueError('签名不对，没有换口令')
    return bytes(a ^ b for a, b in zip(bytes.fromhex(body), _pad(token, run, nonce))).decode()


def welcome(ws, token):
    """hub 这一方。认不出来就告诉对方原因，返回 None。token 也可以是 token(对方报的身份) → 口令、或者几把都认的列表。
    对上的那把放在返回的 '_token' 里；token() 可以往身份里写 '_why'：不认时告诉对方的话。"""
    nonce = secrets.token_hex(16)
    ws.send(json.dumps({'proto': PROTO, 'nonce': nonce}))
    try:
        d = json.loads(ws.recv(timeout=15))
        assert isinstance(d, dict)
    except Exception:
        return None
    for k in ('_token', '_why'):
        d.pop(k, None)
    if callable(token):
        token = token(d) or ''
    said, hit = str(d.get('mac')).encode(), None
    for t in token if isinstance(token, (list, tuple)) else [token]:
        good = _mac(t, 'in', d.get('proto'), d.get('role'), d.get('name'), d.get('app'), nonce, d.get('nonce'))
        if t and hmac.compare_digest(said, good.encode()):
            hit = t
            break
    if hit is None:
        ws.send(json.dumps({'ok': False, 'why': d.get('_why') or WRONG}))
        return None
    if d.get('proto') != PROTO:
        ws.send(json.dumps({'ok': False, 'why': '两边的版本对不上，把旧的那边更新一下'}))
        return None
    open_up(ws)
    d['_token'] = hit
    ws.send(json.dumps({'ok': True, 'mac': _mac(hit, 'out', nonce, d['nonce'])}))
    return d


# ---------------------------------------------------------------- 东西怎么写成 json
class File(str):
    """要跟着一起传过去的文件（本机路径）。"""


class Tag:
    """特殊的对象（消息、聊天、发送结果）：写成 {标记: 内容}，对面的 decode hook 按标记还原。"""

    def __init__(self, tag, value):
        self.tag, self.value = tag, value


def sha_of(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


class Have:
    """对面手上有的文件（2026-12-18 省流量）：被控端传给主控的文件，被控端自己留一份（几天）；
    主控要把同一个文件传回去（比如转发原图）时只说指纹（$h），不再传一遍。对面说没有，就记下、整个再传。"""
    KEEP = 2 * 86400

    def __init__(self):
        self.seen, self.gone = {}, set()
        self._lock = threading.Lock()

    def add(self, path):
        with contextlib.suppress(OSError):
            if os.path.getsize(path) >= MIN_HAVE:
                with self._lock:
                    self.seen[sha_of(path)] = time.time()

    def miss(self, sha):
        with self._lock:
            self.gone.add(str(sha))

    def known(self, path):
        """这个文件对面有：返回指纹；没有返回 None。"""
        try:
            if os.path.getsize(path) < MIN_HAVE:
                return None
            sha = sha_of(path)
        except OSError:
            return None
        with self._lock:
            t = self.seen.get(sha)
            return sha if t and time.time() - t < self.KEEP and sha not in self.gone else None


MIN_HAVE = 8 * 1024                    # 小文件不值得


def encode(x, files, hook=None, known=None):
    """files：碰到的 File 放进来 [(编号, 路径, 大小)]；hook：特殊的对象交给它，返回 Tag，不认识返回 None。
    known(路径)：对面已经有这个文件时返回指纹，只传指纹（$h）。"""
    if isinstance(x, Tag):
        return {x.tag: encode(x.value, files, hook, known)}
    if isinstance(x, File):
        path = str(x)
        size = os.path.getsize(path)
        if size > MAX_FILE:
            raise LinkError('文件太大，传不了：%s（%d MB）' % (os.path.basename(path), size >> 20))
        sha = known(path) if known is not None else None
        if sha:
            return {'$h': [sha, os.path.basename(path), size]}
        fid = secrets.token_bytes(16)
        files.append((fid, path, size))
        return {'$f': [fid.hex(), os.path.basename(path), size]}
    if x is None or isinstance(x, (bool, int, float, str)):
        return x
    if isinstance(x, (bytes, bytearray, memoryview)):
        return {'$b': base64.b64encode(bytes(x)).decode()}
    if hook is not None:
        y = hook(x)
        if y is not None:
            return encode(y, files, hook, known)
    if isinstance(x, dict):
        if all(isinstance(k, str) and not k.startswith('$') for k in x):
            return {k: encode(v, files, hook, known) for k, v in x.items()}
        return {'$d': [[encode(k, files, hook, known), encode(v, files, hook, known)] for k, v in x.items()]}
    if isinstance(x, tuple):
        return {'$t': [encode(v, files, hook, known) for v in x]}
    if isinstance(x, (set, frozenset)):
        return {'$s': [encode(v, files, hook, known) for v in x]}
    if isinstance(x, list):
        return [encode(v, files, hook, known) for v in x]
    return str(x)


def decode(x, take_file=None, hook=None, take_have=None):
    """take_file(编号, 名字, 大小) → 本机路径；hook('$m' 这类标记, 内容) → 对象；take_have(指纹, 名字, 大小) → 本机路径。"""
    if isinstance(x, list):
        return [decode(v, take_file, hook, take_have) for v in x]
    if not isinstance(x, dict):
        return x
    if len(x) == 1:
        k, v = next(iter(x.items()))
        if k == '$b':
            return base64.b64decode(v)
        if k == '$t':
            return tuple(decode(i, take_file, hook, take_have) for i in v)
        if k == '$s':
            return {decode(i, take_file, hook, take_have) for i in v}
        if k == '$d':
            return {decode(a, take_file, hook, take_have): decode(b, take_file, hook, take_have) for a, b in v}
        if k == '$f':
            return take_file(*v)
        if k == '$h':
            if take_have is None:
                raise Incomplete('缺文件 %s' % v[0])
            return take_have(*v)
        if k.startswith('$'):
            return hook(k, decode(v, take_file, hook, take_have))
    return {k: decode(v, take_file, hook, take_have) for k, v in x.items()}


class Cache:
    """被控端：传给主控的文件自己留一份（KEEP 秒、最多 LIMIT 字节），主控传回 $h 时从这里拿。"""
    KEEP, LIMIT = 3 * 86400, 1024 ** 3

    def __init__(self, folder):
        self.folder = folder

    def put(self, path):
        with contextlib.suppress(OSError):
            if not MIN_HAVE <= os.path.getsize(path) <= MAX_FILE:
                return
            dst = os.path.join(self.folder, sha_of(path))
            if not os.path.exists(dst):
                os.makedirs(self.folder, exist_ok=True)
                shutil.copyfile(path, dst + '.part')
                os.replace(dst + '.part', dst)
            else:
                os.utime(dst)

    def take(self, sha, name, folder):
        """有就复制一份到 folder/name；没有抛 Incomplete（主控会整个再传）。"""
        src = os.path.join(self.folder, str(sha))
        if not re.fullmatch(r'[0-9a-f]{64}', str(sha)) or not os.path.isfile(src):
            raise Incomplete('缺文件 %s' % sha)
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '_', str(name)).strip(' .')[-150:] or 'file'
        os.makedirs(folder, exist_ok=True)
        dst = os.path.join(folder, name)
        shutil.copyfile(src, dst)
        return dst

    def tidy(self):
        try:
            fs = [(e.stat().st_mtime, e.stat().st_size, e.path) for e in os.scandir(self.folder) if e.is_file()]
        except OSError:
            return
        fs.sort(reverse=True)
        total = 0
        for t, n, p in fs:
            total += n
            if time.time() - t > self.KEEP or total > self.LIMIT:
                with contextlib.suppress(OSError):
                    os.remove(p)


# ---------------------------------------------------------------- 收发
class Inbox:
    """对方传来的文件先放这里：<folder>/<编号>/<原来的名字>。"""

    def __init__(self, folder):
        self.folder = folder
        self._open = {}
        self._lock = threading.Lock()

    def _part(self, fid):
        return os.path.join(self.folder, fid + '.part')

    def chunk(self, data):
        fid = bytes(data[:16]).hex()
        with self._lock:
            f = self._open.get(fid)
            if f is None:
                os.makedirs(self.folder, exist_ok=True)
                f = self._open[fid] = open(self._part(fid), 'wb')
            f.write(data[16:])
            if f.tell() > MAX_FILE + CHUNK:
                raise LinkError('对方传来的文件太大')

    def take(self, fid, name, size):
        if not re.fullmatch(r'[0-9a-f]{32}', str(fid)):
            raise LinkError('文件编号不对')
        with self._lock:
            f = self._open.pop(fid, None)
        if f is not None:
            f.close()
        elif not size:
            os.makedirs(self.folder, exist_ok=True)
            open(self._part(fid), 'wb').close()
        if not os.path.isfile(self._part(fid)) or os.path.getsize(self._part(fid)) != size:
            raise Incomplete('文件没传完整：%s' % name)
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '_', str(name)).strip(' .')[-150:] or 'file'
        d = os.path.join(self.folder, fid)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        os.replace(self._part(fid), path)
        return path

    def drop(self):
        """连接断了：传到一半的不要了（重连后会重新传）。"""
        with self._lock:
            fs, self._open = self._open, {}
        for fid, f in fs.items():
            f.close()
            with contextlib.suppress(OSError):
                os.remove(self._part(fid))


ZIP = b'Z'                             # 压缩过的 J（被控端回的大答复，2026-12-18：跨网传十几 MB 的聊天记录要好几十秒，连接被当成断了）
ZIP_MIN = 16 * 1024


UNZIP_MAX = 256 * 1024 * 1024          # 解开后最多这么大：几 KB 的压缩内容能解成几个 G，把这边撑爆（2026-12-23）


def unzip(data, limit=UNZIP_MAX):
    """解压，超过 limit 就不要了。"""
    d = zlib.decompressobj()
    out = d.decompress(bytes(data), limit)
    if d.unconsumed_tail:
        raise LinkError('对方发来的内容解开后太大，没有收')
    return out


def json_of(kind, body):
    """J / Z 帧的内容 → json 的字节。"""
    return unzip(body) if kind == ZIP else bytes(body)


class Wire:
    """一条连接的发送端，可以几个线程同时用。zip：大的 json 压缩了发（只有被控端发给主控用；主控总比被控端新，认得）。"""

    def __init__(self, ws, zip=False, cache=None):
        """cache：被控端的 Cache，传出去的文件留一份。"""
        self.ws, self.zip, self.cache = ws, zip, cache
        self._lock = threading.Lock()
        self._later = None

    def post(self, app, obj):
        """收消息的线程用：排队发，不等。收的线程要是卡在发送上，两边可能互相等死。"""
        if self._later is None:
            self._later = queue.Queue()
            threading.Thread(target=self._post_loop, name='wxlink-post', daemon=True).start()
        self._later.put((app, obj))

    def _post_loop(self):
        while True:
            try:
                self.send(*self._later.get(timeout=60))
            except queue.Empty:
                if getattr(self.ws, 'close_code', None) is not None:
                    return
            except Exception:
                return                         # 连接断了，重连后会重新对一遍

    def raw(self, data):
        with self._lock:
            self.ws.send(data)

    def send(self, app, obj, hook=None, known=None):
        files = []
        body = json.dumps(encode(obj, files, hook, known), ensure_ascii=False, separators=(',', ':')).encode('utf-8', 'replace')
        if len(body) > MAX_FRAME - 64:
            raise LinkError('一次要传的内容太多（%d MB）' % (len(body) >> 20))
        for fid, path, size in files:              # 文件先走，提到它的那条 json 后走
            left = size
            with open(path, 'rb') as f:
                while left > 0:
                    b = f.read(min(CHUNK, left))
                    if not b:
                        raise LinkError('文件传到一半变短了：%s' % os.path.basename(path))
                    left -= len(b)
                    self.raw(app + b'F' + fid + b)
            if self.cache is not None:
                self.cache.put(path)
        if self.zip and len(body) > ZIP_MIN:
            self.raw(app + ZIP + zlib.compress(body, 6))
        else:
            self.raw(app + b'J' + body)


WEB = b'P'                             # 被控端本机网页的问和答（app 编号 = ZERO）


def pack(head, body=b''):
    """一段 json 说明 + 原样的内容，一起压缩。"""
    h = json.dumps(head, ensure_ascii=False, separators=(',', ':')).encode('utf-8', 'replace')
    return zlib.compress(struct.pack('>I', len(h)) + h + bytes(body or b''), 6)


def unpack(data):
    """pack 的反面 → (说明, 内容)。解开后超过 MAX_FRAME 的不要（防压缩炸弹）。"""
    d = zlib.decompressobj()
    raw = d.decompress(bytes(data), MAX_FRAME)
    if d.unconsumed_tail or len(raw) < 4:
        raise LinkError('收到看不懂的内容')
    n = struct.unpack('>I', raw[:4])[0]
    head = json.loads(raw[4:4 + n].decode('utf-8'))
    if not isinstance(head, dict):
        raise LinkError('收到看不懂的内容')
    return head, raw[4 + n:]


def split(frame):
    """一帧 → (app 编号, 种类, 内容)。"""
    if not isinstance(frame, (bytes, bytearray)) or len(frame) < 17:
        raise LinkError('收到看不懂的内容')
    return bytes(frame[:16]), bytes(frame[16:17]), memoryview(frame)[17:]


def put_into(path, folder, name=None):
    """把收到的文件挪进调用方给的文件夹；同名的会盖掉（和直接在本机取附件时一样）。"""
    if not folder:
        return path
    os.makedirs(folder, exist_ok=True)
    dst = os.path.join(folder, name or os.path.basename(path))
    shutil.move(path, dst)
    with contextlib.suppress(OSError):
        os.rmdir(os.path.dirname(path))
    return dst
