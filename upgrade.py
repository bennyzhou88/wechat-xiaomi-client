# -*- coding: utf-8 -*-
"""
被控端换新版（2026-12-11）：主控把新版的文件传过来，核对过先放在 update/new，等手上的活做完就退出，
由 run.py 换上再打开；新版打不开、连不上主控，就换回原来的。

update/job.json 的 state：ready 等着换 → copying 正在换 → trial 换上了，还没连上主控 → ok；不行就是 failed。
"""
import contextlib
import hashlib
import hmac
import json
import os
import re
import shutil
import time

TRIAL = 300                   # 换上以后这么久没连上主控，就换回原来的
ENV = 'WX_CLIENT_RUN'         # run.py 打开 agent.py 时带上：说明它会换新版
_KEEP = {'config.json', 'requirements.installed.txt', 'license'}
_DIRS = {'logs', 'temp', 'work', 'update', 'webcache', 'album', 'tunnel', '__pycache__', '.git'}
_TYPES = ('.py', '.txt', '.md', '.bat')


def allowed(rel):
    """能换的只有程序自己的文件；设置、记录、别的地方一律不许碰。"""
    parts = str(rel).split('/')
    if len(parts) > 3 or any(not re.fullmatch(r'[\w-][\w.-]*|\.gitignore', p) or p.endswith('.') for p in parts):
        return False
    low = [p.lower() for p in parts]
    return not (set(low[:-1]) & _DIRS or low[-1] in _KEEP or low[-1].startswith('config.json')) \
        and (low[-1].endswith(_TYPES) or low[-1] in ('version', '.gitignore'))


def sign(token, raw):
    return hmac.new(str(token).encode(), b'update\n' + raw.encode('utf-8'), hashlib.sha256).hexdigest()


def sha(path):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()


# ---------------------------------------------------------------- 记录
def _dir(here, *more):
    return os.path.join(here, 'update', *more)


def _again(fn):
    """Windows 上别的线程、杀毒软件正开着这个文件时会被拒绝：等一下再试。"""
    for i in range(20):
        try:
            return fn()
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.1)


def read(here):
    def get():
        with open(_dir(here, 'job.json'), encoding='utf-8') as f:
            return json.load(f)
    try:
        d = _again(get)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write(here, job):
    os.makedirs(_dir(here), exist_ok=True)
    tmp = _dir(here, 'job.json.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(job, f, ensure_ascii=False, indent=1)
    _again(lambda: os.replace(tmp, _dir(here, 'job.json')))


def _put(src, dst):
    """一个文件要么是旧的、要么是新的，不会只写了一半。"""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst + '.new')
    for i in range(5):
        try:
            os.replace(dst + '.new', dst)
            return
        except PermissionError:                    # 杀毒软件正看着它
            if i == 4:
                raise
            time.sleep(0.5)


# ---------------------------------------------------------------- 收（agent.py 用）
def stage(here, token, run, raw, mac, files):
    """核对主控传来的新版，放进 update/new。files：[(相对路径, 本机上收到的文件)]。不对抛 ValueError。"""
    if not hmac.compare_digest(str(mac), sign(token, raw)):
        raise ValueError('更新包的签名不对，没有收')
    m = json.loads(raw)
    if m.get('run') != run:
        raise ValueError('这个更新包是给上一次启动的，请再点一次')
    got = dict(files)
    if set(got) != set(m['files']) or not {'agent.py', 'run.py', 'wxlink.py', 'upgrade.py', 'requirements.txt', 'VERSION'} <= set(got):
        raise ValueError('更新包不完整')
    if read(here).get('state') in ('copying', 'trial'):
        raise ValueError('上一次更新还没完')
    new = _dir(here, 'new')
    shutil.rmtree(new, ignore_errors=True)
    for rel, path in got.items():
        if not allowed(rel):
            raise ValueError('更新包里有不该有的文件：%s' % rel)
        with open(path, 'rb') as f:
            data = f.read()
        if hashlib.sha256(data).hexdigest() != m['files'][rel]:
            raise ValueError('%s 传坏了' % rel)
        if rel.endswith('.py'):
            try:
                compile(data, rel, 'exec')
            except (SyntaxError, ValueError) as e:
                raise ValueError('这台电脑的 Python 读不了新版（%s：%s）' % (rel, e))
        dst = os.path.join(new, *rel.split('/'))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, 'wb') as f:
            f.write(data)
    write(here, {'id': str(m['id']), 'ver': str(m['ver']), 'state': 'staged', 'files': sorted(got), 'at': int(time.time()), 'text': ''})


def mark(here, state, text=''):
    write(here, dict(read(here), state=state, text=text, at=int(time.time())))


# ---------------------------------------------------------------- 换（run.py 用，这时 agent.py 没在跑）
def begin(here):
    """有等着换的就换上。上次换到一半断了电、或者新版开了几次都没连上：换回原来的。"""
    job = read(here)
    state = job.get('state')
    if state == 'staged':                          # 等空闲时窗口被关了：这会儿正好没在干活
        state = 'ready'
    if state == 'copying':
        return back(here, '换到一半中断了')
    if state == 'trial':
        job['starts'] = job.get('starts', 1) + 1
        write(here, job)
        return back(here, '新版开了几次都没连上主控') if job['starts'] > 3 else True
    if state != 'ready':
        return False
    old, new = _dir(here, 'old'), _dir(here, 'new')
    try:
        shutil.rmtree(old, ignore_errors=True)
        has = []
        for rel in job['files']:
            p = os.path.join(here, *rel.split('/'))
            if os.path.exists(p):
                has.append(rel)
                _put(p, os.path.join(old, *rel.split('/')))
        job.update(state='copying', had=has, starts=1)
        write(here, job)
        for rel in job['files']:
            src, dst = os.path.join(new, *rel.split('/')), os.path.join(here, *rel.split('/'))
            if rel.lower().endswith('.bat') and os.path.exists(dst) and sha(src) != sha(dst) and os.path.basename(dst) == '启动.bat':
                continue                           # 正在运行的批处理改不得，会从改过的地方接着读
            _put(src, dst)
        job['state'] = 'trial'
        write(here, job)
        print('换上了新版 %s' % job['ver'], flush=True)
        return True
    except Exception as e:
        return back(here, '没换上：%s' % e)


def back(here, why):
    """换回原来的。没有正在换的就什么都不做，返回 False。"""
    job = read(here)
    if job.get('state') not in ('ready', 'copying', 'trial'):
        return False
    had = job.get('had')
    for rel in job['files'] if had is not None else ():
        p = os.path.join(here, *rel.split('/'))
        if rel in had:
            _put(os.path.join(_dir(here, 'old'), *rel.split('/')), p)
        else:
            with contextlib.suppress(OSError):
                os.remove(p)
    job.update(state='failed', text=job.get('why') or why, at=int(time.time()))
    write(here, job)
    print('新版 %s 没用成（%s），换回原来的了' % (job.get('ver'), job['text']), flush=True)
    return True


def trial(here):
    return read(here).get('state') == 'trial'
