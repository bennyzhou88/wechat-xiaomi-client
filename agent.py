# -*- coding: utf-8 -*-
"""
微信小秘 · 被控端：跑在登录着微信的电脑上，主动连到主控，照主控说的操作微信。

只做 wxport.py 里列出来的那些动作、cbhost.py 里的派活，别的一概不认。由 run.py 启动；要重启时以 75 退出，run.py 再拉起来。
"""
import collections
import contextlib
import json
import logging
import logging.handlers
import os
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')        # numpy 的数学库按核心数各留一大块内存（12 核要多申请 350 MB），我们用不到多线程：只留一块
import shutil
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
for _p in (HERE, os.path.dirname(HERE)):           # 开发时 client/ 在主程序里面，共用的文件在上一层
    if os.path.exists(os.path.join(_p, 'wxlink.py')):
        sys.path.insert(0, _p)
        break

import album                  # noqa: E402
import cbhost                 # noqa: E402
import look                   # noqa: E402
import see                    # noqa: E402
import speak                  # noqa: E402
import tunnel                 # noqa: E402
import upgrade                # noqa: E402
import web as webpage         # noqa: E402
import wxlink as L            # noqa: E402
import wxport                 # noqa: E402

log = logging.getLogger('client')
RESTART = 75
KEEP_APP = 600                # 主控那边的程序断了这么久没回来，就不再替它攒消息
REPORT = 20                   # 每隔多少秒报一次状态
MAX_EVENTS = 2000
BUSY = 30 * 60                 # 换新版前等手上的活做完，最多等这么久

MSG_PLAIN = {'raw_content', 'msg_source', 'merge_lines', 'merge_missing', 'voice_text', 'voice_note', 'tickle',
             'select_option'}
# 会给出文件的动作 → 它用哪个参数收「放哪」（None = 没有这个参数）
MSG_FILES = {'save_emoji': 'folder', 'download': None, 'local_file_path': None, 'video_thumbnail': None,
             'capture': 'save_dir', 'merge_media': 'save_dir'}
WX_FILES = {'DownloadItemMedia', 'FetchImageOriginal'}
NOT_CALLABLE = {'nickname', 'account', 'reader', 'listen', 'self_wxid', 'media'}


def version():
    try:
        with open(os.path.join(HERE, 'VERSION'), encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return '开发'


_SV = []


def sensevoice():
    """语音转文字（和主控同一个 sensevoice.py，跟着更新包来，放在 assistant/ 下）；没有返回 None。"""
    if _SV:
        return _SV[0]
    import importlib.util
    for base in (HERE, os.path.dirname(HERE)):
        p = os.path.join(base, 'assistant', 'sensevoice.py')
        if os.path.isfile(p):
            spec = importlib.util.spec_from_file_location('client_sensevoice', p)
            m = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(m)
            except Exception as e:
                log.warning('语音转文字的程序打不开：%s', e)
                return None
            _SV.append(m)
            return m
    return None


def voice_state():
    sv = sensevoice()
    if sv is None:
        return None
    try:
        return {k: v for k, v in sv.status().items() if k in ('installed', 'running', 'text', 'error')}
    except Exception:
        return None


def voice_ctl(op='status'):
    """主控让这台装语音转文字（下载约 230 MB 的模型、装几个 Python 包），或者看装到哪了。"""
    sv = sensevoice()
    if sv is None:
        raise ValueError('这台的被控端还没有语音转文字的程序，先更新被控端')
    if op == 'install' and not sv.installed():
        log.info('主控让这台装语音转文字')
        sv.start_install()
    return voice_state()


def files_in(x):
    """结果里指向本机文件的路径标出来，跟着一起传。"""
    if isinstance(x, str) and os.path.isabs(x) and os.path.isfile(x):
        return L.File(x)
    if isinstance(x, tuple):
        return tuple(files_in(i) for i in x)
    if isinstance(x, list):
        return [files_in(i) for i in x]
    if isinstance(x, dict):
        return {k: files_in(v) for k, v in x.items()}
    return x


def readable(path):
    try:
        with open(path, 'rb'):
            return True
    except OSError:
        log.warning('这个文件打不开，没传回去：%s', os.path.basename(path))
        return False


class App:
    """主控上的一个程序（机器人、配置页各一个）。"""

    def __init__(self, aid, folder):
        self.id = aid
        self.folder = os.path.join(folder, aid.hex()[:12])
        self.known = False                         # 打过招呼了
        self.me = ''                               # 它管的微信号；这里登录的换了就不听它的
        self.inbox = L.Inbox(os.path.join(self.folder, 'in'))
        self.calls = collections.OrderedDict()     # 编号 → {'state','ret','dir'}
        self.events = collections.deque()
        self.seq = 0
        self.sent = 0                              # 这条连接上已经发到第几条
        self.sending = threading.Lock()
        self.seen = time.time()
        self.done_in = []                          # 用完的、对方传来的文件 [(时间, 文件夹)]
        self.subs = {}                             # 聊天 wxid → 登记时用的名字
        self.lock = threading.RLock()


class Accounts:
    """这台电脑上开着的几个微信：列出来、选管哪一个（写进 config.json 的 account）、闪窗口。"""

    def __init__(self, path):
        self.path = path
        self.using = lambda: ''                    # 这个被控端自己正接着的是哪个（Agent 给）

    def current(self):
        with open(self.path, encoding='utf-8-sig') as f:
            return str(json.load(f).get('account') or '')

    def list(self):
        import wechat_accounts as WA
        cur, mine = self.current(), self.using()
        out = []
        for a in WA.describe_all():
            on = bool(cur) and WA.is_target(a, cur)
            me = bool(mine) and a['account'] == mine      # 没指定、自己认到的那个：占着它的就是自己
            out.append(dict(a, selected=on, using=me, taken=not on and not me and WA.held(a['account'])))      # taken：这台电脑上另一个被控端在用
        return {'current': cur, 'accounts': out}

    def choose(self, value):
        with open(self.path, encoding='utf-8-sig') as f:
            cfg = json.load(f)
        cfg['account'] = str(value or '').strip()[:80]
        with open(self.path + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(self.path + '.tmp', self.path)
        log.info('主控选了管哪个微信：%s', cfg['account'] or '（不指定）')

    def set_code(self, code, old):
        """换成主控给这台的口令；old = 共用的那把连接码，留着当后备（主控那边的记录丢了也连得上）。"""
        with open(self.path, encoding='utf-8-sig') as f:
            cfg = json.load(f)
        cfg.update(code=code, code_shared=old)
        with open(self.path + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(self.path + '.tmp', self.path)

    @staticmethod
    def flash(account):
        import wechat_accounts as WA
        return WA.flash(str(account or ''))


class Updater:
    """收主控传来的新版（upgrade.py）。check()：新版连上主控后再试一下操作微信的部分能不能导入，不行抛错。"""

    def __init__(self, here, token, allow=True, check=None):
        self.here, self.token, self.check = here, token, check or (lambda: None)
        self.why = ''                              # 为什么不能从主控更新
        if not allow:
            self.why = '那台的 config.json 里不许远程更新'
        elif not os.path.exists(os.path.join(here, 'wxlink.py')):
            self.why = '那台跑的是开发用的文件夹，不从这里更新'
        elif not os.environ.get(upgrade.ENV):
            self.why = '那台的被控端要先关掉黑窗口、重新双击一次「启动.bat」'

    def view(self):
        j = upgrade.read(self.here)
        return {'why': self.why, **{k: j.get(k) or '' for k in ('id', 'ver', 'state', 'text')}}


class Agent:
    def __init__(self, name, folder, open_wechat, experts=None, accounts=None, updater=None):
        """open_wechat()：接上本机的微信，返回 wxbot.WeChat；还不行就抛错（文字给人看）。
        experts：cbhost.Host，用这台电脑上的 CodeBuddy 干活。"""
        self.name, self.folder, self.experts, self.accounts, self.updater = name, folder, experts, accounts, updater
        if accounts is not None:
            accounts.using = lambda: getattr(getattr(self.wx, 'account', None), 'account', '') or ''
        self._jobs = set()                         # 正在做的活（不算问状态这些）
        self.doing = {}                            # 编号 → (动作, 什么时候开始的)：体检时看卡在哪
        self.notable = collections.deque(maxlen=60)    # 最近慢的、没做成的
        self.allow_look = True                     # 许不许主控看文件和屏幕
        self._updating = threading.Lock()
        self._open = open_wechat
        self.wx = None
        self._alive = (0.0, '')                    # wechat_now 上次核对的 (时间, wxid)
        self._alive_lock = threading.Lock()
        self.why = '正在接微信'
        self.run_id = uuid.uuid4().hex
        self.started = time.time()
        self.last_in = self.last_out = 0
        self.apps = {}
        self.cache = L.Cache(os.path.join(HERE, 'temp', 'have'))    # 传给主控的文件留几天，主控传回来时只说指纹
        self.wire = None
        self.urls, self.token, self.spare, self.using = [], '', '', ''    # 主控的地址；下次连用哪把口令、不认时换哪把；这条连接用的
        self.tunnel = None                         # 内置直连（tunnel.py）：主控打开了才用
        self.web = None                            # 这台电脑上的网页（web.py），回答经这里交给它
        self.secure = None                         # Client S（secure.py 的 Secure）：开着才有
        self.vault_kick, self.vault_at = threading.Event(), None      # 马上去交一次钥匙；上次刚解开是什么时候
        self.vault_state = ''                      # 主控上的保险箱：opened / open / made / none / 钥匙不对……
        self.up_at = 0                             # 什么时候连上主控的
        self.hub = ''
        self._lock = threading.RLock()
        self._listen_lock = threading.Lock()
        self._msgs = collections.OrderedDict()     # 传出去过的消息，主控回头要附件时找得到
        self._pool = ThreadPoolExecutor(16, thread_name_prefix='call')
        self.exit_code = None
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder, exist_ok=True)

    # ------------------------------------------------------------ 微信
    def keep_wechat(self, every=15):
        """一直试到接上微信（没登录就等登录）。"""
        while self.wx is None and self.exit_code is None:
            try:
                self.wx = self._open()
                self.why = ''
                log.info('微信接好了：%s', self.wx.account.label())
                self.report()
            except Exception as e:
                why = str(e).replace('请在配置页「微信账号」里选一个，或在', '请在').replace('config.py', 'config.json') \
                    .replace('WECHAT_ACCOUNT', 'account')
                if why != self.why:
                    self.why = why
                    log.warning('微信还没接上：%s', why)
                    self.report()
                time.sleep(every)

    def wechat_now(self, keep=10):
        """这台现在真登录着的、接好的那个微信号；微信退出、没登录 → ''（网页靠它认人）。
        keep 秒内问过的用上次的；过了但不到一分钟的，先用上次的、后台再核对（核对一次要一秒多，网页不等它）。"""
        a = getattr(self.wx, 'account', None)
        if a is None:
            return ''
        at, last = self._alive
        age = time.monotonic() - at if at else 1e9
        if age < keep:
            return last
        if keep and last and age < 60:
            if not self._alive_lock.locked():
                threading.Thread(target=self._look_alive, args=(a, at), name='wechat-now', daemon=True).start()
            return last
        return self._look_alive(a, at)

    def _look_alive(self, a, at):
        with self._alive_lock:
            if self._alive[0] != at:               # 等锁的时候别人刚核对过
                return self._alive[1]
            got = ''
            try:
                import wechat_accounts as WA
                hit = WA.account_of_pid(a.pid)
                if (hit and hit[1] == a.account) or any(x.account == a.account for x in WA.running_accounts(with_names=False)):
                    got = a.wxid                   # 后一半：微信重开过，进程号变了
            except Exception as e:
                log.warning('核对微信还在不在出错：%s', e)
            self._alive = (time.monotonic(), got)
            return got

    def my_key(self):
        """Client S：这台登录的微信对得上才给钥匙。"""
        if self.secure is None or self.wx is None:
            return None
        return self.secure.key_for(self.my_wxid())

    def my_wxid(self):
        a = getattr(self.wx, 'account', None)
        return str(getattr(a, 'wxid', '') or '') if a is not None else ''

    def leave_secure(self):
        """Client S 变回普通被控端（密码在网页那边核对过了）。成了就重启；没成抛 RuntimeError。"""
        import secure
        key = self.my_key()
        if key is None:
            raise RuntimeError('这台没有钥匙，或者登录的不是绑定的微信')
        why = secure.quit_vault(lambda h: self.web.ask(h, timeout=60), key)
        if why:
            raise RuntimeError(why)
        secure._config({'secure': False})          # 主控那边去掉了才改这边的；钥匙文件留着，以后再开还用它
        log.info('保密关掉了，变回普通被控端')
        self.restart()

    def first_key(self, ask):
        """这台还没有钥匙：主控那边没有保险箱才生成新的；已经有了 = 换了电脑，等他在网页上输密码找回。"""
        import secure
        s = self.secure
        if not s.empty() or not self.my_wxid():
            return None
        r = secure.ask_spare(ask)
        if r is None:                              # 问不到：先不生成，免得弄出一把打不开原来数据的
            return None
        if r.get('made'):
            s.spare, s.need = r.get('spare') or None, True
            return None
        return s.key_for(self.my_wxid(), make=True)

    def vault_loop(self, every=60):
        """Client S：连着主控时每分钟交一次钥匙；不交了，主控几分钟后就锁回去。"""
        import secure
        while True:
            try:
                ask = lambda h: self.web.ask(h, timeout=30)      # noqa: E731
                key = self.my_key()
                if key is None and self.wx is not None and self.wire is not None:
                    key = self.first_key(ask)
                if key is None:
                    self.vault_state = 'password' if self.secure.need else 'wechat' if self.wx is not None else ''
                elif self.wire is not None:
                    r = secure.hand_over(ask, key)
                    self.vault_state = (r.get('state') if r.get('ok') else r.get('why') or 'bad') if r else ''
                    if self.vault_state in ('opened', 'made'):
                        self.vault_at = time.monotonic()
                    pw = self.secure.pw()
                    if pw and self.vault_state in ('open', 'opened', 'made') and r.get('spare') != secure.mark(pw):      # 设了、改了密码：主控那份跟着换
                        secure.keep_spare(ask, key, pw)
            except Exception as e:
                log.warning('交钥匙出错：%s', e)
            self.vault_kick.wait(every if self.vault_state in ('open', 'opened', 'made', 'none') else 10)      # 刚输完密码的不用等一分钟
            self.vault_kick.clear()

    def status(self):
        a = getattr(self.wx, 'account', None)
        acc = {}
        if a is not None:
            acc = {'label': a.label(), 'account': a.account, 'wxid': a.wxid, 'nickname': self.wx.nickname}
        return {'ver': version(), 'run': self.run_id, 'ready': self.wx is not None, 'why': self.why, 'account': acc,
                'started': self.started, 'host': os.environ.get('COMPUTERNAME', ''), 'pid': os.getpid(),
                'listen': len(getattr(self.wx, 'listen', None) or {}), 'last_in': self.last_in,
                'last_out': self.last_out, 'can': {'微信': sorted(wxport.LIVE), '只读': list(wxport.READ),
                                                  'CodeBuddy': list(cbhost.ACTIONS) if self.experts else [],
                                                  '账号': self.accounts is not None},
                'codebuddy': bool(self.experts and self.experts.exe()), 'secure': self.secure is not None, 'have': True, 'web_wx': True, 'desktop': True, 'own_key': self.accounts is not None,
                'voice': voice_state(), 'tunnel': self.tunnel.view() if self.tunnel else None,
                'update': self.updater.view() if self.updater else None}

    def report(self):
        w = self.wire
        if w is not None:
            with contextlib.suppress(Exception):
                w.send(L.ZERO, self.status())

    # ------------------------------------------------------------ 消息对象怎么传
    def _snapshot(self, m):
        chat = getattr(m, '_chat', None)
        ref = {'o': 'L' if hasattr(chat, 'Poke') else 'I', 'chat': str(getattr(chat, '_wxid', '') or ''),
               'who': str(getattr(chat, 'who', '') or ''), 'shard': m.shard, 'lid': m.local_id, 't': m.create_time}
        with self._lock:
            key = (ref['o'], ref['chat'], str(ref['shard']), ref['lid'])
            self._msgs[key] = m
            self._msgs.move_to_end(key)
            while len(self._msgs) > 6000:
                self._msgs.popitem(last=False)
        d = {k: getattr(m, k, None) for k in ('type', 'attr', 'sender', 'sender_wxid', 'content', 'local_id',
                                              'create_time', 'sort_seq', 'quote_content', 'shard')}
        d.update(ref=ref, url=m.get_url())
        if m.type == 'file':
            d['file_name'] = m.file_name()
        if m.type == 'merge':
            d.update(merge=m.get_messages(), merge_title=m.merge_title(), merge_items=m.merge_items)
        return L.Tag('$m', d)

    def _hook(self, x):
        if hasattr(x, 'voice_note') and hasattr(x, 'local_id'):
            return self._snapshot(x)
        if isinstance(x, dict) and type(x).__name__ == 'WxResponse':
            return L.Tag('$r', dict(x))
        return None

    def _message(self, tag, ref):
        """主控说的是哪条消息。记得就直接用；不记得（重启过、太久了）就去聊天记录里找回来。"""
        if tag != '$m':
            raise L.LinkError('看不懂的内容 %s，两边版本可能对不上' % tag)
        key = (ref['o'], ref['chat'], str(ref['shard']), ref['lid'])
        with self._lock:
            m = self._msgs.get(key)
        if m is not None:
            return m
        for off in range(0, 3000, 300):
            items = self.wx.GetRecentItems(ref['chat'], since_ts=(ref['t'] or 1) - 1, limit=300, offset=off)
            for it in items or []:
                if it.get('local_id') == ref['lid'] and str(it['_msg'].shard) == str(ref['shard']):
                    return it['_msg']
            if not items:
                break
        raise LookupError('这条消息找不到了')

    # ------------------------------------------------------------ 动作
    def do(self, app, name, args, kw, tmp, say=None):
        kind, _, meth = str(name).partition('.')
        if kind == 'ctl':
            if meth == 'hello':
                app.me = str(args[0] or '')
                return True
            if meth == 'accounts' and self.accounts:       # 这三样不用等微信接好：接不好往往就是因为没选
                got = self.accounts.list()
                got['using'] = self.wx.account.account if self.wx is not None else ''
                return got
            if meth == 'account' and self.accounts:
                self.accounts.choose(*args)
                return self.restart()
            if meth == 'flash' and self.accounts:
                return self.accounts.flash(*args)
            if meth == 'update' and self.updater:
                return self.update(*args)
            if meth == 'tunnel' and self.tunnel:
                return self.set_tunnel(*args)
            if meth == 'key' and self.accounts:
                return self.set_key(*args)
            if meth == 'desktop':                      # 桌面放一个「打开网页」的快捷方式
                import desktop
                return desktop.put(self.name, self.secure is not None)
            if meth in ('files', 'file', 'screen') and not self.allow_look:
                raise ValueError('那台的 config.json 里写了不许看文件和屏幕（allow_look）')
            if meth == 'file':
                return L.File(look.copy(args[0], tmp))
            if meth == 'screen':
                log.info('主控看了一下屏幕')
                return L.File(look.screen(args[0] if args else '', tmp))
            return {'status': self.status, 'logs': look.logs, 'restart': self.restart, 'files': look.files, 'stacks': look.stacks,
                    'report': lambda: look.report(self), 'voice': voice_ctl,
                    'back': self.back}[meth](*args, **kw)
        if kind == 'cb' and self.experts is not None and meth in cbhost.ACTIONS:      # 派活不用等微信
            got = getattr(self.experts, meth)(*args, **dict(kw, **({'say': say} if meth == 'run' else {})))
            if meth in ('run', 'kit'):
                got['files'] = [(rel, ms, L.File(p)) for rel, ms, p in got['files'] if readable(p)]
            return got
        if kind == 'say' and meth in ('play', 'voices'):   # 用这台的语音念一句（询价播报）：不用等微信
            return getattr(speak, meth)(*args)
        if kind == 'al' and meth == 'get':                 # 看相册里的照片：不用等微信
            p = album.Album(HERE).get(*args)
            return L.File(p) if p else None
        if kind == 'al' and meth in ('put', 'fetch'):      # 主控以前存的照片挪过来；朋友圈图片这台自己下
            return getattr(album.Album(HERE), meth)(*args)
        if kind == 'see' and meth == 'album':              # 认相册里的一张（朋友圈照片）：只回文字
            p = album.Album(HERE).file(args[0])
            return see.look_data(open(p, 'rb').read(), args[1]) if p else {'none': True}
        if self.wx is None:
            raise wxport.NotReady('被控端上的微信还没准备好：' + self.why)
        wx = self.wx
        if app.me and wx.account.wxid and wx.account.wxid != app.me:
            raise wxport.NotReady('被控端上登录的微信换了（现在是 %s），请重启机器人' % wx.account.label())
        if kind == 'wx' and meth in {x for v in wxport.LIVE.values() for x in v} - NOT_CALLABLE:
            if meth == 'AddListenChat':
                return self._listen(app, *args)
            if meth == 'GetAllSubWindow':
                return [L.Tag('$c', self._chat(c)) for c in wx.GetAllSubWindow()]
            if meth in WX_FILES:
                return files_in(getattr(wx, meth)(*args, save_dir=tmp, **kw))
            if meth in ('SendMsg', 'SendFiles', 'VoiceCall'):
                self.last_out = time.time()
            return getattr(wx, meth)(*args, **kw)
        if kind == 'rd' and meth in set(wxport.READ) - NOT_CALLABLE:
            return getattr(wx.reader, meth)(*args, **kw)
        if kind == 'al' and meth == 'keep':                # 日记相册存在这台，不传给主控
            return album.Album(HERE).keep(wx.reader.media(), *args, tmp)
        if kind == 'md' and meth in wxport.MEDIA:
            return files_in(getattr(wx.reader.media(), meth)(*args, tmp))
        if kind == 'see' and meth in wxport.SEE:                 # 自己认图：图片只在内存里，Key 不存，只回文字
            return see.look(wx.reader.media(), *args)
        if kind == 'msg' and (meth in MSG_PLAIN or meth in MSG_FILES):
            m, args = args[0], args[1:]
            if meth in MSG_FILES and MSG_FILES[meth]:
                kw[MSG_FILES[meth]] = tmp
            got = getattr(m, meth)(*args, **kw)
            return files_in(got) if meth in MSG_FILES else got
        raise LookupError('被控端不会做这个：%s' % name)

    @staticmethod
    def _chat(c):
        wxid = str(getattr(c, '_wxid', '') or '')
        return {'who': c.who, 'wxid': wxid, 'type': 'group' if wxid.endswith('@chatroom') else 'friend'}

    def _listen(self, app, who):
        """几个程序、或者同一个聊天的两个名字可以重复登记，微信那边只监听一次，来了消息分给登记过的。"""
        with self._listen_lock:
            hit = self.wx.listen.get(who)
            if hit is None:
                got = self.wx.AddListenChat(nickname=who, callback=self._on_message)
                if not got:
                    return got
                hit = self.wx.listen.get(who)
        chat = hit[0] if isinstance(hit, tuple) else hit
        with app.lock:
            app.subs.setdefault(str(chat._wxid), who)
        return L.Tag('$c', dict(self._chat(chat), who=who))

    def _on_message(self, m, chat):
        self.last_in = time.time()
        wxid = str(getattr(chat, '_wxid', '') or '')
        for app in list(self.apps.values()):
            who = app.subs.get(wxid)
            if who is None:
                continue
            with app.lock:
                app.seq += 1
                app.events.append({'t': 'ev', 'seq': app.seq, 'who': who, 'm': m,
                                   'chat': dict(self._chat(chat), who=who)})
                while len(app.events) > MAX_EVENTS:
                    app.events.popleft()
            self._flush(app)

    def _flush(self, app):
        """攒着的消息按顺序发出去；对方确认过才删。"""
        with app.sending:
            with app.lock:
                todo = [e for e in app.events if e['seq'] > app.sent]
            for ev in todo:
                if not self._send(app, ev):
                    return
                app.sent = ev['seq']

    def update(self, raw, mac, files):
        """主控传来新版：核对、收好，等手上的活做完就重启换上。"""
        u = self.updater
        if u.why:
            raise ValueError(u.why)
        if not self._updating.acquire(blocking=False):
            raise ValueError('正在更新')
        try:
            upgrade.stage(u.here, u.token, self.run_id, raw, mac, files)
        except BaseException:
            self._updating.release()
            raise
        log.info('收到新版 %s，等手上的活做完就换上', upgrade.read(u.here).get('ver'))
        threading.Thread(target=self._change, name='update', daemon=True).start()
        return True

    def set_key(self, nonce, body, mac):
        """主控给这台一把自己的口令：先存好，下次连主控就用它，现在的连接不断。"""
        now = self.using
        new = L.unwrap_key(now, self.run_id, nonce, body, mac)
        self.accounts.set_code(L.make_code(self.urls, new), L.make_code(self.urls, now))
        self.token, self.spare = new, now
        log.info('主控给了这台一把自己的口令，下次连上就用')
        return True

    def set_tunnel(self, op, raw='', mac='', path=''):
        """主控打开（传来程序，或者只说指纹）、关掉内置直连。"""
        if op == 'off':
            log.info('主控关掉了内置直连')
            return self.tunnel.off()
        u = self.updater
        if u is None or u.why.startswith('那台的 config.json'):
            raise ValueError(u.why if u else '这台不收主控传来的程序')
        log.info('主控打开了内置直连')
        return self.tunnel.install(u.token, self.run_id, raw, mac, path)

    def _change(self):
        end, free = time.time() + BUSY, 0
        while free < 2 and time.time() < end and self.exit_code is None:
            free = 0 if self._jobs else free + 1
            time.sleep(1)
        if free < 2:
            upgrade.mark(self.updater.here, 'failed', '一直在忙，没找到空当')
            self._updating.release()
            self.report()
            return
        upgrade.mark(self.updater.here, 'ready')
        self.restart()

    def _settle(self):
        """新版连上主控了：操作微信的部分也能导入，才算换好；不行就退出，run.py 会换回原来的。"""
        u = self.updater
        if u is None or not upgrade.trial(u.here):
            return
        try:
            u.check()
        except Exception as e:
            log.exception('新版有问题，换回原来的')
            upgrade.write(u.here, dict(upgrade.read(u.here), why='新版有问题：%s' % str(e)[:150]))
            self.exit_code = 1
            w = self.wire
            if w is not None:
                with contextlib.suppress(Exception):
                    w.ws.close()
            return
        try:
            upgrade.mark(u.here, 'ok')
        except OSError as e:                       # 没记上：5 分钟后 run.py 会当成没连上、换回去，日志里要看得到
            log.warning('新版能用，但没记上「换好了」：%s', e)
            return
        log.info('更新好了：%s', version())
        self.report()

    def restart(self):
        log.info('主控让重启')
        return self._quit(RESTART)

    def back(self):
        """这台是从主控降下来的（migrate.py）：主控让它换回主控。退出 77，那台的配置页接着打开。"""
        if not os.environ.get('WB_MIGRATED'):
            raise ValueError('这台不是从主控降成被控端的，没有原来的主控可换回')
        log.info('主控让这台换回主控')
        return self._quit(77)

    def _quit(self, code):

        def later():
            time.sleep(1)
            self.exit_code = code
            w = self.wire
            if w is not None:
                with contextlib.suppress(Exception):
                    w.ws.close()
        threading.Thread(target=later, daemon=True).start()
        return True

    # ------------------------------------------------------------ 收发
    def _send(self, app, obj):
        w = self.wire
        if w is None:
            return False
        try:
            w.send(app.id, obj, self._hook)
            return True
        except (L.LinkError, TypeError, ValueError, FileNotFoundError, PermissionError) as e:
            if obj.get('t') == 'ret' and 'err' not in obj:
                self._send(app, {'t': 'ret', 'id': obj['id'], 'err': {'type': 'LinkError', 'msg': str(e)}})
            else:
                log.warning('这一条传不了，跳过：%s', e)
                return True
        except Exception as e:
            log.info('没发出去，重连后再发：%s', e)
        return False

    def _call(self, app, d):
        """同一个编号只做一次：做着的等它做完，做完的把结果再发一遍。"""
        cid = d['id']
        with app.lock:
            rec = app.calls.get(cid)
            if rec is None:
                rec = app.calls[cid] = {'state': 'run', 'ret': None, 'dir': os.path.join(app.folder, cid)}
                while len(app.calls) > 3000:
                    app.calls.popitem(last=False)
            elif rec['state'] == 'done':
                self._pool.submit(self._send, app, rec['ret'])
                return
            elif rec['state'] == 'run':
                return
            else:
                return                             # 对方已经收到过
        self._pool.submit(self._run, app, d, rec)

    def _run(self, app, d, rec):
        if str(d.get('name')).startswith('ctl.'):
            return self._work(app, d, rec)
        self._jobs.add(d['id'])
        t0 = time.time()
        self.doing[d['id']] = (str(d.get('name')), t0)
        try:
            self._work(app, d, rec)
        finally:
            self._jobs.discard(d['id'])
            self.doing.pop(d['id'], None)
            err = ((rec['ret'] or {}).get('err') or {}).get('msg') or ''
            if err or time.time() - t0 > 8:
                self.notable.append('%s %s %.1f 秒%s' % (time.strftime('%m-%d %H:%M:%S', time.localtime(t0)), d.get('name'),
                                                        time.time() - t0, '，没做成：' + str(err)[:150] if err else ''))

    def _work(self, app, d, rec):
        os.makedirs(rec['dir'], exist_ok=True)
        ins = []

        def take(*f):
            p = app.inbox.take(*f)
            ins.append(os.path.dirname(p))
            return p

        def say(text):
            self._send(app, {'t': 'say', 'id': d['id'], 'text': text})
        try:
            def have(sha, name, size):                  # 主控传回来的是这台传过去的文件：从留着的那份拿，不用再传
                folder = os.path.join(rec['dir'], 'have', str(sha)[:12])
                ins.append(folder)
                return self.cache.take(sha, name, folder)
            args = L.decode(d.get('args') or [], take, self._message, have)
            kw = L.decode(d.get('kw') or {}, take, self._message, have)
            ret = {'t': 'ret', 'id': d['id'], 'ok': self.do(app, d['name'], args, kw, rec['dir'], say)}
        except L.Incomplete as e:                  # 文件只到了半截：忘掉这次，等它用同一个编号再传
            with app.lock:
                app.calls.pop(d['id'], None)
            self._send(app, {'t': 'ret', 'id': d['id'], 'err': {'type': 'Incomplete', 'msg': str(e)}})
            return
        except Exception as e:
            log.warning('%s 没做成：%s: %s', d.get('name'), type(e).__name__, e)
            ret = {'t': 'ret', 'id': d['id'], 'err': {'type': type(e).__name__, 'msg': str(e) or type(e).__name__}}
        app.done_in += [(time.time(), p) for p in ins]        # 微信可能还在读这个文件，过一小时再删
        with app.lock:
            rec['ret'], rec['state'] = ret, 'done'
        self._send(app, ret)

    def _frame(self, frame):
        aid, kind, body = L.split(frame)
        if aid == L.ZERO:                          # 不属于哪个 app：主控答本机网页的
            if kind == L.WEB and self.web is not None:
                self.web.answer(body)
            return
        app = self.apps.get(aid)
        if app is None:
            app = self.apps[aid] = App(aid, self.folder)
        app.seen = time.time()
        if kind == b'F':
            app.inbox.chunk(body)
            return
        w = self.wire
        d = json.loads(bytes(body))
        if d['t'] == 'call':
            self._call(app, d)
        elif d['t'] == 'hello':
            with app.lock:
                known, app.known = app.known, True
                last = d.get('last') or 0 if known and d.get('run') == self.run_id else 0
                while app.events and app.events[0]['seq'] <= last:
                    app.events.popleft()
                app.sent = last
                app.me = str(d.get('me') or '')

            def hi():                              # 先打招呼，再补发攒着的消息
                with contextlib.suppress(Exception):
                    w.send(app.id, {'t': 'hi', 'run': self.run_id, 'known': known, 'status': self.status()})
                    self._flush(app)
            threading.Thread(target=hi, daemon=True).start()
        elif d['t'] == 'ack':
            with app.lock:
                while app.events and app.events[0]['seq'] <= d['seq']:
                    app.events.popleft()
        elif d['t'] == 'got':
            with app.lock:
                rec = app.calls.get(d['id'])
                if rec is not None:
                    rec['state'], rec['ret'] = 'gone', None
            if rec is not None:
                shutil.rmtree(rec['dir'], ignore_errors=True)

    def _tidy(self):
        """每 20 秒报一次状态；丢掉早就不在的程序。"""
        while self.exit_code is None:
            time.sleep(REPORT)
            self.report()
            self.cache.tidy()
            w, t = self.wire, self.tunnel
            if w is not None and t is not None and t.better() and not self._jobs:
                log.info('内置直连已经稳定直连，换过去')
                with contextlib.suppress(Exception):
                    w.ws.close()
            for aid, app in list(self.apps.items()):
                while app.done_in and app.done_in[0][0] < time.time() - 3600:
                    shutil.rmtree(app.done_in.pop(0)[1], ignore_errors=True)
                if self.wire is not None and time.time() - max(app.seen, self.up_at) > KEEP_APP and not any(
                        r['state'] == 'run' for r in list(app.calls.values())):
                    del self.apps[aid]
                    shutil.rmtree(app.folder, ignore_errors=True)

    def run(self, urls, token, spare=''):
        """连主控，断了就重连，直到要退出。返回退出码。spare：主控不认 token 时换着试的那把。"""
        from websockets.sync.client import connect
        self.urls, self.token, self.spare = list(urls), token, spare
        threading.Thread(target=self.keep_wechat, name='wechat', daemon=True).start()
        threading.Thread(target=self._tidy, name='tidy', daemon=True).start()
        i, shown, wait, tun = 0, '', 1, self.tunnel
        if tun is not None:
            tun.start()
            tun.wait_first(lambda: self.exit_code is not None)
        while self.exit_code is None:
            url = tun.url() if tun is not None else ''
            inner = bool(url)                      # 走内置直连；没有、刚断过就走连接码里的地址
            if not inner:
                url = urls[i % len(urls)]
                i += 1
            try:
                with connect(url, max_size=L.MAX_FRAME, open_timeout=8, ping_interval=L.PING_EVERY, ping_timeout=L.PING_WAIT,
                             proxy=None) as ws:
                    use = self.token
                    try:
                        L.greet(ws, use, 'client', self.name, ver=version())
                    except L.LinkError:
                        if self.spare:             # 这把不认：下次换另一把
                            self.token, self.spare = self.spare, use
                        raise
                    self.using = use
                    if self.updater is not None:   # 主控按这条连接的口令签名
                        self.updater.token = use
                    self.up_at = time.time()
                    self.wire, self.hub, shown, wait = L.Wire(ws, zip=True, cache=self.cache), url, '', 1
                    threading.Thread(target=self._settle, name='settle', daemon=True).start()
                    if inner:
                        tun.begun()
                    else:
                        i -= 1                     # 连得上的这个地址，下次先试它
                    log.info('已连上主控：%s', '内置直连' if inner else url)
                    self.report()
                    for frame in ws:
                        self._frame(frame)
                log.warning('和主控的连接断了，重连中')
            except Exception as e:
                why = str(e) or type(e).__name__
                if why != shown:
                    shown = why
                    log.warning('没连上主控（%s）：%s', '内置直连' if inner else url, why)
            finally:
                self.wire = None
                if inner:
                    tun.ended()
                for app in list(self.apps.values()):
                    app.inbox.drop()
            if self.exit_code is None:
                if inner:                          # 马上改走原来的地址
                    time.sleep(0.5)
                    continue
                time.sleep(wait if i % len(urls) == 0 else 0.5)
                wait = min(wait * 2, 15)
        return self.exit_code


def log_dir():
    d = os.path.join(HERE, 'logs')
    os.makedirs(d, exist_ok=True)
    return d


_handlers = []


def keep_logging():
    """wechatauto 一导入就把总日志的输出全清掉换成它自己的，文件日志从此断了：换回来。"""
    root = logging.getLogger()
    if _handlers and root.handlers != _handlers:
        root.handlers[:] = _handlers
        root.setLevel(logging.INFO)


def setup_logging():
    fmt = logging.Formatter('%(asctime)s [%(name)s] %(levelname)s %(message)s')
    h = logging.handlers.TimedRotatingFileHandler(os.path.join(log_dir(), 'client.log'), when='midnight',
                                                  backupCount=14, encoding='utf-8')
    con = logging.StreamHandler()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for x in (h, con):
        x.setFormatter(fmt)
        x.addFilter(look.Quiet())
        root.addHandler(x)
    _handlers[:] = [h, con]
    logging.getLogger('websockets').setLevel(logging.WARNING)


def load_config():
    """config.json：code 连接码、name 这台电脑叫什么、account 管哪个微信（开着好几个时才要写）、rhythm 操作快慢、hands_idle 人停手几秒才动鼠标键盘（默认 3，写 0 = 不等）、hands_max 最多等几秒（默认 60）、
    allow_tools 专家还能用哪些工具、allow_update 写 false 就不许主控更新这里的程序、allow_look 写 false 就不许主控看文件和屏幕、
    web_port 这台电脑上的网页用哪个端口（默认 5800，写 0 = 不开）、codebuddy 命令的位置、workbuddy_home（后几个一般不用写）。"""
    with open(os.path.join(HERE, 'config.json'), encoding='utf-8-sig') as f:
        return json.load(f)


def main():
    cfg = load_config()
    setup_logging()
    log.info('被控端 %s 启动', version())
    urls, token = L.read_code(cfg.get('code'))
    spare = ''
    if cfg.get('code_shared'):
        with contextlib.suppress(ValueError):
            spare = L.read_code(cfg['code_shared'])[1]
    if cfg.get('rhythm'):
        os.environ.setdefault('WECHATAUTO_RHYTHM', str(cfg['rhythm']))
    for k, env in (('hands_idle', 'WB_HANDS_IDLE'), ('hands_max', 'WB_HANDS_MAX')):       # 人在用电脑时等多久（wxbot._wait_hands）
        if cfg.get(k) is not None:
            os.environ.setdefault(env, str(cfg[k]))

    if os.name == 'nt':                            # 电脑睡着了就收不到消息（屏幕可以关）
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)

    def open_wechat():
        import wxbot
        keep_logging()
        sv = sensevoice()                          # 装了语音转文字：语音在这台转，只传文字给主控
        if sv is not None:
            wxbot.set_transcriber(lambda: sv.transcribe if sv.installed() else None)
        return wxbot.create_wechat(str(cfg.get('account') or ''))

    def check():
        import wxbot                               # noqa: F401
        keep_logging()
    host = cbhost.Host(os.path.join(HERE, 'work'), cfg.get('codebuddy'), cfg.get('workbuddy_home'), cfg.get('allow_tools'))
    a = Agent(str(cfg.get('name') or os.environ.get('COMPUTERNAME') or '被控端'),
              os.path.join(HERE, 'temp'), open_wechat, host, Accounts(os.path.join(HERE, 'config.json')),
              Updater(HERE, token, cfg.get('allow_update') is not False, check))
    a.allow_look = cfg.get('allow_look') is not False
    a.tunnel = tunnel.Tunnel(HERE, urls, a.name)
    a.web = webpage.Web(a, os.path.join(HERE, 'webcache'), cfg.get('web_port', webpage.PORT) or 0)
    if cfg.get('secure'):                          # Client S：钥匙只在这台，连着主控、微信对得上才交
        import secure
        a.secure = secure.Secure(HERE)
        threading.Thread(target=a.vault_loop, name='vault', daemon=True).start()
    a.web.start()
    try:
        code = a.run(urls, token, spare)
    except KeyboardInterrupt:
        code = 0
    host.close()
    a.tunnel.stop()
    logging.shutdown()
    os._exit(code or 0)                            # 微信监听的线程不等


if __name__ == '__main__':
    main()
