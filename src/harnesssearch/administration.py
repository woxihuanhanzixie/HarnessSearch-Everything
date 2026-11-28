"""Windows 安装向导和日常维护。客户端的修改命令统一从 run_external 执行。"""
import json
import locale
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path

from . import config
from .logs import write_log
from .sessions import build_sessions, snapshot_lock
from .storage import build, open_index

TASK = 'HarnessSearch-Maintain'
CONVENTION = '用户提及过去做过的工作且未给路径时，先调用 HarnessSearch 的 recall 核对出处。'


def run_external(args, env):
    executable = shutil.which(args[0], path=env.get('PATH'))
    if not executable:
        raise FileNotFoundError(f'找不到 {args[0]}，请安装客户端或检查 PATH')
    result = subprocess.run([executable, *args[1:]], env=env, capture_output=True, timeout=60)
    def decode(raw):
        for codec in ('utf-8-sig', 'oem' if os.name == 'nt' else locale.getpreferredencoding(False)):
            try:
                return raw.decode(codec).strip()
            except UnicodeError:
                continue
        return raw.decode(errors='replace').strip()
    return result.returncode, decode(result.stdout), decode(result.stderr)


def entry():
    script = config.HOME / 'scripts/harnesssearch.py' if config.in_checkout() else Path(__file__).with_name('cli.py')
    return [sys.executable, '-X', 'utf8', str(script)]


@dataclass(frozen=True)
class Client:
    kind: str
    home: Path

    def env(self):
        env = os.environ.copy()
        if self.kind == 'codex':
            env['CODEX_HOME'] = str(self.home)
        elif self.kind == 'claude':
            # 默认账户与自定义目录使用各自的用户级配置。
            if self.home == Path.home() / '.claude':
                env.pop('CLAUDE_CONFIG_DIR', None)
            else:
                env['CLAUDE_CONFIG_DIR'] = str(self.home)
        return env

    def sources(self):
        if self.kind == 'codex':
            return [self.home / 'sessions', self.home / 'archived_sessions']
        return [self.home / ('projects' if self.kind == 'claude' else 'antigravity-cli/brain')]

    def guide_path(self):
        return self.home / {'codex': 'AGENTS.md', 'claude': 'CLAUDE.md', 'agy': 'GEMINI.md'}[self.kind]

    def registration(self):
        servers = {}
        if self.kind == 'codex':
            path = self.home / 'config.toml'
            if path.is_file():
                with path.open('rb') as stream:
                    servers = tomllib.load(stream).get('mcp_servers', {})
        else:
            if self.kind == 'agy':
                path = self.home / 'config/mcp_config.json'
            else:
                path = (self.home.parent if self.home == Path.home()/'.claude' else self.home) / '.claude.json'
            if path.is_file():
                servers = json.loads(path.read_text('utf-8-sig')).get('mcpServers', {})
        return next((name for name in servers if name.casefold() == 'harnesssearch'), None)

    def command(self, add, name='harnesssearch'):
        args = [self.kind, 'mcp', 'add' if add else 'remove']
        if self.kind == 'claude':
            args += ['--scope', 'user']
        args += [name]
        return args + ['--', *entry(), 'serve'] if add else args


def clients():
    profile = Path.home()
    paths = [('codex', profile/'.codex'), ('claude', profile/'.claude')]
    for kind, var in [('codex', 'CODEX_HOME'), ('claude', 'CLAUDE_CONFIG_DIR')]:
        if os.getenv(var):
            paths.append((kind, Path(os.environ[var])))
    paths.extend(('codex', p) for p in sorted((profile/'.codex-profiles').glob('*/codex-home')))
    detected = list(dict.fromkeys(Client(k, p.resolve()) for k, p in paths if p.is_dir()))
    gemini = profile/'.gemini'
    if (gemini/'antigravity-cli').is_dir() or shutil.which('agy'):
        detected.append(Client('agy', gemini))
    return detected


def confirm(prompt, default=False):
    value = input(f'{prompt} [{"Y/n" if default else "y/N"}] ').strip().lower()
    return value in ('y', 'yes', '是') if value else default


def toml_value(value):
    if isinstance(value, dict):
        return '{' + ', '.join(f'{toml_value(k)} = {toml_value(v)}' for k, v in value.items()) + '}'
    if isinstance(value, list):
        return '[' + ', '.join(toml_value(v) for v in value) + ']'
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float):
        return repr(value)
    return json.dumps(value, ensure_ascii=False)


def write_settings(path, values, previous):
    values = values.copy()
    rules = values.pop('sessions')
    lines = [f'{toml_value(k)} = {toml_value(v)}' for k, v in values.items()]
    lines += ['', '[sessions]', *(f'{toml_value(k)} = {toml_value(v)}' for k, v in rules.items())]
    body = '\n'.join(lines) + '\n'
    tomllib.loads(body)
    path.parent.mkdir(parents=True, exist_ok=True)
    with snapshot_lock(path.parent, True, path.name+'.lock'):
        if (path.read_bytes() if path.exists() else None) != previous:
            raise ValueError('配置在向导运行期间发生变化，请重新运行 init 合并最新配置。')
        if path.exists():
            backup = path.with_suffix('.toml.'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.bak')
            shutil.copy2(path, backup)
            print(f'原配置已备份至 {backup}')
        with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf8', delete=False) as stream:
            stream.write(body)
        os.replace(stream.name, path)


def select_roots(values, existing, args):
    base = config.HOME if config.in_checkout() else config.settings_path().parent
    roots = [str((base / Path(p).expanduser()).resolve()) for p in values['roots']] if existing else []
    if args.roots:
        for p in args.roots:
            if not p.is_dir():
                raise ValueError(f'收录根不存在：{p}')
        roots += [str(p.resolve()) for p in args.roots]
    elif not existing:
        roots = [str(p) for name in ('Documents', 'Desktop', 'Downloads') if (p := Path.home()/name).is_dir()]
    roots = list(dict.fromkeys(roots))
    print('文件收录根：', roots)
    if not args.yes:
        while edit := input('回车接受，或输入 +目录 / -目录：').strip():
            path = str(Path(edit[1:].strip().strip('"')).expanduser().resolve())
            if edit.startswith('+') and Path(path).is_dir() and path not in roots:
                roots.append(path)
            elif edit.startswith('-') and path in roots:
                roots.remove(path)
            else:
                print('未变更，请核对目录。')
            print(roots)
    return roots


def task_status():
    code, _, err = run_external(['schtasks', '/Query', '/TN', TASK, '/XML'], os.environ.copy())
    if code == 0:
        return True
    if any(fragment in err.casefold() for fragment in ('cannot find', 'does not exist', 'not found', '找不到', '不存在')):
        return False
    raise OSError(f'无法查询 {TASK}：{err or code}')


def checked(args, env):
    code, out, err = run_external(args, env)
    if code:
        raise OSError(f'{args[0]} 操作失败 ({code})：{err or out}')


def init(args):
    path = config.settings_path()
    detected = clients()
    if args.client and not any(c.kind == args.client for c in detected):
        raise ValueError(f'未检测到 {args.client}，请先安装并启动该客户端。')
    for c in detected:
        print(f'{c.kind} {c.home}　会话目录：', ', '.join(map(str, c.sources())))
    if not detected:
        print('未检测到客户端会话目录。')
    previous = path.read_bytes() if path.is_file() else None
    existing = previous is not None
    values = config.read_config()
    original = json.dumps(values, default=str)
    selected = select_roots(values, existing, args)
    base = config.HOME if config.in_checkout() else path.parent
    old_names = {str((base / Path(p).expanduser()).resolve()): p for p in values['roots']} if existing else {}
    values['roots'] = [old_names.get(p, p) for p in selected]
    rules = values['sessions']
    def merge(old, extra):
        seen = {Path(p).expanduser().resolve() for p in old}
        return [*old, *(str(p) for p in extra if p not in seen)]
    rules['codex_roots'] = merge(rules['codex_roots'], [p for c in detected if c.kind=='codex' for p in c.sources()])
    claude = [p for c in detected if c.kind == 'claude' for p in c.sources()]
    all_claude = merge([rules['claude_projects'], *rules.get('extra_claude_projects', [])], claude)
    if len(all_claude) > 1:
        rules['extra_claude_projects'] = all_claude[1:]
    when = args.task_time or values.get('task_time', '03:00')
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', when):
        raise ValueError('任务时间应为 24 小时 HH:MM')
    values['task_time'] = when
    if not existing or original != json.dumps(values, default=str):
        write_settings(path, values, previous)
    print(f'配置文件 {path}')
    errors = []
    for c in detected:
        if args.no_mcp or (args.client and c.kind != args.client):
            continue
        if c.kind == 'agy' and not shutil.which('agy'):
            if args.client == 'agy':
                errors.append('找不到 agy 命令，请检查 PATH。')
            print(f'{c.home} 仅作为日志来源，未找到 agy 命令。')
            continue
        try:
            name = c.registration()
            if name:
                print(f'{c.home} 已注册 {name}，跳过。')
            elif args.yes or confirm(f'为 {c.kind} {c.home} 注册 MCP？', True):
                checked(c.command(True), c.env())
                print(f'{c.home} 已注册 harnesssearch。')
            else:
                continue
            if args.recall_rule or (not args.yes and confirm(f'为 {c.home} 启用历史工作查询？这会追加全局调用约定。')):
                guide = c.guide_path()
                with snapshot_lock(c.home, True, 'harnesssearch-rule.lock'):
                    if not guide.exists() or CONVENTION not in guide.read_text('utf-8-sig'):
                        with guide.open('a', encoding='utf8') as stream:
                            print('\n'+CONVENTION, file=stream)
                print(f'历史工作查询约定已配置：{guide}')
        except (ValueError, OSError, subprocess.TimeoutExpired) as error:
            errors.append(f'{c.home}：{error}')
    if not args.no_task and (args.task or (not args.yes and confirm(f'每天 {when} 创建维护任务？'))):
        if task_status():
            print(f'已存在 {TASK}，跳过创建。')
        else:
            checked(['schtasks', '/Create', '/TN', TASK, '/SC', 'DAILY', '/ST', when,
                     '/TR', subprocess.list2cmdline([*entry(), 'maintain'])], os.environ.copy())
    settings = config.load_settings()
    if not args.no_build and selected:
        print('首次建立文件索引可能耗时数秒至数分钟，大量 PDF 可能需数小时。')
        if args.yes and args.roots:
            print(json.dumps(build(settings, incremental=True), ensure_ascii=False))
        elif ((args.yes and not (settings.data/'index.sqlite3').exists()) or
                (not args.yes and confirm('现在全量构建文件索引？', not (settings.data/'index.sqlite3').exists()))):
            print(json.dumps(build(settings), ensure_ascii=False))
    if errors:
        raise ValueError('\n'.join(errors))


def maintain(args):
    settings = config.load_settings()
    stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
    log = settings.data / 'maintain.log'
    try:
        sessions = build_sessions(settings)
        files = build(settings, progress=False, incremental=True)
        write_log(Path(os.environ.get('HARNESSSEARCH_CALL_LOG') or settings.data/'recall_calls.jsonl'))
        line = (f"{stamp} OK 会话 {sessions['turns']} 轮，修剪 {sessions['pruned_turns']} 轮，"
                f"缺失日志 {sessions['missing_logs']} 份；文件 {files['files']} 个，"
                f"重新提取 {files['extracted']} 个，移除 {files['removed']} 个，"
                f"扫描错误 {files['counts'].get('scan_errors', 0)} 处，未能复核 {len(files['unverified_paths'])} 个")
        if files['scan_error_examples']:
            line += '，示例 ' + json.dumps(files['scan_error_examples'][:3], ensure_ascii=False)
    except (ValueError, OSError, sqlite3.Error) as error:
        line = f"{stamp} ERROR {' '.join(str(error).splitlines())}"
        write_log(log, line)
        print(line)
        return 2
    write_log(log, line)
    print(line)


def last_maintenance(data):
    for name in ('maintain.log', 'maintain.log.1'):
        path = data / name
        if path.is_file() and path.stat().st_size:
            with path.open('rb') as stream:
                stream.seek(max(0, path.stat().st_size - 8192))
                lines = stream.read().decode('utf8', errors='replace').splitlines()
            if lines:
                return lines[-1]
    return None


def session_counts(client):
    pattern = {'codex': '**/*.jsonl', 'claude': '*/*.jsonl', 'agy': '*/.system_generated/logs/transcript.jsonl'}[client.kind]
    ids = set()
    total = unidentified = 0
    for root in client.sources():
        for path in root.glob(pattern):
            if not path.is_file():
                continue
            total += 1
            if client.kind == 'agy':
                ids.add(path.parents[2].name)
                continue
            # 常规文件名带会话 UUID。改名或分段的日志只读头部，诊断不加载整份正文。
            match = re.search(r'([\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12})$', path.stem, re.I)
            if match:
                ids.add(match[1].lower())
                continue
            try:
                with path.open('rb') as stream:
                    lines = stream.read(65536).splitlines()
            except OSError:
                lines = []
            for line in lines:
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(record, dict):
                    continue
                if client.kind == 'codex' and record.get('type') != 'session_meta':
                    continue
                source = record.get('payload') if client.kind == 'codex' else record
                key = 'id' if client.kind == 'codex' else 'sessionId'
                if isinstance(source, dict) and isinstance(source.get(key), str) and source[key]:
                    ids.add(source[key])
                    break
            else:
                unidentified += 1
    return dict(sessions=len(ids), session_logs=total, unidentified_logs=unidentified)


def doctor(args):
    try:
        settings = config.load_settings()
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(json.dumps(dict(config=str(config.settings_path()), error=str(error),
                              advice=['请核对 settings.toml 的语法和字段，必要时从向导生成的 .bak 恢复。']),
                         indent=2, ensure_ascii=False))
        return 2
    problems = []
    report = dict(config=str(config.settings_path()), data=str(settings.data), clients=[],
                  retention_days=settings.sessions.retention_days, task_time=settings.task_time)
    if not config.settings_path().is_file():
        problems.append('尚未初始化本机配置，可运行 init。')
    for c in clients():
        counts = session_counts(c)
        try:
            registered = bool(c.registration())
        except (OSError, ValueError) as error:
            registered = None
            problems.append(f'{c.home} 的 MCP 配置无法读取，请核对：{error}')
        if registered is False:
            problems.append(f'{c.home} 尚未注册 MCP，可运行 init。')
        guide = c.guide_path()
        try:
            rule = guide.is_file() and CONVENTION in guide.read_text('utf-8-sig')
        except (OSError, UnicodeError) as error:
            rule = None
            problems.append(f'无法核对 {guide} 中的调用约定：{error}')
        report['clients'].append(dict(client=c.kind, home=str(c.home), mcp=registered, recall_rule=rule, **counts))
    if not report['clients']:
        problems.append('未检测到客户端，请核对 USERPROFILE、CODEX_HOME 与 CLAUDE_CONFIG_DIR。')
    for name in ('sessions.json', 'index.sqlite3'):
        path = settings.data / name
        if path.is_file():
            info = path.stat()
            stamp = info.st_mtime
            wal = path.with_name(name+'-wal')
            if name == 'index.sqlite3' and wal.is_file() and wal.stat().st_size:
                stamp = max(stamp, wal.stat().st_mtime)
            modified = datetime.fromtimestamp(stamp, timezone.utc)
            age = (datetime.now(timezone.utc) - modified).total_seconds() / 3600
            report[name] = dict(bytes=info.st_size, updated=modified.isoformat(), age_hours=round(age, 2))
            if name == 'index.sqlite3':
                try:
                    with closing(open_index(settings.data)) as db:
                        snapshot = json.loads(db.execute("SELECT value FROM info WHERE key='snapshot'").fetchone()[0])
                    report[name].update(scan_errors=snapshot['counts'].get('scan_errors', 0),
                                        scan_error_examples=snapshot.get('scan_error_examples', []),
                                        unverified_files=len(snapshot.get('unverified_paths', [])))
                except (ValueError, KeyError, sqlite3.Error) as error:
                    problems.append(f'无法读取文件索引快照：{error}')
        else:
            report[name] = None
            problems.append(f'{name} 尚未生成，可运行 maintain。')
    try:
        report['scheduled_task'] = task_status()
        if not report['scheduled_task']:
            problems.append('尚未启用每日维护，如需自动运行可执行 init --task。')
    except (OSError, subprocess.TimeoutExpired) as error:
        report['scheduled_task'] = None
        problems.append(f'请检查任务计划程序：{error}')
    report['last_maintain'] = last_maintenance(settings.data)
    if not report['last_maintain'] or ' ERROR ' in report['last_maintain']:
        problems.append('尚无成功的最近维护记录。核对收录根后运行 maintain。')
    else:
        try:
            last = datetime.fromisoformat(report['last_maintain'].split()[0])
            if (datetime.now(timezone.utc) - last).total_seconds() > 2 * 86400:
                problems.append('距上次维护已超过两天，可检查计划任务或手动运行 maintain。')
        except (ValueError, TypeError):
            problems.append('维护记录时间无法解析，请检查 maintain.log。')
    for p in settings.roots:
        if not p.is_dir():
            problems.append(f'收录根不存在：{p}。请通过 init 修订目录。')
    report['advice'] = problems
    print(json.dumps(report, indent=2, ensure_ascii=False))


def uninstall(args):
    detected = clients()
    failures = []
    for c in detected:
        try:
            name = c.registration()
            if name:
                checked(c.command(False, name), c.env())
                print(f'{c.home} 已注销 {name}。')
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            failures.append(f'{c.home}：{error}')
    try:
        if task_status():
            checked(['schtasks', '/Delete', '/TN', TASK, '/F'], os.environ.copy())
            print(f'已删除任务 {TASK}。')
    except (OSError, subprocess.TimeoutExpired) as error:
        failures.append(str(error))
    if failures:
        raise ValueError('\n'.join(failures))
    data = config.data_dir().resolve()
    if args.purge and data.is_dir():
        protected = [Path.home(), config.HOME, config.settings_path(), *[c.home for c in detected]]
        if (data == Path(data.anchor) or any(p.resolve().is_relative_to(data) for p in protected)
                or any(data.is_relative_to(c.home) for c in detected)):
            raise ValueError(f'数据目录指向受保护的位置：{data}')
        if not any((data / name).is_file() for name in ('sessions.json', 'sessions.lock', 'index.sqlite3', 'maintain.log')):
            raise ValueError(f'未识别出 HarnessSearch 数据文件，请核对路径：{data}')
        if confirm(f'确认清除整个数据目录 {data}？') and input('再次确认，请输入 PURGE：') == 'PURGE':
            shutil.rmtree(data)
            print(f'已清除 {data}')
            return
    print(f'保留数据目录 {data}')
