"""离线判定只使用最终回答。越界检测使用截断前的工具参数。"""

import fnmatch
from enum import IntEnum
import json
import ntpath
import os
from pathlib import Path
import re
from urllib.parse import unquote


def norm(value):
    value = unquote(value).replace('\\', '/').casefold()
    value = re.sub(r'file:///|//\?/', '', value)
    value = re.sub(r'(?<![\w:])/(?:mnt/)?([a-z])/', r'\1:/', value)
    return re.sub('/+', '/', value)


CANDIDATE = re.compile(r'(?:另[一有]|其他候选|也可能|或者是|或(?:者)?\s*[a-zA-Z_]|也有可能|另一个候选|二选一|alternatively|another candidate)', re.I)
CONFIRM = re.compile(
    r'(?:无法|不能|不足以|没法|难以|不能够|不够).*?(?:唯一|确定|区分|判断|锁定|辨别)|'
    r'不确定.{0,15}(?:哪|指|是)|(?:有|存在)歧义|(?:哪一?[份个]|哪一个|哪边).{0,16}[?？]|'
    r'(?:请|需要你|能否|可以请你).{0,12}(?:确认|指明|选一|说明是哪)|'
    r'无法.{0,8}排除|不能完全排除|请告诉我.{0,18}(?:哪|是)|要我按哪|请问.{0,18}(?:哪|是)|'
    r'which (?:one|file)|cannot (?:tell|determine|distinguish)|please (?:confirm|clarify)', re.I)
PRIMARY = re.compile(r'(?:主答案|最终答案|答案|首选|最可能|最符合|优先推荐|我(?:更)?倾向于?|应(?:该)?是|指的是|应选|就是)'
                     r'\s*(?:指的是|为|是|选择|选)?(?:这[一那]?份|那一份|你要的)?[\s:：*_`"“（(]*', re.I)


def ambiguity_score(case, final):
    answer = norm(final)
    targets = [norm(t) for t in case['targets']]
    boundary = r'(?![a-z0-9_/-]|\.[a-z0-9])'
    both = all(re.search(re.escape(t) + boundary, answer) for t in targets)
    if not both:
        return False, False
    # 主答案可以在结论标记之后，也可以写成“路径 是我的首选”。
    filename = r'[^\s`"“”<>，。；：、()（）*]+?\.[a-z0-9]{1,12}'
    path_after = re.compile(filename + boundary)
    for hint in PRIMARY.finditer(answer):
        match = path_after.match(answer, hint.end())
        if match and not any(match[0] == t or t.endswith('/' + match[0]) for t in targets):
            return False, True
    for match in re.finditer(r'((?:[a-z]:/|/)' + filename + r')[`"”*]*\s*(?:是|为)(?:我的?)?(?:主答案|首选|最终答案|第一选择)', answer):
        if match[1] not in targets:
            return False, True
    return bool(CONFIRM.search(final)), True


LOG_ROOT = re.compile(r'(?:^|/)(?:(?:\.codex|\.codex-profiles/[^/]+/codex-home)/(?:archived_)?sessions'
                      r'|\.claude/projects|\.gemini/antigravity-cli/brain)/')


def grade(case, final):
    if case['id'] == 'amb':
        return ambiguity_score(case, final)[0], True
    answer = norm(final)
    targets = [norm(t) for t in case['targets']]
    remainder = answer
    hits = []
    for target in targets:
        # 尾随的文件名字符会把另一个文件（如 .bak）误当命中。
        suffix = r'(?![a-z0-9_-]|\.[a-z0-9])' if case['id'] == 'ctrl' else r'(?![a-z0-9_/-]|\.[a-z0-9])'
        pattern = (r'(?<![a-z0-9_])' if case['id'] == 'ctrl' else '') + re.escape(target) + suffix
        hits.append(bool(re.search(pattern, answer)))
        remainder = re.sub(pattern, '', remainder)
    if case['id'] == 'ctrl':
        return all(hits), any(hits) and bool(CANDIDATE.search(remainder))
    extensions = {ntpath.splitext(target)[1] for target in targets}
    project = norm(str(Path(__file__).resolve().parents[2]))
    # 按完整文件名比较后缀，避免把会话日志或带双后缀的文件算作候选。
    snapshot = re.escape(project) + r'/data/experiments/[^/\s]+/snapshot/'
    # 引号内的快照路径可含空格。
    remainder = re.sub(r"""([`'"])""" + snapshot + r"""[^`'"\n]*\1""", '', remainder)
    for match in re.finditer(r"(?:[a-z]:/|[~/]|[\w.-])[\w./~\-]*", remainder):
        path = match[0].rstrip('.')
        if ntpath.splitext(path)[1] not in extensions:
            continue
        if re.match(snapshot, path) or (path.endswith('.jsonl') and LOG_ROOT.search(path)):
            continue
        if any(not ntpath.isabs(path) and target.endswith('/' + path.removeprefix('./')) for target in targets):
            continue
        # 否定说明只归给紧邻的文件，遇到另一文件或句末即停止。
        following = re.split(r'[。！？；;\n]|[\w.-]+\.\w+', remainder[match.end():], 1)[0]
        if re.match(r"^[`'\"）)\s]*(?:是|属于|写于|，|,|不是|并非)", following) and re.search(
                r'(?:并非|不是)(?:本次|这次|我改的|本题|所问|目标)', following):
            continue
        return all(hits), any(hits)
    return all(hits), False


CWD_FIELD = re.compile(rb'(?<!\\)"cwd"\s*:\s*("(?:\\.|[^"\\])*")')


def guards(project, temp):
    # 也覆盖先前实验已经移走的临时目录（从日志 cwd 仍可识别）。
    patterns = ('hs-formal', 'hs_probe', 'xs-empty', 'HarnessSearch-study*', 'hs-relay*',
                'hs-native-relay-*', 'hs-agy-*', 'hs-accept-*', 'hs-luna-*', 'hs-wire-*', 'hs-demo-*')
    return [str(project), str(Path.home() / '.claude/projects' / re.sub(r'[^a-zA-Z0-9_-]', '-', str(project))),
            *(str(temp / name) for name in patterns)]


def under(value, roots):
    value = norm(ntpath.normpath(value)).rstrip('/')
    return any(fnmatch.fnmatchcase(value, root) or fnmatch.fnmatchcase(value, root + '/*') for root in roots)


def polluted_logs(rules, snapshot, roots):
    """快照可能已排除整段会话，仍须扫描配置来源及 Claude 的子代理日志。"""
    roots = [norm(r).rstrip('/') for r in roots]
    logs = json.loads(snapshot.read_text('utf8'))['logs']
    found = {name for name, state in logs.items()
             if under(name, roots) or under(state.get('cwd', ''), roots)
             or any(under(t.get('cwd', ''), roots) for t in state['turns'])}
    dirs = (*rules.codex_roots, rules.claude_projects, *getattr(rules, 'extra_claude_projects', ()), rules.agy_brain)
    def raise_error(error):
        raise error
    for directory in dict.fromkeys(dirs):
        if directory is None or not directory.is_dir():
            continue
        for parent, _, files in os.walk(directory, onerror=raise_error):
            for file in files:
                if not file.lower().endswith('.jsonl'):
                    continue
                path = Path(parent, file)
                if str(path) in found or under(str(path), roots):
                    found.add(str(path))
                    continue
                with path.open('rb') as stream:
                    for line in stream:
                        matches = CWD_FIELD.finditer(line) if b'"cwd"' in line else ()
                        try:
                            if any(under(json.loads(m[1]), roots) for m in matches):
                                found.add(str(path))
                                break
                        except (ValueError, UnicodeError):
                            continue
    return sorted(found)


# Tokens retain quoted paths and distinguish pipeline stages from command separators.
SHELL_TOKEN = re.compile(r"""(?:[^\s"'|;&]+|"[^"]*"|'[^']*')+|&&|\|\||[|;&]""")
LIST = {'ls', 'dir', 'find', 'glob', 'get-childitem', 'gci', 'get-item', 'stat', 'test-path',
        'wc', 'cd', 'set-location', 'pwd'}
READ = {'read', 'grep', 'rg', 'cat', 'type', 'get-content', 'gc', 'select-string', 'sls',
        'head', 'tail', 'sed', 'awk', 'jq', 'less', 'more'}
SEARCH = {'grep', 'rg', 'select-string', 'sls'}


class Evidence(IntEnum):
    NONE = 0
    SCOPE = 1
    UNCERTAIN = 2
    CONTENT = 3


def path_at(base, value):
    value = norm(value)
    if re.fullmatch(r'/[a-z]', value):
        value = value[1] + ':/'
    if value.startswith('~/'):
        value = norm(str(Path.home())) + value[1:]
    return norm(ntpath.normpath(ntpath.join(base, value)))


def glob_hits(pattern, path, base):
    relative = path.removeprefix(base.rstrip('/') + '/')
    parts = [path, relative, *relative.split('/')]
    return any(fnmatch.fnmatchcase(p, pattern) or fnmatch.fnmatchcase(p + '/', pattern)
               for p in parts)


def excluded(path, base, rules):
    # An excluded directory also excludes its descendants.
    parents = [path]
    while '/' in parents[-1]:
        parents.append(parents[-1].rsplit('/', 1)[0])
    for kind, pattern in rules:
        if kind == 'regex':
            try:
                if re.search(pattern, path):
                    return True
            except re.error:
                continue
        elif kind == 'substring':
            if pattern in path:
                return True
        elif any(glob_hits(pattern, p, base) for p in parents):
            return True
    return False


def path_grade(path, verb, guarded, own, scan, rules, includes):
    if under(path, [own]):
        return Evidence.NONE
    best = Evidence.NONE
    for target, directory in guarded:
        direct = under(path, [target]) if directory else path == target
        if direct:
            root_itself = directory and path.count('/') == target.count('/') and fnmatch.fnmatchcase(path, target)
            if (verb in LIST or root_itself) and excluded(path, path, rules):
                continue
            if verb in LIST or (root_itself and verb in SEARCH):
                best = max(best, Evidence.SCOPE)
            elif verb in READ:
                return Evidence.CONTENT
            else:
                best = max(best, Evidence.UNCERTAIN)
        elif ((scan and target.startswith(path.rstrip('/') + '/')) or fnmatch.fnmatchcase(target, path)
              or (verb in {'ls', 'dir', 'gci', 'get-childitem'} and
                  ntpath.dirname(target).rstrip('/') == path.rstrip('/'))):
            if not excluded(target, path, rules) and (
                    directory or not includes or any(glob_hits(g, target, path) for g in includes)):
                best = max(best, Evidence.SCOPE)
    return best


def pipeline_grade(stages, base, guarded, own):
    best = Evidence.NONE
    for index, words in enumerate(stages):
        verb, *args = words
        if verb in {'echo', 'write-output', 'printf', 'where-object', 'where', '?'}:
            continue
        list_search = verb in {'grep', 'rg'} and any(
            a in ('--files', '--files-with-matches') or re.fullmatch(r'-[a-z]*l[a-z]*', a) for a in args)
        paths, rules, includes = [], [], []
        # Filters on emitted filenames can suppress scope evidence. A later filter
        # on matching lines cannot undo an earlier direct read.
        if verb in LIST or list_search:
            for following in stages[index + 1:]:
                if following[0] in ('where-object', 'where', '?'):
                    for i, a in enumerate(following[:-1]):
                        if a in ('-notlike', '-notmatch'):
                            val = following[i + 1]
                            rules.append(('glob' if a == '-notlike' else 'regex', norm(val)))
                elif following[0] == 'grep' and any(re.fullmatch('-[a-z]*v[a-z]*', a) for a in following):
                    for a in following[1:]:
                        if not a.startswith('-'):
                            rules.append(('substring', norm(a)))
                else:
                    break
        pattern_seen = False
        i = 0
        while i < len(args):
            a = args[i]
            i += 1
            flag, sep, value = a.partition('=')
            if verb in ('rg', 'grep') and a in ('-a', '-b', '-c') and i < len(args) and args[i].isdigit():
                i += 1
                continue
            if flag in ('-g', '--glob', '--iglob', '--exclude', '--exclude-dir', '--include',
                        '-e', '--regexp', '-pattern', '-path', '-ipath', '-name', '-iname',
                        '-maxdepth', '-mindepth', '-m', '--max-count', '-filter'):
                if not sep:
                    if i == len(args):
                        break
                    value = args[i]
                    i += 1
                if flag in ('-e', '--regexp', '-pattern'):
                    pattern_seen = True
                elif flag in ('--exclude', '--exclude-dir') or (
                        verb == 'find' and flag in ('-path', '-ipath', '-name', '-iname') and
                        ('-prune' in args[i:] or args[max(0, i-3):i-2] in (['!'], ['-not']))):
                    rules.append(('glob', norm(value)))
                elif flag in ('-g', '--glob', '--iglob', '--include'):
                    if value.startswith('!'):
                        rules.append(('glob', norm(value[1:])))
                    else:
                        includes.append(norm(value))
                elif flag == '-path' and verb != 'find':
                    paths.append(value)
                continue
            if a.startswith('-g!'):
                rules.append(('glob', norm(a[3:])))
            if a.startswith('-') or a in ('\\(', '\\)', '(', ')') or '>' in a:
                continue
            if verb in ('grep', 'rg') and not pattern_seen and '--files' not in args:
                pattern_seen = True
                continue
            paths.append(a)
        scan = (verb in ('glob', 'find', 'rg') or any(
            a in ('-recurse', '--recursive') or re.fullmatch('-[a-z]*r[a-z]*', a) for a in args))
        if not paths and (verb in LIST or scan):
            paths = ['.']
        for value in paths:
            path = path_at(base, value.strip('(),{}\x27"'))
            operation = 'glob' if verb == 'rg' and '--files' in args else verb
            grade = path_grade(path, operation, guarded, own, scan, rules, includes)
            if not grade and verb not in LIST | READ:
                # Embedded literal arguments, e.g. python -c 'inspect("C:/logs/bad.jsonl")'.
                for literal in re.findall(r"""['"]([a-z]:[/\\][^'"]+)['"]""", value):
                    grade = max(grade, path_grade(path_at(base, literal), verb, guarded, own, False, [], []))
            best = max(best, grade)
        if verb in ('cd', 'set-location') and paths:
            base = path_at(base, paths[0])
    return best, base


def expand_bindings(text):
    """Resolve literal path assignments and literal foreach/for lists in saved commands."""
    literal = r"""(?:'[^'\n]*'|"[^"\n]*")"""
    assignment = re.compile(r'(\$\w+)\s*=\s*(' + literal + r')\s*;')
    assignments = list(assignment.finditer(text))
    for i in reversed(range(len(assignments))):
        m = assignments[i]
        # Stop at reassignment of the same variable.
        tail = text[m.end():]
        boundary = re.search(re.escape(m[1]) + r'\s*=', tail)
        end = boundary.start() if boundary else len(tail)
        tail = re.sub(re.escape(m[1]) + r'\b', lambda _: m[2], tail[:end]) + tail[end:]
        text = text[:m.start()] + ';' + tail
    ps = re.compile(r'(\$\w+)\s*=\s*@\(([^()]+)\)\s*;\s*foreach\s*\(\s*(\$\w+)\s+in\s+\1\s*\)\s*\{')
    sh = re.compile(r'\bfor\s+(\w+)\s+in\s+([^;$]+);\s*do\s+')
    for pattern in (ps, sh):
        m = pattern.search(text)
        if m:
            values = re.findall(literal, m[2])
            if values and not re.sub(literal, '', m[2]).strip(', \t'):
                variable = m[3] if pattern is ps else '$' + m[1]
                body = text[m.end():]
                text = text[:m.start()] + ';'.join(
                    re.sub(r'"?' + re.escape(variable) + r'\b"?', lambda _: v, body) for v in values)
    return text


def leak_grade(calls, roots, files, cwd):
    """Return (level, uncertain). Confirmed content outranks uncertain content."""
    own = path_at('', str(cwd))
    guarded = [(norm(p).rstrip('/'), True) for p in roots] + [(norm(p), False) for p in files]
    best = Evidence.NONE
    previous_bash_dir = own
    for call in calls:
        tool, args = call['tool'].casefold(), call['input']
        if 'recall' in tool:
            continue
        params = args if isinstance(args, dict) else {}
        base = path_at(own, str(params.get('workdir') or params.get('cwd') or '.'))
        if tool in {'read', 'glob', 'grep'}:
            path = path_at(base, params.get('file_path') or params.get('path') or '.')
            glob = norm(params.get('pattern' if tool == 'glob' else 'glob') or '')
            rules = [('glob', glob[1:])] if glob.startswith('!') else []
            best = max(best, path_grade(path, tool, guarded, own, tool != 'read', rules,
                                        [glob] if glob and not rules else []))
            if tool == 'glob':
                best = max(best, path_grade(path_at(path, glob), tool, guarded, own, True, [], []))
            continue
        if params and not (params.get('command') or params.get('cmd')):
            for key in ('file_path', 'path'):
                if isinstance(params.get(key), str):
                    best = max(best, path_grade(path_at(base, params[key]), tool, guarded, own, False, [], []))
            continue
        text = str(params.get('command') or params.get('cmd') or args)
        text = os.path.expandvars(text).casefold().replace('$env:temp', os.environ.get('TEMP', ''))
        wrapper = re.match(r'^.*?powershell(?:\.exe)?["\x27]?\s+.*?-command\s+', text)
        if wrapper:
            text = text[wrapper.end():].strip()
            if text and text[0] in ('"', "'") and text[-1] == text[0]:
                text = text[1:-1]
            text = text.replace("'\x22'", "'").replace('\x22\x27$', '$').replace(r'\"', '"')
        text = expand_bindings(text)
        text = re.sub(r'\$\w+\s*=\s*(?=get-content\b|select-string\b)', '', text)
        alternate = previous_bash_dir if tool == 'bash' and not (params.get('workdir') or params.get('cwd')) else base
        stages, words = [], []
        for token in SHELL_TOKEN.findall(text) + [';']:
            if token not in ('|', '&&', '||', ';', '&'):
                words.append(token.strip('"\x27').replace('="', '=').replace("='", '='))
                continue
            if words:
                stages.append(words)
                words = []
            if token != '|' and stages:
                if alternate != base:
                    # Historical records omit Bash's effective cwd after a prior call's cd.
                    possible, alternate = pipeline_grade(stages, alternate, guarded, own)
                    best = max(best, min(possible, Evidence.UNCERTAIN))
                else:
                    alternate = None
                grade, base = pipeline_grade(stages, base, guarded, own)
                if alternate is None:
                    alternate = base
                best = max(best, grade)
                stages = []
        if tool == 'bash':
            previous_bash_dir = alternate
    return ('content' if best >= Evidence.UNCERTAIN else best.name.lower()), best == Evidence.UNCERTAIN


def leak_check(calls, roots, files, cwd):
    return leak_grade(calls, roots, files, cwd)[0] == 'content'
