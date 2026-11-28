"""调用与维护日志共享跨进程写锁及三个备份。"""
from pathlib import Path

from .sessions import snapshot_lock

MAX_BYTES = 5 * 1024 * 1024


def write_log(path: Path, line=None):
    """line 为空时只检查已有日志。单条超大记录也作为完整的一份归档。"""
    if line is None and not path.exists():
        return
    with snapshot_lock(path.parent, True, path.name + '.lock'):
        if line is not None:
            with path.open('a', encoding='utf8') as stream:
                print(line, file=stream)
        if path.is_file() and path.stat().st_size > MAX_BYTES:
            for i in range(3, 0, -1):
                source = path if i == 1 else path.with_name(f'{path.name}.{i-1}')
                if source.exists():
                    source.replace(path.with_name(f'{path.name}.{i}'))
            path.touch()
