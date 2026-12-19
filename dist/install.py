# -*- coding: utf-8 -*-
"""
LBAG 安装器主程序（仅用 Python 标准库，Windows 平台）

工作流程：
  1. 在本脚本所在目录寻找程序压缩包（*.zip）。
  2. 解压到安装目录（默认：安装器所在目录下的 LBAG 文件夹，可用 --dir 覆盖）。
  3. 用当前解释器执行 pip 安装依赖（requirements.txt）。
  4. 自检：编译全部 .py/.pyw 并 import 关键模块，确认“可运行”。
  5. 创建桌面 / 开始菜单快捷方式，写入“程序和功能”卸载注册表项，生成 uninstall.bat。

非交互场景可传：--dir <安装目录> --zip <压缩包路径> --no-shortcut --no-run
"""

import argparse
import ctypes
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

# 安装器版本（会写入卸载注册表的 DisplayVersion）
APP_NAME = "LBAG"
APP_VERSION = "1.0.0"
ENTRY_FILE = "main.pyw"           # 程序入口
REQ_FILE = "requirements.txt"     # 依赖清单
MIN_PYTHON = (3, 10)              # 要求的最低 Python 版本

# 自检时必须能 import 的关键模块（第三方 + 项目自身）
SELFCHECK_IMPORTS = [
    # 启动必需：这些在 AI.py / main.pyw 顶层 import，缺了程序直接起不来
    "openai", "webview", "babel", "filetype", "pyautogui", "filelock", "requests",
    # 其余运行时依赖
    "mcp", "napcat", "GreatLogger", "sys_lang", "PIL",
    # office MCP 服务（独立子进程），缺了办公工具会全部不可用
    "docx", "openpyxl", "pptx", "pypdf", "odf", "olefile", "xlrd",
    "pythoncom", "win32com",
    # 项目自身模块：确认解压完整、无语法/循环导入问题
    "AI", "event_bus", "updateFile",
]


# ---------- 通用工具 ----------
def info(msg):
    print(f"[信息] {msg}", flush=True)


def warn(msg):
    print(f"[警告] {msg}", flush=True)


def err(msg):
    print(f"[错误] {msg}", flush=True)


def ok(msg):
    print(f"[成功] {msg}", flush=True)


def run(cmd, **kw):
    """运行子进程，实时透传输出；返回 CompletedProcess。"""
    info("执行：" + " ".join(str(c) for c in cmd))
    return subprocess.run(cmd, **kw)


def is_admin():
    """判断当前是否以管理员身份运行。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def find_zip(search_dir: Path):
    """在指定目录寻找要安装的 zip；多个时让用户选，返回 Path 或 None。"""
    zips = sorted(
        (p for p in search_dir.glob("*.zip") if p.is_file()),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not zips:
        return None
    if len(zips) == 1:
        return zips[0]
    print("发现多个压缩包，请选择要安装的：")
    for i, z in enumerate(zips, 1):
        size = z.stat().st_size / 1024 / 1024
        print(f"  {i}. {z.name}  ({size:.1f} MB)")
    while True:
        choice = input(f"输入序号 (1-{len(zips)})，默认 1：").strip()
        if not choice:
            return zips[0]
        if choice.isdigit() and 1 <= int(choice) <= len(zips):
            return zips[int(choice) - 1]


def safe_extract(zip_path: Path, dest: Path):
    """安全解压（过滤 Zip Slip 路径穿越）。"""
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    # 统一大小写后再比较，并强制以分隔符结尾，
    # 防止 C:\LBAG 把 C:\LBAG-evil 误判为"在自己内部"
    root = os.path.normcase(str(dest))
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.infolist():
            # 解压后目标路径必须在 dest 之内，防止 .. 穿越
            target = os.path.normcase(str((dest / member.filename).resolve()))
            if target != root and not target.startswith(root + os.sep):
                warn(f"跳过可疑路径：{member.filename}")
                continue
            real_target = dest / member.filename
            if member.is_dir():
                real_target.mkdir(parents=True, exist_ok=True)
            else:
                real_target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(real_target, "wb") as out:
                    shutil.copyfileobj(src, out)


def flatten_if_needed(install_dir: Path):
    """
    若解压后只有一个顶层目录（且该目录内含入口文件），则把内容上提一层，
    避免出现 C:\\...\\LBAG\\LBAG\\main.pyw 的嵌套。
    """
    top_dirs = [p for p in install_dir.iterdir() if p.is_dir()]
    # 仅当根目录下只有一个子目录、且没有入口文件时才上提
    if (
        len(top_dirs) == 1
        and not (install_dir / ENTRY_FILE).exists()
        and (top_dirs[0] / ENTRY_FILE).exists()
    ):
        inner = top_dirs[0]
        info(f"检测到单层目录嵌套，将 {inner.name} 的内容上提一层")
        for item in inner.iterdir():
            target = install_dir / item.name
            if target.exists():
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            shutil.move(str(item), str(target))
        inner.rmdir()


# ---------- 依赖安装 ----------
def install_requirements(python_exe: Path, req_path: Path):
    """升级 pip 并安装 requirements.txt；失败返回非零。"""
    info("升级 pip ...")
    r = run([str(python_exe), "-m", "pip", "install", "--upgrade", "pip"])
    if r.returncode != 0:
        warn("pip 升级失败，继续尝试安装依赖（可能影响部分包）")
    info(f"安装依赖：{req_path}")
    r = run([str(python_exe), "-m", "pip", "install", "-r", str(req_path)])
    return r.returncode == 0


# ---------- 自检：是否可运行 ----------
def self_check(python_exe: Path, install_dir: Path):
    """
    在安装目录下做两步自检：
      1) py_compile 编译全部 .py/.pyw（语法/编码检查）
      2) 逐个 import 关键模块（确认依赖齐全且项目自身可加载）
    失败时打印缺失项，返回 False。
    """
    info("== 开始自检：是否可运行 ==")

    # 1) 语法编译
    info("1) 编译全部 Python 源文件 ...")
    files = [str(p) for p in install_dir.rglob("*") if p.suffix.lower() in (".py", ".pyw")]
    r = run([str(python_exe), "-m", "py_compile", *files])
    if r.returncode != 0:
        err("语法编译失败，请根据上方错误修正源文件。")
        return False
    ok("语法编译通过。")

    # 2) import 检查（在安装目录下运行，使项目自身模块可被 import）
    info("2) 导入关键模块 ...")
    # 注意：这里用 f-string 注入列表 repr，内部避免再出现 %，以防与格式化冲突
    code = f"""
import importlib, sys
mods = {SELFCHECK_IMPORTS!r}
missing = []
failures = []
for m in mods:
    try:
        importlib.import_module(m)
    except ModuleNotFoundError:
        missing.append(m)
    except Exception as e:
        failures.append((m, repr(e)))
print('MISSING=' + ','.join(missing))
for m, e in failures:
    print('FAIL=' + m + '|' + e)
sys.exit(0 if not missing and not failures else 1)
"""
    env = dict(os.environ)
    r = subprocess.run(
        [str(python_exe), "-c", code],
        cwd=str(install_dir), env=env,
        capture_output=True, text=True,
    )
    print((r.stdout or "") + (r.stderr or ""), end="")
    if r.returncode != 0:
        missing = re.search(r"MISSING=([^\r\n]*)", r.stdout or "")
        fail = re.findall(r"FAIL=([^\r\n]*)", r.stdout or "")
        if missing and missing.group(1):
            err(f"缺少依赖模块：{missing.group(1)}")
        for f in fail:
            err(f"导入失败：{f}")
        err("自检未通过：程序可能无法运行，请检查上方报错。")
        return False
    ok("全部关键模块导入成功。")
    return True


# ---------- 快捷方式 ----------
def create_shortcut(lnk_path: Path, target: str, args: str, workdir: Path, icon: Path):
    """调用 PowerShell WScript.Shell 创建 .lnk。"""
    ps = (
        "$ws=New-Object -ComObject WScript.Shell;"
        f"$s=$ws.CreateShortcut('{lnk_path}');"
        f"$s.TargetPath='{target}';"
        f"$s.Arguments='{args}';"
        f"$s.WorkingDirectory='{workdir}';"
        f"$s.IconLocation='{icon},0';"
        "$s.Save()"
    )
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True)
    if r.returncode != 0:
        warn(f"创建快捷方式失败 {lnk_path.name}: {r.stderr.strip()}")
        return False
    return True


def make_shortcuts(pythonw: Path, install_dir: Path):
    """创建桌面和开始菜单快捷方式。"""
    icon = install_dir / "Logo.png"
    if not icon.exists():
        icon = install_dir / "Logo.jpg"
    args = f'"{install_dir / ENTRY_FILE}"'
    desktop = Path(os.path.expanduser("~/Desktop")) / f"{APP_NAME}.lnk"
    start = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{APP_NAME}.lnk"
    created = []
    for lnk in (desktop, start):
        lnk.parent.mkdir(parents=True, exist_ok=True)
        if create_shortcut(lnk, str(pythonw), args, install_dir, icon):
            created.append(lnk)
            ok(f"已创建快捷方式：{lnk}")
    return created


# ---------- 卸载注册表项 + uninstall.bat ----------
def write_uninstall_reg(install_dir: Path):
    """写入 HKCU 卸载项（不需要管理员）。"""
    import winreg
    key_path = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}"
    uninstall = install_dir / "uninstall.bat"
    icon = install_dir / "Logo.png"
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
            winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
            winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'"{uninstall}"')
            winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ,
                              f"{icon},0" if icon.exists() else str(install_dir / ENTRY_FILE))
            winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, APP_NAME)
            winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
        ok(f"已写入卸载注册表项：HKCU\\{key_path}")
        return True
    except Exception as e:
        warn(f"写入卸载注册表失败：{e}")
        return False


def make_uninstall_bat(install_dir: Path):
    """生成卸载器：uninstall.bat（纯 ASCII 入口）+ uninstall.py（真正的卸载逻辑）。

    为什么拆两个文件：
      - 批处理里直接写中文路径会致命。cmd 按系统 ANSI 代码页读 .bat 字节，
        而 Python 默认按 UTF-8 写，两边的编码对不上时 `rmdir "中文路径"` 匹配失败，
        结果注册表删了、文件却还在，用户再也没法从"设置"里卸载干净。
      - 所以 .bat 保持纯 ASCII，只负责调用同目录的 uninstall.py；
        路径以 Unicode 参数传给 Windows API，中文路径也不会出错。
    """
    # ---- 真正的卸载逻辑（UTF-8 源码，与路径无关）----
    uninstall_py = f'''# -*- coding: utf-8 -*-
"""LBAG 卸载程序（安装器自动生成，请勿手工修改）。"""
import os
import subprocess
import sys
import winreg

INSTALL_DIR = r"{install_dir}"
APP_NAME = "{APP_NAME}"


def kill_running():
    """只结束命令行里含本安装目录的 python/pythonw 进程。

    用 -Command 调 PowerShell，把目录通过环境变量传进去，
    避免路径里的引号 / 反斜杠破坏命令拼接。
    """
    ps = (
        "Get-CimInstance Win32_Process "
        "-Filter \\"Name='pythonw.exe' OR Name='python.exe'\\" | "
        "Where-Object {{ $_.ProcessId -ne [int]$env:LBAG_PID "
        "-and $_.CommandLine -and $_.CommandLine.Contains($env:LBAG_DIR) }} | "
        "ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
    )
    env = dict(os.environ)
    env["LBAG_DIR"] = INSTALL_DIR
    # 必须排除自己：本进程的命令行里同样含安装目录，不排除会把自己杀掉
    env["LBAG_PID"] = str(os.getpid())
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       env=env, capture_output=True, timeout=30)
    except Exception as e:
        print("[警告] 结束进程失败：%s" % e)


def remove_shortcuts():
    """删除桌面和开始菜单里的快捷方式。"""
    links = [
        os.path.join(os.path.expanduser("~"), "Desktop", APP_NAME + ".lnk"),
        os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                     "Start Menu", "Programs", APP_NAME + ".lnk"),
    ]
    for p in links:
        try:
            if os.path.exists(p):
                os.remove(p)
                print("[信息] 已删除快捷方式：%s" % p)
        except Exception as e:
            print("[警告] 删除快捷方式失败 %s：%s" % (p, e))


def remove_registry():
    """删除"程序和功能"里的卸载项（HKCU，不需要管理员）。"""
    key = r"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{APP_NAME}"
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        print("[信息] 已删除卸载注册表项")
    except FileNotFoundError:
        pass
    except Exception as e:
        print("[警告] 删除注册表失败：%s" % e)


def main():
    print("正在卸载 {APP_NAME} ...")
    kill_running()
    remove_shortcuts()
    remove_registry()
    print("[信息] 正在删除安装目录：%s" % INSTALL_DIR)
    # 目录里有正在运行的自己，交给一个延迟执行的 cmd 去删。
    # 用 ping 而不是 timeout 做延迟：timeout 在无控制台环境下会因
    # "输入重定向" 直接报错退出，起不到等待作用。
    cmd = 'ping -n 3 127.0.0.1 >nul & rmdir /s /q "%s"' % INSTALL_DIR
    try:
        subprocess.Popen(cmd, shell=True,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    except Exception as e:
        print("[警告] 删除目录失败，请手动删除：%s（%s）" % (INSTALL_DIR, e))
        return 1
    print("{APP_NAME} 已卸载完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
    (install_dir / "uninstall.py").write_text(uninstall_py, encoding="utf-8")

    # ---- ASCII 入口脚本 ----
    bat = f"""@echo off
REM  LBAG uninstaller launcher
REM  Keep this file ASCII-only with CRLF: cmd.exe cannot handle
REM  UTF-8 Chinese paths in .bat, all real work is done by uninstall.py.
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "PYEXE={sys.executable}"
if not exist "%PYEXE%" set "PYEXE=python"
"%PYEXE%" "%~dp0uninstall.py"
"""
    # 优先纯 ASCII；万一 Python 装在中文路径下，退回系统 ANSI 编码
    for enc in ("ascii", "mbcs"):
        try:
            with open(install_dir / "uninstall.bat", "w", encoding=enc, newline="\r\n") as f:
                f.write(bat)
            break
        except UnicodeEncodeError:
            continue
    return install_dir / "uninstall.bat"


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser(description=f"{APP_NAME} 安装器")
    ap.add_argument("--dir", help="安装目录（默认为安装器所在目录下的 LBAG 文件夹）")
    ap.add_argument("--zip", help="指定程序压缩包路径（默认在脚本同目录自动查找）")
    ap.add_argument("--no-shortcut", action="store_true", help="不创建快捷方式")
    ap.add_argument("--no-run", action="store_true", help="安装完成后不自动启动")
    args = ap.parse_args()

    # 0. Python 版本校验
    info(f"当前解释器：{sys.executable}（Python {sys.version.split()[0]}）")
    if sys.version_info < MIN_PYTHON:
        err(f"Python 版本过低，需要 >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]}，当前为 {sys.version.split()[0]}")
        return 2

    script_dir = Path(__file__).resolve().parent

    # 1. 定位 zip
    if args.zip:
        zip_path = Path(args.zip).resolve()
        if not zip_path.exists():
            err(f"找不到指定的压缩包：{zip_path}")
            return 3
    else:
        zip_path = find_zip(script_dir)
        if zip_path is None:
            err(f"在 {script_dir} 下未找到任何 *.zip 压缩包，请把程序压缩包放在安装器同目录。")
            return 3
    info(f"使用压缩包：{zip_path}")

    # 2. 确定安装目录
    if args.dir:
        install_dir = Path(args.dir).resolve()
    else:
        # 默认便携式安装：装到安装器自己所在的目录下一层，不碰 AppData。
        # 以安装器位置为基准，用户把整个文件夹搬到 U 盘 / 别的磁盘也能照常安装。
        install_dir = script_dir / APP_NAME
    info(f"安装目录：{install_dir}")
    if install_dir.exists() and any(install_dir.iterdir()):
        warn("安装目录已存在内容，将先清空该目录（如需保留请用 --dir 指定别处）。")
        try:
            shutil.rmtree(install_dir)
        except Exception as e:
            err(f"清空旧目录失败：{e}")
            return 4
    install_dir.mkdir(parents=True, exist_ok=True)

    # 3. 解压
    info("解压程序文件 ...")
    safe_extract(zip_path, install_dir)
    flatten_if_needed(install_dir)
    if not (install_dir / ENTRY_FILE).exists():
        err(f"解压后未找到入口文件 {ENTRY_FILE}，压缩包内容可能不正确。")
        return 5
    ok("解压完成。")

    # 确保 requirements.txt 存在（压缩包里应自带；若没有则尝试从脚本目录补一份）
    req_path = install_dir / REQ_FILE
    if not req_path.exists():
        local_req = script_dir / REQ_FILE
        if local_req.exists():
            shutil.copy(local_req, req_path)
            warn(f"压缩包缺少 {REQ_FILE}，已从安装器目录补入。")
        else:
            err(f"找不到 {REQ_FILE}，无法安装依赖。")
            return 6

    # 4. 安装依赖
    python_exe = Path(sys.executable)
    if not install_requirements(python_exe, req_path):
        err("依赖安装失败，请检查网络或上方错误信息后重试。")
        # 依赖失败不直接退出，继续自检给出明确结论
    else:
        ok("依赖安装完成。")

    # 5. 自检
    if not self_check(python_exe, install_dir):
        err("== 自检未通过，安装中止。请修复后重新运行安装器。==")
        return 7
    ok("== 自检通过：程序可运行 ==")

    # 6. 快捷方式
    pythonw = python_exe.with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = python_exe  # 退化为 python.exe，仍可运行（会有黑框）
    if not args.no_shortcut:
        make_shortcuts(pythonw, install_dir)

    # 7. 卸载注册表 + uninstall.bat
    make_uninstall_bat(install_dir)
    write_uninstall_reg(install_dir)

    # 8. 完成
    ok(f"{APP_NAME} {APP_VERSION} 安装完成！")
    print(f"  安装目录：{install_dir}")
    print(f"  启动方式：双击桌面/开始菜单的 {APP_NAME} 快捷方式，或运行：")
    print(f'      {pythonw} "{install_dir / ENTRY_FILE}"')

    if not args.no_run:
        try:
            info("正在启动程序 ...")
            subprocess.Popen([str(pythonw), str(install_dir / ENTRY_FILE)],
                             cwd=str(install_dir))
        except Exception as e:
            warn(f"自动启动失败：{e}，请手动双击快捷方式启动。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
