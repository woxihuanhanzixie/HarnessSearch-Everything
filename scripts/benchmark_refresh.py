"""热进程刷新与相同日志的空目录全量构建。只生成临时合成数据。"""

import json
import os
from dataclasses import replace
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from harnesssearch.config import load_settings, SessionRules
from harnesssearch.memory import index_for
from harnesssearch.sessions import refresh_sessions


def turn(number):
    event = dict(type='event_msg', timestamp=f'2025-09-{number + 1:02d}', payload=dict(
        type='item_completed', item=dict(type='UserMessage', content=f'合成帆船航次 {number}')))
    return (json.dumps(event) + '\n').encode()


def timed(settings):
    start = perf_counter()
    stats = refresh_sessions(settings)
    index = index_for(settings.data)
    return (perf_counter() - start) * 1000, stats, len(index.turns)


def measure(base, size):
    logs = base / 'logs'
    logs.mkdir(parents=True)
    rules = SessionRules((logs,), base / 'claude', (), (), (), base / 'agy', refresh_interval_sec=0, retention_days=36500)
    rules.claude_projects.mkdir()
    rules.agy_brain.mkdir()
    settings = replace(load_settings(), data=base / 'warm', sessions=rules)
    body = b''.join(turn(n) for n in range(8))
    for number in range(size):
        (logs / f'{number:04}.jsonl').write_bytes(body)
    _, _, total = timed(settings)
    assert total == 8 * size
    samples = dict(unchanged=[], append=[], full=[])
    for rep in range(3):
        elapsed, stats, _ = timed(settings)
        assert stats['bytes_read'] == stats['changed_logs'] == 0
        samples['unchanged'].append(elapsed)
        for number in range(3):
            with (logs / f'{number:04}.jsonl').open('ab') as stream:
                stream.write(turn(8 + rep))
        elapsed, stats, total = timed(settings)
        assert stats['added_turns'] == stats['changed_logs'] == 3 and stats['reparsed'] == 0
        samples['append'].append(elapsed)
        elapsed, stats, rebuilt = timed(replace(settings, data=base / f'full-{rep}'))
        assert rebuilt == total and stats['reparsed'] == size
        samples['full'].append(elapsed)
    return dict(logs=size, initial_turns=size * 8, samples=3,
                median_ms={k: round(median(v), 2) for k, v in samples.items()})


if __name__ == '__main__':
    os.environ['HARNESSSEARCH_AUTO_REFRESH'] = '1'  # 只影响此合成基准进程。
    with tempfile.TemporaryDirectory(prefix='hs-refresh-bench-') as folder:
        for scale in (50, 200, 1000):
            print(json.dumps(measure(Path(folder) / str(scale), scale)), flush=True)
