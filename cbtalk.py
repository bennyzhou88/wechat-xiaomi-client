# -*- coding: utf-8 -*-
"""
看专家干活的过程（2026-12-11）：读 CodeBuddy 自己存的对话记录，只读不改。

CodeBuddy 按「在哪个文件夹运行」分开存：~/.codebuddy/projects/<文件夹路径，冒号去掉、斜杠换成横杠>/<对话号>.jsonl，
一行一件事。这里整理成一条条 {'t' 毫秒, 'kind', 'name', 'text'}，kind：
    ask 派的活　think 它想的　tool 用了什么工具　result 工具给的结果　say 它说的话　note CodeBuddy 自己插进去的提醒
和 cbexec.py 一样不许导入业务代码，本机和被控端共用。
"""
import json
import os
import re

MAX_ITEMS, MAX_TEXT = 400, 6000        # 一段对话最多给这么多条（留最后的），一条最多这么多字
MAX_TALKS = 100
TALK_ID = re.compile(r'[\w\-]{8,80}')


def projects_dir():
    return os.path.join(os.environ.get('CODEBUDDY_CONFIG_DIR') or os.path.join(os.path.expanduser('~'), '.codebuddy'), 'projects')


def cut(text):
    text = str(text or '').strip()
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + '\n……（后面还有 %d 字）' % (len(text) - MAX_TEXT)


def title_of(text):
    """对话的标题：派活那句话的第一行。"""
    return next((x.strip()[:60] for x in str(text or '').splitlines() if x.strip()), '')


def _lines(path):
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:             # 正在写的最后半行
                continue
            if isinstance(ev, dict):
                yield ev


def _folder(work_dir, root=None):
    """这个工作文件夹的对话存在哪；没有返回 None。"""
    root = root or projects_dir()
    want = re.sub(r'[\\/]', '-', os.path.abspath(work_dir).replace(':', '')).lower()
    try:
        name = next((n for n in os.listdir(root) if n.lower() == want), None)
    except OSError:
        return None
    return os.path.join(root, name) if name else None


def _same(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _text(content):
    if isinstance(content, dict):
        content = [content]
    if isinstance(content, list):
        return '\n'.join(str(c.get('text') or '') for c in content if isinstance(c, dict) and c.get('text'))
    return str(content or '')


def talks(work_dir, root=None):
    """这个文件夹里有过哪些对话，新的在前：[{'id','t','title'}]。"""
    d = _folder(work_dir, root)
    out = []
    for n in os.listdir(d) if d else ():
        p = os.path.join(d, n)
        if not n.endswith('.jsonl') or not TALK_ID.fullmatch(n[:-6]):
            continue
        for ev in _lines(p):
            if ev.get('type') == 'message' and ev.get('role') == 'user':
                # 「a\b」和「a-b」两个文件夹的名字会变成一样，再核对一下
                if not ev.get('cwd') or _same(ev['cwd'], work_dir):
                    out.append({'id': n[:-6], 't': int(os.path.getmtime(p) * 1000), 'title': title_of(_text(ev.get('content')))})
                break
    out.sort(key=lambda x: -x['t'])
    return out[:MAX_TALKS]


def talk(work_dir, talk_id, root=None):
    """一段对话从头到尾。"""
    d = _folder(work_dir, root)
    p = os.path.join(d, talk_id + '.jsonl') if d and TALK_ID.fullmatch(str(talk_id or '')) else ''
    if not os.path.isfile(p):
        raise LookupError('这段对话找不到了')
    out = []

    def add(ev, kind, text, name=''):
        if str(text or '').strip():
            out.append({'t': ev.get('timestamp') or 0, 'kind': kind, 'name': name, 'text': cut(text)})
    for ev in _lines(p):
        kind = ev.get('type')
        if kind == 'message':
            text = _text(ev.get('content'))
            add(ev, 'say' if ev.get('role') != 'user' else 'note' if text.startswith('<system-reminder') else 'ask', text)
        elif kind == 'reasoning':
            add(ev, 'think', _text(ev.get('rawContent') or ev.get('content')))
        elif kind == 'function_call':
            add(ev, 'tool', pretty(ev.get('arguments')), str(ev.get('name') or ''))
        elif kind == 'function_call_result':
            add(ev, 'result', _text(ev.get('output')), str(ev.get('name') or ''))
    return out[-MAX_ITEMS:]


def pretty(args):
    """工具的参数：{"file_path": "a.txt"} → 「file_path：a.txt」一行一个。"""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return args
    if not isinstance(args, dict):
        return str(args or '')
    return '\n'.join('%s：%s' % (k, v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)) for k, v in args.items()) or '（没有参数）'
