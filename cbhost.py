# -*- coding: utf-8 -*-
"""
被控端上的 CodeBuddy（2026-12-11）：主控派活，在这台电脑上用 WorkBuddy 的专家做。

每件活有一个工作文件夹，主控那边也有一份一样的：
    sync 先对一遍（多出来的删掉，缺的、变了的要过来）→ put 收文件 → run 做事 → 把新做的、改过的文件带回去
文件只放在 work/ 里面。能让专家用哪些工具由这台电脑说了算：平常的读写、找文件、上网搜索之外的
（比如 Bash，等于允许它在这台电脑上执行命令），要在 config.json 的 allow_tools 里写上才给。
不管主控怎么说，都不会打开「跳过所有确认」。
"""
import json
import logging
import os
import re
import shutil
import threading
import time

import cbexec
import cbkeep
import cbmcp
import cbtalk

log = logging.getLogger('codebuddy')

SAFE_TOOLS = ('Read', 'Write', 'Edit', 'Glob', 'Grep', 'WebSearch', 'WebFetch')
HERE_MARK = '{{工作目录}}'           # 任务文字里说到工作文件夹的地方，两边路径不一样，用它代替
KEEP_DAYS = 30                       # 这么久没用过的工作文件夹删掉（主控那边有原件）
ACTIONS = ('about', 'sync', 'put', 'run', 'search', 'test', 'keep', 'kit', 'talks', 'talk', 'calendar')
CALENDAR = 'wps-cleaning-calendar'     # 主控能直接用的插件只有这一个，动作也只有下面这几个
CALENDAR_TOOLS = ('search_cleaning_tasks', 'list_contacts', 'create_cleaning_task', 'update_cleaning_task', 'delete_cleaning_task')
KIT_FILE = 20 * 1024 * 1024           # 技能里比这还大的文件不给
MISSING = '那台电脑上没装 CodeBuddy。在那台电脑上装：npm install -g @tencent-ai/codebuddy-code，再运行一次 codebuddy 登录'


class Host:
    def __init__(self, folder, command='', home='', allow_tools=()):
        self.folder = os.path.abspath(folder)
        self.command = str(command or '')
        self.home = cbexec.home_dir(home)
        self.allow = set(SAFE_TOOLS) | {str(t).strip() for t in allow_tools or ()}
        self._set = {'on': True, 'minutes': 30, 'most': 3}
        self._warm_until = 0                       # 主控说要预热；它断了就不再占着内存
        self._locks = {}
        self._lock = threading.Lock()
        self.pool = cbkeep.Pool(self.options)
        self.plugins = cbmcp.Plugins(self.home)

    def exe(self):
        return cbexec.find_exe(self.command)

    def options(self):
        return dict(self._set, exe=self.exe() if os.name == 'nt' and time.time() < self._warm_until else None,
                    idle=os.path.join(self.folder, '.idle'))

    def keep(self, on=True, minutes=30, most=3, warm=False):
        """主控每分钟说一次：做完关不关、最多留几个、要不要先备好一个。"""
        self._set = {'on': bool(on), 'minutes': max(1, min(1440, float(minutes))), 'most': max(1, min(20, int(most)))}
        self._warm_until = time.time() + 300 if warm else 0
        self.pool.start()
        return True

    def close(self):
        self.pool.close_all()
        self.plugins.close()

    # ------------------------------------------------------------ 有什么
    def about(self, models=False):
        """这台电脑上的 codebuddy、专家、技能、插件。models：连可选模型一起（第一次要等几秒）。"""
        exe = self.exe()
        out = {'exe': exe or '', 'experts': cbexec.list_experts(self.home), 'skills': cbexec.list_skills(self.home),
               'mcp': cbexec.mcp_names(self.home)}
        if models:
            out['models'] = cbexec.models(exe)
        return out

    def kit(self, have):
        """专家的设定和技能原文，给主控那边的 OpenCode 用。have：它已经有的 {相对路径: [大小, 改动时间]}。
        返回 {'all': 现在一共有哪些, 'files': 缺的、变了的 [(相对路径, 改动时间, 文件)]}。"""
        src = {'agents/%s.md' % e['agent']: os.path.join(e['path'], 'agents', e['agent'] + '.md')
               for e in cbexec.list_experts(self.home) if e['usable']}
        for s in cbexec.list_skills(self.home):
            d = os.path.join(self.home, 'skills', s['name'])
            src.update(('skills/%s/%s' % (s['name'], rel), os.path.join(d, *rel.split('/')))
                       for rel, v in cbexec.scan(d).items() if v[0] <= KIT_FILE)
        out = {'all': [], 'files': []}
        for rel, p in src.items():
            try:
                cbexec.safe_rel(rel)
                st = os.stat(p)
            except (OSError, ValueError):
                continue
            out['all'].append(rel)
            ms = st.st_mtime_ns // 1000000
            if have.get(rel) != [st.st_size, ms]:
                out['files'].append((rel, ms, p))
        return out

    # ------------------------------------------------------------ 日历
    def calendar(self, tool, args):
        """直接用日历插件，不经过 CodeBuddy。返回插件给的 dict；'late' = 没等到回应，可能做了也可能没做。"""
        if tool not in CALENDAR_TOOLS:
            raise ValueError('日历不会做这个：%s' % str(tool)[:40])
        try:
            return self.plugins.call(CALENDAR, tool, dict(args))
        except TimeoutError as e:
            return {'late': str(e)}
        except cbmcp.PluginError as e:
            return {'error': str(e)}

    # ------------------------------------------------------------ 看干活的过程
    def _where(self, key):
        return os.path.join(self.folder, *cbexec.safe_rel(key).split('/'))

    def talks(self, key):
        return cbtalk.talks(self._where(key))

    def talk(self, key, talk_id):
        return cbtalk.talk(self._where(key), talk_id)

    # ------------------------------------------------------------ 工作文件夹
    def _dir(self, key):
        d = os.path.join(self.folder, *cbexec.safe_rel(key).split('/'))
        os.makedirs(d, exist_ok=True)
        return d

    def _busy(self, key):
        with self._lock:
            return self._locks.setdefault(key, threading.Lock())

    def sync(self, key, files):
        """files：主控那边的 {相对路径: [大小, 改动时间]}。返回要它传过来的。"""
        d = self._dir(key)
        with self._busy(key):
            self._used(key)
            have = cbexec.scan(d)
            for rel in have:
                if rel not in files:
                    os.remove(os.path.join(d, *rel.split('/')))
            return [cbexec.safe_rel(r) for r, v in files.items() if have.get(r) != list(v)]

    def put(self, key, items):
        """items：[(相对路径, 改动时间, 收到的文件)]。"""
        d = self._dir(key)
        with self._busy(key):
            for rel, ms, path in items:
                cbexec.place(path, d, rel, ms)
        return len(items)

    def _used(self, key):
        """记下哪个文件夹什么时候用过，顺便删掉太久没用的。"""
        p = os.path.join(self.folder, '.used.json')
        with self._lock:
            try:
                with open(p, encoding='utf-8') as f:
                    used = json.load(f)
            except (OSError, ValueError):
                used = {}
            used[key] = time.time()
            for k, t in list(used.items()):
                if t < time.time() - KEEP_DAYS * 86400:
                    del used[k]
                    shutil.rmtree(os.path.join(self.folder, *cbexec.safe_rel(k).split('/')), ignore_errors=True)
            with open(p, 'w', encoding='utf-8') as f:
                json.dump(used, f, ensure_ascii=False)

    # ------------------------------------------------------------ 干活
    def _need_exe(self):
        exe = self.exe()
        if not exe:
            raise RuntimeError(MISSING)
        return exe

    def _expert(self, agent, kit=None):
        if kit:                                    # 主控自己写的专家，跟着活一起带过来
            return cbexec.unpack_kit(kit, os.path.join(self.folder, '.kit'))
        if not agent:
            return None
        e = next((x for x in cbexec.list_experts(self.home) if x['agent'] == agent and x['usable']), None)
        if e is None:
            raise RuntimeError('那台电脑的 WorkBuddy 里没有专家「%s」，先在那边召唤一次' % agent)
        return e

    def _clean(self, job):
        """只认得的才要；放行的工具不超过这台电脑允许的。"""
        def words(k, rx):
            return [str(x) for x in job.get(k) or [] if re.fullmatch(rx, str(x))]
        tools = words('tools', r'[A-Za-z]\w*(\([^()]*\))?')
        no = [t for t in tools if t.split('(')[0] not in self.allow]
        if no:
            log.warning('主控要放行 %s，这台电脑的 config.json 没写 allow_tools，没放', '、'.join(no))
        return {'session': self._one(job.get('session'), r'[0-9a-fA-F-]{8,64}'), 'resume': job.get('resume') is True,
                'model': self._one(job.get('model'), r'[\w.\-:/]{1,80}'), 'effort': str(job.get('effort') or ''),
                'tools': [t for t in tools if t not in no], 'mcp': words('mcp', cbexec.MCP_NAME.pattern), 'mcp_temp': words('mcp_temp', cbexec.MCP_NAME.pattern),
                'skills': words('skills', r'[^\\/:*?"<>|]{1,80}'), 'slim': job.get('slim') is not False}

    @staticmethod
    def _one(v, rx):
        v = str(v or '')
        if v and not re.fullmatch(rx, v):
            raise ValueError('主控给的参数不对：%s' % v[:40])
        return v

    def run(self, key, job, prompt, timeout, stall=0, keep=True, talk=False, say=None):
        """做一件活。返回 {'code','text','err', 'end': ''|'stalled'|'timeout', 'files': [(相对路径, 改动时间, 文件)]}。"""
        kit = job.get('kit') if isinstance(job.get('kit'), dict) else None
        exe, expert, job = self._need_exe(), self._expert(job.get('agent'), kit), self._clean(job)
        d = self._dir(key)
        with self._busy(key):
            mcp_dir = cbexec.mcp_dir(os.path.join(self.folder, '.mcp', *([expert['agent']] if kit else [])), job['mcp'], d, job['mcp_temp'])      # 每位自己的专家插件不一样，各放各的
            cbexec.sync_skills(d, job['skills'], expert['path'] if kit else self.home)
            args = cbexec.build_args(exe, job, expert, cbexec.mcp_config_file(job['mcp'], self.home, mcp_dir, d, job['mcp_temp']))
            before = cbexec.scan(d)
            on_text = (lambda t: say(self._theirs(t, d))) if talk and say else None
            prompt, t0 = prompt.replace(HERE_MARK, d), time.time()
            log.info('开始干活：%s（专家：%s，模型：%s）', key, expert['name'] if expert else '默认', job['model'] or '默认')
            code, text, err, end = 1, '', '', ''
            try:
                if keep and job['session']:
                    code, text, err = self.pool.run(args, prompt, d, timeout, on_text, stall,
                                                    cbexec.keep_stamp(d, expert, mcp_dir))
                else:
                    code, text, err = cbexec.run_once(args, prompt, d, timeout, on_text, stall)
            except cbexec.Stalled as e:
                end, err = 'stalled', str(e)
            except TimeoutError:
                end = 'timeout'
            files = [(r, v[1], os.path.join(d, *r.split('/'))) for r, v in cbexec.scan(d).items() if before.get(r) != v]
            log.info('%s：%s，%.0f 秒，%d 个文件', '做完了' if not code else '没做成', key, time.time() - t0, len(files))
            if code:                                   # 以前只写「没做成」，要到主控那边翻原因
                log.warning('没做成的原因：%s', ' '.join(str({'stalled': '卡住了', 'timeout': '超时'}.get(end, '退出码 %s' % code) + ' ' + (err or text or '')).split())[-400:])
            return {'code': code, 'text': self._theirs(text, d), 'err': self._theirs(err, d), 'end': end, 'files': files}

    @staticmethod
    def _theirs(text, d):
        return str(text or '').replace(d, HERE_MARK).replace(d.replace('\\', '/'), HERE_MARK)

    def _ask(self, args, prompt, timeout):
        d = self._dir('websearch')
        t0 = time.time()
        try:
            code, out, err = cbexec.run_once(args, prompt, d, timeout)
        except TimeoutError:
            return {'code': 1, 'text': '', 'err': '', 'end': 'timeout', 'seconds': round(time.time() - t0, 1)}
        return {'code': code, 'text': out, 'err': err, 'end': '', 'seconds': round(time.time() - t0, 1)}

    def search(self, prompt, model='', effort='', timeout=60):
        """联网搜索：只开上网的两个工具。"""
        return self._ask(cbexec.search_args(self._need_exe(), self._one(model, r'[\w.\-:/]{1,80}'), effort), prompt, timeout)

    def test(self, agent, model='', effort='', timeout=120):
        return self._ask(cbexec.test_args(self._need_exe(), self._expert(agent), self._one(model, r'[\w.\-:/]{1,80}'), effort),
                         cbexec.TEST_PROMPT, timeout)
