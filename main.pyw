import sys

# Windows 控制台默认 GBK(936)，print 含 emoji 的文本会抛 UnicodeEncodeError。
# 这里用 ctypes 直接改当前控制台的代码页，不要用 os.system("chcp ...")——那会新开一个 cmd 进程，导致启动时闪一下黑窗。
try:
    import ctypes
    ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    ctypes.windll.kernel32.SetConsoleCP(65001)
except Exception:
    pass      # 没有控制台（pythonw 双击启动）或非 Windows 时直接跳过

if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None:
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import webview
import random
import string
import threading
import uuid
import json
from AI import AI
ai = AI()
messages = [
    {"role": "system", "content": "你是一个专业的助手"},
]


def _print(text):
    """控制台编码不可控时，打印失败也不能影响主流程"""
    try:
        print(text)
    except Exception:
        pass



# 1. 定义一个 API 类，用于暴露给前端 JavaScript 调用的 Python 方法
class Api:
    def __init__(self):
        self.window = None      # 由 __main__ 里的 create_window 注入，用于往页面推数据

    def generate_uuid(self):
        """前端点击按钮时，调用此方法生成 UUID"""
        
        return str(uuid.uuid4())

    def _push(self, kind, piece):
        """把流式分片推给前端；窗口未创建或页面已关闭时静默忽略"""
        if self.window is None:
            return
        try:
            # json.dumps 负责转义引号/换行/emoji，拼出来的才是合法 JS 字面量
            self.window.evaluate_js(
                "window.chatStreamChunk(%s, %s)" % (json.dumps(kind), json.dumps(piece))
            )
        except Exception:
            pass

    def chat_data(self, text):
        global ai
        content = ""
        try:
            # chat_stream 内部会自己把 text 作为 user 消息拼进 messages，
            # 所以这里不能再往全局 messages 里 append，否则同一个问题会发两遍
            for kind, data in ai.chat_stream(text, messages):
                if kind == "reasoning":
                    self._push("reasoning", data)      # 思考过程，前端可选择显示
                elif kind == "content":
                    content += data
                    self._push("content", data)        # 正文逐字推给前端
                elif kind == "usage":
                    _print("用量: %s" % data)
            messages.append({"role": "user", "content": text})
            messages.append({"role": "assistant", "content": content})
            self._push("done", "")
        except Exception as e:
            self._push("error", str(e))

    def chat(self, text):
        # args=(text,) 必须带逗号：args=(text) 只是字符串，不是元组
        threading.Thread(target=self.chat_data, args=(text,), daemon=True).start()






# 2. 定义前端 HTML 和 JavaScript 代码
html_code = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <title>Web 控件交互演示</title>
    <style>
        body { font-family: Arial, sans-serif; text-align: center; margin-top: 50px; }
        button { padding: 10px 20px; font-size: 16px; cursor: pointer; margin: 10px; }
        #result { margin-top: 20px; color: blue; font-weight: bold; }
    </style>
</head>
<body>

    <h2>Python + Web 交互演示</h2>
    
    <!-- 按钮 1：调用 Python 生成 UUID -->
    <button onclick="getUUID()">点击生成 UUID</button>
    
    <!-- 按钮 2：发送数据给 Python 并接收返回值 -->
    <input type="text" id="inputText" placeholder="输入点内容...">
    <button onclick="sendToPython()">发送给 Python</button>

    <div id="result">等待操作...</div>

    <script>
        // 前端调用 Python 的 generate_uuid 方法
        function getUUID() {
            window.pywebview.api.generate_uuid().then(function(response) {
                document.getElementById('result').innerText = "生成的 UUID: " + response;
            });
        }

        // 前端调用 Python 的 process_data 方法，并传递参数
        function sendToPython() {
            var text = document.getElementById('inputText').value;
            window.pywebview.api.process_data(text).then(function(response) {
                document.getElementById('result').innerText = response;
            });
        }
    </script>
</body>
</html>
"""

if __name__ == '__main__':
    # 3. 实例化 API 类
    api = Api()
    
    # 4. 创建窗口
    # js_api=api 是关键，它将 Python 的方法暴露给了前端的 window.pywebview.api
    window = webview.create_window('图片展示', 'index.html', js_api=api)
    api.window = window        # 让 Api 能通过 evaluate_js 主动往页面推流式分片
    
    # 5. 启动应用
    webview.start(http_server=True)