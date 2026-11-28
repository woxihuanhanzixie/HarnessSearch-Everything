"""固定数据位置，工具从任意工作目录启动都能找到同一份索引。"""

import os
import tomllib
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Settings:
    roots: tuple[Path, ...]
    data: Path
    ignore: GitIgnoreSpec
    max_bytes: int
    sessions: SessionRules


def load_settings() -> Settings:
    local = HOME / "config/settings.local.toml"
    with (local if local.is_file() else HOME / "config/settings.toml").open("rb") as stream:
        config = tomllib.load(stream)
    ignore_lines = (HOME / "config/ignore.txt").read_text(encoding="utf-8").splitlines()
    limit = int(config["max_content_mib"])
    if limit < 0:
        raise ValueError("max_content_mib 应为非负整数")
    data = Path(os.environ.get("HARNESSSEARCH_DATA", HOME / "data")).resolve()
    rules = config["sessions"]
    return Settings(
        tuple((HOME / Path(root).expanduser()).resolve() for root in config["roots"]),
        data,
        GitIgnoreSpec.from_lines(ignore_lines),
        limit * 1024 * 1024,
        SessionRules(tuple(Path(root).expanduser() for root in rules['codex_roots']),
                     Path(rules['claude_projects']).expanduser(), tuple(rules['exclude_cwds']),
                     tuple(rules['exclude_session_ids']), tuple(rules['noise']),
                     Path(rules.get('agy_brain', '~/.gemini/antigravity-cli/brain')).expanduser()),
    )
