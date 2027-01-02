# -*- coding: utf-8 -*-
"""
微信接口（2026-12-11 收口）

业务代码（bot.py、assistant/、配置页）要碰微信，只能用这里列出来的东西：
  * LIVE      机器人手里的微信对象（wxbot.WeChat）：收发消息、监听、取附件、朋友圈……
  * MESSAGE   收到的一条消息（wxbot.WxMessage）
  * READ      只读地看微信里的东西（Reader）：联系人、群、聊天记录、自己的朋友圈。
              机器人里是 wx.reader，配置页里由 wechat_accounts.open_people_db 打开
  * MEDIA     从本机微信文件里取图片、语音（Reader.media()）

微信不一定在这台电脑上：业务代码从 wxremote.open_wechat / open_reader 拿微信，可能是本机的，
也可能是通过被控端操作的另一台电脑上的，用起来一样。

怎么实现的（wechatauto、解密数据库、分片、SQL）只写在 ADAPTER_FILES 这几个文件里，它们也不许
反过来导入业务代码：被控端（client/）在微信那台电脑上用的就是它们。
tests/test_wxport.py 会翻代码检查，绕开接口的会直接报错。
"""

import collections
import contextlib
import os
import re
import shutil

ADAPTER_FILES = ('wxport.py', 'wxlink.py', 'wxutil.py', 'wxbot.py', 'dbfast.py', 'imgkey.py', 'wechat_accounts.py', 'record_opener.py',
                 'drivers/base.py', 'cbexec.py', 'cbkeep.py', 'cbhost.py', 'cbtalk.py', 'cbmcp.py', 'office_tools.py', 'assistant/sensevoice.py', 'speak.py')

LIVE = {
    '身份': ('nickname', 'account', 'reader'),
    '监听': ('AddListenChat', 'GetListenChatType', 'GetAllSubWindow', 'listen'),
    '发送': ('SendMsg', 'SendFiles', 'VoiceCall'),
    '读消息': ('ResolveSession', 'GetNickname', 'GetGroupMembers', 'GetRecentItems', 'GetQuotedItem', 'GetHistoryText', 'MyRecallSince'),
    '取附件': ('DownloadItemMedia', 'FetchImageOriginal', 'OpenMergeImages'),
    '防撤回': ('StartRecallGuard', 'StopRecallGuard', 'GetRecalled'),
    '让路': ('IdleSeconds', 'ReleaseWindow'),       # 人多久没动鼠标键盘；发完把挡着微信的窗口放回去
    '朋友圈': ('RefreshMoments', 'GetMoments', 'GetNewMoments', 'GetMomentInteractions'),
}

MESSAGE = ('to_text', 'get_url', 'get_messages', 'shard', 'raw_content', 'msg_source', 'save_emoji', 'merge_items',
           'merge_lines', 'merge_media', 'merge_missing', 'merge_title', 'download', 'file_name', 'local_file_path',
           'video_thumbnail', 'voice_text', 'local_voice_text', 'voice_note', 'capture', 'tickle', 'select_option')

READ = ('self_wxid', 'get_self_info', 'get_sessions', 'list_message_chats', 'get_nickname', 'nickname_map',
        'search_contact', 'get_groups', 'get_group_members', 'get_messages', 'page', 'count_by_year', 'count_each',
        'own_moments', 'pay_notices', 'media')

MEDIA = ('image', 'voice', 'file', 'voice_text')    # voice_text：在微信那台把语音转成文字（2026-12-18，被控端装了 SenseVoice 时）
ALBUM = ('keep', 'get', 'put', 'fetch')   # 日记相册放在被控端那台（client/album.py，2026-12-18 省流量）：keep 从微信存一张、get 取一张看（可以只要缩略图）、
#                                          put 收主控以前存的、fetch 自己下朋友圈图片
SEE = ('image', 'album')    # 被控端自己认图（client/see.py）：图片在那台内存里解密、交给模型，只传回文字


PAY_HELPER = 'gh_f0a92aa7146c'      # 「微信收款助手」：客户扫收款码付了钱，它发一条「收款到账通知」


class NotReady(RuntimeError):
    """微信现在用不了（被控端没连着、那边没登录、换了号），不是某个聊天读不了：要等着，不能当成读不了跳过去。"""


class Uncertain(RuntimeError):
    """不知道发没发出去（微信在另一台电脑上，中途断了）。不能自动重发，免得对方收到两遍。"""


# 两个总闸（2026-12-16）：「只看不说」拦所有往外说话的动作，「不碰微信窗口」拦所有会去点界面的动作。
# 业务代码用 set_guard 给一个 fn(kind, what, who, detail) → 拦下的原因（None = 放行），kind = 'send' / 'ui'。
# 本机微信在 wxbot 里查，微信在被控端时在主控的 wxremote 里查（被控端那边不查）。
SEND_ACTS = ('SendMsg', 'SendFiles', 'VoiceCall', 'tickle', 'select_option')
UI_ACTS = ('FetchImageOriginal', 'OpenMergeImages', 'RefreshMoments', 'capture')
_GUARD = [None]


def set_guard(fn):
    _GUARD[0] = fn


def blocked(kind, what, who='', detail=''):
    """要拦就返回原因（一句话），放行返回 None。guard 自己出错时：说话的动作当作拦下（宁可不发），点界面的放行。"""
    fn = _GUARD[0]
    if fn is None:
        return None
    try:
        return fn(kind, what, str(who or ''), str(detail or ''))
    except Exception:
        return '总闸读不到设置，先不发' if kind == 'send' else None


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class Media:
    """从本机微信的文件里取原件，放进调用方给的文件夹。"""

    def __init__(self, db):
        from wechatauto.media import MediaDownloader
        self._m = MediaDownloader(db)

    @classmethod
    def wrap(cls, downloader):
        self = cls.__new__(cls)
        self._m = downloader
        return self

    def image(self, chat, shard, local_id, folder):
        """一张图片（大图优先）；没有返回 None，原因在 self.why。"""
        self.why = '电脑上没有这张图的文件'
        for kw in ({'tier': 'full'}, {}):
            try:
                p = self._m.download_image(chat, local_id, save_dir=folder, shard=shard, **kw)
            except Exception as e:
                p, self.why = None, '有文件，解不开（%s）' % type(e).__name__
            if p:
                # 只给（用完会删）folder 里的；别处的可能是微信自己的缓存，复制一份
                if os.path.dirname(os.path.abspath(p)) != os.path.abspath(folder):
                    q = os.path.join(folder, 'copy_' + os.path.basename(p))
                    shutil.copyfile(p, q)
                    p = q
                return p
        return None

    def image_bytes(self, chat, shard, local_id):
        """一张图片的内容（原图 > 压缩版 > 缩略图），只在内存里解密，不写文件；没有返回 None。
        微信 4.x 的 wxgf（HEVC）用 ffmpeg 走管道转成 jpg，也不落盘；没有 ffmpeg 返回 None。"""
        m = self._m
        row = m.db.get_message_row(chat, local_id, local_type=3, shard=shard)
        if not row or row.get('local_type') != 3:
            return None
        md5 = m._img_md5(row)
        files = m._image_files(chat, md5) if md5 else {}
        for tier in ('original', 'mid', 'thumb'):
            if tier not in files:
                continue
            try:
                data = m.decrypt_image(files[tier][0])
            except Exception:
                continue
            if data[:4] == b'wxgf':
                data = _wxgf_jpg(m, data)
            if data and (data[:3] == b'\xff\xd8\xff' or data[:4] == b'\x89PNG' or data[:3] == b'GIF'):
                return data
        return None

    def voice(self, chat, shard, local_id, folder):
        """一条语音，转成 wav；没有返回 None。"""
        p = self._m.download_voice(chat, local_id, save_dir=folder, shard=shard, to_wav=True)
        if p and p.endswith('.wav'):
            with contextlib.suppress(OSError):
                os.remove(p[:-4] + '.silk')
        return p

    def voice_text(self, chat, shard, local_id, folder):
        """一条语音在这台转成文字（wxbot.set_transcriber 设的）；没装、没有这条返回 ''。"""
        import wxbot
        fn = wxbot._transcriber() if wxbot._transcriber else None
        if fn is None:
            return ''
        p = self.voice(chat, shard, local_id, folder)
        if not p:
            return ''
        try:
            return fn(p) or ''
        finally:
            with contextlib.suppress(OSError):
                os.remove(p)

    def file(self, chat, shard, local_id, folder):
        """聊天里的一个文件；微信没下载过、已经清掉的返回 None。"""
        return self._m.download_file(chat, local_id, save_dir=folder, shard=shard)


def pay_notice(xml):
    """收款助手的一条消息 → {amount, clerk}；不是收款到账的（退款、日报周报、广告）返回 None。
    标题有两种：自己收的「微信支付收款100.00元(老顾客到店)」、当店员的「[店员消息]收款到账500.00元」，卡片抬头都是「收款到账通知」。"""
    def part(tag, text=xml or ''):
        m = re.search(r'<%s>(.*?)</%s>' % (tag, tag), text, re.S)
        return m.group(1) if m else ''
    title, des = part('title'), part('des')
    if '退款' in title + des or not ('到账' in title or '微信支付收款' in title or '到账' in part('title', part('template_header'))):
        return None
    m = re.search(r'收款金额\s*[￥¥]\s*([\d,]+(?:\.\d+)?)', des)
    return {'amount': float(m.group(1).replace(',', '')), 'clerk': '店员消息' in title} if m else None


def _wxgf_jpg(m, data):
    """wxgf 里的 HEVC 走 ffmpeg 的管道转成一张 jpg（不写临时文件）。"""
    import subprocess
    exe = m._ffmpeg_exe()
    start = data.find(b'\x00\x00\x00\x01')
    if not exe or start < 0:
        return None
    try:
        r = subprocess.run([exe, '-v', 'error', '-f', 'hevc', '-i', 'pipe:0', '-frames:v', '1', '-f', 'image2', '-c:v', 'mjpeg', 'pipe:1'],
                           input=data[start:], capture_output=True, timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception:
        return None
    return r.stdout if r.returncode == 0 and r.stdout[:3] == b'\xff\xd8\xff' else None


class Reader:
    """只读地看一个微信号：不动界面，不写数据库。"""

    def __init__(self, db):
        self._db = db

    # ------------------------------------------------------------ 我是谁、有哪些人
    @property
    def self_wxid(self):
        return str(getattr(self._db, 'self_wxid', '') or getattr(self._db, 'wxid', '') or '')

    def get_self_info(self):
        return self._db.get_self_info()

    def get_sessions(self, limit=200):
        """最近的会话，新的在前：[{username, last_time…}]。"""
        return self._db.get_sessions(limit=limit)

    def list_message_chats(self):
        """有聊天记录的聊天：[{username, name, message_count}]。"""
        return self._db.list_message_chats()

    def get_nickname(self, username):
        return self._db.get_nickname(username)

    def nickname_map(self):
        """{username: 名字}，备注优先。"""
        return self._db.nickname_map()

    def search_contact(self, keyword):
        return self._db.search_contact(keyword)

    def get_groups(self):
        return self._db.get_groups()

    def get_group_members(self, username):
        return self._db.get_group_members(username)

    # ------------------------------------------------------------ 聊天记录
    def get_messages(self, user, limit=20, offset=0):
        """最新的 limit 条（从新到旧），offset 往前跳过几条。"""
        if offset:
            return self._db.get_messages(user, limit=limit, offset=offset)
        return self._db.get_messages(user, limit=limit)

    def page(self, user, before, limit):
        """sort_seq <= before 的最新 limit 行（从新到旧）；before 为 0 = 从最新的开始。
        用 sort_seq 往前翻，不用 offset（几十万条的聊天会越翻越慢）。语音行带 voice（微信转好的文字）。"""
        db = self._db
        ext, params = ('WHERE sort_seq <= ?', (before,)) if before else ('', ())
        got = db._run_msg_query(user, lambda tb: (
            db._shard_rows(tb, ext, params, order_ext=db._MSG_ORDER_DESC, per_shard_limit=limit), db._shard_maps(tb)))
        if not got:
            return []
        rows, maps = got
        rows.sort(key=lambda r: r['sort_seq'], reverse=True)
        out = []
        for r in rows[:limit]:
            d = db._msg_row_to_dict(r, maps)
            if d['type'] == '语音':
                try:
                    import wxbot
                    d['voice'] = wxbot.voice_transcript(r['packed_info_data'])
                except Exception:
                    pass
            out.append(d)
        return out

    def count_by_year(self, chats, users, since=0, until=0):
        """这些聊天里 users 说了多少条文字 → {年: 条数}（按时间段过滤）。"""
        db = self._db
        out = collections.Counter()
        for u in chats:
            def query(tables):
                got = collections.Counter()
                maps = db._shard_maps(tables)
                for conn, table in tables:
                    who = maps.get(db._shard_label(conn)) or {}
                    for y, sid, n in conn.execute(
                            "SELECT strftime('%%Y', create_time, 'unixepoch', 'localtime'), real_sender_id, count(*) FROM %s "
                            "WHERE (local_type & 4294967295) = 1 AND create_time >= ? AND create_time < ? GROUP BY 1, 2" % table,
                            (_int(since), _int(until) or 1 << 40)):
                        if who.get(sid) in users:
                            got[y] += n
                return got
            out.update(db._run_msg_query(u, query) or {})
        return dict(sorted(out.items()))

    def count_each(self, chats, users, since=0, until=0):
        """每个聊天里 users 说了多少条文字 → {聊天: 条数}。
        数据库只打开一次：开一次要 0.25 秒，微信正好来新消息时还要重新解密，几十个群各开一次要等一分钟。"""
        db = self._db
        conns, out = [], {}
        try:
            for rel in db._message_dbs():
                conns.append(db._open(rel))
            ids = {}                           # 连接 → users 在这个分片里的编号
            for c in conns:
                ids[id(c)] = [rid for rid, u in db._name2id_map(c).items() if u in users]
            for chat in chats:
                n = 0
                for c, table in db._find_msg_tables(chat, conns):
                    who = ids[id(c)]
                    if who:
                        n += c.execute('SELECT count(*) FROM %s WHERE (local_type & 4294967295) = 1 AND create_time >= ? '
                                       'AND create_time < ? AND real_sender_id IN (%s)' % (table, ','.join('?' * len(who))),
                                       (_int(since), _int(until) or 1 << 40, *who)).fetchone()[0]
                out[chat] = n
        finally:
            for c in conns:
                c.close()
        return out

    # ------------------------------------------------------------ 朋友圈、附件
    def own_moments(self, me):
        """电脑微信里存着的、自己发的朋友圈：[(编号, 原始 xml)]。"""
        from wechatauto.moment import MomentDB
        conn = MomentDB(self._db)._open_sns()
        if conn is None:
            return []
        try:
            rows = conn.execute('SELECT tid, content FROM SnsTimeLine WHERE user_name=?', (me,)).fetchall()
        finally:
            with contextlib.suppress(Exception):
                conn.close()
        return [(tid, x.decode('utf-8', 'replace') if isinstance(x, bytes) else str(x or '')) for tid, x in rows]

    def pay_notices(self, since, limit=100):
        """「微信收款助手」说到账的钱，新的在前：[{id, t, amount（元）, clerk（替别人当店员收的）}]，只给这几样。
        服务号的消息在单独的库（biz_message_N.db）里。没有这个库的密钥就报错，**不去找密钥**（那要读微信内存）。"""
        import hashlib
        import wxbot
        db, out = self._db, []
        rels = [r for r, _, _ in db._db_files if re.match(r'^message[\\/]biz_message_\d+\.db$', r)]
        rels = [r for r in rels if db._keys.get(r)]
        if not rels:
            raise LookupError('读不了微信收款助手的通知：没有服务号消息库的密钥')
        table = 'Msg_' + hashlib.md5(PAY_HELPER.encode()).hexdigest()
        for rel in rels:
            conn = db._open(rel)
            try:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    continue
                rows = conn.execute('SELECT server_id, create_time, message_content FROM %s WHERE create_time >= ? '
                                    'ORDER BY create_time DESC LIMIT ?' % table, (_int(since), _int(limit, 100))).fetchall()
            finally:
                conn.close()
            for sid, t, body in rows:
                got = pay_notice(wxbot._to_text(wxbot._decode_cell(body)))
                if got:
                    out.append(dict(got, id=str(sid), t=_int(t)))
        return sorted(out, key=lambda x: -x['t'])[:_int(limit, 100)]

    def media(self):
        return Media(self._db)
