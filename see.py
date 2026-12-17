# -*- coding: utf-8 -*-
"""
被控端自己认图（2026-12-17）。

主控每次请求时带来：模型地址、Key、整个请求（图片那一格空着，写的是 IMAGE）。
这里从微信的文件里把图片**在内存里解密**（wxport.Media.image_bytes），缩小后填进去，交给模型，**只把认出来的文字**交回主控。
图片不写文件、不传回主控；Key 只在这次请求的内存里，不存、不写日志。
"""
import base64
import io

IMAGE = '@@IMAGE@@'


def shrink(data, side):
    """长边缩到 side 像素以内，转成 jpg；没装 Pillow 就原样（jpg / png）。"""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert('RGB')
            im.thumbnail((side, side))
            buf = io.BytesIO()
            im.save(buf, format='JPEG', quality=85)
            return buf.getvalue(), 'image/jpeg'
    except Exception:
        return data, 'image/png' if data[:4] == b'\x89PNG' else 'image/jpeg'


def _fill(x, url):
    if isinstance(x, dict):
        return {k: _fill(v, url) for k, v in x.items()}
    if isinstance(x, list):
        return [_fill(v, url) for v in x]
    return url if x == IMAGE else x


def look(media, chat, shard, local_id, req, post=None):
    """返回 {'text': 认出来的话}；这台电脑上没有这张图返回 {'none': True}。模型出错抛 RuntimeError（不带 Key）。"""
    data = media.image_bytes(chat, shard, local_id)
    if not data:
        return {'none': True}
    return look_data(data, req, post)


def look_data(data, req, post=None):
    """一张图片的内容交给模型，见 look。"""
    data, mime = shrink(data, int(req.get('side') or 768))
    url = 'data:%s;base64,%s' % (mime, base64.b64encode(data).decode())
    del data
    if post is None:
        import requests
        post = requests.post
    headers = {'Content-Type': 'application/json'}
    if req.get('key'):
        headers['Authorization'] = 'Bearer ' + str(req['key'])
    timeout = float(req.get('timeout') or 30)
    resp = None
    for payload in (req.get('payload'), req.get('plain')):      # plain：不认关思考参数时（400 / 422）不带它再发一次
        if not payload:
            continue
        try:
            resp = post(req['url'], json=_fill(payload, url), headers=headers, timeout=timeout)
        except Exception as e:
            raise RuntimeError('连不上识图模型：%s' % type(e).__name__) from None
        if resp.status_code not in (400, 422):
            break
    if resp is None:
        raise RuntimeError('没有要发的请求')
    if resp.status_code != 200:
        raise RuntimeError('识图模型回了 HTTP %s：%s' % (resp.status_code, (resp.text or '')[:150]))
    try:
        msg = resp.json()['choices'][0]['message']
    except Exception:
        raise RuntimeError('识图模型回的看不懂') from None
    return {'text': str(msg.get('content') or '')}
