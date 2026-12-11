import importlib.util
from pathlib import Path

MOD_DIR = Path(__file__).parent / "plugins"


class ModContext:
    """暴露给模组的 API，模组只能通过它和主程序交互。"""
    def __init__(self):
        self.commands = {}

    def log(self, msg):
        print(f"[MOD] {msg}")

    def register_command(self, name, fn):
        self.commands[name] = fn


def load_mods(ctx):
    for path in sorted(MOD_DIR.glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"mods.{path.stem}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)          # 执行模组顶层代码
        if hasattr(mod, "on_load"):           # 约定：可选入口
            mod.on_load(ctx)
        print(f"已加载模组：{path.stem}")


if __name__ == "__main__":
    ctx = ModContext()
    load_mods(ctx)

    while True:
        cmd = input("> ").strip()
        if cmd in ctx.commands:
            print(ctx.commands[cmd]())