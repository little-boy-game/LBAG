"""防封守卫（只保留延迟和冷却，不做条数上限）。

现在只做两件事：
    1. 全局随机延迟 0.6~3 秒 —— 模拟真人打字前的停顿
    2. 同一会话冷却 3~45 秒 —— 同一个人/同一个群不会秒回

分钟的、小时的、每天的条数上限已经去掉：
    那些会直接"拒绝发送"，AI 想回消息时被硬拦，体验很差。
    如果以后要加回来，在 wait_or_reject 里加一段判断即可。

为什么状态要落盘：
    QQAI.py 是个 MCP Server，AI 每调一次工具都是新启动一个进程，
    内存里的计数器活不过一次调用。必须写文件，重启程序也不会清零。
"""

import json
import os
import random
import time

# 状态文件放在 tools/ 目录下，和 QQAI.py 同级
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rate_state.json")

# =============================================================
# 可调参数
# =============================================================
DELAY_MIN = 0.6           # 全局随机延迟下限（秒）：模拟真人打字前的停顿
DELAY_MAX = 3.0           # 全局随机延迟上限（秒）
COOLDOWN_MIN = 3          # 同一会话两条消息的最小间隔（秒）
COOLDOWN_MAX = 45         # 同一会话两条消息的最大间隔（秒），超过就直接拒发

# 停顿随文本长度增加：字越多，"打字"耗时越久
# 按每秒 15 个字的输入速度折算，再叠加前面的基础停顿
#   50 字  → 约 3.3 秒
#   100 字 → 约 6.7 秒
#   400 字 → 约 26.7 秒
#   700 字以上 → 封顶 30 秒（再长也不至于让人以为卡死）
CHARS_PER_SECOND = 15     # 每秒"打"多少字
LENGTH_WAIT_MAX = 30.0    # 文本长度带来的额外等待上限（秒）

PEER_KEEP = 3600          # 会话记录保留多久（秒），一小时足够算冷却了


def _length_wait(text):
    """按文本长度算额外要等多久（秒），封顶 LENGTH_WAIT_MAX。"""
    if not text:
        return 0.0
    return min(len(text) / float(CHARS_PER_SECOND), LENGTH_WAIT_MAX)


def _load():
    """读状态文件。文件不存在、损坏、格式不对，一律当空状态处理，不能因此发不出消息。"""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}

    peers = data.get("peers")
    if not isinstance(peers, dict):
        peers = {}

    # 只保留时间戳列表，防止旧版本留下的怪数据把后面代码搞崩
    clean_peers = {}
    for key, hist in peers.items():
        if isinstance(hist, list):
            clean_peers[key] = [t for t in hist if isinstance(t, (int, float))]
    return {"peers": clean_peers}


def _save(data):
    """原子写回：先写临时文件再替换，避免写一半被读到半截 JSON。"""
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, STATE_FILE)


def _acquire_lock(timeout=10):
    """抢一个文件锁。

    多个 MCP 进程可能同时发消息，不加锁的话两个进程会读到同一份状态、
    各自以为还没到冷却时间，一起发出去 —— 冷却就白做了。
    """
    lock_path = STATE_FILE + ".lock"
    start = time.time()
    while time.time() - start < timeout:
        try:
            # O_EXCL：文件已存在就失败，这就是锁的语义
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return lock_path
        except FileExistsError:
            time.sleep(0.05)
        except Exception:
            return None
    # 等超时了就不锁了，宁可少一层保护，也不能把消息卡死
    return None


def _release_lock(lock_path):
    if not lock_path:
        return
    try:
        os.remove(lock_path)
    except Exception:
        pass


def _clean(data, now):
    """把过期的历史记录清掉，防止状态文件无限膨胀。"""
    for key in list(data["peers"]):
        kept = [t for t in data["peers"][key] if now - t < PEER_KEEP]
        if kept:
            data["peers"][key] = kept
        else:
            del data["peers"][key]


def wait_or_reject(peer_key, text=""):
    """发送前调用。已经等够时间就返回 None，被冷却拦下就返回一句给 AI 看的原因。

    peer_key —— 会话标识，私聊用 "private:QQ号"，群聊用 "group:群号"
    text     —— 要发送的文本，长度会影响停顿时间（越长等越久）
    """
    total_wait = 0.0
    lock = _acquire_lock()

    try:
        now = time.time()
        data = _load()
        _clean(data, now)

        # ---------- 1. 会话冷却：这里不是拒绝，而是等一等 ----------
        peer_hist = data["peers"].get(peer_key, [])
        if peer_hist:
            gap = now - max(peer_hist)
            need = random.uniform(COOLDOWN_MIN, COOLDOWN_MAX)
            if gap < need:
                wait = need - gap
                # 需要等太久说明刚刚刷过，直接拒掉，不要卡住 AI 几十秒
                if wait > COOLDOWN_MAX:
                    return "发送被拦下：这个会话刚发过，冷却还要 %.0f 秒。" % wait
                total_wait += wait

        # ---------- 2. 全局随机延迟：模拟真人停顿，文本越长等越久 ----------
        # 冷却不跟着文本长度变：它防的是"刷屏"，跟这条消息多长没关系
        total_wait += random.uniform(DELAY_MIN, DELAY_MAX)   # 基础停顿
        total_wait += _length_wait(text)                     # 打字耗时

        # ---------- 3. 记一笔（按"预计发送时刻"记，避免并发进程各等各的） ----------
        data["peers"].setdefault(peer_key, []).append(now + total_wait)
        _save(data)

    finally:
        # 先把锁放掉再去 sleep：sleep 期间不该占着锁，否则别的进程全卡在门口
        _release_lock(lock)

    if total_wait > 0:
        time.sleep(total_wait)

    return None
