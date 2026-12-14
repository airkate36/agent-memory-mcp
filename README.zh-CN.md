# agent-memory-mcp

[![Tests](https://github.com/airkate36/agent-memory-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/airkate36/agent-memory-mcp/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python >= 3.10](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![agent-memory-mcp MCP server](https://glama.ai/mcp/servers/airkate36/agent-memory-mcp/badges/score.svg)](https://glama.ai/mcp/servers/airkate36/agent-memory-mcp)

简体中文 | [English](README.md)

本地优先的「三层记忆」+ MCP stdio 服务：给 AI 助手一个可以长期记住事实、又能追溯变更的私有记忆库。

## Glama 列表

本项目已收录在 [Glama](https://glama.ai/mcp/servers/airkate36/agent-memory-mcp)。你可以在列表页浏览它提供的工具和质量分，也可以不安装、先用 [MCP Inspector](https://glama.ai/mcp/inspector) 在线试用。

A small, dependency-free Python package that gives an AI assistant a local three-layer memory
(verbatim messages, atomic impressions, Markdown episodes) and exposes it to MCP clients over
stdio. Everything is stored in SQLite and plain files on your machine; nothing is sent over the
network.

- 纯 Python 标准库（`sqlite3`、`json`、`pathlib` 等），Python ≥ 3.10，零第三方运行依赖。
- 一行一条 JSON 的 MCP stdio 服务，协议 `2024-11-05`，服务名 `agent-memory-mcp`。
- 12 个 MCP 工具：6 个印象工具 + 6 个卷宗工具。
- 默认只读 `owner == "operator"` 的记忆；写入固定归属 `operator`；敏感号密与关键词落库前打码。

## 三层记忆

| 层 | 真源 | 说明 |
| --- | --- | --- |
| 对话层 | `messages` 表（SQLite） | 原始对话流水，逐字保存（不做打码、不切分）。只提供库 API `store.add_message` / `store.recent_messages`，**不暴露为 MCP 工具**。 |
| 印象层 | `impressions` 表（SQLite） | 原子事实/结论，一条一事，≤40 字；去重、打码、切分、加权、取代链都在这一层。 |
| 卷宗层 | `episodes/*.md` | 长文结论、复盘、经验教训；Markdown 文件，文件名即 id，带简单 front matter；可读、可搜。 |

三层都是**真源**，彼此不派生：印象不会覆盖原始对话，卷宗也不会替代印象。事件流水
（`events.jsonl`）只追加地记录变更，用于追溯。

注意「三层记忆 + MCP」的边界：MCP 工具只覆盖**印象层（6 个）和卷宗层（6 个）**；
对话层 `messages` 没有任何 MCP 工具，需要宿主程序自行调用库 API
`store.add_message(...)` / `store.recent_messages(...)` 读写。

## 安装

```bash
# 在仓库根目录执行；需要 Python >= 3.10
python -m pip install .
# 开发/本地修改用可编辑安装
python -m pip install -e .
```

安装后可用：

```bash
agent-memory-mcp --help
agent-memory-mcp --selftest
# 不安装也可以直接以模块方式运行（mcp.json 里把 command 换成 python 即可）
python -m agent_memory_mcp --selftest
python -m agent_memory_mcp
```

数据默认写在 `~/.agent-memory-mcp/`（Windows 为用户主目录下的 `.agent-memory-mcp`）：

```text
~/.agent-memory-mcp/
├── memory.db          # messages + impressions
├── events.jsonl       # 只追加事件流水（>4 MiB 时轮转到 events-YYYYMM.jsonl）
├── episodes/          # 卷宗 Markdown 文件
└── synonyms.json      # 可选：自定义同义词组（默认不存在，即空组）
```

## MCP 接入

服务通过 stdin/stdout 通信，日志/错误写 stderr，不需要端口。

### Claude Code

```bash
claude mcp add agent-memory-mcp -- agent-memory-mcp
# 想指定数据目录：
claude mcp add agent-memory-mcp -e AGENT_MEMORY_HOME=~/.agent-memory-mcp -- agent-memory-mcp
```

### Codex CLI

```bash
codex mcp add agent-memory-mcp -- agent-memory-mcp
```

### 通用 `mcp.json`（见 `examples/mcp.json`）

```json
{
  "mcpServers": {
    "agent-memory-mcp": {
      "command": "agent-memory-mcp",
      "args": [],
      "env": {
        "AGENT_MEMORY_HOME": "~/.agent-memory-mcp"
      }
    }
  }
}
```

还没 `pip install` 时，把 `command` 改成解释器、`args` 改成 `["-m", "agent_memory_mcp"]`，
并把仓库根目录加到 `PYTHONPATH` 或在该目录下启动即可。服务端配置名（`mcpServers` 的键）
由客户端使用，可自定义为 `agent-memory`；`initialize` 返回的 `serverInfo.name` 固定是
`agent-memory-mcp`。

### 环境变量

| 变量 | 取值 | 作用 |
| --- | --- | --- |
| `AGENT_MEMORY_HOME` | 目录路径 | 数据目录；默认 `~/.agent-memory-mcp`。每次调用时读取，改环境变量立即生效。 |
| `AGENT_MEMORY_READ_AGENT` | `1` / `true` / `yes` / `on`（大小写不敏感） | 打开读侧闸：允许读属于其他 owner（如 `agent`）的记忆与卷宗。默认关闭，只读 `operator`。 |
| `AGENT_MEMORY_QUIET` | `1` / `on` / `true` / `yes` 静默；`all` 显示所有重复报告 | 控制 stderr 上的可选错误提示。 |

CLI 的人类可读子命令：

```bash
python -m agent_memory_mcp search "乌龙茶" --limit 3
python -m agent_memory_mcp add "用户偏好喝乌龙茶，不加糖。" --keywords "乌龙茶, 偏好"
python -m agent_memory_mcp episode save demo-episode --title "部署复盘" --body "先验证备份，再迁移数据库。"
python -m agent_memory_mcp episode read demo-episode
python -m agent_memory_mcp episode list
python -m agent_memory_mcp episode search "备份"
python -m agent_memory_mcp events --limit 20
python -m agent_memory_mcp selftest
```

`python -m agent_memory_mcp`（不带参数）与 `serve` 都启动 MCP stdio 服务；`--help`/`--version`/`--selftest` 也保持一致。

## MCP 工具

**印象层（6 个）**

| 工具 | 参数 | 行为 |
| --- | --- | --- |
| `memory_search` | `query`（必填）, `limit`（默认 3，1–20） | 按相关度检索 `active` 且可读的记忆，返回 `#id`、相关度、正文、关键词；命中会累加 `hits`。 |
| `memory_read` | `id` | 读一条完整记忆卡片（正文、关键词、归属、状态、命中次数、取代标记）。 |
| `memory_remember` | `text`（必填）, `keywords`（可选，逗号分隔或数组）, `importance`（可选，0.05–1，默认 0.8） | 正文与每个关键词打码 → 切分 → 去重写入；返回写了多少条。超长文本最多拆 3 条（每段 ≤40 字），超出部分不写入并在回执里说明。 |
| `memory_forget` | `id`, `reason`（可选） | 软删除：标记 `archived`，正文保留可追溯，不再被召回；写 `status` 事件。 |
| `memory_supersede` | `old_id`, `text`, `keywords`（可选）, `importance`（可选） | 写入新条并让旧条变为 `superseded`（`superseded_by` 指向新条）；旧条必须是 `active`/`faded`；新内容重复时旧条不改；失败回滚归档新条。 |
| `memory_list_events` | `limit`（默认 20，1–200）, `kind`（可选）, `id`（可选，按印象编号过滤） | 查看最近事件流水（包括卷宗保存、取代与归档）；`detail` 里的 `text`/`title`/`from`/`to` 在返回时打码，写入 `events.jsonl` 前字符串字段与备注已脱敏（卷宗 id 字段除外，仅保留结构可追溯的生成 id）。 |

可选 `min_score`（默认 0.5）可在评测/调试时放宽检索门槛，不写进工具的公开 schema。

**卷宗层（6 个）**

| 工具 | 参数 | 行为 |
| --- | --- | --- |
| `episode_save` | `title`（必填）, `body`（必填）, `id`（可选）, `keywords`（可选）, `lesson`（可选） | 写入或覆盖 `episodes/<id>.md`；不传 id 自动生成 `ep-<日期>-<时间>-<slug>`；标题/正文/结论/关键词落盘前打码。 |
| `episode_read` | `id` | 返回卷宗元信息、状态与正文：带「状态」行（`active` / `archived` / `superseded`；被取代时显示 `被替代为 <new_id>`）；归档与被取代的卷宗仍可读、可追溯（标题、关键词、结论、正文、归档原因读取时打码，手工改过的 Markdown 也生效）。 |
| `episode_search` | `query`（必填）, `limit`（默认 5，1–20） | 只在 **active** 卷宗的标题+正文+结论上做 bigram 检索，返回相关度与 120 字摘录、结论（摘录、标题、结论均打码）。 |
| `episode_list` | `status`（默认 `active`；`active` / `archived` / `superseded` / `all`）, `limit`（默认 20，1–100） | 按 `编号 \| 标题 \| 时间 \| 归属 \| 状态` 列出可读卷宗，受 owner 读侧闸约束。 |
| `episode_forget` | `id`（必填）, `reason`（可选） | 软归档：把 `active` 卷宗标记为 `archived` 并记下 `archive_reason`，正文与文件保留，不再被检索；已归档/已取代返回提示；受 owner 读侧闸约束。 |
| `episode_supersede` | `old_id`, `body`（必填）；`title`, `keywords`, `lesson`, `importance`（可选） | 新建卷宗（自动生成新 id，归属 `operator`，状态 `active`）并把旧卷宗标记为 `superseded`（写入 `superseded_by` / `superseded_at`）；未给的 title/keywords/lesson/importance 默认继承旧值（title 默认沿用旧标题）；旧卷宗必须为 `active` 且可读。事件流水记一条 `supersede`（detail 含旧/新 id）；失败回滚新文件，旧卷宗不改动。 |

**协议行为**：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`；
通知没有 `id` 不回包。坏 JSON 回 `-32700`，合法但非对象回 `-32600`，未知方法回 `-32601`，
未知工具/坏参数回 `-32602`，工具内部异常回正常响应但 `result.isError: true`，进程继续服务。
自检 `--selftest` 在临时目录里跑完整握手 + 工具 + 坏输入流程，结束后删除临时目录。

## 隐私与读写闸

- **不发网**：没有任何网络代码、遥测或下载；数据只在 `AGENT_MEMORY_HOME` 与 stderr。
- **读侧闸**：MCP 默认只返回 `owner == "operator"` 的印象与卷宗；`memory_search`/`memory_read`/
  `memory_supersede`/`memory_forget`/`episode_read`/`episode_search`/`episode_list`/
  `episode_forget`/`episode_supersede` 都受它约束；设置 `AGENT_MEMORY_READ_AGENT=1` 才放开。
  `memory_list_events` 不按 owner 过滤（事件流水整体可见）。
- **写侧归属**：MCP 与 CLI 写入 `impressions`、`episodes` 时 owner 固定为 `operator`；其他 owner
  的数据只能通过库 API（`api.remember(owner=...)` / `store.add_impression(owner=...)` /
  `episodes.save(owner=...)`）写入，适合宿主程序把蒸馏结果与助手的主动记忆分开。
- **敏感闸**：落库前对印象正文与关键词、卷宗标题/正文/结论/关键词打码，占位符形如
  `《已隐去：卡号》`；事件流水写入前对字符串字段与备注脱敏。手工改过的卷宗在读取/检索
  输出时再次打码。详见 `docs/PRIVACY.md`；`messages` 表按设计逐字保存，不打码。
- 默认库在用户主目录 `.agent-memory-mcp/`，不要把它提交到版本库（`.gitignore` 已忽略）。
  删除数据：停止服务后删除该目录即可。

## 检索设计（简述）

1. 文本切成「CJK 重叠二元组 + 小写拉丁词」；支持可选 `synonyms.json` 查询扩展（默认无同义词）。
2. 词项权重用平滑 IDF：`idf = log((N + 1) / (1 + df)) + 1`；内容分 `raw = Σ tf·idf`。
3. 关键词加分：查询词命中条目关键词时每次加 `0.55`，封顶 `1.1`（至少命中 1 个才加）。
4. FTS5（`impressions_fts` 虚表）可用时用其 `bm25()` 给每条命中行算归一化 bm25 加分：
   `bm25()` 越小越好且为负，`fts.scores` 按本次命中集合的最大绝对值把原始值归一化到
   0..1（最佳行 `fts_score = 1.0`），作为 `fts_score`（最高 `+0.35`）叠加；FTS 只给已有
   bigram/关键词重叠的候选加分，不会单独引入候选。FTS5 不可用、索引缺失或查询报错时静默
   降级为 `{}`（`fts_score = 0`）；缺失时靠 bigram 与关键词仍可检索，不报错。
5. 最终分 `score = raw · D · 2.5 / sqrt(词数) + keyword_bonus + 0.35 · fts_score`；
   `D = importance × max(0.8, 0.5^(days/180)) × (1 + min(0.15, 0.3·log1p(hits)))`，
   默认门槛 `min_score = 0.5`。
6. 排序按 `(-score, id)`，返回前 `limit` 条并 `hits += 1`。

## 局限与已知取舍

- 检索是词面匹配（bigram + 关键词 + FTS），不是语义向量；同义表达需要自己写 `synonyms.json`
  （格式 `{"groups": [["说法一", "说法二"], ...]}`，不内置任何个人/领域同义词）。
- 去重只针对同一 `agent_id` 下 `status = 'active'` 的完全相同文本或去标点/空白/大小写后的指纹；
  已归档/已被取代的内容重新写入会被当作新条目。
- 超长文本超过 3×40 字的部分不会自动保存，回执会提示剩余段数。
- 敏感信息是正则规则（银行卡 Luhn、证件、`sk-` 等密钥、私钥块、密码/验证码上下文词），
  不保证回忆出所有自由格式秘密；不要把它当合规脱敏系统。
- `memory_list_events` 不做 owner 过滤，事件里的正文片段与标题已打码，但仍可能暴露操作时间与条数。
- FTS5 索引按内容指纹判断是否过期，检索时按需重建；FTS5 不可用时自动跳过，不报错。
- 单进程本地 SQLite，未实现多进程并发写协调、加密、服务端鉴权与网络传输。
- 卷宗是普通 Markdown，front matter 包含基础字段与生命周期字段（`status`、`superseded_by`、
  `superseded_at`、`archive_reason`）；缺少生命周期字段的旧文件按 `active` 读取。归档/被取代的卷宗
  从默认列表与检索中隐藏，但仍留在磁盘上可追溯；手改文件可读，但需自行保持格式（解析器坏行会跳过，不让检索崩溃）。

## 测试与自检

```bash
python -m unittest discover -s tests -v
python -m agent_memory_mcp --selftest
python -m compileall -q agent_memory_mcp examples tests
```

测试只依赖标准库，临时数据写在 `tests/.tmp/` 并在每个用例结束时删除；不依赖任何主仓或外部服务。

## 许可

MIT，见 `LICENSE`。更多设计说明见 `docs/DESIGN.md`，隐私细节见 `docs/PRIVACY.md`。
