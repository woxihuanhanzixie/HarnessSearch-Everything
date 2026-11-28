"""用本地文件系统的身份识别文件。路径只表示查找位置。"""

import os
import stat
from pathlib import Path


def file_key(info: os.stat_result) -> str | None:
    """卷号、文件 ID 和创建时间在同卷重命名以及普通原地编辑后保持稳定。"""
    if not stat.S_ISREG(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return None
    born = getattr(info, "st_birthtime_ns", None)
    if born is None and os.name == "nt":
        # Windows 上的 Python 3.11 通过 st_ctime_ns 提供创建时间。
        born = info.st_ctime_ns
    if not info.st_ino or not info.st_dev or not born:
        return None
    return f"{info.st_dev:x}:{info.st_ino:x}:{born:x}"


def current_key(path: str) -> str | None:
    try:
        return file_key(Path(path).lstat())
    except OSError:
        return None
