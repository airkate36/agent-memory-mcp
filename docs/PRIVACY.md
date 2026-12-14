# 隐私说明（PRIVACY）

`agent-memory-mcp` 的目标是「本机、离线、默认最小可见」。下面说明数据去哪、什么被打码、什么没有。

## 1. 不联网

- 包内没有任何网络请求、遥测、更新检查或外部依赖；运行只需要 Python 标准库。
- 数据只写入 `AGENT_MEMORY_HOME`（默认 `~/.agent-memory-mcp`）；错误提示写到 stderr。
- MCP 通过调用方（客户端）建立的标准输入/输出管道通信，不监听端口。

## 2. 默认数据位置

```text
~/.agent-memory-mcp/
├── memory.db        # SQLite：messages 与 impressions
├── events.jsonl     # 事件流水（会轮转为 events-YYYYMM.jsonl）
├── episodes/        # 卷宗 Markdown
└── synonyms.json    # 可选的同义词配置（默认不存在）
```

- 用 `AGENT_MEMORY_HOME` 可整体改到别的目录（支持 `~` 展开）。
- 测试/示例默认用临时目录，不碰这里。
- 不要把该目录、`*.db*`、`events.jsonl`、`episodes/`、`.env` 提交进版本库；仓库的 `.gitignore`
  已忽略它们。
- 彻底删除数据：停止 MCP 服务后删除该目录（或 `AGENT_MEMORY_HOME` 指向的目录）。没有云端副本，
  也没有自动备份。

## 3. 读侧闸（owner）

- 每条印象、每份卷宗都有 `owner` 字段；MCP 与 CLI 的写入口**只写** `owner = "operator"`。
- 未设置 `AGENT_MEMORY_READ_AGENT`（或值不是 `1`/`true`/`yes`/`on`）时：
  - `memory_search` 只在 `operator` 的 `active` 行里检索；
  - `memory_read`、`memory_forget`、`memory_supersede` 遇到其他 owner 的 id 会返回拒绝说明；
  - `episode_search` 只搜 `operator` 的 active 卷宗；`episode_read` 拒绝读其他 owner 的卷宗；
  - `episode_list`、`episode_forget`、`episode_supersede` 只接受可读的 `operator` 卷宗，
    其他 owner 的编号只会得到「不在可读范围」的拒绝说明（与既有读取工具相同，会提示归属，
    不返回正文或状态）；
  - CLI 的 `search`、`episode list/read/search` 同样只读 `operator`。
- 设置 `AGENT_MEMORY_READ_AGENT=1`（或 `true`/`yes`/`on`）后，读工具对**所有 owner**开放，
  包括宿主程序写入的 `agent` 等归属；写入口仍然固定写 `operator`。
- 例外：`memory_list_events` 不按 owner 过滤，返回整个事件流水（其中 `detail.text/title/from/to` 渲染时
 打码），因此事件流仍会暴露操作时间、条目编号与操作类型；如需按 owner 隔离审计日志，
  请为不同使用者使用不同的 `AGENT_MEMORY_HOME`。
- 过滤在查询层完成：`store.load_impressions(..., owners=[...])` 与 `episodes.search(..., owner=...)`；
  `memory_read`/`memory_forget`/`memory_supersede`/`episode_read`/`episode_list`/`episode_forget`/
  `episode_supersede` 在返回或改动前单独校验。

## 4. 敏感信息打码（写前）

印象写入（MCP `memory_remember`、`memory_supersede`，CLI `add`，库 `api.remember` /
`store.add_impression`）与卷宗写入（`episodes.save` / `episode_save`）在落盘前调用
`sensitive.redact`，把命中的片段替换为 `《已隐去：<名称>》`。当前规则（通用正则，不含个人词表）：

| 名称（`kind`） | 触发示例 | 说明 |
| --- | --- | --- |
| 密钥（`key`） | `sk-` 后跟 16 位以上字母数字/`_`/`-` | 占位符 `《已隐去：密钥》` |
| 云密钥（`aws`） | `AKIA` + 16 位大写字母数字 | 占位符 `《已隐去：云密钥》` |
| 令牌（`jwt`） | `eyJ...` 三段点分结构 | 占位符 `《已隐去：令牌》` |
| 私钥（`private_key`） | `-----BEGIN ... PRIVATE KEY-----` 到 END 的整块 | 不完整的 PEM 块也会吞掉后续 base64 行 |
| 密码（`password`） | `密码：xxx`、`password: xxx`、`passwd=xxx` | 含 `密码`/`口令`/`password`/`passwd`/`pwd` 后跟 `:`/`：`/`=` 的赋值 |
| 手机号（`phone`） | 大陆 11 位手机号（`1[3-9]` 开头） | 数字边界判断 |
| 口令（`passphrase`） | `密码是 xxxx`、`验证码为 123456` | 上下文词后 4–20 位非空白值 |
| 验证码（`code`） | `验证码：123456`、`验证码 123456` | `验证码`/`校验码`/`动态码` 后 4–8 位数字 |
| 地址（`address`） | `12号3栋502室` 这类「门牌号 + 室/栋/幢/单元/楼」 | 避免误伤普通数字；懒匹配到首个后缀（如 `12号3栋`），紧跟的「502室」等房号片段可能残留 |
| 卡号（`card`） | 13–19 位数字，允许空格/短横线 | 通过 Luhn 校验才隐去，占位符 `《已隐去：卡号》` |
| 身份证（`idcard`） | 18 位（末位可为 X） | 通过 mod 11-2 校验位才隐去，占位符 `《已隐去：身份证》` |

- 打码在**切分与去重之前**进行，存进数据库/文件的已是占位符文本；原文不会写入印象与卷宗。
  **关键词同样逐项打码**：`store.normalize_keywords`、`api.set_keywords`、卷宗保存都过
  `sensitive.redact`，落库/落盘/返回/事件中的关键词不再含原串；手工改过的卷宗 Markdown 在读取
  与检索输出时（标题、关键词、结论、正文摘录）再次打码。
- 事件流水 `events.log` 在写入 `events.jsonl` 前递归脱敏 `detail` 里的所有字符串及 `note`
  （`detail.text` 只存打码后片段前 80 字；`from`/`to` 也不含原串）；渲染时仍隐去
  `text`/`title`/`from`/`to` 字段。卷宗生命周期事件的 `episode`/`old_id`/`new_id` 仅在形如自动生成
  的 `ep-<YYYYMMDD>-<HHMMSS>-<slug>` 时跳过脱敏，避免日期段被误判为卡号；其他值照常脱敏。
- `sensitive.redact` 返回 `(清理后的文本, 命中列表)`；`sensitive.summary(hits)` 给出「已隐去
  密钥×1、卡号×1」这样的摘要，只含种类与数量，不含原值。`store.add_impression` 会把摘要写到
  stderr；MCP 回执也会带上「已隐去 …」摘要。
- **重要例外：对话层 `messages` 不打码。** `store.add_message` 按逐字真源保存 `content`，
  因为它要保留原始上下文；是否写入含敏感信息的对话由宿主决定。若你直接把原始对话灌入
  `messages`，请自行在调用前脱敏或限制数据库文件权限。
- 地址规则是宽松的启发式：只隐去从门牌号到首个「室/栋/幢/单元/楼」后缀的片段，连写的房号
  可能残留；如需完整脱敏，请在上游把地址改写成不含门牌的结构化形式或不要写入。
- 这些规则只覆盖常见格式，不保证识别所有秘密（例如无前缀的自由文本令牌、自定义暗号、
  图片/附件）。它不能替代合规脱敏或密钥管理；敏感凭据最好根本不要交给助手记住。
- `sensitive.is_sensitive`/`scan` 可用于预检；`preview` 用于截断展示。

## 5. 事件流水中的信息

`events.jsonl` 每条记录包含时间、类别、相关条目 id、操作者（`by`）、来源、少量 `detail` 与备注。
可能含 `owner`、`superseded_by`、`source`、`episode`、`old_id`、`new_id`、`status`、`reason`
等非敏感元数据；字符串字段在写入前已过 `sensitive.redact` 脱敏（上述自动生成卷宗 id 字段除外），
`text`/`title`/`from`/`to` 在 `events.render` 时显示为 `（已隐去）`。
事件文件与数据库同样只在本机，权限依赖操作系统账户；需要更强隐私时，
请把 `AGENT_MEMORY_HOME` 放在受控目录并限制访问。

## 6. 卷宗与导出

卷宗是 `episodes/` 下的普通 UTF-8 Markdown，可直接用编辑器查看，也容易被复制/同步；
请把它当作包含记忆内容的文件对待。归档（`episode_forget`）与被取代（`episode_supersede`）只把
front matter 的 `status` 改为 `archived` / `superseded` 并记录原因或替代 id，**不删除正文与文件**；
它们从默认列表与检索中隐藏，但仍可用 `episode_read` 读出（受同一 owner 读闸约束）。如需彻底
删除，须在停止 MCP 后手动删除对应文件。MCP/CLI 没有导出到网络的功能。

## 7. 依赖与数据流边界

- 零第三方依赖意味着没有供应链遥测；运行时不读取 `AGENT_MEMORY_HOME` 之外的用户文件
  （CLI 的 `episode save --body-file` 与 `episodes.save` 的显式参数除外）。
- `synonyms.json` 只影响检索扩展，不发送到任何地方。
- 若你通过宿主的日志系统记录了 MCP 流量，返回的正文会进入宿主日志；这不在本包的存储边界内。

## 8. 上报问题

仓库本身不收集任何使用数据；如发现问题，请通过你获取仓库的渠道反馈，并附上复现步骤与
（已脱敏的）测试用例，不要把真实记忆库或事件流水贴进 issue。
