"""Claude PreToolUse：只批准可识别的只读命令和它们之间的管道。"""

import json
import re
import shlex
import sys


def allowed(command):
    # 拒绝重定向、命令替换和多命令执行；允许惯用的 stderr 丢弃。
    command = re.sub(r'(?<!\S)2>/dev/null(?=\s|$)', '', command)
    if re.search(r'[;&<>\x60$\r\n()]', command):
        return False
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars='|')
        lex.whitespace_split, lex.commenters = True, ''
        parts = list(lex)
    except ValueError:
        return False
    groups = [[]]
    for token in parts:
        if token.startswith('|') and token != '|':
            return False
        if token == '|':
            groups.append([])
        else:
            groups[-1].append(token)
    for words in groups:
        if not words or words[0] not in ('rg', 'grep', 'find', 'ls', 'cat', 'head', 'tail', 'wc', 'stat', 'sed', 'pwd'):
            return False
        if words[0] == 'rg' and any(x.startswith(('--pre', '--hostname-bin', '--search-zip')) or x == '-z' for x in words[1:]):
            return False
        if words[0] == 'find' and any(x.startswith(('-exec', '-ok', '-delete', '-fprint', '-fls', '-fprintf')) for x in words[1:]):
            return False
        if words[0] == 'sed' and (len(words) < 3 or words[1] != '-n' or not re.fullmatch(r'[\d,$]+p', words[2])
                                 or any(x.startswith('-') for x in words[3:])):
            return False
    return True


if __name__ == '__main__':
    command = json.load(sys.stdin)['tool_input']['command']
    if not allowed(command):
        print('仅允许只读查询命令', file=sys.stderr)
        sys.exit(2)
