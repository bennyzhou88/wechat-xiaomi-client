# -*- coding: utf-8 -*-
"""
内置直连（2026-12-21）：不装 Tailscale 也能从外地连回主控。

主控把 wxtunnel.exe 传过来（源码在主控库的 tools/wxtunnel），放在 tunnel/ 里；这里启动它，它在 127.0.0.1 开一个端口，
连进去就到主控，别处去不了。第一次要在浏览器里点一次同意，链接经状态报给主控，在主控的配置页上点。
主控做的安装包（new_client.py）里带着一张一次性的入网凭证 tunnel/key.txt，不用点同意；连进去一次就删，过了 set.json 的 until 也作废。
tunnel/identity 是这台电脑自己的身份（一台一个，别复制到别的电脑，两台用同一个会互相挤掉）。

连不上、断了：先走连接码里原来的地址，过一会儿再试内置的。用哪条由 agent.py 的 run() 问 url()。
"""
import collections
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit

log = logging.getLogger('tunnel')
FIRST_WAIT = 15               # 刚打开时最多等它这么久，等不到先走原来的路
COOL = (60, 600)              # 断了以后隔多久再试：从 60 秒起翻倍，最多 10 分钟
KEY_WAIT = 90                 # 带着凭证这么久还没进去：网络不通，或者凭证不能用了
STEADY = 300                  # 连着超过这么久，算它稳，下次断了重新从 60 秒算
LOGIN = re.compile(r'https://login\.tailscale\.com/[\w/.?=&%-]+')


def sign(token, raw):
    return hmac.new(str(token).encode(), b'tunnel\n' + raw.encode('utf-8'), hashlib.sha256).hexdigest()


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def master_of(urls):
    """连接码里主控的 Tailscale 地址 → '100.x.x.x:5600'；没有返回 ''。"""
    for u in urls:
        s = urlsplit(u)
        with contextlib.suppress(ValueError):
            ip = ipaddress.ip_address(s.hostname or '').packed
            if s.scheme == 'ws' and len(ip) == 4 and ip[0] == 100 and 64 <= ip[1] < 128:      # Tailscale 的地址都在这一段
                return '%s:%d' % (s.hostname, s.port or 80)
    return ''


class Tunnel:
    def __init__(self, here, urls, name, clock=time.monotonic):
        self.dir = os.path.join(here, 'tunnel')
        self.exe = os.path.join(self.dir, 'wxtunnel.exe')
        self.conf = os.path.join(self.dir, 'set.json')
        self.key_file = os.path.join(self.dir, 'key.txt')
        self.master, self.name, self.clock = master_of(urls), name, clock
        self._lock = threading.RLock()
        self._proc, self._gen = None, 0            # _gen：每次开、关加一，旧的线程看到变了就不管了
        self._cool, self._until, self._began = 0, 0, 0
        self.using = False                         # 现在和主控就是走的这条
        self._clear()

    def _clear(self):
        self.port, self.state, self.login, self.error = 0, '', '', ''
        self.pings = collections.deque(maxlen=60)  # [(有回音, 直连, 毫秒, 中转站)]

    # ------------------------------------------------------------ 设置
    def _read(self):
        try:
            with open(self.conf, encoding='utf-8') as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, **new):
        os.makedirs(self.dir, exist_ok=True)
        with open(self.conf + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(dict(self._read(), **new), f, ensure_ascii=False)
        os.replace(self.conf + '.tmp', self.conf)

    def on(self):
        return self._read().get('on') is True and os.path.isfile(self.exe)

    def install(self, token, run, raw, mac, path):
        """收主控传来的程序，核对过再换上、打开。path 空 = 这台已经有一样的，只是打开。不对抛 ValueError。"""
        if not self.master:
            raise ValueError('那台的连接码里没有主控的 Tailscale 地址，要重新复制一次连接码粘贴过去')
        if not hmac.compare_digest(str(mac), sign(token, raw)):
            raise ValueError('签名不对，没有收')
        m = json.loads(raw)
        if m.get('run') != run:
            raise ValueError('这是给上一次启动的，请再点一次')
        if path and sha(path) != m['sha'] or not path and self.have() != m['sha']:
            raise ValueError('传坏了，请再点一次')
        with self._lock:
            self.stop()
            if path:
                os.makedirs(self.dir, exist_ok=True)
                with open(path, 'rb') as a, open(self.exe + '.new', 'wb') as b:
                    b.write(a.read())
                for i in range(20):                # 刚关掉的那个可能还占着文件
                    try:
                        os.replace(self.exe + '.new', self.exe)
                        break
                    except PermissionError:
                        if i == 19:
                            raise
                        time.sleep(0.3)
            self._drop_key()                       # 主控上点的：改走点同意那条
            self._write(on=True, sha=m['sha'])
            self.start()
        return True

    def off(self):
        """关掉，身份留着，再打开不用重新授权。"""
        self._write(on=False)
        threading.Timer(1.5, self.stop).start()    # 先让「好了」传回主控，再断这条线
        return True

    def have(self):
        return self._read().get('sha') or '' if os.path.isfile(self.exe) else ''

    # ------------------------------------------------------------ 一次性的入网凭证
    def key(self):
        """安装包里带的凭证；没有、过期了、用掉了 → ''。"""
        try:
            with open(self.key_file, encoding='utf-8') as f:
                k = f.read().strip()
        except (OSError, ValueError):
            return ''
        if time.time() < float(self._read().get('until') or 0) and re.fullmatch(r'tskey-auth-[\w-]+', k):
            return k
        log.warning('这个安装包过期了（只能用一天），请回主控的「被控端」页重新做一个')
        self._drop_key()
        return ''

    def _drop_key(self):
        with contextlib.suppress(OSError):
            os.remove(self.key_file)

    def _slow(self, gen):
        """带着凭证一直没进去：说一声，它自己还在试。"""
        if self._gen == gen and self.state != 'up' and os.path.exists(self.key_file):
            self.error = '还没连进去：这台电脑的网络不通，或者安装包已经用过、过期了'
            log.warning('内置直连%s。等几分钟还不行，请回主控重新做一个安装包', self.error)

    # ------------------------------------------------------------ 开关
    def start(self):
        with self._lock:
            if self._proc is not None or not self.on() or not self.master:
                return
            self._gen += 1
            self._until = self._cool = 0
            self._clear()
            self._proc = True
            threading.Thread(target=self._keep, args=(self._gen,), name='tunnel', daemon=True).start()

    def stop(self):
        with self._lock:
            self._gen += 1
            p, self._proc = self._proc, None
            self._clear()
        self._end(p)

    @staticmethod
    def _end(p):
        if hasattr(p, 'stdin'):                    # 还没打开的时候是 None / True
            with contextlib.suppress(OSError):
                p.stdin.close()
            try:
                p.wait(6)
            except subprocess.TimeoutExpired:
                p.kill()

    def host(self):
        """在 Tailscale 里叫什么：只能用英文数字，中文名字的用电脑名。"""
        for n in (self.name, os.environ.get('COMPUTERNAME'), 'client'):
            s = str(n or '').lower()
            if s.isascii() and re.search('[a-z0-9]', s):
                return ('wxm-' + re.sub(r'[^a-z0-9]+', '-', s).strip('-'))[:50]

    def _spawn(self):
        env, key = {k: v for k, v in os.environ.items() if not k.upper().startswith(('TS_AUTH', 'TSNET_'))}, self.key()
        if key:                                    # 用环境变量给，不写在命令行上（别的程序看得到命令行）
            env['TS_AUTHKEY'] = key
            t = threading.Timer(KEY_WAIT, self._slow, (self._gen,))
            t.daemon = True
            t.start()
        return subprocess.Popen([self.exe, '-dir', self.dir, '-master', self.master, '-name', self.host()], cwd=self.dir, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

    def _keep(self, gen):
        """看着它：退出了就过一会儿再打开。"""
        wait = 5
        while self._gen == gen:
            t0, p = time.monotonic(), None
            try:
                p = self._spawn()
                with self._lock:
                    if self._gen != gen:
                        return self._end(p)
                    self._proc = p
                for line in p.stdout:
                    with contextlib.suppress(ValueError):
                        self._say(gen, json.loads(line.decode('utf-8', 'replace')))
                p.wait(10)
            except Exception as e:                 # 被杀毒软件删了、拦了
                self._say(gen, {'t': 'error', 'error': '打不开：%s' % e})
                self._end(p)
            if self._gen != gen:
                return
            self.port = 0
            log.warning('内置直连的程序退出了%s，过 %d 秒再打开', '（%s）' % self.error if self.error else '', wait)
            wait = 5 if time.monotonic() - t0 > STEADY else min(wait * 2, 120)
            end = time.monotonic() + wait
            while self._gen == gen and time.monotonic() < end:
                time.sleep(0.5)

    def _say(self, gen, d):
        """它报来的一行。"""
        if self._gen != gen or not isinstance(d, dict):
            return
        t = d.get('t')
        if t == 'state':
            self.state = str(d.get('state') or '')
            m = LOGIN.fullmatch(str(d.get('url') or ''))
            if m and not self.login:
                log.info('内置直连要授权一次，到主控的配置页「被控端」里点同意')
            self.login = m.group(0) if m else ''
        elif t == 'up':
            self.state, self.login, self.error = 'up', '', ''
            self._drop_key()                       # 用掉了，身份已经存下
        elif t == 'listen':
            self.port = int(d.get('port') or 0)
            log.info('内置直连准备好了')
        elif t == 'ping':
            self.pings.append((bool(d.get('ok')), bool(d.get('direct')), float(d.get('ms') or 0), str(d.get('relay') or '')))
        elif t == 'down':
            self.state = str(d.get('state') or 'down')
        elif t in ('error', 'dial'):
            self.error = str(d.get('error') or '')[:200]

    # ------------------------------------------------------------ 给 agent.py
    def url(self):
        """这会儿能走内置的就给地址；没开、没准备好、刚断过 → ''。"""
        return 'ws://127.0.0.1:%d' % self.port if self.port and self.state == 'up' and self.clock() >= self._until else ''

    def wait_first(self, stop=lambda: False):
        """刚打开：等它准备好。要人点同意的不等。"""
        end = self.clock() + FIRST_WAIT
        while self._proc is not None and not self.port and not self.login and not self.error and self.clock() < end and not stop():
            time.sleep(0.2)

    def begun(self):
        self.using, self._began = True, self.clock()

    def ended(self):
        """走内置的断了（或没连成）：先用原来的路，过一会儿再试。"""
        if self.using and self.clock() - self._began > STEADY:
            self._cool = 0
        self.using = False
        self._cool = min(max(self._cool * 2, COOL[0]), COOL[1])
        self._until = self.clock() + self._cool

    def better(self):
        """现在走的是原来的路，内置的已经连着三次探到是直连：可以换过去了。"""
        last = list(self.pings)[-3:]
        return not self.using and bool(self.url()) and len(last) == 3 and all(ok and direct for ok, direct, _, _ in last)

    def view(self):
        """报给主控看的。"""
        p = list(self.pings)
        good = [x for x in p if x[0]]
        why = '' if self.master else '连接码里没有主控的 Tailscale 地址'
        return {'on': self.on(), 'sha': self.have(), 'why': why, 'state': self.state, 'login': self.login, 'error': self.error, 'using': self.using,
                'of': len(p), 'lost': len(p) - len(good), 'direct': bool(good and good[-1][1]), 'relay': good[-1][3] if good else '',
                'ms': round(sorted(x[2] for x in good)[len(good) // 2]) if good else None}
