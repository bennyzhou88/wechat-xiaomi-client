# -*- coding: utf-8 -*-
"""备份、恢复这台电脑上的微信密钥（读聊天记录用的）。双击「备份密钥.bat」运行。

备份是用口令加密的文件，只在这台电脑上导出和导入，不经过主控。
"""
import getpass
import glob
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.dirname(HERE)):
    if os.path.exists(os.path.join(_p, 'wechat_accounts.py')):
        sys.path.insert(0, _p)
        break


def what(a):
    has = [a['db_keys'] and '数据库密钥 %d 个' % a['db_keys'], a['master_key'] and '主密钥', a['image_seed'] and '图片种子']
    return '%s：%s' % (a['wxid'] or a['account'], '、'.join(x for x in has if x))


def export(WA, ask, secret):
    accounts = WA.seed_accounts()
    if not accounts:
        print('这台电脑还没有存下的密钥。先让被控端连上微信，过一会儿再来。')
        return None
    print('\n这台电脑存着的：\n' + '\n'.join('  ' + what(a) for a in accounts))
    print('\n给备份设一个口令，至少 %d 位（输入时屏幕上不显示）。口令自己记好，忘了就没法导入。' % WA.EXPORT_MIN_PASS)
    word = secret('口令：')
    if word != secret('再输一遍：'):
        print('两次不一样，没导出。')
        return None
    p = os.path.join(HERE, '微信密钥备份-%s.wbkey' % time.strftime('%Y%m%d-%H%M%S'))
    data = WA.export_seeds(word)
    with open(p, 'wb') as f:
        f.write(data)
    print('\n已导出：%s\n它能解开全部聊天记录：别发给别人，和口令分开保管。' % p)
    return p


def restore(WA, ask, secret):
    found = sorted(glob.glob(os.path.join(HERE, '*.wbkey')), key=os.path.getmtime)
    p = ask('\n把备份文件拖进这个窗口，按回车%s：' % ('（直接按回车就用 %s）' % os.path.basename(found[-1]) if found else ''))
    p = p.strip().strip('"') or (found[-1] if found else '')
    if not os.path.isfile(p):
        print('没找到这个文件。')
        return None
    with open(p, 'rb') as f:
        data = f.read(1024 * 1024)
    word = secret('备份时设的口令：')
    print('正在拿这台电脑的聊天库验证……')
    report = WA.import_seeds(data, word)
    print('\n' + '\n'.join('  %s：%s' % (r['wxid'] or r['account'], r['note']) for r in report))
    if any(r['status'] in ('ok', 'unverified') for r in report):
        print('\n导入了的，要关掉被控端窗口、重新双击「启动.bat」才用上。')
    return report


def main(ask=input, secret=getpass.getpass):
    import wechat_accounts as WA
    which = ask('微信密钥备份\n\n  1  导出（换电脑、重装系统之前）\n  2  导入\n\n输 1 或 2，按回车：').strip()
    if which not in ('1', '2'):
        print('没看懂，什么都没做。')
        return None
    try:
        return (export if which == '1' else restore)(WA, ask, secret)
    except WA.BackupError as e:
        print('\n没成功：%s' % e)
        return None


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        pass
