"""MCP stdio server for agent-memory-mcp (JSON-RPC 2.0, one JSON object per line).

Protocol ``2024-11-05``; server name ``agent-memory-mcp``.  Supported methods:
``initialize``, ``notifications/initialized``, ``ping``, ``tools/list`` and
``tools/call``.  Errors:

* malformed JSON line      → ``-32700`` Parse error
* valid JSON, not an object → ``-32600`` Invalid Request
* unknown method            → ``-32601`` Method not found
* unknown tool / bad params → ``-32602`` Invalid params
* tool raised               → a normal result with ``isError: true`` (the
  process keeps serving)
* unexpected server error   → ``-32603`` Internal error

Tools (six impression tools + six episode tools)::

    memory_search(query, limit)        memory_read(id)
    memory_remember(text, keywords)    memory_forget(id, reason)
    memory_supersede(old_id, text, keywords)
    memory_list_events(limit, kind, id)
    episode_save(id, title, body)      episode_read(id)
    episode_search(query, limit)       episode_list(limit, status)
    episode_forget(id, reason)         episode_supersede(old_id, body, ...)

Read gate: by default only rows owned by ``operator`` are searchable, readable,
supersedable, archivable or listed; setting ``AGENT_MEMORY_READ_AGENT=1`` opens
reads to every owner.  Writes through MCP are always owned by ``operator``.

Search also accepts two optional, undocumented-in-schema arguments for power
users: ``min_score`` (float, default 0.5) and ``importance`` on
``memory_remember`` / ``memory_supersede`` (float 0.05..1.0, default 0.8).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import sys
import tempfile

from . import __version__
from . import api
from . import config
from . import episodes
from . import events
from . import sensitive
from . import store
from . import supersede as supersede_mod

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "agent-memory-mcp"

OWNER_SELF = "operator"

_TOOL_DEFS: list[dict] = [
    {
        "name": "memory_search",
        "description": (
            "在本机记忆库（印象层）里检索：按关键词或句子找最相关的几条记忆，"
            "返回相关度、编号、正文、关键词。用户提到以前聊过的事、问“你记得吗”、"
            "需要引用旧结论时先用它。只读归属 operator 的记忆（除非放开读侧闸）；"
            "正文已打码，不联网。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索词或句子（中英文皆可）"},
                "limit": {
                    "type": "integer",
                    "description": "最多返回几条（默认 3，范围 1–20）",
                    "minimum": 1,
                    "maximum": 20,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_read",
        "description": "按编号读一条完整记忆（正文、关键词、归属、状态、命中次数）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "记忆编号（memory_search 返回的 #编号）"}
            },
            "required": ["id"],
        },
    },
    {
        "name": "memory_remember",
        "description": (
            "记下一条值得跨会话保留的事实、结论或偏好。正文 ≤40 字为一条；更长的会按句子"
            "拆成最多 3 条（每段 ≤40 字），超出上限的部分不写入并在回执里说明。"
            "敏感号密（卡号/密钥/密码/手机号/验证码等）会先隐去再存；重复内容不会重复写入。"
            "可选 importance（0.05–1，默认 0.8）越高越优先被召回。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要记住的内容，一条一事"},
                "keywords": {
                    "type": "string",
                    "description": "可选：逗号分隔的关键词（不填则自动提取 2–4 个）",
                },
                "importance": {
                    "type": "number",
                    "description": "可选：重要度 0.05–1（默认 0.8）",
                    "minimum": 0.05,
                    "maximum": 1.0,
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "memory_forget",
        "description": "把一条记忆归档（软删除：正文保留可追溯，不再参与召回）。不是物理删除。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "要归档的记忆编号"},
                "reason": {"type": "string", "description": "可选：归档原因（记入事件流水）"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "memory_supersede",
        "description": (
            "用一条新结论取代旧记忆：旧条目标记为 superseded 并保留可追溯，不再参与召回；"
            "新内容作为新条目写入。只在旧条目处于 active/faded 时可用。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "old_id": {"type": "integer", "description": "被取代的旧记忆编号"},
                "text": {"type": "string", "description": "取代它的新内容"},
                "keywords": {"type": "string", "description": "可选：新内容的关键词，逗号分隔"},
                "importance": {"type": "number", "description": "可选：新条目的重要度 0.05–1（默认 0.8）"},
            },
            "required": ["old_id", "text"],
        },
    },
    {
        "name": "memory_list_events",
        "description": (
            "查看记忆的变更流水（新增、状态变化、取代、归档、恢复等），按时间顺序返回最近几条。"
            "流水里的正文片段与状态变化字段已打码。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "最多返回几条（默认 20，范围 1–200）",
                    "minimum": 1,
                    "maximum": 200,
                },
                "kind": {
                    "type": "string",
                    "description": "可选：只看某一类事件（add/status/supersede/restore 等）",
                },
                "id": {
                    "type": "integer",
                    "description": "可选：只看某条印象（记忆）的事件，按记忆编号过滤",
                },
            },
        },
    },
    {
        "name": "episode_save",
        "description": (
            "保存一份卷宗（结论层）：长文结论、复盘或经验教训存为 Markdown 文件。"
            "id 可省略（自动生成）；标题和正文写入前会隐去敏感信息。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "可选：卷宗编号（字母/数字/点/下划线/短横线）；同名会覆盖"},
                "title": {"type": "string", "description": "卷宗标题"},
                "body": {"type": "string", "description": "卷宗正文（Markdown）"},
                "keywords": {"type": "string", "description": "可选：逗号分隔的关键词，用于检索"},
                "lesson": {"type": "string", "description": "可选：一句话结论"},
            },
            "required": ["title", "body"],
        },
    },
    {
        "name": "episode_read",
        "description": "按编号读一份完整卷宗（标题、时间、关键词、状态、正文、结论）；被归档/被取代的卷宗仍可读取追溯。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "卷宗编号"}},
            "required": ["id"],
        },
    },
    {
        "name": "episode_search",
        "description": "在卷宗库里按关键词或句子检索处于 active 的长文结论，返回相关度最高的几份卷宗及正文摘录；已归档/被取代的卷宗不参与检索。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索词或句子"},
                "limit": {"type": "integer", "description": "最多返回几份（默认 5，范围 1–20）", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "episode_list",
        "description": (
            "列出卷宗（编号 | 标题 | 时间 | 归属 | 状态），默认只列 active；"
            "status 可选 active / archived / superseded / all。受 owner 读闸约束。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "最多返回几份（默认 20，范围 1–100）",
                    "minimum": 1,
                    "maximum": 100,
                },
                "status": {
                    "type": "string",
                    "description": "可选：按状态过滤（active / archived / superseded / all，默认 active）",
                    "enum": ["active", "archived", "superseded", "all"],
                },
            },
        },
    },
    {
        "name": "episode_forget",
        "description": (
            "归档一份 active 卷宗（软删除：status 变为 archived 并记下原因，"
            "正文与文件保留可追溯，不再参与检索）。已归档/已取代的卷宗会返回提示。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "要归档的卷宗编号"},
                "reason": {"type": "string", "description": "可选：归档原因（写入卷宗与事件流水）"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "episode_supersede",
        "description": (
            "用一份新卷宗取代旧卷宗：旧卷宗必须处于 active，标记为 superseded 并保留可追溯，"
            "不再参与检索；新卷宗自动生成编号并写入。title 默认沿用旧标题，"
            "keywords / lesson / importance 未给时继承旧值。失败会回滚新卷宗，旧卷宗不改动。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "old_id": {"type": "string", "description": "被取代的旧卷宗编号"},
                "body": {"type": "string", "description": "新卷宗正文（Markdown）"},
                "title": {"type": "string", "description": "可选：新卷宗标题（默认沿用旧标题）"},
                "keywords": {"type": "string", "description": "可选：逗号分隔的关键词（默认继承旧关键词）"},
                "lesson": {"type": "string", "description": "可选：一句话结论（默认继承旧结论）"},
                "importance": {
                    "type": "number",
                    "description": "可选：重要度 0–1（默认继承旧值）",
                    "minimum": 0.0,
                    "maximum": 1.0,
                },
            },
            "required": ["old_id", "body"],
        },
    },
]

TOOLS: list[dict] = _TOOL_DEFS
TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)


def _error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _text_result(text: str, is_error: bool = False) -> dict:
    result = {"content": [{"type": "text", "text": str(text)}]}
    if is_error:
        result["isError"] = True
    return result


class MemoryServer:
    """Stateful JSON-RPC handler around one SQLite DB + episodes directory."""

    def __init__(
        self,
        db_path=None,
        events_path=None,
        episodes_dir=None,
        read_agent: bool | None = None,
    ) -> None:
        self.db_path = pathlib.Path(db_path) if db_path is not None else config.db_path()
        self.events_path = (
            pathlib.Path(events_path) if events_path is not None else config.events_path()
        )
        self.episodes_dir = (
            pathlib.Path(episodes_dir) if episodes_dir is not None else config.episodes_dir()
        )
        self._read_agent = read_agent
        self._conn = None

    # -- lifecycle / gate --------------------------------------------------
    @property
    def gate_open(self) -> bool:
        """Whether reading non-operator owners is allowed."""
        if self._read_agent is not None:
            return bool(self._read_agent)
        return config.read_agent()

    @property
    def conn(self):
        if self._conn is None:
            self._conn = store.connect(self.db_path)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def _visible_owners(self):
        """Owners allowed for search: ``None`` (all) when the gate is open."""
        return None if self.gate_open else (OWNER_SELF,)

    def _owner_ok(self, owner) -> bool:
        return self.gate_open or str(owner or "") == OWNER_SELF

    # -- JSON-RPC ----------------------------------------------------------
    def call_tool(self, name: str, args: dict) -> dict:
        """Run one tool, converting any exception into an ``isError`` result."""
        handler = getattr(self, "_tool_" + str(name), None)
        if handler is None or str(name) not in TOOL_NAMES:
            return _text_result(f"出错了：没有这个工具：{name}", is_error=True)
        try:
            text = handler(args if isinstance(args, dict) else {})
        except Exception as exc:  # noqa: BLE001 - a tool failure must not kill the server
            return _text_result(f"出错了：{type(exc).__name__}: {exc}", is_error=True)
        return _text_result(text)

    def handle(self, message) -> dict | None:
        """Handle one parsed JSON-RPC message; ``None`` for notifications."""
        if not isinstance(message, dict):
            return _error(None, -32600, "Invalid Request：一行必须是一条 JSON 对象")
        req_id = message.get("id")
        has_id = "id" in message
        method = message.get("method")
        if not isinstance(method, str):
            return _error(req_id if has_id else None, -32600, "Invalid Request：缺少 method")
        if not has_id:
            # Notifications never get a response; unknown ones are ignored.
            return None
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": __version__},
                }
            elif method in ("notifications/initialized", "initialized"):
                result = {}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = message.get("params")
                if not isinstance(params, dict):
                    return _error(req_id, -32602, "Invalid params：需要 params 对象")
                name = params.get("name")
                args = params.get("arguments")
                if args is None:
                    args = {}
                if not isinstance(args, dict):
                    return _error(req_id, -32602, "Invalid params：arguments 必须是对象")
                if not isinstance(name, str) or name not in TOOL_NAMES:
                    return _error(req_id, -32602, f"没有这个工具：{name}")
                result = self.call_tool(name, args)
            else:
                return _error(req_id, -32601, f"Method not found：{method}")
        except Exception as exc:  # noqa: BLE001 - never crash the loop
            return _error(req_id, -32603, f"Internal error：{type(exc).__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def handle_line(self, line: str) -> str | None:
        """Parse and handle one line of input; returns the serialized response."""
        raw = str(line or "").strip()
        if not raw:
            return None
        try:
            message = json.loads(raw)
        except (ValueError, TypeError) as exc:
            return json.dumps(
                _error(None, -32700, f"Parse error：不是合法 JSON（{exc}）"),
                ensure_ascii=False,
            )
        if not isinstance(message, dict):
            return json.dumps(
                _error(None, -32600, "Invalid Request：一行必须是一条 JSON 对象"),
                ensure_ascii=False,
            )
        response = self.handle(message)
        if response is None:
            return None
        return json.dumps(response, ensure_ascii=False)

    def serve(self, stdin=None, stdout=None) -> int:
        """Read newline-delimited JSON-RPC from ``stdin`` and answer on ``stdout``."""
        fin = stdin if stdin is not None else sys.stdin
        fout = stdout if stdout is not None else sys.stdout
        try:
            for line in fin:
                out = self.handle_line(line)
                if out is not None:
                    fout.write(out + "\n")
                    fout.flush()
        except (BrokenPipeError, KeyboardInterrupt):
            pass
        finally:
            self.close()
        return 0

    # -- argument helpers --------------------------------------------------
    @staticmethod
    def _req_str(args: dict, key: str) -> str:
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"参数 {key} 必填，且必须是非空字符串。")
        return value

    @staticmethod
    def _req_int(args: dict, key: str) -> int:
        value = args.get(key)
        if value is None or isinstance(value, bool):
            raise ValueError(f"缺少参数 {key}（整数）。")
        try:
            if isinstance(value, float) and not value.is_integer():
                raise ValueError
            return int(value)
        except (TypeError, ValueError):
            raise ValueError(f"参数 {key} 必须是整数。") from None

    @staticmethod
    def _parse_importance(args: dict, default: float = api.DEFAULT_IMPORTANCE) -> float:
        value = args.get("importance", default)
        if value is None:
            return default
        try:
            if isinstance(value, bool):
                raise ValueError
            imp = float(value)
        except (TypeError, ValueError):
            raise ValueError("importance 必须是 0.05–1 之间的数字。") from None
        if not (0.05 <= imp <= 1.0):
            raise ValueError("importance 取值范围是 0.05–1（默认 0.8）。")
        return imp

    @staticmethod
    def _opt_keywords(args: dict):
        value = args.get("keywords")
        if value is None:
            return None
        if isinstance(value, str):
            return value
        if episodes.is_sequence(value):
            items = [str(v) for v in value if isinstance(v, (str, int, float))]
            return ", ".join(items)
        raise ValueError("keywords 应为逗号分隔的字符串或字符串数组。")

    def _check_owner(self, row: dict, what: str) -> str | None:
        """Returns a refusal message when the row is outside the read gate."""
        if self._owner_ok(row.get("owner")):
            return None
        return (
            f"这条{what}（#{row.get('id')}，归属 {row.get('owner')}）不在可读范围："
            "默认只允许读取归属 operator 的记忆（设置 AGENT_MEMORY_READ_AGENT=1 可放开）。"
        )

    # -- impression tools --------------------------------------------------
    def _tool_memory_search(self, args: dict) -> str:
        query = self._req_str(args, "query")
        limit = api.clamp_top_k(args.get("limit", api.DEFAULT_TOP_K))
        try:
            min_score = float(args.get("min_score", api.DEFAULT_MIN_SCORE))
        except (TypeError, ValueError):
            min_score = api.DEFAULT_MIN_SCORE
        min_score = max(0.0, min(50.0, min_score))
        owners = self._visible_owners()
        visible_rows = store.load_impressions(self.conn, None, owners=owners)
        if not visible_rows:
            total_all = store.count_impressions(self.conn)
            if total_all == 0:
                return "记忆库是空的。"
            if not self.gate_open:
                return (
                    "记忆库里没有可读的记忆：默认只允许读取归属 operator 的记忆"
                    "（设置 AGENT_MEMORY_READ_AGENT=1 可放开读侧闸）。"
                )
            return "记忆库是空的。"
        stats: dict = {}
        hits = api.search_memory(
            self.conn,
            query,
            agent_id=None,
            owners=owners,
            top_k=limit,
            min_score=min_score,
            use_fts=True,
            use_synonyms=True,
            stats=stats,
        )
        if not hits:
            return (
                f"没有找到相关的记忆。\n"
                f"（本次扫描 {stats.get('scanned', len(visible_rows))} 条，最高分 "
                f"{stats.get('best', 0.0):.2f}，门槛 {min_score:.2f}；可以换个说法、增加关键词或降低 min_score）"
            )
        header = (
            f"找到 {len(hits)} 条（扫描 {stats.get('scanned', len(visible_rows))} 条，"
            f"门槛 {min_score:.2f}）："
        )
        return header + "\n\n" + api.format_search(hits)

    def _tool_memory_read(self, args: dict) -> str:
        imp_id = self._req_int(args, "id")
        row = store.get_impression(self.conn, imp_id)
        if row is None:
            return f"没有找到编号为 #{imp_id} 的记忆。"
        refusal = self._check_owner(row, "记忆")
        if refusal:
            return refusal
        return api.format_memory(row)

    def _tool_memory_remember(self, args: dict) -> str:
        text = self._req_str(args, "text")
        keywords = self._opt_keywords(args)
        importance = self._parse_importance(args)
        clean, hits = sensitive.redact(text)
        pieces, dropped = store.split_memory(clean)
        written = api.remember(
            self.conn,
            text,
            owner=OWNER_SELF,
            importance=importance,
            keywords=keywords,
            source="mcp",
            origin="mcp:external",
            said_by="agent",
            events_path=self.events_path,
        )
        if written == 0:
            return "这条已经记过了，没有新增（重复内容会被去重；空白内容不会写入）。"
        note = f"已记下 {written} 条（归属 {OWNER_SELF}，重要度 {importance:.2f}，来源 mcp）。"
        if dropped or len(pieces) > 1:
            note += (
                f"\n原文超过 {store.PIECE_SOFT_LIMIT} 字：已按句子拆成 {len(pieces)} 条"
                f"（最多 {store.MAX_PIECES} 条）；"
            )
            note += (
                f"另有 {dropped} 段超出上限未写入，请把剩余内容分开再记。"
                if dropped
                else "每条正文已截到上限以内。"
            )
        if hits:
            note += f"\n敏感信息已隐去：{sensitive.summary(hits).removeprefix('已隐去 ')}。"
        return note

    def _tool_memory_forget(self, args: dict) -> str:
        imp_id = self._req_int(args, "id")
        row = store.get_impression(self.conn, imp_id)
        if row is None:
            return f"没有找到编号为 #{imp_id} 的记忆。"
        refusal = self._check_owner(row, "记忆")
        if refusal:
            return refusal
        reason = args.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ValueError("参数 reason 必须是字符串。")
        reason = str(reason or "").strip()[:200]
        if row.get("status") == "archived":
            return f"#{imp_id} 已经是归档状态。"
        ok = api.forget(
            self.conn, imp_id, reason=reason, by="agent", events_path=self.events_path
        )
        if not ok:
            return f"没有找到编号为 #{imp_id} 的记忆。"
        return f"已归档 #{imp_id}：正文保留、不再参与召回，变更已写入事件流水。"

    def _tool_memory_supersede(self, args: dict) -> str:
        old_id = self._req_int(args, "old_id")
        text = self._req_str(args, "text")
        keywords = self._opt_keywords(args)
        importance = self._parse_importance(args)
        old = store.get_impression(self.conn, old_id)
        if old is None:
            return f"旧条目 #{old_id} 不存在。"
        refusal = self._check_owner(old, "记忆")
        if refusal:
            return refusal
        if old.get("status") not in store.VISIBLE_STATUSES:
            return (
                f"旧条目 #{old_id} 当前状态是 {old.get('status')}，只有 active/faded 的条目能被取代。"
            )
        row = self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM impressions").fetchone()
        before = int(row[0]) if row else 0
        written = api.remember(
            self.conn,
            text,
            owner=OWNER_SELF,
            importance=importance,
            keywords=keywords,
            source="mcp",
            origin="mcp:supersede",
            said_by="agent",
            events_path=self.events_path,
        )
        if written == 0:
            return "新内容与已有记忆重复，没有新增；旧条目未改动。"
        new_rows = self.conn.execute(
            "SELECT id FROM impressions WHERE id > ? ORDER BY id ASC", (before,)
        ).fetchall()
        new_ids = [int(r[0]) for r in new_rows]
        if not new_ids:
            return "取代失败：新条目没有写入成功，旧条目未改动。"
        result = supersede_mod.mark(self.conn, old_id, new_ids[0], events_path=self.events_path)
        if result != "ok":
            for nid in new_ids:
                store.set_impression_status(
                    self.conn,
                    nid,
                    "archived",
                    by="agent",
                    note="取代失败，回滚新条目",
                    events_path=self.events_path,
                )
            rolled = ", ".join(f"#{i}" for i in new_ids)
            return f"取代失败：{result}\n新写入的 {rolled} 已归档回滚，旧条目未改动。"
        extra = ""
        if len(new_ids) > 1:
            extra = "（新内容较长，拆成多条：" + ", ".join(f"#{i}" for i in new_ids) + "）"
        return (
            f"已用 #{new_ids[0]} 取代 #{old_id}：旧条目标记为 superseded 并保留可追溯，"
            f"不再参与召回。{extra}"
        )

    def _tool_memory_list_events(self, args: dict) -> str:
        kind = args.get("kind")
        if kind is not None:
            kind = str(kind).strip()
            if kind == "":
                kind = None
            elif kind not in events.KINDS:
                return f"没有「{kind}」这一类。可选：{' / '.join(events.KINDS)}"
        limit_raw = args.get("limit", 20)
        try:
            limit = int(limit_raw)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(200, limit))
        imp_id = None
        if args.get("id") is not None:
            imp_id = self._req_int(args, "id")
        rows = events.tail(limit=limit, imp_id=imp_id, kind=kind, path=self.events_path)
        if not rows:
            return "还没有事件记录。"
        return events.render(rows)

    # -- episode tools -----------------------------------------------------
    def _tool_episode_save(self, args: dict) -> str:
        title = args.get("title")
        if title is None:
            title = ""
        if not isinstance(title, str):
            raise ValueError("参数 title 必须是字符串。")
        body = self._req_str(args, "body")
        keywords = self._opt_keywords(args)
        lesson = args.get("lesson")
        if lesson is not None and not isinstance(lesson, str):
            raise ValueError("参数 lesson 必须是字符串。")
        episode_id = args.get("id")
        if episode_id is not None:
            if not isinstance(episode_id, str) or not episode_id.strip():
                raise ValueError("参数 id 若提供，必须是非空字符串。")
            episode_id = episode_id.strip()
        created_at = args.get("created_at")
        if created_at is not None and not isinstance(created_at, str):
            raise ValueError("参数 created_at 必须是 ISO-8601 字符串。")
        default_imp = 0.8
        if "importance" in args and args.get("importance") is not None:
            try:
                imp = float(args["importance"])
            except (TypeError, ValueError):
                raise ValueError("importance 必须是 0–1 之间的数字。") from None
            if not (0.0 <= imp <= 1.0):
                raise ValueError("importance 取值范围是 0–1（默认 0.8）。")
            default_imp = imp
        existed = bool(episode_id) and episodes.read(episode_id, episodes_dir=self.episodes_dir) is not None
        saved = episodes.save(
            episode_id,
            title,
            body,
            episodes_dir=self.episodes_dir,
            agent_id="default",
            owner=OWNER_SELF,
            importance=default_imp,
            keywords=keywords,
            lesson=lesson or "",
            created_at=created_at,
            record_event=True,
        )
        action = "已覆盖保存" if existed else "已保存"
        note = f"{action}卷宗 {saved['id']}（{saved['title']}，{len(saved.get('body', ''))} 字）。"
        if saved.get("redacted"):
            note += f"\n敏感信息已隐去：{str(saved['redacted']).removeprefix('已隐去 ')}。"
        return note

    def _tool_episode_read(self, args: dict) -> str:
        episode_id = self._req_str(args, "id").strip()
        ep = episodes.read(episode_id, episodes_dir=self.episodes_dir)
        if ep is None:
            return f"没有找到卷宗「{episode_id}」。"
        refusal = self._check_episode_owner(ep, episode_id)
        if refusal:
            return refusal
        body, _hits = sensitive.redact(ep.get("body", ""))
        title_text = sensitive.redact(str(ep.get("title") or ""))[0]
        lesson_text = sensitive.redact(str(ep.get("lesson") or ""))[0]
        keywords_raw = ", ".join(
            sensitive.redact(str(k))[0] for k in (ep.get("keywords") or [])
        )
        status = str(ep.get("status") or "active")
        status_text = status
        if status == "superseded" and ep.get("superseded_by"):
            status_text += f" · 被替代为 {ep['superseded_by']}"
        elif status == "archived" and ep.get("archive_reason"):
            reason = sensitive.redact(str(ep.get("archive_reason") or ""))[0]
            status_text += f" · 归档原因：{reason}"
        lines = [
            f"# {title_text}",
            f"编号：{ep.get('id', '')}",
            f"时间：{ep.get('created_at', '')}",
            f"归属：{ep.get('owner', '')} · 关键词：{keywords_raw or '（无）'}",
            f"状态：{status_text}",
        ]
        if ep.get("lesson"):
            lines.append(f"结论：{lesson_text}")
        if ep.get("sources"):
            lines.append("来源印象：" + ", ".join(f"#{i}" for i in ep["sources"]))
        lines.append("")
        lines.append(body.strip())
        return "\n".join(lines)

    def _tool_episode_search(self, args: dict) -> str:
        query = self._req_str(args, "query")
        try:
            limit = int(args.get("limit", 5))
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(20, limit))
        owner_filter = None if self.gate_open else OWNER_SELF
        hits = episodes.search(
            query, limit, episodes_dir=self.episodes_dir, owner=owner_filter
        )
        if not hits:
            visible = episodes.list(self.episodes_dir, status="active")
            if owner_filter is not None:
                visible = [e for e in visible if e.get("owner") == OWNER_SELF]
            if not visible:
                all_rows = episodes.list(self.episodes_dir, status="all")
                if all_rows and not self.gate_open:
                    return (
                        "卷宗库里没有可读的卷宗：默认只允许读取归属 operator 的卷宗"
                        "（设置 AGENT_MEMORY_READ_AGENT=1 可放开读侧闸）。"
                    )
                if not all_rows:
                    return "卷宗库是空的。"
                return "没有找到相关的卷宗。可以换个说法或换关键词。"
            return "没有找到相关的卷宗。可以换个说法或换关键词。"
        blocks: list[str] = []
        for score, ep in hits:
            body_text = " ".join(str(ep.get("body", "")).split())
            body_text = sensitive.redact(body_text)[0]
            preview = body_text[:120] + ("…" if len(body_text) > 120 else "")
            title_text = sensitive.redact(str(ep.get("title") or ""))[0]
            lesson_text = sensitive.redact(str(ep.get("lesson") or ""))[0]
            block = (
                f"《{title_text}》（编号 {ep.get('id', '')}，相关度 {score:.2f}，"
                f"{ep.get('created_at', '')}，归属 {ep.get('owner', '')}）\n{preview}"
            )
            if ep.get("lesson"):
                block += f"\n结论：{lesson_text}"
            blocks.append(block)
        return f"找到 {len(hits)} 份卷宗：\n\n" + "\n\n".join(blocks)

    def _check_episode_owner(self, ep: dict, episode_id: str | None = None) -> str | None:
        """Returns a refusal message when the episode is outside the read gate."""
        if self._owner_ok(ep.get("owner")):
            return None
        label = episode_id or ep.get("id", "")
        return (
            f"卷宗「{label}」（归属 {ep.get('owner')}）不在可读范围："
            "默认只允许读取归属 operator 的内容（设置 AGENT_MEMORY_READ_AGENT=1 可放开）。"
        )

    @staticmethod
    def _parse_episode_importance(args: dict) -> float | None:
        if "importance" not in args or args.get("importance") is None:
            return None
        value = args["importance"]
        try:
            if isinstance(value, bool):
                raise ValueError
            imp = float(value)
        except (TypeError, ValueError):
            raise ValueError("importance 必须是 0–1 之间的数字。") from None
        if not (0.0 <= imp <= 1.0):
            raise ValueError("importance 取值范围是 0–1（默认 0.8）。")
        return imp

    def _tool_episode_list(self, args: dict) -> str:
        raw_status = args.get("status", "active")
        if raw_status is None:
            raw_status = "active"
        if not isinstance(raw_status, str):
            raise ValueError("参数 status 必须是字符串。")
        status = raw_status.strip().lower() or "active"
        if status not in episodes.LIST_STATUSES:
            return (
                f"没有「{raw_status}」这种状态。可选："
                f"{' / '.join(episodes.LIST_STATUSES)}"
            )
        try:
            limit = int(args.get("limit", 20))
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(100, limit))
        all_rows = episodes.list(self.episodes_dir, status="all")
        visible = [e for e in all_rows if self._owner_ok(e.get("owner"))]
        if not visible:
            if all_rows and not self.gate_open:
                return (
                    "卷宗库里没有可读的卷宗：默认只允许读取归属 operator 的卷宗"
                    "（设置 AGENT_MEMORY_READ_AGENT=1 可放开读侧闸）。"
                )
            return "卷宗库是空的。"
        if status == "all":
            rows = visible
        else:
            rows = [e for e in visible if e.get("status", "active") == status]
        if not rows:
            return f"没有状态为 {status} 的卷宗。"
        lines = ["编号 | 标题 | 时间 | 归属 | 状态"]
        for ep in rows[:limit]:
            title_text = sensitive.redact(str(ep.get("title") or ""))[0]
            lines.append(
                f"{ep.get('id', '')} | {title_text} | {ep.get('created_at', '')} | "
                f"{ep.get('owner', '')} | {ep.get('status', 'active')}"
            )
        return "\n".join(lines)

    def _tool_episode_forget(self, args: dict) -> str:
        episode_id = self._req_str(args, "id").strip()
        ep = episodes.read(episode_id, episodes_dir=self.episodes_dir)
        if ep is None:
            return f"没有找到卷宗「{episode_id}」。"
        refusal = self._check_episode_owner(ep, episode_id)
        if refusal:
            return refusal
        reason = args.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ValueError("参数 reason 必须是字符串。")
        reason = str(reason or "").strip()[:200]
        status = str(ep.get("status") or "active")
        if status == "archived":
            return f"卷宗「{episode_id}」已经是归档状态。"
        if status == "superseded":
            new_id = ep.get("superseded_by", "")
            return (
                f"卷宗「{episode_id}」已被取代（被替代为 {new_id}），不能归档；"
                "只有 active 卷宗可以归档。"
            )
        if status != "active":
            return f"卷宗「{episode_id}」当前状态是 {status}，只有 active 卷宗可以归档。"
        try:
            archived = episodes.archive(
                episode_id,
                reason,
                episodes_dir=self.episodes_dir,
                events_path=self.events_path,
            )
        except Exception as exc:  # noqa: BLE001 - report failure without partial state
            return f"归档失败：{type(exc).__name__}: {exc}"
        if archived is None:
            return f"没有找到卷宗「{episode_id}」。"
        return (
            f"已归档卷宗 {episode_id}：正文保留可追溯，不再参与检索，"
            "变更已写入事件流水。"
        )

    def _tool_episode_supersede(self, args: dict) -> str:
        old_id = self._req_str(args, "old_id").strip()
        body = self._req_str(args, "body")
        old = episodes.read(old_id, episodes_dir=self.episodes_dir)
        if old is None:
            return f"没有找到卷宗「{old_id}」。"
        refusal = self._check_episode_owner(old, old_id)
        if refusal:
            return refusal
        status = str(old.get("status") or "active")
        if status != "active":
            return (
                f"旧卷宗「{old_id}」当前状态是 {status}，只有 active 的卷宗能被取代。"
            )
        title = args.get("title")
        if title is None:
            title = old.get("title", "")
        elif not isinstance(title, str):
            raise ValueError("参数 title 必须是字符串。")
        title = title.strip() or old.get("title", "")
        keywords = self._opt_keywords(args)
        if keywords is None:
            keywords = list(old.get("keywords") or [])
        lesson = args.get("lesson")
        if lesson is None:
            lesson = old.get("lesson", "")
        elif not isinstance(lesson, str):
            raise ValueError("参数 lesson 必须是字符串。")
        importance = self._parse_episode_importance(args)
        if importance is None:
            importance = float(old.get("importance", 0.8))
        new_id = None
        saved: dict = {}
        try:
            saved = episodes.save(
                None,
                title,
                body,
                episodes_dir=self.episodes_dir,
                agent_id="default",
                owner=OWNER_SELF,
                importance=importance,
                keywords=keywords,
                lesson=lesson,
                record_event=False,
            )
            new_id = saved["id"]
            marked = episodes.mark_superseded(
                old_id,
                new_id,
                episodes_dir=self.episodes_dir,
                record_event=False,
                events_path=self.events_path,
            )
            if marked is None:
                raise RuntimeError(f"旧卷宗「{old_id}」不存在")
        except Exception as exc:  # noqa: BLE001 - roll back the new file on failure
            if new_id:
                try:
                    (self.episodes_dir / f"{new_id}.md").unlink(missing_ok=True)
                except OSError:
                    pass
            return (
                f"取代失败：{type(exc).__name__}: {exc}；新卷宗已回滚，旧卷宗未改动。"
            )
        try:
            events.log(
                "slot",
                ids=saved.get("sources", []),
                by="agent",
                source="episode",
                detail={
                    "episode": new_id,
                    "title": str(saved.get("title", ""))[:80],
                    "episode_owner": saved.get("owner", OWNER_SELF),
                    "overwrite": False,
                },
                path=self.events_path,
            )
            events.log(
                "supersede",
                ids=[],
                by="agent",
                source="episode",
                detail={"episode": old_id, "old_id": old_id, "new_id": new_id},
                path=self.events_path,
            )
        except Exception:  # noqa: BLE001 - audit is best-effort
            pass
        note = (
            f"已用卷宗 {new_id} 取代 {old_id}：旧卷宗标记为 superseded 并保留可追溯，"
            "不再参与检索。"
        )
        if saved.get("redacted"):
            note += f"\n敏感信息已隐去：{str(saved['redacted']).removeprefix('已隐去 ')}。"
        return note


# ---------------------------------------------------------------------------
# selftest
# ---------------------------------------------------------------------------


def selftest(verbose: bool = False) -> tuple[bool, list[str]]:
    """Run an end-to-end in-process check over a throwaway temp directory.

    Returns ``(ok, report_lines)``.  Nothing is written outside the temp dir,
    which is removed before returning.
    """
    lines: list[str] = []
    ok = True

    def check(cond: bool, label: str) -> None:
        nonlocal ok
        state = "ok" if cond else "FAIL"
        if not cond:
            ok = False
        lines.append(f"  [{state}] {label}")

    tmp = tempfile.mkdtemp(prefix="agent-memory-mcp-selftest-")
    server = None
    try:
        server = MemoryServer(
            db_path=pathlib.Path(tmp) / "memory.db",
            events_path=pathlib.Path(tmp) / "events.jsonl",
            episodes_dir=pathlib.Path(tmp) / "episodes",
            read_agent=True,
        )

        # 1) canonical empty-DB flow over the raw stdio line protocol.
        import io

        stdin = io.StringIO(
            "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "memory_search", "arguments": {"query": "hello"}},
                        }
                    ),
                ]
            )
            + "\n"
        )
        stdout = io.StringIO()
        server.serve(stdin=stdin, stdout=stdout)
        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        check(len(responses) == 3, f"empty DB: 4 lines in → {len(responses)} responses (notification silent)")
        by_id = {r.get("id"): r for r in responses}
        init = by_id.get(1, {}).get("result", {})
        check(
            init.get("protocolVersion") == PROTOCOL_VERSION
            and init.get("serverInfo", {}).get("name") == SERVER_NAME,
            f"initialize: protocol {PROTOCOL_VERSION}, server {SERVER_NAME} {init.get('serverInfo', {}).get('version')}",
        )
        tools = by_id.get(2, {}).get("result", {}).get("tools", [])
        names = [t.get("name") for t in tools]
        wanted = {
            "memory_search",
            "memory_read",
            "memory_remember",
            "memory_forget",
            "memory_supersede",
            "memory_list_events",
            "episode_save",
            "episode_read",
            "episode_search",
            "episode_list",
            "episode_forget",
            "episode_supersede",
        }
        check(len(tools) == 12 and wanted.issubset(set(names)), f"tools/list: {len(tools)} tools ({', '.join(names)})")
        empty_text = by_id.get(3, {}).get("result", {}).get("content", [{}])[0].get("text", "")
        check(
            not by_id.get(3, {}).get("result", {}).get("isError") and "记忆库是空的" in empty_text,
            f"empty DB memory_search: {empty_text}",
        )

        # 2) populated flow through handle_line.
        server.close()
        server = MemoryServer(
            db_path=pathlib.Path(tmp) / "memory.db",
            events_path=pathlib.Path(tmp) / "events.jsonl",
            episodes_dir=pathlib.Path(tmp) / "episodes",
            read_agent=True,
        )
        seq = 10

        def call(name: str, **arguments):
            nonlocal seq
            seq += 1
            raw = server.handle_line(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": seq,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                    ensure_ascii=False,
                )
            )
            resp = json.loads(raw)
            result = resp.get("result", {})
            text = "\n".join(c.get("text", "") for c in result.get("content", []))
            return result, text

        res, text = call(
            "memory_remember",
            text="用户偏好喝乌龙茶，不加糖。",
            keywords="乌龙茶, 饮品",
        )
        check(not res.get("isError") and text.startswith("已记下 1 条"), f"memory_remember: {text.splitlines()[0]}")
        res, text = call("memory_search", query="乌龙茶", limit=3)
        check(not res.get("isError") and "#1" in text and "乌龙茶" in text, "memory_search: keyword query finds #1")
        res, text = call("memory_read", id=1)
        check("正文：用户偏好喝乌龙茶" in text and "关键词：乌龙茶, 饮品" in text, "memory_read: returns full card for #1")
        res, text = call("memory_supersede", old_id=1, text="用户改喝普洱茶，不加糖。", keywords="普洱茶, 饮品")
        check(not res.get("isError") and "#2" in text and "取代 #1" in text, f"memory_supersede: {text}")
        res, text = call("memory_search", query="乌龙茶", limit=3)
        check("#1" not in text.split("正文：")[0] if "正文：" in text else "#1" not in text, "memory_search after supersede: #1 no longer recalled")
        res, text = call("memory_search", query="普洱茶", limit=3)
        check("#2" in text, "memory_search: new memory #2 is recalled")
        res, text = call("episode_save", id="selftest-ep", title="Selftest episode", body="Deploy checklist: verify backup before migration.", keywords="deploy, checklist", lesson="Backup first.")
        check(not res.get("isError") and "selftest-ep" in text, f"episode_save: {text.splitlines()[0]}")
        res, text = call("episode_read", id="selftest-ep")
        check("# Selftest episode" in text and "Backup first." in text and "状态：active" in text, "episode_read: returns front matter + body")
        res, text = call("episode_search", query="deploy checklist", limit=3)
        check("selftest-ep" in text, "episode_search: finds the saved episode")
        res, text = call("episode_list")
        check("selftest-ep" in text and "编号 | 标题 | 时间 | 归属 | 状态" in text, "episode_list: lists active episode with columns")
        res, text = call(
            "episode_supersede",
            old_id="selftest-ep",
            body="Deploy checklist v2: verify backup and restore before migration.",
        )
        check(not res.get("isError") and "取代 selftest-ep" in text, f"episode_supersede: {text.splitlines()[0]}")
        new_ep_id = ""
        for row in episodes.list(pathlib.Path(tmp) / "episodes", status="active"):
            if row["id"] != "selftest-ep" and "Selftest episode" == row["title"]:
                new_ep_id = row["id"]
        check(bool(new_ep_id), "episode_supersede: new episode generated with inherited title")
        res, text = call("episode_read", id="selftest-ep")
        check(
            "状态：superseded" in text and f"被替代为 {new_ep_id}" in text and "Backup first." in text,
            "episode_read: superseded episode still traceable",
        )
        res, text = call("episode_search", query="deploy checklist", limit=3)
        check(new_ep_id in text and "编号：selftest-ep\n" not in text, "episode_search: only active episodes are searched")
        res, text = call("episode_forget", id=new_ep_id, reason="selftest archive")
        check(not res.get("isError") and f"已归档卷宗 {new_ep_id}" in text, f"episode_forget: {text}")
        res, text = call("episode_list")
        check(new_ep_id not in text and " | selftest-ep | " not in text, "episode_list: default hides archived/superseded")
        res, text = call("episode_list", status="archived")
        check(new_ep_id in text and "| archived" in text, "episode_list: status=archived shows archived episode")
        res, text = call("episode_read", id=new_ep_id)
        check("状态：archived" in text and "selftest archive" in text, "episode_read: archived episode shows reason")
        res, text = call("memory_remember", text="card 4111 1111 1111 1111 and sk-abcdefghijklmnop123456")
        check(not res.get("isError") and "敏感信息已隐去" in text, "memory_remember: sensitive values redacted")
        res, text = call("memory_search", query="4111 1111", limit=3)
        check("4111 1111" not in text, "memory_search: raw card number never stored")
        res, text = call("memory_list_events", limit=50)
        check("supersede" in text and "add" in text and "已隐去" in text, "memory_list_events: audit trail present, detail masked")
        res, text = call("memory_list_events", kind="supersede")
        check("supersede" in text and "old_id=" in text and "new_id=" in text, "memory_list_events: episode supersede events recorded")
        bad = json.loads(server.handle_line("{not json"))
        check(bad.get("error", {}).get("code") == -32700, "malformed JSON → -32700")
        bad = json.loads(server.handle_line("[1, 2, 3]"))
        check(bad.get("error", {}).get("code") == -32600, "non-object JSON → -32600")
        bad = json.loads(server.handle_line(json.dumps({"jsonrpc": "2.0", "id": 99, "method": "nope"})))
        check(bad.get("error", {}).get("code") == -32601, "unknown method → -32601")
        res, text = call("memory_read", id="not-an-int")
        check(res.get("isError") is True, "bad tool argument → isError result, process alive")
        msg = server.handle_line(json.dumps({"jsonrpc": "2.0", "id": 100, "method": "ping"}))
        check(json.loads(msg).get("result") == {}, "ping still answers after errors")
    except Exception as exc:  # noqa: BLE001 - selftest must always report cleanly
        ok = False
        lines.append(f"  [FAIL] unexpected exception: {type(exc).__name__}: {exc}")
    finally:
        if server is not None:
            server.close()
        shutil.rmtree(tmp, ignore_errors=True)
    return ok, lines


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

_HELP_EPILOG = """\
接入示例（stdio，一行一条 JSON-RPC 2.0）：
  Claude Code:  claude mcp add agent-memory-mcp -e AGENT_MEMORY_HOME=~/.agent-memory-mcp -- agent-memory-mcp
  Codex CLI:    codex mcp add agent-memory-mcp -- agent-memory-mcp
  通用 mcp.json（Claude Desktop / 其他客户端）:
    {"mcpServers": {"agent-memory-mcp": {"command": "agent-memory-mcp", "args": [], "env": {"AGENT_MEMORY_HOME": "~/.agent-memory-mcp"}}}}
  尚未安装时可用：  python -m agent_memory_mcp
  自检：            agent-memory-mcp --selftest   或   python -m agent_memory_mcp --selftest
  环境变量：AGENT_MEMORY_HOME（默认 ~/.agent-memory-mcp）、AGENT_MEMORY_READ_AGENT=1（放开只读 operator 的读侧闸）
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-memory-mcp",
        description="agent-memory-mcp MCP stdio server: local three-layer memory (messages, impressions, episodes) for AI assistants.",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="run the built-in end-to-end self-test in a throwaway temp directory and exit",
    )
    parser.add_argument(
        "--version", action="version", version=f"agent-memory-mcp {__version__}"
    )
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.selftest:
        print(f"agent-memory-mcp {__version__} selftest")
        ok, lines = selftest()
        for line in lines:
            print(line)
        print("selftest: PASS" if ok else "selftest: FAIL")
        return 0 if ok else 1
    server = MemoryServer()
    return server.serve()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
