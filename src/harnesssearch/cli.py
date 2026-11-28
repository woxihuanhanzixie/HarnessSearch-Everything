"""命令行入口。可在任意目录通过脚本的绝对路径运行。"""

import argparse
import json
import sqlite3
from subprocess import TimeoutExpired
import sys
from pathlib import Path


# 安装包也能用此文件的绝对路径注册到 MCP。
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harnesssearch.config import load_settings
from harnesssearch.memory import recall
from harnesssearch.session_status import build_with_status
from harnesssearch.search import pending_tags, search, status, tag_file
from harnesssearch.storage import build, retry_errors


def dispatch(argv=None):
    parser = argparse.ArgumentParser(description="HarnessSearch 本地文件索引")
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("build", help="重建索引。省略 --root 则使用配置文件")
    create.add_argument("--root", action="append", type=Path)
    create.add_argument("--incremental", action="store_true", help="只重新提取新增或变化文件")
    init = actions.add_parser("init", help="检测客户端并配置本机")
    init.add_argument('--yes', action='store_true', help='接受注册及首次建索引，跳过交互')
    mcp = init.add_mutually_exclusive_group()
    mcp.add_argument('--no-mcp', action='store_true')
    mcp.add_argument('--recall-rule', action='store_true', help='为已注册的账户写入按需调用 recall 的全局约定')
    task = init.add_mutually_exclusive_group()
    task.add_argument('--task', action='store_true', help='确认创建每日计划任务')
    task.add_argument('--no-task', action='store_true')
    init.add_argument('--task-time', metavar='HH:MM')
    init.add_argument('--roots', nargs='+', type=Path)
    init.add_argument('--client', choices=['codex', 'claude', 'agy'], help='只为这个客户端注册 MCP 和调用约定，仍可检索其他客户端的日志')
    init.add_argument('--no-build', action='store_true')
    actions.add_parser('doctor', help='只读诊断本机安装')
    actions.add_parser('maintain', help='刷新会话与文件索引并轮换日志')
    uninstall = actions.add_parser('uninstall', help='注销 MCP 和计划任务')
    uninstall.add_argument('--purge', action='store_true', help='二次确认后清除数据目录')
    find = actions.add_parser("search", help="按线索组查询")
    find.add_argument(
        "--group", action="append", nargs="+", required=True, help="同一组的多个词互为备选；重复 --group 可添加独立线索"
    )
    find.add_argument("--mode", choices=["any", "all"], default="any")
    for option in ("language", "extension", "folder", "filename", "cursor"):
        find.add_argument("--" + option)
    find.add_argument("--page-size", type=int, default=10)
    label = actions.add_parser("tag", help="给已确认的文件添加用途标签")
    label.add_argument("path")
    label.add_argument("label")
    actions.add_parser("status", help="查看索引覆盖范围")
    actions.add_parser("pending-tags", help="列出需要核实目标的旧版路径标签")
    actions.add_parser("retry-errors", help="单独重试上次正文提取失败的文件")
    actions.add_parser("serve", help="启动 MCP stdio 服务")
    actions.add_parser('sessions-build', help='增量更新本地会话事件快照')
    remember = actions.add_parser('recall', help='按线索找回过去工作中读改过的文件')
    remember.add_argument('--group', action='append', nargs='+', required=True)
    remember.add_argument('--mode', choices=['any', 'all'], default='any')
    remember.add_argument('--since')
    remember.add_argument('--until')
    remember.add_argument('--harness', choices=['codex', 'claude', 'agy'])
    remember.add_argument('--k', type=int, default=5)
    args = parser.parse_args(argv)
    if args.action in ('init', 'doctor', 'maintain', 'uninstall'):
        from harnesssearch import administration
        return getattr(administration, args.action)(args)
    if args.action == "serve":
        from harnesssearch.server import run

        run()
        return
    settings = load_settings()
    if args.action == "build":
        roots = tuple(args.root) if args.root else None
        result = build(settings, roots, incremental=args.incremental)
    elif args.action == 'sessions-build':
        result = build_with_status(settings)
    elif args.action == 'recall':
        result = recall(settings, args.group, args.mode, args.since, args.until, args.harness, args.k)
    elif args.action == "search":
        options = vars(args).copy()
        options.pop("action")
        groups = options.pop("group")
        result = search(settings.data, groups, **options)
    elif args.action == "tag":
        result = tag_file(settings.data, args.path, args.label)
    elif args.action == "retry-errors":
        result = retry_errors(settings)
    elif args.action == "pending-tags":
        result = pending_tags(settings.data)
    else:
        result = status(settings)
    print(json.dumps(result, indent=2, ensure_ascii=False))


def main(argv=None):
    try:
        return dispatch(argv)
    except (ValueError, OSError, sqlite3.Error, TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
