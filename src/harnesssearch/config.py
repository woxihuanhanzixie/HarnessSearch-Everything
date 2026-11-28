"""固定数据位置，工具从任意工作目录启动都能找到同一份索引。"""

import os
import tomllib
from importlib.resources import files
from dataclasses import dataclass, replace
from pathlib import Path

from pathspec import GitIgnoreSpec


HOME = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class SessionRules:
    codex_roots: tuple[Path, ...]
    claude_projects: Path
    exclude_cwds: tuple[str, ...]
    exclude_session_ids: tuple[str, ...]
    noise: tuple[str, ...]
    agy_brain: Path | None = None
    auto_refresh: bool = True
    refresh_interval_sec: float = 5
    retention_days: int = 90
    extra_claude_projects: tuple[Path, ...] = ()


@dataclass(frozen=True)
class Settings:
    roots: tuple[Path, ...]
    data: Path
    ignore: GitIgnoreSpec
    max_bytes: int
    sessions: SessionRules
    filename_candidate_limit: int = 10
    task_time: str = '03:00'


def in_checkout():
    folder = HOME / 'config'
    return (folder / 'ignore.txt').is_file() and any(
        (folder / name).is_file() for name in ('settings.toml', 'settings.local.toml'))


def defaults_dir():
    return HOME / 'config' if in_checkout() else files('harnesssearch_defaults')


def settings_path():
    if in_checkout():
        return HOME / 'config/settings.local.toml'
    return Path(os.environ['APPDATA']) / 'HarnessSearch/settings.toml'


def data_dir():
    override = os.getenv('HARNESSSEARCH_DATA')
    if override:
        return Path(override).resolve()
    return HOME / 'data' if in_checkout() else Path(os.environ['LOCALAPPDATA']) / 'HarnessSearch'


def read_config():
    default = defaults_dir().joinpath('settings.toml')
    config = {'sessions': {}}
    if default.is_file():
        with default.open('rb') as stream:
            config = tomllib.load(stream)
    local = settings_path()
    if local.is_file():
        with local.open('rb') as stream:
            overrides = tomllib.load(stream)
        config['sessions'].update(overrides.pop('sessions', {}))
        config.update(overrides)
    return config


def load_settings() -> Settings:
    config = read_config()
    ignore_lines = defaults_dir().joinpath("ignore.txt").read_text(encoding="utf-8").splitlines()
    limit = int(config["max_content_mib"])
    if limit < 0:
        raise ValueError("max_content_mib 应为非负整数")
    data = data_dir()
    rules = config["sessions"]
    candidate_limit = config.get('filename_candidate_limit', 10)
    if type(candidate_limit) is not int or candidate_limit < 1:
        raise ValueError('filename_candidate_limit 应为正整数')
    interval = float(rules.get('refresh_interval_sec', 5))
    days = config.get('retention_days', 90)
    if type(days) is not int or days < 1:
        raise ValueError('retention_days 应为正整数')
    if not 0 <= interval < float('inf'):
        raise ValueError('refresh_interval_sec 应为有限非负数')
    base = HOME if in_checkout() else settings_path().parent
    return Settings(
        tuple((base / Path(root).expanduser()).resolve() for root in config["roots"]),
        data,
        GitIgnoreSpec.from_lines(ignore_lines),
        limit * 1024 * 1024,
        SessionRules(tuple(Path(root).expanduser() for root in rules['codex_roots']),
                     Path(rules['claude_projects']).expanduser(), tuple(rules['exclude_cwds']),
                     tuple(rules['exclude_session_ids']), tuple(rules['noise']),
                     Path(rules.get('agy_brain', '~/.gemini/antigravity-cli/brain')).expanduser(),
                     rules.get('auto_refresh', True), interval, days,
                     tuple(Path(p).expanduser() for p in rules.get('extra_claude_projects', []))),
        candidate_limit, config.get('task_time', '03:00'),
    )


def settings_for(data):
    return data if isinstance(data, Settings) else replace(load_settings(), data=data)
