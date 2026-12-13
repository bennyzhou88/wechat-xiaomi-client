# -*- coding: utf-8 -*-
"""
读写 Excel（.xlsx）和 Word（.docx）的小工具（2026-12-13）。不用装 Office，底层是 openpyxl 和 python-docx。

两个地方用同一套：
  * 本地程序的内置专家：assistant/builtin_host.py 直接调 call()
  * CodeBuddy：作为一个插件（MCP）启动，python office_tools.py --mcp <任务文件夹>，见 cbexec.OFFICE
这里不许导入业务代码（被控端也要用）。只能动给定的那个文件夹里的文件。

改已有的文件时：原来的格式、公式留着；保存会弄丢的东西（图表、宏、图形）一律不改，说清楚原因。
openpyxl 存的公式没有算好的数，手机上预览是空的，所以常见的公式（加减乘除、SUM 这些）由 _Calc 算好写进去。
"""
import ast
import copy
import datetime as dt
import json
import os
import re
import sys
import zipfile

MAX_OUT = 5500                         # 一次最多给模型看多少字
MAX_MB = 30
MAX_CELLS = 200000


class OfficeError(ValueError):
    """给模型（和人）看的中文原因。"""


# ---------------------------------------------------------------- 文件
def _path(folder, rel, ext, exist=None):
    rel = str(rel or '').strip().replace('\\', '/')
    root = os.path.realpath(folder)
    p = os.path.realpath(os.path.join(root, rel))
    try:
        inside = os.path.commonpath([p, root]) == root and p != root
    except ValueError:                 # 不在同一个盘
        inside = False
    if not inside or any(s.startswith(('.', '~$')) for s in os.path.relpath(p, root).split(os.sep)):
        raise OfficeError('只能用自己工作文件夹里的文件：%s' % rel[:80])
    low = p.lower()
    if low.endswith(('.xls', '.doc', '.et', '.wps')):
        raise OfficeError('%s 是旧格式，读写不了，请对方另存为 .xlsx / .docx 再发' % rel)
    if not low.endswith(ext):
        raise OfficeError('文件名要以 %s 结尾：%s' % (ext, rel[:80]))
    if exist and not os.path.isfile(p):
        raise OfficeError('没有这个文件：%s' % rel)
    return p


def _look(p):
    """先看压缩包：不是正常的文件、太大的不打开。返回里面的文件名。"""
    try:
        with zipfile.ZipFile(p) as z:
            infos = z.infolist()
            if sum(i.file_size for i in infos) > 10 * MAX_MB * 1024 * 1024 or os.path.getsize(p) > MAX_MB * 1024 * 1024:
                raise OfficeError('文件太大（超过 %dMB）' % MAX_MB)
            return {i.filename for i in infos}
    except zipfile.BadZipFile:
        raise OfficeError('打不开：文件坏了、有密码，或者其实不是这种格式') from None


def _save(p, write):
    """先写到旁边再换上，写坏了不会弄丢原来的。"""
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = os.path.join(os.path.dirname(p), '.~' + os.path.basename(p))
    try:
        write(tmp)
        os.replace(tmp, p)
    except PermissionError:
        raise OfficeError('写不进去，这个文件可能正在别的程序里开着') from None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _list(v, what):
    """小模型有时把列表写成一段文字。"""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            raise OfficeError('%s 要是列表' % what) from None
    if v is None:
        return []
    if not isinstance(v, list):
        raise OfficeError('%s 要是列表' % what)
    return v


def _rows(v, what):
    rows = _list(v, what)
    if any(not isinstance(r, list) for r in rows):
        raise OfficeError('%s 里每一行都要是列表，如 [["货名", "数量"], ["抹布", 12]]' % what)
    return rows


# ---------------------------------------------------------------- Excel：公式算好
_REF = re.compile(r"(?:(?:'([^']+)'|([^\W\d][\w.]*))!)?\$?([A-Z]{1,3})\$?(\d{1,7})(?::\$?([A-Z]{1,3})\$?(\d{1,7}))?(?![\w(])")


class _Calc:
    """算常见的公式：加减乘除、百分号、SUM AVERAGE COUNT MIN MAX ROUND ABS。别的算不了，抛 ValueError。"""
    FUNCS = {'SUM': sum, 'AVERAGE': lambda v: sum(v) / len(v), 'COUNT': len, 'MIN': lambda v: min(v, default=0), 'MAX': lambda v: max(v, default=0)}

    def __init__(self, wb):
        self.wb, self.done = wb, {}

    def cell(self, ws, at):
        key = (ws.title, at)
        if key not in self.done:
            self.done[key] = None                      # 自己引用自己的，下面会碰到 None
            c = ws[at].value
            try:
                self.done[key] = ('ok', self.formula(ws, c)) if isinstance(c, str) and c.startswith('=') else ('ok', c)
            except (ValueError, SyntaxError, ArithmeticError, TypeError, KeyError, RecursionError, AttributeError):
                self.done[key] = ('no', None)
        got = self.done[key]
        if got is None or got[0] == 'no':
            raise ValueError('算不了')
        return got[1]

    def formula(self, ws, text):
        from openpyxl.utils import get_column_letter as L, column_index_from_string as N
        refs = []

        def take(m):
            sheet = self.wb[m[1] or m[2]] if m[1] or m[2] else ws
            if not m[5]:
                refs.append((False, [(sheet, m[3] + m[4])]))
            else:
                a, b, c, d = N(m[3]), int(m[4]), N(m[5]), int(m[6])
                if (c - a + 1) * (d - b + 1) > 50000:
                    raise ValueError('太大')
                refs.append((True, [(sheet, L(x) + str(y)) for y in range(b, min(d, sheet.max_row) + 1) for x in range(a, c + 1)]))
            return ' _%d ' % (len(refs) - 1)
        src = text[1:]
        if '"' in src or '{' in src:
            raise ValueError('有文字')
        src = re.sub(r'(\d+(?:\.\d+)?)%', r'(\1/100)', _REF.sub(take, src))

        def many(node):                                 # 函数里的一项：格子里不是数字的跳过
            if isinstance(node, ast.Name) and node.id[0] == '_':
                return [v for v in (self.cell(*at) for at in refs[int(node.id[1:])][1]) if isinstance(v, (int, float)) and not isinstance(v, bool)]
            return [one(node)]

        def one(node):
            if isinstance(node, ast.Constant) and type(node.value) in (int, float):
                return node.value
            if isinstance(node, ast.Name) and node.id[0] == '_' and not refs[int(node.id[1:])][0]:
                v = self.cell(*refs[int(node.id[1:])][1][0])
                if v is None:
                    return 0
                if type(v) not in (int, float):
                    raise ValueError('不是数字')
                return v
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
                return -one(node.operand) if isinstance(node.op, ast.USub) else one(node.operand)
            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
                a, b = one(node.left), one(node.right)
                return a + b if isinstance(node.op, ast.Add) else a - b if isinstance(node.op, ast.Sub) else a * b if isinstance(node.op, ast.Mult) else a / b
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
                f = node.func.id.upper()
                if f in self.FUNCS:
                    return self.FUNCS[f]([v for a in node.args for v in many(a)])
                if f == 'ABS' and len(node.args) == 1:
                    return abs(one(node.args[0]))
                if f == 'ROUND' and len(node.args) == 2:
                    v, n = one(node.args[0]), int(one(node.args[1]))
                    k = 10 ** n                         # Excel 是四舍五入，Python 的 round 不是
                    return (1 if v >= 0 else -1) * int(abs(v) * k + 0.5 + 1e-9) / k
            raise ValueError('不会算')
        v = round(one(ast.parse(src.strip(), mode='eval').body), 10)
        return int(v) if v == int(v) else v


def _save_book(wb, p):
    """存表格，把算得出来的公式结果一起写进去。返回算不出来的公式有几个。"""
    from lxml import etree
    calc, vals, left = _Calc(wb), {}, 0
    for i, ws in enumerate(wb.worksheets, 1):
        for row in ws.iter_rows():
            for c in row:
                if c.data_type == 'f':
                    try:
                        vals.setdefault(ws.title, {})[c.coordinate] = calc.cell(ws, c.coordinate)
                    except ValueError:
                        left += 1
    wb.calculation.fullCalcOnLoad = True

    def write(tmp):
        wb.save(tmp)
        if not vals:
            return
        ns = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
        rid = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
        mid = tmp + '.2'
        try:
            with zipfile.ZipFile(tmp) as a, zipfile.ZipFile(mid, 'w', zipfile.ZIP_DEFLATED) as b:
                rel = {r.get('Id'): r.get('Target') for r in etree.fromstring(a.read('xl/_rels/workbook.xml.rels'))}
                part = {'xl/' + rel[s.get(rid)].lstrip('/').removeprefix('xl/'): vals.get(s.get('name')) for s in etree.fromstring(a.read('xl/workbook.xml')).iter(ns + 'sheet')}
                for item in a.infolist():
                    raw = a.read(item)
                    if part.get(item.filename):
                        tree = etree.fromstring(raw)
                        for c in tree.iter(ns + 'c'):
                            v, f = part[item.filename].get(c.get('r')), c.find(ns + 'f')
                            if v is not None and f is not None:
                                at = c.find(ns + 'v')
                                (at if at is not None else etree.SubElement(c, ns + 'v')).text = repr(v)
                                c.attrib.pop('t', None)
                        raw = etree.tostring(tree, xml_declaration=True, encoding='UTF-8', standalone=True)
                    b.writestr(item, raw)
            os.replace(mid, tmp)
        finally:
            if os.path.exists(mid):
                os.remove(mid)
    _save(p, write)
    return left


# ---------------------------------------------------------------- Excel
def _open_book(p, **kw):
    import openpyxl
    _look(p)
    try:
        return openpyxl.load_workbook(p, **kw)
    except OfficeError:
        raise
    except Exception as e:
        raise OfficeError('这个表格打不开：%s' % str(e)[:100]) from None


def _sheet(wb, name):
    if not name:
        return wb.active if wb.active in wb.worksheets else wb.worksheets[0]
    for ws in wb.worksheets:
        if ws.title.strip() == str(name).strip():
            return ws
    raise OfficeError('没有叫「%s」的工作表，有：%s' % (name, '、'.join(ws.title for ws in wb.worksheets)))


def _last_row(ws):
    return max((r for (r, _c), c in ws._cells.items() if c.value not in (None, '')), default=0)


def _show(v):
    if v is None:
        return ''
    if isinstance(v, dt.datetime):
        return v.strftime('%Y-%m-%d' if v.time() == dt.time(0) else '%Y-%m-%d %H:%M')
    if isinstance(v, float):
        return repr(round(v, 10)).removesuffix('.0')
    return str(getattr(v, 'text', v) if type(v).__name__ in ('ArrayFormula', 'DataTableFormula') else v).replace('\n', ' ⏎ ').replace('|', '｜')


def excel_read(folder, path, sheet='', start_row=1, find=''):
    from openpyxl.utils import get_column_letter as L
    p = _path(folder, path, '.xlsx', True)
    wb, cached = _open_book(p), _open_book(p, data_only=True)
    ws = _sheet(wb, sheet)
    old, calc, last = cached[ws.title], _Calc(wb), _last_row(ws)
    cols = max((c for (_r, c), x in ws._cells.items() if x.value not in (None, '')), default=0)
    out = ['工作表：' + '、'.join('%s（%d 行）' % (s.title, _last_row(s)) for s in wb.worksheets),
           '下面是「%s」，共 %d 行 %d 列。每行开头是行号，用 | 分开各列' % (ws.title, last, cols),
           '行号 | ' + ' | '.join(L(i) for i in range(1, cols + 1))]
    size, want, start = sum(map(len, out)), str(find or '').strip().lower(), max(1, int(start_row or 1))
    for r in range(start, last + 1):
        cells = []
        for i in range(1, cols + 1):
            c = ws._cells.get((r, i))
            t = _show(c.value) if c is not None else ''
            if c is not None and c.data_type == 'f':
                v = old.cell(r, i).value
                if v is None:
                    try:
                        v = calc.cell(ws, c.coordinate)
                    except ValueError:
                        v = '没算出来'
                t += ' → ' + _show(v)
            cells.append(t[:300])
        if not any(cells) or want and want not in ' '.join(cells).lower():
            continue
        line = '%d | %s' % (r, ' | '.join(cells))
        size += len(line) + 1
        if size > MAX_OUT:
            out.append('……还没完，接着看用 start_row=%d' % r)
            break
        out.append(line)
    else:
        if want and len(out) == 3:
            out.append('（没有哪一行有「%s」）' % find)
    return '\n'.join(out)


_DATE = re.compile(r'\d{4}-\d{1,2}-\d{1,2}(?: \d{1,2}:\d{2})?')


def _put(c, v):
    """写一个格子，格式留着；写成日期样子的存成日期。"""
    from openpyxl.cell.cell import MergedCell
    from openpyxl.styles.numbers import is_date_format
    if isinstance(c, MergedCell):
        raise OfficeError('%s 在合并的格子里，要写合并区域左上角那个' % c.coordinate)
    if isinstance(v, (list, dict)):
        raise OfficeError('%s 一个格子只能写一个值' % c.coordinate)
    if isinstance(v, str):
        v = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', v)
        if v.startswith('=') and re.search(r'WEBSERVICE|HYPERLINK|\|', v, re.I):
            raise OfficeError('这种公式不许写')
        if _DATE.fullmatch(v):
            try:
                d = dt.datetime.strptime(v, '%Y-%m-%d %H:%M' if ':' in v else '%Y-%m-%d')
                fmt = c.number_format                   # 写进日期以后 openpyxl 会自己换成带 0:00:00 的，所以先看
                c.value = d
                if not is_date_format(fmt):
                    c.number_format = 'yyyy-mm-dd hh:mm' if ':' in v else 'yyyy-mm-dd'
                return
            except ValueError:
                pass
    c.value = None if v == '' else v


_TEXT_DATE = re.compile(r'\d{4}([-/.])(\d{1,2})\1\d{1,2}(?: \d{1,2}:\d{2})?')


def _put_like(ws, c, v):
    """写日期时跟着这一列原来的写法（先看上面最近的，再看下面的）：原来是文字就写文字，原来是日期就用同样的格式。"""
    from openpyxl.styles.numbers import is_date_format
    if isinstance(v, str) and _DATE.fullmatch(v):
        for r in [*range(c.row - 1, max(0, c.row - 300), -1), *range(c.row + 1, min(ws.max_row, c.row + 300) + 1)]:
            near = ws._cells.get((r, c.column))
            if near is None:
                continue
            if isinstance(near.value, (dt.datetime, dt.date)):
                _put(c, v)
                if isinstance(c.value, dt.datetime) and is_date_format(near.number_format) and (':' not in v or 'h' in near.number_format.lower()):
                    c.number_format = near.number_format
                return
            m = _TEXT_DATE.fullmatch(near.value.strip()) if isinstance(near.value, str) else None
            if m:
                _put(c, None)                           # 合并的格子照样拦下来
                day, _, clock = v.partition(' ')
                y, mon, d = day.split('-')
                pad = '%02d' if len(m[2]) == 2 else '%d'
                c.value = m[1].join((y, pad % int(mon), pad % int(d))) + (' ' + clock if clock else '')
                return
    _put(c, v)


def _copy_style(a, b):
    b._style = copy.copy(a._style)


def _widths(ws):
    from openpyxl.utils import get_column_letter as L
    for i in range(1, ws.max_column + 1):
        n = max((sum(2 if ord(ch) > 255 else 1 for ch in _show(ws.cell(r, i).value)) for r in range(1, min(ws.max_row, 300) + 1)
                 if ws.cell(r, i).data_type != 'f'), default=0)
        ws.column_dimensions[L(i)].width = min(max(n + 3, 9), 50)


def excel_create(folder, path, sheets, overwrite=False):
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    p = _path(folder, path, '.xlsx')
    if os.path.exists(p) and overwrite is not True:
        raise OfficeError('已经有 %s 了：要改它用 excel_edit，要整个重做就带 overwrite=true' % path)
    sheets = _list(sheets, 'sheets')
    if sheets and all(isinstance(r, list) for r in sheets):      # 没写成 {name, rows}：直接给了行，或者一张表一个列表
        sheets = [{'rows': s} for s in sheets] if all(r and isinstance(r[0], list) for r in sheets) else [{'rows': sheets}]
    if not sheets or any(not isinstance(s, dict) for s in sheets):
        raise OfficeError('sheets 要写成 [{"name": "工作表名", "rows": [["表头1", "表头2"], ["内容", 1]]}]')
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    n = 0
    for k, s in enumerate(sheets[:20], 1):
        rows = _rows(s.get('rows'), 'rows')
        ws = wb.create_sheet(re.sub(r'[\\/*?:\[\]]', ' ', str(s.get('name') or '')).strip()[:31] or 'Sheet%d' % k)
        n += sum(map(len, rows))
        if n > MAX_CELLS:
            raise OfficeError('内容太多了')
        for y, row in enumerate(rows, 1):
            for x, v in enumerate(row, 1):
                _put(ws.cell(y, x), v)
        for c in ws[1]:
            c.font, c.fill, c.alignment = Font(bold=True), PatternFill('solid', fgColor='E2EFDA'), Alignment(vertical='center')
        if len(rows) > 1:
            ws.freeze_panes = 'A2'
        _widths(ws)
    if not n:
        raise OfficeError('没有内容，没有建')
    left = _save_book(wb, p)
    return '建好了 %s：%s%s' % (path, '；'.join('%s %d 行' % (ws.title, ws.max_row) for ws in wb.worksheets), _left(left))


def _left(n):
    return '。有 %d 个公式这里算不了，用 Excel / WPS 打开才会出数' % n if n else ''


def _untouchable(p, names):
    """保存时会丢东西的表格，不改。"""
    if any(n.startswith('xl/charts/') for n in names):
        why = '图表'
    elif any(n.startswith(('xl/pivotTables/', 'xl/slicers/')) for n in names):
        why = '透视表'
    else:
        why = ''
        with zipfile.ZipFile(p) as z:
            for n in names:
                if n.startswith('xl/drawings/drawing') and re.search(rb'<(?:\w+:)?(?:sp|cxnSp|grpSp)[ >]', z.read(n)):
                    why = '图形或文本框'
    if why:
        raise OfficeError('这个表格里有%s，改了会丢，所以没改。可以读出来另外做一份新的' % why)
    return any(n.startswith('xl/worksheets/sheet') and b'<extLst' in _part(p, n) for n in names)


def _part(p, name):
    with zipfile.ZipFile(p) as z:
        return z.read(name)


_TOTAL = re.compile(r'\s*(合\s*计|总\s*计|小\s*计|汇\s*总|total|sum)', re.I)


def _make_room(wb, ws, r, n):
    """第 r 行是合计：挪到 n 行以后，求和的范围跟着变长。拿不准就不做。"""
    cells = {c: ws.cell(r, c) for c in range(1, ws.max_column + 1)}
    no = OfficeError('第 %d 行是合计，没法自动往下挪。用 cells 自己写：新内容从第 %d 行写起，合计重写到第 %d 行' % (r, r, r + n))
    if any(m.min_row <= r <= m.max_row for m in ws.merged_cells.ranges):
        raise no
    for s in wb.worksheets:
        for (y, _x), c in s._cells.items():
            if c.data_type == 'f' and not (s is ws and y == r) and re.search(r'[A-Z]\$?%d(?!\d)' % r, str(c.value)):
                raise no                                # 别处的公式用到了这个合计
    for x, c in cells.items():
        v = c.value
        if c.data_type == 'f':
            v, k = re.subn(r'(:\$?[A-Z]{1,3}\$?)%d(?!\d)' % (r - 1), lambda m: m[1] + str(r - 1 + n), str(v))
            if not k and re.search(r'SUM|AVERAGE|COUNT|MAX|MIN|:', v, re.I):
                raise no
            if not k:
                v = re.sub(r'(?<![\d$A-Z])(\$?[A-Z]{1,3})%d(?!\d)' % r, lambda m: m[1] + str(r + n), v)
        new = ws.cell(r + n, x)
        _copy_style(c, new)
        new.value = v
    if ws.row_dimensions[r].height:
        ws.row_dimensions[r + n].height = ws.row_dimensions[r].height
    for x, c in cells.items():
        c.value = None
        _copy_style(ws.cell(r - 1, x), c)


def excel_edit(folder, path, sheet='', cells=None, append_rows=None, save_as=''):
    from openpyxl.formula.translate import Translator
    p = _path(folder, path, '.xlsx', True)
    to = _path(folder, save_as, '.xlsx') if save_as else p
    if to != p and os.path.exists(to):
        raise OfficeError('已经有 %s 了，换个名字' % save_as)
    if isinstance(cells, str):
        try:
            cells = json.loads(cells)
        except ValueError:
            cells = [0]
    if cells and not isinstance(cells, dict):
        raise OfficeError('cells 要写成 {"B3": 12, "C3": "备注"}')
    rows = _rows(append_rows, 'append_rows')
    if not cells and not rows:
        raise OfficeError('没说要改什么：cells 或 append_rows 至少给一个')
    lossy = _untouchable(p, _look(p))
    wb = _open_book(p, rich_text=True)
    ws, said = _sheet(wb, sheet), []
    for at, v in (cells or {}).items():
        at = str(at).strip().upper()
        if not re.fullmatch(r'[A-Z]{1,3}[1-9]\d{0,5}', at):
            raise OfficeError('格子要写成 B3 这样：%s' % at[:20])
        was = _show(ws[at].value)
        _put_like(ws, ws[at], v)
        said.append('%s：%s → %s' % (at, was or '空', _show(ws[at].value) or '空'))
    if rows:
        bottom = _last_row(ws)
        totals = [r for r in range(max(3, bottom - 5), bottom + 1) if any(isinstance(c.value, str) and _TOTAL.match(c.value) for c in ws[r])]
        if totals and totals[-1] != bottom:
            raise OfficeError('合计（第 %d 行）下面还有别的内容，不知道该加在哪，没有改。先读一遍，用 cells 写到指定的格子' % totals[-1])
        total = bottom if totals else 0
        last = bottom - 1 if total else bottom          # 加在最后一行有内容的后面；空着的、只有公式的行先用掉
        while last > 1 and all(c.value in (None, '') or c.data_type == 'f' for c in ws[last]):
            last -= 1
        need = len(rows) - (total - 1 - last) if total else 0
        if need > 0:
            _make_room(wb, ws, total, need)
            total += need
        wide = max(ws.max_column, max(map(len, rows)))
        for k, row in enumerate(rows, 1):
            for x in range(1, wide + 1):
                v, up, c = row[x - 1] if x <= len(row) else None, ws.cell(last, x) if last else None, ws.cell(last + k, x)
                if up is not None and last > 1 and not c.has_style:
                    _copy_style(up, c)
                if v in (None, '') and c.data_type == 'f':
                    continue                            # 模板里这一行本来就有公式
                if v in (None, '') and up is not None and up.data_type == 'f' and isinstance(up.value, str):      # 上一行这一列是公式：跟着往下填
                    c.value = Translator(up.value, up.coordinate).translate_formula(c.coordinate)
                else:
                    _put_like(ws, c, v)
        for t in ws.tables.values():
            m = re.fullmatch(r'(.+:[A-Z]+)(\d+)', t.ref)
            if m and int(m[2]) == last:
                t.ref = m[1] + str(last + len(rows))
                if t.autoFilter is not None:
                    t.autoFilter.ref = t.ref
        said.append('加了 %d 行（第 %d 到 %d 行）%s' % (len(rows), last + 1, last + len(rows), '，合计在第 %d 行' % total if total else ''))
    left = _save_book(wb, to)
    return '改好了 %s「%s」：%s%s%s' % (save_as or path, ws.title, '；'.join(said)[:2500], _left(left), '。注意：里面有些新式的下拉选项或条件格式可能没保住' if lossy else '')


# ---------------------------------------------------------------- Word
_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_SKIP = {_W + 'del', _W + 'moveFrom', '{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback'}


def _open_doc(p):
    import docx
    _look(p)
    try:
        return docx.Document(p)
    except Exception as e:
        raise OfficeError('这个文档打不开：%s' % str(e)[:100]) from None


def _text(el):
    """一段（或一个格子）里看得见的字。"""
    if el.tag in _SKIP:
        return ''
    if el.tag == _W + 't':
        return el.text or ''
    if el.tag == _W + 'tab' and el.getparent().tag == _W + 'r':
        return '\t'
    if el.tag in (_W + 'br', _W + 'cr'):
        return '\n'
    return ''.join(_text(c) for c in el)


def _cell_text(tc):
    return '\n'.join(t for t in (_text(x) for x in tc.iter(_W + 'p')) if t)


def _blocks(el):
    """按顺序的段落和表格；内容控件里的也算。"""
    for c in el:
        if c.tag in (_W + 'p', _W + 'tbl'):
            yield c
        elif c.tag in (_W + 'sdt', _W + 'sdtContent', _W + 'ins'):
            yield from _blocks(c)


def _tables(doc):
    return [b for b in _blocks(doc.element.body) if b.tag == _W + 'tbl']


def _trs(tbl):
    return [t for t in tbl.iter(_W + 'tr') if next(t.iterancestors(_W + 'tbl')) is tbl]


def _tcs(tr):
    return [t for t in tr.iter(_W + 'tc') if next(t.iterancestors(_W + 'tr')) is tr]


def _parts(doc):
    """正文 + 页眉页脚。"""
    seen, out = set(), [doc.element.body]
    for s in doc.sections:
        for h in (s.header, s.footer, s.first_page_header, s.first_page_footer, s.even_page_header, s.even_page_footer):
            if not h.is_linked_to_previous and id(h.part) not in seen:
                seen.add(id(h.part))
                out.append(h._element)
    return out


def word_read(folder, path, start=1):
    doc = _open_doc(_path(folder, path, '.docx', True))
    names = {s.style_id: s.name for s in doc.styles}
    out, size, n, t, start = [], 0, 0, 0, max(1, int(start or 1))
    for b in _blocks(doc.element.body):
        n += 1
        if b.tag == _W + 'p':
            txt = _text(b).strip()
            st = b.find('%spPr/%spStyle' % (_W, _W))
            m = re.match(r'(?:Heading|标题) ?(\d)', names.get(st.get(_W + 'val'), '') if st is not None else '', re.I)
            line = ('#' * int(m[1]) + ' ' if m else '') + txt if txt else ''
        else:
            t += 1
            line = '【表格 %d】\n' % t + '\n'.join('第 %d 行 | %s' % (i, ' | '.join(_cell_text(c).replace('\n', ' ⏎ ') or '（空）' for c in _tcs(tr)))
                                              for i, tr in enumerate(_trs(b), 1))
        if n < start or not line:
            continue
        if size + len(line) > MAX_OUT and out:
            out.append('……还没完，接着看用 start=%d' % n)
            break
        line = line[:MAX_OUT] + ('……（这一块太长，后面省略了）' if len(line) > MAX_OUT else '')
        size += len(line) + 1
        out.append(line)
    else:
        extra = [x for x in (_text(h).strip() for h in _parts(doc)[1:]) if x]
        if extra:
            out.append('【页眉页脚】' + ' / '.join(extra)[:300])
    return '\n'.join(out) or '（文档是空的）'


def _font(style, name='微软雅黑'):
    from docx.oxml.ns import qn
    style.font.name = name
    style.element.get_or_add_rPr().get_or_add_rFonts().set(qn('w:eastAsia'), name)


def _bold(par, text):
    for i, s in enumerate(re.split(r'\*\*(.+?)\*\*', text)):
        if s:
            par.add_run(s).bold = True if i % 2 else None


def _write_blocks(doc, content):
    """# 标题、- 列表、| 表格 |、**加粗**，其余每行一段。返回 (段落数, 表格数)。"""
    lines, i, ps, ts = str(content).replace('\r\n', '\n').split('\n'), 0, 0, 0
    has = {s.name for s in doc.styles}
    while i < len(lines):
        s = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', lines[i]).strip()
        i += 1
        if not s:
            continue
        if s.startswith('|') and s.count('|') > 1:
            rows = []
            i -= 1
            while i < len(lines) and lines[i].strip().startswith('|'):
                row = [x.strip() for x in lines[i].strip().strip('|').split('|')]
                if not all(re.fullmatch(r':?-{2,}:?', x) for x in row):
                    rows.append(row)
                i += 1
            if not rows:
                continue
            wide = max(map(len, rows))
            t = doc.add_table(len(rows), wide)
            if 'Table Grid' in has:
                t.style = 'Table Grid'
            for y, row in enumerate(rows):
                for x, v in enumerate(row):
                    _bold(t.cell(y, x).paragraphs[0], '**%s**' % v.replace('**', '') if y == 0 and v else v)
            doc.add_paragraph()
            ts += 1
            continue
        ps += 1
        m = re.match(r'(#{1,4})\s+(.+)', s)
        if m and 'Heading %d' % len(m[1]) in has:
            doc.add_heading(m[2].replace('**', ''), len(m[1]))
        elif re.match(r'[-*•]\s+', s) and 'List Bullet' in has:
            _bold(doc.add_paragraph(style='List Bullet'), re.sub(r'^[-*•]\s+', '', s))
        else:
            _bold(doc.add_paragraph(), m[2] if m else s)
    return ps, ts


def word_create(folder, path, content, overwrite=False):
    import docx
    p = _path(folder, path, '.docx')
    if os.path.exists(p) and overwrite is not True:
        raise OfficeError('已经有 %s 了：要改它用 word_edit，要整个重做就带 overwrite=true' % path)
    doc = docx.Document()
    for s in doc.styles:
        if s.name == 'Normal' or s.name.startswith('Heading'):
            _font(s)
    ps, ts = _write_blocks(doc, content)
    if not ps + ts:
        raise OfficeError('没有内容，没有建')
    _save(p, doc.save)
    return '建好了 %s：%d 段文字，%d 个表格' % (path, ps, ts)


def _set_t(t, text):
    """写进一个 w:t；里面的换行变成真的换行。"""
    from docx.oxml import OxmlElement
    parts = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', text).split('\n')
    t.text = parts[0]
    t.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
    for more in parts[1:]:
        br, t2 = OxmlElement('w:br'), OxmlElement('w:t')
        t2.text = more
        t2.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
        t.addnext(br)
        br.addnext(t2)
        t = t2


def _replace(par, old, new):
    """一段里换字：字可能被拆在好几小截里，格式跟着第一截。返回换了几处。"""
    n, start = 0, 0
    while True:
        ts = [t for t in par.iter(_W + 't') if next(t.iterancestors(_W + 'p')) is par and not any(a.tag == _W + 'del' for a in t.iterancestors())]
        full = ''.join(t.text or '' for t in ts)
        at = full.find(old, start)
        if at < 0:
            return n
        pos, first = 0, True
        for t in ts:
            s = t.text or ''
            a, b = max(at - pos, 0), min(at + len(old) - pos, len(s))
            pos += len(s)
            if a < b:
                _set_t(t, s[:a] + (new if first else '') + s[b:])
                first = False
        n, start = n + 1, at + len(new.replace('\n', ''))


def _fill(tc, text):
    """整个格子换成 text，格式跟着原来的第一截字。"""
    from docx.oxml import OxmlElement
    ps = [p for p in tc.iter(_W + 'p') if next(p.iterancestors(_W + 'tc')) is tc]
    if not ps:
        raise OfficeError('这个格子写不了')
    for p in ps[1:]:
        p.getparent().remove(p)
    p, r = ps[0], ps[0].find('.//' + _W + 'r')
    props = copy.deepcopy(r.find(_W + 'rPr')) if r is not None and r.find(_W + 'rPr') is not None else None
    for c in list(p):
        if c.tag != _W + 'pPr':
            p.remove(c)
    r, t = OxmlElement('w:r'), OxmlElement('w:t')
    if props is not None:
        r.append(props)
    r.append(t)
    p.append(r)
    _set_t(t, str(text))


def _table(doc, k):
    ts = _tables(doc)
    if not 1 <= int(k or 1) <= len(ts):
        raise OfficeError('没有第 %s 个表格，一共 %d 个' % (k, len(ts)))
    return ts[int(k or 1) - 1]


def word_edit(folder, path, replace=None, cells=None, add_rows=None, append='', save_as=''):
    p = _path(folder, path, '.docx', True)
    to = _path(folder, save_as, '.docx') if save_as else p
    if to != p and os.path.exists(to):
        raise OfficeError('已经有 %s 了，换个名字' % save_as)
    doc, said = _open_doc(p), []
    todo = [_list(x, w) for x, w in ((replace, 'replace'), (cells, 'cells'), (add_rows, 'add_rows'))]
    if any(not isinstance(x, dict) for g in todo for x in g):
        raise OfficeError('replace、cells、add_rows 里每一项都要是 {…}')
    if not any(todo) and not str(append or '').strip():
        raise OfficeError('没说要改什么')
    for x in todo[1]:
        trs = _trs(_table(doc, x.get('table')))
        r, c = int(x.get('row') or 0), int(x.get('col') or 0)
        tcs = _tcs(trs[r - 1]) if 1 <= r <= len(trs) else []
        if not 1 <= c <= len(tcs):
            raise OfficeError('表格 %s 没有第 %d 行第 %d 列' % (x.get('table') or 1, r, c))
        _fill(tcs[c - 1], x.get('text') or '')
        said.append('表格 %s 第 %d 行第 %d 列填好' % (x.get('table') or 1, r, c))
    for x in todo[2]:
        tbl = _table(doc, x.get('table'))
        rows = _rows(x.get('rows'), 'rows')
        blank = [tr for tr in _trs(tbl)[1:] if not any(_cell_text(tc).strip() for tc in _tcs(tr))]      # 模板里留的空行先用掉
        last = None
        for row in rows:
            if blank:
                last = blank.pop(0)
            else:
                trs = _trs(tbl)
                if last is None:
                    last = trs[-2] if len(trs) > 2 and _TOTAL.match(_text(trs[-1]).strip()) else trs[-1]      # 加在合计前面
                new = copy.deepcopy(last)
                last.addnext(new)
                last = new
            tcs = _tcs(last)
            if len(row) > len(tcs):
                raise OfficeError('表格 %s 只有 %d 列，给了 %d 个' % (x.get('table') or 1, len(tcs), len(row)))
            for i, tc in enumerate(tcs):
                _fill(tc, row[i] if i < len(row) and row[i] is not None else '')
        said.append('表格 %s 加了 %d 行' % (x.get('table') or 1, len(rows)))
    for x in todo[0]:
        old, new = str(x.get('old') or ''), str(x.get('new') if x.get('new') is not None else '')
        if not old:
            raise OfficeError('replace 里要写 old（原来的字）')
        n = sum(_replace(q, old, new) for part in _parts(doc) for q in list(part.iter(_W + 'p')))
        if not n:
            raise OfficeError('文档里没有「%s」，什么都没改。old 要照抄文档里的字，不能跨段' % old[:40])
        said.append('「%s」换了 %d 处' % (old[:30], n))
    if str(append or '').strip():
        said.append('最后加了 %d 段、%d 个表格' % _write_blocks(doc, append))
    _save(to, doc.save)
    return '改好了 %s：%s' % (save_as or path, '；'.join(said)[:2500])


# ---------------------------------------------------------------- 给模型的说明
def _obj(req, **props):
    return {'type': 'object', 'properties': props, 'required': req}


_S, _I, _B, _A = {'type': 'string'}, {'type': 'integer'}, {'type': 'boolean'}, {'type': 'array', 'items': {'type': 'array', 'items': {}}}


def _d(base, text):
    return dict(base, description=text)


TOOLS = {
    'excel_read': ('读 Excel（.xlsx）。给出行号、列字母、公式和算出来的数。改之前先读。',
                   _obj(['path'], path=_S, sheet=_d(_S, '工作表名，不写 = 第一张'), start_row=_d(_I, '从第几行看起'), find=_d(_S, '只看有这个词的行')), excel_read),
    'excel_create': ('新建 Excel。第一行当表头。数字写成数字；电话、单号写成文字；日期写 2026-01-31；合计、金额用公式（=SUM(B2:B9)），不要自己算。',
                     _obj(['path', 'sheets'], path=_d(_S, '如 清单.xlsx'), overwrite=_d(_B, '同名的整个换掉'),
                          sheets={'type': 'array', 'items': _obj(['rows'], name=_S, rows=_A)}), excel_create),
    'excel_edit': ('改已有的 Excel，原来的格式和公式都留着。改格子用 cells；加行用 append_rows（加在最后，有合计行会自动往下挪；从 A 列开始，空着写 null，公式列写 null 会自动填）。',
                   _obj(['path'], path=_S, sheet=_S, cells=_d({'type': 'object'}, '{"B3": 12, "D3": "=B3*C3"}'), append_rows=_A,
                        save_as=_d(_S, '另存成新文件，不动原来的（拿模板填时用）')), excel_edit),
    'word_read': ('读 Word（.docx）的文字和表格。改之前先读。', _obj(['path'], path=_S, start=_d(_I, '从第几块看起')), word_read),
    'word_create': ('新建 Word。content 每行一段：「# 标题」「- 列表」「| 表格 | 一行 |」「**加粗**」。',
                    _obj(['path', 'content'], path=_d(_S, '如 说明.docx'), content=_S, overwrite=_d(_B, '同名的整个换掉')), word_create),
    'word_edit': ('改已有的 Word，排版留着。replace 换字；cells 填表格里的格子；add_rows 给表格加行（先用掉空着的行）；append 在最后加内容（写法同 word_create）。',
                  _obj(['path'], path=_S, replace={'type': 'array', 'items': _obj(['old', 'new'], old=_d(_S, '照抄原文'), new=_S)},
                       cells={'type': 'array', 'items': _obj(['table', 'row', 'col', 'text'], table=_I, row=_I, col=_I, text=_S)},
                       add_rows={'type': 'array', 'items': _obj(['table', 'rows'], table=_I, rows=_A)}, append=_S,
                       save_as=_d(_S, '另存成新文件，不动原来的（拿模板填时用）')), word_edit),
}


def call(name, folder, args):
    """用一个工具；不行抛 OfficeError。"""
    if name not in TOOLS:
        raise OfficeError('没有这个工具：%s' % name)
    props = TOOLS[name][1]
    bad = [k for k in args if k not in props['properties']] + [k for k in props['required'] if k not in args]
    if bad:
        raise OfficeError('参数不对：%s。要的是：%s' % ('、'.join(bad), '、'.join(props['properties'])))
    try:
        return TOOLS[name][2](folder, **args)
    except OfficeError:
        raise
    except (TypeError, ValueError, AttributeError) as e:
        raise OfficeError('参数不对：%s' % str(e)[:150]) from None


# ---------------------------------------------------------------- 当插件用（MCP，标准输入输出，一行一条）
def serve(folder, read=None, write=None):
    read, write = read or sys.stdin, write or sys.stdout
    for line in read:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if not isinstance(m, dict) or 'id' not in m or 'method' not in m:
            continue
        k, q, back = m['method'], m.get('params') or {}, {'jsonrpc': '2.0', 'id': m['id']}
        if k == 'initialize':
            back['result'] = {'protocolVersion': q.get('protocolVersion') or '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'office', 'version': '1'}}
        elif k == 'tools/list':
            back['result'] = {'tools': [{'name': n, 'description': t[0], 'inputSchema': t[1]} for n, t in TOOLS.items()]}
        elif k == 'tools/call':
            bad = False
            try:
                text = call(str(q.get('name')), folder, dict(q.get('arguments') or {}))
            except Exception as e:
                text, bad = ('做不了：%s' % e) if isinstance(e, OfficeError) else '执行失败：%s: %s' % (type(e).__name__, str(e)[:150]), True
            back['result'] = {'content': [{'type': 'text', 'text': text}], 'isError': bad}
        elif k == 'ping':
            back['result'] = {}
        else:
            back['error'] = {'code': -32601, 'message': 'no such method'}
        write.write(json.dumps(back, ensure_ascii=False) + '\n')
        write.flush()


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != '--mcp' or not os.path.isdir(sys.argv[2]):
        sys.exit('用法：python office_tools.py --mcp <文件夹>')
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    serve(sys.argv[2])
