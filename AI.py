import openai
import os
import sys
import json
import subprocess
import asyncio

# kern_sandbox 在 Windows 上 import 阶段就会崩溃（源码里用了 signal.SIGBUS，Windows 没有这个信号）
# 所以做保护：能导入就用沙箱，导不进来就降级为普通 subprocess

import kern_sandbox as kern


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
            "description": "在Windows上执行命令并返回输出结果",   # 模型靠这段描述判断何时调用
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
    }
}


# ---------- 自定义工具的实际执行函数 ----------
def run_cmd(command: str) -> str:
    """执行 Windows cmd 命令，返回输出文本。

    注意：
      - 返回值必须是字符串，因为结果要作为 role=tool 的消息内容塞回模型
      - 输出截断到 2000 字符，防止超长输出爆掉上下文
      - encoding="utf-8" + errors="replace"：避免中文乱码直接抛异常
    """
    # kern_sandbox 在 Windows 上用不了时，退回普通 subprocess 执行
    if kern is None:
        try:
            p = subprocess.run(
                command, capture_output=True, text=True, shell=True,
                timeout=30, encoding="utf-8", errors="replace"
            )
            result = (p.stdout or "") + (p.stderr or "")
            return result[:2000] if result else "(命令执行完成，无输出)"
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


# ---------- 工具名 → 本地函数 的分发表 ----------
# 模型返回 tool_calls 时，靠 name 在这里查处理函数
TOOL_HANDLERS = {
    "run_cmd": run_cmd,
    "read_file": read_file,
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
            schemas.append({
                "type": "function",
                "function": {
                    "name": f"{self.name}__{t.name}",   # 加前缀，如 weather__get_weather
                    "description": t.description or "",
                    "parameters": t.inputSchema or {"type": "object", "properties": {}}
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
            if enabled and name in TOOL_MAP:    # 开关打开且在注册表里
                schemas.append(TOOL_MAP[name])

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


class AI:
    def __init__(self, api_key=None, base_url="https://api.deepseek.com",
                 model="deepseek-flash", messages=None):
        # 没传 api_key 就先读环境变量，再退回硬编码 key
        if api_key is None:
            api_key = os.getenv("DEEPSEEK_API_KEY")
            if not api_key:
                api_key = "sk-d7610998647549f9b7bacb1e24d1a55f"
        self.model = model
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

    def chat_stream(self, text, messages=None, max_tool_rounds=3):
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
            max_tool_rounds 限制最多回环几轮，防止模型无限调工具
        """
        if messages is None:
            messages = []

        # 把本轮用户消息拼进 payload；messages 前面通常带系统提示词和历史
        payload = messages + [{"role": "user", "content": text}]

        # 一次性拿到全部工具 schema（本地 + MCP）
        schemas, all_handlers = load_all_tools()
        tools = schemas or None

        for round_idx in range(max_tool_rounds + 1):
            # ---------- 发起一轮流式请求 ----------
            stream = self.client.chat.completions.create(
                model=self.model,
                reasoning_effort="high",
                temperature=0.5,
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

            for chunk in stream:
                # usage 块可能出现在最后，且可能没有 choices
                if chunk.usage:
                    yield "usage", chunk.usage
                if not chunk.choices:
                    continue

                delta = chunk.choices[0].delta

                # ---- 1. 思考过程流 ----
                reasoning = getattr(delta, "reasoning_content", None)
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
                            yield "tool_start", {"index": idx, "arguments_partial": ""}

                        buf = tc_buffer[idx]

                        # id 一般只在第一个碎片里出现
                        if tc_delta.id:
                            buf["id"] = tc_delta.id

                        # 工具名一般只在第二个碎片里出现
                        if tc_delta.function and tc_delta.function.name:
                            buf["name"] = tc_delta.function.name

                        # 参数 JSON 是逐字符/逐段到来的，累加
                        if tc_delta.function and tc_delta.function.arguments:
                            buf["arguments"] += tc_delta.function.arguments
                            yield "tool_args_part", {
                                "index": idx,
                                "chunk": tc_delta.function.arguments
                            }

            # ---------- 本轮 stream 结束，判断有没有工具要执行 ----------
            if not tc_buffer:
                # 没有工具调用 → 回复已经流完，整个对话结束
                return

            # 把碎片拼成标准的 tool_calls 结构（OpenAI 格式）
            tool_calls_list = []
            for idx in sorted(tc_buffer):
                b = tc_buffer[idx]
                tool_calls_list.append({
                    "id": b["id"] or f"call_{idx}",     # id 缺失时兜底生成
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

                # 通知前端工具执行结果
                yield "tool_result", {"name": name, "result": result}

                # 工具结果塞回 messages，role 必须是 tool，tool_call_id 必须与调用对应
                payload.append({
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    # 接口要求 content 必须是字符串；工具若返回 dict 就序列化成 JSON 文本
                    "content": result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                })

            # 循环自动进入下一轮：带着工具结果重新 stream，让模型组织最终回答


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
