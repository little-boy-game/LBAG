import openai
import os
import sys
import json

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools_state.json")

def _safe_print(text):
    try:
        print(text)
    except Exception:
        pass
TOOL_MAP = {
    "联网搜索":{"type": "deepseek_web_search", "name": "deepseek_web_search"},
    "阅读链接":{"type": "deepseek_read_url", "name": "deepseek_read_url"}
}

def load_enabled_tools():
    """读取 tools_state.json，返回启用工具的 schema 列表。文件缺失/损坏时返回空列表。"""
    state = {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)          # ← json.load，不是 dump
        if not isinstance(state, dict):
            state = {}
    except FileNotFoundError:
        state = {}
    except Exception as e:
        _safe_print("读取 tools_state.json 失败: %s" % e)
        state = {}

    tools = []
    for name, enabled in state.items():
        if enabled and name in TOOL_MAP:  # ← 不在映射里的 key 直接跳过
            tools.append(TOOL_MAP[name])
    return tools

class AI:
    def __init__(self,api_key=None,base_url="https://api.deepseek.com",model="deepseek-flash",messages=None):
        if api_key is None:
            api_key=os.getenv("DEEPSEEK_API_KEY")
            if not api_key:
                api_key="sk-d7610998647549f9b7bacb1e24d1a55f"
        self.model = model
        self.client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,)
        self.messages = messages if messages is not None else [
            {"role": "system", "content": "你是一个专业的AI助手，叫LittleAI"}
        ]
            
            
            
    def chat(self,text,giveAll=False):
        tools = load_enabled_tools() or None
        response = self.client.chat.completions.create(
            model=self.model,
            reasoning_effort="high",
            temperature=0.5,
            messages= text,
            tools=tools,
            extra_body={"thinking": {"type": "enabled"}},
            )
        if giveAll:
            return response
        else:
            return response.choices[0].message.content

    def chat_stream(self,text,messages=None):
        """流式输出：逐段产出 (kind, data)，kind 为 reasoning / content / usage。"""
        if messages is None:
            messages = []
        payload_messages = messages + [{"role": "user", "content": text}]
        tools = load_enabled_tools() or None
        stream = self.client.chat.completions.create(
            model=self.model,
            reasoning_effort="high",
            temperature=0.5,
            messages=payload_messages,
            tools=tools,
            extra_body={"thinking": {"type": "enabled"}},
            stream=True,
            stream_options={"include_usage": True}   # 流式下默认不给 usage，要显式要
            )
        for chunk in stream:
            if chunk.usage:
                yield "usage", chunk.usage
            if not chunk.choices:      # 最后那个只带 usage 的块没有 choices
                continue
            delta = chunk.choices[0].delta
            reasoning = getattr(delta, "reasoning_content", None)
            if reasoning:
                yield "reasoning", reasoning
            if delta.content:
                yield "content", delta.content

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
    