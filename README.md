# HarnessSearch

用记得的文件名、正文或上次的原话，在本机跨目录找回文件，并核对历史路径现在指向哪里。

## 项目结构

```text
scripts/harnesssearch.py       CLI 与 MCP 启动入口
scripts/benchmark*.py         三个独立的合成语料基准
src/harnesssearch/
  config.py                   读取收录范围、数据目录和会话规则
  core.py                     自实现拉链哈希表、有序倒排表的双指针交并和候选排序键
  text.py                     统一分词、标识符拆分和汉字片段规则
  extract.py                  从 Word、PDF、Markdown 和源码中提取可定位的文本或符号
  storage.py                  扫描文件，构建 SQLite 词典、倒排表和身份映射
  identity.py                 获取当前文件的身份标识
  search.py                   合并线索、过滤排序、分页、管理用途标签
  sessions.py                 只读解析客户端日志，增量发布会话快照
  memory.py                   会话倒排、邻轮查找、自实现有界小根堆和现址核验
  server.py                   发布 stdio 工具、校验 MCP 参数、记录调用
config/                       通用配置、本机覆盖、忽略规则与 MCP 配置示例
data/                         默认的本地索引、快照和调用日志
tests/                       单元测试、真实 stdio 回归和虚构样例
evaluation/                  基准记录、历史实验、relay/ 手动多客户端验收
docs/                        初版设计及文件索引实测记录
交接/                        各阶段的任务、验证依据和遗留问题
```

## 安装与快速开始

需要 Python 3.11+。在项目根目录打开 PowerShell，首次安装依赖：

```powershell
if (!(Test-Path ./.venv/Scripts/python.exe)) { python -m venv .venv }
& ./.venv/Scripts/python.exe -m pip install -r requirements.txt
```

下面把便携入口、临时配置和两份虚构日志放在一个新目录中。日志里的占位符指向示例材料，`notes.md` 中只有一个标题。

```powershell
$py = (Resolve-Path ./.venv/Scripts/python.exe).Path
$demo = Join-Path ([IO.Path]::GetTempPath()) ("hs-demo-" + [guid]::NewGuid())
foreach ($sub in 'config','scripts','codex','claude/sample','material') { [void][IO.Directory]::CreateDirectory((Join-Path $demo $sub)) }
Copy-Item src $demo -Recurse
Copy-Item scripts/harnesssearch.py "$demo/scripts/"
Copy-Item config/ignore.txt "$demo/config/"
$dir = $demo.Replace('\','/')
$utf8 = [Text.UTF8Encoding]::new($false)
$cfg = @"
roots = []
max_content_mib = 1
[sessions]
codex_roots = ["$dir/codex"]
claude_projects = "$dir/claude"
agy_brain = "$dir/brain"
exclude_cwds = []
exclude_session_ids = []
noise = []
"@
[IO.File]::WriteAllText("$demo/config/settings.local.toml",$cfg,$utf8)
foreach ($entry in @(@('codex','codex'),@('claude','claude/sample'))) {
    $fixture = (Resolve-Path "tests/fixtures/recall_$($entry[0]).jsonl").Path
    $log = [IO.File]::ReadAllText($fixture).Replace('@ROOT@',"$dir/material").Replace('@URI@',"file:///$dir/material")
    [IO.File]::WriteAllText("$demo/$($entry[1])/demo.jsonl",$log,$utf8)
}
[IO.File]::WriteAllText("$demo/material/notes.md","# Notes",$utf8)
$previous = $env:HARNESSSEARCH_DATA
try {
    $env:HARNESSSEARCH_DATA = "$demo/data"
    & $py -X utf8 "$demo/scripts/harnesssearch.py" sessions-build
    & $py -X utf8 "$demo/scripts/harnesssearch.py" recall --group 虚构彗星 --k 1
} finally { $env:HARNESSSEARCH_DATA = $previous }
```

预期统计为 2 份日志、6 个用户轮次、2 条故意损坏的记录。查询词“虚构彗星”仅出现在虚构用户原话中，首条结果为示例目录的 `material/notes.md`，`source=sessions`、`status=exists`，并附 Claude 日志与行号。

正式使用时，默认数据目录为项目下的 `data/`。把 `config/settings.toml` 完整复制为 `config/settings.local.toml` 后修改 `roots` 和 `[sessions]`；本地文件存在时整份优先，不逐项合并。相对收录根以项目根为准；未安装某个客户端时，`sessions-build` 提示并跳过其日志目录。

## 接入 MCP

把 `config/mcp.example.json` 的 `mcpServers` 段加入客户端配置，把两个路径换成自己的绝对路径，然后重启服务。客户端启动同一个进程，也须使用预期的数据目录。

```json
{"mcpServers":{"HarnessSearch":{"command":"C:/path/to/HarnessSearch/.venv/Scripts/python.exe","args":["-X","utf8","C:/path/to/HarnessSearch/scripts/harnesssearch.py","serve"]}}}
```

给 `AGENTS.md` / `CLAUDE.md` 的一句约定：**用户提到过去的工作时，先调用 `recall`，按出处和核验状态回答，不把历史路径当成现址。**

`recall` 和 `search_files` 最小参数都是 `{"groups":[["叶子"]]}`。单词也可写成字符串；`["负数","叶子"]` 是两组，默认 `any` 按命中组数优先排序。组内才是备选写法，例如 `{"groups":[["负数","neg"],["叶子","leaf"]],"mode":"all"}` 要求两组都命中。`k`（会话）和 `page_size`（文件）接受整数或整数字符串，限制为 1–100。另有 `index_status` 查看覆盖情况、`add_tag` 为已确认的文件补用途标签。

## 命令参考

以下均接在 `python -X utf8 scripts/harnesssearch.py` 后，`python` 指项目虚拟环境的解释器。

| 子命令 | 用途 |
| --- | --- |
| `build [--root 目录]` | 重建文件索引；可重复指定收录根。 |
| `search --group 词 [备选词 …]` | 按文件线索检索；可重复 `--group`，按语言、目录、文件名、扩展名过滤，用 `--cursor` 原样传回下一页游标。 |
| `status` | 查看文件索引与会话快照的覆盖情况、构建时间、坏行和跳过的来源。旧会话快照未记录的跳过目录显示为 `null`，`currently_missing_sources` 单列当前缺失的配置目录。 |
| `tag 绝对路径 用途` | 将标签绑定到已核实的文件身份。 |
| `pending-tags` | 列出需要重新核实的旧版路径标签。 |
| `retry-errors` | 只重试文件索引中正文提取失败的记录。 |
| `sessions-build` | 手动增量构建会话快照；不要求先构建文件索引。 |
| `recall --group 词 [--k 5]` | 查当时的原话及邻轮文件，可用 `--mode any/all`、`--harness codex/claude/agy`、`--since`、`--until`。日期或 ISO 时间按 UTC 归一化，区间两端都包含。 |
| `serve` | 启动 MCP stdio 服务，由客户端管理进程。 |

## 测试与基准

下表均从项目根目录运行。PowerShell 可先设 `$py = './.venv/Scripts/python.exe'`。

| 回答什么问题 | 怎么跑 | 结果在哪 |
| --- | --- | --- |
| 文件和会话功能是否正确，真实 MCP 客户端能否查询、纠错并留下日志？ | `& $py -X utf8 -m unittest discover -s tests -v` | 终端的逐项断言和总计；样本和审计记录在测试临时目录。 |
| 找同一份 Markdown，已建文件索引与 PowerShell 顺序查词的时间、返回大小有何差别？ | `& $py -X utf8 scripts/benchmark.py`（Windows PowerShell 或 pwsh） | 终端，每种规模一行 JSON。 |
| 找同一个历史目标，建会话快照、冷/热 recall 和 rg 扫原文各花多久？ | `& $py -X utf8 scripts/benchmark_sessions.py`（Windows，PATH 中需有 `powershell` 和 `rg`） | 终端，10/50/200 MiB 各一行 JSON。 |
| 同一事件表上，逐轮扫描和倒排检索能否得到相同有序命中，时间与建表开销如何？ | `& $py -X utf8 scripts/benchmark_event_index.py` | 终端 JSON；加 `--output 新文件.json` 可保存，不覆盖已有文件。 |

历史文件基准和正式文件索引覆盖情况见[文件索引实测](docs/文件索引实测.md)。`evaluation/relay/relay_smoke.py` 是手动验收脚本，不是单测：具备三个已配置客户端并明确允许真实模型调用后才运行 `& $py -X utf8 evaluation/relay/relay_smoke.py`；凭据和历史样本不随仓库提供，结果目录由脚本打印。

`evaluation/cross_session/` 内的脚本是转向前的原型实验记录，不是现行服务入口。[跨工作区测评](evaluation/session_study/方案与结果.md)保留另一项历史实验；其 `run.py --output 新目录` 依赖原实验材料和客户端，不属于快速开始或合成基准。

## 隐私与提交注意

`data/` 中的 `sessions.json` 含用户原话、路径和出处；`recall_calls.jsonl` 含 MCP 调用的原始参数和错误信息，可用 `HARNESSSEARCH_CALL_LOG` 指定独立日志路径；SQLite 库也含本机资料。**不要提交、打包或分享这些文件**，使用 `HARNESSSEARCH_DATA` 时对新目录同样处理。`config/settings.local.toml` 仅供本机使用。共享验收材料时用虚构样本。

## 限制与未来工作

- 文件和会话都查快照。文件变更后手动 `build`；新增会话后手动 `sessions-build`，不会因调用 `recall` 自动更新。自动刷新和日志保留期限是后续工作。
- `source=sessions` 用 `log`、`line` 核对命中原话；`file_turn_line` 与 `offset` 区分同轮和邻轮操作。agy 的 `user_turns` 只能证明用户说过什么，不能证明已执行。无会话命中才回退文件索引；回退结果不证明历史使用。
- `exists` 是当前可核实的路径；`moved` 要看 `basis`（同卷身份一致或仅唯一同名推定）；`missing` 不给现址。扫描 PDF 无文字层时靠文件名、目录或标签找；没有可靠文件身份时不能安全绑定标签。
- 调用日志记录到达服务并完成处理的请求；没有记录不能区分模型未发起、客户端先行拒绝或服务中断。合成基准测检索，不测模型是否会主动调用，也不代表端到端收益。
