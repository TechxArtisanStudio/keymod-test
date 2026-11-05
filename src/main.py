"""Keymod BLE Tester — 入口"""
import sys
import os

# ── PyInstaller --windowed 兼容 ──────────────────────────────────
# Windows 下使用 --windowed 模式时 sys.stderr / sys.stdout 为 None，
# 必须在任何模块（尤其是 faulthandler）使用前修复
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
# ────────────────────────────────────────────────────────────────

import asyncio
import atexit
import threading
import traceback
import faulthandler
from pathlib import Path

# 确保 src 目录在 Python 路径中
src_path = Path(__file__).parent
if str(src_path) not in sys.path:
    sys.path.insert(0, str(src_path))

from applog import log as _log
atexit.register(lambda: _log("APP EXIT cleanly"))

# 启用 faulthandler — 原生崩溃（SIGSEGV/SIGABRT）时把栈写入文件
_fatal_log = None
try:
    _fatal_log = open(
        src_path / "crash_fatal.log", "a", encoding="utf-8", buffering=1
    )
    faulthandler.enable(file=_fatal_log)
except Exception:
    faulthandler.enable()


def _thread_excepthook(args):
    _log(f"THREAD CRASH {args.thread.name if args.thread else '?'}: "
         f"{args.exc_type.__name__}: {args.exc_value}")


def _unraisable_hook(unraisable):
    _log(f"UNRAISABLE {unraisable.exc_type.__name__}: {unraisable.exc_value} "
         f"object={unraisable.object!r}")


threading.excepthook = _thread_excepthook
sys.unraisablehook = _unraisable_hook


def _install_signal_logging():
    """外部终止（SIGTERM/SIGHUP/SIGINT）时先落盘，再按默认行为退出"""
    import os
    import signal

    def handler(signum, frame):
        _log(f"SIGNAL {signal.Signals(signum).name} ({signum})")
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        try:
            signal.signal(sig, handler)
        except Exception:
            pass

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt, QtMsgType, qInstallMessageHandler
import qasync
from ui.main_window import MainWindow


def qt_message_handler(mode, context, message):
    # QtFatalMsg 之后 Qt 会 abort；先把消息落盘以便定位原生退出原因
    if mode == QtMsgType.QtFatalMsg:
        _log(f"QT FATAL: {message}")
        sys.stderr.write(f"[Qt] {message}\n")
    elif mode == QtMsgType.QtCriticalMsg:
        _log(f"QT CRITICAL: {message}")
        sys.stderr.write(f"[Qt] {message}\n")


def exception_hook(exctype, value, tb):
    """全局异常钩子 — 防止未捕获异常导致闪退，并写入日志文件"""
    crash_file = Path(__file__).parent / "crash.log"
    try:
        with open(crash_file, "a", encoding="utf-8") as f:
            f.write(f"\n{'='*60}\n")
            f.write(f"未捕获异常: {exctype.__name__}: {value}\n")
            f.write(''.join(traceback.format_exception(exctype, value, tb)))
            f.write(f"{'='*60}\n")
    except Exception:
        pass

    print(f"\n{'='*60}", file=sys.stderr)
    print(f"未捕获异常: {exctype.__name__}: {value}", file=sys.stderr)
    print(''.join(traceback.format_exception(exctype, value, tb)), file=sys.stderr)
    print(f"{'='*60}\n", file=sys.stderr)


def asyncio_exception_handler(loop, context):
    """asyncio 异常处理器 — 防止异步任务异常导致闪退"""
    exception = context.get('exception')
    message = context.get('message', '未知错误')

    crash_file = Path(__file__).parent / "crash.log"
    try:
        with open(crash_file, "a", encoding="utf-8") as f:
            f.write(f"\n{'='*60}\n")
            f.write(f"asyncio 异常: {message}\n")
            if exception:
                f.write(''.join(traceback.format_exception(type(exception), exception, exception.__traceback__)))
            f.write(f"{'='*60}\n")
    except Exception:
        pass

    print(f"\n{'='*60}", file=sys.stderr)
    print(f"asyncio 异常: {message}", file=sys.stderr)
    if exception:
        print(''.join(traceback.format_exception(type(exception), exception, exception.__traceback__)), file=sys.stderr)
    print(f"{'='*60}\n", file=sys.stderr)


def main():
    """主函数"""
    _log("APP START")
    # 设置全局异常钩子
    sys.excepthook = exception_hook
    qInstallMessageHandler(qt_message_handler)
    _install_signal_logging()

    # 启用高 DPI 支持
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    # 创建 QApplication
    app = QApplication(sys.argv)
    app.setApplicationName("Keymod BLE Tester")
    app.setOrganizationName("TechxArtisanStudio")
    app.aboutToQuit.connect(lambda: _log("QT aboutToQuit"))
    app.lastWindowClosed.connect(lambda: _log("QT lastWindowClosed"))

    # 设置深色主题样式
    app.setStyle("Fusion")
    app.setPalette(_create_dark_palette())

    # 集成 qasync（让 asyncio 和 Qt 事件循环共存）
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)

    # 设置 asyncio 异常处理器
    loop.set_exception_handler(asyncio_exception_handler)

    # 创建主窗口
    window = MainWindow()
    window.show()

    # 运行事件循环
    try:
        with loop:
            loop.run_forever()
    except BaseException as e:
        _log(f"EVENT LOOP EXIT with {type(e).__name__}: {e}")
        raise
    _log("EVENT LOOP EXITED normally")


def _create_dark_palette():
    """创建深色主题调色板"""
    from PyQt6.QtGui import QPalette, QColor
    from PyQt6.QtCore import Qt

    palette = QPalette()

    # 基础色
    palette.setColor(QPalette.ColorRole.Window, QColor(30, 30, 30))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(212, 212, 212))
    palette.setColor(QPalette.ColorRole.Base, QColor(37, 37, 38))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(45, 45, 48))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(37, 37, 38))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(212, 212, 212))
    palette.setColor(QPalette.ColorRole.Text, QColor(212, 212, 212))
    palette.setColor(QPalette.ColorRole.Button, QColor(45, 45, 48))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(212, 212, 212))
    palette.setColor(QPalette.ColorRole.BrightText, QColor(255, 51, 51))
    palette.setColor(QPalette.ColorRole.Link, QColor(86, 156, 214))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(0, 122, 204))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))

    # 禁用色
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(128, 128, 128))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(128, 128, 128))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, QColor(128, 128, 128))

    return palette


if __name__ == "__main__":
    main()
