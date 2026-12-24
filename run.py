# -*- coding: utf-8 -*-
"""被控端的启动和守护：第一次问连接码、装依赖，然后一直看着 agent.py，退了就再拉起来；
主控传来新版时由它换上，换上不行就换回来（upgrade.py）。它自己换了新的，要关掉窗口重开才用上。"""
import ctypes
import filecmp
import json
import os
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')        # numpy 的数学库按核心数各留一大块内存（12 核要多申请 350 MB），我们用不到多线程：只留一块
import shutil
import subprocess
import sys
import time

import upgrade

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.dirname(HERE)):
    if os.path.exists(os.path.join(_p, 'wxlink.py')):
        sys.path.insert(0, _p)
        break
REQ = os.path.join(HERE, 'requirements.txt')
STAMP = os.path.join(HERE, 'requirements.installed.txt')
CONFIG = os.path.join(HERE, 'config.json')
MIRRORS = ['--index-url', 'https://mirrors.aliyun.com/pypi/simple/',
           '--extra-index-url', 'https://pypi.tuna.tsinghua.edu.cn/simple',
           '--trusted-host', 'mirrors.aliyun.com', '--trusted-host', 'pypi.tuna.tsinghua.edu.cn']
RESTART = 75
BACK = 77                                          # 从主控降下来的：换回主控（migrate.py）


def deps():
    if os.path.exists(STAMP) and filecmp.cmp(REQ, STAMP, shallow=False):
        return True
    print('正在安装/更新依赖，第一次可能要几分钟……', flush=True)
    if subprocess.call([sys.executable, '-m', 'pip', 'install', '-r', REQ] + MIRRORS, cwd=HERE):
        print('\n依赖安装失败。检查网络后重新双击「启动.bat」；不要用管理员身份运行。', flush=True)
        return False
    shutil.copyfile(REQ, STAMP)
    return True


def ready():
    """换新版（有的话）+ 装依赖；新版要的装不上就换回原来的。"""
    upgrade.begin(HERE)
    return deps() or (upgrade.back(HERE, '新版要的组件没装上，多半是网络不通') and deps())


def watch():
    """打开 agent.py，等它退出。刚换上新版、迟迟没连上主控的，关掉换回原来的。"""
    begin = time.time()
    p = subprocess.Popen([sys.executable, os.path.join(HERE, 'agent.py')], cwd=HERE, env=dict(os.environ, **{upgrade.ENV: '1'}))
    try:
        while True:
            try:
                code = p.wait(5)
                break
            except subprocess.TimeoutExpired:
                if time.time() - begin > upgrade.TRIAL and upgrade.trial(HERE):
                    p.kill()
                    p.wait()
                    upgrade.back(HERE, '换上以后 %d 分钟没连上主控' % (upgrade.TRIAL // 60))
                    return RESTART
    except KeyboardInterrupt:
        try:
            p.wait(5)                              # 它也收到了 Ctrl+C，自己会退
        except subprocess.TimeoutExpired:
            p.kill()
        raise
    if code not in (0, RESTART, BACK) and upgrade.trial(HERE) and upgrade.back(HERE, '新版打开就出错退出（%s）' % code):
        return RESTART
    return code


def setup():
    """没有能用的连接码就问一次。"""
    import wxlink
    cfg = {}
    if os.path.exists(CONFIG):
        with open(CONFIG, encoding='utf-8-sig') as f:
            cfg = json.load(f)
    while True:
        try:
            wxlink.read_code(cfg.get('code'))
            break
        except ValueError as e:
            if cfg.get('code'):
                print(e, flush=True)
        print('\n到主控的配置页「系统 → 被控端」点「复制连接码」，粘贴到这里（右键就是粘贴），按回车：', flush=True)
        cfg['code'] = input('> ').strip()
        if 'name' not in cfg:
            default = os.environ.get('COMPUTERNAME', '被控端')
            print('\n给这台电脑起个名字，直接按回车就叫「%s」：' % default, flush=True)
            cfg['name'] = input('> ').strip() or default
    tmp = CONFIG + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG)


def secure():
    try:
        with open(CONFIG, encoding='utf-8-sig') as f:
            return json.load(f).get('secure') is True
    except (OSError, ValueError):
        return False


def main():
    if os.name == 'nt':
        ctypes.windll.kernel32.SetConsoleTitleW('微小秘')
    os.chdir(HERE)
    if not ready():
        return 1
    if '--code' in sys.argv:                       # 换主控、换了口令：重新填连接码
        os.path.exists(CONFIG) and os.replace(CONFIG, CONFIG + '.bak')
    setup()
    if os.name == 'nt' and secure():               # 保密版：窗口名字也写微小秘S
        ctypes.windll.kernel32.SetConsoleTitleW('微小秘S')
    print('\n被控端在运行，这个窗口不要关（可以最小化）。', flush=True)
    quick = 0
    while True:
        begin = time.time()
        code = watch()
        if code in (0, BACK):
            return code
        if code == RESTART:
            print('正在重启……', flush=True)
            while not ready():
                time.sleep(60)
            continue
        quick = quick + 1 if time.time() - begin < 30 else 0
        wait = min(10 * (quick + 1), 120)
        print('被控端意外退出（%s），%d 秒后再开。出错信息在 logs 文件夹里。' % (code, wait), flush=True)
        time.sleep(wait)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit(0)
