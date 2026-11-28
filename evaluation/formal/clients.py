"""客户端启动、只读工具配置和事件流解析。不保存原始进程输出或环境。"""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
MODELS = dict(luna='gpt-6-luna', sol='gpt-6.2-sol', deepseek='deepseek-flash')
def client_path(name):
    local = HERE / 'local.toml'
    value = os.environ.get('HS_FORMAL_' + name.upper())
    if not value and local.is_file():
        with local.open('rb') as stream:
            value = tomllib.load(stream).get(name)
    return (HERE / Path(value).expanduser()).resolve() if value else None


ACCOUNT = client_path('codex_home')


def account_dir():
    if ACCOUNT is None or not (ACCOUNT / 'config.toml').is_file():
        raise ValueError('请设置 HS_FORMAL_CODEX_HOME 或 evaluation/formal/local.toml 的 codex_home，指向含 config.toml 的实验账户目录')
    return ACCOUNT


READ_CMDS = ('rg', 'grep', 'find', 'ls', 'cat', 'head', 'tail', 'wc', 'stat', 'sed -n', 'pwd')
SERVER = 'formal_recall'


def info(args, **kwargs):
    proc = subprocess.run(args, capture_output=True, timeout=45, **kwargs)
    if proc.returncode:
        raise RuntimeError(f'客户端预检失败（退出码 {proc.returncode}）')
    return proc.stdout.decode('utf8', 'replace').strip()


def codex_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith('CODEX_')}
    env['CODEX_HOME'] = str(account_dir())
    return env


def inspect_clients():
    account_dir()
    resolver = client_path('codex_resolver')
    if resolver is None or not resolver.is_file():
        raise ValueError('请设置 HS_FORMAL_CODEX_RESOLVER 或 local.toml 的 codex_resolver，指向解析脚本')
    codex = info(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(resolver)])
    claude = client_path('claude_exe') or shutil.which('claude.exe') or shutil.which('claude')
    if not claude or not Path(claude).is_file():
        raise ValueError('请将 Claude 加入 PATH，或设置 HS_FORMAL_CLAUDE_EXE / local.toml 的 claude_exe')
    claude = str(claude)
    probe = tempfile.mkdtemp(prefix='hs-prompt-check-')
    help_env = dict(os.environ, CLAUDE_CONFIG_DIR=probe, CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1')
    versions = dict(codex=info([codex, '--version'], env=codex_env()), claude=info([claude, '--version'], env=help_env))
    if not re.search(r'\b0\.171\.', versions['codex']):
        raise ValueError('正式协议要求 Codex CLI 0.171，请核对 resolver 结果')
    if '--append-system-prompt' not in info([claude, '--help'], env=help_env):
        raise ValueError('Claude 缺少 --append-system-prompt')
    return dict(codex=codex, claude=claude), versions


def deepseek_env():
    db = Path.home() / '.cc-switch/cc-switch.db'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        rows = conn.execute("SELECT settings_config FROM providers WHERE app_type='claude' AND name='DeepSeek'").fetchall()
    if len(rows) != 1:
        raise ValueError('DeepSeek 提供方记录不唯一或缺失')
    config = json.loads(rows[0][0])['env']
    if not isinstance(config, dict) or not all(isinstance(v, str) for v in config.values()):
        raise ValueError('DeepSeek 环境变量格式无效')
    env = {k: v for k, v in os.environ.items() if not k.startswith(('ANTHROPIC_', 'CLAUDE_CODE_', 'CLAUDECODE', 'API_TIMEOUT'))}
    env.update(config)
    return env


def claude_prompt_args(convention):
    return ['--append-system-prompt', convention] if convention else []


def command(clients, runner, arm, convention, snapshot, log):
    mcp_env = dict(HARNESSSEARCH_DATA=str(snapshot), HARNESSSEARCH_CALL_LOG=str(log), HARNESSSEARCH_RECALL_ONLY='1',
                   HARNESSSEARCH_AUTO_REFRESH='0')
    server = dict(command=sys.executable, args=['-X', 'utf8', str(PROJECT / 'scripts/harnesssearch.py'), 'serve'],
                  env=mcp_env)
    if runner == 'deepseek':
        env = deepseek_env()
        env['CLAUDE_CONFIG_DIR'] = str(log.parent / 'claude-config')
        env['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'] = '1'
        hook = subprocess.list2cmdline([sys.executable, '-I', str(HERE / 'readonly_bash.py')])
        settings = {'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': hook}]}]}}
        args = [clients['claude'], '-p', '--output-format', 'stream-json', '--verbose', '--no-session-persistence',
                '--setting-sources', 'project,local', '--strict-mcp-config', '--model', MODELS[runner],
                '--permission-mode', 'dontAsk', '--tools', 'Read,Grep,Glob,Bash', '--settings', json.dumps(settings),
                '--add-dir', PROJECT.anchor, str(Path.home()), '--disallowedTools', 'Edit', 'Write', 'NotebookEdit',
                'WebFetch', 'WebSearch', 'Agent', 'Task', '--allowedTools', 'Read', 'Grep', 'Glob',
                *(f'Bash({c}:*)' for c in READ_CMDS)]
        if arm != 'A':
            args += [f'mcp__{SERVER}__recall', '--mcp-config', json.dumps({'mcpServers': {SERVER: server}})]
        args += claude_prompt_args(convention)
    else:
        env = codex_env()
        config = tomllib.loads((ACCOUNT / 'config.toml').read_text('utf-8-sig'))
        args = [clients['codex'], '-a', 'never']
        settings = ['features.memories=false', 'features.apps=false', 'features.plugins=false', 'web_search="disabled"',
                    'features.multi_agent=false', 'features.multi_agent_v2=false',
                    'model_reasoning_effort="medium"']
        if SERVER in config.get('mcp_servers', {}):
            raise ValueError('实验 MCP 名称与账户配置冲突')
        for name in config.get('mcp_servers', {}):
            if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
                raise ValueError(f'无法安全禁用 MCP 服务 {name!r}，名称仅支持 [A-Za-z0-9_-]+')
            settings.append(f'mcp_servers.{name}.enabled=false')
        if arm != 'A':
            prefix = f'mcp_servers.{SERVER}.'
            for k in ('command', 'args'):
                settings.append(prefix + k + '=' + json.dumps(server[k], ensure_ascii=False))
            settings += [prefix + 'enabled_tools=["recall"]', prefix + 'required=true']
            for k, v in mcp_env.items():
                settings.append(prefix + 'env.' + k + '=' + json.dumps(v, ensure_ascii=False))
        guide = ACCOUNT / 'AGENTS.md'
        if guide.is_file():
            settings.append(f'project_doc_max_bytes={max(32768, guide.stat().st_size + 1024)}')
        for setting in settings:
            args += ['-c', setting]
        args += ['exec', '--ephemeral', '--json', '--sandbox', 'read-only', '--skip-git-repo-check', '-m', MODELS[runner], '-']
    env.update(mcp_env)
    return args, env


def execute(args, env, prompt, cwd, deadline):
    started = time.monotonic()
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=cwd, env=env)
    def stop_tree():
        if os.name == 'nt' and args[1:3] != ['-I', str(HERE / 'fake_agent.py')]:
            subprocess.run(['taskkill.exe', '/PID', str(proc.pid), '/T', '/F'], capture_output=True)
        proc.kill()
        return proc.communicate()

    timed_out = False
    try:
        output, stderr = proc.communicate(prompt.encode('utf8'), timeout=deadline)
    except subprocess.TimeoutExpired:
        timed_out = True
        output, stderr = stop_tree()
    except KeyboardInterrupt:
        stop_tree()
        raise
    return output, stderr, proc.returncode, timed_out, round(time.monotonic() - started, 3)


ERROR_PATTERNS = {
    'balance': r'insufficient[_ ](?:balance|funds)|余额不足|payment required|\b402\b',
    'usage_limit': r'usage[_ ]limit|insufficient[_ ]quota|quota exceeded|credit balance|out of credits|额度|用量上限',
    'rate_limit': r'\b429\b|rate[_ -]?limit|too many requests|限流',
    'authentication': r'\b40[13]\b|unauthori[sz]ed|forbidden|authenticat\w*[_ ](?:failed|error)|invalid[_ ]api[_ ]key',
    'server': r'(?:http\S*\s+|status(?: code)?[ :=]+|error[ :=]+)\b5\d\d\b|\b50[0234]\b|internal server error|bad gateway|overloaded_error',
    'connection': r'connection (?:error|reset|refused|closed|failed)|network (?:error|is unreachable)|'
                  r'failed to connect|error sending request|timed? ?out|econnreset|enotfound|stream disconnected|fetch failed',
}


def event_diagnostics(output):
    errors = []
    terminal = answered = False
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        terminal |= kind in ('result', 'turn.completed')
        if kind == 'result':
            answered = bool(str(event.get('result') or '').strip())
        elif kind == 'item.completed' and event.get('item', {}).get('type') == 'agent_message':
            answered = bool(event['item'].get('text', '').strip())
        if (kind in ('error', 'turn.failed') or event.get('is_error')
                or kind == 'result' and str(event.get('subtype', '')).startswith('error')
                or kind == 'assistant' and event.get('error')):
            errors.append(json.dumps(event, ensure_ascii=False))
    return dict(terminal=terminal, answered=answered, failed=bool(errors),
                event_reason=error_category('\n'.join(errors)))


def error_category(diagnostic):
    for category, pattern in ERROR_PATTERNS.items():
        if re.search(pattern, diagnostic, re.I):
            return category
    return None


def stderr_category(stderr):
    return error_category('\n'.join(line for line in stderr.splitlines() if not re.search(
        r'codex_models_manager::manager:\s*failed to refresh available models:.*timed? ?out', line, re.I)))


def classify_infra(events, stderr, exit_code, timeout):
    if timeout:
        return None
    if events['event_reason']:
        return events['event_reason']
    if not (events['terminal'] and events['answered'] and exit_code == 0 and not events['failed']):
        if reason := events.get('stderr_reason') or stderr_category(stderr):
            return reason
    if events['failed'] or exit_code:
        return 'client_error'
    return None if events['terminal'] else 'incomplete_stream'


def infra_reason(output, stderr, exit_code, timeout):
    return classify_infra(event_diagnostics(output), stderr.decode('utf8', 'replace'), exit_code, timeout)


def parse_events(output, runner):
    calls, final, usage = {}, '', None
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        if runner == 'deepseek':
            if kind == 'assistant' and isinstance(event.get('message'), dict):
                for item in event['message'].get('content', []):
                    if not isinstance(item, dict):
                        continue
                    if item.get('type') == 'tool_use':
                        calls[item['id']] = dict(tool=item['name'], input=item['input'])
            elif kind == 'result':
                final = event['result'] if isinstance(event.get('result'), str) else ''
                if u := event.get('usage'):
                    uncached = u.get('input_tokens', 0) + u.get('cache_creation_input_tokens', 0)
                    usage = dict(input=uncached + u.get('cache_read_input_tokens', 0),
                                 uncached=uncached, output=u.get('output_tokens', 0))
        elif kind in ('item.started', 'item.completed'):
            item = event['item']
            if item['type'] == 'agent_message' and kind == 'item.completed':
                final = item['text']
            elif item['type'] == 'command_execution':
                calls[item['id']] = dict(tool='shell', input=item.get('command', ''))
            elif item['type'] == 'mcp_tool_call':
                calls[item['id']] = dict(tool=f"{item.get('server')}::{item.get('tool')}", input=item.get('arguments', {}))
            elif item['type'] in ('dynamic_tool_call', 'web_search', 'collab_tool_call'):
                calls[item['id']] = dict(tool=item.get('tool', item['type']), input=item.get('arguments', item.get('query', '')))
        elif kind == 'turn.completed' and (u := event.get('usage')):
            if usage is None:
                usage = dict(input=0, uncached=0, output=0)
            usage['input'] += u['input_tokens']
            usage['uncached'] += u['input_tokens'] - u.get('cached_input_tokens', 0)
            usage['output'] += u['output_tokens']
    return final, list(calls.values()), usage
