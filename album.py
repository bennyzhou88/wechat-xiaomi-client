# -*- coding: utf-8 -*-
"""
日记相册放在被控端这台（2026-12-18，省流量）：聊天里的照片从本机微信解出来存在 album/ 下，不传给主控。
主控只记「哪张照片存在这台的哪个名字下」（名字前面加 client:）。
* 这台的网页看日记照片：直接从这里读（web.py）。
* 主控那边要看：经连接要，默认只给缩略图。
"""
import hashlib
import os
import re
import shutil
import struct
import time
from urllib.parse import urlparse

DIR = 'album'
THUMB = 240
_EXT = {b'\xff\xd8\xff': '.jpg', b'\x89PNG': '.png', b'GIF8': '.gif'}


_HOST = re.compile(r'(^|\.)(qpic\.cn|tc\.qq\.com|video\.qq\.com)$')


def _ext(path):
    try:
        with open(path, 'rb') as f:
            head = f.read(12)
    except OSError:
        return ''
    return _sniff(head)


def _sniff(head):
    for sig, ext in _EXT.items():
        if head.startswith(sig):
            return ext
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return '.webp'
    return ''


MISSED = {}                            # 这次打开以来没存成的照片：{原因: 张数}（体检里看）


def missed():
    return '；'.join('%s %d 张' % x for x in sorted(MISSED.items(), key=lambda x: -x[1])) or '没有'


class Album:
    def __init__(self, here):
        self.dir = os.path.join(here, DIR)

    def keep(self, media, chat, shard, local_id, t, tmp):
        """从本机微信解出这张图存起来，返回名字（年-月/编号.jpg）；电脑上没有这张图返回 ''。"""
        name = self._name(chat, shard, local_id, t)
        for ext in ('.jpg', '.png', '.gif', '.webp'):
            if os.path.isfile(os.path.join(self.dir, *(name + ext).split('/'))):
                return name + ext                  # 存过了
        p = media.image(chat, shard, local_id, tmp)
        if not p:
            self._miss(getattr(media, 'why', '') or '没取到')
            return ''
        try:
            ext = _ext(p)
            if not ext:
                self._miss('解出来不是图片')
                return ''
            full = os.path.join(self.dir, *(name + ext).split('/'))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            shutil.copyfile(p, full)
            try:
                os.utime(full, (int(t), int(t)))
            except (OSError, ValueError):
                pass
            return name + ext
        finally:
            try:
                os.remove(p)
            except OSError:
                pass

    @staticmethod
    def _miss(why):
        MISSED[why] = MISSED.get(why, 0) + 1

    @staticmethod
    def _name(chat, shard, local_id, t):
        key = hashlib.sha1(('%s|%s' % (chat, shard)).encode('utf-8')).hexdigest()[:10]
        return Album._named(t, '%s_%d' % (key, int(local_id)))

    @staticmethod
    def _named(t, tag):
        lt = time.localtime(int(t or 0))
        tag = re.sub(r'[^\w-]+', '_', str(tag))[:40] or 'x'
        return '%s/%s_%s' % (time.strftime('%Y-%m', lt), time.strftime('%d%H%M%S', lt), tag)

    def _store(self, data, t, tag):
        ext = _sniff(data[:12])
        if not ext:
            return ''
        name = self._named(t, tag) + ext
        full = os.path.join(self.dir, *name.split('/'))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full + '.part', 'wb') as f:
            f.write(data)
        os.replace(full + '.part', full)
        try:
            os.utime(full, (int(t), int(t)))
        except (OSError, ValueError):
            pass
        return name

    def put(self, path, t, tag):
        """主控传来的照片（以前存在主控那边的，挪过来）；存了返回名字。"""
        for ext in ('.jpg', '.png', '.gif', '.webp'):
            name = self._named(t, tag) + ext
            if os.path.isfile(os.path.join(self.dir, *name.split('/'))):
                return name
        with open(path, 'rb') as f:
            data = f.read()
        return self._store(data, t, tag)

    def fetch(self, m, t, tag, get=None):
        """朋友圈的一张图：这台自己从腾讯的服务器下（必要时解密），存起来返回名字；拿不到返回 ''。"""
        for ext in ('.jpg', '.png', '.gif', '.webp'):
            name = self._named(t, tag) + ext
            if os.path.isfile(os.path.join(self.dir, *name.split('/'))):
                return name
        if not _HOST.search((urlparse(str(m.get('url') or '')).hostname or '').lower()):
            return ''
        if get is None:
            import requests
            get = requests.get
        params = {'token': m['token'], 'idx': m.get('idx') or '1'} if m.get('token') else {}
        url = urlparse(m['url'])
        r = get(url._replace(scheme='https').geturl() if params else url.geturl(), params=params,
                headers={'User-Agent': 'Mozilla/5.0'}, timeout=30, allow_redirects=False)
        if r.status_code != 200 or not r.content or len(r.content) > 40 * 1024 * 1024:
            return ''
        data = r.content
        if r.headers.get('X-Enc') == '1' and m.get('key'):
            data = unlock(data, m['key'])
        return self._store(data, t, tag)

    def file(self, name):
        """只认相册里的图片文件。"""
        name = str(name or '')
        if not re.fullmatch(r'\d{4}-\d{2}/[\w-]+\.(jpg|png|gif|webp)', name, re.A):
            return None
        full = os.path.realpath(os.path.join(self.dir, *name.split('/')))
        if not full.startswith(os.path.realpath(self.dir) + os.sep) or not os.path.isfile(full):
            return None
        return full

    def get(self, name, small=False):
        """看照片：small = 缩略图（长边 240，jpg）。没有返回 None。"""
        full = self.file(name)
        if not full or not small:
            return full
        d = os.path.join(self.dir, '.thumbs')
        out = os.path.join(d, hashlib.md5(name.encode('utf-8')).hexdigest() + '.jpg')
        if os.path.isfile(out):
            return out
        try:
            from PIL import Image, ImageOps
        except ImportError:
            return full
        os.makedirs(d, exist_ok=True)
        with Image.open(full) as im:
            pic = ImageOps.exif_transpose(im).convert('RGB')
        pic.thumbnail((THUMB, THUMB))
        tmp = '%s.%s' % (out, os.urandom(4).hex())
        pic.save(tmp, 'JPEG', quality=80)
        os.replace(tmp, out)
        return out


# ---------------------------------------------------------------- 朋友圈图片解密（ISAAC-64 异或）
_M = (1 << 64) - 1


def _mix(a, b, c, d, e, f, g, h):
    a = (a - e) & _M; f ^= h >> 9; h = (h + a) & _M                  # noqa: E702
    b = (b - f) & _M; g ^= (a << 9) & _M; a = (a + b) & _M           # noqa: E702
    c = (c - g) & _M; h ^= b >> 23; b = (b + c) & _M                 # noqa: E702
    d = (d - h) & _M; a ^= (c << 15) & _M; c = (c + d) & _M          # noqa: E702
    e = (e - a) & _M; b ^= d >> 14; d = (d + e) & _M                 # noqa: E702
    f = (f - b) & _M; c ^= (e << 20) & _M; e = (e + f) & _M          # noqa: E702
    g = (g - c) & _M; d ^= f >> 17; f = (f + g) & _M                 # noqa: E702
    h = (h - d) & _M; e ^= (g << 14) & _M; g = (g + h) & _M          # noqa: E702
    return a, b, c, d, e, f, g, h


def _keystream(seed, size):
    r = [0] * 256
    r[0] = seed & _M
    v = (0x9e3779b97f4a7c13,) * 8
    for _ in range(4):
        v = _mix(*v)
    mm = [0] * 256
    for src in (r, mm):
        for i in range(0, 256, 8):
            v = _mix(*[(x + y) & _M for x, y in zip(v, src[i:i + 8])])
            mm[i:i + 8] = v
    a = b = c = 0
    out = bytearray()
    while len(out) < size:
        c = (c + 1) & _M
        b = (b + c) & _M
        block = [0] * 256
        for i in range(256):
            x, k = mm[i], i & 3
            if k == 0:
                t = ~(a ^ (a << 21)) & _M
            elif k == 1:
                t = a ^ (a >> 5)
            elif k == 2:
                t = a ^ ((a << 12) & _M)
            else:
                t = a ^ (a >> 33)
            a = (t + mm[(i + 128) & 255]) & _M
            y = mm[i] = (mm[(x >> 3) & 255] + a + b) & _M
            b = block[i] = (mm[(y >> 11) & 255] + x) & _M
        out += struct.pack('>256Q', *block[::-1])
    return bytes(out[:size])


def unlock(data, key):
    n = len(data)
    return (int.from_bytes(data, 'big') ^ int.from_bytes(_keystream(int(key), n), 'big')).to_bytes(n, 'big')
