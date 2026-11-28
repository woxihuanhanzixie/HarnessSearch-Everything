'''候选检索基准：在同一张合成事件表上比较逐轮扫描与内存倒排，核对有序命中。'''

import argparse
import gc
import json
import os
import platform
import statistics
import sys
import tracemalloc
from pathlib import Path
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from harnesssearch.memory import MemoryIndex
from harnesssearch.search import clean_groups
from harnesssearch.text import normalize, words


def make_logs(size):
    turns = []
    for turn in range(size):
        code = 'warm_cache' if turn % 2 == 0 else 'coldRun'
        note = '索引复核' if turn % 3 == 0 else '索引待核'
        turns.append(dict(user=f'{code} {note}', files=['demo/OrbitProbe.md'] if turn == size - 1 else [],
                          time='2025-01-01'))
    return {'fiction': dict(harness='codex', session_id='demo', turns=turns)}


def cases(size):
    return [([['ＯＲＢＩＴ']], 'all', lambda turn: int(turn == size - 1)),
            ([['CACHE', 'warm_cache'], ['引复']], 'any', lambda turn: int(turn % 2 == 0) + int(turn % 3 == 0)),
            ([['CACHE', 'warm_cache'], ['引复']], 'all', lambda turn: 2 * int(turn % 6 == 0)),
            ([['核']], 'any', lambda turn: 1),
            ([['orb']], 'any', lambda turn: 0),
            ([['索引核']], 'all', lambda turn: 0)]


def scan_build(logs):
    rows = []
    for _, state in sorted(logs.items()):
        for event in state['turns']:
            text = '\n'.join((event['user'], *event['files']))
            rows.append((normalize(text), {token for _, token in words(text)}))
    return rows


def scan(rows, groups, mode):
    terms = [[(term, term.isascii() and term.replace('_', '').isalnum()) for term in group] for group in groups]
    hits = []
    for turn, (text, tokens) in enumerate(rows):
        count = 0
        for group in terms:
            for term, exact in group:
                if term in (tokens if exact else text):
                    count += 1
                    break
            else:
                if mode == 'all':
                    break
        if count and (mode == 'any' or count == len(groups)):
            hits.append((turn, count))
    return hits


def timed(call, *args):
    start = perf_counter_ns()
    value = call(*args)
    return value, (perf_counter_ns() - start) / 1e6


def measure(size):
    logs = make_logs(size)
    builders = {'scan': scan_build, 'index': MemoryIndex}
    build = {key: [] for key in builders}
    peaks = {}
    for repeat in range(4):
        for key in list(builders)[::1 if repeat % 2 == 0 else -1]:
            gc.collect()
            value, elapsed = timed(builders[key], logs)
            build[key].append(elapsed)
            del value
    for key, builder in builders.items():
        gc.collect()
        tracemalloc.start()
        try:
            value = builder(logs)
            peaks[key] = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        del value
    rows, index = scan_build(logs), MemoryIndex(logs)
    queries = []
    for groups, mode, oracle in cases(size):
        wanted = [(turn, count) for turn in range(size) if (count := oracle(turn))]
        cleaned = clean_groups(groups)
        calls = {'scan': (scan, rows, cleaned, mode), 'index': (index.candidates, cleaned, mode, None, None, None)}
        samples = {key: [] for key in calls}
        for repeat in range(9):
            for key in list(calls)[::1 if repeat % 2 == 0 else -1]:
                result, elapsed = timed(*calls[key])
                if result != wanted:
                    raise AssertionError(f'{size}/{groups}/{mode}/{key}: ordered hits differ from fixture')
                if repeat:
                    samples[key].append(elapsed)
                del result
        queries.append(dict(groups=groups, mode=mode, hits=len(wanted), samples_ms=samples,
                            median_ms={key: statistics.median(values) for key, values in samples.items()}))
    return dict(turns=size, build_samples_ms=build, build_peak_bytes=peaks, queries=queries,
                build_median_ms={key: statistics.median(values) for key, values in build.items()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='新 JSON 路径；默认输出到终端')
    args = parser.parse_args()
    report = dict(platform=platform.platform(), processor=platform.processor(), python=sys.version,
                  hash_seed=os.environ.get('PYTHONHASHSEED', 'random'),
                  runs=[measure(size) for size in (128, 1024, 4096)])
    if args.output:
        with args.output.open('x', encoding='utf8') as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
