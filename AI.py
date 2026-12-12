import openai
import os
import sys
import json
import re
import ctypes
import locale
import subprocess
import asyncio

# kern_sandbox 是 Linux 沙箱，Windows 上 import 阶段就会崩溃（源码用了 signal.SIGBUS）
# 所以做保护：能导入就用沙箱，导不进来就降级为普通 subprocess（由黑名单 + 人工确认兜底）
try:
    import kern_sandbox as kern
except Exception:
    kern = None


# =============================================================
# 配置文件路径
# -------------------------------------------------------------
# STATE_FILE      : 本地工具的开关状态（哪个工具启用/禁用）
# MCP_CONFIG_FILE : 外部 MCP Server 的启动配置（命令、参数、开关）
# 两个文件都用绝对路径，避免工作目录变化导致找不到
# =============================================================
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools_state.json")
MCP_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_servers.json")


def _safe_print(text):
    """安全打印：Windows 控制台 GBK 编码遇到 emoji 会抛异常，这里吞掉，保证主流程不中断"""
    try:
        print(text)
    except Exception:
        pass


# =============================================================
# 本地工具注册表
# -------------------------------------------------------------
# TOOL_MAP 的 value 有两种格式：
#   1. DeepSeek 内置后端工具：{"type": "xxx", "name": "xxx"}
#      —— 由 DeepSeek 服务端执行，本地不需要写函数
#   2. 自定义本地函数（标准 OpenAI function calling 格式）：
#      {"type": "function", "function": {name, description, parameters}}
#      —— 由本地 TOOL_HANDLERS 里的 Python 函数执行
# =============================================================
TOOL_MAP = {
    "联网搜索": {"type": "deepseek_web_search", "name": "deepseek_web_search"},
    "阅读链接": {"type": "deepseek_read_url", "name": "deepseek_read_url"},
    "CMD操作": {
        "type": "function",
        "function": {
            "name": "run_cmd",                     # 模型调用时使用的工具名
            "description": "执行本地命令并返回输出结果；命中危险命令时会先请用户确认，用户可能拒绝执行",   # 模型靠这段描述判断何时调用
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的命令，比如 dir 或 ping baidu.com"
                    }
                },
                "required": ["command"]            # 必填参数
            }
        }
    },
    "读取文件": {
        "type": "function",
        "function": {
            "name": "read_file",                   # 模型调用时使用的工具名
            "description": "读取本地文本文件的内容（txt、md、py、json、log 等）",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径，支持绝对路径，或以项目目录为基准的相对路径"
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "最多读取多少个字符，默认 4000，防止大文件撑爆上下文"
                    }
                },
                "required": ["path"]               # 只有 path 必填
            }
        }
    },
    "心情工具":{
        "type": "function",
        "function": {
            "name": "nood",                   # 模型调用时使用的工具名
            # 描述要写成"什么时候必须调用"，光说"可以设置心情"模型不会主动用。
            # 最后一句是关键：给出可判断的触发时机，模型才知道该动手。
            "description": (
                "设置你此刻的心情，会立刻显示在界面右上角的心情标签上。"
                "每次回复用户之前都要先调用一次，不要只在心情变化时才调。"
                "心情要与刚才的对话内容相符：被夸或被逗觉得高兴就用 right，"
                "日常闲聊、没什么波澜就用 bland，被骂、被欺负、遇到挫折或烦心事就用 negative。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mood": {
                        "type": "string",
                        "description": "用一两个词概括你当前的心情，比如：开心、平静、有点委屈、好奇、懒得动"
                    },
                    "type": {
                        # JSON Schema 没有 "list" 这个类型，数组必须写 "array"，
                        # 否则 DeepSeek 会直接拒绝整个请求（400 invalid_request_error）。
                        # 因为 set_mood 要求传列表，所以元素类型和枚举写在 items 里。
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["right", "bland", "negative"]
                        },
                        # 数组里【只能放一个值】。
                        # 实测模型看到"可多选"会传 ["right","bland"]，而 set_mood 只接受单元素，
                        # 于是每次调用都返回"参数错误"，心情标签自然一直是空的。
                        "description": "心情的倾向。数组里只能放一个值，多了会被拒绝。right=正面积极，bland=平淡中性，negative=负面消极。比如 [\"right\"]"
                    }
                },
                "required": ["mood", "type"]               # 只有 mood 和 type 必填
            }
        }
    },
    "笔记":[
        {
            "type": "function",
            "function": {
                "name": "write_note",                   # 模型调用时使用的工具名
                "description": "记录一段笔记，内容里的每个换行会被拆成独立的笔记分别保存",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "要记录的笔记内容，可以包含多行"
                        }
                    },
                    "required": ["content"]               # 只有 content 必填
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "write_a_note",                   # 模型调用时使用的工具名
                "description": "记录一条笔记，内容里的换行会被合并成空格，只占一行",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "要记录的这一条笔记内容"
                        }
                    },
                    "required": ["content"]               # 只有 content 必填
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "read_note",                   # 模型调用时使用的工具名
                "description": "读取全部笔记，返回带行号的列表",
                "parameters": {
                    "type": "object",
                    "properties": {},                     # 读笔记不需要任何参数
                    "required": []
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "remove_note",                   # 模型调用时使用的工具名
                "description": "按行号删除笔记，多个行号用英文逗号隔开。行号先用 read_note 查",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "row": {
                            "type": "string",
                            "description": "要删除的笔记行号,多行用英文逗号隔开，比如 1,3"
                        }
                    },
                    "required": ["row"]               # 只有 row 必填
                }
            }
        }
    ]
}


# =============================================================
# 工具在"工具管理"页上展示的说明
# -------------------------------------------------------------
# 纯展示用，和工具能不能跑没关系。
# 为什么单独放一份：TOOL_MAP 里给模型看的 description 偏技术，
# 有些内置工具（联网搜索/阅读链接）根本没有 description 字段，
# 页面上总得显示点人话。
# 以后在 TOOL_MAP 里加新工具，顺手在这里补一句说明就行（不补也能显示，
# 只是描述会空着）。
# =============================================================
TOOL_META = {
    "联网搜索": "DeepSeek 默认工具\nAI 可以自己上网搜索内容",
    "阅读链接": "DeepSeek 默认工具\nAI 可以读取指定网页的内容",
    "CMD操作": "AI 可以在本机执行 CMD 命令\n命中危险命令时会先弹窗让你确认",
    "读取文件": "AI 可以读取本地文本文件\n（txt / md / py / json / log 等）",
    "心情工具": "AI 可以设置当前心情，AI会尽可能地模拟当前设置的心情",
    "笔记": "AI 可以读写本地笔记\n每条笔记一行，存在 data/notes.md\n支持记录、读取、按行号删除",
}


# =============================================================
# 危险命令黑名单
# -------------------------------------------------------------
# 普通命令直接执行；命中下面任意一条规则时，弹出系统确认框，
# 用户点“是”才执行，点“否”直接把拒绝结果返回给模型。
# 注意：黑名单只能防“手滑”和常见注入手法，不是安全边界。
# =============================================================
DANGEROUS_RULES = [
    # (正则, 风险说明)，正则不区分大小写
    (r"\brm\s+-[a-z]*[rf]", "递归/强制删除"),
    (r"\b(del|erase)\b", "删除文件"),
    (r"\b(rmdir|rd)\b.*(/s|-r)", "递归删除目录"),
    (r"\bformat\b", "格式化磁盘"),
    (r"\b(diskpart|fdisk)\b", "磁盘分区操作"),
    (r"\b(shutdown|restart-computer|stop-computer)\b", "关机/重启"),
    (r"\breg\s+(delete|add)\b", "修改注册表"),
    (r"\bnet\s+(user|localgroup)\b", "修改用户/用户组"),
    (r"\b(taskkill|tskill)\b", "结束进程"),
    (r"\bsc\s+(delete|stop|config)\b", "修改系统服务"),
    (r"\b(bcdedit|bootrec)\b", "修改启动配置"),
    (r"\b(takeown|icacls|cacls)\b", "修改文件权限"),
    (r"\bcipher\s+/w\b", "擦除磁盘空闲空间"),
    (r"\b(powershell|pwsh)\b.*(-enc|-encodedcommand)\b", "加密脚本执行（常见攻击手法）"),
    #(r"\b(curl|wget|invoke-webrequest|invoke-restmethod|bitsadmin)\b", "网络下载/外传数据"),
    #(r"\b(downloadstring|downloadfile)\b", "网络下载"),
    #(r">\s*[^>]", "重定向覆盖文件"),
    (r"\b(attrib|mklink)\b", "修改文件属性/创建链接"),
]


def check_dangerous(command):
    """检查命令是否命中黑名单，返回命中的风险说明列表（没命中就是空列表）"""
    hits = []
    for pattern, reason in DANGEROUS_RULES:
        if re.search(pattern, command, re.IGNORECASE):
            hits.append(reason)
    return hits


def confirm_command(command, reasons):
    """弹窗请用户确认。返回 True=允许执行，False=拒绝。

    Windows 用原生 MessageBox（任何线程都能调用）；
    其他平台用 tkinter；都失败就默认拒绝（安全优先）。
    """
    title = "LBAG 安全确认"
    text = (
        f"AI 想要执行这条命令：\n\n{command}\n\n"
        f"命中的风险：{'、'.join(reasons)}\n\n"
        f"是否允许执行？"
    )

    # Windows：user32.MessageBoxW + 警告图标 + 默认按钮“否” + 置顶显示
    if sys.platform == "win32":
        try:
            MB_YESNO         = 0x00000004
            MB_ICONWARNING   = 0x00000030
            MB_DEFBUTTON2    = 0x00000100   # 默认选中“否”，防止误按回车
            MB_SETFOREGROUND = 0x00010000
            MB_SYSTEMMODAL   = 0x00001000   # 强制置顶
            flags = MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND | MB_SYSTEMMODAL
            # 返回 6 表示点了“是”，7 表示“否”
            return ctypes.windll.user32.MessageBoxW(0, text, title, flags) == 6
        except Exception:
            return False

    # 非 Windows：tkinter 弹窗
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        ok = messagebox.askyesno(title, text, parent=root, default="no")
        root.destroy()
        return bool(ok)
    except Exception:
        return False


# ---------- 自定义工具的实际执行函数 ----------

def _decode_output(raw):
    """把子进程输出的原始字节（bytes）解码成文本，专治 Windows 中文乱码。

    乱码的根源：cmd 内置命令（dir、ping、tasklist…）输出的是系统本地编码，
    中文 Windows 下是 GBK/cp936；而 git、python 这类程序通常直接输出 UTF-8。
    以前这里写死 encoding="utf-8"，碰到 GBK 输出就只能用 errors="replace"
    顶上去，中文全变成一堆"锟斤拷"式问号，就是这个原因。

    这里的策略是"哪个编码能严格解开就用哪个"：
      1. 纯英文输出 → ASCII 直接过（大多数命令是最快路径）
      2. 严格按 UTF-8 解（成功说明确实是 UTF-8 输出）
      3. 严格按系统本地编码解（cmd 命令的主力路径）
      4. 都解不干净（混合编码 / 二进制）→ 宽松解，保证不抛异常
    """
    if not raw:
        return ""

    try:
        return raw.decode("ascii")                  # 纯 ASCII，怎么解都一样
    except UnicodeDecodeError:
        pass

    local_enc = locale.getpreferredencoding(False)  # 中文 Windows → cp936/GBK

    # 严格模式：解不干净就换下一个，避免"解出一半乱码还当成功"
    for enc in ("utf-8", local_enc, "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue

    # 兜底：宽松解码，宁可个别字符是问号，也不能让工具直接报错
    try:
        return raw.decode(local_enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def run_cmd(command: str) -> str:
    """执行 Windows cmd 命令，返回输出文本。

    注意：
      - 返回值必须是字符串，因为结果要作为 role=tool 的消息内容塞回模型
      - 输出截断到 2000 字符，防止超长输出爆掉上下文
      - 编码交给 _decode_output 判断：cmd 是 GBK、git/python 是 UTF-8，不能写死一个
      - 命中危险命令黑名单时，先弹窗确认，用户拒绝就不执行
    """
    # 第一步：黑名单检查 —— 命中就弹窗让用户拍板
    reasons = check_dangerous(command)
    if reasons and not confirm_command(command, reasons):
        return "(用户拒绝执行：该命令命中危险规则（%s），已取消)" % "、".join(reasons)

    # 第二步：执行。kern 不可用（Windows）时退回普通 subprocess
    if kern is None:
        try:
            # 注意这里不传 text/encoding：先拿到原始 bytes，
            # 再交给 _decode_output 按内容判断到底是 GBK 还是 UTF-8
            p = subprocess.run(
                command, capture_output=True, shell=True, timeout=30
            )
            raw = (p.stdout or b"") + (p.stderr or b"")
            result = _decode_output(raw)
            return result[:2000] if result.strip() else "(命令执行完成，无输出)"
        except subprocess.TimeoutExpired:
            return "(超时)"
        except Exception as e:
            return f"(执行失败: {e})"

    r = kern.run_code(
        command,
        memory_mb=512,        # RAM硬上限，默认512
        cpus=None,            # CPU核心数（如1.5），None为不限制
        pids=256,             # 进程数上限，防止fork炸弹
        timeout_s=180,         # 必填，单次调用超时（秒）
        network=True,        # 安全开关，True为放宽隔离开启网络
    )
    if not r.success:
        try:
            if r.fault:
                if r.fault == "timeout":
                    return {"type": "error", "message": "超时（180秒）","info":r.code_stderr}
                elif r.fault == "oom":
                    return {"type": "error", "message": "内存超限（512MB）","info":r.code_stderr}
                elif r.fault == "killed":
                    return {"type": "error", "message": "进程被杀","info":r.code_stderr}
                elif r.fault == "escape_blocked":
                    return {"type": "error", "message": "不被允许的命令","info":r.code_stderr}
                elif r.fault == "exec_failed":
                    return {"type": "error", "message": "未知命令","info":r.code_stderr}
                elif r.fault == "startup_failed":
                    return {"type": "error", "message": "安全沙箱启动失败","info":r.code_stderr}
        except Exception as e:
            return {"type": "error", "message":"报错但发生内部错误","info":str(e)}
    else:
        return {"type": "success", "content": r.stdout,"duration_ms":r.duration_ms}
    





        


# ---------- 读取本地文件 ----------
def read_file(path: str, max_chars: int = 4000) -> str:
    """读取本地文本文件，返回文本内容。

    设计要点：
      - 相对路径以项目目录（AI.py 所在目录）为基准，避免找不到文件
      - 先按 UTF-8 读，失败再试 GBK（Windows 上很多老文件是 GBK）
      - 超过 max_chars 就截断，防止大文件撑爆模型上下文
      - 所有异常都转成字符串返回，不把异常抛给调用方
    """
    try:
        # 1. 相对路径转绝对路径（以 AI.py 所在目录为基准）
        if not os.path.isabs(path):
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
        path = os.path.abspath(path)

        # 2. 基本检查：不存在 / 是文件夹
        if not os.path.exists(path):
            return f"(文件不存在: {path})"
        if os.path.isdir(path):
            return f"(这是文件夹，不是文件: {path})"

        # 3. 逐编码尝试读取（UTF-8 → GBK）
        content = None
        for enc in ("utf-8", "gbk"):
            try:
                with open(path, "r", encoding=enc) as f:
                    content = f.read(max_chars + 1)   # 多读 1 个字符用来判断是否截断
                break
            except UnicodeDecodeError:
                continue
        if content is None:
            return "(读取失败：无法识别文件编码)"

        # 4. 超长截断并提示
        if len(content) > max_chars:
            content = content[:max_chars] + f"\n...(内容过长，已截断，只显示前 {max_chars} 个字符)"

        return content if content else "(文件是空的)"

    except Exception as e:
        return f"(读取失败: {e})"




_mood = ""
mood_type = []


def is_tool_enabled(name: str) -> bool:
    """查询某个本地工具当前是否打开（读 tools_state.json）。

    用途：工具执行前再确认一次开关。
    正常流程里关闭的工具根本不会出现在模型工具清单中，
    但历史消息里可能残留旧的工具调用，这里做第二道防线。
    """
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        return bool(state.get(name, False))
    except Exception:
        return False


def set_mood(mood: str, type: list) -> str:
    """设置当前心情。

    设计要点：
      - 必须是字符串，不能是数字
      - 必须是列表，不能是单个字符串
      - 工具关闭时直接拒绝，避免"开关关了 AI 还能改心情"
    """
    # 第二道防线：工具被关掉时不允许再修改心情
    if not is_tool_enabled("心情工具"):
        return "(心情工具当前已关闭，无法设置心情)"
    if not isinstance(mood, str) or not isinstance(type, list):
        return "(参数错误：mood 必须是字符串，type 必须是列表)"
    if not all(item in ["right", "bland", "negative"] for item in type):
        return "(参数错误：type 列表只能包含 right、 bland、 negative)"
    if len(type) > 1:
        return "(参数错误：type 列表最多只能包含一个元素)"
    global _mood, mood_type
    _mood = mood
    mood_type = type
    
    return f"(当前心情设置为：{_mood}，类型为：{mood_type})"


# =============================================================
# 笔记工具
# -------------------------------------------------------------
# 笔记统一存在 data/notes.md，每条笔记一行，格式 "- 内容"。
#
# 为什么坚持"一行一条"、而不是随便写整段 markdown：
#   remove_note 是按行号删的，一条笔记如果跨多行，行号就算不准，
#   删第 2 条可能把第 3 条的一半带走。
# =============================================================
NOTE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "notes.md")


def _read_note_lines() -> list:
    """读出所有笔记（已经去掉 "- " 前缀）。文件不存在就当空列表。"""
    if not os.path.exists(NOTE_FILE):
        return []
    try:
        with open(NOTE_FILE, "r", encoding="utf-8") as f:
            # 只认 "- " 开头的行，标题、空行都跳过
            return [line.rstrip("\n")[2:] for line in f if line.startswith("- ")]
    except Exception:
        return []


def _write_note_lines(lines: list) -> None:
    """把笔记整体写回文件。

    先写临时文件再 os.replace，避免写到一半崩溃把原文件弄坏。
    """
    os.makedirs(os.path.dirname(NOTE_FILE), exist_ok=True)
    tmp = NOTE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# 笔记\n\n")
        for line in lines:
            f.write("- " + line + "\n")
    os.replace(tmp, NOTE_FILE)


def write_note(content: str) -> str:
    """记录一段笔记：按换行拆成多条，每行存一条"""
    if not is_tool_enabled("笔记"):
        return "(笔记工具当前已关闭，无法记录)"
    text = (content or "").strip()
    if not text:
        return "(内容为空，没有记录)"

    # 空行丢弃，避免产生空笔记
    new_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    lines = _read_note_lines()
    lines.extend(new_lines)
    _write_note_lines(lines)
    return "已记录 %d 条笔记，当前共 %d 条。" % (len(new_lines), len(lines))


def write_a_note(content: str) -> str:
    """记录一条笔记：换行和多余空格都合并，保证只占一行"""
    if not is_tool_enabled("笔记"):
        return "(笔记工具当前已关闭，无法记录)"
    # split() 不带参数会按任意空白切分，再用空格拼回去，换行就没了
    text = " ".join((content or "").split())
    if not text:
        return "(内容为空，没有记录)"

    lines = _read_note_lines()
    lines.append(text)
    _write_note_lines(lines)
    return "已记录第 %d 条笔记：%s" % (len(lines), text)


def read_note() -> str:
    """读取全部笔记，带行号返回（行号就是 remove_note 要用的那个）"""
    if not is_tool_enabled("笔记"):
        return "(笔记工具当前已关闭，无法读取)"
    lines = _read_note_lines()
    if not lines:
        return "(还没有任何笔记)"
    return "\n".join("%d. %s" % (i + 1, line) for i, line in enumerate(lines))


def remove_note(row: str) -> str:
    """按行号删除笔记，支持 "1,3,5" 这种写法"""
    if not is_tool_enabled("笔记"):
        return "(笔记工具当前已关闭，无法删除)"
    lines = _read_note_lines()
    if not lines:
        return "(还没有任何笔记，没东西可删)"

    # 1. 解析行号。中文逗号也兼容，避免模型写成"，"
    wanted = []
    for part in str(row).replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            return "(行号格式错误：%s 不是数字，多个行号请用英文逗号隔开)" % part
        wanted.append(int(part))

    if not wanted:
        return "(没有给出有效行号)"

    # 2. 越界检查：只要有一个越界就整体不删，防止删错
    bad = [n for n in wanted if n < 1 or n > len(lines)]
    if bad:
        return "(行号超出范围：%s，当前共 %d 条笔记)" % ("、".join(map(str, bad)), len(lines))

    # 3. 从大到小删：先删后面的，前面元素的下标才不会被挤动
    removed = []
    for n in sorted(set(wanted), reverse=True):
        removed.append(lines.pop(n - 1))

    _write_note_lines(lines)
    return "已删除 %d 条笔记：\n%s\n当前剩余 %d 条。" % (
        len(removed),
        "\n".join("- " + r for r in reversed(removed)),   # 按原顺序展示
        len(lines),
    )


# ---------- 工具名 → 本地函数 的分发表 ----------
# 模型返回 tool_calls 时，靠 name 在这里查处理函数
TOOL_HANDLERS = {
    "run_cmd": run_cmd,
    "read_file": read_file,
    # 心情工具：AI 调用 nood 时真正执行 set_mood，
    # 没注册的话工具调用会返回"(未注册的工具: nood)"，
    # 心情永远设置不上，前端标签也就一直空着
    "nood": set_mood,
    # 笔记工具：一个开关管四个函数
    "write_note": write_note,
    "write_a_note": write_a_note,
    "read_note": read_note,
    "remove_note": remove_note,
}


# =============================================================
# MCP 适配层
# -------------------------------------------------------------
# MCP（Model Context Protocol）是一个"AI 工具协议"：
#   - 每个工具是一个独立文件夹/进程（MCP Server）
#   - 通过 stdio 上的 JSON-RPC 2.0 通信
#   - 两个核心方法：tools/list（拉工具清单）、tools/call（执行工具）
#
# 这里用官方 mcp SDK 实现客户端。每次调用都用 asyncio.run() 起一个
# 临时事件循环，跑完就销毁 —— 这样不会和 pywebview 的主循环打架。
# =============================================================

class MCPConfig:
    """读写 mcp_servers.json 的配置层。

    配置文件格式：
    {
        "servers": {
            "weather": {
                "command": "python",                    # 启动命令（建议写 python 绝对路径）
                "args": ["tools/weather/server.py"],    # 命令参数
                "enabled": true                         # 是否启用
            }
        }
    }
    """

    @staticmethod
    def load() -> dict:
        """读取配置，返回 servers 字典；文件不存在或损坏时返回空字典"""
        try:
            with open(MCP_CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f).get("servers", {})
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    @staticmethod
    def save(servers: dict):
        """把 servers 字典写回配置文件（给管理界面用）"""
        with open(MCP_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump({"servers": servers}, f, ensure_ascii=False, indent=2)


class MCPClient:
    """封装官方 mcp SDK，对外只暴露两个同步方法：list_tools() / call_tool()。

    为什么是同步方法？
      - 上层 chat_stream 是同步生成器，不想整个代码变成 async
      - asyncio.run() 每次起临时循环，用完即焚，互不干扰
    """

    def __init__(self, name: str, command: str, args: list):
        self.name = name          # server 名，用来给远程工具加前缀防重名
        self.command = command    # 启动命令
        self.args = args          # 启动参数

    def list_tools(self) -> list[dict]:
        """连接 MCP Server，拉取工具清单，转成 OpenAI function calling schema。

        转换规则：
          - 工具名加 "{server名}__" 前缀，避免不同 server 之间有同名工具
          - inputSchema 直接作为 parameters 使用（MCP 用的是 JSON Schema，格式兼容）
        """
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def _run():
            # StdioServerParameters 描述怎么启动子进程
            params = StdioServerParameters(command=self.command, args=self.args)
            # stdio_client 是异步上下文管理器，负责起进程 + 提供读写管道
            async with stdio_client(params) as (read, write):
                # ClientSession 负责 JSON-RPC 协议握手和请求/响应匹配
                async with ClientSession(read, write) as session:
                    await session.initialize()          # 必须先握手
                    resp = await session.list_tools()   # 拉工具清单
                    return resp.tools

        tools = asyncio.run(_run())   # 跑完临时循环自动销毁

        schemas = []
        for t in tools:
            # 参数 schema 的字段名在 SDK 大版本之间改过：
            #   mcp 1.x 叫 inputSchema，mcp 2.x 改成了 input_schema
            # 两个都取一遍，这样换版本不用改代码
            params = (
                getattr(t, "input_schema", None)
                or getattr(t, "inputSchema", None)
                or {"type": "object", "properties": {}}
            )
            schemas.append({
                "type": "function",
                "function": {
                    "name": f"{self.name}__{t.name}",   # 加前缀，如 weather__get_weather
                    "description": getattr(t, "description", "") or "",
                    "parameters": params
                }
            })
        return schemas

    def call_tool(self, tool_name: str, arguments: dict) -> str:
        """执行远程工具，返回纯文本结果。

        参数 tool_name 是带前缀的名字（weather__get_weather），
        调用远程之前要去掉前缀，MCP Server 只认原始工具名。
        """
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        # 去掉 "server名__" 前缀
        real_name = tool_name.removeprefix(f"{self.name}__")

        async def _run():
            params = StdioServerParameters(command=self.command, args=self.args)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(real_name, arguments)
                    return result.content

        content = asyncio.run(_run())

        # MCP 返回的 content 是 list，每项可能是 text / image / resource
        # 这里只提取 text，其余类型转字符串兜底
        texts = []
        for item in content:
            if getattr(item, "type", None) == "text":
                texts.append(item.text)
        return "\n".join(texts) if texts else str(content)[:2000]


# ---------- MCP Client 缓存 ----------
# 同一个 server 不重复创建对象，避免每次请求都重新初始化
_MCP_CLIENTS: dict[str, MCPClient] = {}


def get_mcp_client(server_name: str, cfg: dict) -> MCPClient:
    """拿到（或创建）指定 server 的客户端实例"""
    if server_name not in _MCP_CLIENTS:
        _MCP_CLIENTS[server_name] = MCPClient(
            server_name, cfg["command"], cfg.get("args", [])
        )
    return _MCP_CLIENTS[server_name]


def load_all_tools() -> tuple[list[dict], dict]:
    """合并"本地工具"和"所有启用的 MCP 远程工具"。

    返回值：
      schemas  —— 给模型看的工具 schema 列表
      handlers —— {工具名: 处理函数}，模型要调工具时在这里查
    """
    schemas = []
    handlers = dict(TOOL_HANDLERS)   # 先复制一份本地处理函数

    # ---------- 1. 本地工具：走 tools_state.json 的开关 ----------
    state = {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        pass   # 文件不存在/损坏就当全部禁用

    if isinstance(state, dict):
        for name, enabled in state.items():
            if not enabled or name not in TOOL_MAP:
                continue
            spec = TOOL_MAP[name]
            # 一个开关可以管多个工具（"笔记"就是 4 个函数的列表）。
            # 不能直接 append 列表，那样会把一个 list 当成工具塞给模型，
            # DeepSeek 校验 schema 时会直接 400
            if isinstance(spec, list):
                schemas.extend(spec)
            else:
                schemas.append(spec)

    # ---------- 2. MCP 远程工具：走 mcp_servers.json 的开关 ----------
    mcp_servers = MCPConfig.load()
    for server_name, cfg in mcp_servers.items():
        if not cfg.get("enabled", True):
            continue    # 显式禁用

        try:
            client = get_mcp_client(server_name, cfg)
            remote_schemas = client.list_tools()   # 拉远程工具清单
            schemas.extend(remote_schemas)

            # 每个远程工具都挂一个闭包 handler
            # 注意闭包变量陷阱：用默认参数把 client 和工具名固定住，
            # 否则循环结束后所有 handler 都会指向最后一个 server
            for s in remote_schemas:
                fn = s["function"]

                def _mk_handler(c=client, real_tool=fn["name"]):
                    return lambda **kw: c.call_tool(real_tool, kw)

                handlers[fn["name"]] = _mk_handler()

            _safe_print(f"[MCP] {server_name}: 载入 {len(remote_schemas)} 个工具")

        except Exception as e:
            # 单个 server 连不上不影响其他工具，只打印警告
            _safe_print(f"[MCP] {server_name} 连接失败: {e}")

    return schemas, handlers


def load_enabled_tools():
    """兼容旧调用的薄包装：只返回 schema 列表（不返回 handlers）"""
    schemas, _ = load_all_tools()
    return schemas


# =============================================================
# 工具清单（给"工具管理"页面用）
# -------------------------------------------------------------
# 页面不再写死卡片，每次打开都来这里要一份清单再渲染。
# 所以以后只要：
#   - 本地工具：在 TOOL_MAP 里加一项（TOOL_HANDLERS 里注册函数）
#   - 外部工具：在 mcp_servers.json 里加一个 server
# 工具管理页刷新一下就自动多出对应的卡片，不用改 HTML。
# =============================================================

def describe_tools() -> list[dict]:
    """返回工具管理页要显示的清单。

    每项结构：
      {
        "key":     "联网搜索" / "mcp:weather",   # 开关键，前端改动时原样传回
        "name":    "联网搜索" / "MCP：weather",  # 卡片标题
        "desc":    "说明文字",                   # 鼠标悬停时显示
        "type":    "builtin" | "local" | "mcp" | "system",
        "enabled": True/False                    # 当前是否启用
      }
    """
    # ---------- 1. 先读本地工具的开关状态 ----------
    state = {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        pass    # 文件不存在/损坏 → 全部当关闭
    if not isinstance(state, dict):
        state = {}

    items = []

    # ---------- 2. 本地工具：TOOL_MAP 里有几个就列几个 ----------
    for name, spec in TOOL_MAP.items():
        # 描述优先用 TOOL_META 里给人看的那句；
        # 没有的话退回 schema 里给模型看的 description
        desc = TOOL_META.get(name, "")

        # 一个开关可能挂着多个工具（"笔记"的值是列表），
        # 这时 spec 没有 "type" 字段，不能按单工具那样取属性
        if isinstance(spec, list):
            is_builtin = False
            if not desc:
                desc = "共 %d 个工具：%s" % (
                    len(spec),
                    "、".join(s.get("function", {}).get("name", "") for s in spec),
                )
        else:
            if not desc and "function" in spec:
                desc = spec["function"].get("description", "")
            # deepseek_xxx 是 DeepSeek 服务端执行的，其余是本地函数
            is_builtin = str(spec.get("type", "")).startswith("deepseek_")

        items.append({
            "key": name,
            "name": name,
            "desc": desc,
            "type": "builtin" if is_builtin else "local",
            "enabled": bool(state.get(name, False)),
        })

    # ---------- 3. 附加信息：不是真正的工具，但页面上要有开关 ----------
    items.append({
        "key": "附加信息",
        "name": "附加信息",
        "desc": "发送消息时附带本机信息（时间 / 语言等）\n会稍微延长发送时间",
        "type": "system",
        "enabled": bool(state.get("附加信息", False)),
    })

    # ---------- 4. MCP Server：配置里配了几个就显示几个 ----------
    try:
        servers = MCPConfig.load()
    except Exception:
        servers = {}

    for server_name, cfg in servers.items():
        cmd_line = (
            str(cfg.get("command", "")) + " " +
            " ".join(str(a) for a in cfg.get("args", []))
        ).strip()
        enabled = bool(cfg.get("enabled", True))

        # 详细介绍分三块拼：
        #   ① 配置里手写的 description（可选，写了就显示在最前面）
        #   ② 现场启动一次 server，把它里面每个工具的名字 + 说明列出来
        #   ③ 启动命令，连不上时方便排查
        parts = []

        custom = str(cfg.get("description", "") or "").strip()
        if custom:
            parts.append(custom)

        if not enabled:
            parts.append("（当前已关闭，打开开关后才会载入里面的工具）")
        else:
            try:
                # 注意：这里会真的启动一次 MCP Server 子进程去拉清单，
                # 所以工具管理页首次打开会多等一两秒（前端有缓存，不影响显示）
                schemas = get_mcp_client(server_name, cfg).list_tools()
            except Exception as e:
                schemas = None
                parts.append("工具清单拉取失败：%s" % e)

            if schemas is not None:
                if not schemas:
                    parts.append("这个 Server 没有提供任何工具")
                else:
                    parts.append("共 %d 个工具：" % len(schemas))
                    for s in schemas:
                        fn = s.get("function", {})
                        # schema 里的名字带 "server名__" 前缀，展示时去掉更好看
                        tool_name = str(fn.get("name", "")).removeprefix(server_name + "__")
                        # 工具说明可能是多行长文，压成一行并截断，避免卡片被撑爆
                        one_line = " ".join(str(fn.get("description", "") or "").split())
                        if len(one_line) > 80:
                            one_line = one_line[:80] + "…"
                        parts.append("  • %s —— %s" % (tool_name, one_line or "（无说明）"))

        parts.append("启动命令：" + (cmd_line or "（未配置）"))

        items.append({
            "key": "mcp:" + server_name,          # 前缀区分：这是 MCP 的开关
            "name": "MCP：" + server_name,
            "desc": "\n".join(parts),
            "type": "mcp",
            "enabled": enabled,
        })

    return items


def set_mcp_enabled(server_name: str, enabled: bool) -> bool:
    """打开/关闭某个 MCP Server（写回 mcp_servers.json）。

    返回 False 表示配置里没有这个 server（可能文件刚被手动改过）。
    """
    servers = MCPConfig.load()
    if server_name not in servers:
        return False

    servers[server_name]["enabled"] = bool(enabled)
    MCPConfig.save(servers)
    return True


class AI:
    # 默认走 DeepSeek 官方接口。
    # 之前为了省钱临时切到朋友给的 Ollama（http://26.228.126.160:11434/v1），现在换回来了：
    # Ollama 那边虽然免费，但服务端内置工具（联网搜索/阅读链接）用不了、
    # 思考字段名也不一样，要额外写一堆兼容，坑太多。
    # model 用 reasoner：只有它会在接口里吐 reasoning_content，
    # 前端那个"思考气泡"才有内容可显示（实测 deepseek-chat 的 reasoning_tokens 是 0）。
    # 想换成不带思考的 rapid 模型，把下面这行改成 "deepseek-chat" 即可。
    DEFAULT_BASE_URL = "https://api.deepseek.com"
    DEFAULT_MODEL = "deepseek-reasoner"

    def __init__(self, api_key=None, base_url=DEFAULT_BASE_URL,
                 model=DEFAULT_MODEL, messages=None):
        # 没传 api_key 就读环境变量 DEEPSEEK_API_KEY。
        # 密钥不要硬编码进代码里：代码会被复制、被截图，环境变量只在你自己机器上。
        if api_key is None:
            api_key = os.getenv("DEEPSEEK_API_KEY")
        if not api_key:
            raise RuntimeError(
                "没有找到 DeepSeek API Key：请先设置环境变量 DEEPSEEK_API_KEY，或创建 AI() 时传入 api_key"
            )
        self.model = model
        # 记下来：chat_stream 要靠它判断"能不能传服务端内置工具"
        self.base_url = base_url
        self.client = openai.OpenAI(api_key=api_key, base_url=base_url)
        # 默认系统提示词
        self.messages = messages if messages is not None else [
            {"role": "system", "content": "你是一个专业的AI助手，叫LittleAI"}
        ]

    def chat(self, text, giveAll=False):
        """非流式对话。text 是完整的 messages 列表。

        giveAll=True 时返回原始 response 对象（可拿 usage 等信息），
        否则只返回回复文本。
        """
        schemas, _ = load_all_tools()
        tools = schemas or None
        response = self.client.chat.completions.create(
            model=self.model,
            reasoning_effort="high",
            temperature=0.5,
            messages=text,
            tools=tools,
            extra_body={"thinking": {"type": "enabled"}},
        )
        if giveAll:
            return response
        return response.choices[0].message.content

    def chat_stream(self, text, messages=None, max_tool_rounds=100):
        """流式对话 + 自动工具调用回环。

        逐段产出 (kind, data)，kind 取值：
            reasoning     — 思考过程片段（模型内部推理）
            content       — 最终回复文本片段
            tool_start    — 模型开始调用工具，data: {index, arguments_partial}
            tool_args_part— 工具参数片段（流式到来的 JSON 碎片），data: {index, chunk}
            tool_result   — 工具执行完毕，data: {name, result}
            usage         — token 用量

        工具回环原理：
            第 1 轮 stream → 模型说要调工具 → 本地执行 → 结果塞回 messages
            → 第 2 轮 stream 让模型基于工具结果组织最终回答
            max_tool_rounds 限制最多回环几轮，防止模型无限调工具。

        注意：这个数字就是"AI 最多能连续调几次工具"。
            一轮 = 模型发起一批工具调用 → 本地执行 → 结果喂回去让它接着说。
            调得越大，AI 能连着查更多轮；但每轮都要重新发一遍完整上下文，
            所以更慢、也更费 token。想再放宽直接改这个默认值即可。
        """
        if messages is None:
            messages = []

        # 把本轮用户消息拼进 payload；messages 前面通常带系统提示词和历史
        payload = messages + [{"role": "user", "content": text}]

        # 一次性拿到全部工具 schema（本地 + MCP）
        schemas, all_handlers = load_all_tools()

        # deepseek_web_search / deepseek_read_url 是"服务端内置工具"，只有 DeepSeek 官方接口认识。
        # 换成 Ollama（或任何第三方兼容接口）后，把它们传过去会直接 500：
        # Unsupported tool type: {"type":"deepseek_web_search",...}
        # 所以按端点判断：只有在非 DeepSeek 端点时才把它们剔掉，官方端点原样放行（否则联网搜索会白开）。
        if "deepseek" not in str(self.base_url or "").lower():
            schemas = [s for s in schemas if isinstance(s, dict) and s.get("type") == "function"]
        tools = schemas or None

        # 每一轮流式请求里，tool_calls 的 index 都从 0 重新开始；
        # 前端是靠 index 认黄色块的，轮与轮之间撞号就会把后续工具
        # 全写进前几个气泡里（看起来"只显示 2 个工具气泡"）。
        # 所以这里维护一个全局偏移，让整条对话里的 index 始终递增、不重复。
        index_offset = 0

        for round_idx in range(max_tool_rounds + 1):
            # ---------- 发起一轮流式请求 ----------
            stream = self.client.chat.completions.create(
                model=self.model,
                reasoning_effort="high",
                temperature=0.5,
                max_tokens=8192,          # 【修】不设的话默认 4096，长回答会被硬截断，看着像"AI 莫名停下"
                messages=payload,
                tools=tools,
                extra_body={"thinking": {"type": "enabled"}},
                stream=True,
                stream_options={"include_usage": True},   # 流式默认不给 usage，要显式要
            )

            # tc_buffer：攒工具调用碎片的容器
            # 流式下 tool_calls 被拆在多个 chunk 里，必须按 index 拼回去：
            #   chunk1: {index:0, id:"call_x"}
            #   chunk2: {index:0, function.name:"run_cmd"}
            #   chunk3: {index:0, function.arguments:'{"command"'}
            #   chunk4: {index:0, function.arguments:':"dir"}'}
            # 拼完才能 json.loads(arguments)
            tc_buffer = {}                # {index: {"id","name","arguments"}}
            assistant_content_parts = []  # 本轮模型输出的文本（若有）
            finish_reason = None          # 【新】记录本轮是怎么结束的：stop=正常，length=被截断

            for chunk in stream:
                # usage 块可能出现在最后，且可能没有 choices
                if chunk.usage:
                    yield "usage", chunk.usage
                if not chunk.choices:
                    continue

                # 结束原因只出现在最后一个 chunk 上
                if chunk.choices[0].finish_reason:
                    finish_reason = chunk.choices[0].finish_reason

                delta = chunk.choices[0].delta

                # ---- 1. 思考过程流 ----
                # 不同后端字段名不一样，三种都试：
                #   DeepSeek → reasoning_content
                #   Ollama /v1 → reasoning
                #   部分其他兼容实现 → thinking
                reasoning = (getattr(delta, "reasoning_content", None)
                             or getattr(delta, "reasoning", None)
                             or getattr(delta, "thinking", None))
                if reasoning:
                    yield "reasoning", reasoning

                # ---- 2. 正文文本流 ----
                if delta.content:
                    assistant_content_parts.append(delta.content)
                    yield "content", delta.content

                # ---- 3. 工具调用流：边 yield 边攒碎片 ----
                if delta.tool_calls:
                    for tc_delta in delta.tool_calls:
                        idx = tc_delta.index

                        # 第一次见到这个 index → 新建缓冲槽，并通知前端"开始调工具了"
                        if idx not in tc_buffer:
                            tc_buffer[idx] = {"id": None, "name": None, "arguments": ""}
                            # 先通知前端"这个 index 开始调工具了"。
                            # 注意：此刻工具名还在后面的碎片里没到，所以 name 先给空字符串，
                            # 前端收到空名就先建一个黄色块，等名字到了再补标题。
                            yield "tool_start", {"index": idx + index_offset, "name": ""}

                        buf = tc_buffer[idx]

                        # id 一般只在第一个碎片里出现
                        if tc_delta.id:
                            buf["id"] = tc_delta.id

                        # 工具名一般只在第二个碎片里出现
                        # 拿到名字后补发一次 tool_start（带 name），前端据此把黄色块的
                        # 标题从"准备中…"改成真实工具名
                        if tc_delta.function and tc_delta.function.name:
                            first_time = buf["name"] is None
                            buf["name"] = tc_delta.function.name
                            if first_time:
                                yield "tool_start", {"index": idx + index_offset, "name": buf["name"]}

                        # 参数 JSON 是逐字符/逐段到来的，累加
                        if tc_delta.function and tc_delta.function.arguments:
                            buf["arguments"] += tc_delta.function.arguments
                            yield "tool_args_part", {
                                "index": idx + index_offset,
                                "chunk": tc_delta.function.arguments
                            }

            # ---------- 本轮 stream 结束，判断有没有工具要执行 ----------
            if not tc_buffer:
                # 没有工具调用 → 回复已经流完，整个对话结束。
                # finish_reason == "length" 说明撞到 max_tokens 被硬截断，
                # 不提示的话用户只会看到一句没写完的话，像是"AI 莫名其妙停了"
                if finish_reason == "length":
                    yield "content", "\n\n（回答达到长度上限被截断，可以说「继续」接着写）"
                return

            # 把碎片拼成标准的 tool_calls 结构（OpenAI 格式）
            tool_calls_list = []
            # tool_call_id → 原始 index 的映射：
            # 执行工具时手里只有 id，要靠它找回 index，前端才能把结果贴到对的黄色块上
            index_by_call_id = {}
            for idx in sorted(tc_buffer):
                b = tc_buffer[idx]
                call_id = b["id"] or f"call_{idx}"      # id 缺失时兜底生成
                # 这里存的是加了偏移后的全局 index，结果才能贴回对应的黄色块
                index_by_call_id[call_id] = idx + index_offset
                tool_calls_list.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": b["name"] or "unknown",
                        "arguments": b["arguments"] or "{}"
                    }
                })

            # 把"模型要求调工具"这条 assistant 消息也存进历史
            # 不存的话，下一轮模型会不知道自己刚才发起过工具调用
            payload.append({
                "role": "assistant",
                "content": "".join(assistant_content_parts) or None,
                "tool_calls": tool_calls_list
            })

            # ---------- 执行每个工具 ----------
            for tc in tool_calls_list:
                name = tc["function"]["name"]
                tool_call_id = tc["id"]

                # arguments 是 JSON 字符串，要解析成 dict
                try:
                    args = json.loads(tc["function"]["arguments"])
                except json.JSONDecodeError:
                    args = {}   # 解析失败就传空参数，让工具自己报错

                # 在分发表里查处理函数（本地函数 + MCP 转发闭包都在里面）
                handler = all_handlers.get(name)
                if handler:
                    result = handler(**args)
                else:
                    result = f"(未注册的工具: {name})"

                # 通知前端工具执行结果（带上 index，前端才知道往哪个黄色块里写）
                yield "tool_result", {
                    "index": index_by_call_id.get(tool_call_id, -1),
                    "name": name,
                    "result": result
                }

                # 工具结果塞回 messages，role 必须是 tool，tool_call_id 必须与调用对应
                payload.append({
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    # 接口要求 content 必须是字符串；工具若返回 dict 就序列化成 JSON 文本
                    "content": result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                })

            # 本轮结束：偏移往后推，下一轮的 index 从新位置开始，不会和已显示的黄色块撞号
            index_offset += max(tc_buffer) + 1

            # 循环自动进入下一轮：带着工具结果重新 stream，让模型组织最终回答

        # 走到这里说明工具调用轮数用完了（模型还在要求继续调工具）。
        # 以前这里是静默结束，用户只看到话说一半就没了，所以补一句说明
        yield "content", "\n\n（已达到工具调用轮数上限，先停在这里；可以让我继续）"


if __name__ == "__main__":
    # Windows 控制台是 GBK，直接打印含 emoji 的回复会抛 UnicodeEncodeError
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ai = AI()
    for kind, data in ai.chat_stream("你好，我想知道北京的天气"):
        if kind == "usage":
            print("\n\n用量:", data)
        else:
            print(data, end="", flush=True)   # end 不换行 + flush 立刻刷新
