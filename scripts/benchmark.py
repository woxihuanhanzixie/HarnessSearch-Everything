"""文件基准：在同一批合成 Markdown 上对照已建索引与 PowerShell 顺序查词。"""

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from harnesssearch.config import load_settings
from harnesssearch.search import search
from harnesssearch.storage import build


# 两边都返回指定目录中含基准词的文件。仅用于本脚本生成的受控、纯文本语料。
# 在同一 PowerShell 进程内预热后计时，避免把启动 shell 的耗时算进搜索。
SEQUENTIAL = """
$ErrorActionPreference = 'Stop'
$timings = @()
for ($i = 0; $i -le 7; $i++) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $paths = @(Get-ChildItem -LiteralPath $env:HS_BENCH_ROOT -Recurse -File -Filter *.md |
        Select-String -Pattern '\\bcourseprobe\\b' -List -Encoding utf8 |
        Select-Object -ExpandProperty Path)
    $clock.Stop()
    if ($i -gt 0) { $timings += $clock.Elapsed.TotalMilliseconds }
}
$peak = (Get-Process -Id $env:HS_BENCH_PID).PeakWorkingSet64
@{ paths = $paths; timings = $timings; peak_bytes = $peak } | ConvertTo-Json -Compress
"""


def measure(size, shell):
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "sources"
        root.mkdir()
        target = None
        for i in range(size):
            folder = root / f"group{i % 10}"
            folder.mkdir(exist_ok=True)
            path = folder / f"note{i:05d}.md"
            body = f"# 实验记录 {i}\n这一份记录用于比较查询耗时。\n"
            if i == size - 1:
                body += "courseprobe\n"
                target = path
            path.write_text(body, encoding="utf8")

        data = base / "data"
        settings = replace(load_settings(), data=data, roots=(root,))
        start = time.perf_counter()
        build(settings, progress=False)
        build_seconds = time.perf_counter() - start

        query_ms = []
        for i in range(8):
            start = time.perf_counter()
            answer = search(data, [["courseprobe"]], extension="md", folder=str(root))
            elapsed = (time.perf_counter() - start) * 1000
            if [row["path"] for row in answer["results"]] != [str(target)]:
                raise RuntimeError("索引返回的目标与预期不符")
            if i:
                query_ms.append(elapsed)

        baseline = subprocess.run(
            [shell, "-NoProfile", "-Command", SEQUENTIAL],
            env=dict(os.environ, HS_BENCH_ROOT=str(root), HS_BENCH_PID=str(os.getpid())),
            check=True,
            capture_output=True,
            encoding="utf8",
        )
        stats = json.loads(baseline.stdout)
        if stats["paths"] != [str(target)]:
            raise RuntimeError("PowerShell 返回的目标与预期不符")
        return {
            "files": size,
            "build_s": round(build_seconds, 3),
            "index_bytes": (data / "index.sqlite3").stat().st_size,
            "peak_working_set_bytes": stats["peak_bytes"],
            "indexed_median_ms": round(statistics.median(query_ms), 3),
            "powershell_median_ms": round(statistics.median(stats["timings"]), 3),
            "target_found_by_both": True,
            "indexed_response_utf8_bytes": len(json.dumps(answer, ensure_ascii=False).encode()),
            "powershell_paths_utf8_bytes": len(
                json.dumps(stats["paths"], ensure_ascii=False).encode()
            ),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 500, 2000])
    parser.add_argument("--worker", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell or min(args.sizes) < 1 or (args.worker is not None and args.worker < 1):
        parser.error("需要 PowerShell，且文件数量须为正数")
    if args.worker is not None:
        print(json.dumps(measure(args.worker, shell), ensure_ascii=False), flush=True)
    else:
        # Windows 的峰值工作集是进程存续期的最高值。每种规模使用全新的进程。
        for count in args.sizes:
            subprocess.run(
                [sys.executable, "-X", "utf8", __file__, "--worker", str(count)], check=True
            )
