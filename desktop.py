# -*- coding: utf-8 -*-
"""在这台电脑的桌面上放「打开网页」的快捷方式（2026-12-25）。主控的「被控端」页点了才放，删了不会自己再长出来。"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
BAT = '打开网页.bat'                      # 照它开：网页的端口会变，记在 webcache/port.txt


def desktop_folder():
    from win32com.shell import shell, shellcon
    return shell.SHGetFolderPath(0, shellcon.CSIDL_DESKTOPDIRECTORY, None, 0)


def put(name, secure=False, here=None, folder=None):
    """放一个，已有的换成新的 → 快捷方式的名字。一台电脑有几个被控端，靠名字分开。"""
    here = here or HERE
    bat = os.path.join(here, BAT)
    if not os.path.exists(bat):
        raise ValueError('那台的被控端文件夹里没有「%s」' % BAT)
    who = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', str(name or '')).strip(' .')[:40]
    title = ('微小秘S' if secure else '微小秘') + ('-' + who if who else '')
    import pythoncom
    from win32com.shell import shell
    pythoncom.CoInitialize()
    try:
        link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
        link.SetPath(bat)
        link.SetWorkingDirectory(here)
        link.SetDescription('打开微小秘的网页')
        link.SetIconLocation(os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'shell32.dll'), 13)      # 地球
        link.SetShowCmd(7)                 # 黑窗口缩小着闪过去
        link.QueryInterface(pythoncom.IID_IPersistFile).Save(os.path.join(folder or desktop_folder(), title + '.lnk'), 0)
        del link
    finally:
        pythoncom.CoUninitialize()
    return title
