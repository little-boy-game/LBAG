import openai
import os
import sys

class AI:
    def __init__(self,api_key=None,base_url="https://api.deepseek.com",model="deepseek-flash",messages=[{"role": "system", "content": "你是一个专业的AI助手，叫LittleAI"}]):
        if api_key is None:
            api_key=os.getenv("DEEPSEEK_API_KEY")
            if not api_key:
                raise ValueError("DEEPSEEK_API_KEY 环境变量未设置")
        self.model = model
        self.client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,)
        self.messages = messages
            
            
            
    def chat(self,text,giveAll=False):
        response = self.client.chat.completions.create(
            model=self.model,
            reasoning_effort="high",
            temperature=0.5,
            messages= text,
            tools=[
                {"type": "deepseek_web_search", "name": "deepseek_web_search"},
                {"type": "deepseek_read_url", "name": "deepseek_read_url"}
                ],
            extra_body={"thinking": {"type": "enabled"}},
            )
        if giveAll:
            return response
        else:
            return response.choices[0].message.content

    def chat_stream(self,text,messages=[]):
        """流式输出：逐段产出 (kind, data)，kind 为 reasoning / content / usage。"""
        messages = messages + [{"role": "user", "content": text}]
        stream = self.client.chat.completions.create(
            model=self.model,
            reasoning_effort="high",
            temperature=0.5,
            messages=messages,
            tools=[
                {"type": "deepseek_web_search", "name": "deepseek_web_search"},
                {"type": "deepseek_read_url", "name": "deepseek_read_url"}
                ],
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
    