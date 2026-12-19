from tkinter import Tk, filedialog
import base64
import os
import ctypes
import pyautogui

# 日志用法和 main.pyw 一致（GreatLogger），统一放项目下的 logs/ 目录。
# 用 "alw"（追加）而不是 "beh"：这里只被主程序 import，
# 但选文件/截图都是用户点一下发生一次，丢了就查不到现场。
from GreatLogger import Logger as log

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logger = log(
    method="alw",
    logname=os.path.join(LOG_DIR, "updatefile.log"),
    lang="zh",
)

def enable_dpi_awareness():
    # Win10 1607+ 推荐：Per-Monitor V2，兼容多显示器不同缩放
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    # 旧版 Win8.1/Win10 回退方案
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    # Win7/Win8 保底方案
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

enable_dpi_awareness()  # 必须在程序最前面调用


# 【修】不要在模块加载时只建一个 root：原来第一次调用后 root.destroy() 了，
# 第二次再调 filedialog 时 Tk 实例已经不存在，直接抛异常 → 选择框弹不出来。
# 改成每次调用都新建一个 root（用完即销毁），保证反复点上传都能用。
def SelectFile():
    """选择文件
    输出：文件路径，空字符串表示用户取消选择"""
    logger.info("打开文件选择框")
    # 每次新建一个隐藏的 Tk 主窗口，供 filedialog 依附
    root = Tk()
    root.withdraw()          # 隐藏那个多余的空白主窗口（关键）
    try:
        path = filedialog.askopenfilename(
            title="请选择文件",
            # 【修】filetypes 每个元素必须是 (名称, 扩展名模式) 的 2 元组，
            # 多个扩展名要放进同一个字符串、用空格分隔。
            # 原来写成 ("文本文件", "*.txt", "*.md", ...) 一堆元素，
            # Tk 会把后面所有扩展名拼成一个非法 pattern，直接 TclError 弹不出框。
            filetypes=[
                ("文本文件", "*.txt *.md *.json *.py *.html *.css *.js *.sql *.xml *.ini *.cfg *.log"),
                ("图片文件", "*.png *.jpg *.jpeg *.gif *.webp"),
                # 类型由后端按文件内容自动判断，这里不过滤扩展名，
                # 免得 .yaml / .csv 这类没列出来的文本文件根本选不了
                ("所有文件", "*.*"),
            ],
        )
    except Exception as e:
        # 【重要】弹框失败必须留痕：前端只会显示"没反应"，
        # 真正的原因（TclError 之类）只有日志里看得到
        logger.error("文件选择框弹出失败: %s" % e)
        raise
    finally:
        # 不管选没选、有没有报错，都把这个临时 root 销毁，
        # 避免下一次调用时残留旧实例
        root.destroy()
    if path:
        logger.info("已选择文件: %s" % path)
        return path
    else:
        logger.info("用户取消了文件选择")
        return ""
    
def BaseFile(path : str):
    """base64 加密文件
    输出：base64 加密后的文件内容"""
    out = ""
    try:
        with open(path, "rb") as f:
            out = base64.b64encode(f.read()).decode("utf-8")
    except Exception as e:
        # 原来这里是裸 except: pass，出了问题完全没线索
        logger.error("读取文件并转 base64 失败: %s | 路径: %s" % (e, path))
    return out

def TakeScreenshot(path : str):
    """截取桌面截图
    输出：截取后的文件内容"""
    logger.info("开始截图, 保存到: %s" % path)
    # 目标目录可能不存在（比如 temp\ ），先建好再保存，
    # 否则 Pillow 会直接抛 FileNotFoundError，截图功能整条挂掉
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    img = pyautogui.screenshot()
    img.save(path)
    logger.info("截图已保存: %s" % path)

if __name__ == "__main__":
    TakeScreenshot("pyautogui_raw.png")
