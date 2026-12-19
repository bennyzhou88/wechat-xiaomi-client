# -*- coding: utf-8 -*-
"""
让这台电脑念一句话（2026-12-19）：用 Windows 自带的中文语音，不联网、不用模型。

微信在哪台电脑，就在哪台念：本机模式是这台，被控端模式由 client/agent.py 的 say.play 调用。
文字走环境变量传给 PowerShell，不拼进命令里。
"""
import base64
import os
import subprocess
import threading
import time

_LOCK = threading.Lock()              # 一句一句念，不叠在一起
_PS = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
$found=@()
foreach($r in 'Speech','Speech_OneCore'){
  try{
    $c=New-Object -ComObject SAPI.SpObjectTokenCategory
    $c.SetId('HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\'+$r+'\Voices',$false)
    foreach($t in $c.EnumerateTokens()){ if((';'+$t.GetAttribute('Language')+';') -like '*;804;*'){ $found+=$t } }
  }catch{}
}
if(-not $found.Count){ 'NONE'; exit 0 }
if(-not $env:WB_SAY){ $found | ForEach-Object { $_.GetDescription() }; exit 0 }
$v=New-Object -ComObject SAPI.SpVoice
$v.Voice=$found[0]
$v.Volume=[int]$env:WB_SAY_VOLUME
$v.Rate=-1
if($env:WB_SAY_FILE){ $f=New-Object -ComObject SAPI.SpFileStream; $f.Open($env:WB_SAY_FILE,3,$false); $v.AudioOutputStream=$f }
[void]$v.Speak($env:WB_SAY,16)
if($f){ $f.Close() }
'OK'
"""


def _run(env, timeout):
    try:
        p = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand',
                            base64.b64encode(_PS.encode('utf-16-le')).decode()],
                           env=dict(os.environ, **env), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        raise RuntimeError('念了太久还没念完')
    out = p.stdout.decode('utf-8', 'replace').strip()
    if out == 'NONE':
        raise RuntimeError('这台电脑没装中文语音：Windows 设置 → 时间和语言 → 语音，添加「中文（简体）」')
    if p.returncode or not out:
        raise RuntimeError('念不出来，多半是没接音箱、耳机，或者声音设备停用了')
    return out


def voices():
    """这台装了哪些中文语音。"""
    return [x.strip() for x in _run({'WB_SAY': ''}, 30).splitlines() if x.strip()]


def in_hours(start, end, now=None):
    """现在（这台电脑的时间）在不在 start～end 里，可以跨半夜；两个一样 = 全天。"""
    def m(x):
        h, _, n = str(x).partition(':')
        return int(h) * 60 + int(n or 0)
    a, b = m(start), m(end)
    t = time.localtime(now)
    n = t.tm_hour * 60 + t.tm_min
    if a == b:
        return True
    return a <= n < b if a < b else (n >= a or n < b)


def play(text, volume=80, start='', end='', path=''):
    """念一句，念完才返回 'ok'；不在时间里不念，返回 'quiet'。path：不出声，存成 wav（测试用）。"""
    text = ' '.join(str(text or '').split())[:200]
    if not text:
        raise ValueError('没有要念的话')
    if start and end and not in_hours(start, end):
        return 'quiet'
    with _LOCK:
        _run({'WB_SAY': text, 'WB_SAY_VOLUME': str(max(0, min(100, int(volume)))), 'WB_SAY_FILE': path or ''}, 60)
    return 'ok'
