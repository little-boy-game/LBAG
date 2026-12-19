# -*- coding: utf-8 -*-
"""
office 文档读取 MCP 工具

三个工具，按"文件类型相似"分组：
  read_doc   —— Word / 文本 / PDF 类（.docx .doc .rtf .wps .odt .pdf .txt .md .html ...）
  read_sheet —— 表格类（.xlsx .xlsm .xls .ods .et .csv .tsv）
  read_slide —— 演示文稿类（.pptx .ppsx .ppt .dps .odp）

实现要点：
  * 新格式（docx/xlsx/pptx/csv/odt/ods）用纯 Python 库，快且不弹窗；
  * 老格式（doc/xls/ppt/rtf/wps/et/dps）走 COM（Word / Excel / PowerPoint 或 WPS 对应组件）；
  * 输出全部是纯文本字符串（MCP 只取 text 内容），日志一律写 stderr。
"""

import os
import sys
import re
import csv as _csvmod
import json
import zlib
from datetime import datetime, date, time

# 项目根目录（本文件在 tools/customTool/office/ 下，向上 4 层）
ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from mcp.server.mcpserver import MCPServer

DEFAULT_MAX_CHARS = 8000

# 服务名会变成工具名前缀：office__read_doc
server = MCPServer("office", version="1.0.0")


def _log(msg):
    """日志走 stderr，stdout 是 MCP 协议通道，不能碰。"""
    print("[office] " + str(msg), file=sys.stderr, flush=True)


# ======================================================================
# 通用小工具
# ======================================================================

DOC_EXT = (
    ".docx", ".docm", ".doc", ".rtf", ".wps", ".odt",
    ".pdf", ".txt", ".md", ".markdown", ".log", ".json", ".html", ".htm",
)
SHEET_EXT = (".xlsx", ".xlsm", ".xls", ".ods", ".et", ".csv", ".tsv")
SLIDE_EXT = (".pptx", ".ppsx", ".ppt", ".dps", ".odp")

TOOL_HINT = {
    "read_doc": (DOC_EXT, "read_doc", ".xlsx/.xls/.et/.csv → 请用 read_sheet；.pptx/.ppt/.dps → 请用 read_slide"),
    "read_sheet": (SHEET_EXT, "read_sheet", ".docx/.doc/.pdf → 请用 read_doc；.pptx/.ppt → 请用 read_slide"),
    "read_slide": (SLIDE_EXT, "read_slide", ".docx/.doc/.pdf → 请用 read_doc；.xlsx/.xls/.csv → 请用 read_sheet"),
}


# ----------------------------------------------------------------------
# 文件头嗅探：后缀经常骗人（.csv 其实是 xlsx、.doc 其实是 docx……）
# ----------------------------------------------------------------------

_HANDLER = {
    ".docx": "docx", ".docm": "docx", ".odt": "odt", ".pdf": "pdf",
    ".html": "html", ".htm": "html",
    ".txt": "text", ".md": "text", ".markdown": "text", ".json": "text", ".log": "text",
    ".doc": "word_com", ".rtf": "word_com", ".wps": "word_com",
    ".xlsx": "xlsx", ".xlsm": "xlsx", ".xls": "xls", ".ods": "ods",
    ".csv": "csv", ".tsv": "csv", ".et": "excel_com",
    ".pptx": "pptx", ".ppsx": "pptx", ".odp": "odp",
    ".ppt": "ppt_com", ".dps": "ppt_com",
}


def _handler_of(ext: str) -> str:
    return _HANDLER.get(ext or "", "")


def _sniff_zip(path: str) -> str:
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            low = [n.lower() for n in names]
            if "mimetype" in low:
                try:
                    m = z.read(names[low.index("mimetype")]).decode("ascii", "ignore").strip()
                except Exception:
                    m = ""
                for key, ext in (("opendocument.text", ".odt"),
                                 ("opendocument.spreadsheet", ".ods"),
                                 ("opendocument.presentation", ".odp")):
                    if key in m:
                        return ext
            for pre, ext in (("word/", ".docx"), ("xl/", ".xlsx"), ("ppt/", ".pptx")):
                if any(n.startswith(pre) for n in low):
                    return ext
            if "[content_types].xml" in low:
                try:
                    ct = z.read(names[low.index("[content_types].xml")]).decode("utf-8", "ignore")
                except Exception:
                    ct = ""
                for key, ext in (("wordprocessingml", ".docx"),
                                 ("spreadsheetml", ".xlsx"),
                                 ("presentationml", ".pptx")):
                    if key in ct:
                        return ext
    except Exception:
        return ""
    return ""


def _sniff_ole(path: str) -> str:
    """老式复合文档（OLE）：.doc .xls .ppt .wps .et .dps 都长这样，看里面的流名分辨。"""
    try:
        import olefile
        if not olefile.isOleFile(path):
            return ""
        with olefile.OleFileIO(path) as ole:
            flat = ["/".join(x).lower() for x in ole.listdir()]
    except Exception:
        return ""
    if any("worddocument" in x for x in flat):
        return ".doc"
    if any(x.startswith("workbook") or x.startswith("book") for x in flat):
        return ".xls"
    if any("powerpoint document" in x for x in flat):
        return ".ppt"
    return ""


def _looks_text(path: str) -> bool:
    """看文件是不是纯文本（没有 NUL 字节，能按常见编码解开）。"""
    try:
        with open(path, "rb") as f:
            chunk = f.read(4096)
    except Exception:
        return False
    if not chunk or b"\x00" in chunk:
        return False
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            chunk.decode(enc)
            return True
        except UnicodeDecodeError:
            continue
    return False


def _sniff_ext(path: str) -> str:
    """只看文件头猜真实格式，猜不出返回 ""。"""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except Exception:
        return ""
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"{\\rtf"):
        return ".rtf"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return _sniff_ole(path)
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06") or head.startswith(b"PK\x07\x08"):
        return _sniff_zip(path)
    return ""


def _join_note(*notes) -> str:
    return "\n".join(n for n in notes if n)


_BINARY_EXT = (
    ".docx", ".docm", ".doc", ".rtf", ".wps", ".odt", ".pdf",
    ".xlsx", ".xlsm", ".xls", ".ods", ".et",
    ".pptx", ".ppsx", ".ppt", ".dps", ".odp",
)


def _effective_ext(real: str, ext: str, tool: str):
    """返回 (真正用来分派的扩展名, 提示)。后缀和文件头不一致时按文件头走。"""
    guess = _sniff_ext(real)
    if not guess:
        # 认不出文件头：如果后缀声称是二进制 office 格式，内容却是纯文本，按文本读
        if ext in _BINARY_EXT and _looks_text(real):
            if tool == "read_sheet":
                return ".csv", "（提示：后缀是 {}，内容其实是纯文本/CSV，已按 CSV 读取）".format(ext)
            if tool == "read_doc":
                return ".txt", "（提示：后缀是 {}，内容其实是纯文本，已按文本读取）".format(ext)
            raise ValueError(
                "这个文件后缀是 {}，但内容其实是纯文本，不是演示文稿。\n"
                "请改用 office__read_doc 或 office__read_sheet 来读。".format(ext)
            )
        return ext, ""
    if guess == ext:
        return ext, ""
    if _handler_of(guess) == _handler_of(ext):
        return ext, ""
    allowed = TOOL_HINT[tool][0]
    if guess in allowed:
        return guess, "（提示：后缀是 {}，文件头其实是 {} 格式，已按 {} 读取）".format(
            ext or "无", guess.lstrip("."), guess.lstrip("."))
    other = ""
    for t, (exts, _n, _h) in TOOL_HINT.items():
        if guess in exts:
            other = t
            break
    if other:
        raise ValueError(
            "这个文件后缀是 {}，但文件头显示它其实是 {} 格式。\n请改用 office__{} 来读。".format(
                ext or "无", guess.lstrip("."), other)
        )
    return ext, ""


def _resolve(path: str, tool: str) -> str:
    """把用户给的路径规范成绝对路径，并校验存在性 / 扩展名。"""
    raw = str(path or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("没有提供文件路径")

    p = os.path.expanduser(raw)
    candidates = []
    if os.path.isabs(p):
        candidates.append(p)
    else:
        # 相对路径：先按当前工作目录，再按项目根目录试
        candidates.append(os.path.abspath(p))
        candidates.append(os.path.join(ROOT, p))

    real = None
    for c in candidates:
        if os.path.exists(c):
            real = os.path.abspath(c)
            break
    if real is None:
        raise ValueError(
            "文件不存在：{}\n（提示：请给绝对路径，例如 D:\\文件\\报告.docx）".format(raw)
        )
    if os.path.isdir(real):
        raise ValueError("这是一个文件夹，不是文件：{}\n请用列目录工具查看里面有什么文件。".format(real))

    ext = os.path.splitext(real)[1].lower()
    allowed, _name, hint = TOOL_HINT[tool]
    if ext not in allowed:
        # 后缀不在支持范围，但文件头可能是对的（比如 .dat 其实是 xlsx）
        guess = _sniff_ext(real)
        if guess and guess in allowed:
            return real
        raise ValueError(
            "这个工具不支持 {} 文件。{}\n{}".format(
                ext or "（无扩展名）",
                "（文件头看起来像 {}）".format(guess.lstrip(".")) if guess else "",
                hint,
            )
        )
    return real


def _clip(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """统一换行并截断，避免把上下文撑爆。"""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text).strip("\n")
    try:
        limit = int(max_chars)
    except Exception:
        limit = DEFAULT_MAX_CHARS
    limit = max(200, limit)
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…（内容较长，已截断。全文共 {} 字符，可调大 max_chars，或分段读取）".format(len(text))


def _decode_bytes(raw: bytes) -> str:
    """文本文件编码探测：BOM 优先，其次 utf-8，再退 GB18030（兼容 GBK）。"""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            return raw.decode("utf-16")
        except Exception:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig")
        except Exception:
            pass
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _read_text_file(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    return _decode_bytes(raw)


def _cell_text(v) -> str:
    """把任意单元格值转成干净的字符串。"""
    if v is None:
        return ""
    if isinstance(v, float):
        if v == int(v) and abs(v) < 1e16:
            return str(int(v))
        return ("%.10g" % v)
    if isinstance(v, (datetime, date, time)):
        return str(v)
    s = str(v).replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").strip()
    if len(s) > 300:
        s = s[:300] + "…"
    return s


def _md_table(rows) -> str:
    """二维列表 → markdown 风格表格（纯文本，模型好读）。"""
    rows = [[_cell_text(c).replace("\n", " ").replace("|", "\\|") for c in r] for r in rows]
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "|".join(["---"] * width) + "|"]
    for r in rows[1:]:
        out.append("| " + " | ".join(r) + " |")
    return "\n".join(out)


def _parse_range(selector: str, total: int, kind: str = "页"):
    """'1-5' / '2' / '1,3' / '' → 1-based 序号列表（自动裁到 1..total）。"""
    selector = str(selector or "").strip().lower().replace(" ", "")
    if not selector:
        return list(range(1, total + 1))
    idx = []
    for part in re.split(r"[,，、]", selector):
        if not part:
            continue
        m = re.match(r"^(\d*)[-~](\d*)$", part)
        if m:
            a, b = m.group(1), m.group(2)
            try:
                start = int(a) if a else 1
                end = int(b) if b else total
            except ValueError:
                raise ValueError("{}范围写法不对：{}（应像 1-5 或 3）".format(kind, selector))
            if end < start:
                start, end = end, start
            idx.extend(range(max(1, start), min(total, end) + 1))
        elif part.isdigit():
            idx.append(int(part))
        else:
            raise ValueError("{}范围写法不对：{}（应像 1-5 或 3）".format(kind, selector))
    idx = [i for i in sorted(set(idx)) if 1 <= i <= total]
    if not idx:
        raise ValueError("{}范围超出，一共只有 {} {}".format(kind, total, kind))
    return idx


# ======================================================================
# Word / 文本类
# ======================================================================

def _docx_text(path: str) -> str:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    with open(path, "rb") as fh:
        doc = docx.Document(fh)
    lines = []

    def _para(p):
        t = (p.text or "").strip()
        if not t:
            return
        style = ""
        try:
            style = (p.style.name or "") if p.style is not None else ""
        except Exception:
            style = ""
        low = style.lower()
        if low.startswith("heading"):
            lvl = re.sub(r"\D", "", style) or "1"
            lines.append("#" * int(lvl) + " " + t)
        elif low.startswith("title"):
            lines.append("# " + t)
        else:
            lines.append(t)

    body = doc.element.body
    for child in body.iterchildren():
        tag = child.tag.split("}")[-1]
        if tag == "p":
            _para(Paragraph(child, doc))
        elif tag == "tbl":
            tbl = Table(child, doc)
            rows = [[c.text for c in r.cells] for r in tbl.rows]
            md = _md_table(rows)
            if md:
                lines.append(md)

    # 页眉页脚
    try:
        for sec in doc.sections:
            for name, part in (("页眉", sec.header), ("页脚", sec.footer)):
                txt = "\n".join(p.text.strip() for p in part.paragraphs if p.text.strip())
                if txt:
                    lines.append("[{}] {}".format(name, txt.replace("\n", " / ")))
    except Exception:
        pass

    return "\n\n".join(lines)


def _odt_text(path: str) -> str:
    from odf.opendocument import load
    from odf import text as odftext, teletype, table as odftable

    doc = load(path)
    lines = []
    for p in doc.getElementsByType(odftext.P):
        t = teletype.extractText(p).strip()
        if t:
            lines.append(t)
    for tbl in doc.getElementsByType(odftable.Table):
        rows = []
        for tr in tbl.getElementsByType(odftable.TableRow):
            row = []
            for td in tr.childNodes:
                if getattr(td, "tagName", "") in ("table:table-cell", "table:covered-table-cell"):
                    row.append(" ".join(teletype.extractText(p).strip()
                                         for p in td.getElementsByType(odftext.P)).strip())
            if any(c for c in row):
                rows.append(row)
        md = _md_table(rows)
        if md:
            lines.append(md)
    return "\n\n".join(lines)


def _com_word_text(path: str) -> str:
    """用 Word / WPS 打开 .doc .rtf .wps 等，取全文（含表格）。"""
    import pythoncom
    import win32com.client as w

    pythoncom.CoInitialize()
    last = None
    try:
        for prog in ("Word.Application", "KWPS.Application"):
            app = None
            try:
                app = w.DispatchEx(prog)
                try:
                    app.Visible = False
                except Exception:
                    pass
                try:
                    app.DisplayAlerts = 0
                except Exception:
                    pass
                doc = app.Documents.Open(
                    os.path.abspath(path),
                    ReadOnly=True,
                    ConfirmConversions=False,
                    AddToRecentFiles=False,
                )
                text = doc.Content.Text
                doc.Close(False)
                return _com_clean(text)
            except Exception as e:  # 换下一个引擎
                last = e
            finally:
                if app is not None:
                    try:
                        app.Quit()
                    except Exception:
                        pass
    finally:
        pythoncom.CoUninitialize()
    raise RuntimeError("Word/WPS 都打不开这个文件：{}".format(last))


def _com_clean(text: str) -> str:
    """COM 文本里有一堆控制字符（\\r、\\x07 等），清理成正常文本。"""
    s = str(text or "")
    s = s.replace("\r\x07", "\n").replace("\x07", "\t")
    s = s.replace("\x0b", "\n").replace("\x0c", "\n").replace("\r", "\n")
    s = "".join(ch for ch in s if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    return s


def _html_text(path: str) -> str:
    raw = _read_text_file(path)
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h[1-6]>", "\n", raw)
    raw = re.sub(r"(?i)<td[^>]*>|</td>|</th>", " | ", raw)
    raw = re.sub(r"(?s)<[^>]+>", "", raw)
    import html as _html
    raw = _html.unescape(raw)
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in raw.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _pdf_unescape(s: str) -> str:
    def rep(m):
        g = m.group(1)
        if g[0].isdigit():
            try:
                return chr(int(g, 8))
            except Exception:
                return ""
        return {"n": "\n", "r": "\n", "t": "\t", "b": "", "f": ""}.get(g, g)
    return re.sub(r"\\([0-7]{1,3}|.)", rep, s)


def _pdf_raw_text(path: str) -> str:
    """pypdf 打不开时的兜底：直接从 content stream 里抠 Tj / TJ 字符串。"""
    with open(path, "rb") as f:
        data = f.read()
    out = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", data, re.S):
        raw = m.group(1)
        try:
            raw = zlib.decompress(raw)
        except Exception:
            pass
        if b"BT" not in raw and b"Tj" not in raw and b"TJ" not in raw:
            continue
        txt = raw.decode("latin-1", errors="ignore")
        for block in re.findall(r"BT(.*?)ET", txt, re.S):
            pieces = []
            for mm in re.finditer(
                r"\(((?:\\.|[^\\()])*)\)\s*Tj|\[((?:[^\[\]]|\\.)*)\]\s*TJ", block, re.S
            ):
                if mm.group(1) is not None:
                    pieces.append(_pdf_unescape(mm.group(1)))
                else:
                    inner = "".join(
                        _pdf_unescape(x) for x in re.findall(r"\(((?:\\.|[^\\()])*)\)", mm.group(2))
                    )
                    pieces.append(inner)
            line = "".join(pieces).strip()
            if line:
                out.append(line)
    return "\n".join(out)


def _pdf_text(path: str, page_range: str = ""):
    """返回 (文本, 提示)。优先 pypdf；坏了就兜底抠流。"""
    note = ""
    n_pages = 0
    selected = ""
    try:
        import pypdf
        reader = pypdf.PdfReader(path, strict=False)
        n_pages = len(reader.pages)
        pages = _parse_range(page_range, n_pages)
        parts = []
        for i in pages:
            t = reader.pages[i - 1].extract_text() or ""
            parts.append("【第 {} 页】\n{}".format(i, t.strip()))
        selected = "\n\n".join(p for p in parts if p.strip())
        if len(pages) != n_pages:
            note = "（共 {} 页，本次读了第 {} 页）".format(n_pages, _join_pages(pages))
    except Exception as e:
        _log("pypdf 读取失败，改走兜底：%r" % (e,))
        selected = _pdf_raw_text(path)
        note = "（PDF 结构有点不规范，已用兜底方式提取，可能丢少量排版信息）"

    if not selected.strip():
        return "", "没有从 PDF 里提取到文字，可能是扫描件/纯图片 PDF（本工具不识别图片里的字）。"
    return selected, note


def _join_pages(pages):
    pages = list(pages)
    if not pages:
        return ""
    if len(pages) == 1:
        return str(pages[0])
    if pages == list(range(pages[0], pages[-1] + 1)):
        return "{}–{}".format(pages[0], pages[-1])
    return ",".join(str(p) for p in pages)


# ======================================================================
# 表格类
# ======================================================================

def _pick_sheets(names, selector: str):
    selector = str(selector or "").strip()
    if not selector:
        return list(names)
    picked = []
    for part in re.split(r"[,，]", selector):
        p = part.strip()
        if not p:
            continue
        if p.isdigit() and 1 <= int(p) <= len(names):
            picked.append(names[int(p) - 1])
            continue
        hits = [n for n in names if p.lower() in str(n).lower()]
        if hits:
            picked.extend(hits)
        else:
            raise ValueError("没找到工作表「{}」。现有工作表：{}".format(p, "、".join(map(str, names))))
    seen, res = set(), []
    for n in picked:
        if n not in seen:
            seen.add(n)
            res.append(n)
    return res or list(names)


def _xlsx_text(path: str, sheet: str, max_rows: int, show_formula: bool) -> str:
    import openpyxl

    with open(path, "rb") as fh:
        wb = openpyxl.load_workbook(fh, data_only=not show_formula)
    blocks = []
    for name in _pick_sheets(wb.sheetnames, sheet):
        ws = wb[name]
        lines = ["【工作表：{}】{} 行 × {} 列{}".format(
            name, ws.max_row, ws.max_column,
            "（显示公式）" if show_formula else "")]
        try:
            merged = [str(r) for r in ws.merged_cells.ranges]
            if merged:
                lines.append("合并单元格：" + "、".join(merged[:20]) + ("…" if len(merged) > 20 else ""))
        except Exception:
            pass
        n = 0
        for idx, row in enumerate(ws.iter_rows(values_only=True), 1):
            cells = [_cell_text(v) for v in row]
            while cells and not cells[-1]:
                cells.pop()
            if not cells:
                continue
            lines.append("{}: {}".format(idx, " | ".join(cells)))
            n += 1
            if n >= max_rows:
                lines.append("…（这张表只显示了前 {} 行非空数据，共 {} 行）".format(max_rows, ws.max_row))
                break
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _xls_text(path: str, sheet: str, max_rows: int) -> str:
    import xlrd

    book = xlrd.open_workbook(path)
    names = [s.name for s in book.sheets()]
    blocks = []
    for want in _pick_sheets(names, sheet):
        sh = book.sheet_by_name(want)
        lines = ["【工作表：{}】{} 行 × {} 列".format(want, sh.nrows, sh.ncols)]
        n = 0
        for r in range(sh.nrows):
            cells = []
            for c in range(sh.ncols):
                cell = sh.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        v = str(xlrd.xldate.xldate_as_datetime(cell.value, book.datemode))
                    except Exception:
                        v = cell.value
                    cells.append(_cell_text(v))
                elif cell.ctype == xlrd.XL_CELL_EMPTY:
                    cells.append("")
                else:
                    cells.append(_cell_text(cell.value))
            while cells and not cells[-1]:
                cells.pop()
            if not cells:
                continue
            lines.append("{}: {}".format(r + 1, " | ".join(cells)))
            n += 1
            if n >= max_rows:
                lines.append("…（只显示了前 {} 行非空数据，共 {} 行）".format(max_rows, sh.nrows))
                break
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _ods_text(path: str, sheet: str, max_rows: int) -> str:
    from odf.opendocument import load
    from odf import text as odftext, teletype, table as odftable

    doc = load(path)
    blocks = []
    for tbl in doc.getElementsByType(odftable.Table):
        name = tbl.getAttribute("name") or "Sheet"
        if sheet and sheet.strip() and sheet.strip().lower() not in name.lower() \
                and not sheet.strip().isdigit():
            continue
        lines = ["【工作表：{}】".format(name)]
        n = 0
        rows = []
        for tr in tbl.getElementsByType(odftable.TableRow):
            repeat = int(tr.getAttribute("numberrows") or 1)
            row = []
            for td in tr.childNodes:
                if getattr(td, "tagName", "") not in ("table:table-cell", "table:covered-table-cell"):
                    continue
                crep = int(td.getAttribute("numbercolumnsrepeated") or 1)
                txt = " ".join(
                    teletype.extractText(p).strip() for p in td.getElementsByType(odftext.P)
                ).strip()
                row.extend([txt] * min(crep, 60))
            while row and not row[-1]:
                row.pop()
            if row:
                rows.extend([row] * min(repeat, 20))
        for idx, row in enumerate(rows[:max_rows], 1):
            lines.append("{}: {}".format(idx, " | ".join(_cell_text(c) for c in row)))
        if len(rows) > max_rows:
            lines.append("…（只显示了前 {} 行，共约 {} 行）".format(max_rows, len(rows)))
        if len(lines) > 1:
            blocks.append("\n".join(lines))
    if not blocks:
        raise ValueError("这个 .ods 里没找到对应的工作表：{}".format(sheet))
    return "\n\n".join(blocks)


def _excel_com_text(path: str, max_rows: int) -> str:
    """用 Excel / WPS 表格打开 .xls .et 等，读出每个 sheet 的值。"""
    import pythoncom
    import win32com.client as w

    pythoncom.CoInitialize()
    last = None
    try:
        for prog in ("Excel.Application", "KET.Application"):
            app = None
            try:
                app = w.DispatchEx(prog)
                try:
                    app.Visible = False
                except Exception:
                    pass
                try:
                    app.DisplayAlerts = False
                except Exception:
                    pass
                wb = app.Workbooks.Open(os.path.abspath(path), ReadOnly=True, UpdateLinks=0)
                blocks = []
                for ws in wb.Worksheets:
                    lines = ["【工作表：{}】".format(ws.Name)]
                    vals = ws.UsedRange.Value
                    if not isinstance(vals, tuple):
                        vals = ((vals,),)
                    rows = list(vals)
                    n = 0
                    for idx, row in enumerate(rows, 1):
                        if not isinstance(row, tuple):
                            row = (row,)
                        cells = [_cell_text(v) for v in row]
                        while cells and not cells[-1]:
                            cells.pop()
                        if not cells:
                            continue
                        lines.append("{}: {}".format(idx, " | ".join(cells)))
                        n += 1
                        if n >= max_rows:
                            lines.append("…（只显示了前 {} 行非空数据，共 {} 行）".format(max_rows, len(rows)))
                            break
                    blocks.append("\n".join(lines))
                wb.Close(False)
                return "\n\n".join(blocks)
            except Exception as e:
                last = e
            finally:
                if app is not None:
                    try:
                        app.Quit()
                    except Exception:
                        pass
    finally:
        pythoncom.CoUninitialize()
    raise RuntimeError("Excel/WPS 都打不开这个文件：{}".format(last))


def _csv_text(path: str, max_rows: int) -> str:
    text = _read_text_file(path)
    sample = text[:4096]
    delim = ","
    if path.lower().endswith(".tsv"):
        delim = "\t"
    else:
        try:
            delim = _csvmod.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except Exception:
            delim = ","
    reader = _csvmod.reader(text.splitlines(), delimiter=delim)
    rows = []
    total = 0
    for i, row in enumerate(reader):
        total += 1
        if i < max_rows:
            rows.append(row)
    if not rows:
        return "（这个 CSV 是空的）"
    out = _md_table(rows)
    if total > max_rows:
        out += "\n…（只显示了前 {} 行，共 {} 行）".format(max_rows, total)
    return out


# ======================================================================
# 演示文稿类
# ======================================================================

def _pptx_slide_text(slide) -> str:
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    lines = []
    title_shape = None
    title = ""
    try:
        if slide.shapes.title is not None:
            title_shape = slide.shapes.title
            title = (title_shape.text_frame.text or "").strip().replace("\n", " ")
    except Exception:
        title_shape = None
        title = ""

    def walk(shapes, depth=0):
        for sh in shapes:
            # 标题已经在上面用 ### 输出过了，这里跳过，避免重复
            if title_shape is not None and getattr(sh, "shape_id", None) == title_shape.shape_id:
                continue
            try:
                st = sh.shape_type
            except Exception:
                st = None
            if st == MSO_SHAPE_TYPE.GROUP:
                walk(sh.shapes, depth + 1)
                continue
            if getattr(sh, "has_table", False) and sh.has_table:
                rows = [[c.text for c in r.cells] for r in sh.table.rows]
                md = _md_table(rows)
                if md:
                    lines.append(md)
                continue
            if getattr(sh, "has_chart", False) and sh.has_chart:
                try:
                    ch = sh.chart
                    ct = ""
                    try:
                        if ch.has_title:
                            ct = ch.chart_title.text_frame.text.strip()
                    except Exception:
                        ct = ""
                    series = []
                    for s in ch.series:
                        series.append("{}: {}".format(s.name, list(s.values)[:30]))
                    lines.append("[图表]{} {}".format((" " + ct) if ct else "", "；".join(series)))
                except Exception:
                    lines.append("[图表]（该图表无法读取数据）")
                continue
            if getattr(sh, "has_text_frame", False) and sh.has_text_frame:
                t = (sh.text_frame.text or "").strip()
                if t:
                    lines.append(t)

    walk(slide.shapes)

    body = "\n".join(x for x in lines if x.strip())
    out = ""
    if title:
        out += "### " + title + "\n"
    out += body

    # 备注
    try:
        if slide.has_notes_slide:
            nt = (slide.notes_slide.notes_text_frame.text or "").strip()
            if nt:
                out += "\n[备注] " + nt.replace("\n", " / ")
    except Exception:
        pass
    return out


def _pptx_text(path: str, slides: str, max_chars: int) -> str:
    from pptx import Presentation

    with open(path, "rb") as fh:
        prs = Presentation(fh)
    all_slides = list(prs.slides)
    total = len(all_slides)
    if total == 0:
        return "（这个 PPT 里没有幻灯片）"
    idxs = _parse_range(slides, total, "页")
    blocks = []
    for i in idxs:
        body = _pptx_slide_text(all_slides[i - 1]).strip()
        blocks.append("【第 {} 页】\n{}".format(i, body or "（这一页没有文字）"))
    head = "共 {} 页".format(total)
    if len(idxs) != total:
        head += "，本次读了第 {} 页".format(_join_pages(idxs))
    return head + "\n\n" + _clip("\n\n".join(blocks), max_chars - len(head) - 2)


def _odp_text(path: str, slides: str, max_chars: int) -> str:
    from odf.opendocument import load
    from odf import text as odftext, teletype

    doc = load(path)
    pages = doc.getElementsByType(odftext.P)
    lines = []
    for p in pages:
        t = teletype.extractText(p).strip()
        if t:
            lines.append(t)
    return _clip("\n".join(lines) or "（没读到文字）", max_chars)


def _ppt_com_text(path: str, slides: str, max_chars: int) -> str:
    """用 PowerPoint / WPS 演示打开 .ppt .dps。"""
    import pythoncom
    import win32com.client as w

    pythoncom.CoInitialize()
    last = None
    try:
        for prog in ("PowerPoint.Application", "KWPP.Application"):
            app = None
            try:
                app = w.DispatchEx(prog)
                pres = None
                for with_window in (False, True):
                    try:
                        pres = app.Presentations.Open(
                            os.path.abspath(path), True, False, with_window
                        )
                        break
                    except Exception as e:
                        last = e
                if pres is None:
                    raise RuntimeError("Presentations.Open 失败：{}".format(last))
                total = pres.Slides.Count
                idxs = _parse_range(slides, total, "页")
                blocks = []
                for i in idxs:
                    slide = pres.Slides(i)
                    lines = []
                    for s_i in range(1, slide.Shapes.Count + 1):
                        sh = slide.Shapes(s_i)
                        try:
                            if sh.HasTable:
                                rows = []
                                for r in range(1, sh.Table.Rows.Count + 1):
                                    row = []
                                    for c in range(1, sh.Table.Columns.Count + 1):
                                        row.append(str(sh.Table.Cell(r, c).Shape.TextFrame.TextRange.Text))
                                    rows.append(row)
                                md = _md_table(rows)
                                if md:
                                    lines.append(md)
                                continue
                        except Exception:
                            pass
                        try:
                            if sh.HasTextFrame and sh.TextFrame.HasText:
                                t = str(sh.TextFrame.TextRange.Text).strip()
                                if t:
                                    lines.append(t)
                        except Exception:
                            pass
                        try:
                            if sh.Type == 6 and sh.GroupItems.Count > 0:  # msoGroup
                                for g in range(1, sh.GroupItems.Count + 1):
                                    gi = sh.GroupItems(g)
                                    if gi.HasTextFrame and gi.TextFrame.HasText:
                                        t = str(gi.TextFrame.TextRange.Text).strip()
                                        if t:
                                            lines.append(t)
                        except Exception:
                            pass
                    blocks.append("【第 {} 页】\n{}".format(i, "\n".join(lines) or "（这一页没有文字）"))
                pres.Close()
                head = "共 {} 页".format(total)
                if len(idxs) != total:
                    head += "，本次读了第 {} 页".format(_join_pages(idxs))
                return head + "\n\n" + _clip("\n\n".join(blocks), max_chars - len(head) - 2)
            except Exception as e:
                last = e
            finally:
                if app is not None:
                    try:
                        app.Quit()
                    except Exception:
                        pass
    finally:
        pythoncom.CoUninitialize()
    raise RuntimeError("PowerPoint/WPS 都打不开这个文件：{}".format(last))


# ======================================================================
# 三个工具
# ======================================================================

@server.tool()
async def read_doc(path: str, max_chars: int = DEFAULT_MAX_CHARS, page_range: str = "") -> str:
    """读取 Word / 文本 / PDF 类文档的文字内容。

    适用于：.docx .docm .doc .rtf .wps .odt .pdf .txt .md .json .log .html。
    返回：文档正文（标题用 # 标层级，表格用 markdown 形式），只读文字不读图片。

    Args:
        path: 文件路径，绝对路径或相对项目根目录的路径
        max_chars: 最多返回多少个字符，默认 8000
        page_range: 只对 PDF 有效，比如 "1-5" 只读前 5 页；留空读全部
    """
    try:
        real = _resolve(path, "read_doc")
        ext = os.path.splitext(real)[1].lower()
        ext, note = _effective_ext(real, ext, "read_doc")
        if ext in (".docx", ".docm"):
            text = _docx_text(real)
        elif ext == ".odt":
            text = _odt_text(real)
        elif ext == ".pdf":
            text, pdf_note = _pdf_text(real, page_range)
            note = _join_note(note, pdf_note)
        elif ext in (".html", ".htm"):
            text = _html_text(real)
        elif ext in (".txt", ".md", ".markdown", ".json", ".log"):
            text = _read_text_file(real)
        else:  # .doc .rtf .wps
            text = _com_word_text(real)
            note = _join_note(note, "（旧格式，已调用 Word/WPS 打开）")

        if not (text or "").strip():
            return "文件读到了，但里面没有文字：{}".format(real)
        head = "文件：{}\n格式：{}\n\n".format(os.path.basename(real), ext)
        return _clip(head + (note + "\n" if note else "") + text, max_chars + len(head) + 40)
    except Exception as e:
        _log("read_doc 出错：%r" % (e,))
        return "读取失败：{}".format(e)


@server.tool()
async def read_sheet(path: str, sheet: str = "", max_rows: int = 200,
                     max_chars: int = DEFAULT_MAX_CHARS, show_formula: bool = False) -> str:
    """读取 Excel / 表格类文件的内容。

    适用于：.xlsx .xlsm .xls .ods .et .csv .tsv。
    会看文件头自动纠正后缀：比如后缀是 .csv 但内容其实是 xlsx，也能正常读。
    每个工作表输出成 "行号: 值 | 值 | 值" 的纯文本，带表名和行列数。

    Args:
        path: 文件路径
        sheet: 要读哪个工作表，可以写名字或序号（如 "1"、"销售"），留空读全部
        max_rows: 每张表最多读多少行，默认 200
        max_chars: 最多返回多少个字符，默认 8000
        show_formula: True 时显示公式本身而不是计算结果（仅 xlsx/xlsm 有效）
    """
    try:
        real = _resolve(path, "read_sheet")
        ext = os.path.splitext(real)[1].lower()
        ext, note = _effective_ext(real, ext, "read_sheet")
        max_rows = max(1, int(max_rows))
        if ext in (".xlsx", ".xlsm"):
            text = _xlsx_text(real, sheet, max_rows, bool(show_formula))
        elif ext == ".xls":
            text = _xls_text(real, sheet, max_rows)
        elif ext == ".ods":
            text = _ods_text(real, sheet, max_rows)
        elif ext in (".csv", ".tsv"):
            text = _csv_text(real, max_rows)
        else:  # .et
            text = _excel_com_text(real, max_rows)
            note = _join_note(note, "（WPS 表格格式，已调用 Excel/WPS 打开）")

        if not (text or "").strip():
            return "文件读到了，但里面没有数据：{}".format(real)
        head = "文件：{}\n格式：{}\n".format(os.path.basename(real), ext)
        return _clip(head + (note + "\n" if note else "") + "\n" + text, max_chars + len(head) + 40)
    except Exception as e:
        _log("read_sheet 出错：%r" % (e,))
        return "读取失败：{}".format(e)


@server.tool()
async def read_slide(path: str, slides: str = "", max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """读取 PPT / 演示文稿的文字内容。

    适用于：.pptx .ppsx .ppt .dps .odp。
    逐页输出：标题、文本框、表格、图表数据、演讲者备注。

    Args:
        path: 文件路径
        slides: 只读哪几页，比如 "1-3" 或 "2"，留空读全部
        max_chars: 最多返回多少个字符，默认 8000
    """
    try:
        real = _resolve(path, "read_slide")
        ext = os.path.splitext(real)[1].lower()
        ext, note = _effective_ext(real, ext, "read_slide")
        if ext in (".pptx", ".ppsx"):
            text = _pptx_text(real, slides, int(max_chars))
        elif ext == ".odp":
            text = _odp_text(real, slides, int(max_chars))
        else:  # .ppt .dps
            text = _ppt_com_text(real, slides, int(max_chars))
            note = _join_note(note, "（旧格式，已调用 PowerPoint/WPS 打开）")

        if not (text or "").strip():
            return "文件读到了，但里面没有文字：{}".format(real)
        head = "文件：{}\n格式：{}\n".format(os.path.basename(real), ext)
        return _clip(head + (note + "\n" if note else "") + "\n" + text, int(max_chars) + len(head) + 40)
    except Exception as e:
        _log("read_slide 出错：%r" % (e,))
        return "读取失败：{}".format(e)


# ======================================================================
# 生成（写）Office 文件
# -------------------------------------------------------------
# 三种工具，和读取三个工具一一对应：
#   write_doc   —— .docx / .pdf / .doc / .rtf / .txt / .md / .html
#   write_sheet —— .xlsx / .csv / .tsv / .xls
#   write_slide —— .pptx / .ppt
#
# 实现方式：
#   * 现代格式用纯 Python 库直接生成，不依赖 Office；
#   * 老格式（.doc/.rtf/.pdf/.xls/.ppt）先按现代格式生成到临时文件，
#     再调 Word/Excel/PowerPoint（或 WPS）另存为目标格式，最后删掉临时文件。
#     没装 Office/WPS 时这一步会明确报错，不会留下半成品。
# ======================================================================


def _size_text(path: str) -> str:
    """把文件大小转成人能读的字符串。"""
    try:
        n = os.path.getsize(path)
    except OSError:
        return "未知"
    if n < 1024:
        return "{} B".format(n)
    if n < 1024 * 1024:
        return "{:.1f} KB".format(n / 1024.0)
    return "{:.1f} MB".format(n / 1024.0 / 1024.0)


def _prepare_out(path: str, default_ext: str) -> str:
    """处理输出路径：补后缀、转绝对路径、自动建父目录。

    和读取工具不同，这里文件通常还不存在，所以不能校验"必须存在"。
    """
    raw = str(path or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("没有提供保存路径")

    p = os.path.expanduser(raw)
    if not os.path.isabs(p):
        # 相对路径统一按项目根目录解析，避免 AI 写文件时落到不可预期的地方
        p = os.path.join(ROOT, p)
    p = os.path.abspath(p)

    # 没写后缀就按默认补一个（写文档默认 .docx）
    if not os.path.splitext(p)[1]:
        p += default_ext

    if os.path.isdir(p):
        raise ValueError("这是个文件夹，不是文件路径：{}".format(p))

    parent = os.path.dirname(p)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
        _log("已创建目录：%s" % parent)

    return p


def _is_sep_row(s: str) -> bool:
    """判断 markdown 表格的分隔行，比如 |---|---| 。"""
    return ("-" in s) and (re.fullmatch(r"[\s|:\-]+", s) is not None)


def _split_table_row(s: str):
    """把 | a | b | 拆成 ['a', 'b']。"""
    s = s.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _parse_blocks(content: str):
    """把 markdown 风格文本切成块，给 docx / html 渲染用。

    支持的写法（模型只要按平时写 markdown 就行）：
      # / ## / ### ...   标题
      - 或 * 开头        无序列表
      1. 2. 开头         有序列表
      | a | b |          表格（第二行是 |---| 分隔行）
      > 开头             引用
      其它               普通段落（连续行合成一段）
    """
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    blocks = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()

        if not s:
            i += 1
            continue

        # ---- 表格：连续的 | 开头行 ----
        if s.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                row = lines[i].strip()
                if not _is_sep_row(row):
                    rows.append(_split_table_row(row))
                i += 1
            if rows:
                blocks.append(("table", rows))
            continue

        # ---- 标题 ----
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            blocks.append(("heading", (len(m.group(1)), m.group(2).strip())))
            i += 1
            continue

        # ---- 无序列表 ----
        m = re.match(r"^[-*+]\s+(.*)$", s)
        if m:
            items = []
            while i < len(lines):
                mm = re.match(r"^\s*[-*+]\s+(.*)$", lines[i])
                if not mm:
                    break
                items.append(mm.group(1).strip())
                i += 1
            blocks.append(("bullets", items))
            continue

        # ---- 有序列表 ----
        m = re.match(r"^\d+[.、)]\s+(.*)$", s)
        if m:
            items = []
            while i < len(lines):
                mm = re.match(r"^\s*\d+[.、)]\s+(.*)$", lines[i])
                if not mm:
                    break
                items.append(mm.group(1).strip())
                i += 1
            blocks.append(("numbers", items))
            continue

        # ---- 引用 ----
        if s.startswith(">"):
            blocks.append(("quote", s.lstrip(">").strip()))
            i += 1
            continue

        # ---- 普通段落：把连续的非特殊行合成一段 ----
        para = [s]
        i += 1
        while i < len(lines):
            nxt = lines[i].strip()
            if not nxt:
                break
            if (re.match(r"^#{1,6}\s+", nxt) or nxt.startswith("|")
                    or re.match(r"^[-*+]\s+", nxt)
                    or re.match(r"^\d+[.、)]\s+", nxt)
                    or nxt.startswith(">")):
                break
            para.append(nxt)
            i += 1
        blocks.append(("p", " ".join(para)))

    return blocks


def _write_docx(path: str, content: str, title: str = ""):
    """生成 .docx（纯 Python，不依赖 Office）。"""
    import docx
    from docx.shared import Pt

    doc = docx.Document()
    if title:
        doc.add_heading(title, level=0)      # level=0 是"标题"样式，比 H1 更大

    for kind, val in _parse_blocks(content):
        if kind == "heading":
            level, text = val
            doc.add_heading(text, level=min(level, 9))
        elif kind == "bullets":
            for item in val:
                doc.add_paragraph(item, style="List Bullet")
        elif kind == "numbers":
            for item in val:
                doc.add_paragraph(item, style="List Number")
        elif kind == "quote":
            p = doc.add_paragraph(val)
            p.paragraph_format.left_indent = Pt(18)
            for run in p.runs:
                run.italic = True
        elif kind == "table":
            rows = val
            cols = max(len(r) for r in rows)
            table = doc.add_table(rows=len(rows), cols=cols)
            table.style = "Table Grid"        # 带边框的网格样式
            for ri, row in enumerate(rows):
                for ci in range(cols):
                    cell = table.cell(ri, ci)
                    cell.text = row[ci] if ci < len(row) else ""
                    if ri == 0:               # 首行加粗当表头
                        for para in cell.paragraphs:
                            for run in para.runs:
                                run.bold = True
        else:
            doc.add_paragraph(val)

    doc.save(path)


def _write_html(path: str, content: str, title: str = ""):
    """生成 .html：把 markdown 风格文本转成简单的静态网页。"""
    import html as _html

    esc = _html.escape
    parts = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
    ]
    if title:
        parts.append("<title>{}</title>".format(esc(title)))
    parts.append(
        "<style>"
        "body{font-family:system-ui,'Microsoft YaHei',sans-serif;line-height:1.75;"
        "max-width:860px;margin:40px auto;padding:0 20px;color:#222}"
        "table{border-collapse:collapse;margin:12px 0}"
        "td,th{border:1px solid #ccc;padding:5px 10px}"
        "th{background:#f2f2f2}"
        "blockquote{border-left:4px solid #ddd;margin:12px 0;padding:4px 14px;color:#666}"
        "</style>"
    )
    parts += ["</head>", "<body>"]
    if title:
        parts.append("<h1>{}</h1>".format(esc(title)))

    for kind, val in _parse_blocks(content):
        if kind == "heading":
            level, text = val
            parts.append("<h{0}>{1}</h{0}>".format(level, esc(text)))
        elif kind == "bullets":
            parts.append("<ul>" + "".join("<li>{}</li>".format(esc(x)) for x in val) + "</ul>")
        elif kind == "numbers":
            parts.append("<ol>" + "".join("<li>{}</li>".format(esc(x)) for x in val) + "</ol>")
        elif kind == "quote":
            parts.append("<blockquote>{}</blockquote>".format(esc(val)))
        elif kind == "table":
            rows = val
            buf = ["<table>"]
            for ri, row in enumerate(rows):
                tag = "th" if ri == 0 else "td"
                buf.append("<tr>" + "".join(
                    "<{0}>{1}</{0}>".format(tag, esc(c)) for c in row) + "</tr>")
            buf.append("</table>")
            parts.append("".join(buf))
        else:
            parts.append("<p>{}</p>".format(esc(val)))

    parts += ["</body>", "</html>"]
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(parts))


def _write_xlsx(path: str, rows, sheet_name: str = "Sheet1"):
    """生成 .xlsx：二维数组直接铺成表格，首行加粗、冻结、列宽自适应。"""
    import openpyxl
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    # Excel 表名限制：最长 31 字符，不能含 : \ / ? * [ ]
    name = re.sub(r"[:\\/?*\[\]]", "_", str(sheet_name or "Sheet1").strip()) or "Sheet1"
    ws.title = name[:31]

    max_cols = 1
    for r, row in enumerate(rows, 1):
        cols = len(row) if isinstance(row, (list, tuple)) else 1
        if not isinstance(row, (list, tuple)):
            row = [row]
        max_cols = max(max_cols, cols)
        for c, v in enumerate(row, 1):
            ws.cell(row=r, column=c, value=v)

    # 首行当表头：加粗 + 冻结首行，滚动时表头不跑
    if rows:
        for c in range(1, max_cols + 1):
            ws.cell(row=1, column=c).font = Font(bold=True)
        ws.freeze_panes = "A2"

    # 列宽自适应：中文按 2 个字符宽度估算，最宽 60 字符
    for c in range(1, max_cols + 1):
        width = 8
        for r in range(1, min(ws.max_row, 200) + 1):
            v = ws.cell(row=r, column=c).value
            if v is None:
                continue
            text = str(v)
            w = sum(2 if ord(ch) > 127 else 1 for ch in text)
            width = max(width, min(w + 2, 60))
        ws.column_dimensions[get_column_letter(c)].width = width

    wb.save(path)


def _write_csv(path: str, rows):
    """生成 .csv / .tsv。

    用 utf-8-sig（带 BOM）：不加 BOM 的话，Excel 双击打开中文会乱码。
    """
    delim = "\t" if path.lower().endswith(".tsv") else ","
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = _csvmod.writer(f, delimiter=delim)
        for row in rows:
            writer.writerow(list(row) if isinstance(row, (list, tuple)) else [row])


def _write_pptx(path: str, slides, title: str = ""):
    """生成 .pptx：每页由 标题 + 若干条要点 组成，支持备注和缩进层级。"""
    from pptx import Presentation

    prs = Presentation()
    layouts = prs.slide_layouts

    # 有总标题就先来一张封面页
    if title:
        cover = prs.slides.add_slide(layouts[0])          # 0 = 标题幻灯片
        if cover.shapes.title is not None:
            cover.shapes.title.text = title

    for idx, item in enumerate(slides, 1):
        # 允许两种写法：纯字符串（只有一行标题），或 {"title":..., "bullets":[...]}
        if isinstance(item, dict):
            s_title = str(item.get("title", "") or "").strip()
            bullets = item.get("bullets") or item.get("lines") or []
            notes = str(item.get("notes", "") or "")
        else:
            s_title = str(item or "").strip()
            bullets = []
            notes = ""

        slide = prs.slides.add_slide(layouts[1])          # 1 = 标题和内容
        if slide.shapes.title is not None:
            slide.shapes.title.text = s_title or "第 {} 页".format(idx)

        if bullets:
            # 正文占位符就是带项目符号的文本框
            body = None
            for ph in slide.placeholders:
                if ph.placeholder_format.idx == 1:
                    body = ph
                    break
            if body is not None:
                tf = body.text_frame
                tf.clear()
                for i, b in enumerate(bullets):
                    # 支持 {"text": "...", "level": 1} 来缩进一级
                    if isinstance(b, dict):
                        text = str(b.get("text", "") or "")
                        level = int(b.get("level", 0) or 0)
                    else:
                        text = str(b)
                        level = 0
                    para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
                    para.text = text
                    para.level = max(0, min(level, 4))

        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    prs.save(path)


def _load_json_list(raw, what: str):
    """解析模型传来的 JSON 数组。

    模型偶尔会把 JSON 写成 Python 字面量（单引号），所以 json 失败后
    再用 ast.literal_eval 兜一次，能显著减少"参数格式错误"。
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("{}不能为空".format(what))

    try:
        data = json.loads(text)
    except Exception:
        try:
            import ast
            data = ast.literal_eval(text)
        except Exception:
            raise ValueError("{}不是合法的 JSON：{}".format(what, text[:120]))

    if not isinstance(data, list):
        raise ValueError("{}必须是数组（最外层用 [] 包起来）".format(what))
    return data


def _com_save_as(src: str, dst: str, kind: str):
    """用 Office / WPS 把已生成的现代格式另存为老格式或 PDF。

    kind: word / excel / ppt
    注意：这是"借用本机 Office"，没装 Office/WPS 就会失败，
    失败时抛 RuntimeError，由调用方转成给用户看的提示。
    """
    import pythoncom
    import win32com.client as w

    src_abs = os.path.abspath(src)
    dst_abs = os.path.abspath(dst)
    ext = os.path.splitext(dst_abs)[1].lower()

    pythoncom.CoInitialize()
    last = None
    try:
        if kind == "word":
            # Word 的 FileFormat 常量：0=doc，6=rtf，17=pdf
            fmt = {".doc": 0, ".rtf": 6, ".pdf": 17}.get(ext, 0)
            for prog in ("Word.Application", "KWPS.Application"):
                app = None
                try:
                    app = w.DispatchEx(prog)
                    try:
                        app.Visible = False
                    except Exception:
                        pass
                    try:
                        app.DisplayAlerts = 0
                    except Exception:
                        pass
                    doc = app.Documents.Open(
                        src_abs, ReadOnly=True, ConfirmConversions=False,
                        AddToRecentFiles=False,
                    )
                    doc.SaveAs2(dst_abs, FileFormat=fmt)
                    doc.Close(False)
                    return
                except Exception as e:
                    last = e
                finally:
                    if app is not None:
                        try:
                            app.Quit()
                        except Exception:
                            pass

        elif kind == "excel":
            # xlExcel8 = 56（.xls）
            for prog in ("Excel.Application", "KET.Application"):
                app = None
                try:
                    app = w.DispatchEx(prog)
                    try:
                        app.Visible = False
                    except Exception:
                        pass
                    try:
                        app.DisplayAlerts = False
                    except Exception:
                        pass
                    wb = app.Workbooks.Open(src_abs, ReadOnly=True, UpdateLinks=0)
                    wb.SaveAs(dst_abs, FileFormat=56)
                    wb.Close(False)
                    return
                except Exception as e:
                    last = e
                finally:
                    if app is not None:
                        try:
                            app.Quit()
                        except Exception:
                            pass

        else:  # ppt
            for prog in ("PowerPoint.Application", "KWPP.Application"):
                app = None
                try:
                    app = w.DispatchEx(prog)
                    pres = None
                    # 有的环境不允许无窗口打开，两种都试一次
                    for with_window in (False, True):
                        try:
                            pres = app.Presentations.Open(src_abs, True, False, with_window)
                            break
                        except Exception as e:
                            last = e
                    if pres is None:
                        raise RuntimeError("打开临时 pptx 失败：{}".format(last))
                    pres.SaveAs(dst_abs, 1)      # 1 = ppSaveAsPresentation(.ppt)
                    pres.Close()
                    return
                except Exception as e:
                    last = e
                finally:
                    if app is not None:
                        try:
                            app.Quit()
                        except Exception:
                            pass
    finally:
        pythoncom.CoUninitialize()

    raise RuntimeError(
        "本机没有可用的 Office/WPS，无法另存为 {} 格式（{}）。\n"
        "可以直接生成现代格式：.docx / .xlsx / .pptx。".format(ext, last)
    )


@server.tool()
async def write_doc(path: str, content: str, title: str = "") -> str:
    """生成 Word 文档 / 文本 / PDF 文件。

    支持格式（按 path 的后缀决定，不写后缀默认 .docx）：
      .docx  .docm  —— Word 文档（推荐，纯 Python 生成，不需要装 Office）
      .pdf  .doc  .rtf —— 先用 Word 排版再另存，需要本机装有 Office 或 WPS
      .txt  .md  .log —— 纯文本
      .html  .htm  —— 静态网页

    content 用 markdown 写就行，会自动转成对应排版：
      "# 标题" / "## 小标题"    → 标题层级
      "- 条目"                  → 项目符号列表
      "1. 条目"                 → 编号列表
      "| 姓名 | 分数 |" 加 "|---|---|" → 表格
      "> 一句话"                → 引用
      其它行                    → 普通段落

    例：office__write_doc("报告.docx", "# 一、背景\\n- 第一点\\n- 第二点", title="季度总结")

    Args:
        path: 保存路径，绝对路径或相对项目根目录；不写后缀默认 .docx
        content: 正文内容，markdown 风格
        title: 文档大标题（可选，会放在最前面）
    """
    try:
        out = _prepare_out(path, ".docx")
        ext = os.path.splitext(out)[1].lower()

        if ext in (".docx", ".docm"):
            _write_docx(out, content, title)
        elif ext in (".txt", ".md", ".markdown", ".log"):
            with open(out, "w", encoding="utf-8", newline="") as f:
                f.write((title + "\n\n" if title else "") + (content or ""))
        elif ext in (".html", ".htm"):
            _write_html(out, content, title)
        elif ext in (".pdf", ".doc", ".rtf", ".wps"):
            # 先写临时 .docx，再让 Word/WPS 另存；无论成败都删临时文件
            tmp = out + ".tmp.docx"
            try:
                _write_docx(tmp, content, title)
                _com_save_as(tmp, out, "word")
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        else:
            return ("不支持生成 {} 格式。文档类可用：.docx / .pdf / .doc / .rtf"
                    " / .txt / .md / .html".format(ext or "（无后缀）"))

        return "已生成文档：{}\n格式：{}\n大小：{}".format(out, ext, _size_text(out))
    except Exception as e:
        _log("write_doc 出错：%r" % (e,))
        return "生成失败：{}".format(e)


@server.tool()
async def write_sheet(path: str, rows_json: str, sheet_name: str = "Sheet1") -> str:
    """生成 Excel 表格 / CSV 文件。

    支持格式（按 path 的后缀决定，不写后缀默认 .xlsx）：
      .xlsx  .xlsm —— Excel 工作簿（推荐，纯 Python 生成）
      .csv  .tsv   —— 纯文本表格（带 BOM，Excel 双击打开中文不乱码）
      .xls         —— 老格式，需要本机装有 Office 或 WPS

    rows_json 是二维数组的 JSON 字符串，第一行建议放表头：
      [["姓名","分数","备注"],["张三",90,""],["李四",85,"补考通过"]]

    数字请直接写数字（90 而不是 "90"），这样 Excel 里能参与计算。

    Args:
        path: 保存路径，不写后缀默认 .xlsx
        rows_json: 二维数组的 JSON 字符串，例如 [["姓名","分数"],["张三",90]]
        sheet_name: 工作表名字，默认 Sheet1
    """
    try:
        out = _prepare_out(path, ".xlsx")
        ext = os.path.splitext(out)[1].lower()
        rows = _load_json_list(rows_json, "rows_json")
        rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in rows]

        if ext in (".xlsx", ".xlsm"):
            _write_xlsx(out, rows, sheet_name)
        elif ext in (".csv", ".tsv"):
            _write_csv(out, rows)
        elif ext in (".xls", ".et"):
            tmp = out + ".tmp.xlsx"
            try:
                _write_xlsx(tmp, rows, sheet_name)
                _com_save_as(tmp, out, "excel")
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        else:
            return "不支持生成 {} 格式。表格类可用：.xlsx / .csv / .tsv / .xls".format(ext or "（无后缀）")

        return "已生成表格：{}\n格式：{}\n数据：{} 行\n大小：{}".format(
            out, ext, len(rows), _size_text(out))
    except Exception as e:
        _log("write_sheet 出错：%r" % (e,))
        return "生成失败：{}".format(e)


@server.tool()
async def write_slide(path: str, slides_json: str, title: str = "") -> str:
    """生成 PPT 演示文稿。

    支持格式（按 path 的后缀决定，不写后缀默认 .pptx）：
      .pptx —— 纯 Python 生成，不需要装 Office（推荐）
      .ppt  —— 老格式，需要本机装有 Office 或 WPS

    slides_json 是幻灯片数组的 JSON 字符串，每页一个对象：
      [
        {"title": "第一页标题", "bullets": ["要点一", "要点二"]},
        {"title": "第二页标题", "bullets": ["要点一", "  - 也可以写成dict带层级"], "notes": "演讲者备注"}
      ]

    每页元素也可以直接写字符串（只有一行标题、没有要点）。

    Args:
        path: 保存路径，不写后缀默认 .pptx
        slides_json: 幻灯片数组的 JSON 字符串
        title: 封面大标题（可选，填了会多一张封面页）
    """
    try:
        out = _prepare_out(path, ".pptx")
        ext = os.path.splitext(out)[1].lower()
        slides = _load_json_list(slides_json, "slides_json")

        if ext in (".pptx", ".ppsx"):
            _write_pptx(out, slides, title)
        elif ext in (".ppt", ".dps"):
            tmp = out + ".tmp.pptx"
            try:
                _write_pptx(tmp, slides, title)
                _com_save_as(tmp, out, "ppt")
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        else:
            return "不支持生成 {} 格式。演示文稿可用：.pptx / .ppt".format(ext or "（无后缀）")

        pages = len(slides) + (1 if title else 0)
        return "已生成演示文稿：{}\n格式：{}\n页数：{}\n大小：{}".format(
            out, ext, pages, _size_text(out))
    except Exception as e:
        _log("write_slide 出错：%r" % (e,))
        return "生成失败：{}".format(e)


if __name__ == "__main__":
    server.run()
