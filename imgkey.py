# -*- coding: utf-8 -*-
"""图片密钥：只用硬盘上的图片文件算出来，不读微信内存（2026-12-14 用户定：读多了容易被封号）。

微信存在本机的图片（msg/attach/…/Img/*.dat）是加密的，密钥由一个 32 位的数（种子）得来：
  种子最低的一个字节 = 文件末尾用的异或值 —— 缩略图末尾一定是 FF D9，直接就能看出来；
  AES 密钥 = md5(种子 + 微信号) 的前 16 个字 —— 剩下 24 位（1600 多万种）挨个试，能把图片开头解成 JPEG 的就是。
每个号只要算一次（十几秒到一两分钟），由 wechat_accounts 存着，以后直接用。
微信自己的统计文件名里常常就写着种子（2026-12-19，办法来自 wechatauto 1.3.0.10）：先看那个（from_files），找不到再试。
试的时候另开一个低优先级的进程，不拖慢机器人；微信号从标准输入传进去，不出现在命令行里。
"""
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter

V2 = b'\x07\x08V2'
HIGH = 1 << 24              # 去掉最低一个字节后要试多少种
STEP = 1 << 16
WX_DIR = os.path.join(os.environ.get('APPDATA') or '', 'Tencent', 'xwechat')      # 微信放统计文件的地方


def samples(account_dir, limit=200):
    """最近的缩略图：(异或值, [最常见的几个开头密文块])；没有能用的返回 None。"""
    months = glob.glob(os.path.join(account_dir, 'msg', 'attach', '*', '*', 'Img'))
    months.sort(key=lambda p: os.path.basename(os.path.dirname(p)), reverse=True)      # 新的在前：搬过家的旧图可能是别的密钥
    got = []
    for d in months:
        for p in glob.glob(os.path.join(glob.escape(d), '*_t.dat')):
            try:
                with open(p, 'rb') as f:
                    data = f.read(31)
                    f.seek(-2, 2)
                    tail = f.read(2)
            except OSError:
                continue
            if data[:4] == V2 and len(data) == 31 and tail[0] ^ 0xFF == tail[1] ^ 0xD9:
                got.append((tail[0] ^ 0xFF, data[15:31]))
        if len(got) >= limit:
            break
    if not got:
        return None
    xor = Counter(x for x, _ in got).most_common(1)[0][0]
    return xor, [b for b, _ in Counter(b for x, b in got if x == xor).most_common(3)]


def is_jpeg(b):
    """解出来的头 16 字节是不是 JPEG 开头。只看前 3 字节会有碰巧对上的，多看几个。"""
    if b[:3] != b'\xff\xd8\xff':
        return False
    return (b[3] == 0xE0 and b[6:10] == b'JFIF') or (b[3] == 0xE1 and b[6:10] == b'Exif') or \
           (b[3] == 0xDB and b[4] == 0 and b[5] in (0x43, 0x84, 0xC5))


def _opens(seed, wxid, blocks):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = hashlib.md5(b'%d' % seed + wxid).hexdigest()[:16].encode()
    out = Cipher(algorithms.AES(key), modes.ECB()).decryptor().update(b''.join(blocks))
    return any(is_jpeg(out[i:i + 16]) for i in range(0, len(out), 16))


def check(seed, wxid, found):
    """这个种子能不能解开这些图片（found = samples 的结果）。"""
    xor, blocks = found
    return bool(seed) and seed & 0xFF == xor and _opens(seed, wxid.encode('utf-8'), blocks)


def _codes(account_dir):
    """微信统计文件 kvcomm/key_<种子>_….statistic 的名字里的数，新的在前。只看文件名，不打开。"""
    roots = [WX_DIR] + glob.glob(os.path.join(glob.escape(WX_DIR), '*')) + [account_dir, os.path.dirname(os.path.abspath(account_dir))]
    got = {}
    for root in roots:
        for rel in ('kvcomm', os.path.join('net', 'kvcomm'), os.path.join('ilink', 'kvcomm')):
            for p in glob.glob(os.path.join(glob.escape(root), rel, 'key_*.statistic')):
                m = re.match(r'key_(\d{1,10})_', os.path.basename(p))
                if m and 0 < int(m.group(1)) < 1 << 32:
                    try:
                        at = os.path.getmtime(p)
                    except OSError:
                        at = 0
                    got[int(m.group(1))] = max(at, got.get(int(m.group(1)), 0))
    return sorted(got, key=lambda n: -got[n])


def from_files(wxid, found, account_dir):
    """从微信的统计文件名里找种子，能解开本机图片的才算；没有返回 None。"""
    return next((n for n in _codes(account_dir) if check(n, wxid, found)), None)


def _try(job):
    lo, hi, xor, wxid, blocks = job
    return [s for s in ((i << 8) | xor for i in range(lo, hi)) if s and _opens(s, wxid, blocks)]


def find(wxid, found, timeout=900):
    """试出种子；没试出来返回 None。"""
    xor, blocks = found
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0)
    job = json.dumps({'wxid': wxid, 'xor': xor, 'blocks': [b.hex() for b in blocks]})
    r = subprocess.run([sys.executable, os.path.abspath(__file__)], input=job.encode('utf-8'),
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, creationflags=flags)
    try:
        seed = int(r.stdout.decode('ascii', 'ignore').strip() or 0)
    except ValueError:
        return None
    return seed if check(seed, wxid, found) else None


def main():
    from multiprocessing import Pool
    d = json.loads(sys.stdin.buffer.read().decode('utf-8'))
    wxid, blocks = d['wxid'].encode('utf-8'), [bytes.fromhex(b) for b in d['blocks']]
    jobs = ((i, min(i + STEP, HIGH), d['xor'], wxid, blocks) for i in range(0, HIGH, STEP))
    with Pool(max(1, (os.cpu_count() or 2) // 2)) as pool:
        for hit in pool.imap_unordered(_try, jobs):
            if hit:
                print(hit[0], flush=True)
                pool.terminate()
                return


if __name__ == '__main__':
    main()
