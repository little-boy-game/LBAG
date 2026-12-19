"""QQ（NapCat）MCP Server：查好友 / 查群 / 发私聊。

【注意】QQ 消息监听不在这里，而是在 tools/qq_watcher.py。
    MCP Server 是"用完即关"的短命进程：AI.py 每次列工具清单才临时启动它，
    拉完清单立刻关掉。所以监听（需要常驻）必须放在独立的 qq_watcher.py 里。

【踩过的坑，不要改回去】
1. MCP Server 通过 stdin/stdout 收发 JSON-RPC，stdout 是"协议通道"。
   任何 print() 写到 stdout 都会插进协议流里，父进程解析失败 → "AI 连不上 QQ"。
   所以日志一律写 stderr。
2. NapCatClient 必须 async with 进入上下文才真正建立 WebSocket 连接，
   直接 new 一个实例就调 API，会报 "Client not connected"。
3. 所有 NapCat 的 API 都是协程，必须 await。
4. NapCat 的发送接口只接受关键字参数：send_private_msg(user_id=..., message=...)，
   位置传参会直接 TypeError。
"""

import asyncio
import os
import sys

# 把 tools 目录和项目根目录都放进搜索路径：
#   tools 目录 —— 为了 import rate_guard（同目录）
#   项目根     —— 为了 import event_bus
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcp.server.mcpserver import MCPServer
from napcat import NapCatClient

# 防封限流守卫：所有发送动作都要先过它
# （随机延迟 / 会话冷却 / 分钟限流 / 小时日上限，状态落盘，重启不清零）
from rate_guard import wait_or_reject

# NapCat 的"正向 WebSocket"地址和 token（在 NapCat 的配置里能看到）
WS_URL = "ws://127.0.0.1:30011"
TOKEN = "xGjCMf-QEG6isHBK"

# 服务名会显示在工具管理页（MCP：QQAI）
server = MCPServer("QQAI", version="1.0.0")


def _log(msg):
    """日志只能写 stderr：stdout 是 MCP 的协议通道，写了一定出事"""
    print("[QQAI] " + str(msg), file=sys.stderr, flush=True)


def _new_client():
    """每次操作都用独立连接，避免多个工具调用抢同一个连接"""
    return NapCatClient(ws_url=WS_URL, token=TOKEN)


def _extract_text(message):
    """把 NapCat 的消息段转成纯文本，给 AI 看。

    NapCat 上报的消息可能有两种形态：
      1. 纯字符串：     "你好"
      2. 消息段数组：   [{"type": "text", "data": {"text": "你好"}},
                        {"type": "image", "data": {...}}]
    直接丢 JSON 给模型既费 token 又难读，所以图片/表情这些
    统一换成 [图片] [表情] 这样的占位符。
    """
    if isinstance(message, str):
        return message
    if not isinstance(message, list):
        return str(message or "")

    parts = []
    for seg in message:
        # 有些实现会混进裸字符串
        if isinstance(seg, str):
            parts.append(seg)
            continue

        seg_type = seg.get("type", "") if isinstance(seg, dict) else ""
        data = seg.get("data") or {} if isinstance(seg, dict) else {}

        if seg_type == "text":
            parts.append(data.get("text", ""))
        elif seg_type == "image":
            parts.append("[图片]")
        elif seg_type == "face":
            parts.append("[表情]")
        elif seg_type == "at":
            parts.append("@%s" % data.get("qq", ""))
        elif seg_type == "record":
            parts.append("[语音]")
        elif seg_type == "video":
            parts.append("[视频]")
        elif seg_type == "file":
            parts.append("[文件]")
        elif seg_type:
            parts.append("[%s]" % seg_type)

    return "".join(parts)


def _format_history(result, who):
    """把聊天记录接口的返回整理成"昵称: 内容"的纯文本。

    NapCat 的返回有两种形态，都要兼容：
        1. 直接给：      {"messages": [ {...} ]}
        2. 包一层 data： {"status": "ok", "data": {"messages": [ {...} ]}}
    """
    # 调用失败时接口可能返回 None，先兜底，避免 .get 崩掉
    result = result or {}

    messages = result.get("messages")
    if messages is None:
        data = result.get("data") or {}
        messages = data.get("messages") or []

    if not messages:
        # 没数据时把接口给的错误信息透出来，方便判断是"真没记录"还是"报错"
        reason = result.get("message") or result.get("wording") or ""
        return "%s没有取到聊天记录%s" % (who, ("：" + reason) if reason else "")

    lines = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        sender = m.get("sender") or {}
        # 群消息里优先用群名片，私聊没有名片就用昵称
        name = (sender.get("card") or sender.get("nickname")
                or sender.get("user_id") or "?")
        lines.append("%s: %s" % (name, _extract_text(m.get("message"))))

    return "%s的最近 %d 条消息：\n%s" % (who, len(lines), "\n".join(lines))


@server.tool()
async def get_user_list() -> str:
    """获取 QQ 好友列表，每行一个，格式：QQ号: 昵称 (备注: xxx)"""
    try:
        async with _new_client() as client:
            friends = await client.get_friend_list()
    except Exception as e:
        return "获取好友列表失败: %s" % e

    # 返回值可能是 dict 列表，也可能是对象列表，两种都兼容
    lines = []
    for f in friends or []:
        def pick(key):
            return f.get(key, "") if isinstance(f, dict) else getattr(f, key, "")

        lines.append("%s: %s (备注: %s)" % (
            pick("user_id"), pick("nickname"), pick("remark")
        ))

    return "\n".join(lines) if lines else "好友列表为空"


@server.tool()
async def send_private_message(user_id: str, message: str) -> str:
    """给指定好友发私聊消息。

    user_id —— QQ 号，例如 "123456789"
    message —— 要发送的文本内容
    """
    # 防封第一关：随机延迟 + 会话冷却。
    # 把 message 一起传进去，文本越长停顿越久（模拟打字耗时）。
    # wait_or_reject 是同步阻塞的（要 sleep），丢到线程里跑，别把事件循环卡住
    blocked = await asyncio.to_thread(
        wait_or_reject, "private:%s" % user_id, message)
    if blocked:
        return blocked

    try:
        # NapCat 的接口只吃关键字参数
        async with _new_client() as client:
            await client.send_private_msg(user_id=int(user_id), message=message)
    except Exception as e:
        return "发送消息失败: %s" % e
    return "已发送给 %s: %s" % (user_id, message)


@server.tool()
async def handle_friend_request(user_id: str, flag: str, approve: bool = True,
                                remark: str = "") -> str:
    """同意或拒绝一条 QQ 好友申请。

    user_id —— 申请人的 QQ 号
    flag    —— 好友申请事件里带过来的标识，必须原样传回，不要改动
    approve —— true 同意，false 拒绝
    remark  —— 同意时给对方设置的备注名，可留空
    """
    # 有些模型会把布尔值写成字符串 "false"，
    # 这里纠正一下，避免把"拒绝"当成"同意"执行
    if isinstance(approve, str):
        approve = approve.strip().lower() in ("true", "1", "yes", "y", "是")

    try:
        async with _new_client() as client:
            await client.set_friend_add_request(
                flag=flag, approve=bool(approve), remark=remark or ""
            )
    except Exception as e:
        return "处理好友申请失败: %s" % e

    return "已%s %s 的好友申请" % ("同意" if approve else "拒绝", user_id)


@server.tool()
async def get_all_groups() -> str:
    """获取 QQ 所有群聊列表，每行一个，格式：群号: 群名"""
    try:
        async with _new_client() as client:
            groups = await client.get_group_list()
    except Exception as e:
        return "获取群聊列表失败: %s" % e

    lines = []
    for g in groups or []:
        def pick(key):
            return g.get(key, "") if isinstance(g, dict) else getattr(g, key, "")

        lines.append("%s: %s" % (pick("group_id"), pick("group_name")))

    return "\n".join(lines) if lines else "群聊列表为空"

@server.tool()
async def reset_remark(user_id: int, remark: str = "") -> str:
    """重置指定好友的备注为指定值
    Args:
        user_id: 好友的 QQ 号
        remark: 要设置的备注名
    """
    try:
        async with _new_client() as client:
            # napcat 的方法签名全是 (self, **kwargs)，只能传关键字参数，
            # 传位置参数会直接抛 TypeError
            result = await client.set_friend_remark(user_id=str(user_id), remark=remark or "")
    except Exception as e:
        return f"设置好友备注失败（异常）: {e}"

    if (result or {}).get("status") == "ok":
        return f"已将好友 {user_id} 的备注设置为「{remark}」"
    else:
        result = result or {}
        return f"设置好友备注失败: {result.get('message') or result.get('wording') or '未知错误'}"

@server.tool()
async def remove_friend(user_id: int) -> str:
    """删除指定好友
    Args:
        user_id: 好友的 QQ 号
    """
    try:
        async with _new_client() as client:
            # 注意：napcat 里删好友的方法叫 delete_friend，
            # 写成 remove_friend 会走 __getattr__ 的兜底逻辑然后报错
            await client.delete_friend(user_id=str(user_id))
    except Exception as e:
        return f"删除好友 {user_id} 失败: {e}"
    return f"已删除好友 {user_id}"

@server.tool()
async def get_friend_history(user_id: int) -> str:
    """获取指定好友的聊天记录
    Args:
        user_id: 好友的 QQ 号
    """
    try:
        async with _new_client() as client:
            # 【重要】不要传 message_seq！
            # 实测：不传这个参数才会返回 count 条完整记录；
            # 一旦传了（无论是最新消息的 msgId 还是 real_seq），
            # NapCat 只会返回 1 条，而且可能跑去拿别人的消息。
            result = await client.get_friend_msg_history(
                user_id=str(user_id), count=20)
    except Exception as e:
        return f"获取好友 {user_id} 的聊天记录失败: {e}"

    return _format_history(result, f"好友 {user_id} ")

@server.tool()
async def send_group_message(group_id: str, message: str) -> str:
    """给指定群聊发消息。

    group_id —— 群号，例如 "123456789"
    message —— 要发送的文本内容
    """
    # 防封第一关：随机延迟 + 会话冷却。
    # 把 message 一起传进去，文本越长停顿越久（模拟打字耗时）。
    # wait_or_reject 是同步阻塞的（要 sleep），丢到线程里跑，别把事件循环卡住
    blocked = await asyncio.to_thread(
        wait_or_reject, "group:%s" % group_id, message)
    if blocked:
        return blocked

    try:
        async with _new_client() as client:
            await client.send_group_msg(group_id=str(group_id), message=message)
    except Exception as e:
        return "发送消息失败: %s" % e
    return "已发送给 %s: %s" % (group_id, message)

@server.tool()
async def get_group_history(group_id: str) -> str:
    """获取指定群聊的聊天记录
    Args:
        group_id: 群聊的 QQ 号
    """
    try:
        async with _new_client() as client:
            # 同 get_friend_history：不要传 message_seq，
            # 传了只会拿到 1 条
            result = await client.get_group_msg_history(
                group_id=str(group_id), count=20)
    except Exception as e:
        return f"获取群聊 {group_id} 的聊天记录失败: {e}"
    return _format_history(result, f"群 {group_id} ")


if __name__ == "__main__":
    # 默认 stdio 传输：AI.py 用 stdio_client 启动本文件并和它对话
    server.run()
