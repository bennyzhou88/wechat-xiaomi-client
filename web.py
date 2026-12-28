# -*- coding: utf-8 -*-
"""
被控端电脑上的网页（2026-12-17）：只许这台电脑自己打开（127.0.0.1），默认端口 5800；
一台电脑有几个被控端时，被占了就用后面的（5801…），记在 webcache/port.txt，「打开网页.bat」照它开（2026-12-19）。

* 网页本身（排版、按钮、脚本）第一次从主控取来，存在 webcache/ 里，以后直接用；主控换了新版或改了能看哪几页才重新取。
* 点按钮、存设置时只传数据：经已经连着主控的那条线，压缩了来回（wxlink.pack）。
* 不用密码（2026-12-19）：这台电脑上登录着绑定的微信就进得去，绑的是哪个由主控记着、核对；微信退出、换了号就进不去。
  主控没开、线断了，一律只说「验证失败」。能看哪几页也由主控定。
* 这里不存设置、聊天、Key，只存网页和看过的图片。
"""
import hashlib
import html
import http.cookies
import http.server
import json
import logging
import os
import secrets
import socketserver
import threading
import time
import urllib.parse
import zlib

import wxlink as L

log = logging.getLogger('web')

PORT = 5800
PORTS = 10                             # 被占了往后试几个
COOKIE = 'wbp'
WAIT = 60                              # 等主控回答最多几秒
MAX_BODY = 60 * 1024 * 1024
OPENING = 150                          # Client S：刚解开以后多少秒内，进不去就写「正在打开」，自己刷新
PW_IDLE = 12 * 3600                    # Client S：输过密码的浏览器多久没用要重新输
MAX_PICS = 3000                        # 看过的图片最多存几张
_PASS_HEADERS = ('content-type', 'content-disposition', 'x-wb-version', 'cache-control')


def app_name(secure=False):
    """这台上显示的名字（用户 2026-12-19 定的）：平常的叫微小秘，保密版叫微小秘S。"""
    return '微小秘S' if secure else '微小秘'


def brand(page, secure=False):
    """主控给的网页里标题写的是微小秘；保密版改成微小秘S。"""
    if not secure:
        return page
    for tag in ('<title>', '<h1>'):
        page = page.replace((tag + app_name()).encode(), (tag + app_name(True)).encode(), 1)
    return page


def login_page(name, bad=False, secure=False, why=''):
    """没认上微信时看到的页：写明为什么，可以再试、换微信。"""
    t = html.escape(name or '被控端') + ('<br>不用密码：这台电脑上登录着绑定的微信就能打开。' if not secure else '<br>先登录绑定的微信，再输密码。')
    if secure:
        t += '<br><span style="color:#b26a00">保密：你的数据在主控上是加密存放的，钥匙只在这台电脑上。</span>'
    note = '验证失败' + ('：' + why if why else '') if bad else ''
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>@APP@</title><style>body{margin:0;font-family:"Microsoft YaHei",sans-serif;background:#f5f6f7;'
            'display:flex;align-items:center;justify-content:center;height:100vh}form{background:#fff;padding:32px 36px;border-radius:12px;'
            'box-shadow:0 4px 24px rgba(0,0,0,.08);width:300px}h1{font-size:20px;margin:0 0 4px}'
            'p{color:#888;font-size:13px;margin:6px 0 18px}button{width:100%;padding:10px;font-size:15px;border:0;'
            'border-radius:8px;background:#07c160;color:#fff;cursor:pointer}.bad{color:#d93025;font-size:14px;margin:0 0 12px}</style></head>'
            '<body><form method="post" action="/__login"><h1>@APP@</h1><p>@T@</p>@BAD@'
            '<button type="submit">用微信验证，进入</button><p style="margin:14px 0 0;text-align:center"><a href="/__wechat" style="color:#07c160">选这台电脑上的微信</a></p></form></body></html>'
            ).replace('@APP@', app_name(secure)).replace('@T@', t).replace('@BAD@', '<div class="bad">%s</div>' % html.escape(note) if note else '').encode('utf-8')


_PW_LOOK = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">@META@<title>微小秘S</title>'
            '<style>body{margin:0;font-family:"Microsoft YaHei",sans-serif;background:#f5f5f5;display:flex;align-items:center;justify-content:center;min-height:100vh;color:#191919}'
            '.box{background:#fff;padding:30px 34px;border-radius:12px;width:330px}h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:16px 0 6px}'
            'p{color:#666;font-size:13.5px;line-height:1.7;margin:6px 0 14px}label{display:block;font-size:13.5px;margin:0 0 5px}'
            'input[type=password]{width:100%;box-sizing:border-box;padding:10px 12px;font-size:15px;border:1px solid #ddd;border-radius:8px;margin:0 0 12px}'
            'input:focus{outline:2px solid #07c160;border-color:#07c160}button{width:100%;padding:10px;font-size:15px;border:0;border-radius:8px;background:#07c160;color:#fff;cursor:pointer}'
            '.bad{color:#c0392b;font-size:14px;margin:0 0 12px}.warn{color:#a35b00}a{color:#576b95;font-size:13.5px}.foot{display:flex;justify-content:space-between;margin:16px 0 0}</style></head>'
            '<body><div class="box"><h1>微小秘S</h1><p>@WHO@</p>@BODY@</div></body></html>')


def password_page(kind, who='', note='', reset_at=0, back=False):
    """Client S 的密码页。kind：safe 密码和保密 / off 关掉保密 / left 关好了 / ask 登录 / set 第一次设 / reset 忘了重设 / restore 换了电脑找回 / nospare 以前没设过密码 / wait 正在解开。"""
    esc = html.escape
    pw = lambda name, label, auto: '<label for="%s">%s</label><input type="password" id="%s" name="%s" autocomplete="%s" maxlength="200" required%s>' % (    # noqa: E731
        name, label, name, name, auto, ' autofocus' if name != 'again' else '')
    foot = '<div class="foot">%s<a href="/__wechat">选微信</a></div>'
    rule = '至少 10 位，不能全是数字。'
    keep = '<p class="warn">密码只在这台电脑上核对，管主控的人看不到，也没法替你重设。<b>密码忘了、这台电脑又坏了，数据就谁都找不回来。</b>别用微信发给别人。</p>'
    form = lambda act, inner, btn: '<form method="post" action="/__pw"><input type="hidden" name="act" value="%s">%s<button type="submit">%s</button></form>' % (act, inner, btn)      # noqa: E731
    if kind == 'left':
        body = '<h2>保密已经关掉</h2><p>这台变回普通的微小秘，程序正在重启。大约半分钟后<a href="/">打开主页</a>，以后只认微信，不用输密码。</p>'
    elif kind == 'safe':
        body = ('<h2>密码和保密</h2><p>你不在线时，你的数据在主控上锁着，只有你能打开；你在线时，管主控的人看得到。</p>'
                '<p><a href="/__forgot">换一个密码</a></p><p><a href="/__off">关掉保密，变回普通的微小秘</a></p>' + foot % '<a href="/">回主页</a>')
    elif kind == 'off':
        body = ('<h2>关掉保密</h2><p class="warn">关掉以后，主控上的数据<b>不再加密</b>，你不在线时，管主控的人也能打开看。打开网页也不用密码了，只认微信。</p>'
                '<p>数据都留着，不会丢。以后想再开，双击「开启ClientS.bat」，再请管主控的人点一下「设成 Client S」。</p>@BAD@' +
                form('off', pw('password', '输密码确认', 'current-password'), '关掉保密') + foot % '<a href="/__safe">不关了</a>')
    elif kind == 'wait':
        body = '<h2>正在打开你的数据…</h2><p>大约要半分钟，这一页会自己刷新。</p>'
    elif kind == 'nospare':
        body = '<h2>这台电脑没有钥匙</h2><p>你的数据在主控上锁着。以前没设过密码，要用备份文件恢复：双击被控端文件夹里的「恢复保密钥匙.bat」。或者回到原来那台电脑，打开网页设好密码再来。</p>' + foot % ''
    elif kind == 'restore':
        body = '<h2>换了电脑？输密码找回</h2><p>微信对上了。输你以前设的密码，这台电脑就能用回原来的数据。</p>@BAD@' + form('restore', pw('password', '密码', 'current-password'), '找回') + foot % ''
    elif kind == 'set':
        body = '<h2>设一个密码</h2><p>以后打开这个网页，要登录着这个微信，再输密码。换电脑、重装系统也靠它找回数据。%s</p>%s@BAD@' % (rule, keep) + \
            form('set', pw('password', '新密码', 'new-password') + pw('again', '再输一次', 'new-password'), '设好，进入')
    elif kind == 'reset':
        body = '<h2>重设密码</h2><p>钥匙还在这台电脑上，微信也对得上，可以直接换一个新的，数据不会丢。%s</p>%s@BAD@' % (rule, keep) + \
            form('reset', pw('password', '新密码', 'new-password') + pw('again', '再输一次', 'new-password'), '换成新的，进入') + foot % '<a href="/">想起来了，回去登录</a>'
    else:
        body = ('@BAD@' + form('login', pw('password', '密码', 'current-password'), '进入') + foot % '<a href="/__forgot">忘了密码</a>' +
                ('<p style="margin:12px 0 0">密码是 %s 设的。不是你设的，就点「忘了密码」换掉。</p>' % time.strftime('%Y-%m-%d %H:%M', time.localtime(reset_at)) if reset_at else ''))
    return (_PW_LOOK.replace('@META@', '<meta http-equiv="refresh" content="6">' if kind == 'wait' else '').replace('@BODY@', body)
            .replace('@BAD@', '<div class="bad" role="alert">%s</div>' % esc(note) if note else '').replace('@WHO@', esc(who or '被控端'))).encode('utf-8')


def wechat_page(got, note='', who='', secure=False):
    """「选这台电脑上的微信」：这台开着的几个微信，点一个就用它（被控端会重启一下）。"""
    rows = ''
    for a in (got or {}).get('accounts') or []:
        name = html.escape(str(a.get('nickname') or a.get('label') or a.get('account') or ''))
        acc = html.escape(str(a.get('account') or ''), quote=True)
        on = a.get('selected') or a.get('using')
        rows += ('<form method="post" action="/__wechat" style="display:flex;align-items:center;justify-content:space-between;'
                 'border:1px solid #eee;border-radius:8px;padding:10px 12px;margin-bottom:8px"><span>%s%s</span>'
                 '<input type="hidden" name="account" value="%s">%s</form>'
                 % (name, ' <small>（正在用）</small>' if on else ' <small style="color:#888">（这台电脑上另一个微小秘在用）</small>' if a.get('taken') else '', acc,
                    '' if on or a.get('taken') else '<button type="submit" style="width:auto;padding:6px 14px">用这个</button>'))
    if not rows:
        rows = '<p>这台电脑上没找到开着的微信：先打开微信、登录好，再刷新这一页。</p>'
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>选微信 · 微小秘</title><style>body{margin:0;font-family:"Microsoft YaHei",sans-serif;background:#f5f6f7;'
            'display:flex;align-items:center;justify-content:center;min-height:100vh}.box{background:#fff;padding:28px 32px;border-radius:12px;'
            'box-shadow:0 4px 24px rgba(0,0,0,.08);width:380px}h1{font-size:20px;margin:0 0 6px}p{color:#888;font-size:13px}'
            'button{border:0;border-radius:8px;background:#07c160;color:#fff;cursor:pointer;font-size:14px}small{color:#07c160}'
            '.note{color:#07c160;font-size:14px}</style></head><body><div class="box"><h1>选这台电脑上的微信</h1>'
            '<p>给@WHO@换一个微信用，选了以后这边的程序会重启一下，十几秒后再刷新。想打开另一个微小秘的网页，不是在这里选：双击它自己文件夹里的「打开网页.bat」。</p>@NOTE@@ROWS@'
            '<p style="text-align:center;margin-top:16px">@SAFE@<a href="/" style="color:#07c160">回去</a></p></div></body></html>'
            ).replace('@SAFE@', '<a href="/__safe" style="color:#07c160">密码和保密</a>　' if secure else '').replace('@NOTE@', '<div class="note">%s</div>' % html.escape(note) if note else '').replace('@WHO@', '「%s」' % html.escape(who) if who else '微小秘').replace('@ROWS@', rows).encode('utf-8')


class Web:
    def __init__(self, agent, folder, port=PORT):
        self.agent, self.folder, self.port = agent, folder, int(port)
        self._wait = {}
        self._lock = threading.Lock()
        self._server = None
        self._in = {}                              # Client S：输过密码的浏览器 {记号的指纹: 上次用的时间}，只在内存里
        os.makedirs(os.path.join(folder, 'pics'), exist_ok=True)

    @property
    def cookie(self):
        """浏览器的登录记录不分端口：几个被控端要用不同的名字，不然登录一个就把另一个顶掉。"""
        return COOKIE if self.port == PORT else COOKIE + str(self.port)

    # ------------------------------------------------------------ Client S：输过密码没有
    def let_in(self):
        t, now = secrets.token_urlsafe(32), time.monotonic()
        with self._lock:
            self._in = {k: v for k, v in self._in.items() if now - v < PW_IDLE}
            self._in[hashlib.sha256(t.encode()).hexdigest()] = now
        return t

    def is_in(self, t):
        if not t:
            return False
        k, now = hashlib.sha256(t.encode()).hexdigest(), time.monotonic()
        with self._lock:
            if now - self._in.get(k, -PW_IDLE) >= PW_IDLE:
                self._in.pop(k, None)
                return False
            self._in[k] = now
            return True

    def all_out(self):
        with self._lock:
            self._in = {}

    def _ports(self):
        """先试上次用的，再从设置的端口往后试。"""
        want = list(range(self.port, min(self.port + PORTS, 65536)))
        try:
            with open(os.path.join(self.folder, 'port.txt'), encoding='ascii') as f:
                last = int(f.read().strip())
        except (OSError, ValueError):
            last = 0
        return sorted(want, key=lambda p: p != last)

    # ------------------------------------------------------------ 和主控说话
    def ask(self, head, body=b'', timeout=WAIT):
        """问主控 → (说明, 内容)；没连着、等不到 → None。"""
        w = self.agent.wire
        if w is None:
            return None
        rid = secrets.token_hex(8)
        slot = [threading.Event(), None]
        with self._lock:
            self._wait[rid] = slot
        try:
            w.raw(L.ZERO + L.WEB + L.pack(dict(head, id=rid), body))
            if not slot[0].wait(timeout):
                return None
            return slot[1]
        except Exception:
            return None
        finally:
            with self._lock:
                self._wait.pop(rid, None)

    def answer(self, data):
        """连接收到主控的回答（agent._frame 交过来）。"""
        try:
            head, body = L.unpack(data)
        except Exception:
            return
        with self._lock:
            slot = self._wait.get(head.get('id'))
        if slot is not None:
            slot[1] = (head, body)
            slot[0].set()

    # ------------------------------------------------------------ 存着的网页
    def _shell_path(self):
        return os.path.join(self.folder, 'shell.bin')

    def stamp(self):
        try:
            with open(os.path.join(self.folder, 'shell.json'), encoding='utf-8') as f:
                return str(json.load(f).get('stamp') or '')
        except (OSError, ValueError):
            return ''

    def keep_shell(self, stamp, body):
        if not stamp or not body:
            return
        with open(self._shell_path() + '.tmp', 'wb') as f:
            f.write(zlib.compress(bytes(body), 6))
        os.replace(self._shell_path() + '.tmp', self._shell_path())
        with open(os.path.join(self.folder, 'shell.json'), 'w', encoding='utf-8') as f:
            json.dump({'stamp': stamp, 'at': time.time()}, f)

    def shell(self):
        try:
            with open(self._shell_path(), 'rb') as f:
                return zlib.decompress(f.read())
        except (OSError, zlib.error):
            return None

    def _pic(self, path):
        return os.path.join(self.folder, 'pics', hashlib.sha1(path.encode('utf-8')).hexdigest())

    def pic(self, path):
        p = self._pic(path)
        try:
            with open(p + '.json', encoding='utf-8') as f:
                ctype = json.load(f)['type']
            with open(p, 'rb') as f:
                return ctype, f.read()
        except (OSError, ValueError, KeyError):
            return None

    def keep_pic(self, path, ctype, body):
        p = self._pic(path)
        try:
            with open(p, 'wb') as f:
                f.write(body)
            with open(p + '.json', 'w', encoding='utf-8') as f:
                json.dump({'type': ctype}, f)
            d = os.path.join(self.folder, 'pics')
            names = [n for n in os.listdir(d) if not n.endswith('.json')]
            if len(names) > MAX_PICS:              # 太多了：删最早的一半
                names.sort(key=lambda n: os.path.getmtime(os.path.join(d, n)))
                for n in names[:len(names) // 2]:
                    for x in (n, n + '.json'):
                        try:
                            os.remove(os.path.join(d, x))
                        except OSError:
                            pass
        except OSError:
            pass

    # ------------------------------------------------------------ 开关
    def start(self):
        if self.port <= 0:
            return False
        web = self

        class Handler(_Handler):
            pass
        Handler.web = web
        why = ''
        for port in self._ports():
            try:
                self._server = _Server(('127.0.0.1', port), Handler)
                break
            except OSError as e:
                why = e
        if self._server is None:
            log.warning('本机网页没开起来（端口 %s 起 %s 个都不行）：%s', self.port, PORTS, why)
            return False
        self.port = port
        try:
            with open(os.path.join(self.folder, 'port.txt'), 'w', encoding='ascii') as f:
                f.write('%d\n' % port)
        except OSError as e:
            log.warning('网页的端口没记下来：%s', e)
        threading.Thread(target=self._server.serve_forever, name='web', daemon=True).start()
        log.info('本机网页：http://127.0.0.1:%s/', self.port)
        return True

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


_TYPES = {'.jpg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif', '.webp': 'image/webp'}


def local_photo(path, here=None):
    """/diary_photo?p=client:名字：照片在这台的相册里（album.py）。不是这种的返回 None（照旧问主控）。"""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
    p = (q.get('p') or [''])[0]
    if not p.startswith('client:'):
        return None
    import album
    f = album.Album(here or os.path.dirname(os.path.abspath(__file__))).get(p[7:], bool(q.get('s')))
    if not f:
        return (404, b'', 'text/plain')
    with open(f, 'rb') as fh:
        return (200, fh.read(), _TYPES.get(os.path.splitext(f)[1].lower(), 'application/octet-stream'))


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False


class _Handler(http.server.BaseHTTPRequestHandler):
    web = None
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        self._go()

    def do_POST(self):
        self._go()

    def do_PUT(self):
        self._go()

    def do_DELETE(self):
        self._go()

    def _token(self):
        return self._cookie(self.web.cookie)

    def _cookie(self, name):
        try:
            c = http.cookies.SimpleCookie(self.headers.get('Cookie', ''))
            return c[name].value if name in c else ''
        except http.cookies.CookieError:
            return ''

    def _send(self, status, body, ctype='text/html; charset=utf-8', headers=None):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _login(self, bad, clear=False, why=''):
        h = {'Cache-Control': 'no-store'}
        if clear:
            h['Set-Cookie'] = '%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict' % self.web.cookie
        a = self.web.agent
        self._send(200, login_page(getattr(a, 'name', ''), bad, getattr(a, 'secure', None) is not None, why), headers=h)

    def _why(self):
        """这台电脑上的微信能不能放行：能 → ''，不能 → 原因。每个请求都看（agent 那边几秒核对一次），微信一退出就打不开了。"""
        a = self.web.agent
        if not a.wechat_now():
            return '这台电脑的微信没登录，或者还没接好'
        s = getattr(a, 'secure', None)
        if s is not None and not s.need and a.my_key() is None:      # Client S：要是绑定钥匙的那个（换了电脑、等着输密码的另算）
            return s.error or ('正在和主控核对，过几秒刷新' if s.empty() else '这台电脑没有登录绑定的微信')
        return ''

    # ------------------------------------------------------------ Client S 的密码
    def _pw_page(self, kind, note='', cookie=None):
        a = self.web.agent
        d = a.secure.pw() or {}
        h = {'Cache-Control': 'no-store'}
        if cookie is not None:
            h['Set-Cookie'] = cookie
        self._send(200, password_page(kind, getattr(a, 'name', ''), note, d.get('at') or 0), headers=h)

    def _gate(self):
        """要先过哪一关：restore / nospare / set / ask；都过了 → ''。"""
        s = self.web.agent.secure
        if s.need:
            return 'restore' if s.spare else 'nospare'
        if s.pw() is None:
            return 'set'
        return '' if self.web.is_in(self._cookie(self.web.cookie + 's')) else 'ask'

    def _password(self, body):
        """密码页交上来的。对了 → 发记号，回主页。密码不记日志、不传给主控。"""
        web, a = self.web, self.web.agent
        s = a.secure
        f = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode('utf-8', 'replace'), keep_blank_values=True).items()}
        act, pw, at = f.get('act'), f.get('password') or '', self._gate()
        page = {'login': 'ask', 'set': 'set', 'reset': 'reset', 'restore': 'restore', 'off': 'off'}.get(act)
        try:
            if act == 'login' and at in ('ask', ''):
                s.check_password(pw)
            elif act == 'off' and at == '':        # 要登录着，再输一遍密码
                s.check_password(pw)
                a.leave_secure()
                web.all_out()
                return self._pw_page('left')
            elif act == 'restore' and at == 'restore':
                s.recover(pw, a.my_wxid())
                a.vault_at = time.monotonic()
                log.info('用密码找回了保密钥匙')
            elif (act == 'set' and at == 'set') or (act == 'reset' and at in ('ask', '')):
                if pw != f.get('again'):
                    raise RuntimeError('两次输的不一样')
                s.set_password(pw)
                web.all_out()                      # 换了密码：别的浏览器都要重新输
                log.info('保密密码：%s', '设好了' if act == 'set' else '重设了')
            else:
                return self._pw_page(at or 'ask')
        except RuntimeError as e:
            return self._pw_page(page, str(e))
        a.vault_kick.set()                         # 马上去主控交一次（换了的那份也跟着送过去）
        self.send_response(303)
        self.send_header('Location', '/')
        self.send_header('Set-Cookie', '%ss=%s; Path=/; HttpOnly; SameSite=Strict' % (web.cookie, web.let_in()))
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _opening(self):
        """Client S：数据刚在主控解开，那一套还没起来（或者正在解）。"""
        a = self.web.agent
        at = getattr(a, 'vault_at', None)
        return getattr(a, 'secure', None) is not None and at is not None and time.monotonic() - at < OPENING

    def _enter(self):
        """认微信：主控核对这台接着的是不是绑定的那个。行 → 登录用的 cookie；不行 → None（已经回了登录页）。"""
        web = self.web
        r = web.ask({'op': 'wx', 'stamp': web.stamp()})
        if not r or not r[0].get('ok') or not r[0].get('token'):
            why = '要登录绑定的微信「%s」' % r[0]['wx'] if r and r[0].get('why') == 'wx' else ''
            if not why and self._opening():
                self._pw_page('wait')
                return None
            self._login(True, clear=True, why=why)
            return None
        web.keep_shell(r[0].get('stamp'), r[1])
        return '%s=%s; Path=/; HttpOnly; SameSite=Strict' % (web.cookie, r[0]['token'])

    def _page(self, cookie=''):
        page = self.web.shell()
        if page is None:
            return self._login(True, clear=True)
        h = {'Cache-Control': 'no-store'}
        if cookie:
            h['Set-Cookie'] = cookie
        return self._send(200, brand(page, getattr(self.web.agent, 'secure', None) is not None), headers=h)

    def _from_here(self):
        """只认这台浏览器直接打开的：别的网站借浏览器转过来的不理（登录不用密码，这一道不能少）。"""
        ok = ('127.0.0.1', 'localhost')
        if (urllib.parse.urlsplit('//' + self.headers.get('Host', '')).hostname or '') not in ok:
            return False
        o = self.headers.get('Origin')
        return o is None or (urllib.parse.urlsplit(o).hostname or '') in ok

    def _wechat(self, body):
        a = self.web.agent
        acc = getattr(a, 'accounts', None)
        if acc is None:
            return self._send(404, b'')
        note = ''
        if self.command == 'POST':
            want = (urllib.parse.parse_qs(body.decode('utf-8', 'replace')).get('account') or [''])[0].strip()
            names = [str(x.get('account') or '') for x in (acc.list().get('accounts') or []) if not x.get('taken')]
            if want and want in names:           # 只许选这台真开着的、没被另一个占着的
                acc.choose(want)
                log.info('这台电脑上的人自己选了微信')
                a.restart()
                note = '好了，正在换，十几秒后刷新这一页看看'
            else:
                note = '没找到这个微信，刷新再选'
        try:
            got = acc.list()
        except Exception as e:
            got, note = {}, note or '读不到这台的微信：%s' % e
        return self._send(200, wechat_page(got, note, getattr(a, 'name', ''), getattr(a, 'secure', None) is not None), headers={'Cache-Control': 'no-store'})

    def _body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if n > MAX_BODY:
            raise ValueError('太大')
        return self.rfile.read(n) if n > 0 else b''

    def _go(self):
        web = self.web
        path = self.path
        bare = urllib.parse.urlsplit(path).path
        token = self._token()
        try:
            body = self._body()
        except ValueError:
            return self._send(413, b'too large', 'text/plain')
        if not self._from_here():
            return self._send(403, b'')
        if bare == '/favicon.ico':
            return self._send(204, b'')
        if bare == '/__wechat':                  # 选这台的微信：只有坐在这台前才打得开（127.0.0.1），不用登录（没选好就登录不了）
            return self._wechat(body)
        why = self._why()
        if why:
            if bare in ('/', '/__login', '/__logout'):
                return self._login(True, clear=True, why=why)
            return self._send(401, b'{"error":"\\u9a8c\\u8bc1\\u5931\\u8d25"}', 'application/json', {'X-WB-Panel': 'auth'})
        if getattr(web.agent, 'secure', None) is not None:       # Client S：微信对上了，还要输密码
            if bare == '/__logout':
                web.all_out()
            elif bare == '/__pw' and self.command == 'POST':
                return self._password(body)
            else:
                at = self._gate()
                if at:
                    if bare == '/__forgot' and at == 'ask':
                        return self._pw_page('reset')
                    if bare in ('/', '/__login', '/__forgot', '/__pw', '/__safe', '/__off'):
                        return self._pw_page(at)
                    return self._send(401, b'{"error":"\\u9a8c\\u8bc1\\u5931\\u8d25"}', 'application/json', {'X-WB-Panel': 'auth'})
                if bare in ('/__forgot', '/__pw'):
                    return self._pw_page('reset')          # 登录着也能改密码
                if bare in ('/__safe', '/__off'):
                    return self._pw_page(bare[3:])
        if bare == '/__login' and self.command == 'POST':
            cookie = self._enter()
            if cookie is None:
                return
            self.send_response(303)
            self.send_header('Location', '/')
            self.send_header('Set-Cookie', cookie)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if bare == '/__logout':
            if token:
                web.ask({'op': 'logout', 'token': token}, timeout=5)
            return self._login(False, clear=True)
        if bare == '/' and self.command == 'GET':
            r = web.ask({'op': 'open', 'token': token, 'stamp': web.stamp()}) if token else None
            if r and r[0].get('ok'):
                web.keep_shell(r[0].get('stamp'), r[1])
                return self._page()
            cookie = self._enter()                 # 没登录过、登录过期了：直接认微信
            return None if cookie is None else self._page(cookie)
        # 其余的都是数据：原样问主控
        if not token:
            return self._send(401, b'{"error":"\\u9a8c\\u8bc1\\u5931\\u8d25"}', 'application/json', {'X-WB-Panel': 'auth'})
        if self.command == 'GET' and bare == '/diary_photo':        # 日记照片存在这台的：直接读，不经过主控
            got = local_photo(path)
            if got is not None:
                return self._send(*got) if got[0] != 200 else self._send(200, got[1], got[2], {'Cache-Control': 'max-age=86400'})
        if self.command == 'GET':
            got = web.pic(path)
            if got is not None:
                return self._send(200, got[1], got[0], {'Cache-Control': 'max-age=86400'})
        r = web.ask({'op': 'req', 'token': token, 'method': self.command, 'path': path,
                     'ctype': self.headers.get('Content-Type') or '', 'accept': self.headers.get('Accept') or ''}, body)
        if r is None or r[0].get('auth'):
            return self._send(401, b'{"error":"\\u9a8c\\u8bc1\\u5931\\u8d25"}', 'application/json', {'X-WB-Panel': 'auth'})
        head, data = r
        hs = {k: v for k, v in (head.get('headers') or {}).items() if k.lower() in _PASS_HEADERS and k.lower() != 'content-type'}
        ctype = (head.get('headers') or {}).get('Content-Type') or 'application/octet-stream'
        status = int(head.get('status') or 502)
        if bare == '/bzwd':
            data = brand(bytes(data), getattr(web.agent, 'secure', None) is not None)
        if self.command == 'GET' and status == 200 and ctype.startswith('image/'):
            web.keep_pic(path, ctype, data)
        return self._send(status, data, ctype, hs)
