# 添加自定义 MCP 工具 · 教程

本文讲怎么给 LBAG 加一个"自己写的工具"。全程只要三步：**写一个 Python 脚本 → 在 `mcp_servers.json` 里登记 → 在工具管理页打开开关**。

---

## 零、先搞清楚 MCP 在 LBAG 里是怎么跑的

MCP（Model Context Protocol）把"工具"做成一个**独立的小程序（MCP Server）**，主程序用标准输入输出（stdio）跟它说话：

```
LBAG 主进程  --启动子进程-->  server.py
             --stdio 发 JSON-RPC-->  tools/list   拿工具清单
             --stdio 发 JSON-RPC-->  tools/call   真正执行
```

有三个特点必须先记住，后面所有坑都跟它们有关：

1. **每次调用都新起一个进程，用完就关**。不是常驻服务。
2. **stdout 是协议通道**。任何 `print()` 写到 stdout 都会污染协议流，主程序直接解析失败。
3. **子进程的工作目录不确定**。启动时不指定 cwd，相对路径不可靠，一律用绝对路径。

对应实现见 [AI.py](file:///d:/wedo/电脑/项目/LBAG/AI.py#L720-L806) 的 `MCPClient` 类。

---

## 一、写 MCP Server 脚本

新建文件夹 `tools/customTool/你的工具名/`，在里面放一个 `server.py`。

下面这份代码可以直接复制，改掉三个「改这里」的地方就能跑：

```python
# -*- coding: utf-8 -*-
"""
自定义 MCP 工具示例（最小可运行版）

运行方式：不是手动运行，而是由 LBAG 在需要时自动启动。
启动命令写在项目根目录的 mcp_servers.json 里。
"""

import os
import sys

# 把本项目根目录加入搜索路径。
# 原因：本文件在 tools/customTool/xxx/ 下面，若要用项目里的模块（如 event_bus），
# 不加上这行会 import 失败。
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

# 官方 mcp SDK 提供的服务端基类（类名就叫 MCPServer）
from mcp.server.mcpserver import MCPServer


def _log(msg):
    """日志必须写到 stderr。

    stdout 是 MCP 的 JSON-RPC 协议通道，往里 print 任何东西都会让
    主进程解析失败，表现为"这个工具连不上"。
    """
    print("[demo] " + str(msg), file=sys.stderr, flush=True)


# ============ 改这里 ①：服务名 ============
# 这个名字会出现在工具管理页上（显示成 "MCP：demo"）。
# 同时它也是工具名前缀：最终模型看到的名字是 "demo__get_time"。
# 建议：纯英文小写、不要含 __、不要含空格和中文。
server = MCPServer("demo", version="1.0.0")


# ============ 改这里 ②：写工具函数 ============
@server.tool()
async def get_time() -> str:
    """获取当前日期和时间。

    返回值说明（这里写的说明会原样给模型看，模型靠它判断什么时候调用）：
    格式为 "2026-12-17 21:30:00"。
    """
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@server.tool()
async def add_numbers(a: float, b: float) -> str:
    """把两个数字相加。

    Args:
        a: 第一个数字
        b: 第二个数字
    """
    return str(a + b)


# ============ 改这里 ③：启动 ============
if __name__ == "__main__":
    # run() 默认走 stdio，正好对应 LBAG 的启动方式，不要改成 HTTP
    server.run()
```

### 函数是怎么变成"工具"的

| 你写的 | 变成什么 |
|---|---|
| `@server.tool()` 装饰器 | 声明"这是一个工具" |
| 函数名 `add_numbers` | 工具名 → 模型看到的是 `demo__add_numbers` |
| 函数签名 `a: float, b: float` | 参数 schema（`a`、`b` 都是必填数字） |
| 函数 docstring 第一段 | 工具描述（模型靠它决定调不调用） |
| 函数返回值 `-> str` | **必须是字符串** |
| `async def` | 推荐异步；写成同步 `def` 也能跑 |

---

## 二、登记到 mcp_servers.json

打开项目根目录的 [mcp_servers.json](file:///d:/wedo/电脑/项目/LBAG/mcp_servers.json)，在 `servers` 下面加一项：

```json
{
  "servers": {
    "QQAI": {
      "command": "C:/python/python.exe",
      "args": ["d:/wedo/电脑/项目/LBAG/tools/QQAI/QQAI.py"],
      "enabled": false,
      "description": "通过 NapCat 操作 QQ"
    },
    "demo": {
      "command": "C:/python/python.exe",
      "args": ["d:/wedo/电脑/项目/LBAG/tools/customTool/demo/server.py"],
      "enabled": true,
      "description": "示例工具：获取时间、两数相加"
    }
  }
}
```

字段说明：

| 字段 | 必填 | 说明 |
|---|---|---|
| `command` | ✅ | 启动用的解释器。**用绝对路径**，比如 `C:/python/python.exe`。写 `python` 也行，但 PATH 里有多个 Python 时容易起错版本 |
| `args` | ✅ | 脚本路径列表。**必须绝对路径**，因为子进程的工作目录不确定 |
| `enabled` | ✅ | 是否启用。为 `false` 时连清单都不会去拉 |
| `description` | ❌ | 手写简介，会显示在工具管理页卡片最上方。不写也能用 |

注意两点：

- 路径里用**正斜杠 `/`** 或双反斜杠 `\\`。单个 `\` 在 JSON 里是转义字符，会报格式错误。
- 改完保存即可，**不用重启主程序**（工具清单是每次刷新页面时现场生成的）。

---

## 三、打开开关并验证

1. 打开 LBAG，进「工具管理」页。
2. 应该多出一张卡片，标题是 **MCP：demo**。
3. 卡片描述里会自动列出：

   ```
   示例工具：获取时间、两数相加
   共 2 个工具：
     • get_time —— 获取当前日期和时间。…
     • add_numbers —— 把两个数字相加。
   启动命令：C:/python/python.exe d:/.../server.py
   ```

   能看到工具名，说明子进程启动成功、协议握手正常。
4. 打开开关（会写回 `mcp_servers.json` 的 `enabled`）。
5. 在聊天里问一句"现在几点"，模型应该会调用 `demo__get_time`。

### 看不到卡片 / 拉取失败怎么办

卡片描述里会直接写失败原因，常见的是：

| 现象 | 原因 |
|---|---|
| 卡片根本没出现 | `mcp_servers.json` 的 JSON 格式错了（多半是路径里用了单个 `\`） |
| `工具清单拉取失败：...` | 脚本启动就崩了。把 `command` + `args` 拼成一行，在 CMD 里手动跑一遍，看报什么错 |
| 卡片里写「这个 Server 没有提供任何工具」 | 函数没加 `@server.tool()`，或者函数写在 `if __name__` 里面了 |
| `ModuleNotFoundError: No module named 'xxx'` | 依赖没装。到对应 Python 下执行 `python -m pip install xxx` |
| 工具能列出但调用报错 | 看 `logs/` 下的日志；也可以手动跑脚本，异常会打到 stderr |

手动自测命令（在 CMD 里跑，能正常启动就说明脚本没问题）：

```bat
C:/python/python.exe "d:/wedo/电脑/项目/LBAG/tools/customTool/demo/server.py"
```

它会停在那里等输入（等 JSON-RPC），按 `Ctrl+C` 退出。**不报错就是成功**。

---

## 四、六个必踩的坑

### 1. 绝对不要在 stdout 里 print

```python
print("调试信息")                       # ❌ 协议流被污染，工具直接连不上
print("调试信息", file=sys.stderr)      # ✅ 日志一律走 stderr
```

`sys.stdout` 干别的事也不行（比如 `logging` 默认输出到 stdout，要改到 stderr）。

### 2. 路径一律用绝对路径

子进程被启动时没有指定工作目录，`open("data/x.json")` 这种相对路径可能指向任何地方。

推荐在脚本里用 `__file__` 自己算：

```python
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "data.json")   # 永远指向脚本旁边
```

### 3. 返回值必须是字符串

LBAG 只会提取 MCP 返回内容里 `type == "text"` 的部分（见 [AI.py](file:///d:/wedo/电脑/项目/LBAG/AI.py#L800-L806)）。图片、资源等其他类型会被丢弃或强转成字符串截断。

```python
return {"ok": True}          # ❌ 拿到的是 "{'ok': True}" 这种难看的 repr
return "成功"                 # ✅ 想要结构就自己 json.dumps 成字符串
```

### 4. 工具是一次性的，别存内存状态

每次调用都是全新进程，上次调用留下的全局变量**不存在**。要做"记住上次的值"，只能落到文件或数据库里。

同理，**不要在这里做常驻监听**（比如监听 QQ 消息）。那种需求要单独写一个长期运行的脚本，参考 [tools/qq_watcher.py](file:///d:/wedo/电脑/项目/LBAG/tools/qq_watcher.py)。

### 5. 名字冲突

模型看到的工具名是 `服务名__函数名`。所以：

- 服务名不要含 `__`，否则前后缀切分会有歧义；
- 不同 server 之间工具名可以重复，因为前缀不同；
- 同一个 server 内部函数名不能重复。

### 6. 每次调用都有启动开销

列清单要起一次进程，每次调用工具又要起一次。所以工具函数本身要尽量快，别在里面做几秒钟的重初始化（比如加载大模型）。工具管理页首次打开会慢一两秒，这是正常的。

---

## 五、进阶写法

### 参数类型怎么标注

MCP 会按类型注解自动生成 JSON Schema：

```python
@server.tool()
async def search(keyword: str, limit: int = 10, exact: bool = False) -> str:
    """按关键词搜索。

    Args:
        keyword: 搜索词
        limit: 最多返回几条，默认 10
        exact: 是否精确匹配
    """
    ...
```

- `str` / `int` / `float` / `bool` → 对应 JSON 类型
- 有默认值的参数 → 非必填
- `list[str]` → 字符串数组
- 带 `Args:` 的 docstring → 参数说明会一起给模型

### 一个工具想返回多段内容

直接拼字符串即可：

```python
return "\n".join(lines)
```

### 需要读项目里的配置

MCP Server 是独立进程，不能直接 import 主程序的运行时状态，但可以读文件：

```python
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG = os.path.join(PROJECT_ROOT, "mcp_servers.json")
```

---

## 六、参考实现

项目里已经有一个完整的 MCP Server 可以对照着看：

[tools/QQAI/QQAI.py](file:///d:/wedo/电脑/项目/LBAG/tools/QQAI/QQAI.py)

它演示了这些场景，值得抄：异步调用外部客户端、把复杂返回值整理成人能读的文本、参数类型纠正（模型有时把 `false` 传成字符串 `"false"`）、以及文件开头那段"踩过的坑"注释。

---

## 七、和"本地工具"的区别

LBAG 有两套加工具的方式，别搞混：

| | 本地工具（TOOL_MAP） | MCP 工具（本文） |
|---|---|---|
| 写在哪 | 直接写在 `AI.py` 里 | 独立文件夹 + 独立脚本 |
| 怎么注册 | `TOOL_MAP` 加 schema，`TOOL_HANDLERS` 加函数 | `mcp_servers.json` 加一项 |
| 开关存在 | `tools_state.json` | `mcp_servers.json` 的 `enabled` |
| 独立性 | 和主程序同生共死 | 独立进程，崩了不影响主程序 |
| 适合什么 | 轻量、需要访问主程序内部状态的工具 | 需要独立依赖、可能崩、可以单独复用的工具 |

如果只是加个几十行的简单函数，用本地工具更省事；一旦要装第三方包、或者不放心它把主程序搞崩，就走 MCP。
