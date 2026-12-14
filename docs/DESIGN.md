# 设计说明（DESIGN）

本文记录 `agent-memory-mcp` 的结构、不变式与取舍，方便二次开发与审查。代码是唯一准绳，
这里只解释「为什么这样分层、这样打分」。

## 1. 三层与真源

| 层 | 存放 | 真源内容 | 写入入口 |
| --- | --- | --- | --- |
| 对话层 | SQLite `messages(id, session, role, content, created_at)` | 原始对话，逐字、不打码、不切分 | `store.add_message` |
| 印象层 | SQLite `impressions` | 提炼后的一条条事实/结论，可有状态与取代关系 | `store.add_impression` / `api.remember` |
| 卷宗层 | `episodes/<id>.md` | 长文结论、复盘、经验；Markdown 文件即真源 | `episodes.save` / `episode_save`；`episodes.archive` / `mark_superseded`（MCP：`episode_forget` / `episode_supersede`） |

另有 `events.jsonl`（只追加的变更流水）与可选的 `synonyms.json`。事件流水不是记忆真源，
丢失事件不影响已有条目本身，但会失去审计轨迹。

### 不变式

1. **真源不可派生**：印象不由 `messages` 自动生成，卷宗也不由印象自动拼接；每一层都只能
   由显式写入产生。没有「重建记忆」的后台任务会覆盖或删除任何一层。
2. **印象与卷宗的措辞在落库前先打码**：印象 `text`、卷宗 `title`/`body`/`lesson` 写入前都经过
   `sensitive.redact`；`messages` 例外，它是逐字真源，不经打码（宿主若需隐私保证，应在调用
   `add_message` 前决定是否写入）。
3. **写入留痕**：印象新增（`add`）、状态变化（`status`）、关键词/归属修改（`keywords`/`owner`）、
   取代（`supersede`）、撤销取代（`restore`）、卷宗保存（`slot`）、卷宗归档（`status`，detail 带
   `episode`/`status=archived`/`reason`）与卷宗被取代（`supersede`，detail 带旧/新 id）各写一条事件；
   日志写入失败被吞掉，绝不让业务写失败。事件 `detail` 的 `text`/`title`/`from`/`to` 在渲染时统一显示为
   `（已隐去）`，卷宗生命周期事件的 id 字段保留以便追溯。
4. **默认只看 `operator`**：MCP 读工具在 `AGENT_MEMORY_READ_AGENT` 未打开时只接受
   `owner == "operator"` 的印象与卷宗；MCP/CLI 写侧固定为 `operator`。库 API 保留
   `owner=` 参数给宿主写入别的 owner（例如 `agent`），读侧闸负责隔离。
5. **旧条永不物理删除**：`archived`（软删）、`superseded`（被取代）、`merged`（被合并）都保留原文
   与外键，只是不参与召回；`restore`/`undo`/重新激活是显式操作。卷宗同理：归档/被取代不删正文
   与文件，不再进入默认列表或检索，但 `episode_read` 仍可追溯。
6. **取代链同 agent**：`old_id` 与 `new_id` 必须属于同一 `agent_id`，旧条必须 `active` 或
   `faded`；一个旧条只能指向一个取代者，已指向别处的新旧关系不能静默改指向。
7. **只有可见状态参与召回**：`load_impressions` 默认只取 `status = 'active'`；`faded` 可被
   显式包含用于降权候选，其他状态不进入 `recall`。

## 2. 印象条目：写入、去重、切分

- **归一化**：`normalize_text` 把连续空白压成一个空格并去首尾空白。
- **指纹**：`fingerprint = sha1(去空白/标点/下划线并小写后的文本)[:16]`，仅用于去重，不用于加密。
- **去重**：同 `agent_id`、`status = 'active'` 且（文本完全相同，或指纹非空且相同）即跳过；
  统计的返回值是实际新增条数（可能为 0）。重复写入不报错、不更新原条。
- **切分**：正文 ≤40 字原样存为一条；>40 字先按句末标点（`。！？；!?;`）与换行切句，单句 >40
  字时在逗号/顿号/冒号处（位置 ≥20）软切，否则硬切到 40；相邻句贪心合并到 ≤40；最多保留
  **3 段**，其余计入 `dropped` 不写入。MCP 的 `memory_remember` 会在回执里说明拆了几条、
  有没有丢弃，让人把剩余内容分开再记。
- **关键词**：未提供时用简单规则从正文抽取 2–4 个（CJK 二元组 + 拉丁词，短文本回退到单字），
  存为逗号分隔字符串；显式提供时去重最多 8 个。
- **状态**：`active` / `faded` / `archived` / `superseded` / `merged`。未知状态在库 API 抛
  `StoreError`；MCP 工具层把异常转成 `isError: true`。
- **取代**：`store.set_superseded` 把旧条改为 `superseded`、`superseded_by = new_id`、清空
  `merged_into`；新条不改。`supersede.mark` 负责校验与幂等；`undo` 把旧条改回 `active` 并清空
  `superseded_by`。`chain` 沿 `superseded_by` 双向走并防环，按时间从旧到新返回。
- **撤回**：`memory_forget` → `archived`，并保留正文；`api.restore`/`supersede.undo` 可恢复。

## 3. D 值与排序

```
D = clamp(importance, 0.05, 1.0)
    × max(0.8, 0.5 ** (days / 180))
    × (1 + min(0.15, 0.3 * log1p(hits)))
```

- `days = max(0, (now - created_at) / 86400)`；`created_at` 为 0/NULL 视为「现在」，不衰减。
- 半衰期 180 天，但衰减有 **0.8 下限**（`DECAY_FLOOR`）：时间只让权重从 1 降到 0.8。
- 命中加成 `0.3·log1p(hits)` 封顶 `+15%`。
- `load_impressions` 每次读取都按 `effective_weight` 重新计算，数据库里的 `weight` 只是写入时的
  静态记录，不参与排序（因此不会过期）。
- 排序：`(-weight, id)`；`recall` 在最终打分里用 `D / sqrt(词数)` 修正长度。

MCP 写入的印象默认 `importance = 0.8`（`api.DEFAULT_IMPORTANCE`），库 API `add_impression`
的默认值是 0.5；这是为了让「助手主动记下的东西」比「通用默认值」稍微靠前，二者都在
0.05–1.0 合法区间内。

## 4. 检索评分

对每条候选（`active` 且可读行）：

1. **分词**：`recall.tokenize(text)` 产出重叠 CJK 二元组与小写拉丁词；停用词集合很小，只去掉
   高频虚词。查询同样分词。
2. **内容分**：`raw = Σ_query tf(t, row) · idf(t)`，`idf = log((N+1)/(1+df)) + 1`，平滑后
   即使单文档也不为 0；`N` 为本次扫描的可见行数，`df` 为含该词的可见行数。
3. **关键词加分**：若查询命中该行任一关键词（长度 ≥2 的完整 token、CJK 子串或整词匹配），
   每次命中加 `0.55`（`KW_WEIGHT`），最多 `1.1`（`KW_BONUS_MAX`）；命中至少 1 个才加。
4. **FTS5 融合**：`fts.scores(conn, query)` 用 `impressions_fts` 虚表的 `bm25()`（越小越好、
   为负）得到每条命中行的原始值，再按本次命中集合中的最大绝对值归一化为 0..1 的归一化
   bm25 加分 `fts_score`（最佳行 = 1.0，最高返回 50 行），最终加 `0.35 · fts_score`
   （`FTS_BOOST`）。**FTS 只加在已有 bigram/关键词重叠的候选上、不会引入候选**；不可用或
   无命中时 `fts_score = 0`，排序仍由内容分与关键词分决定。查询 FTS 失败时静默回退，不影响正确性。
5. **同义词**：`synonyms.expand` 从 `synonyms.json`（默认空组，包内**不内置**任何同义词）读取
   词组，命中查询词时把同组其他词并入查询；文件缺失/损坏时按空组处理。
6. **最终分**：`score = raw · D · 2.5 / sqrt(len(query_tokens) 或 1) + keyword_bonus + 0.35·fts_score`。
   只返回 `score >= min_score`（默认 0.5）的结果；原行 `raw == 0` 且没有关键词命中时直接跳过，
   所以 FTS 不会让无关条目入选。并列时按 id 升序；取前 `limit` 条并对其 `hits += 1`。
   因此即使与查询零字面重叠，只要关键词命中 1 个，`0.55` 的基础加分也足以达到默认门槛——
   这是「关键词是人工锚点」的设计意图，不是 bug。

**FTS5 降级**：`fts.ensure` 尝试建 `impressions_fts(row_id UNINDEXED, tokens, tokenize='unicode61')`；
任何 `sqlite3.Error` 都吞掉并返回 `False`。`scores` 同样捕获异常返回 `{}`。测试通过让连接抛错
验证：API 检索在 FTS 不可用时仍正常返回（仅少 `0.35·fts_score` 一项）。索引以 `sha256(所有行 id+text)`
指纹判断是否过期，过期时由 `scores` 触发重建；`fts.rebuild` 是明确的重建入口。

## 5. 卷宗格式

`episodes/<id>.md`，UTF-8、LF：

```markdown
---
id: ep-20260101-120000-title
title: 标题
created_at: 2026-01-01T12:00:00
agent_id: default
owner: operator
importance: 0.8
keywords: 关键词一, 关键词二
sources: 3, 7
lesson: 一句话结论
status: active
superseded_by:
superseded_at:
archive_reason:
---

正文（Markdown）
```

- front matter 是简单 `key: value` 行，值做单行归一化；`keywords` 存为逗号分隔字符串，读取时
  再拆成列表；`sources` 为印象 id 列表（CLI 保存时为空）；`status` 取 `active` / `archived` /
  `superseded`，缺省按 `active` 读取（旧文件无生命周期字段仍可读；手工写入的未知值原样保留、
  不匹配任何状态过滤）；`superseded_by` /
  `superseded_at` / `archive_reason` 为生命周期附加字段。
- `id` 只允许 `[A-Za-z0-9._-]+`，且不能是 `.` 或 `..`，也不能是 Windows 保留设备名
  （`CON`/`PRN`/`AUX`/`NUL`/`COM1`–`COM9`/`LPT1`–`LPT9`，大小写不敏感；带扩展名如
  `CON.txt` 取首个点前的主名同样拒绝）。显式传已有 id 即覆盖，未给 `created_at` 时保留原创建时间；
  不传 id 自动生成 `ep-<UTC 时间>-<slug>`，冲突时加 `-2`、`-3`。
- 标题为空时取正文第一行前 40 字（或 `episode`）；正文必须非空；标题/正文/结论/每个关键词
  写入前打码并在返回值 `redacted` 中给出摘要。手工修改 Markdown 后，`read`/`list`/`search`
  输出时对标题、关键词、结论、正文再次打码（不改写原文件）。
- `episodes.list` 是模块级函数名（有意保持与任务接口一致，但会遮蔽内建 `list`），内部实现一律
  避开内建名，调用方用 `episodes.list()`；读坏文件只跳过，不让列表/检索失败。
- `episodes.search` 复用印象层的 `recall`：把标题、正文、结论拼成伪文档，`weight` 取
  `importance`，默认门槛 0.3，返回 `(score, episode)`；只检索 `status == active` 的卷宗，
  `archived` / `superseded` 不参与检索，读侧闸同样作用于 `episode_search`。
- `episodes.list(status="active")` 默认只返回 active，`status` 支持 `active` / `archived` /
  `superseded` / `all`（或状态序列），按创建时间倒序；MCP 的 `episode_list` 与 `episode_search`
  都受读侧闸约束。
- `episodes.archive(id, reason)` 把 active 卷宗标为 `archived` 并写入 `archive_reason`（脱敏后最多
  200 字），保留正文与文件；`episodes.mark_superseded(old_id, new_id, at?)` 要求旧卷宗 active、
  新 id 合法且对应文件存在，写入 `superseded_by` / `superseded_at`，清掉 `archive_reason`。
  两者对非 active 旧卷宗抛 `ValueError`。`episodes.save` 覆盖同名文件时生命周期字段复位为
  active 并清空 `superseded_by`/`superseded_at`/`archive_reason`。
- `episode_forget` 只归档 active 且可读（owner 读闸）的卷宗，已归档/已取代返回提示；
  `episode_supersede(old_id, body, title?, keywords?, lesson?, importance?)` 先校验旧卷宗 active
  且可读，再以 `episodes.save` 生成新 id 的新卷宗（未给的 title 沿用旧标题，keywords/lesson/
  importance 继承旧值；新卷宗 owner 固定 operator、agent_id default），保存后调用
  `mark_superseded`；若标记失败则删除刚生成的新文件，旧卷宗保持 active，不写半截状态。
- 保存卷宗时另写一条 `slot` 事件（`ids = sources`，`detail.episode = id`）；归档另写 `status`
  事件，取代另写 `supersede` 事件（`detail` 含 `old_id`/`new_id`）。这些事件是审计流水，
  不是卷宗内容的一部分。

## 6. 事件流水

- 文件：`$AGENT_MEMORY_HOME/events.jsonl`；一行一个 JSON：`ts`（本地 ISO 秒）、`epoch`、
  `kind`、`ids`、`by`、`source`、`detail`、`note`。
- 允许的 `kind`：`add` `status` `text` `keywords` `owner` `delete` `restore` `supersede` `slot`
  `note` `import`。未知 kind 在 `events.log` 抛 `ValueError`；存储层只发合法 kind。
- 追加是 best-effort：任何 IO/编码异常被吞掉，不能影响主业务提交。
- 轮转：当前文件超过 4 MiB 时，把旧内容改名为 `events-YYYYMM.jsonl`（同秒冲突加时间戳后缀），
  新事件写到新的 `events.jsonl`；读取时按时间合并历史卷与当前卷。
- `read(limit)` 返回最旧到最新的最近 N 条；`tail(limit, imp_id, kind)` 可按条目与类型过滤；
  `history(imp_id)` 是该条目的完整轨迹（含 supersede 记录）。`render` 把 `detail` 中的
  `text`/`title`/`from`/`to` 显示为 `（已隐去）`，其他字段（如 `owner`/`superseded_by`/`source`）保留。
- 事件流水里的卷宗 id 字段（`episode`/`old_id`/`new_id`）当且仅当形如自动生成的
  `ep-<YYYYMMDD>-<HHMMSS>-<slug>` 时跳过打码，避免日期段被误伤；其余值仍按密钥/卡号规则脱敏。
- `note` 截断到 200 字符。事件落盘失败不会回滚任何数据库写入（记录与业务提交不是分布式事务）。

## 7. MCP 层

- 一行一条 JSON（JSON-RPC 2.0）；stdout 只写协议响应，stderr 留给 `quiet`/打码提示。
- 方法：`initialize`（返回 `protocolVersion: "2024-11-05"`、`capabilities.tools`、
  `serverInfo: {name: "agent-memory-mcp", version}`）、`notifications/initialized`（无响应）、
  `ping`、`tools/list`、`tools/call`。通知（无 `id`）一律不回包；未知通知忽略。
- 错误码：坏 JSON `-32700`；合法 JSON 但不是对象、缺 `method` `-32600`；未知方法 `-32601`；
  `params` 非对象、未知工具 `-32602`；未预期内部异常 `-32603`。工具自身的校验/运行异常在
  `call_tool` 内被捕获，返回 `{"content":[{"type":"text","text":"出错了：..."}], "isError":true}`，
  不杀进程。
- 工具 schema 为宽松 JSON Schema（`required` 只列核心字段，`keywords`/`importance` 可选）；
  `memory_search` 的 `min_score` 与 `episode_save` 的 `importance`/`created_at` 是未公开的
  高级参数（README 有说明），客户端不会因为 schema 不含它们而无法调用。
- 读侧闸实现：`MemoryServer.gate_open` 先看构造参数 `read_agent`（测试用），否则 `config.read_agent()`
  每次读环境变量。`_visible_owners()` 返回 `None`（全开）或 `("operator",)`；`_owner_ok` 检查
  单条记录的 owner。`memory_forget`/`memory_supersede`/`episode_read`/`episode_list`/
  `episode_forget`/`episode_supersede` 先用 `_check_owner` 拒绝不可见条目；
  `memory_search`/`episode_search` 在查询层过滤。
- `memory_supersede` 流程：先校验旧条存在、可读、`active/faded`；记录当前最大 id；用
  `api.remember` 写入新内容（可能拆成多条）；取 `id > before` 的新行；调用
  `supersede.mark(old_id, 第一条新 id)`；若 mark 失败，把本次写入的新行全部标 `archived` 并返回错误。
  新内容与已有条目重复（写入 0 条）时不触碰旧条。
- 卷宗 MCP 写侧固定 `owner="operator"`、`agent_id="default"`；打码摘要来自 `episodes.save` 的返回。
- `memory_list_events` 取代旧名 `memory_events`（不保留别名）；`episode_read` 输出「状态」行，
  被取代时附 `被替代为 <new_id>`。MCP 工具总计 12 个：6 个印象工具 + 6 个卷宗工具
  （`episode_save`/`episode_read`/`episode_search`/`episode_list`/`episode_forget`/`episode_supersede`）。

## 8. 配置

- `AGENT_MEMORY_HOME`（默认 `~/.agent-memory-mcp`）下的 `memory.db`、`events.jsonl`、`episodes/`、
  可选 `synonyms.json`。路径每次调用时解析（便于测试与长驻进程切换）。
- `AGENT_MEMORY_READ_AGENT`：只认 `1`/`true`/`yes`/`on`（去空白、大小写不敏感）；其余值（含 `0`、
  `false`、空字符串、未设置）都视为关闭。
- `AGENT_MEMORY_QUIET`：静默/全量重复提示，`config.READ_AGENT` 是导入时快照，仅用于展示，
  运行时判断一律调用函数。
- 测试临时目录用 `tests/.tmp/`（`tempfile.mkdtemp(dir=...)`），每个用例 teardown 删除；不写真实
  数据目录，不依赖网络、第三方库或主仓。

## 9. 未做与可能的演进

- 不做向量语义检索、跨语言同义词、自动摘要；`synonyms.json` 由使用者维护。
- 不做 Web UI、网络传输、鉴权、多租户、并发写锁；当前定位是本机单用户 MCP stdio。
- 不做 SQLite 加密；数据库文件权限依赖操作系统账户。
- 不自动清理 `archived`/`superseded` 行；数据量增长由使用者自行归档/导出。
- 事件流不含完整正文（只有前 80 字片段，渲染时隐去）；需要完整审计时请同时备份数据库文件。
