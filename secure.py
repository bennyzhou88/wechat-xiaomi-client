# -*- coding: utf-8 -*-
"""
Client S（保密版被控端）的钥匙。

* 第一次用：随机生成一把钥匙（32 字节），和这台电脑上登录的微信号绑在一起，用 Windows 自带的加密（DPAPI，只有这个 Windows 用户解得开）
  存在 secure.bin。以后这台电脑登录的不是这个微信，就不交钥匙，网页也打不开。
* 交钥匙：连着主控时，每分钟把钥匙交一次给主控，主控拿它解开放在那边的数据；断了、不交了，主控就锁回去。
  交的时候先向主控要一个临时公钥，钥匙用它加密再发（线路上看不到钥匙）。
* 钥匙丢了（电脑坏了、重装系统、换 Windows 用户），主控上的数据谁都解不开。所以要备份：
    python secure.py backup            备份（要设一个密码，备份文件自己保管好）
    python secure.py restore 文件       用备份恢复
    python secure.py on / off          开 / 关 Client S（写进 config.json 的 secure）
"""
import base64
import ctypes
import getpass
import json
import os
import secrets
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FILE = 'secure.bin'
BACKUP_FORMAT = 'wbs1'
BACKUP_ITERS = 400000
LABEL = 'client S · 保密'


# ---------------------------------------------------------------- Windows 自带的加密
class _Blob(ctypes.Structure):
    _fields_ = [('n', ctypes.c_uint32), ('p', ctypes.POINTER(ctypes.c_char))]


def _dpapi(data, seal):
    if os.name != 'nt':
        raise RuntimeError('只能在 Windows 上用')
    crypt, kernel = ctypes.windll.crypt32, ctypes.windll.kernel32
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    buf, out = ctypes.create_string_buffer(data, len(data)), _Blob()
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    f = crypt.CryptProtectData if seal else crypt.CryptUnprotectData
    if not f(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):      # 1 = 不弹窗
        raise RuntimeError('钥匙文件打不开（换了 Windows 用户？要用备份恢复）')
    try:
        return ctypes.string_at(out.p, out.n)
    finally:
        kernel.LocalFree(ctypes.cast(out.p, ctypes.c_void_p))


class Secure:
    def __init__(self, folder=HERE, seal=None):
        self.path = os.path.join(folder, FILE)
        self._seal = seal or (lambda b: _dpapi(b, True))
        self._unseal = (lambda b: _dpapi(b, False)) if seal is None else (lambda b: b)
        self.error = ''

    def _read(self):
        try:
            with open(self.path, 'rb') as f:
                raw = f.read()
        except FileNotFoundError:
            return None
        d = json.loads(self._unseal(raw))
        return {'key': base64.b64decode(d['key']), 'wxid': d['wxid'], 'made': d.get('made')}

    def _write(self, d):
        raw = json.dumps({'key': base64.b64encode(d['key']).decode(), 'wxid': d['wxid'], 'made': d.get('made')}).encode()
        with open(self.path + '.tmp', 'wb') as f:
            f.write(self._seal(raw))
        os.replace(self.path + '.tmp', self.path)

    def bound(self):
        """绑定的微信号；还没有钥匙 → ''。"""
        try:
            d = self._read()
        except Exception as e:
            self.error = str(e)
            return ''
        return d['wxid'] if d else ''

    def key_for(self, wxid):
        """这台电脑登录的是 wxid：对得上给钥匙；还没有钥匙就生成一把、绑上它；对不上 → None。"""
        wxid = str(wxid or '')
        if not wxid:
            return None
        try:
            d = self._read()
        except Exception as e:
            self.error = str(e)
            return None
        if d is None:
            d = {'key': secrets.token_bytes(32), 'wxid': wxid, 'made': time.time()}
            self._write(d)
        if d['wxid'] != wxid:
            return None
        self.error = ''
        return d['key']

    # ------------------------------------------------------------ 备份
    def backup(self, password):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        d = self._read()
        if d is None:
            raise RuntimeError('还没有钥匙（Client S 连上主控、登录了微信以后才有）')
        if len(password) < 8:
            raise RuntimeError('密码至少 8 位')
        salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
        payload = json.dumps({'key': base64.b64encode(d['key']).decode(), 'wxid': d['wxid'], 'made': d.get('made')}).encode()
        ct = AESGCM(_derive(password, salt, BACKUP_ITERS)).encrypt(nonce, payload, BACKUP_FORMAT.encode())
        return json.dumps({'format': BACKUP_FORMAT, 'iters': BACKUP_ITERS, 'salt': salt.hex(), 'nonce': nonce.hex(),
                           'data': base64.b64encode(ct).decode()}, indent=1)

    def restore(self, text, password, force=False):
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        b = json.loads(text)
        if b.get('format') != BACKUP_FORMAT:
            raise RuntimeError('不是 Client S 的钥匙备份')
        try:
            raw = AESGCM(_derive(password, bytes.fromhex(b['salt']), int(b['iters']))).decrypt(
                bytes.fromhex(b['nonce']), base64.b64decode(b['data']), BACKUP_FORMAT.encode())
        except InvalidTag:
            raise RuntimeError('密码不对，或者备份文件坏了')
        d = json.loads(raw)
        d['key'] = base64.b64decode(d['key'])
        old = None
        try:
            old = self._read()
        except Exception:
            pass
        if old and old['key'] != d['key'] and not force:
            raise RuntimeError('这台电脑已经有另一把钥匙了；确定要换成备份里的，加 --force')
        self._write(d)
        return d['wxid']


def _derive(password, salt, iters):
    import hashlib
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iters, 32)


# ---------------------------------------------------------------- 交给主控时加密（和主控 vault.py 的 Transit 对上）
def box(pub_b64, key):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    eph = X25519PrivateKey.generate()
    ep = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    shared = eph.exchange(X25519PublicKey.from_public_bytes(base64.b64decode(pub_b64)))
    k = HKDF(algorithm=hashes.SHA256(), length=32, salt=ep, info=b'wb-vault-transit').derive(shared)
    nonce = secrets.token_bytes(12)
    return {'eph': base64.b64encode(ep).decode(), 'nonce': base64.b64encode(nonce).decode(),
            'ct': base64.b64encode(AESGCM(k).encrypt(nonce, key, b'wb-vault-key')).decode()}


def hand_over(ask, key):
    """把钥匙交给主控。ask(说明) → (说明, 内容) 或 None。返回主控的回答（dict）或 None。"""
    r = ask({'op': 'vault', 'step': 'hello'})
    if not r or not r[0].get('pub'):
        return None
    r = ask(dict({'op': 'vault'}, **box(r[0]['pub'], key)))
    return r[0] if r else None


# ---------------------------------------------------------------- 在黑窗口里用
def _config(change=None):
    p = os.path.join(HERE, 'config.json')
    cfg = {}
    if os.path.exists(p):
        with open(p, encoding='utf-8-sig') as f:
            cfg = json.load(f)
    if change is not None:
        cfg.update(change)
        with open(p + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(p + '.tmp', p)
    return cfg


def main(argv):
    s = Secure()
    what = argv[1] if len(argv) > 1 else ''
    if what == 'on':
        _config({'secure': True})
        print('Client S 已开启：重开被控端窗口后生效。第一次连上主控、登录了微信，就会生成钥匙；之后记得备份钥匙。')
    elif what == 'off':
        _config({'secure': False})
        print('Client S 已关闭（钥匙文件还在）。重开被控端窗口后生效。')
    elif what == 'backup':
        pw = getpass.getpass('给备份设一个密码（至少 8 位，输入时不显示）：')
        if pw != getpass.getpass('再输一次：'):
            print('两次不一样，没有备份。')
            return 1
        text = s.backup(pw)
        name = os.path.join(HERE, '钥匙备份-%s.wbs' % time.strftime('%Y%m%d-%H%M%S'))
        with open(name, 'w', encoding='utf-8') as f:
            f.write(text)
        print('已备份到：%s\n把它拷到 U 盘或者网盘，和密码分开放。这台电脑坏了、重装系统时，要用它恢复，不然主控上的数据谁都解不开。' % name)
    elif what == 'restore':
        path = argv[2] if len(argv) > 2 and not argv[2].startswith('--') else input('把备份文件（钥匙备份-….wbs）拖进这个窗口，按回车：').strip().strip('"')
        with open(path, encoding='utf-8') as f:
            text = f.read()
        wxid = s.restore(text, getpass.getpass('备份的密码：'), '--force' in argv)
        print('已恢复，绑定的微信：%s。重开被控端窗口后生效。' % (wxid[:4] + '…' if wxid else ''))
    else:
        cfg = _config()
        print('Client S：%s；钥匙：%s' % ('开着' if cfg.get('secure') else '关着', '有' if s.bound() else '还没有'))
        print(__doc__)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv))
    except Exception as e:
        print('出错了：%s' % e)
        sys.exit(1)
