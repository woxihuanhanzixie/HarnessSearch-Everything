"""会话快照的构建与展示接口。旧快照可独立于本机配置查询。"""

import json
from datetime import datetime, timezone
from pathlib import Path

from .sessions import SNAPSHOT, build_sessions, cache_for


def build_with_status(settings):
    return build_sessions(settings)


def session_status(data: Path):
    path = data / SNAPSHOT
    turns = dict(codex=0, claude=0, agy=0)
    summary = dict(exists=False, built_at=None, logs=0, turns=turns, bad_lines=0, skipped_sources=None)
    if not path.is_file():
        return summary
    with cache_for(data).lock:
        snapshot = cache_for(data).read(data)
    stat = path.stat()
    summary.update(exists=True, built_at=datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                   logs=len(snapshot['logs']), skipped_sources=snapshot.get('skipped_sources'))
    for state in snapshot['logs'].values():
        turns[state['harness']] += len(state['turns'])
        summary['bad_lines'] += state['bad']
    # 旧快照只保存构建策略。单列今天缺失的来源，历史跳过情况保持未知。
    if snapshot.get('policy'):
        rules = json.loads(snapshot['policy'])
        sources = [('codex', p) for p in rules.get('codex_roots', [])]
        sources.extend(('claude', p) for p in rules.get('extra_claude_projects', []))
        sources.extend((h, rules.get(k)) for h, k in [('claude', 'claude_projects'), ('agy', 'agy_brain')])
        summary['currently_missing_sources'] = [dict(harness=h, path=p) for h, p in sources
                                                if p and not Path(p).is_dir()]
    meta = data / 'sessions.status.json'
    if meta.is_file():
        info = json.loads(meta.read_text('utf8'))
        if info.get('snapshot_signature') == [stat.st_ino, stat.st_size, stat.st_mtime_ns]:
            summary['skipped_sources'] = info['skipped_sources']
    return summary
