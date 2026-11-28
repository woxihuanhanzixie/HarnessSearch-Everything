"""会话基准：在合成日志上比较冷、热 recall 与 rg 原文搜索，并核对找回的目标。"""

import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from time import perf_counter

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))
from harnesssearch.config import load_settings
from harnesssearch.memory import recall
from harnesssearch.sessions import SNAPSHOT, build_sessions


def record(**fields):
    return json.dumps(fields, separators=(',', ':')).encode() + b'\n'


def measure(size):
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        log, target = base / 'fixture.jsonl', base / 'target.md'
        target.touch()
        filler = record(type='response_item', payload={'output': 's' * 65536})
        with log.open('wb') as stream:
            stream.write(record(type='session_meta', payload={'cwd': temp, 'id': 'fiction'}))
            count = 0
            while stream.tell() < size * 2**20:
                last = stream.tell() + len(filler) + 700 >= size * 2**20
                for item in [dict(type='UserMessage', content=[dict(type='text', text='recallprobe' if last else f'fiction {count}')]),
                             dict(type='FileChange', changes={str(target) if last else 'ordinary.md': {}})]:
                    stream.write(record(type='event_msg', timestamp='2025-01-01', payload=dict(type='item_completed', item=item)))
                stream.write(filler)
                count += 1
                if last:
                    break
        defaults = load_settings()
        rules = replace(defaults.sessions, codex_roots=(base,), claude_projects=base / 'absent', extra_claude_projects=(),
                        agy_brain=None, noise=(), retention_days=36500)
        settings = replace(defaults, data=base / 'data', sessions=rules)
        start = perf_counter()
        stats = build_sessions(settings)
        build_s = perf_counter() - start
        start = perf_counter()
        unchanged = build_sessions(settings)
        refresh_ms = (perf_counter() - start) * 1000
        if unchanged['bytes_read'] or stats['turns'] != count:
            raise RuntimeError('增量或事件数异常')
        rg = shutil.which('rg')
        if not rg:
            raise RuntimeError('基准需要 PATH 中的 rg')
        indexed, scanned = [], []
        for repeat in range(8):
            start = perf_counter()
            answer = recall(settings, [['recallprobe']], k=1)['results'][0]
            indexed.append((perf_counter() - start) * 1000)
            start = perf_counter()
            raw = subprocess.check_output([rg, '--no-config', '-F', '-A1', 'recallprobe', str(log)])
            scanned.append((perf_counter() - start) * 1000)
            if (answer['path'] != str(target) or answer['status'] != 'exists' or
                    str(target) not in json.loads(raw.splitlines()[1])['payload']['item']['changes']):
                raise RuntimeError('两侧未找回同一目标')
        peak = int(subprocess.check_output(['powershell', '-NoProfile', '-Command',
                                            f'(Get-Process -Id {os.getpid()}).PeakWorkingSet64']))
        return dict(raw_MiB=round(log.stat().st_size / 2**20, 2), turns=count, build_s=round(build_s, 3),
                    unchanged_ms=round(refresh_ms, 2), snapshot_KiB=round((settings.data / SNAPSHOT).stat().st_size / 1024, 1),
                    peak_MiB=round(peak / 2**20, 1), cold_ms=round(indexed[0], 2),
                    recall_ms=round(statistics.median(indexed[1:]), 3), rg_ms=round(statistics.median(scanned[1:]), 3))


if __name__ == '__main__':
    if len(sys.argv) == 2:
        print(json.dumps(measure(int(sys.argv[1]))))
    else:
        print(platform.platform(), platform.processor(), sys.version.split()[0], flush=True)
        for size in (10, 50, 200):
            subprocess.run([sys.executable, '-X', 'utf8', __file__, str(size)], check=True)
