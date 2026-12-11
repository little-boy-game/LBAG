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
import uuid
import json
from AI import AI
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
messages = [
    {"role": "system", "content": "你是一个专业的助手"},
]

# 窗口引用放在模块级全局变量里
_window = None

def _print(text):
    try:
        print(text)
    except Exception:
        pass

# ================= 核心 API 类 =================

class Api:
    def generate_uuid(self):
        return str(uuid.uuid4())

    def _push(self, kind, piece):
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
            
            # 【核心修复】只有请求成功，才写入全局历史，保证记忆连贯且不会污染
            if reminder_str:
                messages.append({"role": "latest_reminder", "content": reminder_str})
            messages.append({"role": "user", "content": text})
            messages.append({"role": "assistant", "content": content})
            
            self._push("done", "")
        except Exception as e:
            self._push("error", str(e))

    def chat(self, text):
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
            
        # 3. 启动后台线程，把局部历史传进去
        threading.Thread(target=self.chat_data, args=(text, local_messages, reminder_str), daemon=True).start()

    def get_tool_switches(self):
        """前端加载时拉取全部开关状态"""
        return dict(_tool_switches)

    def set_tool_switch(self, name, enabled):
        """前端开关变化时调用，实时更新并落盘"""
        _tool_switches[str(name)] = bool(enabled)
        _save_switches()
        _print("开关 %s -> %s" % (name, enabled))
        return True

# ================= 启动入口 =================

if __name__ == '__main__':
    api = Api()
    window = webview.create_window('图片展示', 'index.html', js_api=api)
    _window = window
    webview.start(http_server=True)