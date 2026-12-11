# -*- coding: utf-8 -*-
"""
程序自己直接用 WorkBuddy 里装的插件（MCP），不经过 CodeBuddy、不用模型（2026-12-11）。

插件怎么启动、登录信息是什么，都在这台电脑的 ~/.workbuddy/mcp.json 里，这里照着启动它，
用标准输入输出说话（一行一个 JSON）。登录信息不出这台电脑，也不写进日志。
和 cbexec.py 一样不许导入业务代码，本机和被控端共用。
"""
import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time

import cbexec

log = logging.getLogger('codebuddy')

IDLE = 300                      # 这么久没用就关掉
START = 40                      # 启动最多等这么久


class PluginError(RuntimeError):
    """插件用不了、没做成（文字给人看）。"""


def server_config(name, home):
    """mcp.json 里这个插件的启动办法；没装、关着抛 PluginError。"""
    try:
        with open(os.path.join(home, 'mcp.json'), encoding='utf-8-sig') as f:
            got = ((json.load(f) or {}).get('mcpServers') or {}).get(name)
    except (OSError, ValueError):
        got = None
    if not isinstance(got, dict) or not got.get('command'):
        raise PluginError('那台电脑的 WorkBuddy 里没装插件「%s」' % name)
    if got.get('disabled'):
        raise PluginError('插件「%s」在 WorkBuddy 里是关着的，先打开' % name)
    return got


class _Proc:
    def __init__(self, cfg):
        exe = shutil.which(str(cfg['command'])) or str(cfg['command'])
        env = dict(os.environ, PYTHONUTF8='1', **{str(k): str(v) for k, v in (cfg.get('env') or {}).items()})
        self.p = subprocess.Popen([exe] + [str(a) for a in cfg.get('args') or []], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=env, cwd=cfg.get('cwd') or None, creationflags=cbexec.NO_WINDOW)
        self.n, self.got, self.used = 0, queue.Queue(), time.time()
        threading.Thread(target=self._read, name='mcp-read', daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            try:
                self.got.put(json.loads(line.decode('utf-8', 'replace')))
            except ValueError:
                pass                            # 插件自己打印的别的东西
        self.got.put(None)

    def _send(self, msg):
        self.p.stdin.write((json.dumps(dict(msg, jsonrpc='2.0'), ensure_ascii=False) + '\n').encode('utf-8'))
        self.p.stdin.flush()

    def ask(self, method, params, timeout):
        self.n += 1
        self._send({'id': self.n, 'method': method, 'params': params})
        end = time.time() + timeout
        while True:
            try:
                m = self.got.get(timeout=max(0.1, end - time.time()))
            except queue.Empty:
                raise TimeoutError('插件 %d 秒没有回应' % timeout) from None
            if m is None:
                raise BrokenPipeError('插件自己退出了')           # 说不清做了没有
            if isinstance(m, dict) and m.get('id') == self.n and ('result' in m or 'error' in m):
                self.used = time.time()
                if m.get('error'):
                    raise PluginError(str((m['error'] or {}).get('message') or '插件出错')[:200])
                return m['result']

    def hello(self):
        self.ask('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {},
                                'clientInfo': {'name': 'client', 'version': '1'}}, START)
        self._send({'method': 'notifications/initialized'})

    def close(self):
        cbexec.kill_tree(self.p)


class Plugins:
    def __init__(self, home):
        self.home, self._open, self._lock = home, {}, threading.Lock()

    def call(self, name, tool, args, timeout=60):
        """用一次插件的一个动作，返回它的回答（是 JSON 就解开）。超时抛 TimeoutError：可能做了也可能没做，调用方要自己核对。"""
        cfg = server_config(name, self.home)
        stamp = json.dumps(cfg, sort_keys=True)               # 重新登录、改过设置就重开
        with self._lock:
            old = self._open.get(name)
            if old and (old[0] != stamp or old[1].p.poll() is not None):
                old[1].close()
                old = self._open.pop(name) and None
            if not old:
                try:
                    proc = _Proc(cfg)
                except OSError as e:
                    raise PluginError('插件「%s」启动不了：%s' % (name, e.strerror or type(e).__name__)) from None
                try:
                    proc.hello()
                except (OSError, TimeoutError, PluginError) as e:       # 还没开始做事，不算「可能做了」
                    proc.close()
                    raise PluginError('插件「%s」启动不了：%s' % (name, e)) from None
                old = self._open[name] = (stamp, proc)
                threading.Thread(target=self._watch, args=(name, proc), name='mcp-idle', daemon=True).start()
            proc = old[1]
            try:
                res = proc.ask('tools/call', {'name': tool, 'arguments': args}, timeout)
            except (OSError, TimeoutError, PluginError) as e:
                if proc.p.poll() is not None or isinstance(e, (OSError, TimeoutError)):
                    self._open.pop(name, None)
                    proc.close()
                    raise TimeoutError('插件没有回应') from None
                raise
        text = '\n'.join(c.get('text') or '' for c in res.get('content') or [] if isinstance(c, dict)).strip()
        if res.get('isError'):
            raise PluginError(text[:200] or '插件没做成')
        try:
            return json.loads(text)
        except ValueError:
            return text

    def _watch(self, name, proc):
        while True:
            time.sleep(20)
            with self._lock:
                now = self._open.get(name)
                if not now or now[1] is not proc:
                    return
                if time.time() - proc.used > IDLE or proc.p.poll() is not None:
                    self._open.pop(name, None)
                    proc.close()
                    return

    def close(self):
        with self._lock:
            for _stamp, proc in self._open.values():
                proc.close()
            self._open.clear()
