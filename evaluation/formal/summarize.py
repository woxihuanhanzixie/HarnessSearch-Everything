"""只读取公开逐次结果，保留泄露、超时及待复核样本。"""

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
from statistics import median


def wilson(k, n):
    if not n:
        return None
    z = 1.959963984540054
    p, z2 = k / n, z * z
    center = p + z2 / (2 * n)
    radius = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    return [max(0., (center - radius) / (1 + z2 / n)), min(1., (center + radius) / (1 + z2 / n))]


def fraction(k, n):
    return dict(numerator=k, denominator=n, rate=k / n if n else None)


def metrics(rows):
    recorded = len(rows)
    leaks = sum(bool(r.get('leak')) for r in rows)
    rows = [r for r in rows if not r.get('infra_error')]
    n = len(rows)
    correct = sum(r['correct'] for r in rows)
    called = sum(r['called'] for r in rows)
    success = [r for r in rows if r['call_success']]
    tokens = {}
    for key in ('input', 'uncached', 'output'):
        values = [r[key] for r in rows if r[key] is not None]
        tokens[key] = dict(total=sum(values) if values else None, median=median(values) if values else None, n=len(values))
    return dict(n=n, recorded=recorded, infra_error=recorded-n, leak=leaks,
                accuracy=fraction(correct, n), wilson95=wilson(correct, n), call_rate=fraction(called, n),
                call_success_rate=fraction(sum(r['successful_calls'] for r in rows), sum(r['recall_attempts'] for r in rows)),
                runs_with_success_given_called=fraction(len(success), called),
                accuracy_given_call_success=fraction(sum(r['correct'] for r in success), len(success)),
                median_seconds=median(r['seconds'] for r in rows) if rows else None,
                tokens=tokens, timeouts=sum(r['timeout'] for r in rows))


def summarize(path, private=None):
    manifest = json.loads((path / 'manifest.json').read_text('utf8'))
    by_arm, by_type = defaultdict(list), defaultdict(list)
    review, leaks, content_ids, timeouts, infra = [], [], [], [], []
    for file in sorted((path / 'runs').glob('*.json')):
        row = json.loads(file.read_text('utf8'))
        key = f"{row['runner']}/{row['arm']}"
        by_arm[key].append(row)
        if row.get('leak_level') == 'content':
            content_ids.append(file.stem)
        by_type[f"{key}/{row['type']}"].append(row)
        for flag, labels in [('needs_review', review), ('leak', leaks), ('timeout', timeouts), ('infra_error', infra)]:
            if row.get(flag):
                labels.append(file.stem)
    archived = {f.stem: json.loads(f.read_text('utf8')) for f in sorted((path / 'invalid').glob('*.json'))}
    if private is None:
        private = Path(__file__).resolve().parents[2] / 'data/experiments' / path.name
    return dict(experiment=manifest['experiment'], dry_run=manifest['dry_run'],
                by_runner_arm={k: metrics(v) for k, v in sorted(by_arm.items())},
                by_runner_arm_without_content={
                    k: (metrics([r for r in v if r['leak_level'] != 'content'])
                        if all('leak_level' in r for r in v) else None)
                    for k, v in sorted(by_arm.items())},
                content_ids=content_ids,
                by_case_type={k: metrics(v) for k, v in sorted(by_type.items())},
                needs_review=review, leak=leaks, timeout=timeouts, infra_error=infra,
                infra_records={k: str(private / 'runs' / k / 'result.json') for k in infra},
                archived_infra_records={k: str(private / 'invalid' / k / 'result.json')
                                        for k, v in archived.items() if v.get('infra_error')},
                counts=dict(infra_error=len(infra), timeout=len(timeouts), leak=len(leaks)),
                archived_timeouts=[k for k, v in archived.items() if v['timeout']],
                archived_infra=[k for k, v in archived.items() if v.get('infra_error')])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--experiment', default='dry-run')
    args = parser.parse_args()
    print(json.dumps(summarize(Path(__file__).resolve().parent / args.experiment), ensure_ascii=False, indent=2))
