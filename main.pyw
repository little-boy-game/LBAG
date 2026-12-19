import os
import updateFile

from GreatLogger import Logger as log

# 所有日志统一放项目下的 logs/ 目录。
# 以前 logname 写的是相对路径 "main.log"，从别的目录启动就会写到别处去。
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logger = log(method="beh", logname=os.path.join(LOG_DIR, "main.log"), lang="zh")
import sys

try:
    import ctypes
    ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    ctypes.windll.kernel32.SetConsoleCP(65001)
except Exception:
    pass

if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None:
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
if not os.path.isfile(CONFIG_FILE):
    with open(CONFIG_FILE, "w") as f:
        f.write("{}")

import webview
import threading
import time
import uuid
import json
import queue
import subprocess
import event_bus
# 注意这里导入了两次，名字不要混：
#   ai_module —— AI.py 这个"模块"，模块级状态（_mood / mood_type / is_tool_enabled）都在它身上
#   AI        —— 模块里的 AI 类，用来实例化对话对象
# 之前只导入了类，却一直用 AI._mood 去读模块变量，取到的是类属性，必然 AttributeError
import AI as ai_module
from AI import AI, describe_tools, set_mcp_enabled, MCPConfig
import os
from sys_lang import get_sys_lang
from babel import Locale
from babel.core import UnknownLocaleError
from datetime import datetime, date
from babel.dates import format_date
import filetype
import tkinter as tk
from tkinter import messagebox
import PopWindow
from filelock import FileLock




logger.info("所有库加载完成")

def load_config():

    try:
        # 锁 .lock 旁路文件，不能锁配置文件本身：
        # filelock 加锁时 O_TRUNC、解锁时 unlink，直接锁会把配置清空并删掉
        with FileLock(CONFIG_FILE + ".lock", timeout=10):
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except TimeoutError:
        if PopWindow.askretrycancel("超时", "读取配置文件超时，是否重试？"):
            return load_config()
        else:
            sys.exit(1)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        # 配置内容损坏时按空配置处理，不让程序起不来
        logger.warning("读取配置文件失败，按空配置处理: %r" % (e,))
        return {}

def language_name(code: str) -> str:
    """把语言代码转成该语言自身的名称, 如zh->中文。"""
    if not code:
        return code
    try:
        loc = Locale.parse(code.replace("-", "_"))
        name = loc.get_language_name(loc)
        logger.info(f"转换语言代码 {code} 为 {name}")
        return name
    except (UnknownLocaleError, ValueError):
        return code

# ================= 状态文件与工具开关 =================

# 状态文件放在脚本同目录
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools_state.json")
logger.info(f"状态文件路径: {STATE_FILE}")

# 全局状态：{ "工具名": True/False }
_tool_switches = {}

def _load_switches():
    logger.info("加载开关状态")
    global _tool_switches
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                _tool_switches = {str(k): bool(v) for k, v in data.items()}
    except Exception:
        _tool_switches = {}

def _save_switches():
    logger.info("保存开关状态")
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(_tool_switches, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"保存开关状态失败: {e}")

def _get_fjxx():
    """判断是否开启了附加信息"""
    logger.info("判断是否开启了附加信息")
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("附加信息", False)
    except Exception as e:
        logger.error(f"判断是否开启了附加信息失败: {e}")
        return False

_load_switches()   # 启动时加载

# ================= AI 与 全局消息 =================

ai = AI()
logger.info("AI 实例化完成")

# messages.json：手写的起始对话（一般就是系统提示词/人设）。
# 用绝对路径，从任何目录启动都能找到
MESSAGES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "messages.json")
logger.info(f"消息文件路径: {MESSAGES_FILE}")

# 文件为空、缺失或全坏掉时使用的兜底内容
DEFAULT_SYSTEM = {
    "role": "system",
    "content": "你是“大肥鱼”，一条常驻本机 Windows 的胖鱼 AI 代理。你平时潜水，不主动刷存在感。",
}
logger.info(f"默认系统提示词: {DEFAULT_SYSTEM['content']}")

# 先放一份默认，真正的加载在启动时调 load_messages() 覆盖
messages = [dict(DEFAULT_SYSTEM)]
logger.info(f"默认消息: {messages}")

## 窗口引用放在模块级全局变量里
_window = None
logger.info("窗口引用已初始化")

## ================= 流式事件缓存 =================
# 一轮对话里推给前端的每个事件都记在这里。
# 为什么要记：用户流式中途切到"工具管理"页面时，index.html 整个被卸载，
# evaluate_js 推过去的事件前端根本收不到；等切回 index.html 时，
# 前端调用 get_stream_snapshot() 把这一轮的事件重放一遍，
# 回答就不会"看着断了"、也不会只剩一个占位"……"
_stream_log = {
    "active": False,   # 当前是否有流正在进行
    "events": [],      # [["content", "片段"], ["tool_start", {...}], ...]
}
logger.info("流式事件缓存已初始化")

## ================= 消息队列 =================
# 所有"要 AI 处理的内容"都先丢进这个队列：
#   - 用户在前端发的消息（可能连发好几条）
#   - 工具通过 event_bus 主动触发的事件
# 后台有一个 worker 线程一条一条取出来处理，天然保证"先发先答、后来的排队"，
# 也保证任何时刻只有一个流在往前端写，不会出现两个回答混在一起。
_msg_queue = queue.Queue()
logger.info("消息队列已初始化")

def _print(text):
    logger.info(text)
    try:
        print(text)
    except Exception:
        pass

def load_messages():
    """加载 messages.json 作为对话的起始消息（通常就是系统提示词/人设）。

    这个文件是手写的，很容易出问题，所以怎么坏都不能让程序起不来：
      - 文件不存在 / 是空的  → 用默认系统提示，并生成文件
      - JSON 语法错误        → 同上
      - 顶层只写了一个对象    → 自动包成列表
      - role 写了非法值       → 第一条按 system，其余按 user
    修正完顺手写回文件，用户下次打开看到的就是能直接跑的格式。
    """
    logger.info("加载消息文件")
    global messages

    raw = None
    try:
        with open(MESSAGES_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        logger.info("messages.json 不存在，将生成默认文件")
    except json.JSONDecodeError as e:
        # 空文件也是走到这里：Expecting value: line 1 column 1
        logger.info("messages.json 格式错误（%s），改用默认系统提示" % e)
    except Exception as e:
        logger.error(f"读取 messages.json 失败（%s），改用默认系统提示" % e)

    if isinstance(raw, dict):
        logger.info("messages.json 顶层写了一个对象，已包成列表") 
        raw = [raw]          # 顶层只写了一个对象，帮忙包成列表
    if not isinstance(raw, list):
        logger.info("messages.json 顶层写了一个列表，已包成空列表") 
        raw = []

    cleaned = []
    for item in raw:
        if not isinstance(item, dict):
            continue

        role = str(item.get("role", "")).strip()
        content = item.get("content", "")
        if not isinstance(content, str) or not content.strip():
            continue      # 空内容留着没用，跳过

        if role not in ("system", "user", "assistant"):
            # 写成 "role" 这种占位符、或者大小写不对，别让整份文件作废
            role = "system" if not cleaned else "user"
            logger.info("messages.json 第 %d 条 role 不合法，已按 %s 处理" % (len(cleaned) + 1, role))

        cleaned.append({"role": role, "content": content})

    if not cleaned:
        cleaned = [dict(DEFAULT_SYSTEM)]
        logger.info("messages.json 没有可用内容，已写入默认系统提示")

    messages = cleaned
    save_messages()       # 把修正后的结果写回去，方便用户接着手改


def save_messages():
    """保存对话历史到 messages.json。

    先写临时文件再原子替换：中途断电/崩溃也不会留下半个坏 JSON。
    """
    logger.info("保存消息文件")
    try:
        tmp = MESSAGES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(messages, f, ensure_ascii=False, indent=2)
        os.replace(tmp, MESSAGES_FILE)
        logger.info("保存到 %d 条消息" % len(messages))
    except Exception as e:
        logger.error(f"保存 messages.json 失败: %s" % e)
# ================= 核心 API 类 =================
send_pic = False
pic_base = ""

# 图片 base64 后的长度上限（32MiB）。
# base64 体积约是原始文件的 4/3，所以实际能选的图片约 24MiB。
MAX_PIC_B64_BYTES = 32 * 1024 * 1024


def show_warning(title, text):
    """弹一个「只有确定按钮」的警告框。

    为什么不用 tkinter 的 messagebox：
      select_file 是 pywebview 从 JS 那边回调过来的，跑在子线程里，
      而 tkinter 要求在创建它的线程里跑事件循环，在这种回调线程里
      创建 Tk() 很容易直接抛错 —— 表现就是"警告框根本不出现"。
      Windows 的 MessageBoxW 任何线程都能调用，也和 AI.py 里
      危险命令确认框的做法保持一致。
    """
    if sys.platform == "win32":
        try:
            MB_OK          = 0x00000000
            MB_ICONWARNING = 0x00000030
            MB_SETFOREGROUND = 0x00010000
            MB_SYSTEMMODAL   = 0x00001000   # 强制置顶，避免被主窗口盖住
            ctypes.windll.user32.MessageBoxW(
                0, text, title,
                MB_OK | MB_ICONWARNING | MB_SETFOREGROUND | MB_SYSTEMMODAL
            )
            logger.info(f"已弹出警告框: {title}")
            return True
        except Exception as e:
            logger.error(f"Windows 警告框弹出失败: {e}")

    # 非 Windows 才走 tkinter
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        # 注意：showwarning 只有一个"确定"按钮，
        # 不能传 default="no" —— Tk 会报 bad -default value，
        # 直接 TclError，窗口就永远弹不出来。
        messagebox.showwarning(title, text, parent=root)
        root.destroy()
        logger.info(f"已弹出警告框: {title}")
        return True
    except Exception as e:
        logger.error(f"tkinter 警告框弹出失败: {e}")
        return False

class Api:
    def generate_uuid(self):
        logger.info("生成 UUID")
        return str(uuid.uuid4())

    def _push(self, kind, piece):
        logger.info(f"推送事件 {kind} 到前端")
        # 【新】先记进本轮缓存，不管前端页面此刻在不在：
        #       就算用户切走了页面、evaluate_js 推不过去，事件也没丢，
        #       切回来时前端靠 get_stream_snapshot() 一次性重放。
        try:
            # user_echo 不参与重放：它已经作为用户消息存进前端历史了，
            # 如果也缓存起来，切页面回来重放会多出一条重复的用户消息
            if kind != "user_echo":
                _stream_log["events"].append([kind, piece])
        except Exception:
            logger.error("缓存事件失败")
            pass

        w = _window
        if w is None:
            return
        try:
            if not w.events.loaded.is_set():
                return
        except Exception:
            logger.error("检查事件缓存失败")
            return
        try:
            w.evaluate_js(
                "window.chatStreamChunk(%s, %s)"
                % (json.dumps(kind), json.dumps(piece))
            )
        except Exception:
            logger.error("推送事件到前端失败")
            pass

    def chat_data(self, text, local_messages, reminder_str=None):
        logger.info("开始流式输出")
        global messages
        content = ""
        # 【新】标记"正在流式输出"。
        #   注意：重放缓存（_stream_log["events"]）的清空已经挪到队列 worker 里，
        #   因为 turn_start 是在进这里之前推送的，在这里清会把那一帧也清掉
        _stream_log["active"] = True
        try:
            logger.info("开始流式输出循环")
            # 此时 local_messages 已经包含了最新的 latest_reminder
            for kind, data in ai.chat_stream(text, local_messages):
                logger.info(f"处理事件 {kind} {data}")
                if kind == "reasoning":
                    self._push("reasoning", data)
                elif kind == "content":
                    content += data
                    self._push("content", data)
                elif kind == "usage":
                    _print("用量: %s" % data)
                elif kind in ("tool_start", "tool_args_part", "tool_result"):
                    # 工具调用相关事件：原样转发给前端，前端用黄色块把它们显示出来
                    self._push(kind, data)
            
            # 【核心修复】只有请求成功，才写入全局历史，保证记忆连贯且不会污染
            if reminder_str:
                messages.append({"role": "latest_reminder", "content": reminder_str})
            messages.append({"role": "user", "content": text})
            messages.append({"role": "assistant", "content": content})
            save_messages()
            
            self._push("done", "")
        except Exception as e:
            logger.error(f"流式输出失败: %s" % e)
            self._push("error", str(e))
        finally:
            logger.info("流式输出结束")
            # 【新】流结束（成功或失败）：允许前端下次加载时判断"还在跑"还是"已经跑完"
            _stream_log["active"] = False

    def get_stream_snapshot(self):
        """页面加载后调用：取回本轮已推送的流式事件，供前端重放。

        返回 {"active": 是否还在流式输出, "events": [[kind, data], ...]}

        注意：这里故意【不清空】事件列表。
        用户可能连续切好几次页面，如果每次只取"新增部分"，那上一次取走、
        但页面已经销毁没来得及显示的内容就永远补不回来了（表现就是
        "切几次之后 AI 消息完全不显示"）。所以每次都给全量，前端重放是幂等的：
        页面上的历史里不会保存未完成的气泡，全量重放不会出现重复内容。
        真正清空交给 ack_stream_done()（前端收尾后调用）。
        """
        logger.info("获取流式输出快照")
        return {
            "active": bool(_stream_log["active"]),
            "events": list(_stream_log["events"]),
        }

    def ack_stream_done(self):
        """前端把这一轮完整显示并保存好后调用：清掉缓存，避免刷新页面时重放成重复气泡"""
        logger.info("确认流式输出完成")
        _stream_log["events"] = []
        _stream_log["active"] = False
        return True

    def get_messages(self):
        """把后端保存的完整对话历史给前端，用来"从后端数据摆气泡"。

        后端 messages 里还混着 latest_reminder、tool 调用这些内部结构，
        前端用不上，这里只挑 role + content 两种字段。
        """
        logger.info("获取消息历史")
        result = []
        try:
            for m in messages:
                if not isinstance(m, dict):
                    continue
                role = m.get("role", "")
                # latest_reminder / tool 这些不是聊天正文，跳过
                if role not in ("user", "assistant", "system"):
                    continue
                content = m.get("content", "")
                if not content:
                    continue
                result.append({"role": role, "content": content})
        except Exception:
            logger.error("获取消息历史失败，返回空列表")
            return []
        return result

    def chat(self, text):
        """前端发来一条消息：只负责入队，由后台 worker 一条条处理。

        这样用户连着发好几条也没关系：先发的先答，后面的排队等着。
        以前是"来一条就开一个线程"，两条消息几乎同时到达时会有两个流
        同时往同一个气泡里写，表现就是回答串味。
        """
        logger.info(f"入队消息: {text}")
        _msg_queue.put({"text": text, "echo": None})

    def _queue_worker(self):
        """消息队列的消费者：串行处理，任何时刻只有一个流在跑。"""
        logger.info("开始处理消息队列")
        while True:
            item = _msg_queue.get()
            try:
                text = item.get("text") or ""
                echo = item.get("echo")

                if echo:
                    # 工具主动触发的事件：先让前端把它显示成一条用户消息
                    self._push("user_echo", echo)

                # 新一轮开始：清掉上一轮的重放缓存（上一轮前端已经收尾并 ack 过了），
                # 再把 turn_start 也记进去，保证切页面回来重放时这一帧还在
                _stream_log["events"] = []

                # 通知前端"新一轮开始了"：前端据此新建占位气泡、重置流状态。
                # 用户连发多条时，靠这个事件把每一轮的开始点告诉前端
                self._push("turn_start", "")

                self._prepare_and_chat(text)

                # 一轮结束后，把当前心情推给前端。
                # 心情由 AI 调用 nood 工具修改，走和流式回答同一条推送通道，
                # 比前端轮询可靠（轮询受 pywebview 桥接就绪时序影响）。
                # 带上 enabled：工具关掉时前端要把标签一起收起来
                mood_on = ai_module.is_tool_enabled("心情工具")
                self._push("mood_update", {
                    "enabled": mood_on,
                    "mood": (ai_module._mood or "") if mood_on else "",
                    # 心情类型决定前端标签的底色（right/bland/negative）
                    "types": list(ai_module.mood_type or []) if mood_on else [],
                })
            except Exception as e:
                logger.error(f"处理消息失败: {e}")
                self._push("error", str(e))
            finally:
                logger.info(f"处理消息 {text} 完成")
                _msg_queue.task_done()

    def _prepare_and_chat(self, text):
        """把一条消息真正跑完：准备上下文 → 同步执行 chat_stream 回环。"""
        logger.info(f"准备处理消息: {text}")
        # 【修】send_pic / pic_base 是模块级全局变量。
        # 这个函数里后面要给它们赋 False/"" 来"用完即清"，
        # 不声明 global 的话，Python 会把它们当成局部变量，
        # 导致前面 `if send_pic:` 读取时报 UnboundLocalError：
        #   cannot access local variable 'send_pic' where it is not associated with a value
        global send_pic, pic_base

        # 1. 浅拷贝一份历史，绝不直接污染全局
        local_messages = list(messages)
        reminder_str = None

        # 2. 如果需要附加信息
        if _get_fjxx():
            logger.info("需要附加信息")
            # 附加信息：日期、星期、应用名称、语言
            logger.info("附加信息: 日期,星期,应用名称,语言")
            logger.info("附加信息: " + datetime.now().strftime("%Y-%m-%d") + ",")
            logger.info("附加信息: " + format_date(date.today(), format='EEEE', locale=sys_lang) + ",")
            logger.info("附加信息: App,")
            logger.info("附加信息: " + language_name(sys_lang))
            sys_lang = get_sys_lang(region=False)  # 【修复】只调用一次！解决闪黑框

            inl = ""
            inl += datetime.now().strftime("%Y-%m-%d") + ","
            inl += format_date(date.today(), format='EEEE', locale=sys_lang) + ",,App,"
            inl += language_name(sys_lang)

            reminder_str = inl
            # 放入局部变量中，保证紧挨着即将发出的 user 消息
            local_messages.append({"role": "latest_reminder", "content": inl})

        # 3. 如果这一轮带了图片：单独追加一条合法的 user 消息来承载图片。
        # 【修】之前是改 local_messages[-1]（可能是历史 assistant 或 latest_reminder），
        # 既会把图片粘到错误的消息上，role 不对还会触发 DeepSeek 的 422。
        # 这里改成独立追加一条 role=user、content 为多模态列表的消息，结构合法。
        if send_pic:
            logger.info("需要添加图片消息")
            local_messages.append({
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{pic_base}"},
                    }
                ],
            })
            # 用完即清，避免下一条没传图的消息还带着这张图
            send_pic = False
            pic_base = ""

        # 4. 同步执行：worker 本身就是后台线程，不需要再开一个
        self.chat_data(text, local_messages, reminder_str)

    def get_tool_switches(self):
        """前端加载时拉取全部开关状态"""
        logger.info("获取工具开关状态")
        return dict(_tool_switches)

    def _event_loop(self):
        """后台线程：每 2 秒看一眼事件队列，有事件就主动唤起 AI。

        这是"工具主动叫醒 AI"的实现：
          MCP 工具是独立子进程，没法直接调模型，只能往 events.jsonl 里丢事件；
          这里轮询取出来，当成一条用户消息发起一轮对话 ——
          对 AI 来说，和自己打字提问完全一样。
        """
        logger.info("开始处理事件队列")
        while True:
            time.sleep(2)
            try:
                events = event_bus.take_events()
            except Exception as e:
                logger.error(f"读取事件队列失败: {e}")
                continue

            for ev in events:
                text = (ev.get("text") or "").strip()
                if not text:
                    continue

                logger.info(f"事件入队: [{ev.get('source')}] {text[:80]}...")

                # 不直接调 chat，统一进队列：
                # 这样事件和用户消息会按到达顺序排好队，先来先处理。
                # echo=text 让前端把这条事件显示成一条用户消息
                _msg_queue.put({
                    "text": text,
                    "echo": text,
                    "source": ev.get("source"),
                })

    def get_tool_list(self):
        """工具管理页加载时调用：拿一份"当前有哪些工具"的清单。

        清单由 AI.py 现场生成（本地工具 + MCP Server + 附加信息），
        所以在 AI.py 里加本地工具、或在 mcp_servers.json 里加 MCP Server 之后，
        工具管理页刷新一下就会自动多出对应卡片，不用改 HTML。
        """
        logger.info("获取工具清单")
        try:
            return describe_tools()
        except Exception as e:
            logger.error(f"生成工具清单失败: {e}")
            return []

    def set_tool_switch(self, name, enabled):
        """前端开关变化时调用，实时更新并落盘"""
        logger.info(f"设置开关 {name} -> {enabled}")
        name = str(name)

        # MCP Server 的开关存在 mcp_servers.json 里，
        # 和本地工具共用的 tools_state.json 不是同一个文件，这里分流处理
        if name.startswith("mcp:"):
            ok = set_mcp_enabled(name[4:], bool(enabled))
            logger.info(f"MCP 开关 %s -> %s" % (name[4:], enabled))
            return ok

        _tool_switches[name] = bool(enabled)
        _save_switches()
        logger.info(f"开关 {name} -> {enabled}")
        return True
    def get_mood(self):
        """前端当前心情"""
        logger.info("获取当前心情")
        return ai_module._mood
    def get_mood_type(self):
        """前端当前心情类型"""
        logger.info("获取当前心情类型")
        return ai_module.mood_type
    def is_mood_enabled(self):
        """心情工具是否打开 —— 关着的时候前端不显示心情标签"""
        logger.info("检查心情工具是否打开")
        return ai_module.is_tool_enabled("心情工具")
    def write_log(self, msg):
        """前端调试日志落盘。

        前端没有控制台，出了问题外面完全看不到线索，
        所以给它开一个写文件的口子，排查完可以删掉。
        """
        logger.info(f"写入调试日志: {msg}")
        try:
            import time
            path = os.path.join(LOG_DIR, "debug_front.log")
            with open(path, "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception as e:
            logger.error(f"写入调试日志失败: {e}")
            return False
        return True
    def select_file(self):
        """前端选择文件，自动判断是图片还是文本，供输入框生成引用标签。

        图片：先校验大小，再转 base64，发送时作为图片内容一起走。
        文本：完整读出内容（不截断），随消息一起发给 AI ——
              只给路径的话 AI 是看不到文件内容的。
        其它二进制（exe / zip 等）：弹窗提示不支持。
        """
        logger.info("选择文件")
        global send_pic, pic_base
        path = updateFile.SelectFile()
        logger.info(f"用户选择文件: {path}")
        if not path:
            logger.info("用户取消选择文件")
            return None                 # 用户取消选择
        if not os.path.exists(path):
            logger.warning(f"用户选择的文件不存在: {path}")
            return None                 # 用户选择的文件不存在
        # filetype.guess 对识别不出的文件（txt / log 等）返回 None，
        # 直接取 .extension 会 AttributeError，后面的逻辑全都走不到，
        # 前端表现就是"选完文件没反应"。
        kind = filetype.guess(path)
        ext = (kind.extension or "").lower() if kind else ""

        # ---------- 情况一：图片 ----------
        # 先按文件头判断，识别不出来再用扩展名兜底
        if ext in ("png", "jpg", "jpeg", "gif", "webp") or \
                os.path.splitext(path)[1].lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
            logger.info(f"用户选择的文件是图片: {path}")
            # 先用原始文件大小判断，避免把几十 MB 的文件读进内存再拼成更大的 base64
            size = os.path.getsize(path)
            if size * 4 / 3 > MAX_PIC_B64_BYTES:
                logger.warning(f"图片过大已拒绝: {path}, 大小 {size} 字节")
                show_warning(
                    "图像文件超过大小",
                    "这张图片太大了（上限约 24MiB，编码后会超过 32MiB），无法上传。\n\n"
                    "请先压缩图片，或者改用文本文件。"
                )
                return None
            # 图片文件，直接编码成 base64
            pic_base = self.base64_encode(path)
            send_pic = True
            logger.info(f"图片已编码为 base64, 长度: {len(pic_base)}")
            return {"path": path, "name": os.path.basename(path), "type": "image"}

        # ---------- 情况二：文本文件 ----------
        # 自动按内容判断：不是图片就读出全部文本，随消息一起发给 AI，
        # 不再只给一个路径让 AI 自己想办法（它读不到本地文件）。
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except Exception as e:
            logger.error(f"读取文件失败: {path} | {e}")
            show_warning("读取失败", f"读不了这个文件：\n{path}\n\n{e}")
            return None

        # 二进制文件（exe/zip 等）既当不了图片也读不成文本，直接拦下，
        # 否则会把一堆乱码塞进对话框
        if b"\x00" in raw[:8192]:
            logger.warning(f"二进制文件不支持: {path}")
            show_warning(
                "不支持的文件类型",
                "这个文件不是文本也不是图片，暂时不支持：\n" + os.path.basename(path)
            )
            return None

        # 依次尝试编码，保证中文 Windows 上的 GBK 文件也能读全
        content = None
        for enc in ("utf-8", "gbk"):
            try:
                content = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if content is None:
            content = raw.decode("utf-8", errors="replace")

        logger.info(f"识别为文本文件: {path}, 共 {len(content)} 字符（完整读取，不截断）")
        return {
            "path": path,
            "name": os.path.basename(path),
            "type": "text",
            "content": content,      # 完整内容，前端会随消息一起发出
        }
    def base64_encode(self, data):
        """前端 base64 编码"""
        logger.info(f"用户选择的文件内容: {data}")
        return updateFile.BaseFile(data)
    def take_screenshot(self):
        """前端截取桌面,然后返回base信息"""
        logger.info("截取桌面")
        return updateFile.TakeScreenshot("temp\\pyautogui_raw.png")



# ================= 启动入口 =================

def _start_qq_watcher():
    """启动常驻的 QQ 消息监听进程（只有 QQAI 处于启用状态才启动）。

    为什么不能放在本进程里：
      - 监听是阻塞的死循环，塞进 UI 线程会卡死界面
      - 放进 MCP Server 也不行：MCP Server 是"用完即关"的短命子进程，
        监听在里面只能活几秒
    所以单独起一个后台进程，它只干一件事：收 QQ 消息 → 写进事件队列。
    """
    logger.info("启动 QQ 监听进程")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "qq_watcher.py")
    if not os.path.exists(script):
        logger.error(f"QQ 监听进程脚本不存在: {script}")
        return None

    # 看 mcp_servers.json：QQAI 没启用就不用浪费一个进程去连 NapCat
    try:
        cfg = MCPConfig.load().get("QQAI")
        if not cfg or not cfg.get("enabled", True):
            return None
    except Exception as e:
        logger.error(f"读取 mcp_servers.json 失败: {e}")
        return None

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # Windows 下不弹黑框
    try:
        proc = subprocess.Popen(
            [sys.executable, script],
            cwd=os.path.dirname(script),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        logger.info("QQ 监听已启动 (pid=%s)" % proc.pid)
        return proc
    except Exception as e:
        logger.error(f"QQ 监听启动失败: {e}")
        return None

logger.save()
if __name__ == '__main__':
    logger.info("进入主程序")
    # 先加载 messages.json（手写的系统提示词/人设），坏了会自动兜底
    load_messages()
    logger.info("加载 messages.json 完成")
    api = Api()
    logger.info("创建 API 实例")
    # 消息队列 worker：先发先答，后面的排队等
    threading.Thread(target=api._queue_worker, daemon=True).start()
    logger.info("启动队列 worker 线程")
    # 事件轮询线程：工具往 events.jsonl 里丢事件，这里把它放进同一个队列
    threading.Thread(target=api._event_loop, daemon=True).start()
    logger.info("启动事件轮询线程")
    # QQ 消息监听进程（常驻），收到私聊会写事件队列")
    qq_proc = _start_qq_watcher()
    logger.info("启动 QQ 监听进程")
    window = webview.create_window('图片展示', 'index.html', js_api=api)
    logger.info("创建窗口")
    _window = window
    logger.save()
    try:
        webview.start(http_server=True,http_port=8013,private_mode=False)
        
    finally:
        # 窗口关掉时顺手结束监听进程，避免下次启动出现两个监听（重复事件）
        if qq_proc is not None:
            logger.info("结束 QQ 监听进程")
            try:
                qq_proc.terminate()
                logger.info("QQ 监听进程已终止")
            except Exception as e:
                logger.error(f"QQ 监听进程终止失败: {e}")
        logger.save()