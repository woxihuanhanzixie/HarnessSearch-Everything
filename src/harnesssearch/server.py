"""供支持 MCP 的 harness 启动的本地 stdio 服务。"""

import asyncio
import json
import os
from datetime import datetime, timezone
from inspect import signature
from pathlib import Path
from time import perf_counter

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from .audit_privacy import redact, secret_values
from .config import load_settings
from .memory import recall as recall_files
from .search import CursorError, GroupInput, bounded_count, clean_groups, search, status, tag_file
from .sessions import utc


class ArgumentError(ValueError):
    def __init__(self, parameter, expected, **example):
        self.details = dict(parameter=parameter, expected=expected, example={'groups': [['蓝莓']], **example})
        super().__init__(f'{parameter}：{expected}。示例：{json.dumps(self.details["example"], ensure_ascii=False)}')


def query_arguments(tool, arguments):
    params = dict(arguments)
    allowed = signature(tool).parameters
    for key in params.keys() - allowed.keys():
        raise ArgumentError(key, '未知参数；请删除该字段。可用参数：' + ', '.join(allowed))
    try:
        params['groups'] = clean_groups(params.get('groups'))
    except ValueError as error:
        raise ArgumentError('groups', '请传非空字符串、字符串列表或两层线索组；词不能为空') from error
    if params.get('mode', 'any') not in ('any', 'all'):
        raise ArgumentError('mode', '只能是 any 或 all', mode='any')
    if params.get('harness') not in (None, 'codex', 'claude', 'agy'):
        raise ArgumentError('harness', '只能是 codex、claude 或 agy', harness='codex')
    for key in ('k', 'page_size'):
        if key in params:
            try:
                params[key] = bounded_count(params[key])
            except (ValueError, TypeError, OverflowError) as error:
                raise ArgumentError(key, '请传整数或整数字符串，范围 1–100', **{key: 5}) from error
    for key in ('since', 'until'):
        if params.get(key) is not None:
            try:
                params[key] = utc(params[key])
            except (ValueError, TypeError, OverflowError) as error:
                raise ArgumentError(key, '请传 ISO 日期或时间', **{key: '2026-11-01'}) from error
    if params.get('since') and params.get('until') and params['since'] > params['until']:
        raise ArgumentError('since', '不能晚于 until', since='2026-11-01', until='2026-11-02')
    for key in ('language', 'extension', 'folder', 'filename', 'cursor'):
        if params.get(key) is not None and not isinstance(params[key], str):
            raise ArgumentError(key, '请传字符串或省略该字段')
    if params.get('folder') and not Path(params['folder']).is_absolute():
        raise ArgumentError('folder', '请使用绝对目录或省略该字段')
    return params


class LocalServer(FastMCP):
    async def call_tool(self, name, arguments):
        started = perf_counter()
        stamp = datetime.now(timezone.utc).isoformat()
        count, error_text = 0, None
        try:
            params = arguments or {}
            if name in ('recall', 'search_files'):
                params = query_arguments(recall if name == 'recall' else search_files, params)
            result = await super().call_tool(name, params)
            body = result[1] if isinstance(result, tuple) else result
            count = len(body['results']) if isinstance(body, dict) and 'results' in body else 1
            return result
        except asyncio.CancelledError:
            error_text = '请求在服务端完成前被取消'
            raise
        except Exception as error:
            if isinstance(error.__cause__, CursorError):
                error = ArgumentError('cursor', f'{error.__cause__}；请原样传回 next_cursor，或省略它以重新查询')
            error_text = str(error)
            details = error.details if isinstance(error, ArgumentError) else {'message': error_text}
            return CallToolResult(isError=True, structuredContent={'error': details},
                                  content=[TextContent(type='text', text=error_text)])
        finally:
            record = dict(time=stamp, tool=name, arguments=arguments, success=error_text is None,
                          error=error_text, elapsed_ms=round(1000 * (perf_counter() - started), 3), count=count)
            if os.environ.get('HARNESSSEARCH_RECALL_ONLY') == '1':
                record = redact(record, secret_values(os.environ))
            log = Path(os.environ.get('HARNESSSEARCH_CALL_LOG') or DATA / 'recall_calls.jsonl')
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open('a', encoding='utf8') as stream:
                stream.write(json.dumps(record, ensure_ascii=True) + '\n')


server = LocalServer(
    "HarnessSearch",
    instructions=("查找本机其他目录下的文件。将同一概念的备选写法放在同一组。" "只有用户明确限定时才按语言、目录、扩展名过滤。结果附命中依据，可翻页。"),
)
DATA = load_settings().data
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@server.tool(annotations=READ_ONLY)
def search_files(
    groups: GroupInput,
    mode: str = "any",
    language: str | None = None,
    extension: str | None = None,
    folder: str | None = None,
    filename: str | None = None,
    page_size: int | str = 10,
    cursor: str | None = None,
) -> dict[str, object]:
    """跨目录和文件类型查询。最小示例：{"groups":[["叶子"]]}。返回路径、依据和后续游标。"""
    return search(
        DATA,
        groups,
        mode,
        language=language,
        extension=extension,
        folder=folder,
        filename=filename,
        page_size=page_size,
        cursor=cursor,
    )


@server.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )
)
def add_tag(path: str, label: str) -> dict:
    """确认文件身份后，用返回的完整路径保存用途标签。标签在重建索引后保留。"""
    return tag_file(DATA, path, label)


@server.tool(annotations=READ_ONLY)
def index_status() -> dict[str, object]:
    """查看当前快照的覆盖目录、收录数量、正文状态和扫描错误。"""
    return status(DATA)


@server.tool(annotations=READ_ONLY)
def recall(groups: GroupInput, mode: str = 'any', since: str | None = None,
           until: str | None = None, harness: str | None = None, k: int | str = 5) -> dict[str, object]:
    """找回过去的工作。最小示例：{"groups":[["蓝莓"]]}。可按 codex/claude/agy 过滤；user_turns 是用户原话，不证明约定已执行。无会话命中时查文件索引。"""
    return recall_files(DATA, groups, mode, since, until, harness, k)


def run():
    if os.environ.get('HARNESSSEARCH_RECALL_ONLY') == '1':
        for name in ('search_files', 'index_status', 'add_tag'):
            server.remove_tool(name)
    server.run(transport="stdio")
