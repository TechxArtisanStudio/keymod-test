"""关键流程日志：逐行落盘，供原生崩溃后定位最后执行位置。"""
import time
from pathlib import Path

_LOG_PATH = Path(__file__).parent / "app.log"


def log(message: str) -> None:
    try:
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    except Exception:
        pass
