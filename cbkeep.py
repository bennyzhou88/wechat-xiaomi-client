# -*- coding: utf-8 -*-
"""CodeBuddy 常开（2026-12-11 用户要求：启动一次，后面一直用它）。

以前每说一句都新开一个 `codebuddy -p`，做完就退出；现在用 `--input-format stream-json` 让进程做完不退，
同一段对话接着说就直接喂给它（开发机实测：接着问 2 秒左右，重新启动 + --resume 要 6～7 秒，服务商的缓存也命中得更多）。

  * 一段对话（同事 + 专家）一个进程：专家、工作目录、模型都是启动参数，换不了，所以不能所有人共用一个。
  * 参数、插件、专家内容变了 → 关掉旧的，带 --resume 重开；进程死了也一样，对话在磁盘上，不会丢。
  * 闲够 minutes 分钟就关；最多同时留 most 个，超了关最久没用的。
  * 预热（`--prewarm`，官方功能）：另外常备一个启动好、什么都没绑的空进程（Spare），要新开（换话题、换专家、
    换模型、续旧对话）时通过命名管道把平常的启动参数发给它，马上能用；用掉一个就再备一个，SPARE_HOURS 小时换新的。
    备用的起不来、没反应 → 照旧冷启动；唤醒后什么都没输出就退出 → 冷启动重做，一小时内不再预热。
  * 命令行版对话开始后专家就锁定（官方 /agent-mode 说明），不能在同一段对话里换专家，所以用预热而不是切换。
  * 机器人退出时关掉。预热的进程在机器人被强关后不会自己退出（实测），所以都放进 Windows 的 Job：
    机器人一没，系统连带关掉它们。
"""
import json
import logging
import os
import queue
import subprocess
import threading
import time
import uuid

import cbexec
from cbexec import Stalled, Stream, session_missing

log = logging.getLogger('codebuddy')

SPARE_HOURS = 6
PIPE = r'\\.\pipe\codebuddy-prewarm-'
_STREAM = ['--input-format', 'stream-json', '--output-format', 'stream-json']


_job = None


def _tie_to_us(proc):
    """放进「关闭就全杀」的 Job：本程序不管怎么退出，系统都会关掉它和它的子进程。"""
    global _job
    if os.name != 'nt':
        return
    import ctypes
    from ctypes import wintypes as w
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateJobObjectW.restype = w.HANDLE
    k.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
    k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    if _job is None:
        class Basic(ctypes.Structure):
            _fields_ = [('a', ctypes.c_int64), ('b', ctypes.c_int64), ('LimitFlags', w.DWORD),
                        ('c', ctypes.c_size_t), ('d', ctypes.c_size_t), ('e', w.DWORD),
                        ('f', ctypes.c_size_t), ('g', w.DWORD), ('h', w.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [('Basic', Basic), ('io', ctypes.c_uint64 * 6), ('m', ctypes.c_size_t * 4)]
        info = Extended()
        info.Basic.LimitFlags = 0x2000           # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        job = k.CreateJobObjectW(None, None)
        if not job or not k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), '建 Job 失败')
        _job = job
    if not k.AssignProcessToJobObject(_job, int(proc._handle)):
        raise OSError(ctypes.get_last_error(), '放进 Job 失败')


def _popen(args, cwd):
    p = subprocess.Popen(list(args), cwd=cwd, env=cbexec.environ(),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         creationflags=cbexec.NO_WINDOW)
    try:
        _tie_to_us(p)
    except Exception as e:
        log.warning('CodeBuddy 进程没能绑到机器人上（机器人被强关时它可能留在后台）：%s', e)
    return p


def _pipe_call(pid, msg, wait=5):
    """给预热进程发一行 JSON，读一行回来；连不上、没反应返回 None。"""
    got = []

    def work():
        try:
            with open(PIPE + pid, 'r+b', buffering=0) as f:
                f.write((json.dumps(msg, ensure_ascii=False) + '\n').encode('utf-8'))
                buf = b''
                while b'\n' not in buf:
                    part = f.read(4096)
                    if not part:
                        break
                    buf += part
            got.append(json.loads(buf.decode('utf-8')))
        except (OSError, ValueError):
            pass
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(wait)
    return got[0] if got else None


class Spare:
    """一个预热好、还没绑目录和专家的 codebuddy。"""

    def __init__(self, exe, idle):
        self.exe = exe
        self.born = time.time()
        self.id = 'wb' + uuid.uuid4().hex[:12]
        os.makedirs(idle, exist_ok=True)
        self.p = _popen([exe, '--prewarm', '--prewarm-id', self.id], idle)

    def alive(self):
        return self.p.poll() is None

    def activate(self, args, cwd, wait=5):
        """刚启动、还没热好就等一会儿（怎么也比从头启动快）。成功返回 True。"""
        end = time.time() + wait
        while self.alive() and time.time() < end:
            r = _pipe_call(self.id, {'cmd': 'ping'}, 2)
            if r and r.get('status') == 'idle':
                r = _pipe_call(self.id, {'cmd': 'activate', 'cwd': os.path.abspath(cwd), 'args': list(args)})
                return bool(r and r.get('ok'))
            time.sleep(0.1)
        return False

    def close(self):
        if self.alive():
            cbexec.kill_tree(self.p)


def split_session(args):
    """(去掉对话号的参数, 对话号, 是不是续上)。"""
    rest, sid, resume = [], '', False
    it = iter(args)
    for a in it:
        if a in ('--session-id', '--resume'):
            sid, resume = next(it, ''), a == '--resume'
        else:
            rest.append(a)
    return rest, sid, resume


class Proc:
    def __init__(self, args, cwd, sign, spare=None):
        self.sign = sign
        self.warm = False
        self.seen = False                    # 有没有输出过东西
        self.last = time.time()
        self.turns = 0
        self.busy = False
        self.lines = queue.Queue()
        self.err = []
        if spare is not None:
            if spare.exe == args[0] and spare.activate(list(args[1:]) + _STREAM, cwd):
                self.p, self.warm = spare.p, True
            else:
                spare.close()
        if not self.warm:
            self.p = _popen(list(args) + _STREAM, cwd)
        self._err_thread = threading.Thread(target=self._read_err, daemon=True)
        threading.Thread(target=self._read_out, daemon=True).start()
        self._err_thread.start()

    def _read_out(self):
        for line in self.p.stdout:
            self.lines.put(line.decode('utf-8', 'replace'))
        self.lines.put(None)

    def _read_err(self):
        for line in self.p.stderr:
            self.err.append(line.decode('utf-8', 'replace'))
            del self.err[:-50]

    def alive(self):
        return self.p.poll() is None

    def close(self):
        if self.alive():
            cbexec.kill_tree(self.p)

    def _say(self, msg):
        try:
            self.p.stdin.write((json.dumps(msg, ensure_ascii=False) + '\n').encode('utf-8'))
            self.p.stdin.flush()
        except OSError:
            pass                             # 已经退出了：接着读会读到结束

    def _refuse(self, line):
        """要用没放行的工具时，常开的进程会问一声「允许吗」然后一直等；后台没人点，马上回不允许，让它换个办法
        （2026-12-14 实机：干等了 180 秒，被当成模型卡住）。是在问就返回 True。"""
        if '"control_request"' not in line:
            return False
        try:
            ev = json.loads(line)
        except ValueError:
            return False
        if not isinstance(ev, dict) or ev.get('type') != 'control_request':
            return False
        req = ev.get('request') or {}
        if req.get('subtype') == 'can_use_tool':
            log.info('CodeBuddy 想用没放行的 %s，没答应', req.get('tool_name'))
            self._say({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': ev.get('request_id'), 'response': {
                'behavior': 'deny', 'message': '这个没有放行，后台也没有人能点允许。换个办法，或者直说做不了。'}}})
        else:
            self._say({'type': 'control_response', 'response': {'subtype': 'error', 'request_id': ev.get('request_id'), 'error': 'not supported'}})
        return True

    def turn(self, prompt, timeout, on_text, stall):
        """说一句，等它做完。返回 (退出码, 答复, 出错信息)；卡住抛 Stalled，超时抛 TimeoutError（调用方关掉进程）。"""
        while True:                          # 上一轮说完以后冒出来的零碎输出不算这一轮的
            try:
                if self.lines.get_nowait() is None:
                    self.lines.put(None)
                    break
            except queue.Empty:
                break
        self.err.clear()
        msg = {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': prompt}]}}
        self._say(msg)
        st = Stream(on_text or (lambda _t: None))
        end, quiet = time.time() + timeout, time.time()
        while True:
            now = time.time()
            if now >= end:
                raise TimeoutError
            if stall and now - quiet > stall:
                raise Stalled(f'{int(stall)} 秒没有任何动静')
            try:
                line = self.lines.get(timeout=min(1.0, end - now))
            except queue.Empty:
                continue
            if line is None:                 # 进程退出了（续不上对话、没登录、启动参数不对…）
                code = self.p.wait()
                self._err_thread.join(5)
                text, error = st.output()
                err = error or ''.join(self.err)
                if not code and st.result is None and not session_missing(text + err):
                    code = 1
                return code, text, err
            quiet, self.seen = time.time(), True
            if self._refuse(line):
                continue
            st.feed(line)
            if st.result is not None:
                break
        self.turns += 1
        self.last = time.time()
        text, error = st.output()
        return (1, text, error) if error and not session_missing(error) else (0, text, '')


class Pool:
    def __init__(self, options, factory=Proc):
        """options()：现在的设置 {'on' 做完不关, 'minutes' 闲多久关, 'most' 最多留几个,
        'exe' 要预热就给命令的位置、不要就是 None, 'idle' 预热的进程待在哪个文件夹}；每次用都重新问。"""
        self.options = options
        self.factory = factory
        self.procs = {}                      # (工作目录, 对话号) → Proc
        self.lock = threading.Lock()
        self.reaper = None
        self.spare = None
        self.no_spare_until = 0
        self.wake = threading.Event()

    def run(self, args, prompt, cwd, timeout, on_text=None, stall=0, stamp=''):
        """和 cbexec.run_once 一样返回 (退出码, 答复, 出错信息)，只是做完不关。"""
        rest, sid, resume = split_session(args)
        key, sign = (os.path.abspath(cwd), sid), (tuple(rest), stamp)
        with self.lock:
            pr = self.procs.get(key)
            if pr is not None and (not resume or pr.sign != sign or not pr.alive()):
                self.procs.pop(key).close()
                pr = None
            if pr is None:
                pr = self.procs[key] = self._open(args, cwd, sign)
            else:
                log.info('CodeBuddy 接着用开着的（第 %d 句）', pr.turns + 1)
            pr.busy = True
        keep = False
        try:
            code, text, err = pr.turn(prompt, timeout, on_text, stall)
            if code and getattr(pr, 'warm', False) and not pr.seen and not session_missing(text + err):
                log.warning('预热的 CodeBuddy 没干活就退出了，重新启动一个：%s', err.strip()[-200:])
                with self.lock:
                    self.no_spare_until = time.time() + 3600
                    pr.close()
                    pr = self.procs[key] = self.factory(args, cwd, sign)
                    pr.busy = True
                code, text, err = pr.turn(prompt, timeout, on_text, stall)
            keep = code == 0 and pr.alive()
            return code, text, err
        finally:
            with self.lock:
                pr.busy = False
                if not keep:
                    if self.procs.get(key) is pr:
                        del self.procs[key]
                    pr.close()
            self.sweep()
            self._start_reaper()

    def _open(self, args, cwd, sign):
        """新开一个：有预热好的就用它（拿着 self.lock 调）。"""
        spare, self.spare = self.spare, None
        if spare is None:
            return self.factory(args, cwd, sign)
        pr = self.factory(args, cwd, sign, spare)
        if pr.warm:
            log.info('CodeBuddy 用上了提前备好的')
        self.wake.set()                      # 再备一个
        return pr

    def warm_up(self):
        """该有备用的就备一个，不该有的关掉。"""
        o = self.options()
        exe = o['exe'] if time.time() >= self.no_spare_until else None
        with self.lock:
            s = self.spare
            if s is not None and (not exe or s.exe != exe or not s.alive() or time.time() - s.born > SPARE_HOURS * 3600):
                self.spare = None
                if not s.alive():            # 自己退出了（旧版 codebuddy 不认 --prewarm 等）：别一直重开
                    self.no_spare_until = time.time() + 3600
                    exe = None
                    log.info('预热的 CodeBuddy 自己退出了，先不预热（照常启动，只是慢几秒）')
                s.close()
            if exe and self.spare is None:
                self.spare = Spare(exe, o['idle'])

    def start(self):
        """启动后调一次：备好第一个，之后由清理线程照看。"""
        self._start_reaper()
        self.wake.set()

    def sweep(self):
        """关掉闲太久的、超出个数的、已经死了的。"""
        o = self.options()
        idle, most, on = o['minutes'] * 60, o['most'], o['on']
        with self.lock:
            free = sorted((k for k, p in self.procs.items() if not p.busy), key=lambda k: self.procs[k].last)
            extra = len(self.procs) - most
            for k in free:
                p = self.procs[k]
                if not on or extra > 0 or not p.alive() or time.time() - p.last > idle:
                    del self.procs[k]
                    p.close()
                    extra -= 1

    def _start_reaper(self):
        with self.lock:
            if self.reaper is not None:
                return

            def loop():
                while True:
                    self.wake.wait(30)
                    self.wake.clear()
                    try:
                        self.sweep()
                        self.warm_up()
                    except Exception as e:
                        log.debug('清理常开的 CodeBuddy 失败：%s', e)
            self.reaper = threading.Thread(target=loop, name='codebuddy-keep', daemon=True)
            self.reaper.start()

    def close_all(self):
        with self.lock:
            for p in self.procs.values():
                p.close()
            self.procs.clear()
            if self.spare is not None:
                self.spare.close()
                self.spare = None

