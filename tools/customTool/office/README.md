# office —— 文档读写工具

服务名 `office`，注册在 `mcp_servers.json`。六个工具，读三个、写三个，都按文件类型分组：

| 工具 | 管什么 | 支持的扩展名 |
|---|---|---|
| `office__read_doc` | 读 文档 / 文本 / PDF | .docx .docm .doc .rtf .wps .odt .pdf .txt .md .json .log .html .htm |
| `office__read_sheet` | 读 表格 | .xlsx .xlsm .xls .ods .et .csv .tsv |
| `office__read_slide` | 读 演示文稿 | .pptx .ppsx .ppt .dps .odp |
| `office__write_doc` | 生成 文档 / 文本 / PDF | .docx .docm .pdf .doc .rtf .wps .txt .md .log .html .htm |
| `office__write_sheet` | 生成 表格 | .xlsx .xlsm .csv .tsv .xls .et |
| `office__write_slide` | 生成 演示文稿 | .pptx .ppsx .ppt .dps |

## 读工具参数

- `read_doc(path, max_chars=8000, page_range="")` —— `page_range` 只对 PDF 生效，如 `1-5`
- `read_sheet(path, sheet="", max_rows=200, max_chars=8000, show_formula=False)` —— `sheet` 可写名字或序号，留空读全部
- `read_slide(path, slides="", max_chars=8000)` —— `slides` 如 `1-3`，留空读全部

`path` 支持绝对路径或相对项目根目录的路径；给错扩展名会明确提示该用哪个工具。

## 写工具参数

- `write_doc(path, content, title="")` —— `content` 用 markdown 风格：`# 标题`、`- 列表`、`1. 编号`、`| 表格 |`、`> 引用`，会自动转成 Word 的真实样式
- `write_sheet(path, rows_json, sheet_name="Sheet1")` —— `rows_json` 是二维数组的 JSON 字符串，如 `[["姓名","分数"],["张三",90]]`；数字直接写数字，Excel 里能参与计算
- `write_slide(path, slides_json, title="")` —— `slides_json` 是对象数组的 JSON 字符串，每页 `{"title":..., "bullets":[...], "notes":...}`；`bullets` 里可写 `{"text":"...","level":1}` 做缩进

不发后缀时按默认补：文档 `.docx`、表格 `.xlsx`、演示 `.pptx`。父目录不存在会自动创建。

生成后返回绝对路径、格式和文件大小，模型可以直接把路径告诉用户。

## 写工具的实现方式

- 现代格式（.docx / .xlsx / .pptx / .csv / .tsv / .txt / .md / .html）**纯 Python 生成，不依赖 Office**
- 老格式（.doc / .rtf / .pdf / .xls / .ppt）先写临时现代格式，再调 Word/Excel/PowerPoint（或 WPS）另存，成功后删除临时文件
- 没装 Office/WPS 时，老格式会返回明确提示，让模型改用 .docx/.xlsx/.pptx，不会留下半成品文件
- `.csv` 用 `utf-8-sig` 写入，Excel 双击打开中文不乱码
- `.xlsx` 首行自动加粗、冻结首行、列宽按内容自适应


## 后缀自动纠正（文件头嗅探）

后缀经常骗人，所以三个工具在开读前都会先看文件头（`_sniff_ext`），不一致就按真实格式读，并在结果开头给一行提示：

- `PK\x03\x04` → 看 zip 里的目录/`mimetype`，分出 .docx / .xlsx / .pptx / .odt / .ods / .odp
- `\xD0\xCF\x11\xE0`（OLE 复合文档）→ 看流名分出 .doc / .xls / .ppt
- `%PDF` → .pdf；`{\rtf` → .rtf
- 认不出文件头但内容像纯文本（无 NUL、能按 utf-8/gb18030 解开）→ 按 .txt / .csv 读

例：后缀 `.csv` 实际是 xlsx → 自动按 xlsx 读；后缀 `.doc` 实际是 pptx → 提示改用 `office__read_slide`；
后缀 `.xlsx` 实际是纯文本 → 按 CSV 读。为绕开库自带的按后缀拒绝，xlsx/docx/pptx 都用文件对象打开。

## 实现方式

- 新格式走纯 Python 库：`python-docx` / `openpyxl` / `python-pptx` / `xlrd` / `odfpy` / `pypdf` / `csv`
- 老格式（.doc .rtf .wps .et .ppt .dps）走 COM：Word/Excel/PowerPoint，失败自动回退 WPS 对应组件（KWPS/KET/KWPP）
- PDF 结构不规范时（比如样例里没有 xref 表），pypdf 会抛错，脚本会兜底直接从 content stream 里抠 `Tj`/`TJ` 字符串
- 文本文件编码自动识别：UTF-16 BOM → UTF-8 BOM → UTF-8 → GB18030 → Big5

## 注意

- 输出是纯文本：docx 标题带 `#`，表格转 markdown 表格，xlsx 输出 `行号: 值 | 值`，ppt 按页输出并附备注
- 扫描版 PDF / 图片里的字读不出来（本工具不做 OCR）
- 一次调用会起一个子进程，COM 路径第一次开 Word/Excel 会慢一两秒
- 输出超长会截断，结尾有提示，可调大 `max_chars` 或分段读
- 嗅探只看头几个字节，加密文档 / 结构损坏的文件仍可能读失败，报错会原样返回
