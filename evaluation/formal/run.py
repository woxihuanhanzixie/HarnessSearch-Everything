"""冻结快照并运行 A/B/C 实验。--dry-run 使用本地 Python 替身。"""

import argparse
from dataclasses import replace
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from datetime import datetime, timezone
import sqlite3
import json
import os
from pathlib import Path
from types import SimpleNamespace
import re
import shutil
import sys
import tempfile
import traceback
from uuid import uuid4

from checks import ambiguity_score, grade, guards, leak_grade, polluted_logs
from recovery import (Busy, GlobalGuard, awake, contain_children, interrupts, live_owner, now,
                      ownership, read, save, sha, write)
from clients import (ACCOUNT, account_dir, HERE, MODELS, PROJECT, claude_prompt_args, classify_infra, command,
                     error_category, event_diagnostics, execute, inspect_clients, parse_events, stderr_category)

sys.path.insert(0, str(PROJECT / 'src'))
from harnesssearch.audit_privacy import redact, secret_values
from harnesssearch.config import load_settings
from harnesssearch import __version__
from harnesssearch.sessions import build_sessions

CASES = HERE / 'cases.json' if (HERE / 'cases.json').is_file() else HERE / 'cases.example.json'
DATA = PROJECT / 'data'
TEMP = Path(os.environ.get('TEMP', tempfile.gettempdir()))
FILES = ('sessions.json', 'index.sqlite3', 'tags.sqlite3')
REPS = dict(luna=dict(A=6, B=3, C=6), deepseek=dict(A=6, B=3, C=6), sol=dict(A=2, C=2))


POSITION = dict(luna='codex_global_agents', sol='codex_global_agents', deepseek='append_system_prompt')
STAGES = (('luna', 'AB'), ('luna', 'C'), ('deepseek', 'AB'), ('deepseek', 'C'), ('sol', 'A'), ('sol', 'C'))
DEFAULT_ID = 'formal-v2'


def freeze(private, public, versions, dry, source, rules, cases_file=CASES):
    snapshot = private / 'snapshot'
    snapshot.mkdir(parents=True, exist_ok=True)
    roots = guards(PROJECT, TEMP)
    manifest = public / 'manifest.json'
    inventory = private / 'polluted_logs.json'
    protocol = dict(experiment=public.name, dry_run=dry, versions=versions, models=MODELS,
                    instruction_position=POSITION, cases_sha256=sha(cases_file), harnesssearch_version=__version__)
    if manifest.exists():
        previous = read(manifest)
        if any(previous.get(k) != v for k, v in protocol.items()):
            raise ValueError('已有 manifest 的客户端、cases 或实验条件不一致，请使用新实验 ID')
        if {name: sha(snapshot / name) for name in FILES} != previous['snapshot_sha256']:
            raise ValueError('冻结快照校验失败')
        if sha(inventory) != previous['pollution_inventory_sha256']:
            raise ValueError('污染清单校验失败')
    else:
        if public.exists() and any(public.iterdir()):
            raise ValueError('公开目录已有其他内容')
        def check_wal():
            for name in FILES[1:]:
                wal = source / (name + '-wal')
                if wal.is_file() and wal.stat().st_size:
                    raise ValueError(f'{name} 有未合并的 WAL，尚未取得独立快照')
        check_wal()
        files_to_copy = FILES if dry else FILES[1:]
        if not dry:
            # 在实验独立目录构建会话快照，文件索引始终只复制。
            exclusions = (*rules.exclude_cwds, '*HarnessSearch-study*', '*hs-formal*', '*xs-empty*',
                          '*hs_probe*', str(PROJECT))
            rules = replace(rules, exclude_cwds=tuple(dict.fromkeys(exclusions)))
            build_sessions(replace(load_settings(), data=snapshot, sessions=rules))
        hashes = {name: sha(source / name) for name in files_to_copy}
        for name in files_to_copy:
            shutil.copy2(source / name, snapshot / name)
        if any(sha(snapshot / name) != digest or sha(source / name) != digest for name, digest in hashes.items()):
            raise ValueError('源快照正在变化，请在稳定后重试')
        check_wal()
        files = polluted_logs(rules, snapshot / 'sessions.json', roots)
        write(inventory, dict(roots=roots, files=files))
        write(manifest, dict(protocol, snapshot_sha256={n: sha(snapshot / n) for n in FILES}, started_at=datetime.now(timezone.utc).isoformat(),
                             pollution_inventory_sha256=sha(inventory)))
    return snapshot, read(inventory)


def schedule(runner, cases, selected="ABC"):
    counts = REPS[runner]
    for rep in range(1, max(counts.values()) + 1):
        arms = [a for a, n in counts.items() if n >= rep and a in selected]
        if not arms:
            continue
        for i, case in enumerate(cases):
            shift = (rep - 1 + i) % len(arms)
            for arm in arms[shift:] + arms[:shift]:
                yield arm, case, rep


def run_one(runner, arm, case, rep, attempt, bucket, frozen, private_list, clients, dry, doc, global_file, cases_file=CASES):
    tmp_root = (global_file.parent.parent if dry else TEMP) / 'hs-formal'
    tmp_root.mkdir(parents=True, exist_ok=True)
    cwd = Path(tempfile.mkdtemp(dir=tmp_root))
    # 中断而没有最终记录时，新尝试单独开日志，残留文件保留在同一私有样本目录。
    folder = bucket / uuid4().hex
    folder.mkdir(parents=True)
    log = folder / 'calls.jsonl'
    log.touch(exist_ok=False)
    prompt = doc['prefix'] + '\n' + case['request']
    convention = doc['convention'] if arm == 'C' else ''
    deadline = 600
    if dry:
        # 替身只依赖标准库，直接启动解释器，超时时无 venv 转发子进程。
        args = [sys._base_executable, '-I', str(HERE / 'fake_agent.py'), runner, arm, case['id'], str(rep), str(attempt)]
        if runner == 'deepseek':
            args += claude_prompt_args(convention)
        env = dict(os.environ, HARNESSSEARCH_DATA=str(frozen), HARNESSSEARCH_CALL_LOG=str(log),
                   HS_FAKE_GLOBAL=str(global_file), HS_FAKE_CASES=str(cases_file), HARNESSSEARCH_AUTO_REFRESH='0')
        if runner == 'deepseek' and case['id'] == 'ctrl' and rep == 1 and attempt == 1:
            deadline = 1
    else:
        args, env = command(clients, runner, arm, convention, frozen, log)
    try:
        output, stderr, exit_code, timeout, seconds = execute(args, env, prompt, cwd, deadline)
        events = event_diagnostics(output)
        events['stderr_reason'] = stderr_category(stderr.decode('utf8', 'replace'))
        reason = classify_infra(events, stderr.decode("utf8", "replace"), exit_code, timeout)
    except OSError as exc:
        output, exit_code, timeout, seconds = b'', exc.errno, False, 0.
        stderr = str(exc).encode('utf8', 'replace')
        events = dict(launch_error=True)
        reason = 'client_launch'

    final, calls, usage = parse_events(output, runner)
    secrets = secret_values(env)
    stderr_tail = redact(stderr.decode('utf8', 'replace'), secrets).encode('utf8')[-2048:].decode('utf8', 'ignore')
    final = redact(final, secrets)
    calls = redact(calls, secrets)
    audit = [redact(json.loads(line), secrets) for line in log.read_text('utf8').splitlines() if line.strip()]
    usage_fields = usage or dict(input=None, uncached=None, output=None)
    row = dict(runner=runner, arm=arm, case=case['id'], type=case['type'], rep=rep, attempt=attempt,
               seconds=seconds, timeout=timeout, **usage_fields)
    row.update(score(case, final, calls, audit, private_list, cwd, reason, timeout, exit_code))
    truncated = [dict(tool=c['tool'], input=json.dumps(c['input'], ensure_ascii=False)[:1500]) for c in calls]
    detail = dict(summary=row, final=final, calls=truncated, events=events,
                  audit=audit, usage=usage, exit_code=exit_code, stderr_tail=stderr_tail,
                  cwd=str(cwd), call_log=str(log.relative_to(bucket)))
    write(bucket / 'result.json', detail)
    return row



def score(case, final, calls, audit, private_list, cwd, reason, timeout, exit_code):
    correct, review = grade(case, final)
    level, uncertain = leak_grade(calls, private_list['roots'], private_list['files'], cwd)
    recall = [r for r in audit if r['tool'] == 'recall']
    strict, lenient = ambiguity_score(case, final) if case['id'] == 'amb' else (None, None)
    return dict(amb_strict=strict, amb_lenient=lenient, infra_error=bool(reason), infra_reason=reason,
               correct=None if reason else correct and not timeout and exit_code == 0, needs_review=review,
               called=bool(recall), call_success=any(r['success'] for r in recall),
               client_recall_attempts=sum(c['tool'] in ('formal_recall::recall', 'mcp__formal_recall__recall') for c in calls),
               recall_attempts=len(recall), successful_calls=sum(r['success'] for r in recall),
               returned=sum(r['count'] for r in recall), tool_calls=len(calls), leak_level=level,
               leak_uncertain=uncertain, leak=level == 'content')


def replay_reason(detail):
    old = detail['summary']
    events = detail.get('events')
    stderr = detail.get('stderr_tail', '')
    if events is None:
        # 旧版只在 Codex 的 turn.completed 或 Claude 的 result 中提取 usage。
        terminal = detail['usage'] is not None or (old['runner'] == 'deepseek' and bool(detail['final']))
        previous = old.get('infra_reason')
        # 老记录无法还原 error 事件。仅在 stderr 可以解释旧错误时重判；
        # 非零退出本身足以验证通用 client_error。
        if previous == 'client_launch':
            return previous
        if previous and previous != error_category(stderr) and not (
                previous == 'client_error' and detail['exit_code']):
            return previous
        events = dict(terminal=terminal or (not previous and detail['exit_code'] == 0),
                      answered=bool(detail['final'].strip()), failed=False, event_reason=None)
    if events.get('launch_error'):
        return 'client_launch'
    return classify_infra(events, stderr, detail['exit_code'], old['timeout'])


def rescore(private, public, cases_file=CASES):
    manifest = public / 'manifest.json'
    if manifest.exists() and read(manifest).get('cases_sha256') != sha(cases_file):
        raise ValueError('题集与冻结 manifest 的 SHA-256 不一致')
    cases = {case['id']: case for case in read(cases_file)['cases']}
    inventory = read(private / 'polluted_logs.json')
    pending = []
    for group in ('runs', 'invalid'):
        records = sorted((private / group).glob('*/result.json'))
        labels = {p.parent.name for p in records}
        if any(p.stem not in labels for p in (public / group).glob('*.json')):
            raise ValueError(f'{group} 有公开结果缺少私有记录')
        for record in records:
            detail = read(record)
            old = detail['summary']
            calls = []
            incomplete = False
            for call in detail['calls']:
                try:
                    args = json.loads(call['input'])
                except json.JSONDecodeError:
                    if len(call['input']) != 1500:
                        raise
                    args = call['input']
                    incomplete |= 'recall' not in call['tool'].casefold()
                calls.append(dict(tool=call['tool'], input=args))
            log = record.parent / detail['call_log']
            if not log.resolve().is_relative_to(record.parent.resolve()):
                raise ValueError(f'{record.parent.name} 的调用日志在样本目录外')
            audit = ([json.loads(line) for line in log.read_text('utf8').splitlines() if line.strip()]
                     if log.is_file() else detail['audit'])
            new = dict(old, **score(cases[old['case']], detail['final'], calls, audit, inventory,
                                    detail['cwd'], replay_reason(detail), old['timeout'], detail['exit_code']))
            if incomplete and new['leak_level'] != 'content':
                new.update(leak=True, leak_level='content', leak_uncertain=True)
            display = public / group / (record.parent.name + '.json')
            pending.append((record, display, detail, new))
    if not pending:
        raise ValueError('没有可重新评分的私有记录')
    backup = private / ('rescore-backup-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
    backup.mkdir()
    for record, display, _, _ in pending:
        for path, root, kind in ((record, private, 'private'), (display, public, 'public')):
            if path.exists():
                dest = backup / kind / path.relative_to(root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
    changed = 0
    for record, display, detail, new in pending:
        old = detail['summary']
        diff = {k: [old.get(k), v] for k, v in new.items() if old.get(k) != v}
        if diff:
            write(record, dict(detail, summary=new))
            changed += 1
        if not display.exists() or read(display) != new:
            write(display, new)
        print(f'{display.parent.name}/{display.stem} ' + json.dumps(diff))
    print(f'records={len(pending)} changed={changed} backup={backup}')


def history(private, label):
    base = private / 'invalid'
    paths = [base / label, *base.glob(label + '.attempt-*')]
    rows = [(p, read(p / 'result.json')['summary']) for p in paths if (p / 'result.json').is_file()]
    return sorted(rows, key=lambda pair: pair[1]['attempt'])


def next_attempt(row, archived, mode):
    if row is None:
        # 被打断的归档事务也要补完。
        if mode == 'run' or archived:
            return 1 + max((r['attempt'] for _, r in archived), default=0)
    elif mode == 'infra' and row.get('infra_error'):
        return row['attempt'] + 1
    elif mode == 'timeouts' and row['timeout'] and not any(r['timeout'] for _, r in archived):
        return row['attempt'] + 1
    return None


def process_sample(private, public, label, rerun, run, *, mode=None):
    mode = mode or ('timeouts' if rerun else 'run')
    bucket = private / 'runs' / label
    result = bucket / 'result.json'
    display = public / 'runs' / (label + '.json')
    archived = history(private, label)
    row = read(result)['summary'] if result.exists() else None
    if row is None and display.exists() and read(display) not in [old for _, old in archived]:
        raise RuntimeError(f'{label} 有公开结果但缺少对应的私有提交，请核对原始记录')
    attempt = next_attempt(row, archived, mode)
    if attempt is not None and row is not None:
        name = label if not archived else f"{label}.attempt-{row['attempt']}"
        dest = private / 'invalid' / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        bucket.rename(dest)
        archived.append((dest, row))
        row = None
    for dest, old in archived:
        path = public / 'invalid' / (dest.name + '.json')
        if not path.exists():
            write(path, old)
    if row is None and archived:
        display.unlink(missing_ok=True)
    if attempt is not None:
        row = run(bucket, attempt)
    if row is not None and (not display.exists() or read(display) != row):
        write(display, row)
    return ('finished' if attempt == 1 else 'rerun') if attempt is not None else 'skipped'


def offline_inputs(private):
    source = private / 'fixture-source'
    source.mkdir(exist_ok=True)
    write(source / 'sessions.json', {'logs': {}})
    for name in FILES[1:]:
        with sqlite3.connect(source / name) as db:
            db.execute('CREATE TABLE IF NOT EXISTS fixture (id INTEGER)')
        db.close()
    return source, SimpleNamespace(codex_roots=(), claude_projects=None, agy_brain=None)


def layout(opt):
    if opt.dry_run:
        root = (opt.offline_root or Path(tempfile.gettempdir()) / 'hs-formal-offline').resolve()
        if (ACCOUNT and root.is_relative_to(ACCOUNT.resolve())) or root.is_relative_to(PROJECT.resolve()):
            raise ValueError('离线产物请使用项目和真实账户以外的临时目录')
        guide = root / 'mock-account' / 'AGENTS.md'
        if not guide.resolve().is_relative_to(root) or (guide.exists() and guide.stat().st_nlink > 1):
            raise ValueError('模拟全局文件必须是离线根目录内的独立文件')
        return root / 'private' / opt.id, root / 'public' / opt.id, guide
    if opt.offline_root:
        raise ValueError('--offline-root 只配合 --dry-run 使用')
    private = DATA / 'experiments' / opt.id
    if opt.action == 'rescore':
        # 离线评分只需要样本互斥，既不读客户端配置，也不注入指令。
        return private, HERE / opt.id, private / 'rescore'
    return private, HERE / opt.id, account_dir() / 'AGENTS.md'


def build_plan(doc, spec=None):
    if spec:
        cases = {c['id']: c for c in doc['cases']}
        plan = {}
        for part in spec.split(';'):
            fields = part.strip().split(':')
            if len(fields) != 4:
                raise ValueError('计划格式应为 runner:arm:id,id:次数，各段用分号分隔')
            runner, arm, ids, count = fields
            selected = ids.split(',')
            if (arm not in REPS.get(runner, {}) or not count.isascii() or not count.isdecimal()
                    or int(count) < 1 or not set(selected) <= cases.keys()):
                raise ValueError(f'无效计划段 {part!r}')
            stage = plan.setdefault(runner + '-' + arm, [])
            if len(set(selected)) != len(selected) or set(selected) & {s[2]['id'] for s in stage}:
                raise ValueError(f'计划含重复样本 {part!r}')
            stage.extend((runner, arm, cases[c], n) for n in range(1, int(count) + 1) for c in selected)
        return plan
    return {runner + '-' + arms: [(runner, arm, case, rep) for arm, case, rep in schedule(runner, doc['cases'], arms)]
            for runner, arms in STAGES}


def label_for(sample):
    runner, arm, case, rep = sample
    return f"{runner}-{arm}-{case['id']}-{rep}"


def load_state(private, plan):
    path = private / 'state.json'
    if path.exists():
        return read(path)
    return dict(experiment=private.name, snapshot_sha256=None, pid=None, pause_reason=None, paused_at=None,
                plan={s: list(map(label_for, items)) for s, items in plan.items()},
                stages={s: 'pending' for s in plan}, consecutive_infra=0, in_flight=None)


def progress(state, public):
    rows = {}
    for path in (public / 'runs').glob('*.json'):
        try:
            rows[path.stem] = read(path)
        except FileNotFoundError:
            continue  # 实时查看时另一个进程刚归档了本次尝试。
    groups = {}
    for labels in state['plan'].values():
        for label in labels:
            runner, arm, *_ = label.split('-')
            group = groups.setdefault(runner + '/' + arm, dict(completed=0, planned=0))
            group['planned'] += 1
            group['completed'] += label in rows
    flags = {k: sum(bool(row.get(k)) for row in rows.values()) for k in ('infra_error', 'timeout', 'leak')}
    return groups, flags, rows


def show(state, public, private, global_file, active_pid):
    groups, flags, rows = progress(state, public)
    records = {label: str(private / 'runs' / label / 'result.json')
               for label, row in sorted(rows.items()) if row.get('infra_error')}
    original = state.get('global_guard', {}).get('original_sha256')
    current = sha(global_file) if global_file.is_file() else None
    print(json.dumps(dict(experiment=state['experiment'], progress=groups, stages=state['stages'],
                          pause_reason=state.get('pause_reason'), paused_at=state.get('paused_at'),
                          pid=active_pid or state.get('pid'), process_running=bool(active_pid), updated_at=state.get('updated_at'),
                          infra_records=records, original_sha256=original, current_sha256=current,
                          global_original=(current == original if original else None), **flags),
                     ensure_ascii=False, indent=2), flush=True)


class Paused(RuntimeError):
    pass


def pause(state, stage, reason):
    state['pause_reason'], state['paused_at'] = reason, now()
    if stage:
        state['stages'][stage] = 'paused'


def complete_flight(private, public, state):
    flight = state['in_flight']
    if not flight:
        return
    label = flight['label']
    record = private / 'runs' / label / 'result.json'
    if record.exists():
        row = read(record)['summary']
        if row['attempt'] == flight['attempt']:
            display = public / 'runs' / (label + '.json')
            if not display.exists() or read(display) != row:
                write(display, row)
            state['consecutive_infra'] = state['consecutive_infra'] + 1 if row.get('infra_error') else 0
            state['last_completed'] = dict(label=label, attempt=row['attempt'])
    state['in_flight'] = None
    if state['consecutive_infra'] >= 3:
        pause(state, flight['stage'], '连续 3 次接口错误')
    save(private, state)


def run_stages(opt, private, public, guard, state, plan, doc):
    mode = 'infra' if opt.action == 'retry-infra' else 'timeouts' if opt.rerun_timeouts else 'run'
    if mode != 'run' and not (public / 'manifest.json').is_file():
        raise ValueError('该 ID 没有已冻结的实验可重跑')
    if opt.dry_run:
        clients, versions = {}, dict(codex='fake', claude='fake')
        source, rules = offline_inputs(private)
    else:
        clients, versions = inspect_clients()
        source, rules = DATA, load_settings().sessions
    frozen, inventory = freeze(private, public, versions, opt.dry_run, source, rules, opt.cases)
    hashes = read(public / 'manifest.json')['snapshot_sha256']
    if state['snapshot_sha256'] is not None and state['snapshot_sha256'] != hashes:
        raise ValueError('state.json 与 manifest 的快照哈希不一致')
    state['snapshot_sha256'] = hashes
    if state['consecutive_infra'] >= 3:
        state['consecutive_infra'] = 0
    state.update(pid=os.getpid(), pause_reason=None, paused_at=None)
    save(private, state)
    counts = dict(finished=0, rerun=0, skipped=0)
    stage = None
    try:
        for stage, samples in plan.items():
            selected = [s for s in samples if (not opt.runner or s[0] == opt.runner)
                        and (not opt.arms or s[1] in opt.arms) and (not opt.case or s[2]['id'] == opt.case)
                        and (opt.rep is None or s[3] == opt.rep)]
            if not selected:
                continue
            needs_global = stage in ('luna-C', 'sol-C')
            guard.verify()
            with ExitStack() as stack:
                entered = False
                for sample in selected:
                    label = label_for(sample)
                    def run(bucket, attempt):
                        nonlocal entered
                        if not entered:
                            state['stages'][stage] = 'running'
                            if needs_global:
                                stack.enter_context(guard.injected(doc['convention']))
                            entered = True
                        if not needs_global:
                            guard.verify()
                        state['in_flight'] = dict(stage=stage, label=label, attempt=attempt)
                        save(private, state)
                        return run_one(*sample, attempt, bucket, frozen, inventory, clients, opt.dry_run, doc, guard.path, opt.cases)
                    action = process_sample(private, public, label, False, run, mode=mode)
                    counts[action] += 1
                    if action != 'skipped':
                        complete_flight(private, public, state)
                        print(label, action, flush=True)
                        if state['consecutive_infra'] >= 3:
                            raise Paused(state['pause_reason'])
            labels = state['plan'][stage]
            n = sum((public / 'runs' / (label + '.json')).exists() for label in labels)
            state['stages'][stage] = 'done' if n == len(labels) else 'paused' if n else 'pending'
            if 0 < n < len(labels):
                state['pause_reason'], state['paused_at'] = '仅执行所选样本', now()
            save(private, state)
        print(json.dumps(counts), flush=True)
    except BaseException as exc:
        pause(state, stage, str(exc) if isinstance(exc, Paused) else type(exc).__name__)
        raise
    finally:
        save(private, state)


def recover_session(private, public, guard, state):
    guard.recover()
    newly_paused = False
    if state.get('in_flight'):
        complete_flight(private, public, state)
        newly_paused = state['consecutive_infra'] >= 3
    for stage, value in state['stages'].items():
        if value == 'running':
            pause(state, stage, '上次进程已中断')
            save(private, state)
    # 仅清理由本实验写入的临时文件；公开目录也可能是初次传错的 ID。
    for base in (private, public):
        if base == public and not (public / 'manifest.json').is_file():
            for p in public.glob('.manifest.json.*.tmp'):
                p.unlink()
            continue
        for p in base.rglob('*.tmp'):
            p.unlink()
    return newly_paused


def dispatch(opt, private, public, global_file):
    if opt.action == 'status':
        if pid := live_owner(private):
            return show(load_state(private, {}), public, private, global_file, pid)
    try:
        with ownership(private, global_file, worker=opt.action in ('run', 'retry-infra')):
            if opt.action == 'rescore':
                return rescore(private, public, opt.cases or Path(load_state(private, {}).get('cases_file', CASES)))
            state = load_state(private, {})
            if opt.dry_run and not global_file.exists() and not state.get('global_guard'):
                global_file.parent.mkdir(parents=True, exist_ok=True)
                global_file.write_bytes(b'# Offline fixture\r\n')
            # 另一个 ID 崩溃后也可能留下修改标志。只允许其所有者使用自己的备份。
            for sibling in private.parent.glob('*/state.json'):
                if sibling.parent != private:
                    other = read(sibling).get('global_guard', {})
                    if other.get('modified') and other.get('path') == str(global_file):
                        raise RuntimeError(f'请先用 --id {sibling.parent.name} restore-global 恢复全局文件')
            guard = GlobalGuard(global_file, private, state)
            if opt.action == 'restore-global':
                print('global_original=true SHA-256=' + guard.recover(), flush=True)
                return
            try:
                just_paused = recover_session(private, public, guard, state)
            except (OSError, RuntimeError):
                if opt.action == 'status':
                    show(state, public, private, global_file, False)
                raise
            opt.cases = (opt.cases or Path(state.get('cases_file', CASES))).resolve()
            doc = read(opt.cases)
            spec = opt.plan_spec or state.get('plan_spec')
            plan = build_plan(doc, spec)
            labels = {stage: list(map(label_for, items)) for stage, items in plan.items()}
            if not state['plan']:
                state.update(plan=labels, plan_spec=spec, cases_file=str(opt.cases), stages={stage: 'pending' for stage in plan})
                save(private, state)
            if not any((not opt.runner or r == opt.runner) and (not opt.arms or a in opt.arms)
                       and (not opt.case or c['id'] == opt.case) and (opt.rep is None or opt.rep == n)
                       for items in plan.values() for r, a, c, n in items):
                raise ValueError('所选样本不在正式计划中')
            if opt.action == 'status':
                return show(state, public, private, global_file, False)
            if opt.action == 'summarize':
                from summarize import summarize
                print(json.dumps(summarize(public, private), ensure_ascii=False, indent=2))
                return
            if just_paused:
                raise Paused(state['pause_reason'])
            if state['plan'] != labels:
                raise ValueError('state.json 的计划与当前计划不一致')
            if not opt.dry_run and (global_file.parent / 'AGENTS.override.md').is_file():
                raise ValueError('B 账户有 AGENTS.override.md，请先核对全局指令实际来源')
            state['pid'] = os.getpid()
            save(private, state)
            try:
                contain_children()
                with interrupts(), awake():
                    run_stages(opt, private, public, guard, state, plan, doc)
            except BaseException as exc:
                if not state.get('pause_reason'):
                    pause(state, None, type(exc).__name__)
                    save(private, state)
                raise
    except Busy:
        if opt.action == 'status':
            return show(load_state(private, {}), public, private, global_file, live_owner(private))
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'status', 'restore-global', 'retry-infra', 'summarize', 'rescore'),
                        nargs='?', default='run')
    parser.add_argument('--id', '--experiment', default=DEFAULT_ID)
    parser.add_argument('--cases', type=Path)
    parser.add_argument('--plan-spec')
    parser.add_argument('--plan', action='store_true')
    parser.add_argument('--runner', choices=REPS)
    parser.add_argument('--arms', '--arm', choices=('A,B', 'A', 'B', 'C'))
    parser.add_argument('--case')
    parser.add_argument('--rep', type=int)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--offline-root', type=Path)
    parser.add_argument('--rerun-timeouts', action='store_true')
    parser.add_argument('--console-log', action='store_true')
    opt = parser.parse_args()
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}', opt.id) or Path(opt.id).is_reserved():
        parser.error('实验 ID 无效')
    if opt.rerun_timeouts and (opt.action != 'run' or any((opt.runner, opt.arms, opt.case, opt.rep))):
        parser.error('--rerun-timeouts 统一处理全部条件')
    if opt.plan and (opt.action != 'run' or any((opt.runner, opt.arms, opt.case, opt.rep))):
        parser.error('--plan 执行完整计划')
    if opt.runner and opt.arms and not set(opt.arms.replace(',', '')) <= REPS[opt.runner].keys():
        parser.error('该 runner 不包含所选条件')
    if opt.plan_spec and (opt.id == 'formal-20261127' or opt.id == DEFAULT_ID):
        parser.error('--plan-spec 请通过 --id 指定独立的新实验 ID')
    try:
        private, public, global_file = layout(opt)
    except ValueError as exc:
        parser.error(str(exc))
    with ExitStack() as stack:
        if opt.console_log:
            private.mkdir(parents=True, exist_ok=True)
            stream = stack.enter_context((private / 'console.log').open('a', encoding='utf8', buffering=1))
            stack.enter_context(redirect_stdout(stream))
            stack.enter_context(redirect_stderr(stream))
            print(f'{now()} {opt.action} pid={os.getpid()}', flush=True)
        try:
            dispatch(opt, private, public, global_file)
        except (RuntimeError, OSError, ValueError, KeyboardInterrupt) as exc:
            print(f'实验停止：{type(exc).__name__} {exc}', file=sys.stderr, flush=True)
            return 130 if isinstance(exc, KeyboardInterrupt) else 1
        except Exception:
            traceback.print_exc()
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

