"""常驻的 QQ 消息监听器（独立后台进程，不是 MCP Server）。

为什么必须单独一个文件：
    MCP Server 是"短命"的 —— AI.py 每次列工具清单时会临时启动它，
    拉完工具立刻关闭子进程。所以监听逻辑塞在 MCP Server 里只能活几秒，
    永远等不到 QQ 消息。

    这个脚本由 main.pyw 启动一次，然后一直跑：
        收到 QQ 私聊 / 好友申请 → 写进 event_bus（events.jsonl）
        → main.pyw 每 2 秒轮询到 → 当成一条用户消息唤起 AI

【注意】只能有一个 listen() 循环。
    async for event in client 是死循环，asyncio.run(listen()) 永不返回，
    写在它后面的任何代码都不会执行。所有事件类型都在这一个循环里分支处理。

排查问题看同目录的 qq_watcher.log：父进程把 stdout 丢进黑洞了，
只有日志文件能看到它到底有没有连上、有没有收到消息。
"""

import asyncio
import os
import re
import sys
import time

# 把项目根目录加进 sys.path，才能 import 到 event_bus
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from napcat import (
    NapCatClient,
    PrivateMessageEvent,
    GroupMessageEvent,
    FriendRequestEvent,   # 好友申请（有人加你）
)
from event_bus import push_event

# NapCat 的"正向 WebSocket"地址和 token（在 NapCat 的配置里能看到）
WS_URL = "ws://127.0.0.1:30011"
TOKEN = "xGjCMf-QEG6isHBK"

# 群消息有两种情况：
#   1. 有人 @ 机器人 → 一定推送（这是主场景）
#   2. 没有人 @ → 默认不推，群聊消息量太大，每条都叫醒 AI 会刷屏也烧 token
# 想让 AI 看到全部群消息，把下面改成 True（不建议，很容易被刷爆）
WATCH_GROUP = False

# 机器人自己的 QQ 号。
# NapCat 的每个事件都带 self_id，第一次收到事件时记下来，
# 之后用它判断群消息里"是不是在 @ 我"。
_SELF = {"qq": ""}

# 日志文件，方便排查"为什么没唤起"。统一放项目下的 logs/ 目录
LOG_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "qq_watcher.log"
)
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

# =============================================================
# 日志组件
# -------------------------------------------------------------
# 和 main.pyw 一样用 GreatLogger，日志写到项目下的 logs/qq_watcher.log。
# 用 "alw"（追加）而不是 main.pyw 的 "beh"：本进程是常驻的，但随时可能被
# 父进程 terminate() 杀掉，内存里没 save 的日志会一起消失，追加写才保得住。
# try/except 兜底：日志库不可用也不能让监听器起不来。
# =============================================================
try:
    from GreatLogger import Logger as log
    logger = log(method="alw", logname=LOG_FILE, lang="zh")
except Exception:
    class _NoLogger:
        """日志不可用时的空实现，保证 logger.xxx() 不会抛错"""
        def info(self, msg): pass
        def warning(self, msg): pass
        def error(self, msg): pass
        def debug(self, msg): pass

    logger = _NoLogger()


def _at_me(event) -> bool:
    """判断这条群消息有没有 @ 机器人本人。

    两种方式都查一遍，因为不同 NapCat 版本给的数据不完全一样：
      1. message 字段是消息段列表 → 找 type=at 且 qq 等于机器人 QQ
      2. raw_message 里是 CQ 码文本 → 直接找 [CQ:at,qq=机器人QQ]

    注意 @全体成员 的 qq 是 "all"，这里不认 ——
    否则群里一发公告就把 AI 叫醒，几秒钟能烧掉一堆 token。
    """
    me = _SELF["qq"]
    if not me:
        return False   # 还不知道自己是谁，没法判断

    # 方式 1：消息段
    for seg in (getattr(event, "message", None) or []):
        if isinstance(seg, dict) and seg.get("type") == "at":
            qq = str((seg.get("data") or {}).get("qq", ""))
            if qq == me:
                return True

    # 方式 2：CQ 码文本
    raw = getattr(event, "raw_message", "") or ""
    return ("[CQ:at,qq=%s]" % me) in raw


def _strip_at(raw: str) -> str:
    """把消息里的 @ 码去掉，只留人说的话。

    raw_message 长这样："[CQ:at,qq=123456] 你好"，
    直接把 CQ 码丢给 AI 既难读又费 token。
    """
    return re.sub(r"\[CQ:at,qq=\d+\]\s*", "", raw or "").strip()


def _log(msg):
    """日志同时写 stdout 和 qq_watcher.log。

    父进程用 DEVNULL 接住了 stdout，所以出问题时只能靠这个文件排查。
    真正落盘交给 GreatLogger（和 main.pyw 一致），时间戳由它补，
    这里只在 stdout 那行前保留一个时刻，方便肉眼对照。
    """
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)
    logger.info(msg)


async def listen():
    """连上 NapCat，持续收消息并写入事件队列（唯一的监听循环）"""
    client = NapCatClient(ws_url=WS_URL, token=TOKEN)

    # 必须进上下文才真正建立连接
    async with client:
        _log("已连接 NapCat，开始监听消息")

        async for event in client:
            # 单个事件处理出错不能把整个监听循环带崩，
            # 否则后面所有消息都收不到了
            try:
                # 每个事件都带 self_id（机器人自己的 QQ），第一次见到就记下来，
                # 后面判断"群里有没有 @ 我"全靠它
                sid = str(getattr(event, "self_id", "") or "")
                if sid and not _SELF["qq"]:
                    _SELF["qq"] = sid
                    _log("识别到机器人 QQ: %s" % sid)

                if isinstance(event, PrivateMessageEvent):
                    sender = getattr(event, "sender", None)
                    nickname = getattr(sender, "nickname", "未知") if sender else "未知"
                    user_id = getattr(sender, "user_id", "") if sender else ""
                    msg = getattr(event, "raw_message", "") or ""

                    _log("私聊 %s(%s): %s" % (nickname, user_id, msg))

                    # 事件文本要写清"发生了什么 + 该怎么做"，
                    # AI 才知道这是要它判断并可能回复的消息
                    push_event(
                        "【QQ私聊】%s(%s) 给你发消息：%s\n"
                        "如果需要回复，请调用工具 send_private_message，"
                        "user_id 填 %s，message 填你要说的话。"
                        % (nickname, user_id, msg, user_id),
                        source="QQAI",
                        qq=str(user_id),
                    )

                elif isinstance(event, FriendRequestEvent):
                    # 好友申请：和私聊是两类事件，不单独判断就永远进不来
                    user_id = getattr(event, "user_id", "")
                    comment = getattr(event, "comment", "") or ""   # 对方填的验证消息
                    flag = getattr(event, "flag", "")               # 处理申请要用，必须原样传回

                    _log("好友申请 %s: %s" % (user_id, comment))

                    push_event(
                        "【QQ好友申请】%s 申请加你为好友，验证消息：%s\n"
                        "flag=%s\n"
                        "如需处理，请调用工具 handle_friend_request："
                        "user_id 填 %s，flag 原样传回，approve 填 true（同意）或 false（拒绝）。"
                        % (user_id, comment or "（无）", flag, user_id),
                        source="QQAI",
                        qq=str(user_id),
                        flag=flag,
                    )

                elif isinstance(event, GroupMessageEvent):
                    sender = getattr(event, "sender", None)
                    user_id = str(getattr(sender, "user_id", "") or "") if sender else ""
                    nickname = getattr(sender, "nickname", "未知") if sender else "未知"
                    group_id = str(getattr(event, "group_id", "") or "")
                    raw = getattr(event, "raw_message", "") or ""

                    # 机器人自己发的消息直接跳过，否则它自己说话也会触发自己，
                    # 一个回一个，能无限循环刷屏
                    if user_id and user_id == _SELF["qq"]:
                        pass

                    elif _at_me(event):
                        # 有人在群里 @ 机器人 → 唤起 AI
                        text = _strip_at(raw)
                        _log("群聊@我 群%s %s: %s" % (group_id, nickname, text))

                        push_event(
                            "【QQ群聊@我】群 %s 里 %s(%s) 艾特你，说：%s\n"
                            "如果需要回复，请调用工具 send_group_message，"
                            "group_id 填 %s，message 填你要说的话。"
                            % (group_id, nickname, user_id,
                               text or "（只艾特了你，没有其他内容）", group_id),
                            source="QQAI",
                            group=group_id,
                        )

                    elif WATCH_GROUP:
                        # 没有 @ 但开了全量监听
                        push_event(
                            "【QQ群聊】群%s 里 %s 说：%s" % (group_id, nickname, raw),
                            source="QQAI",
                            group=group_id,
                        )

            except Exception as e:
                _log("处理事件出错（已忽略，继续监听）: %s" % e)


def main():
    """外层循环负责断线重连"""
    # 每次启动清空旧日志，方便只看本次运行的情况
    try:
        open(LOG_FILE, "w", encoding="utf-8").close()
    except Exception:
        pass

    while True:
        try:
            asyncio.run(listen())
            _log("监听循环意外结束")
        except Exception as e:
            _log("监听断开，5 秒后重连: %s" % e)
        time.sleep(5)


if __name__ == "__main__":
    main()
