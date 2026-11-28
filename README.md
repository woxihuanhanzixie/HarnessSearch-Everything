# HarnessSearch 2.2.1

**换了窗口，也能凭上次说过的一句话，找回当时处理的文件。** HarnessSearch 给同一台 Windows 电脑上的 AI 编程会话建立本地索引。你可以在 Codex、Claude Code 或 Antigravity CLI（`agy`）中，找回之前在另一个客户端里做过的工作。

假设你在做一个网店。昨天，你在 Claude Code 里说：“有人连续点两次付款，系统就会重复下单。帮我给这个情况补个测试。”今天你换到 Codex，想接着改，只记得这个问题，忘了测试文件叫什么。

> 昨天说的“重复下单”，当时改的是哪个测试文件？

启用全局调用约定后，Codex 会收到一条指令：用户提到以前做过的工作、又没给文件路径时，先调用 `recall` 核对出处。你只管描述问题。在这个例子里，助手用“重复下单”查到昨天的原话，再沿着那次会话的文件操作找到 `tests/test_checkout.py`。即使文件名里没有“重复下单”，也有日志出处可以核对。

## 快速开始：把仓库交给你的 agent

如果你的 Windows 电脑上已有 Python 3.11 或更高版本，并且已经在用 Codex、Claude Code 或 Antigravity CLI（`agy`），就可以让当前的 agent 完成安装。打开你想收录的项目，把下面整段发给它：

```text
请帮我安装 HarnessSearch：https://github.com/woxihuanhanzixie/HarnessSearch-Everything
接入我们现在用的客户端，启用历史查询规则，把当前项目加入文件索引。
装好后请检查工具和规则是否生效，并告诉我索引存在哪里。
```

**你不用手动设置环境变量、填写会话日志路径或编辑规则文件。** agent 会运行安装器，准备 Python 虚拟环境和依赖，注册 MCP，并为当前项目建立文件索引。第一次查询历史工作时，HarnessSearch 会自动为检测到的本机会话建立索引。如果还想收录别处的文件，直接告诉 agent 对应的目录即可。

安装好后，重新打开客户端，就可以直接问“昨天说的重复下单，当时改的是哪个测试文件？”。启用的规则会提示 agent 遇到这类问题时先查历史会话。

<details>
<summary>供执行安装的 agent 阅读：命令、账户选择和验收方法</summary>

先用 `python --version` 检查版本，并确认目标客户端的命令能运行。以下以 agy 为例，从用户当前的项目目录执行。

```powershell
$projectRoot = (Get-Location).Path
$installDir = Join-Path $env:LOCALAPPDATA 'Programs\HarnessSearch'
git clone https://github.com/woxihuanhanzixie/HarnessSearch-Everything.git $installDir
& (Join-Path $installDir 'install.ps1') -Yes -RecallRule -Client agy -Roots $projectRoot
& (Join-Path $installDir '.venv\Scripts\harnesssearch.exe') doctor
```

- **客户端和规则。** 按正在使用的客户端选择 `-Client agy`、`codex` 或 `claude`。安装器会注册 MCP，并把调用规则追加到 agy 的 `~/.gemini/GEMINI.md`、Codex 的 `AGENTS.md` 或 Claude Code 的 `CLAUDE.md`。按类型选择会覆盖该类型检测到的全部账户；若只指定其中一个账户，用交互向导选择。需要同时接入三种客户端时，省略 `-Client`。agy 的全局 MCP 与规则位置遵循 [MCP 配置](https://antigravity.google/docs/cli/mcp/)和[全局规则说明](https://antigravity.google/docs/rules/)。
- **索引环境。** 安装器创建虚拟环境、安装依赖、发现本地会话日志，并为 `-Roots` 指定的目录建立文件索引。首次会话查询默认自动建立会话快照，以上流程无需用户设置环境变量。首次安装省略 `-Roots` 时，文件索引默认收录用户目录下实际存在的 Documents、Desktop、Downloads。项目在其他位置时，让 agent 传入项目路径即可。
- **验收。** 已下载工具时可直接复用安装目录。`doctor` 中目标客户端的 `mcp` 和 `recall_rule` 都应为 `true`，分别表示已注册工具、已写入调用约定。`data` 显示本机数据目录。重新打开客户端，用一句真实的历史问题核对是否调用了 `recall`、返回的原话是否来自那次工作。

</details>

## 在 Windows 上手动下载安装

准备 Python 3.11 或更高版本，在 PowerShell 里用 `python --version` 确认版本。如果要在对话窗口里调用工具，确认所用客户端的 `codex`、`claude` 或 `agy` 命令能运行。agy 需要支持 `agy mcp add` 的版本。

**用 Git 下载**，在希望存放项目的位置执行：

```powershell
git clone https://github.com/woxihuanhanzixie/HarnessSearch-Everything.git
cd HarnessSearch-Everything
.\install.ps1
```

**用 ZIP 下载**，在本页点 **Code → Download ZIP**，解压到准备长期存放的目录，在含有 `install.ps1` 的文件夹中打开 PowerShell，运行 `.\install.ps1`。安装后保留这个目录，客户端会按注册时的路径启动工具。

脚本会建立项目自己的 Python 环境、安装依赖，然后打开配置向导：

1. **核对日志来源。** 向导会列出本机检测到的 Codex、Claude Code 和 agy 日志目录，包括识别到的 Codex 多账户目录。要找回哪个窗口的工作，就要能读到那个窗口留下的日志。
2. **选择要搜的文件目录。** 如果项目都放在 `D:\Projects`，输入 `+D:\Projects` 并按回车即可添加；请换成自己电脑上实际存在的目录。会话日志用于找“当时提过什么”，这里选的目录用于搜文件内容、核对移动后的路径。只想先试会话检索，可以在最后询问是否全量构建文件索引时选 `n`。
3. **选择在哪个客户端使用。** 在“注册 MCP？”提示中，为要发起查询的 Codex、Claude Code 或 agy 选 `y`。随后在“启用历史工作查询？”提示中再选 `y`，让助手以后能根据你的提问主动调用工具。MCP 是客户端调用本机工具的接口。每日维护任务按需启用。

只想用命令行或先看演示，可以运行 `.\install.ps1 -NoMcp` 跳过客户端注册。以后在安装目录运行 `.\.venv\Scripts\harnesssearch.exe init`，就能重新打开向导。

## 第一次运行

**在对话窗口里用。** 重新打开刚注册的客户端，在平常的项目里开一个新对话。像上面那样提问，把“重复下单”换成自己在另一个窗口说过的词即可。客户端会启动 HarnessSearch，首次查询默认自动建立会话快照。

**在 PowerShell 里用。** 在安装目录运行下面的命令，可以查询所有已配置客户端的会话。如果记得当时用的是 Claude Code，可以加上 `--harness claude` 缩小范围。

```powershell
.\.venv\Scripts\harnesssearch.exe recall --group "重复下单" --k 3
```

用上面的网店场景构造虚构日志后，这条命令找到了 `tests/test_checkout.py`，状态为 `exists`，并给出了“有人连续点两次付款……”的原话和来源日志第 1 行。查询你自己的历史时，关键词请换成你实际说过的话。

结果来自会话（`source=sessions`）时，可以用 `excerpt`、`log` 和 `line` 核对原话和出处，用 `path` 和 `status` 核对文件现址。结果来自文件索引（`source=file_index`）时，列出的文件只是候选。空列表表示没有找到匹配的文件。

**还没有自己的历史记录？** 安装后可先跑随仓库提供的演示。脚本在临时目录读取两份虚构日志，输出命中的文件和来源行号。

```powershell
.\scripts\demo.ps1
```

想逐步查看演示用的配置和输入，可以对照[虚构日志演示（手动版）](docs/虚构日志演示（手动版）.md)。

## 索引存在哪里？

按上面的 Git 或 ZIP 方式安装，索引默认在**安装目录下的 `data` 文件夹**。从另一个项目或客户端发起查询，也会使用同一个数据目录。

| 默认文件 | 里面有什么 | 何时生成 |
| --- | --- | --- |
| `data/sessions.json` | 会话快照，含用户原话、文件路径、客户端和日志出处 | 首次查询或手动刷新会话时 |
| `data/index.sqlite3` | 文件索引，含所选目录中的文件名、正文检索词和文件身份信息 | 向导建文件索引，或运行 `build` 时 |
| `data/recall_calls.jsonl` | MCP 工具收到的调用参数和处理记录 | 客户端调用 MCP 工具时 |
| `data/maintain.log` | 自动或手动维护的执行记录 | 运行 `maintain` 时 |

**查看自己电脑上的实际路径**，在安装目录运行：

```powershell
.\.venv\Scripts\harnesssearch.exe doctor
```

输出中的 `data` 是数据目录，`config` 是本机配置文件，`clients` 列出识别到的客户端及注册情况。源码安装的配置默认在 `config/settings.local.toml`。普通 Python 包安装的默认数据目录为 `%LOCALAPPDATA%\HarnessSearch`，配置在 `%APPDATA%\HarnessSearch\settings.toml`。如需自定义索引位置，在启动客户端和命令行前为两者设置相同的 `HARNESSSEARCH_DATA` 绝对路径。

原始会话日志按只读方式访问。快照和调用记录可能含对话原文、查询词和本机路径，请将数据目录和本机配置留在自己的电脑上。通过 MCP 查询时，命中的摘录和路径会返回给发起查询的客户端。

## 日常使用

以下命令在安装目录运行。先在 PowerShell 中设置 `$hs = '.\.venv\Scripts\harnesssearch.exe'`。

| 想做什么 | 命令 |
| --- | --- |
| 检查客户端注册和数据目录 | `& $hs doctor` |
| 查看文件和会话的收录情况 | `& $hs status` |
| 修改收录范围或注册另一个账户 | `& $hs init` |
| 立即刷新会话快照 | `& $hs sessions-build` |
| 为配置的目录建立或更新文件索引 | `& $hs build --incremental` |
| 在文件内容中查项目关键词 | `& $hs search --group "checkout"` |
| 一次刷新会话和文件，并按保留期维护 | `& $hs maintain` |
| 注销工具并移除维护任务，保留本地数据 | `& $hs uninstall` |

客户端里看不到工具时，先用 `doctor` 检查**当前账户**的注册情况。需要补注册时运行 `init`，然后重新打开客户端。能调用工具但找不到记录时，用 `status` 核对日志覆盖范围和跳过的来源，再用当时说过的具体词重试。默认会话保留期为 90 天，Windows 用户临时目录中的文件操作默认会被过滤。

升级已有安装可参阅[从旧版升级](docs/从旧版升级.md)。

## 工具与实现参考

<details>
<summary>MCP 参数、返回字段和刷新规则</summary>

`recall` 查历史会话，`search_files` 查文件索引，`index_status` 查看覆盖范围，`add_tag` 为已核实的文件添加用途标签。查询示例

```json
{"groups":[["付款","支付"],["重复下单"]],"mode":"all"}
```

同一组中的词互为备选。此例要求既出现“付款”或“支付”，也出现“重复下单”。默认模式 `any` 按命中组数优先排序。会话结果数 `k` 和文件分页大小 `page_size` 均为 1–100。

向导会按客户端的原生格式注册。对于使用 `mcpServers` JSON 配置的客户端，手动配置可参考 [MCP 配置示例](config/mcp.example.json)，将 Python 解释器和启动脚本改为本机绝对路径。

## 会话刷新与结果字段

CLI 的 `recall`、`status` 以及 MCP 的 `recall`、`index_status` 会先检查本地日志。首次调用自动建会话快照。同一服务进程默认每 5 秒最多检查一次。日志追加时从最后一个完整换行处续读，截短或替换时重新解析该日志。`sessions-build` 可以立即手动刷新。文件内容索引仍由 `build` 单独维护。

| 返回字段 | 如何使用 |
| --- | --- |
| `refresh` | `refreshed=true` 表示完成了检查。`changed_logs`、`added_turns`、`elapsed_ms` 分别给出变动日志数、此次解析加入的轮次数和快照刷新耗时。无变化时前两项为 0。跳过检查时 `reason` 为 `throttled`、`locked` 或 `disabled`。 |
| `source=given_path` | 线索中给出了已存在的绝对文件路径。返回 `status=exists` 和原路径，可直接读取。含空格的路径可单独作为一条线索，嵌在句中时可加引号。 |
| `ambiguous`、`ambiguity` | 前 k 个候选中，命中线索组数相同、同名且有不同可核实现址时，返回这些候选的路径、目录、时间和摘录。会话时间取命中轮次，文件回退时间取索引中的修改时间，摘录取命中位置。 |
| `advice` | 按结果提示直接读文件、列出同名候选向用户确认，或在无线索时用常规工具作答。 |

在 `[sessions]` 下可设置 `refresh_interval_sec = 5` 和 `auto_refresh = false`。也可在启动服务前设置 `$env:HARNESSSEARCH_AUTO_REFRESH = '0'`，冻结期间查询已有快照。恢复自动刷新时将环境值改回 `'1'` 并启用配置。运行中的服务需要重启以取得新的启动环境。排除模式会匹配工作目录及其上级目录，大小写和斜杠统一处理。

</details>

<details>
<summary>完整命令、自动维护与历史保留</summary>

## 命令参考

以下均接在 `python -X utf8 scripts/harnesssearch.py` 后，`python` 指项目虚拟环境的解释器。

| 子命令 | 用途 |
| --- | --- |
| `init [--client codex/claude/agy] [--roots 目录 …] [--yes] [--recall-rule 或 --no-mcp] [--no-task] [--no-build]` | 配置客户端与收录根。`--client` 限定注册的客户端类型。`--recall-rule` 为已注册或此次成功注册的账户追加全局调用约定。已有配置中的根会保留，交互时可用 `-目录` 移除。 |
| `doctor` / `maintain` / `uninstall [--purge]` | 查看诊断、运行一次维护、卸载注册与任务。 |
| `build [--incremental] [--root 目录]` | 默认全量构建。增量模式扫描收录根，按路径、大小、修改时间与文件身份判断变化，在同一事务中更新。 |
| `search --group 词 [备选词 …]` | 按文件线索检索；可重复 `--group`，按语言、目录、文件名、扩展名过滤，用 `--cursor` 原样传回下一页游标。 |
| `status` | 查看文件索引与会话快照的覆盖情况、构建时间、坏行和跳过的来源。旧会话快照未记录的跳过目录显示为 `null`，`currently_missing_sources` 单列当前缺失的配置目录。 |
| `tag 绝对路径 用途` | 将标签绑定到已核实的文件身份。 |
| `pending-tags` | 列出需要重新核实的旧版路径标签。 |
| `retry-errors` | 只重试文件索引中正文提取失败的记录。 |
| `sessions-build` | 手动增量构建会话快照；不要求先构建文件索引。 |
| `recall --group 词 [--k 5]` | 查当时的原话及邻轮文件，可用 `--mode any/all`、`--harness codex/claude/agy`、`--since`、`--until`。日期或 ISO 时间按 UTC 归一化，区间两端都包含。 |
| `serve` | 启动 MCP stdio 服务，由客户端管理进程。 |

### 自动维护与历史保留

- `maintain` 增量刷新会话、按保留期修剪轮次、更新文件索引，并把一行结果写入数据目录的 `maintain.log`。`recall_calls.jsonl` 与 `maintain.log` 各自在超过 5 MiB 后轮换，各保留三份备份。
- 保留期从每轮对话的 UTC 时间算起，默认 90 天，可在配置顶层设置 `retention_days`。源日志消失后，保留期内已提取的轮次仍可召回。结果中的 `source_missing_since` 是首次发现缺失的时间，原行号仍显示，并注明“源日志已删除，所列原行号不可回查”。邻轮操作的出处另有 `file_turn_source_missing` 标记。
- 源日志仍在磁盘上时，超期轮次同样会从快照修剪。每份日志保存修剪水位，后续重新解析或延长保留期也不会恢复水位以内的轮次。升级前已从快照消失、原日志也已删除的内容无法补回。
- 确认需要每日运行时，可在向导中选择创建任务，或显式运行 `init --task --task-time 03:00`。任务名为 `HarnessSearch-Maintain`。单独使用 `--yes` 会同意注册检测到的账户，并在尚无文件索引时首次构建。无人值守安装时，另加 `--recall-rule` 启用全局调用约定。
- `uninstall` 注销检测到的账户中的 HarnessSearch MCP 并移除维护任务，默认保留索引和日志。启用过全局调用约定的账户，可以在对应的 `AGENTS.md`、`CLAUDE.md` 或 `GEMINI.md` 中删除含“先调用 HarnessSearch 的 recall 核对出处”的那一行。`uninstall --purge` 在两次确认后删除整个数据目录，包括其中自行保存的其他文件。

</details>

<details>
<summary>项目结构、测试与实验复现</summary>

## 项目结构

```text
scripts/harnesssearch.py       CLI 与 MCP 启动入口
scripts/benchmark*.py         独立的合成语料基准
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
data/                         本机生成的索引、快照和调用日志，不提交
tests/                       单元测试、真实 stdio 回归和虚构样例
evaluation/                  基准记录、历史实验、relay/ 手动多客户端验收
docs/                        初版设计及文件索引实测记录
```

## 测试与基准

下表均从项目根目录运行。PowerShell 可先设 `$py = './.venv/Scripts/python.exe'`。

| 回答什么问题 | 怎么跑 | 结果在哪 |
| --- | --- | --- |
| 文件和会话功能是否正确，真实 MCP 客户端能否查询、纠错并留下日志？ | `& $py -X utf8 -m unittest discover -s tests -v` | 终端的逐项断言和总计；样本和审计记录在测试临时目录。 |
| 找同一份 Markdown，已建文件索引与 PowerShell 顺序查词的时间、返回大小有何差别？ | `& $py -X utf8 scripts/benchmark.py`（Windows PowerShell 或 pwsh） | 终端，每种规模一行 JSON。 |
| 找同一个历史目标，建会话快照、冷/热 recall 和 rg 扫原文各花多久？ | `& $py -X utf8 scripts/benchmark_sessions.py`（Windows，PATH 中需有 `powershell` 和 `rg`） | 终端，10/50/200 MiB 各一行 JSON。 |
| 同一事件表上，逐轮扫描和倒排检索能否得到相同有序命中，时间与建表开销如何？ | `& $py -X utf8 scripts/benchmark_event_index.py` | 终端 JSON；加 `--output 新文件.json` 可保存，不覆盖已有文件。 |

历史文件基准和正式文件索引覆盖情况见[文件索引实测](docs/文件索引实测.md)。`evaluation/relay/relay_smoke.py` 是手动验收脚本，不是单测：具备三个已配置客户端并明确允许真实模型调用后才运行 `& $py -X utf8 evaluation/relay/relay_smoke.py`；凭据和历史样本不随仓库提供，结果目录由脚本打印。


### 自动刷新基准

在项目根目录运行 `& $py -B -X utf8 scripts/benchmark_refresh.py`。每份合成日志起始 8 轮，每轮测量往 3 份日志各追加 1 轮。基准禁用节流，计时包括目录发现、快照读写和内存索引同步。全量列在同一批日志上用新数据目录从头建表。下表为 Windows、Python 3.11.9 的 3 次中位数，单位为毫秒。

| 日志数 | 无变化刷新 | 追加 3 轮刷新 | 全量重建 |
| ---: | ---: | ---: | ---: |
| 50 | 9.77 | 21.70 | 25.77 |
| 200 | 24.94 | 46.65 | 98.33 |
| 1000 | 175.79 | 231.89 | 660.16 |

### 用虚构题集复现实验流程

以下命令在系统临时目录生成一次独立实验。本地 Python 替身会输出协议事件，并为首个 DeepSeek 对照题模拟超时。可用 `summarize` 查看各组分母、错误数和计时。

```powershell
$py = './.venv/Scripts/python.exe'
$run = 'evaluation/formal/run.py'
$id = 'demo-' + [guid]::NewGuid().ToString('N')
$offline = Join-Path ([IO.Path]::GetTempPath()) 'hs-formal-offline'
& $py -B -X utf8 $run run --dry-run --offline-root $offline --id $id --cases evaluation/formal/cases.example.json --plan-spec 'luna:C:ctrl,amb,phys,moved:6;deepseek:C:ctrl,amb,phys,moved:6'
& $py -B -X utf8 $run summarize --dry-run --offline-root $offline --id $id
```

`--cases` 省略时优先本机 `cases.json`，缺失时选 `cases.example.json`。自定义计划每段为“运行器:组别:题号列表:重复次数”。续跑沿用同一 ID、题集和冻结快照。公开逐次记录中，歧义题的 `amb_lenient` 表示列全两份目标，`amb_strict` 还要求明确无法唯一确定或请求确认，且主答案指向第三份文件时判错。`correct` 对歧义题采用严格口径并沿用超时、基础设施错误处理。

正式运行需要准备自己的材料与题集、现有文件索引、实验专用 Codex 账户及客户端。环境变量 `HS_FORMAL_CODEX_RESOLVER`、`HS_FORMAL_CODEX_HOME`、`HS_FORMAL_CLAUDE_EXE` 对应 `evaluation/formal/local.toml` 顶层的 `codex_resolver`、`codex_home`、`claude_exe`，环境变量优先。Claude 默认从 PATH 查找。C 组的 Codex 协议会临时向实验账户的全局指令文件注入约定，再按备份恢复。正式冻结阶段在新实验目录按排除规则构建会话快照、复制文件索引并记录版本与哈希。B/C 的 recall 服务显式关闭自动刷新。

</details>

<details>
<summary>已知限制</summary>

## 限制与未来工作

- 会话日志有变化时，仍需把整份 JSON 快照写到临时文件并原子替换。新进程首次查询需要加载快照。刷新基准只反映本机合成负载。
- `source=sessions` 用 `log`、`line` 核对命中原话；`file_turn_line` 与 `offset` 区分同轮和邻轮操作。agy 的 `user_turns` 只能证明用户说过什么，不能证明已执行。文件索引回退只提供候选文件，历史使用情况要以会话证据为准。
- `exists` 是当前可核实的路径；`moved` 要看 `basis`（同卷身份一致或仅唯一同名推定）；`missing` 不给现址。扫描 PDF 无文字层时靠文件名、目录或标签找；没有可靠文件身份时不能安全绑定标签。
- 调用日志记录到达服务并完成处理的请求；没有记录不能区分模型未发起、客户端先行拒绝或服务中断。合成基准测检索，不测模型是否会主动调用，也不代表端到端收益。

</details>

## 许可证

[MIT License](LICENSE)。
