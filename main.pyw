import os
import sys

# Windows 控制台默认 GBK(936)，print 含 emoji 的文本会抛 UnicodeEncodeError
os.system("chcp 65001 >nul")
if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None:
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import webview
import random
import string
import uuid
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
    def generate_uuid(self):
        """前端点击按钮时，调用此方法生成 UUID"""
        
        return str(uuid.uuid4())

    def process_data(self, text):
        """接收前端传来的数据，处理后返回"""
        _print(f"🐍 Python 接收到前端数据: {text}")
        # 这里可以执行你的业务逻辑，比如存入数据库、操作文件等
        return f"🐍 Python 处理完毕: {text[::-1]}" # 示例：将字符串反转返回
    
    def chat(self,text):
        global ai
        messages.append({"role": "user", "content": text})

        c = ai.chat(messages)
        
        messages.append({"role": "assistant", "content": c})
        _print(c)
        """前端点击按钮时，调用此方法与 AI 交互"""
        return c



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
    
    # 5. 启动应用
    webview.start(http_server=True)