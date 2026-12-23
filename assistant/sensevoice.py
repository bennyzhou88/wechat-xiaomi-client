# -*- coding: utf-8 -*-
"""语音转文字（2026-12-07 用户要求）：SenseVoice Small（sherpa-onnx，只用 CPU），语音不离开这台电脑。
微信日记的旧语音、机器人收到而微信没自动转文字的语音都用它。
模型放在 %LOCALAPPDATA%\\WechatBot\\sensevoice（两套程序共用）；配置页「微信日记」里一键安装。"""
import hashlib
import importlib
import importlib.util
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import wave

log = logging.getLogger('assistant.voice')

URL = ('https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/'
       'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2')
SHA256 = '7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e'
FILES = ('tokens.txt', 'model.int8.onnx')
PACKAGES = ['sherpa-onnx', 'numpy', 'av']          # av 只用来解 2015 年以前的旧语音（AMR）
MIRROR = ['--index-url', 'https://mirrors.aliyun.com/pypi/simple/', '--trusted-host', 'mirrors.aliyun.com']
# AMR-NB 每帧字节数（含 1 字节帧头），按帧类型
_AMR = [13, 14, 16, 18, 20, 21, 27, 32, 6]

_lock = threading.Lock()
_rec = None
IDLE = 600                                         # 这么多秒没用就把模型放掉
_used, _timer = 0.0, None
_install = {'running': False, 'text': '', 'error': ''}


def model_dir():
    base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    return os.path.join(base, 'WechatBot', 'sensevoice')


def installed():
    return (all(os.path.isfile(os.path.join(model_dir(), f)) for f in FILES)
            and all(importlib.util.find_spec(m) for m in ('sherpa_onnx', 'numpy')))


def enabled(value):
    """value：SENSEVOICE_ENABLE 的值。"""
    return value is not False and str(value).strip().lower() not in ('false', '0') and installed()


# ---------------------------------------------------------------- 安装
def status():
    return dict(_install, installed=installed())


def start_install():
    with _lock:
        if _install['running']:
            return
        _install.update(running=True, text='准备安装…', error='')
    threading.Thread(target=_do_install, name='sensevoice-install', daemon=True).start()


def _pip():
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    err = ''
    for extra in (MIRROR, []):
        r = subprocess.run([sys.executable, '-m', 'pip', 'install', '--only-binary', ':all:'] + PACKAGES + extra,
                           capture_output=True, text=True, errors='replace', creationflags=flags, stdin=subprocess.DEVNULL)
        if r.returncode == 0:
            return
        err = (r.stderr or r.stdout or '')[-300:]
    raise RuntimeError('运行程序没装上：' + err)


def _download(dst):
    import requests
    h, got = hashlib.sha256(), 0
    with requests.get(URL, stream=True, timeout=(15, 60)) as r, open(dst, 'wb') as f:
        r.raise_for_status()
        total = int(r.headers.get('content-length') or 0)
        for b in r.iter_content(1 << 20):
            f.write(b)
            h.update(b)
            got += len(b)
            _install['text'] = f'正在下载模型 {got >> 20}/{total >> 20} MB'
    if h.hexdigest() != SHA256:
        raise RuntimeError('下载的模型不完整，请再点一次安装')


def _unpack(src, folder):
    """只取要用的两个文件，别的不解压。先写临时名再改名，断了不会留下半个文件。"""
    os.makedirs(folder, exist_ok=True)
    left = set(FILES)
    with tarfile.open(src) as t:
        for m in t:
            name = m.name.rsplit('/', 1)[-1]
            if m.isfile() and name in left:
                p = os.path.join(folder, name)
                with t.extractfile(m) as s, open(p + '.tmp', 'wb') as f:
                    shutil.copyfileobj(s, f)
                os.replace(p + '.tmp', p)
                left.discard(name)
    if left:
        raise RuntimeError('模型包里少了 ' + '、'.join(left))


def _do_install():
    tmp = tempfile.mkdtemp(prefix='wechatbot_sv_')
    try:
        _install['text'] = '正在安装运行程序…'
        _pip()
        importlib.invalidate_caches()
        if not all(os.path.isfile(os.path.join(model_dir(), f)) for f in FILES):
            p = os.path.join(tmp, 'm.tar.bz2')
            _download(p)
            _install['text'] = '正在解压…'
            _unpack(p, model_dir())
        _install['text'] = '装好了' if installed() else '装好了，请关掉配置页窗口重新启动一次'
    except Exception as e:
        log.warning('安装 SenseVoice 失败：%s', e)
        _install.update(text='', error=str(e)[:400])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        _install['running'] = False


# ---------------------------------------------------------------- 转文字
def _to16k(a, sr):
    import numpy as np
    if sr == 16000 or not len(a):
        return a
    n = round(len(a) * 16000 / sr)
    x = np.fft.rfft(a)
    y = np.zeros(n // 2 + 1, x.dtype)
    k = min(len(x), len(y))
    y[:k] = x[:k]
    return (np.fft.irfft(y, n) * n / len(a)).astype(np.float32)


def amr_frames(b):
    """AMR-NB 一帧一帧切开。微信早年的语音没有「#!AMR」文件头。"""
    i = 6 if b.startswith(b'#!AMR\n') else 0
    while i < len(b):
        ft = (b[i] >> 3) & 15
        n = _AMR[ft] if ft < len(_AMR) else 1
        if i + n > len(b):
            return
        yield b[i:i + n]
        i += n


def load_audio(path):
    """→ 16kHz 单声道 float32；解不开抛错。"""
    import numpy as np
    with open(path, 'rb') as f:
        b = f.read()
    if b[:4] == b'RIFF':
        with wave.open(io.BytesIO(b)) as w:
            if w.getsampwidth() != 2:
                raise ValueError('不是 16 位的 wav')
            a = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
            if w.getnchannels() > 1:
                a = a.reshape(-1, w.getnchannels()).mean(axis=1)
            return _to16k(a, w.getframerate())
    if b'#!SILK' in b[:12]:
        raise ValueError('silk 没解开')
    import av
    c = av.CodecContext.create('amrnb', 'r')
    c.sample_rate, c.layout = 8000, 'mono'
    out, bad = [], 0
    for fr in amr_frames(b):
        try:
            out += [x.to_ndarray().ravel() for x in c.decode(av.Packet(fr))]
        except Exception:
            bad += 1
    if not out or bad > len(out):
        raise ValueError('不认识的语音格式')
    return _to16k(np.concatenate(out).astype(np.float32), 8000)


def _let_go():
    """十分钟没有语音要转：把模型放掉（占几百 MB 内存），下次用到再读，约一两秒。"""
    global _rec, _timer
    with _lock:
        _timer = None
        left = _used + IDLE - time.monotonic()
        if _rec is None:
            return
        if left > 1:
            _later(left)
        else:
            _rec = None


def _later(secs):
    """要拿着 _lock 调。"""
    global _timer
    if _timer is None:
        _timer = threading.Timer(secs, _let_go)
        _timer.daemon = True
        _timer.start()


def _recognizer():
    global _rec
    if _rec is None:
        import sherpa_onnx
        d = model_dir()
        _rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=os.path.join(d, FILES[1]), tokens=os.path.join(d, FILES[0]),
            num_threads=max(1, min(4, (os.cpu_count() or 2) // 2)), use_itn=True, language='auto')
    return _rec


def tidy(text):
    """去掉标记和开头的标点；只有标点 = 没听出来。"""
    text = re.sub(r'<\|[^|]*\|>', '', text or '').strip().lstrip('，。、,.？！?! ')
    return text if re.search(r'\w', text) else ''


def transcribe(path):
    """一个语音文件 → 文字。这条解不开、没听出来返回 ''；模型坏了照样抛错。"""
    try:
        a = load_audio(path)
    except ImportError:
        raise
    except Exception as e:
        log.info('语音解不开，跳过：%s', e)
        return ''
    return decode(a)


def decode(a):
    """16kHz 单声道 float32 → 文字。"""
    global _used
    if len(a) < 1600:
        return ''
    with _lock:
        r = _recognizer()
        s = r.create_stream()
        s.accept_waveform(16000, a)
        r.decode_stream(s)
        _used = time.monotonic()
        _later(IDLE)
        return tidy(s.result.text)
