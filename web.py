# -*- coding: utf-8 -*-
"""
被控端电脑上的网页（2026-12-17）：只许这台电脑自己打开（127.0.0.1），默认端口 5800；
一台电脑有几个被控端时，被占了就用后面的（5801…），记在 webcache/port.txt，「打开网页.bat」照它开（2026-12-19）。

* 网页本身（排版、按钮、脚本）第一次从主控取来，存在 webcache/ 里，以后直接用；主控换了新版或改了能看哪几页才重新取。
* 点按钮、存设置时只传数据：经已经连着主控的那条线，压缩了来回（wxlink.pack）。
* 密码由主控核对；主控没开、线断了、密码不对，一律只说「验证失败」。能看哪几页也由主控定。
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


def password_page(secure=False, note='', ok=False):
    """「改密码」：登录以后自己改，要先写对现在的密码。"""
    box = '<div class="%s">%s</div>' % ('ok' if ok else 'bad', html.escape(note)) if note else ''
    form = '' if ok else (
        '<input type="password" name="old" placeholder="现在的密码" autofocus autocomplete="current-password">'
        '<input type="password" name="new" placeholder="新密码（至少 6 位）" autocomplete="new-password">'
        '<input type="password" name="again" placeholder="新密码再写一遍" autocomplete="new-password">'
        '<button type="submit">改好</button>')
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>改密码 · @APP@</title><style>body{margin:0;font-family:"Microsoft YaHei",sans-serif;background:#f5f6f7;'
            'display:flex;align-items:center;justify-content:center;height:100vh}form{background:#fff;padding:32px 36px;border-radius:12px;'
            'box-shadow:0 4px 24px rgba(0,0,0,.08);width:300px}h1{font-size:20px;margin:0 0 4px}'
            'p{color:#888;font-size:13px;margin:6px 0 18px}input{width:100%;box-sizing:border-box;padding:10px 12px;font-size:15px;'
            'border:1px solid #ddd;border-radius:8px;margin-bottom:12px}button{width:100%;padding:10px;font-size:15px;border:0;'
            'border-radius:8px;background:#07c160;color:#fff;cursor:pointer}.bad{color:#d93025;font-size:14px;margin:0 0 12px}'
            '.ok{color:#07c160;font-size:14px;margin:0 0 12px}</style></head>'
            '<body><form method="post" action="/__password"><h1>改密码</h1><p>只改打开这个网页的密码。忘了的话，请主控那边重新设一个。</p>@BOX@@FORM@'
            '<p style="margin:14px 0 0;text-align:center"><a href="/" style="color:#07c160">回去</a></p></form></body></html>'
            ).replace('@APP@', app_name(secure)).replace('@BOX@', box).replace('@FORM@', form).encode('utf-8')


def login_page(name, bad=False, secure=False, why=''):
    t = html.escape(name or '被控端')
    if secure:
        t += '<br><span style="color:#b26a00">保密：你的数据在主控上是加密存放的，钥匙只在这台电脑上；这台电脑登录了绑定的微信才能打开。</span>'
    if why:
        t += '<br><span style="color:#d93025">' + html.escape(why) + '</span>'
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>@APP@</title><style>body{margin:0;font-family:"Microsoft YaHei",sans-serif;background:#f5f6f7;'
            'display:flex;align-items:center;justify-content:center;height:100vh}form{background:#fff;padding:32px 36px;border-radius:12px;'
            'box-shadow:0 4px 24px rgba(0,0,0,.08);width:300px}h1{font-size:20px;margin:0 0 4px}small{color:#07c160;font-weight:500}'
            'p{color:#888;font-size:13px;margin:6px 0 18px}input{width:100%;box-sizing:border-box;padding:10px 12px;font-size:15px;'
            'border:1px solid #ddd;border-radius:8px;margin-bottom:12px}button{width:100%;padding:10px;font-size:15px;border:0;'
            'border-radius:8px;background:#07c160;color:#fff;cursor:pointer}.bad{color:#d93025;font-size:14px;margin:0 0 12px}</style></head>'
            '<body><form method="post" action="/__login"><h1>@APP@</h1><p>@T@</p>@BAD@'
            '<input type="password" name="password" placeholder="密码" autofocus autocomplete="current-password">'
            '<button type="submit">进入</button><p style="margin:14px 0 0;text-align:center"><a href="/__wechat" style="color:#07c160">选这台电脑上的微信</a></p></form></body></html>'
            ).replace('@APP@', app_name(secure)).replace('@T@', t).replace('@BAD@', '<div class="bad">验证失败</div>' if bad else '').encode('utf-8')


def wechat_page(got, note='', who=''):
    """「选这台电脑上的微信」：这台开着的几个微信，点一个就用它（被控端会重启一下）。"""
    rows = ''
    for a in (got or {}).get('accounts') or []:
        name = html.escape(str(a.get('nickname') or a.get('label') or a.get('account') or ''))
        acc = html.escape(str(a.get('account') or ''), quote=True)
        on = a.get('selected')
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
            '<p style="text-align:center;margin-top:16px"><a href="/" style="color:#07c160">回去</a></p></div></body></html>'
            ).replace('@NOTE@', '<div class="note">%s</div>' % html.escape(note) if note else '').replace('@WHO@', '「%s」' % html.escape(who) if who else '微小秘').replace('@ROWS@', rows).encode('utf-8')


class Web:
    def __init__(self, agent, folder, port=PORT):
        self.agent, self.folder, self.port = agent, folder, int(port)
        self._wait = {}
        self._lock = threading.Lock()
        self._server = None
        os.makedirs(os.path.join(folder, 'pics'), exist_ok=True)

    @property
    def cookie(self):
        """浏览器的登录记录不分端口：几个被控端要用不同的名字，不然登录一个就把另一个顶掉。"""
        return COOKIE if self.port == PORT else COOKIE + str(self.port)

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
        try:
            c = http.cookies.SimpleCookie(self.headers.get('Cookie', ''))
            name = self.web.cookie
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

    def _login(self, bad, clear=False):
        h = {'Cache-Control': 'no-store'}
        if clear:
            h['Set-Cookie'] = '%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict' % self.web.cookie
        a = self.web.agent
        sec = getattr(a, 'secure', None) is not None
        why = ''
        if sec and a.my_key() is None:
            why = '这台电脑没有登录绑定的微信' if a.wx is not None else '这台电脑的微信还没登录好'
        self._send(200, login_page(getattr(a, 'name', ''), bad or bool(why), sec, why), headers=h)

    def _wechat_ok(self):
        """Client S：这台电脑登录的是绑定的微信才放行。"""
        a = self.web.agent
        return getattr(a, 'secure', None) is None or a.my_key() is not None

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
        return self._send(200, wechat_page(got, note, getattr(a, 'name', '')), headers={'Cache-Control': 'no-store'})

    def _password(self, token, body):
        """自己改密码：现在的密码由主控核对，错了只说「验证失败」（和登录一样，连错会锁）。"""
        sec = getattr(self.web.agent, 'secure', None) is not None
        note, ok, h = '', False, {'Cache-Control': 'no-store'}
        if self.command == 'POST':
            q = urllib.parse.parse_qs(body.decode('utf-8', 'replace'), keep_blank_values=True)
            old, new, again = ((q.get(k) or [''])[0] for k in ('old', 'new', 'again'))
            if len(new) < 6:
                note = '新密码至少 6 位'
            elif new != again:
                note = '两遍新密码不一样'
            else:
                r = self.web.ask({'op': 'passwd', 'token': token, 'old': old, 'new': new})
                if r and r[0].get('ok') and r[0].get('token'):
                    note, ok = '改好了，下次登录用新密码', True
                    h['Set-Cookie'] = '%s=%s; Path=/; HttpOnly; SameSite=Strict' % (self.web.cookie, r[0]['token'])
                    log.info('这台电脑上的人自己改了网页密码')
                else:
                    note = '验证失败'
        return self._send(200, password_page(sec, note, ok), headers=h)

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
        if bare == '/favicon.ico':
            return self._send(204, b'')
        if bare == '/__wechat':                  # 选这台的微信：只有坐在这台前才打得开（127.0.0.1），不用登录（没选好就登录不了）
            return self._wechat(body)
        if not self._wechat_ok():
            if bare in ('/', '/__login', '/__logout'):
                return self._login(True, clear=True)
            return self._send(401, b'{"error":"\\u9a8c\\u8bc1\\u5931\\u8d25"}', 'application/json', {'X-WB-Panel': 'auth'})
        if bare == '/__login' and self.command == 'POST':
            pw = (urllib.parse.parse_qs(body.decode('utf-8', 'replace')).get('password') or [''])[0]
            r = web.ask({'op': 'login', 'password': pw, 'stamp': web.stamp()}) if pw else None
            if not r or not r[0].get('ok') or not r[0].get('token'):
                return self._login(True, clear=True)
            web.keep_shell(r[0].get('stamp'), r[1])
            self.send_response(303)
            self.send_header('Location', '/')
            self.send_header('Set-Cookie', '%s=%s; Path=/; HttpOnly; SameSite=Strict' % (self.web.cookie, r[0]['token']))
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if bare == '/__logout':
            if token:
                web.ask({'op': 'logout', 'token': token}, timeout=5)
            return self._login(False, clear=True)
        if bare == '/' and self.command == 'GET':
            if not token:
                return self._login(False)
            r = web.ask({'op': 'open', 'token': token, 'stamp': web.stamp()})
            if not r or not r[0].get('ok'):
                return self._login(True, clear=True)
            web.keep_shell(r[0].get('stamp'), r[1])
            page = web.shell()
            if page is None:
                return self._login(True, clear=True)
            page = brand(page, getattr(web.agent, 'secure', None) is not None)
            page = page.replace(b'<head>', b'<head><script>window.WB_PW=1</script>', 1)       # 这一版会「改密码」：网页顶上放入口
            return self._send(200, page, headers={'Cache-Control': 'no-store'})
        if bare == '/__password':
            return self._password(token, body) if token else self._login(False)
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
