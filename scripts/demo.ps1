[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$project = Split-Path $PSScriptRoot
$python = Join-Path $project '.venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python)) { throw '请先准备项目虚拟环境及依赖。' }
$demo = Join-Path ([IO.Path]::GetTempPath()) ('hs-demo-' + [guid]::NewGuid())
foreach ($sub in 'src/harnesssearch','scripts','config','codex','claude/sample','brain','material') {
    [void][IO.Directory]::CreateDirectory((Join-Path $demo $sub))
}
Copy-Item "$project/src/harnesssearch/*.py" "$demo/src/harnesssearch/"
Copy-Item -LiteralPath "$project/scripts/harnesssearch.py" -Destination "$demo/scripts/"
Copy-Item -LiteralPath "$project/config/ignore.txt" -Destination "$demo/config/"
$utf8 = [Text.UTF8Encoding]::new($false)
$dir = $demo.Replace('\','/')
$settings = @"
roots = []
max_content_mib = 1
retention_days = 36500
[sessions]
codex_roots = ["$dir/codex"]
claude_projects = "$dir/claude"
agy_brain = "$dir/brain"
exclude_cwds = []
exclude_session_ids = []
noise = []
"@
[IO.File]::WriteAllText("$demo/config/settings.toml", $settings, $utf8)
foreach ($entry in @(@('codex','codex'), @('claude','claude/sample'))) {
    $log = [IO.File]::ReadAllText("$project/tests/fixtures/recall_$($entry[0]).jsonl")
    $log = $log.Replace('@ROOT@', "$dir/material").Replace('@URI@', ([uri]"$demo/material").AbsoluteUri)
    [IO.File]::WriteAllText("$demo/$($entry[1])/demo.jsonl", $log, $utf8)
}
[IO.File]::WriteAllText("$demo/material/notes.md", '# Notes', $utf8)
$previousData = $env:HARNESSSEARCH_DATA
$previousRefresh = $env:HARNESSSEARCH_AUTO_REFRESH
$previousEncoding = [Console]::OutputEncoding
try {
    $env:HARNESSSEARCH_DATA = "$demo/data"
    $env:HARNESSSEARCH_AUTO_REFRESH = '1'
    [Console]::OutputEncoding = $utf8
    $json = & $python -B -X utf8 "$demo/scripts/harnesssearch.py" recall --group 虚构彗星 --k 1
    if ($LASTEXITCODE -ne 0) { throw "recall 失败，退出码 $LASTEXITCODE" }
    $result = ($json -join "`n") | ConvertFrom-Json
    $hit = $result.results[0]
    if (!$result.refresh.refreshed -or $result.source -ne 'sessions' -or $hit.status -ne 'exists') {
        throw "演示未得到预期会话命中：$json"
    }
    Write-Output "自动刷新：$($result.refresh.changed_logs) 份日志，新增 $($result.refresh.added_turns) 轮，坏行 $($result.refresh.bad_lines) 条"
    Write-Output "会话命中：$($hit.path)（source=$($result.source), status=$($hit.status)）"
    Write-Output "出处：$($hit.log)，第 $($hit.line) 行"
} finally {
    [Console]::OutputEncoding = $previousEncoding
    $env:HARNESSSEARCH_DATA = $previousData
    $env:HARNESSSEARCH_AUTO_REFRESH = $previousRefresh
}
