"""原生 Windows 弹窗（纯 ctypes，不依赖 tkinter）。

设计取舍：
  * 提示 / 确认类（showinfo、askyesno …）直接用 user32.MessageBoxW，
    这是系统标准弹窗，自带圆角、阴影、DPI 缩放，视觉最正；
  * 输入类（askstring、askinteger、askfloat）系统没有现成的，
    这里用 Win32 API 自绘一个：STATIC + EDIT + BUTTON，
    控件字体取系统 lfMessageFont，背景取 COLOR_BTNFACE，
    所以看上去和 MessageBox 是同一套风格，不会有 tkinter 的"上世纪"感；
  * 全部实现都是线程安全的：MessageBoxW 可以在任意线程调用，
    自绘窗口在自己的线程里跑自己的消息循环，不会和主窗口的 GUI 抢资源。

用法：
    import PopWindow
    PopWindow.showinfo("提示", "已经完成")
    key = PopWindow.askstring("输入 API Key", "请粘贴你的 Key")
    if key is None:      # 用户取消
        ...
"""

import ctypes
from ctypes import wintypes

__all__ = [
    "showinfo", "showwarning", "showerror",
    "askyesno", "askokcancel", "askretrycancel",
    "askquestion", "askyesnocancel",
    "askstring", "askinteger", "askfloat",
]

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)


def _warn(msg):
    """内部异常打到 stderr；pythonw 下没有 stderr 也不会影响流程。"""
    try:
        import sys
        sys.stderr.write("[PopWindow] " + msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


# ======================================================================
# 一、提示 / 确认类：直接用系统 MessageBox
# ======================================================================

# MessageBox 按钮组合常量
_MB_OK = 0x00000000
_MB_OKCANCEL = 0x00000001
_MB_YESNO = 0x00000004
_MB_YESNOCANCEL = 0x00000003
_MB_RETRYCANCEL = 0x00000005
# 图标
_MB_ICONERROR = 0x00000010
_MB_ICONQUESTION = 0x00000020
_MB_ICONWARNING = 0x00000030
_MB_ICONINFORMATION = 0x00000040
# 行为
_MB_TOPMOST = 0x00040000
_MB_SETFOREGROUND = 0x00010000

# 用户点的是哪个按钮（MessageBox 的返回值）
_IDOK, _IDCANCEL, _IDYES, _IDNO, _IDRETRY = 1, 2, 6, 7, 4

# kind -> 按钮与图标组合
_MB_STYLE = {
    "showinfo": _MB_OK | _MB_ICONINFORMATION,
    "showwarning": _MB_OK | _MB_ICONWARNING,
    "showerror": _MB_OK | _MB_ICONERROR,
    "askyesno": _MB_YESNO | _MB_ICONQUESTION,
    "askquestion": _MB_YESNO | _MB_ICONQUESTION,
    "askokcancel": _MB_OKCANCEL | _MB_ICONQUESTION,
    "askretrycancel": _MB_RETRYCANCEL | _MB_ICONWARNING,
    "askyesnocancel": _MB_YESNOCANCEL | _MB_ICONQUESTION,
}


def _message(kind, title, text):
    """弹系统对话框，返回 MessageBoxW 的原始返回码。"""
    style = _MB_STYLE[kind] | _MB_TOPMOST | _MB_SETFOREGROUND
    # 第一个参数传 0 表示没有属主窗口，任何线程都能调用
    return user32.MessageBoxW(0, str(text), str(title), style)


def showinfo(title, text):
    """信息提示，只有"确定"。"""
    _message("showinfo", title, text)


def showwarning(title, text):
    """警告提示，只有"确定"。"""
    _message("showwarning", title, text)


def showerror(title, text):
    """错误提示，只有"确定"。"""
    _message("showerror", title, text)


def askyesno(title, text):
    """是 / 否，返回 True / False（直接关窗也算 False）。"""
    return _message("askyesno", title, text) == _IDYES


def askokcancel(title, text):
    """确定 / 取消，返回 True / False。"""
    return _message("askokcancel", title, text) == _IDOK


def askretrycancel(title, text):
    """重试 / 取消，返回 True / False。"""
    return _message("askretrycancel", title, text) == _IDRETRY


def askquestion(title, text):
    """是 / 否，但返回字符串 "yes" / "no"（注意和 askyesno 不同）。"""
    return "yes" if _message("askquestion", title, text) == _IDYES else "no"


def askyesnocancel(title, text):
    """是 / 否 / 取消，返回 True / False / None。"""
    ret = _message("askyesnocancel", title, text)
    if ret == _IDYES:
        return True
    if ret == _IDNO:
        return False
    return None


# ======================================================================
# 二、输入类：自绘一个和 MessageBox 同风格的 Win32 小窗口
# ======================================================================

# 窗口消息常量
_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_PAINT = 0x000F
_WM_COMMAND = 0x0111
_WM_SETFONT = 0x0030
_WM_CTLCOLORSTATIC = 0x0138

# 窗口样式
_WS_CAPTION = 0x00C00000
_WS_SYSMENU = 0x00080000
_WS_POPUP = 0x80000000
_WS_CHILD = 0x40000000
_WS_VISIBLE = 0x10000000
_WS_TABSTOP = 0x00010000
_WS_EX_DLGMODALFRAME = 0x00000001
_WS_EX_CLIENTEDGE = 0x00000200
_WS_EX_TOPMOST = 0x00000008
_WS_EX_CONTROLPARENT = 0x00010000
_BS_DEFPUSHBUTTON = 0x00000001
_ES_AUTOHSCROLL = 0x00000080

_HWND_TOPMOST = wintypes.HWND(-1)
_SW_SHOW = 5
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040

# 系统颜色
_COLOR_WINDOW = 5
_COLOR_BTNFACE = 15
_TRANSPARENT = 1
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_SPI_GETNONCLIENTMETRICS = 0x0029
_IDC_ARROW = 32512

_LRESULT = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT,
                              wintypes.WPARAM, wintypes.LPARAM)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class _LOGFONTW(ctypes.Structure):
    _fields_ = [
        ("lfHeight", ctypes.c_long),
        ("lfWidth", ctypes.c_long),
        ("lfEscapement", ctypes.c_long),
        ("lfOrientation", ctypes.c_long),
        ("lfWeight", ctypes.c_long),
        ("lfItalic", ctypes.c_byte),
        ("lfUnderline", ctypes.c_byte),
        ("lfStrikeOut", ctypes.c_byte),
        ("lfCharSet", ctypes.c_byte),
        ("lfOutPrecision", ctypes.c_byte),
        ("lfClipPrecision", ctypes.c_byte),
        ("lfQuality", ctypes.c_byte),
        ("lfPitchAndFamily", ctypes.c_byte),
        ("lfFaceName", ctypes.c_wchar * 32),
    ]


class _NONCLIENTMETRICSW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("iBorderWidth", ctypes.c_int),
        ("iScrollWidth", ctypes.c_int),
        ("iScrollHeight", ctypes.c_int),
        ("iCaptionWidth", ctypes.c_int),
        ("iCaptionHeight", ctypes.c_int),
        ("lfCaptionFont", _LOGFONTW),
        ("iSmCaptionWidth", ctypes.c_int),
        ("iSmCaptionHeight", ctypes.c_int),
        ("lfSmCaptionFont", _LOGFONTW),
        ("iMenuWidth", ctypes.c_int),
        ("iMenuHeight", ctypes.c_int),
        ("lfMenuFont", _LOGFONTW),
        ("lfStatusFont", _LOGFONTW),
        ("lfMessageFont", _LOGFONTW),
        ("iPaddedBorderWidth", ctypes.c_int),
    ]


# 显式声明用到的 API 签名，避免 64 位下句柄被截断
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.DefWindowProcW.restype = _LRESULT
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                  wintypes.WPARAM, wintypes.LPARAM]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.LoadCursorW.restype = wintypes.HANDLE
user32.GetSysColorBrush.restype = wintypes.HBRUSH
gdi32.CreateFontIndirectW.restype = wintypes.HFONT
gdi32.CreateFontIndirectW.argtypes = [ctypes.POINTER(_LOGFONTW)]

# 以下签名必须显式声明：ctypes 默认把 Python int 当 32 位传，
# 64 位下传入 HWND/HDC 这类指针会抛 OverflowError
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = _LRESULT
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.SetFocus.argtypes = [wintypes.HWND]
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, wintypes.BOOL]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.IsDialogMessageW.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.MSG)]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                               wintypes.UINT, wintypes.UINT]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = _LRESULT
user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
user32.AdjustWindowRectEx.argtypes = [ctypes.POINTER(wintypes.RECT),
                                      wintypes.DWORD, wintypes.BOOL,
                                      wintypes.DWORD]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.GetSysColorBrush.argtypes = [ctypes.c_int]
gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
gdi32.SetBkMode.restype = ctypes.c_int


def _system_font():
    """取系统消息字体（和 MessageBox 里的文字完全一致）。"""
    ncm = _NONCLIENTMETRICSW()
    ncm.cbSize = ctypes.sizeof(_NONCLIENTMETRICSW)
    try:
        if user32.SystemParametersInfoW(_SPI_GETNONCLIENTMETRICS,
                                        ncm.cbSize, ctypes.byref(ncm), 0):
            return gdi32.CreateFontIndirectW(ctypes.byref(ncm.lfMessageFont))
    except Exception:
        pass
    return None


def _dpi_scale(hwnd=None):
    """按系统/窗口 DPI 换算缩放比例，避免高分屏下控件挤成一团。

    不传 hwnd 时取系统 DPI —— 这样可以在建窗口之前就先把布局算好，
    免得先建窗口再调整导致闪烁。
    """
    try:
        dpi = user32.GetDpiForWindow(hwnd) if hwnd else user32.GetDpiForSystem()
        if dpi:
            return dpi / 96.0
    except Exception:
        pass
    return 1.0


def _ask_text(title, prompt, initial="", password=False):
    """弹出一个原生输入框，返回用户输入（取消返回 None）。

    这不是真正的"对话框资源"，而是手工建窗口 + 子控件 + 自己的消息循环，
    好处是字体/背景/边框全部取系统默认值，外观和 MessageBox 一致。
    """
    result = {"text": None}          # 用字典承接回调里的结果（闭包可写）
    hinst = kernel32.GetModuleHandleW(None)
    class_name = "LBAGInputDialog"

    # ---- 窗口过程 ----
    def _proc(hwnd, msg, wparam, lparam):
        if msg == _WM_COMMAND:
            ctrl_id = wparam & 0xFFFF
            if ctrl_id == 1:                     # 确定
                length = user32.GetWindowTextLengthW(h_edit)
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(h_edit, buf, length + 1)
                result["text"] = buf.value
                user32.DestroyWindow(hwnd)
                return 0
            if ctrl_id == 2:                     # 取消
                result["text"] = None
                user32.DestroyWindow(hwnd)
                return 0
        elif msg == _WM_CLOSE:                   # 点右上角 ×
            result["text"] = None
            user32.DestroyWindow(hwnd)
            return 0
        elif msg == _WM_DESTROY:
            # 关键：DestroyWindow 只是销毁窗口，并不会结束消息循环。
            # 不 PostQuitMessage 的话 GetMessageW 会一直阻塞，
            # 表现为"点了确定、窗口关了、但函数永远不返回"。
            user32.PostQuitMessage(0)
            return 0
        elif msg == _WM_CTLCOLORSTATIC:
            # 让标签背景透明、和窗口底色一致
            gdi32.SetBkMode(wparam, _TRANSPARENT)
            # 回调的返回类型是整数；GetSysColorBrush 在此处已返回 int
            return user32.GetSysColorBrush(_COLOR_BTNFACE) or 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wndproc = _WNDPROC(_proc)                    # 必须持有引用，否则会被回收

    # ---- 注册窗口类（重复注册会失败，忽略即可）----
    wc = _WNDCLASSW()
    wc.style = 0
    wc.lpfnWndProc = wndproc
    wc.hInstance = hinst
    wc.hCursor = user32.LoadCursorW(None, _IDC_ARROW)
    wc.hbrBackground = wintypes.HBRUSH(_COLOR_BTNFACE + 1)
    wc.lpszClassName = class_name
    try:
        user32.RegisterClassW(ctypes.byref(wc))
    except Exception:
        pass

    # ---- 先算布局，再换算成"窗口外框"尺寸 ----
    # 注意：CreateWindowEx 传的是外框尺寸，包含标题栏和边框。
    # 如果直接拿客户区尺寸去创建，按钮就会被裁到窗口外面。
    scale = _dpi_scale()
    font = _system_font()

    client_w = int(360 * scale)
    client_h = int(132 * scale)
    pad = int(14 * scale)
    label_h = int(20 * scale)
    edit_h = int(24 * scale)
    btn_w = int(78 * scale)
    btn_h = int(26 * scale)

    window_style = _WS_CAPTION | _WS_SYSMENU | _WS_POPUP
    window_ex_style = _WS_EX_DLGMODALFRAME | _WS_EX_TOPMOST | _WS_EX_CONTROLPARENT

    # AdjustWindowRectEx 把客户区尺寸换算成含边框的外框尺寸
    rc = wintypes.RECT(0, 0, client_w, client_h)
    user32.AdjustWindowRectEx(ctypes.byref(rc), window_style, False, window_ex_style)
    win_w = rc.right - rc.left
    win_h = rc.bottom - rc.top

    hwnd = user32.CreateWindowExW(
        window_ex_style, class_name, str(title), window_style,
        0, 0, win_w, win_h,
        None, None, hinst, None,
    )
    if not hwnd:
        _warn("创建输入窗口失败，错误码 %s" % ctypes.get_last_error())
        return None

    # 下面所有控件坐标都用"客户区坐标"，和外框尺寸无关
    label_y = pad
    edit_y = label_y + label_h + int(8 * scale)
    btn_y = client_h - pad - btn_h

    # 创建子控件
    def _child(ex_style, cls, text, style, x, y, w, h, ctrl_id):
        h_ctrl = user32.CreateWindowExW(
            ex_style, cls, text, style, x, y, w, h, hwnd,
            wintypes.HMENU(ctrl_id), hinst, None,
        )
        if font:
            user32.SendMessageW(h_ctrl, _WM_SETFONT, font, 1)
        return h_ctrl

    _child(0, "STATIC", str(prompt),
           _WS_CHILD | _WS_VISIBLE, pad, label_y,
           client_w - pad * 2, label_h, 0)
    h_edit = _child(
        _WS_EX_CLIENTEDGE, "EDIT", str(initial),
        _WS_CHILD | _WS_VISIBLE | _WS_TABSTOP | _ES_AUTOHSCROLL,
        pad, edit_y, client_w - pad * 2, edit_h, 0,
    )
    if password:
        user32.SendMessageW(h_edit, 0x00CC, ord("*"), 0)   # EM_SETPASSWORDCHAR

    _child(0, "BUTTON", "确定",
           _WS_CHILD | _WS_VISIBLE | _WS_TABSTOP | _BS_DEFPUSHBUTTON,
           client_w - pad - btn_w * 2 - int(8 * scale), btn_y, btn_w, btn_h, 1)
    _child(0, "BUTTON", "取消",
           _WS_CHILD | _WS_VISIBLE | _WS_TABSTOP,
           client_w - pad - btn_w, btn_y, btn_w, btn_h, 2)

    # 居中显示（屏幕正中，简单可靠）
    scr_w = user32.GetSystemMetrics(_SM_CXSCREEN)
    scr_h = user32.GetSystemMetrics(_SM_CYSCREEN)
    user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
                        _SWP_NOSIZE | _SWP_NOMOVE | _SWP_SHOWWINDOW)
    user32.MoveWindow(hwnd, (scr_w - win_w) // 2, (scr_h - win_h) // 2,
                      win_w, win_h, True)
    user32.ShowWindow(hwnd, _SW_SHOW)
    user32.SetForegroundWindow(hwnd)

    # 焦点放到输入框，并全选，方便直接覆盖
    user32.SetFocus(h_edit)
    user32.SendMessageW(h_edit, 0x00B1, 0, -1)             # EM_SETSEL 全选

    # ---- 自己的消息循环（阻塞到窗口关闭）----
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        # IsDialogMessageW 负责 Tab 切换、回车触发默认按钮
        if not user32.IsDialogMessageW(hwnd, ctypes.byref(msg)):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    return result["text"]


def askstring(title, text, default_value=""):
    """输入一行文本。

    取消返回 None —— 调用方要判断 `is not None`，
    因为用户可能输了个空字符串，两者含义不同。
    """
    return _ask_text(title, text, initial=default_value or "")


def askinteger(title, text, default_value=None, minvalue=None, maxvalue=None):
    """输入整数，可限定范围；取消返回 None，输入非法会提示重输。"""
    while True:
        raw = _ask_text(title, text,
                        initial="" if default_value is None else str(default_value))
        if raw is None:
            return None
        raw = raw.strip()
        try:
            value = int(raw)
        except ValueError:
            showwarning("输入无效", "请输入一个整数。")
            continue
        if minvalue is not None and value < minvalue:
            showwarning("超出范围", "不能小于 %s。" % minvalue)
            continue
        if maxvalue is not None and value > maxvalue:
            showwarning("超出范围", "不能大于 %s。" % maxvalue)
            continue
        return value


def askfloat(title, text, default_value=None, minvalue=None, maxvalue=None):
    """输入小数，可限定范围；取消返回 None，输入非法会提示重输。"""
    while True:
        raw = _ask_text(title, text,
                        initial="" if default_value is None else str(default_value))
        if raw is None:
            return None
        raw = raw.strip()
        try:
            value = float(raw)
        except ValueError:
            showwarning("输入无效", "请输入一个数字。")
            continue
        if minvalue is not None and value < minvalue:
            showwarning("超出范围", "不能小于 %s。" % minvalue)
            continue
        if maxvalue is not None and value > maxvalue:
            showwarning("超出范围", "不能大于 %s。" % maxvalue)
            continue
        return value


if __name__ == "__main__":
    # 直接运行本文件可自测：python PopWindow.py
    showinfo("提示", "这是一条系统风格的信息提示。")
    print("askyesno =", askyesno("确认", "要继续吗？"))
    value = askstring("输入", "随便输点什么：")
    print("askstring =", repr(value))
