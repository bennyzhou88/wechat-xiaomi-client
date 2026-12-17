# -*- coding: utf-8 -*-
"""
日记相册放在被控端这台（2026-12-18，省流量）：聊天里的照片从本机微信解出来存在 album/ 下，不传给主控。
主控只记「哪张照片存在这台的哪个名字下」（名字前面加 client:）。
* 这台的网页看日记照片：直接从这里读（web.py）。
* 主控那边要看：经连接要，默认只给缩略图。
"""
import hashlib
import os
import re
import shutil
import time

DIR = 'album'
THUMB = 240
_EXT = {b'\xff\xd8\xff': '.jpg', b'\x89PNG': '.png', b'GIF8': '.gif'}


def _ext(path):
    try:
        with open(path, 'rb') as f:
            head = f.read(12)
    except OSError:
        return ''
    for sig, ext in _EXT.items():
        if head.startswith(sig):
            return ext
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return '.webp'
    return ''


class Album:
    def __init__(self, here):
        self.dir = os.path.join(here, DIR)

    def keep(self, media, chat, shard, local_id, t, tmp):
        """从本机微信解出这张图存起来，返回名字（年-月/编号.jpg）；电脑上没有这张图返回 ''。"""
        name = self._name(chat, shard, local_id, t)
        for ext in ('.jpg', '.png', '.gif', '.webp'):
            if os.path.isfile(os.path.join(self.dir, *(name + ext).split('/'))):
                return name + ext                  # 存过了
        p = media.image(chat, shard, local_id, tmp)
        if not p:
            return ''
        try:
            ext = _ext(p)
            if not ext:
                return ''
            full = os.path.join(self.dir, *(name + ext).split('/'))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            shutil.copyfile(p, full)
            try:
                os.utime(full, (int(t), int(t)))
            except (OSError, ValueError):
                pass
            return name + ext
        finally:
            try:
                os.remove(p)
            except OSError:
                pass

    @staticmethod
    def _name(chat, shard, local_id, t):
        month = time.strftime('%Y-%m', time.localtime(int(t or 0)))
        key = hashlib.sha1(('%s|%s' % (chat, shard)).encode('utf-8')).hexdigest()[:10]
        return '%s/%s_%s_%d' % (month, time.strftime('%d%H%M%S', time.localtime(int(t or 0))), key, int(local_id))

    def file(self, name):
        """只认相册里的图片文件。"""
        name = str(name or '')
        if not re.fullmatch(r'\d{4}-\d{2}/[\w-]+\.(jpg|png|gif|webp)', name):
            return None
        full = os.path.realpath(os.path.join(self.dir, *name.split('/')))
        if not full.startswith(os.path.realpath(self.dir) + os.sep) or not os.path.isfile(full):
            return None
        return full

    def get(self, name, small=False):
        """看照片：small = 缩略图（长边 240，jpg）。没有返回 None。"""
        full = self.file(name)
        if not full or not small:
            return full
        d = os.path.join(self.dir, '.thumbs')
        out = os.path.join(d, hashlib.md5(name.encode('utf-8')).hexdigest() + '.jpg')
        if os.path.isfile(out):
            return out
        try:
            from PIL import Image, ImageOps
        except ImportError:
            return full
        os.makedirs(d, exist_ok=True)
        with Image.open(full) as im:
            pic = ImageOps.exif_transpose(im).convert('RGB')
        pic.thumbnail((THUMB, THUMB))
        tmp = '%s.%s' % (out, os.urandom(4).hex())
        pic.save(tmp, 'JPEG', quality=80)
        os.replace(tmp, out)
        return out
