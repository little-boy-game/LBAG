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


def language_name(code: str) -> str:
    """把语言代码转成该语言自身的名称, 如zh->中文。"""
    if not code:
        return code
    try:
        loc = Locale.parse(code.replace("-", "_"))
        return loc.get_language_name(loc)
    except (UnknownLocaleError, ValueError):
        return code

# ================= 状态文件与工具开关 =================

# 状态文件放在脚本同目录
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools_state.json")

# 全局状态：{ "工具名": True/False }
_tool_switches = {}

def _load_switches():
    global _tool_switches
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                _tool_switches = {str(k): bool(v) for k, v in data.items()}
    except Exception:
        _tool_switches = {}

def _save_switches():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(_tool_switches, f, ensure_ascii=False, indent=2)
    except Exception as e:
        _print("保存开关状态失败: %s" % e)

def _get_fjxx():
    """判断是否开启了附加信息"""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("附加信息", False)
    except Exception:
        return False

_load_switches()   # 启动时加载

# ================= AI 与 全局消息 =================

ai = AI()

# messages.json：手写的起始对话（一般就是系统提示词/人设）。
# 用绝对路径，从任何目录启动都能找到
MESSAGES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "messages.json")

# 文件为空、缺失或全坏掉时使用的兜底内容
DEFAULT_SYSTEM = {
    "role": "system",
    "content": "你是“大肥鱼”，一条常驻本机 Windows 的胖鱼 AI 代理。你平时潜水，不主动刷存在感。",
}

# 先放一份默认，真正的加载在启动时调 load_messages() 覆盖
messages = [dict(DEFAULT_SYSTEM)]

# 窗口引用放在模块级全局变量里
_window = None

# ================= 流式事件缓存 =================
# 一轮对话里推给前端的每个事件都记在这里。
# 为什么要记：用户流式中途切到"工具管理"页面时，index.html 整个被卸载，
# evaluate_js 推过去的事件前端根本收不到；等切回 index.html 时，
# 前端调用 get_stream_snapshot() 把这一轮的事件重放一遍，
# 回答就不会"看着断了"、也不会只剩一个占位"……"
_stream_log = {
    "active": False,   # 当前是否有流正在进行
    "events": [],      # [["content", "片段"], ["tool_start", {...}], ...]
}

# ================= 消息队列 =================
# 所有"要 AI 处理的内容"都先丢进这个队列：
#   - 用户在前端发的消息（可能连发好几条）
#   - 工具通过 event_bus 主动触发的事件
# 后台有一个 worker 线程一条一条取出来处理，天然保证"先发先答、后来的排队"，
# 也保证任何时刻只有一个流在往前端写，不会出现两个回答混在一起。
_msg_queue = queue.Queue()

def _print(text):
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
    global messages

    raw = None
    try:
        with open(MESSAGES_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        _print("messages.json 不存在，将生成默认文件")
    except json.JSONDecodeError as e:
        # 空文件也是走到这里：Expecting value: line 1 column 1
        _print("messages.json 格式错误（%s），改用默认系统提示" % e)
    except Exception as e:
        _print("读取 messages.json 失败（%s），改用默认系统提示" % e)

    if isinstance(raw, dict):
        raw = [raw]          # 顶层只写了一个对象，帮忙包成列表
    if not isinstance(raw, list):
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
            _print("messages.json 第 %d 条 role 不合法，已按 %s 处理" % (len(cleaned) + 1, role))

        cleaned.append({"role": role, "content": content})

    if not cleaned:
        cleaned = [dict(DEFAULT_SYSTEM)]
        _print("messages.json 没有可用内容，已写入默认系统提示")

    messages = cleaned
    save_messages()       # 把修正后的结果写回去，方便用户接着手改


def save_messages():
    """保存对话历史到 messages.json。

    先写临时文件再原子替换：中途断电/崩溃也不会留下半个坏 JSON。
    """
    try:
        tmp = MESSAGES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(messages, f, ensure_ascii=False, indent=2)
        os.replace(tmp, MESSAGES_FILE)
        _print("保存到 %d 条消息" % len(messages))
    except Exception as e:
        _print("保存 messages.json 失败: %s" % e)
# ================= 核心 API 类 =================

class Api:
    def generate_uuid(self):
        return str(uuid.uuid4())

    def _push(self, kind, piece):
        # 【新】先记进本轮缓存，不管前端页面此刻在不在：
        #       就算用户切走了页面、evaluate_js 推不过去，事件也没丢，
        #       切回来时前端靠 get_stream_snapshot() 一次性重放。
        try:
            # user_echo 不参与重放：它已经作为用户消息存进前端历史了，
            # 如果也缓存起来，切页面回来重放会多出一条重复的用户消息
            if kind != "user_echo":
                _stream_log["events"].append([kind, piece])
        except Exception:
            pass

        w = _window
        if w is None:
            return
        try:
            if not w.events.loaded.is_set():
                return
        except Exception:
            return
        try:
            w.evaluate_js(
                "window.chatStreamChunk(%s, %s)"
                % (json.dumps(kind), json.dumps(piece))
            )
        except Exception:
            pass

    def chat_data(self, text, local_messages, reminder_str=None):
        global messages
        content = ""
        # 【新】标记"正在流式输出"。
        #   注意：重放缓存（_stream_log["events"]）的清空已经挪到队列 worker 里，
        #   因为 turn_start 是在进这里之前推送的，在这里清会把那一帧也清掉
        _stream_log["active"] = True
        try:
            # 此时 local_messages 已经包含了最新的 latest_reminder
            for kind, data in ai.chat_stream(text, local_messages):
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
            self._push("error", str(e))
        finally:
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
        return {
            "active": bool(_stream_log["active"]),
            "events": list(_stream_log["events"]),
        }

    def ack_stream_done(self):
        """前端把这一轮完整显示并保存好后调用：清掉缓存，避免刷新页面时重放成重复气泡"""
        _stream_log["events"] = []
        _stream_log["active"] = False
        return True

    def get_messages(self):
        """把后端保存的完整对话历史给前端，用来"从后端数据摆气泡"。

        后端 messages 里还混着 latest_reminder、tool 调用这些内部结构，
        前端用不上，这里只挑 role + content 两种字段。
        """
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
            return []
        return result

    def chat(self, text):
        """前端发来一条消息：只负责入队，由后台 worker 一条条处理。

        这样用户连着发好几条也没关系：先发的先答，后面的排队等着。
        以前是"来一条就开一个线程"，两条消息几乎同时到达时会有两个流
        同时往同一个气泡里写，表现就是回答串味。
        """
        _msg_queue.put({"text": text, "echo": None})

    def _queue_worker(self):
        """消息队列的消费者：串行处理，任何时刻只有一个流在跑。"""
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
                _print("处理消息失败: %s" % e)
                self._push("error", str(e))
            finally:
                _msg_queue.task_done()

    def _prepare_and_chat(self, text):
        """把一条消息真正跑完：准备上下文 → 同步执行 chat_stream 回环。"""
        # 1. 浅拷贝一份历史，绝不直接污染全局
        local_messages = list(messages) 
        reminder_str = None
        
        # 2. 如果需要附加信息
        if _get_fjxx():
            sys_lang = get_sys_lang(region=False)  # 【修复】只调用一次！解决闪黑框
            
            inl = ""
            inl += datetime.now().strftime("%Y-%m-%d") + ","
            inl += format_date(date.today(), format='EEEE', locale=sys_lang) + ",,App,"
            inl += language_name(sys_lang)
            
            reminder_str = inl
            # 放入局部变量中，保证紧挨着即将发出的 user 消息
            local_messages.append({"role": "latest_reminder", "content": inl})
            
        # 3. 同步执行：worker 本身就是后台线程，不需要再开一个
        self.chat_data(text, local_messages, reminder_str)

    def get_tool_switches(self):
        """前端加载时拉取全部开关状态"""
        return dict(_tool_switches)

    def _event_loop(self):
        """后台线程：每 2 秒看一眼事件队列，有事件就主动唤起 AI。

        这是"工具主动叫醒 AI"的实现：
          MCP 工具是独立子进程，没法直接调模型，只能往 events.jsonl 里丢事件；
          这里轮询取出来，当成一条用户消息发起一轮对话 ——
          对 AI 来说，和自己打字提问完全一样。
        """
        while True:
            time.sleep(2)
            try:
                events = event_bus.take_events()
            except Exception as e:
                _print("读取事件队列失败: %s" % e)
                continue

            for ev in events:
                text = (ev.get("text") or "").strip()
                if not text:
                    continue

                _print("事件入队: [%s] %s" % (ev.get("source"), text[:80]))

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
        try:
            return describe_tools()
        except Exception as e:
            _print("生成工具清单失败: %s" % e)
            return []

    def set_tool_switch(self, name, enabled):
        """前端开关变化时调用，实时更新并落盘"""
        name = str(name)

        # MCP Server 的开关存在 mcp_servers.json 里，
        # 和本地工具共用的 tools_state.json 不是同一个文件，这里分流处理
        if name.startswith("mcp:"):
            ok = set_mcp_enabled(name[4:], bool(enabled))
            _print("MCP 开关 %s -> %s" % (name[4:], enabled))
            return ok

        _tool_switches[name] = bool(enabled)
        _save_switches()
        _print("开关 %s -> %s" % (name, enabled))
        return True
    def get_mood(self):
        """前端当前心情"""
        return ai_module._mood
    def get_mood_type(self):
        """前端当前心情类型"""
        return ai_module.mood_type
    def is_mood_enabled(self):
        """心情工具是否打开 —— 关着的时候前端不显示心情标签"""
        return ai_module.is_tool_enabled("心情工具")
    def write_log(self, msg):
        """前端调试日志落盘。

        前端没有控制台，出了问题外面完全看不到线索，
        所以给它开一个写文件的口子，排查完可以删掉。
        """
        try:
            import time
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug_front.log")
            with open(path, "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception:
            pass
        return True



# ================= 启动入口 =================

def _start_qq_watcher():
    """启动常驻的 QQ 消息监听进程（只有 QQAI 处于启用状态才启动）。

    为什么不能放在本进程里：
      - 监听是阻塞的死循环，塞进 UI 线程会卡死界面
      - 放进 MCP Server 也不行：MCP Server 是"用完即关"的短命子进程，
        监听在里面只能活几秒
    所以单独起一个后台进程，它只干一件事：收 QQ 消息 → 写进事件队列。
    """
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "qq_watcher.py")
    if not os.path.exists(script):
        return None

    # 看 mcp_servers.json：QQAI 没启用就不用浪费一个进程去连 NapCat
    try:
        cfg = MCPConfig.load().get("QQAI")
        if not cfg or not cfg.get("enabled", True):
            return None
    except Exception:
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
        _print("QQ 监听已启动 (pid=%s)" % proc.pid)
        return proc
    except Exception as e:
        _print("QQ 监听启动失败: %s" % e)
        return None


if __name__ == '__main__':
    # 先加载 messages.json（手写的系统提示词/人设），坏了会自动兜底
    load_messages()
    api = Api()
    # 消息队列 worker：先发先答，后面的排队等
    threading.Thread(target=api._queue_worker, daemon=True).start()
    # 事件轮询线程：工具往 events.jsonl 里丢事件，这里把它放进同一个队列
    threading.Thread(target=api._event_loop, daemon=True).start()
    # QQ 消息监听进程（常驻），收到私聊会写事件队列
    qq_proc = _start_qq_watcher()
    window = webview.create_window('图片展示', 'index.html', js_api=api)
    _window = window
    try:
        webview.start(http_server=True)
    finally:
        # 窗口关掉时顺手结束监听进程，避免下次启动出现两个监听（重复事件）
        if qq_proc is not None:
            try:
                qq_proc.terminate()
            except Exception:
                pass