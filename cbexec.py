# -*- coding: utf-8 -*-
"""
真正跟这台电脑上的 CodeBuddy / WorkBuddy 打交道的代码（2026-12-11 从 assistant/ 里分出来）。

本机模式由机器人直接用；微信在另一台电脑上时，由那台的被控端（cbhost.py）用。
所以这里不许导入业务代码、不读机器人的设置，要什么都从参数进来。

  * 找 codebuddy 命令、它支持哪些模型
  * 读 WorkBuddy 桌面版里召唤过的专家、装的技能和插件（~/.workbuddy，只读不改）
  * 一件活（job）拼成命令行参数；启动、看输出、卡住和超时就停掉
  * 工作目录里有哪些文件（两台电脑之间对文件用）
"""
import glob
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time

log = logging.getLogger('codebuddy')

EFFORTS = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max')
MAX_FILE = 500 * 1024 * 1024
SKILL_MARK = '.from_workbuddy'      # 复制进来的技能文件夹里放这个标记，删的时候只删带标记的


def find_exe(command=''):
    """codebuddy 命令在哪；command 可以写命令名或完整路径，空 = 自动找。"""
    if command and os.path.exists(command):
        return command
    for name in ([command] if command else []) + ['codebuddy.cmd', 'codebuddy']:
        p = shutil.which(name)
        if p:
            return p
    return None


def home_dir(custom=''):
    """WorkBuddy 的数据目录。"""
    return str(custom or '').strip() or os.path.join(os.path.expanduser('~'), '.workbuddy')


def environ():
    return dict(os.environ, CODEBUDDY_SKIP_GIT_BASH_CHECK='1')


NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_models = {}


def models(exe):
    """codebuddy --help 里 --model 列出的可选模型（按命令记住；读不到返回空）。"""
    if not exe:
        return []
    if exe not in _models:
        got = []
        try:
            p = subprocess.run([exe, '--help'], capture_output=True, timeout=20, env=environ(), creationflags=NO_WINDOW)
            m = re.search(r'Currently supported:\s*\(([^)]*)\)', (p.stdout or b'').decode('utf-8', 'replace').replace('\n', ' '))
            got = [x.strip() for x in m.group(1).split(',') if x.strip()] if m else []
        except Exception as e:
            log.warning('读取 codebuddy 模型列表失败：%s', e)
        if not got:
            return []
        _models[exe] = got
    return _models[exe]


# ---------------------------------------------------------------- WorkBuddy 里的专家
def _expert_files(home):
    pattern = os.path.join(home, 'storage', '*', 'global', 'expert.json')
    files = glob.glob(pattern)
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return files


def _agent_file(path, agent):
    p = os.path.join(path or '', 'agents', f'{agent}.md')
    return p if os.path.isfile(p) else ''


def list_experts(home):
    """召唤过的专家，按最近使用排序。

    每项：{'agent': 英文名（唯一标识）, 'name': 显示名, 'profession': 职业, 'path': 插件目录,
          'type': 'agent' / 'team', 'usable': 本机能不能直接调用, 'note': 不能用的原因, 'about': 它自己的介绍}
    """
    out, seen = [], set()
    for f in _expert_files(home):
        try:
            with open(f, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
        except Exception as e:
            log.warning('读 WorkBuddy 专家列表失败（%s）：%s', f, e)
            continue
        recents = data.get('recents') if isinstance(data, dict) else data
        for x in recents or []:
            if not isinstance(x, dict):
                continue
            agent = str(x.get('agentName') or '').strip()
            if not agent or agent in seen:
                continue
            seen.add(agent)
            path = str(x.get('localPath') or '').strip()
            etype = str(x.get('expertType') or 'agent')
            note = ''
            if not _agent_file(path, agent):
                note = '本机找不到这个专家的文件（先在 WorkBuddy 里打开一次这个专家）'
            elif etype == 'team':
                note = '专家团（多个专家协作），还没测试过'
            name = str(x.get('assistantDisplayName') or x.get('name') or agent).strip()
            out.append({'agent': agent, 'name': name,
                        'profession': str(x.get('profession') or x.get('assistantProfession') or '').strip(),
                        'path': path, 'type': etype,
                        'usable': bool(_agent_file(path, agent)), 'note': note,
                        'about': describe(_agent_file(path, agent))})
    return out


_DESC = re.compile(r'^description:\s*(.+)$', re.M)


def describe(md_path, limit=200):
    """专家文件开头 description 那一行（专家自己的介绍，常常是英文）。"""
    if not md_path:
        return ''
    try:
        with open(md_path, 'r', encoding='utf-8', errors='ignore') as f:
            head = f.read(4000)
    except OSError:
        return ''
    m = _DESC.search(head)
    text = m.group(1).strip().strip('"\'') if m else ''
    return text[:limit]


# ---------------------------------------------------------------- 插件（MCP）
MCP_NAME = re.compile(r'[A-Za-z0-9_.\-]{1,60}')
OFFICE = 'wb-office'                # 程序自带的插件：读写 Excel、Word（office_tools.py），不用在 WorkBuddy 里装
_OFFICE_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'office_tools.py')


def office_ready():
    return os.path.isfile(_OFFICE_PY) and all(importlib.util.find_spec(m) for m in ('openpyxl', 'docx'))


def mcp_dir(root, names, folder, temp=()):
    """插件配置放哪：自带的那个只许动这件活的文件夹，文件夹写在配置里，所以每个文件夹各放一份。
    temp：这件活临时带的插件；另放一份，不然别人常开着的进程会以为插件设置变了，跟着重开。"""
    if temp:
        root = os.path.join(root, 'temp')
    return os.path.join(root, hashlib.sha1(os.path.abspath(folder).lower().encode('utf-8')).hexdigest()[:10]) if OFFICE in (names or []) else root


# 临时带上的插件里不给用的：删文件、改共享、换账号（2026-12-14）。微信里一句话就能派活，这几样收不回来
TEMP_DENY = {'google-drive': ('deleteItem', 'shareFile', 'addPermission', 'updatePermission', 'removePermission', 'manage_accounts',
                              'moveItem', 'restoreRevision', 'createCalendarEvent', 'updateCalendarEvent', 'deleteCalendarEvent')}


def mcp_deny_rules(temp):
    return ['DeferExecuteTool(mcp__%s__%s)' % (n, t) for n in temp or () for t in TEMP_DENY.get(n, ())]


def mcp_allow_rules(names):
    """['google-drive'] -> ['DeferExecuteTool(mcp__google-drive__*)']；名字不合规的丢掉。"""
    out = []
    for n in names or []:
        n = str(n or '').strip()
        if MCP_NAME.fullmatch(n):
            r = 'DeferExecuteTool(mcp__%s__*)' % n
            if r not in out:
                out.append(r)
    return out


def write_if_changed(path, text):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        old = open(path, encoding='utf-8').read() if os.path.exists(path) else None
        if old != text:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(text)
        return path
    except Exception as e:
        log.warning('写 WorkBuddy 插件配置失败：%s', e)
        return None


def mcp_names(home):
    """WorkBuddy / CodeBuddy 配置里开着的插件名（只读名字，不读命令和密钥），加上自带的。"""
    names, me = [], os.path.expanduser('~')
    for p in (os.path.join(home, 'mcp.json'), os.path.join(me, '.codebuddy.json'), os.path.join(me, '.codebuddy', 'mcp.json')):
        try:
            with open(p, encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            continue
        servers = data.get('mcpServers', data) if isinstance(data, dict) else {}
        for n, v in servers.items() if isinstance(servers, dict) else ():
            if isinstance(n, str) and n not in names and not (isinstance(v, dict) and v.get('disabled') is True):
                names.append(n)
    return [n for n in names if n != OFFICE] + ([OFFICE] if office_ready() else [])


def mcp_config_file(names, home, out_dir, folder=None, temp=()):
    """放行的插件里、在 WorkBuddy 桌面版配置（~/.workbuddy/mcp.json）里开着的，写成一份
    --mcp-config 文件，返回路径；没有返回 None。

    codebuddy -p 不读 WorkBuddy 桌面版的插件配置（实测），所以要显式传进去。folder：这件活的文件夹，自带的插件只许动它。
    temp：这件活临时要用的，在 WorkBuddy 里关着也带上（只是不平时带，设置还在）。"""
    names = [n for n in (names or []) if MCP_NAME.fullmatch(str(n or ''))]
    if not names:
        return None
    try:
        with open(os.path.join(home, 'mcp.json'), encoding='utf-8') as f:
            servers = (json.load(f) or {}).get('mcpServers') or {}
    except Exception:
        servers = {}
    picked = {n: servers[n] for n in names
              if n != OFFICE and isinstance(servers.get(n), dict) and (servers[n].get('disabled') is not True or n in (temp or ()))}
    picked = {n: {k: x for k, x in v.items() if k != 'disabled'} for n, v in picked.items()}
    if OFFICE in names and folder and office_ready():
        picked[OFFICE] = {'command': sys.executable, 'args': [_OFFICE_PY, '--mcp', os.path.abspath(folder)]}
    if not picked:
        return None
    return write_if_changed(os.path.join(out_dir, 'mcp.json'),
                            json.dumps({'mcpServers': picked}, ensure_ascii=False, indent=1))


# ---------------------------------------------------------------- 技能
def list_skills(home):
    """WorkBuddy 桌面版装的技能（~/.workbuddy/skills/<名>/SKILL.md）→ [{name, desc}]。"""
    root = os.path.join(home, 'skills')
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for n in names:
        p = os.path.join(root, n, 'SKILL.md')
        if not os.path.isfile(p):
            continue
        desc = ''
        try:
            with open(p, encoding='utf-8', errors='replace') as f:
                head = f.read(3000)
            m = re.search(r'^description:\s*(.+)$', head, re.M)
            desc = m.group(1).strip().strip('"\'')[:120] if m else ''
        except OSError:
            pass
        out.append({'name': n, 'desc': desc})
    return out


def tree_mtime(d):
    t = 0.0
    for root, _dirs, files in os.walk(d):
        for f in files:
            try:
                t = max(t, os.path.getmtime(os.path.join(root, f)))
            except OSError:
                pass
    return t


def sync_skills(task_dir, names, home):
    """把配置页勾选的 WorkBuddy 技能复制进专家工作目录的 .codebuddy/skills/。

    codebuddy -p 不读 WorkBuddy 桌面版的技能（~/.workbuddy/skills；2026-12-06 开发机实测只看得到内置的 loop），
    但认工作目录里的 .codebuddy/skills（实测放进去就列出来了）。源文件改过就重新复制；
    取消勾选的删掉（只删我们复制的，带 SKILL_MARK 的）。返回放好的技能名。"""
    names = [n for n in (names or [])
             if re.fullmatch(r'[^\\/:*?"<>|]{1,80}', str(n or '')) and n not in ('.', '..')]
    src_root = os.path.join(home, 'skills')
    dst_root = os.path.join(task_dir, '.codebuddy', 'skills')
    done = []
    for n in names:
        src, dst = os.path.join(src_root, n), os.path.join(dst_root, n)
        if not os.path.isfile(os.path.join(src, 'SKILL.md')):
            continue
        try:
            mark = os.path.join(dst, SKILL_MARK)
            fresh = os.path.isfile(mark) and open(mark, encoding='utf-8').read().strip() == str(tree_mtime(src))
            if not fresh:
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
                with open(mark, 'w', encoding='utf-8') as f:
                    f.write(str(tree_mtime(src)))
            done.append(n)
        except OSError as e:
            log.warning('复制技能 %s 失败：%s', n, e)
    try:
        for n in os.listdir(dst_root):
            d = os.path.join(dst_root, n)
            if n not in done and os.path.isfile(os.path.join(d, SKILL_MARK)):
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass
    return done


# ---------------------------------------------------------------- 主控带来的专家（配置页「内置专家」里写的）
KIT_TEXT = ('.md', '.txt', '.json', '.csv')


def unpack_kit(kit, root):
    """把主控写的专家（设定 + 他的技能原文）放成 CodeBuddy 认的插件文件夹 root/<英文名>/，返回和 list_experts 一样的一项。
    kit：{'agent', 'name', 'about', 'prompt', 'skills': {技能名: {相对路径: 文字}}}。只收文字；内容没变不重写（常开的进程靠改动时间认变没变）。"""
    agent = str(kit.get('agent') or '')
    if not re.fullmatch(r'\w[\w-]{0,59}', agent):
        raise ValueError('专家的编号不对：%s' % agent[:40])
    d = os.path.join(root, agent)

    def line(v):
        return json.dumps(' '.join(str(v or '').split())[:300], ensure_ascii=False)
    want = {'.codebuddy-plugin/plugin.json': json.dumps({'name': 'wb-' + agent.lower(), 'version': '1.0.0', 'description': 'WeChat assistant expert'}),
            'agents/%s.md' % agent: '---\nname: %s\ndescription: %s\n---\n%s\n' % (agent, line(kit.get('about') or kit.get('name')), str(kit.get('prompt') or '').strip())}
    for name, files in (kit.get('skills') or {}).items():
        for rel, text in files.items():
            rel = safe_rel('%s/%s' % (name, rel))
            if not rel.lower().endswith(KIT_TEXT):
                raise ValueError('技能里只能有文字文件：%s' % rel[:60])
            want['skills/' + rel] = str(text).replace('\r\n', '\n')
    for base, _dirs, files in os.walk(os.path.join(d, 'skills')):         # 去掉的资料删掉
        for f in files:
            p = os.path.join(base, f)
            if os.path.relpath(p, d).replace('\\', '/') not in want:
                os.remove(p)
                md = os.path.join(d, 'skills', os.path.relpath(p, os.path.join(d, 'skills')).split(os.sep)[0], 'SKILL.md')
                if os.path.isfile(md):
                    os.utime(md)
    for rel, text in want.items():
        if write_if_changed(os.path.join(d, *rel.split('/')), text) is None:
            raise OSError('写不了专家文件：%s' % rel)
    return {'agent': agent, 'name': str(kit.get('name') or agent), 'path': d, 'type': 'agent', 'usable': True}


# ---------------------------------------------------------------- 一件活怎么写成命令
def slim_tools(tools, job, expert=None):
    """只给它用得上的工具（--tools）：CodeBuddy 自带七十来个工具的说明每次都要带上。2026-12-13 实测一次请求：
    全带约 2.1 万 token，只留读写、看图约 6 千；加技能、插件用得着的那几个也就多几百，照样能用。
    能读文件的都带上 ViewImage：Read 看不了图片，少了它会瞎猜图上写什么（实测）。专家团要派给别的专家，照旧全带。"""
    if not job.get('slim') or (expert or {}).get('type') == 'team':
        return []
    names = [re.sub(r'\(.*', '', t).strip() for t in tools]
    if not names or not all(re.fullmatch(r'[A-Za-z]+', n) for n in names):
        return []
    if 'Read' in names:
        names.append('ViewImage')
    if job.get('skills') or os.path.isdir(os.path.join((expert or {}).get('path') or '', 'skills') if (expert or {}).get('path') else ''):
        names.append('Skill')
    if job.get('mcp'):
        names += ['ToolSearch', 'DeferExecuteTool', 'WaitForMcpServers']      # 最后一个：插件启动慢时等它连上，少了就一直找不到工具
    return ['--tools', ','.join(dict.fromkeys(names))]


def build_args(exe, job, expert=None, mcp_file=None, skip=False):
    """job：{'session' 对话号, 'resume' 是不是续上, 'model', 'effort', 'tools' 放行的工具, 'mcp' 放行的插件,
    'mcp_temp' 其中这件活临时带的,
    'skills', 'slim', 'kit' 主控自己写的专家}，缺了当没有。expert：list_experts() 里的一项，给了就让这个专家来做。
    接着同一段对话做：第一次 --session-id 新建，之后 --resume 续上，要在同一个目录里跑。
    skip：跳过所有确认，只有本机模式、用户自己打开过才会是 True。"""
    args = [exe, '-p']
    if expert:
        args += ['--plugin-dir', expert['path'], '--agent', expert['agent']]
    if job.get('session'):
        args += ['--resume' if job.get('resume') else '--session-id', job['session']]
    if skip:
        args.append('--dangerously-skip-permissions')
    else:
        tools = job.get('tools') or []
        args += ['--permission-mode', 'acceptEdits']
        if tools:
            args += ['--allowedTools', ','.join(tools)]
            args += slim_tools(tools, job, expert)
        rules = mcp_allow_rules(job.get('mcp'))
        if rules:
            # MCP 工具都经 DeferExecuteTool 调用；--allowedTools 对它无效（实测），要写进 settings 的
            # permissions.allow，按插件名限定，没列的插件仍然拒绝
            deny = mcp_deny_rules(job.get('mcp_temp'))
            args += ['--settings', json.dumps({'permissions': dict({'allow': rules}, **({'deny': deny} if deny else {}))})]
    if mcp_file:
        args += ['--mcp-config', mcp_file]
    return args + pick_model(job.get('model'), job.get('effort'))


def pick_model(model='', effort=''):
    return (['--model', model] if model else []) + (['--effort', effort] if effort in EFFORTS else [])


def test_args(exe, expert, model='', effort=''):
    """配置页「测试」：让专家用一句话介绍自己，不给它任何工具。"""
    return [exe, '-p', '--plugin-dir', expert['path'], '--agent', expert['agent'], '--tools', '', '--max-turns', '1'] \
        + pick_model(model, effort)


TEST_PROMPT = '用一句话介绍你是谁、擅长做什么'


def search_args(exe, model='', effort=''):
    """联网搜索：只开两个上网的工具，不能写文件、不能执行命令。"""
    return [exe, '-p', '--permission-mode', 'default', '--allowedTools', 'WebSearch,WebFetch'] + pick_model(model, effort)


def keep_stamp(task_dir, expert, mcp_dir):
    """常开的进程启动后就不再看这些文件：专家内容、插件设置、技能变了就要重开。"""
    paths = [os.path.join(mcp_dir, 'mcp.json')]
    if expert and expert.get('path'):
        paths.append(os.path.join(expert['path'], 'agents', expert['agent'] + '.md'))
    out = []
    for p in paths:
        try:
            out.append(os.path.getmtime(p))
        except OSError:
            out.append(0)
    skills = os.path.join(task_dir, '.codebuddy', 'skills')
    return str(out + ([sorted(os.listdir(skills)), tree_mtime(skills)] if os.path.isdir(skills) else []))


# ---------------------------------------------------------------- 启动、看输出
class Stalled(Exception):
    """codebuddy 好久一点输出都没有（模型卡住）。"""


def session_missing(text):
    return 'no conversation found' in (text or '').lower()


def login_needed(text):
    t = text or ''
    return 'Authentication required' in t or '/login' in t


class Stream:
    """一行行喂 stream-json；途中的话交给 on_text。"""
    def __init__(self, on_text):
        self.on_text = on_text
        self.said = ''
        self.result = None
        self.error = ''
        self.raw = []

    def feed(self, line):
        line = line.strip()
        if not line:
            return
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            self.raw.append(line)
            return
        kind = ev.get('type')
        if kind == 'result':
            self.result = str(ev.get('result') or '')
            if ev.get('is_error'):
                self.error = self.result or str(ev.get('subtype') or ev.get('error') or '出错')
        elif kind == 'error':
            self.error = str(ev.get('error') or line)
        elif kind == 'assistant' and not ev.get('parent_tool_use_id'):
            content = (ev.get('message') or {}).get('content')
            for c in content if isinstance(content, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get('type') == 'text' and str(c.get('text') or '').strip():
                    self._flush()
                    self.said = str(c['text'])
                elif c.get('type') == 'tool_use':
                    self._flush()

    def _flush(self):
        t, self.said = self.said, ''
        if t:
            try:
                self.on_text(t)
            except Exception:
                log.exception('发专家途中的话失败')

    def output(self):
        """(正式答复, 出错信息)。"""
        if self.error:
            return self.error, self.error
        if self.result is not None:
            return (self.result.strip() or self.said), ''
        return (self.said or '\n'.join(self.raw)), ''


def kill_tree(proc):
    try:
        import psutil
        parent = psutil.Process(proc.pid)
        for ch in parent.children(recursive=True):
            ch.kill()
        parent.kill()
        return
    except Exception:
        pass
    if sys.platform == 'win32':
        subprocess.call(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc.kill()


def run_once(args, prompt, cwd, timeout, on_text=None, stall=0):
    """真正启动 codebuddy。返回 (退出码, stdout, stderr)；超时抛 TimeoutError。
    on_text：给了就一边干活一边把它途中说的话交出来（stdout 仍然只是最后的答复）。
    stall：这么多秒一行输出都没有就当卡住，停掉并抛 Stalled（要用 stream-json 才看得到动静）。"""
    if on_text or stall:
        return run_stream(args, prompt, cwd, timeout, on_text or (lambda _t: None), stall)
    proc = subprocess.Popen(args, cwd=cwd, env=environ(), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    try:
        out, err = proc.communicate(prompt.encode('utf-8'), timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        proc.communicate()
        raise TimeoutError
    return proc.returncode, out.decode('utf-8', 'replace'), err.decode('utf-8', 'replace')


def run_stream(args, prompt, cwd, timeout, on_text, stall=0):
    proc = subprocess.Popen(list(args) + ['--output-format', 'stream-json'], cwd=cwd, env=environ(),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=NO_WINDOW)
    timed_out = threading.Event()
    stalled = threading.Event()
    last = [time.time()]

    def stop():
        timed_out.set()
        kill_tree(proc)

    def watch():                   # 好久一行输出都没有 = 卡住
        while proc.poll() is None and not timed_out.is_set():
            if time.time() - last[0] > stall:
                stalled.set()
                kill_tree(proc)
                return
            time.sleep(1)

    def feed_in():
        try:
            proc.stdin.write(prompt.encode('utf-8'))
            proc.stdin.close()
        except OSError:
            pass
    err = []
    readers = [threading.Thread(target=feed_in, daemon=True),
               threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)]
    timer = threading.Timer(timeout, stop)
    timer.daemon = True
    timer.start()
    if stall:
        readers.append(threading.Thread(target=watch, daemon=True))
    st = Stream(on_text)
    try:
        for t in readers:
            t.start()
        for line in proc.stdout:
            last[0] = time.time()
            st.feed(line.decode('utf-8', 'replace'))
        proc.wait()
        readers[1].join(5)
    finally:
        timer.cancel()
        if proc.poll() is None:
            kill_tree(proc)
    if stalled.is_set():
        raise Stalled(f'{int(stall)} 秒没有任何动静')
    if timed_out.is_set():
        raise TimeoutError
    text, error = st.output()
    err_text = b''.join(err).decode('utf-8', 'replace')
    code = proc.returncode
    if error and not code and not session_missing(error):
        code = 1
    return code, text, (error or err_text) if code else err_text


# ---------------------------------------------------------------- 工作目录里有什么（两台电脑之间对文件）
def safe_rel(rel):
    """对方说的相对路径能不能用：不许跑到文件夹外面去，也不碰点开头的（技能、设置）。"""
    rel = str(rel or '').replace('\\', '/')
    parts = rel.split('/')
    if not rel or re.search(r'[:*?"<>|\x00-\x1f]', rel) or any(not p or p.startswith('.') or p != p.strip() for p in parts):
        raise ValueError('路径不对：%s' % rel[:80])
    return rel


def scan(folder):
    """{相对路径: [大小, 改动时间毫秒]}。点开头的、Office 的临时文件、太大的不算。"""
    out = {}
    for base, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for f in files:
            if f.startswith(('.', '~$')):
                continue
            p = os.path.join(base, f)
            try:
                st = os.stat(p)
                rel = safe_rel(os.path.relpath(p, folder))
            except (OSError, ValueError):
                continue
            if st.st_size > MAX_FILE:
                log.warning('文件太大，不传：%s', f)
                continue
            out[rel] = [st.st_size, st.st_mtime_ns // 1000000]
    return out


def place(path, folder, rel, ms):
    """把收到的文件放到 folder 的 rel，改动时间跟原来一样（下次对文件靠它认没变过）。"""
    dst = os.path.join(folder, *safe_rel(rel).split('/'))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(path, dst)
    os.utime(dst, ns=(int(ms) * 1000000,) * 2)
    return dst
