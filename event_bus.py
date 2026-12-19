"""通用事件总线：让工具能"主动叫醒 AI"。

背景：
    MCP 是单向的 —— AI 调工具，工具把结果返回给 AI。
    工具（独立子进程）没法反过来戳模型的接口。

解决办法：
    工具往 events.jsonl 里丢一条事件，主程序 main.pyw 每 2 秒轮询一次，
    把取到的事件当成一条"用户消息"发起一轮对话。
    对 AI 来说，这和自己打字提问没有区别。

为什么用文件而不是内存队列：
    MCP Server 是独立子进程，内存不共享；文件是最简单可靠的跨进程通道。

文件格式：
    每行一个 JSON（jsonl），追加写入，主程序读完即删。
    {"id": "...", "ts": 1733..., "source": "QQAI", "text": "要发给 AI 的内容"}

工具侧怎么用：
    from event_bus import push_event
    push_event("【QQ私聊】小明: 在吗", source="QQAI")

    MCP Server 是独立进程，import 前要把项目根目录加进 sys.path：
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""

import json
import os
import time
import uuid

# 日志用法和 main.pyw 一致（GreatLogger），统一放项目下的 logs/ 目录。
# 这里用 "alw"（追加）而不是 "beh"：本模块会被 QQ 监听、MCP 工具这些
# 独立子进程 import，进程退出时内存里的日志就没了，必须即时落盘。
from GreatLogger import Logger as log

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logger = log(
    method="alw",
    logname=os.path.join(LOG_DIR, "event_bus.log"),
    lang="zh",
)

# 事件队列文件，放在项目根目录，和 main.pyw 同级
EVENT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "events.jsonl")


def push_event(text, source="tool", **extra):
    """工具侧调用：把一条事件写进队列，返回事件 id。

    text   —— 将来原样发给 AI 的内容，写成一句自然语言最合适
    source —— 事件来源，方便在日志里区分是哪个工具触发的
    extra  —— 其它想带上的字段（比如 QQ 号、消息 id），会一起存进 JSON
    """
    event = {
        "id": uuid.uuid4().hex,
        "ts": time.time(),
        "source": str(source),
        "text": str(text),
    }
    event.update(extra)

    # 追加一行 JSON。单行小写入在 Windows 上也是原子的，
    # 多个工具进程同时写不会互相截断
    with open(EVENT_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
    logger.info("写入事件 source=%s id=%s 内容长度=%d" % (source, event["id"], len(event["text"])))
    return event["id"]


def take_events():
    """主程序侧调用：取出全部事件并把队列清空。

    先读后删：万一读取过程中有工具正在追加，最多丢掉后面那一条，
    不会把已读到的内容重复处理。
    """
    if not os.path.exists(EVENT_FILE):
        return []

    events = []
    try:
        with open(EVENT_FILE, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    # 半行/坏行直接跳过，不影响其它事件
                    logger.warning("事件队列里有坏行，已跳过: %s" % line[:80])
    except OSError as e:
        logger.error("读取事件队列失败: %s" % e)
        return []

    try:
        os.remove(EVENT_FILE)
    except OSError:
        # 删不掉就清空内容，避免下次重复处理
        try:
            open(EVENT_FILE, "w", encoding="utf-8").close()
        except OSError:
            pass

    if events:
        logger.info("取出事件 %d 条" % len(events))
    return events
