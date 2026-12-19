import openai
import os
import sys
import json
import re
import ctypes
import locale
import subprocess
import asyncio
import atexit
import threading
from filelock import FileLock
import tkinter as tk
from tkinter import messagebox
import PopWindow
import requests



# kern_sandbox 是 Linux 沙箱，Windows 上 import 阶段就会崩溃（源码用了 signal.SIGBUS）
# 所以做保护：能导入就用沙箱，导不进来就降级为普通 subprocess（由黑名单 + 人工确认兜底）
try:
    import kern_sandbox as kern
except Exception:
    kern = None


# =============================================================
# 日志
# -------------------------------------------------------------
# 用法和 main.pyw 完全一致（都是 GreatLogger），日志统一放项目下的 logs/ 目录，
# 每个模块一个文件，排查时一眼能看出问题出在哪个模块：
#   logs/main.log —— 主程序流程（窗口、队列、事件轮询）
#   logs/ai.log   —— 模型请求、工具调用、MCP 连接
#
# 这里用 "alw"（追加写）而不是 main.pyw 的 "beh"（先缓存在内存、
# 必须手动 save() 才落盘）：AI 的工具里有些是"用完即退"的子进程，
# 进程一退出，内存里没 save 的日志就全丢了，等于白打。
# =============================================================
from GreatLogger import Logger as log

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logger = log(
    method="alw",
    logname=os.path.join(LOG_DIR, "ai.log"),
    lang="zh",
)


# =============================================================
# 配置文件路径
# -------------------------------------------------------------
# STATE_FILE      : 本地工具的开关状态（哪个工具启用/禁用）
# MCP_CONFIG_FILE : 外部 MCP Server 的启动配置（命令、参数、开关）
# 两个文件都用绝对路径，避免工作目录变化导致找不到
# =============================================================
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools_state.json")
MCP_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_servers.json")
CUSTOM_TOOL_HELP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools/customTool/custom_tool_help.md")
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data/config.json")

def load_config():
    """读取 data/config.json。

    任何读取失败都返回空字典，绝不让配置问题阻断程序启动：
      - 文件不存在（首次运行）→ {}
      - 文件内容为空 / 不是合法 JSON → {}
    """
    try:
        # 注意：必须锁 .lock 旁路文件，不能直接锁配置文件本身。
        # filelock 3.20 加锁时用 O_TRUNC 打开、解锁时还会 unlink，
        # 直接把 CONFIG_FILE 当锁目标会导致"读一次就被清空并删除"。
        with FileLock(CONFIG_FILE + ".lock", timeout=10):
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except TimeoutError:
        if PopWindow.askretrycancel("超时", "读取配置文件超时，是否重试？"):
            return load_config()
        sys.exit(1)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        # ValueError 覆盖 JSONDecodeError（空文件、内容被写坏）
        logger.warning("读取配置文件失败，按空配置处理: %r" % (e,))
        return {}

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
    "查询文件": {
        "type": "function",
        "function": {
            "name": "list_files",                  # 模型调用时使用的工具名
            "description": (
                "列出某个目录下的文件和子文件夹，返回名称、类型和大小。"
                "不确定文件放在哪里、想先看看目录里有什么、或者需要找某个文件时调用；"
                "不传 path 就列项目根目录"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "目录路径，支持绝对路径，或以项目目录为基准的相对路径；不填表示项目根目录"
                    },
                    "recursive": {
                        "type": "boolean",
                        "description": "是否递归列出所有子目录，默认 false（只看一层）"
                    },
                    "max_items": {
                        "type": "integer",
                        "description": "最多列出多少项，默认 200；目录很大时调小可以避免输出过长"
                    }
                },
                "required": []                     # 三个参数都有默认值，可以不带
            }
        }
    },
    "写入文件": {
        "type": "function",
        "function": {
            "name": "write_file",                  # 模型调用时使用的工具名
            "description": (
                "把文本写入本地文件。文件已存在时默认覆盖，mode=append 则追加到末尾。"
                "需要新建文件、修改代码、改配置、生成文档时调用"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "目标文件路径，支持绝对路径，或以项目目录为基准的相对路径"
                    },
                    "content": {
                        "type": "string",
                        "description": "要写入的完整文本内容"
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["overwrite", "append"],
                        "description": "overwrite=覆盖原文件（默认），append=追加到末尾"
                    },
                    "create_dirs": {
                        "type": "boolean",
                        "description": "父目录不存在时是否自动创建，默认 true"
                    }
                },
                "required": ["path", "content"]     # 路径和内容必填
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
    ],
    "自装工具": [
        {
            "type": "function",
            "function": {
                "name": "CustomTool_GetHelp",
                "description": "当你不确定怎么添加自定义工具时调用，返回完整的使用帮助",
                "parameters": {
                    "type": "object",
                    "properties": {},          # 无参数，但 schema 必须写全
                    "required": []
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
    "查询文件": "AI 可以查看指定目录下有哪些文件和文件夹\n支持只看一层或递归整棵子树",
    "写入文件": "AI 可以新建或改写本地文件\n默认覆盖同名文件，也可以选择追加",
    "自装工具": "AI 可以自己添加工具",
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
    logger.info("执行命令: %s" % command)
    reasons = check_dangerous(command)
    if reasons:
        logger.warning("命令命中危险规则(%s)，等待用户确认: %s" % ("、".join(reasons), command))
    if reasons and not confirm_command(command, reasons):
        logger.warning("用户拒绝执行命令: %s" % command)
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
            logger.info("命令执行完成, 返回码=%s, 输出长度=%d" % (p.returncode, len(result)))
            return result[:2000] if result.strip() else "(命令执行完成，无输出)"
        except subprocess.TimeoutExpired:
            logger.error("命令执行超时(30秒): %s" % command)
            return "(超时)"
        except Exception as e:
            logger.error("命令执行失败: %s | 命令: %s" % (e, command))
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
        logger.info("读取文件: %s" % path)

        # 2. 基本检查：不存在 / 是文件夹
        if not os.path.exists(path):
            logger.warning("文件不存在: %s" % path)
            return f"(文件不存在: {path})"
        if os.path.isdir(path):
            logger.warning("目标是文件夹而不是文件: %s" % path)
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
            logger.error("读取失败, 无法识别文件编码: %s" % path)
            return "(读取失败：无法识别文件编码)"

        # 4. 超长截断并提示
        if len(content) > max_chars:
            content = content[:max_chars] + f"\n...(内容过长，已截断，只显示前 {max_chars} 个字符)"
            logger.info("文件内容过长已截断: %s" % path)

        logger.info("读取成功: %s, 共 %d 字符" % (path, len(content)))
        return content if content else "(文件是空的)"

    except Exception as e:
        logger.error("读取文件异常: %s | 路径: %s" % (e, path))
        return f"(读取失败: {e})"


def _format_size(size) -> str:
    """把字节数转成人能读的大小，比如 1536 → '1.5 KB'。"""
    try:
        size = int(size)
    except (TypeError, ValueError):
        return ""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


# ---------- 查看目录下的文件 ----------
def list_files(path: str = ".", recursive: bool = False, max_items: int = 200) -> str:
    """列出指定目录下的文件和子文件夹。

    设计要点：
      - 相对路径以项目目录（AI.py 所在目录）为基准，和 read_file 保持一致
      - recursive=False 只看当前一层；True 递归整棵子树
      - max_items 限制最多列多少条，避免扫 C:\\ 这种大目录时卡死、输出撑爆上下文
      - 文件夹排在文件前面，同类按名字排序，读起来更清楚
      - 所有异常都转成字符串返回，不把异常抛给调用方
    """
    try:
        # 1. 相对路径转绝对路径（以 AI.py 所在目录为基准）
        if not os.path.isabs(path):
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
        path = os.path.abspath(path)
        logger.info("列目录: %s (recursive=%s)" % (path, recursive))

        # 2. 基本检查：不存在 / 传成了文件
        if not os.path.exists(path):
            logger.warning("目录不存在: %s" % path)
            return f"(目录不存在: {path})"
        if os.path.isfile(path):
            return f"(这是文件，不是目录: {path}；要读内容请用 read_file)"

        # max_items 兜底：模型可能传 0 或负数，这里给个合理下限
        try:
            max_items = max(1, int(max_items))
        except (TypeError, ValueError):
            max_items = 200

        dirs, files = [], []      # dirs: [(相对路径, None)], files: [(相对路径, 字节数)]
        truncated = False

        if recursive:
            # 递归模式：os.walk 自顶向下遍历。
            # 不用先收集再排序，因为大目录收集完就没必要了，够数就停
            for root, dirnames, filenames in os.walk(path):
                dirnames.sort(key=str.lower)          # 让 walk 的遍历顺序稳定
                for d in dirnames:
                    full = os.path.join(root, d)
                    dirs.append((os.path.relpath(full, path), None))
                    if len(dirs) + len(files) >= max_items:
                        truncated = True
                        break
                if truncated:
                    break
                for fn in sorted(filenames, key=str.lower):
                    full = os.path.join(root, fn)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        size = 0                       # 个别文件读不到大小，不影响列表
                    files.append((os.path.relpath(full, path), size))
                    if len(dirs) + len(files) >= max_items:
                        truncated = True
                        break
                if truncated:
                    break
        else:
            # 只看一层
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        if entry.is_dir():
                            dirs.append((entry.name, None))
                        else:
                            files.append((entry.name, entry.stat().st_size))
                    except OSError:
                        continue                       # 权限不足的条目直接跳过
            dirs.sort(key=lambda x: x[0].lower())
            files.sort(key=lambda x: x[0].lower())
            if len(dirs) + len(files) > max_items:
                truncated = True
                dirs = dirs[:max_items]                # 优先保留文件夹
                files = files[:max(0, max_items - len(dirs))]

        # 3. 拼成纯文本。第一行给总览，模型看这一行就知道要不要继续
        lines = [f"目录: {path}"]
        summary = f"共 {len(dirs)} 个文件夹、{len(files)} 个文件"
        if truncated:
            summary += f"（已达上限 {max_items} 项，可能还有更多，可用 max_items 放大）"
        lines.append(summary)
        lines.append("")
        for name, _ in dirs:
            lines.append("[目录] " + name + os.sep)
        for name, size in files:
            lines.append(f"[文件] {name}    {_format_size(size)}")
        if not dirs and not files:
            lines.append("(目录是空的)")

        logger.info("列目录成功: %s, %d 个文件夹 %d 个文件" % (path, len(dirs), len(files)))
        return "\n".join(lines)

    except Exception as e:
        logger.error("列目录异常: %s | 路径: %s" % (e, path))
        return f"(列出失败: {e})"


# ---------- 写入本地文件 ----------
def write_file(path: str, content: str, mode: str = "overwrite",
               create_dirs: bool = True) -> str:
    """把文本写入本地文件。

    参数：
      path        —— 目标文件路径，相对路径以项目目录为基准
      content     —— 要写入的文本
      mode        —— overwrite=覆盖（默认），append=追加到末尾
      create_dirs —— 父目录不存在时是否自动创建，默认 True

    设计要点：
      - 统一 UTF-8 写入；newline="" 表示不做换行符转换，
        写进去什么就是什么（写代码时不会被偷偷改成 CRLF）
      - 覆盖已有文件时，在返回结果里带上"原大小 → 现在大小"，
        让模型和用户都能看出真的发生了覆盖
      - 所有异常都转成字符串返回，不把异常抛给调用方
    """
    try:
        # 1. 相对路径转绝对路径（以 AI.py 所在目录为基准）
        if not os.path.isabs(path):
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
        path = os.path.abspath(path)
        logger.info("写入文件: %s (mode=%s)" % (path, mode))

        # 2. 目标不能是目录
        if os.path.isdir(path):
            logger.warning("写入目标是文件夹: %s" % path)
            return f"(这是文件夹，不能写入: {path})"

        existed = os.path.exists(path)
        old_size = os.path.getsize(path) if existed else 0

        # 3. 父目录处理
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            if create_dirs:
                os.makedirs(parent, exist_ok=True)
                logger.info("已创建父目录: %s" % parent)
            else:
                return f"(父目录不存在，且 create_dirs=false: {parent})"

        # 4. 写文件。mode 只认 append，其它一律按覆盖处理，避免模型传奇怪值时报错
        if mode == "append":
            with open(path, "a", encoding="utf-8", newline="") as f:
                f.write(content)
            action = "追加"
        else:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            action = "覆盖"

        new_size = os.path.getsize(path)
        logger.info("写入成功: %s, %s, 现在 %d 字节" % (path, action, new_size))

        # 5. 返回结果说清楚发生了什么，覆盖要显式提醒
        if action == "覆盖" and existed:
            return (f"写入成功（已覆盖原文件）：{path}\n"
                    f"原大小 {_format_size(old_size)} → 现在 {_format_size(new_size)}")
        return f"写入成功（{action}）：{path}\n共 {_format_size(new_size)}"

    except Exception as e:
        logger.error("写入文件异常: %s | 路径: %s" % (e, path))
        return f"(写入失败: {e})"


def get_custom_tool_help() -> str:
    """查看所有自定义工具的使用帮助。"""
    logger.info("读取自定义工具帮助文件: %s" % CUSTOM_TOOL_HELP_FILE)
    try:
        # 只读一次并暂存：文件对象是游标式的，
        # 读第二次会拿到空字符串（指针已经在末尾）
        with open(CUSTOM_TOOL_HELP_FILE, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        logger.error("读取自定义工具帮助文件异常: %s | %s" % (CUSTOM_TOOL_HELP_FILE, e))
        return "(读取自定义工具帮助失败: %s)" % e

    if not content.strip():
        logger.warning("自定义工具帮助文件是空的: %s" % CUSTOM_TOOL_HELP_FILE)
        return "(帮助文件是空的)"

    # 只记长度，不把整份文档写进日志，避免 ai.log 被刷爆
    logger.info("读取自定义工具帮助成功，共 %d 字符" % len(content))
    return content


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
        logger.warning("心情工具已关闭，拒绝设置心情")
        return "(心情工具当前已关闭，无法设置心情)"
    if not isinstance(mood, str) or not isinstance(type, list):
        logger.warning("set_mood 参数类型错误: mood=%r type=%r" % (mood, type))
        return "(参数错误：mood 必须是字符串，type 必须是列表)"
    if not all(item in ["right", "bland", "negative"] for item in type):
        logger.warning("set_mood 心情类型非法: %r" % (type,))
        return "(参数错误：type 列表只能包含 right、 bland、 negative)"
    if len(type) > 1:
        logger.warning("set_mood 心情类型多于一个: %r" % (type,))
        return "(参数错误：type 列表最多只能包含一个元素)"
    global _mood, mood_type
    _mood = mood
    mood_type = type
    logger.info("心情已设置: %s / %s" % (_mood, mood_type))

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
    logger.info("write_note 记录了 %d 条笔记, 当前共 %d 条" % (len(new_lines), len(lines)))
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
    logger.info("write_a_note 记录一条笔记, 当前共 %d 条" % len(lines))
    return "已记录第 %d 条笔记：%s" % (len(lines), text)


def read_note() -> str:
    """读取全部笔记，带行号返回（行号就是 remove_note 要用的那个）"""
    if not is_tool_enabled("笔记"):
        return "(笔记工具当前已关闭，无法读取)"
    lines = _read_note_lines()
    if not lines:
        return "(还没有任何笔记)"
    logger.info("read_note 读取到 %d 条笔记" % len(lines))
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
    logger.info("remove_note 删除了 %d 条笔记, 剩余 %d 条" % (len(removed), len(lines)))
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
    # 查询文件 / 写入文件：和 read_file 配套，一个看目录、一个落盘
    "list_files": list_files,
    "write_file": write_file,
    # 心情工具：AI 调用 nood 时真正执行 set_mood，
    # 没注册的话工具调用会返回"(未注册的工具: nood)"，
    # 心情永远设置不上，前端标签也就一直空着
    "nood": set_mood,
    # 笔记工具：一个开关管四个函数
    "write_note": write_note,
    "write_a_note": write_a_note,
    "read_note": read_note,
    "remove_note": remove_note,
    # 自装工具：让 AI 自己查"怎么添加自定义工具"。
    # 不注册的话 schema 里有、模型也会调，但查表查不到，
    # 只会返回"(未注册的工具: CustomTool_GetHelp)"
    "CustomTool_GetHelp": get_custom_tool_help,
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
                servers = json.load(f).get("servers", {})
            logger.info("MCP 配置加载完成, 共 %d 个 server" % len(servers))
            return servers
        except (FileNotFoundError, json.JSONDecodeError) as e:
            # 配置文件没有/写坏了都属于"没有 MCP 工具"，不影响其它功能
            logger.warning("MCP 配置读取失败(%s), 按空配置处理" % e)
            return {}

    @staticmethod
    def save(servers: dict):
        """把 servers 字典写回配置文件（给管理界面用）"""
        with open(MCP_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump({"servers": servers}, f, ensure_ascii=False, indent=2)
        logger.info("MCP 配置已保存, 共 %d 个 server" % len(servers))


class _PersistentSession:
    """常驻 MCP 会话：后台线程 + 常驻事件循环 + 一个不关闭的 ClientSession。

    为什么必须这么写：
      - stdio_client / ClientSession 是异步上下文管理器，进入和退出必须在
        同一个任务里（anyio 的 task group 有这条硬约束），
        所以不能让每次调用各自 asyncio.run() 一遍。
      - 做法是开一个后台线程跑事件循环，在里面跑一个"一直挂着"的协程，
        由它负责建立并持有会话；外部通过 run_coroutine_threadsafe 提交调用。

    什么时候需要：工具之间要共享状态时。典型是 Playwright —— 浏览器必须常驻，
    否则"打开网页"和"点击链接"是两次调用，第二次面对的是全新空白窗口。
    """

    START_TIMEOUT = 180     # 首次启动可能要下载 npx 包、拉起浏览器
    CALL_TIMEOUT = 300      # 单次工具调用（浏览器导航 / 等待元素可能很慢）

    def __init__(self, name: str, command: str, args: list, persistent: bool = False,
                 env: dict = None):
        self.name = name
        self.command = command
        self.args = args
        # 额外环境变量（如 GitHub 的 token）。
        # mcp SDK 默认只继承少数几个安全变量，自定义变量必须显式传进去，
        # 否则子进程里 os.getenv("GITHUB_PERSONAL_ACCESS_TOKEN") 是空的
        self.env = dict(env) if env else None
        self._loop = None          # 后台事件循环
        self._thread = None        # 跑循环的线程
        self._session = None       # 常驻会话（None 表示还没建立/已关闭）
        self._stop = None          # 通知 _serve 退出的 Event（在循环里）
        self._ready = threading.Event()
        self._error = None
        self._lock = threading.RLock()

    # ---------- 对外：提交一次调用 ----------
    def call(self, factory, timeout=None):
        """factory(session) -> 协程。返回协程结果。"""
        with self._lock:
            self._ensure_started()
            fut = asyncio.run_coroutine_threadsafe(
                factory(self._session), self._loop)
        try:
            return fut.result(timeout or self.CALL_TIMEOUT)
        except Exception:
            # 会话可能已经死了（子进程崩溃 / 用户手动关了浏览器），
            # 这里清掉，下次调用会发现 _session 为空并重新启动
            self.close()
            raise

    def _ensure_started(self):
        """确保后台线程和会话都活着；不活就重建。"""
        if (self._session is not None and self._thread is not None
                and self._thread.is_alive()):
            return

        self.close()
        self._ready.clear()
        self._error = None
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._thread_main, daemon=True, name="mcp-%s" % self.name)
        self._thread.start()

        if not self._ready.wait(self.START_TIMEOUT):
            self.close()
            raise TimeoutError("MCP[%s] 常驻会话启动超时（%d 秒）"
                               % (self.name, self.START_TIMEOUT))
        if self._error is not None:
            err = self._error
            self.close()
            raise RuntimeError("MCP[%s] 常驻会话启动失败：%s" % (self.name, err))

    # ---------- 线程里跑的东西 ----------
    def _thread_main(self):
        loop = self._loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
        except Exception as e:
            # 启动阶段的异常要让等待方拿到，否则调用线程会一直等到超时
            self._error = e
            self._ready.set()
            logger.error("MCP[%s] 常驻会话异常: %s" % (self.name, e))
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _serve(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self._stop = asyncio.Event()
        params = StdioServerParameters(
            command=self.command, args=self.args, env=self.env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()          # 必须先握手
                self._session = session
                self._ready.set()
                logger.info("MCP[%s] 常驻会话已建立" % self.name)
                await self._stop.wait()             # 一直挂在这里，直到 close()
        self._session = None
        logger.info("MCP[%s] 常驻会话已关闭" % self.name)

    def close(self):
        """关闭会话并回收线程。可以重复调用。"""
        with self._lock:
            loop, stop, thread = self._loop, self._stop, self._thread
            self._session = None
            self._stop = None
            self._thread = None
            self._loop = None

        if loop is not None and stop is not None:
            try:
                loop.call_soon_threadsafe(stop.set)   # 唤醒 await self._stop.wait()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)


class MCPClient:
    """封装官方 mcp SDK，对外只暴露两个同步方法：list_tools() / call_tool()。

    为什么是同步方法？
      - 上层 chat_stream 是同步生成器，不想整个代码变成 async
      - 非常驻模式用 asyncio.run()，每次起临时循环，用完即焚，互不干扰
      - 常驻模式（persistent=True）交给 _PersistentSession，调用之间共享会话
    """

    def __init__(self, name: str, command: str, args: list, persistent: bool = False,
                 env: dict = None):
        self.name = name          # server 名，用来给远程工具加前缀防重名
        self.command = command    # 启动命令
        self.args = args          # 启动参数
        # 额外环境变量（如 GitHub 的 token）。
        # mcp SDK 默认只继承少数几个安全变量，自定义变量必须显式传进去，
        # 否则子进程里 os.getenv("GITHUB_PERSONAL_ACCESS_TOKEN") 是空的
        self.env = dict(env) if env else None
        # 是否常驻：默认 False，行为和老版本完全一致。
        # 只有需要跨调用保持状态的 server（如 playwright 的浏览器）才在
        # mcp_servers.json 里写 "persistent": true
        self.persistent = bool(persistent)
        self._ps = None

    def _persistent_session(self):
        if self._ps is None:
            self._ps = _PersistentSession(
                self.name, self.command, self.args, self.env)
        return self._ps

    def list_tools(self) -> list[dict]:
        """连接 MCP Server，拉取工具清单，转成 OpenAI function calling schema。

        注意：即使开了常驻，列清单也走"临时起一次进程"的老路。
        原因是列清单只需要读一次，没必要为此把浏览器/重型服务拉起来；
        工具管理页每次打开都会调这个方法，常驻反而会平白开一堆子进程。

        转换规则：
          - 工具名加 "{server名}__" 前缀，避免不同 server 之间有同名工具
          - inputSchema 直接作为 parameters 使用（MCP 用的是 JSON Schema，格式兼容）
        """
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def _run():
            # StdioServerParameters 描述怎么启动子进程
            params = StdioServerParameters(
                command=self.command, args=self.args, env=self.env)
            # stdio_client 是异步上下文管理器，负责起进程 + 提供读写管道
            async with stdio_client(params) as (read, write):
                # ClientSession 负责 JSON-RPC 协议握手和请求/响应匹配
                async with ClientSession(read, write) as session:
                    await session.initialize()          # 必须先握手
                    resp = await session.list_tools()   # 拉工具清单
                    return resp.tools

        tools = asyncio.run(_run())   # 跑完临时循环自动销毁
        logger.info("MCP[%s] 拉取到 %d 个工具" % (self.name, len(tools)))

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

        常驻模式（persistent=True）下复用同一个会话：
        上一次调用打开的网页、浏览器标签都还在，所以能连续操作。
        """
        # 去掉 "server名__" 前缀
        real_name = tool_name.removeprefix(f"{self.name}__")

        if self.persistent:
            # 常驻：会话由后台线程持有，这里只提交一次调用。
            # 注意 session.call_tool 返回的是整个 CallToolResult，
            # 真正的文本在 .content 里，不取出来就会把整个对象 repr 丢给模型
            result = self._persistent_session().call(
                lambda session: session.call_tool(real_name, arguments))
            # CallToolResult.content 是 list；少数 server 可能返回 None，
            # 显式判断一下，避免后续遍历时对 None 取属性
            if hasattr(result, "content") and result.content is not None:
                content = result.content
            else:
                content = result
        else:
            # 非常驻：起一个临时进程，用完即关（老行为，保持兼容）
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            async def _run():
                params = StdioServerParameters(
                    command=self.command, args=self.args, env=self.env)
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        result = await session.call_tool(real_name, arguments)
                        return result.content

            content = asyncio.run(_run())

        logger.info("MCP[%s] 执行工具 %s 完成" % (self.name, real_name))

        # MCP 返回的 content 是 list，每项可能是 text / image / resource
        # 这里只提取 text，其余类型转字符串兜底
        texts = []
        for item in content:
            if getattr(item, "type", None) == "text":
                texts.append(item.text)
        return "\n".join(texts) if texts else str(content)[:2000]

    def close(self):
        """关掉常驻会话（非常驻模式无需处理）。"""
        if self._ps is not None:
            try:
                self._ps.close()
            except Exception as e:
                logger.warning("MCP[%s] 关闭常驻会话失败: %s" % (self.name, e))
            self._ps = None


# ---------- MCP Client 缓存 ----------
# 同一个 server 不重复创建对象，避免每次请求都重新初始化
_MCP_CLIENTS: dict[str, MCPClient] = {}


def _close_all_mcp_clients():
    """程序退出时关掉所有常驻会话，避免留下孤儿进程（比如浏览器窗口）。"""
    for client in list(_MCP_CLIENTS.values()):
        try:
            client.close()
        except Exception:
            pass


atexit.register(_close_all_mcp_clients)


def get_mcp_client(server_name: str, cfg: dict) -> MCPClient:
    """拿到（或创建）指定 server 的客户端实例"""
    if server_name not in _MCP_CLIENTS:
        _MCP_CLIENTS[server_name] = MCPClient(
            server_name, cfg["command"], cfg.get("args", []),
            # 只有配置里显式写 "persistent": true 才常驻
            persistent=bool(cfg.get("persistent", False)),
            # 需要 token 之类的 server 在配置里写 "env": {...}
            env=cfg.get("env"),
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
            logger.info("MCP[%s] 载入 %d 个工具" % (server_name, len(remote_schemas)))

        except Exception as e:
            # 单个 server 连不上不影响其他工具，只打印警告
            _safe_print(f"[MCP] {server_name} 连接失败: {e}")
            logger.error("MCP[%s] 连接失败: %s" % (server_name, e))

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
            # 走到这里说明环境变量没配（换机器、或用 pythonw 启动没继承环境时很常见）。
            # 弹框让用户现输一个：输完就用，不再报错退出；
            # 只有用户点了取消 / 输空，才真正中止初始化。
            logger.warning("环境变量 DEEPSEEK_API_KEY 为空，改为弹框输入")
            entered = PopWindow.askstring(
                "输入 API Key",
                "请输入 DeepSeek API Key",
            )
            api_key = (entered or "").strip()
            if not api_key:
                logger.error("用户未提供 API Key，AI 初始化中止")
                PopWindow.showerror(
                    "无法启动",
                    "没有 API Key，无法连接 DeepSeek。\n"
                    "请设置环境变量 DEEPSEEK_API_KEY 后重新启动程序。",
                )
                raise RuntimeError(
                    "没有找到 DeepSeek API Key：请先设置环境变量 DEEPSEEK_API_KEY，或创建 AI() 时传入 api_key"
                )
            # 联网校验一次 Key。断网 / 超时 / 代理异常都不能让程序起不来，
            # 所以网络类异常统一降级为"跳过在线校验"，允许继续启动。
            try:
                response = requests.get(
                    "https://api.deepseek.com/user/balance",
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=8,          # 启动阶段不要等太久
                )
            except Exception as e:
                logger.warning("API Key 在线校验失败（网络异常），已跳过：%r" % (e,))
                PopWindow.showwarning(
                    "跳过在线校验",
                    "当前网络不可用，已跳过 API Key 在线校验。\n"
                    "程序会继续启动；若稍后调用报 401，请检查 Key 是否正确。",
                )
            else:
                if response.status_code == 401:
                    # 只有 401 才代表"Key 确实无效"，这种情况必须拦住
                    logger.error("DeepSeek API Key 无效（401）：%s" % response.text)
                    PopWindow.showerror(
                        "无法启动",
                        "DeepSeek API Key 无效：%s" % response.text
                    )
                    raise RuntimeError(
                        "DeepSeek API Key 无效：%s" % response.text
                    )
                if response.status_code != 200:
                    # 429 限流、5xx 服务端故障等：网络是通的但校验没结果，
                    # 不能因此判定 Key 无效，放行继续用
                    logger.warning("API Key 校验接口返回 %s，跳过校验并继续"
                                   % response.status_code)

            # 写回环境变量：同进程里后面再 new AI()、以及子进程
            # （tools/qq_watcher.py）都能直接复用，不用重复输入
            os.putenv("DEEPSEEK_API_KEY", api_key)
            logger.info("已从弹框获取 API Key（仅本次运行有效，未写入磁盘）")
        self.model = model
        # 记下来：chat_stream 要靠它判断"能不能传服务端内置工具"
        self.base_url = base_url
        self.client = openai.OpenAI(api_key=api_key, base_url=base_url)
        # 默认系统提示词
        self.messages = messages if messages is not None else [
            {"role": "system", "content": "你是一个专业的AI助手，叫LittleAI"}
        ]
        logger.info("AI 初始化完成: model=%s endpoint=%s" % (model, base_url))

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
        logger.info("开始对话: 输入 %d 字, 上下文 %d 条消息" % (len(text or ""), len(payload)))

        # 一次性拿到全部工具 schema（本地 + MCP）
        schemas, all_handlers = load_all_tools()
        logger.info("本轮可用工具 %d 个" % len(schemas))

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
            logger.info("第 %d 轮流式请求" % (round_idx + 1))
            try:
                stream = self.client.chat.completions.create(
                    model=self.model,
                    reasoning_effort="high",
                    temperature=0.5,
                    # 【修】不设的话默认 4096，长回答会被硬截断，看着像"AI 莫名停下"
                    # 原来是 8192，现在放大到 20 倍（163840）。已实测 DeepSeek 不会因
                    # 这个值报 400（超过模型实际能力时由服务端自行封顶，不会报错）。
                    max_tokens=163840,
                    messages=payload,
                    tools=tools,
                    extra_body={"thinking": {"type": "enabled"}},
                    stream=True,
                    stream_options={"include_usage": True},   # 流式默认不给 usage，要显式要
                )
            except Exception as e:
                # 原样抛出给上层（main.pyw 会把错误推给前端），但先留一条日志，
                # 否则前端只看到一个"请求失败"，不知道具体是哪一轮、什么错
                logger.error("第 %d 轮请求失败: %s" % (round_idx + 1, e))
                raise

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
                logger.info("对话结束: finish_reason=%s" % finish_reason)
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
                logger.info("执行工具 %s, 参数=%s" % (name, args))
                if handler:
                    result = handler(**args)
                else:
                    logger.error("工具未注册: %s" % name)
                    result = f"(未注册的工具: {name})"
                logger.info("工具 %s 执行完毕, 结果 %d 字符" % (name, len(str(result))))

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
        logger.warning("工具调用轮数达到上限 %d, 本轮提前结束" % max_tool_rounds)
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
