"""Command line entry point for agent-memory-mcp.

With no arguments the process speaks MCP over stdio (JSON-RPC 2.0, one
message per line), exactly like the ``agent-memory-mcp`` console script.
Human-facing subcommands are provided for local inspection::

    python -m agent_memory_mcp                  # serve MCP over stdio
    python -m agent_memory_mcp --selftest       # built-in end-to-end self-test
    python -m agent_memory_mcp serve            # same as no arguments
    python -m agent_memory_mcp search "关键词" [--limit 3]
    python -m agent_memory_mcp add "要记住的话" [--keywords a,b] [--importance 0.8]
    python -m agent_memory_mcp episode save [id] --title T --body B
    python -m agent_memory_mcp episode read ID
    python -m agent_memory_mcp episode list
    python -m agent_memory_mcp episode search "关键词"
    python -m agent_memory_mcp events [--limit 20] [--kind add]

Reads go through the same owner gate as the MCP server: by default only
``owner == "operator"`` rows are returned; set ``AGENT_MEMORY_READ_AGENT=1``
to include every owner.  Writes always belong to ``operator``.
"""

from __future__ import annotations

import argparse
import pathlib
import sys

from . import __version__
from . import api
from . import config
from . import episodes as episodes_mod
from . import events
from . import mcp_server
from . import store

OWNER_WRITE = "operator"


def _connect():
    return store.connect(config.db_path())


def _read_owners():
    return None if config.read_agent() else [OWNER_WRITE]


def _cmd_search(args) -> int:
    query = " ".join(args.query).strip()
    if not query:
        print("请提供检索词。", file=sys.stderr)
        return 2
    conn = _connect()
    try:
        stats: dict = {}
        hits = api.search_memory(
            conn,
            query,
            agent_id=None,
            top_k=api.clamp_top_k(args.limit),
            min_score=max(0.0, args.min_score),
            owners=_read_owners(),
            stats=stats,
        )
    finally:
        conn.close()
    if not hits:
        print(
            f"没有找到相关记忆。（扫描 {stats.get('scanned', 0)} 条，最高分 {stats.get('best', 0.0):.2f}）"
        )
        return 1
    print(f"找到 {len(hits)} 条（扫描 {stats.get('scanned', 0)} 条）：\n")
    print(api.format_search(hits))
    return 0


def _cmd_add(args) -> int:
    conn = _connect()
    try:
        written = api.remember(
            conn,
            args.text,
            owner=OWNER_WRITE,
            importance=args.importance if args.importance is not None else api.DEFAULT_IMPORTANCE,
            keywords=args.keywords,
            source="cli",
            origin="cli",
            said_by="operator",
            events_path=config.events_path(),
        )
    finally:
        conn.close()
    if written == 0:
        print("没有新增（空白内容或与已有记忆重复）。")
        return 1
    print(f"已记下 {written} 条（归属 {OWNER_WRITE}）。")
    return 0


def _cmd_episode(args) -> int:
    action = args.action
    if action == "list":
        rows = episodes_mod.list()
        rows = [r for r in rows if config.read_agent() or r.get("owner") == OWNER_WRITE]
        if not rows:
            print("卷宗库是空的。")
            return 0
        for row in rows:
            print(
                f"{row.get('id', '')}\t{row.get('created_at', '')}\t{row.get('owner', '')}\t{row.get('title', '')}"
            )
        return 0
    if action == "read":
        if not args.target:
            print("用法：episode read <id>", file=sys.stderr)
            return 2
        ep = episodes_mod.read(args.target)
        if ep is None:
            print(f"没有找到卷宗「{args.target}」。", file=sys.stderr)
            return 1
        if not (config.read_agent() or ep.get("owner") == OWNER_WRITE):
            print("该卷宗不在可读范围（默认只读 operator；AGENT_MEMORY_READ_AGENT=1 可放开）。", file=sys.stderr)
            return 1
        print(episodes_mod.render_episode_text(ep))
        return 0
    if action == "search":
        target = args.target
        if isinstance(target, list):
            target = " ".join(str(t) for t in target)
        query = str(target or "").strip()
        if not query:
            print("用法：episode search <关键词>", file=sys.stderr)
            return 2
        owner = None if config.read_agent() else OWNER_WRITE
        hits = episodes_mod.search(query, limit=max(1, min(20, int(args.limit))), owner=owner)
        if not hits:
            print("没有找到相关卷宗。")
            return 1
        print(f"找到 {len(hits)} 份卷宗：\n")
        for score, ep in hits:
            preview = " ".join(str(ep.get("body", "")).split())[:120]
            print(
                f"《{ep.get('title', '')}》（编号 {ep.get('id', '')}，相关度 {score:.2f}，{ep.get('created_at', '')}）"
            )
            print(preview)
            if ep.get("lesson"):
                print(f"结论：{ep['lesson']}")
            print()
        return 0
    # save
    body = args.body
    if args.body_file:
        body = pathlib.Path(args.body_file).read_text(encoding="utf-8")
    if not body or not body.strip():
        print("保存卷宗需要 --body 或 --body-file。", file=sys.stderr)
        return 2
    title = args.title
    if not title:
        first = next((line.strip() for line in body.splitlines() if line.strip()), "")
        title = first.lstrip("# ").strip()[:40] or "episode"
    saved = episodes_mod.save(
        args.target,
        title,
        body,
        keywords=args.keywords,
        lesson=args.lesson or "",
        owner=OWNER_WRITE,
        agent_id="default",
    )
    print(f"已保存卷宗 {saved['id']}（{saved['title']}，{len(saved.get('body', ''))} 字）。")
    if saved.get("redacted"):
        print(f"敏感信息已隐去：{str(saved['redacted']).removeprefix('已隐去 ')}。")
    return 0


def _cmd_events(args) -> int:
    rows = events.tail(limit=args.limit, kind=args.kind)
    if not rows:
        print("还没有事件记录。")
        return 0
    print(events.render(rows))
    return 0


def build_parser() -> argparse.ArgumentParser:
    def importance_arg(value: str) -> float:
        try:
            number = float(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"不是有效数字：{value}") from None
        if not (0.05 <= number <= 1.0):
            raise argparse.ArgumentTypeError("importance 取值范围是 0.05–1.0（默认 0.8）")
        return number

    parser = argparse.ArgumentParser(
        prog="agent-memory-mcp",
        description=(
            "agent-memory-mcp: local three-layer memory (messages, impressions, episodes) "
            "for AI assistants, exposed over an MCP stdio server and a small CLI."
        ),
        epilog=mcp_server._HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"agent-memory-mcp {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="serve MCP over stdio (default with no arguments)")
    sub.add_parser("selftest", help="run the built-in end-to-end self-test in a temp directory")

    p_search = sub.add_parser("search", help="search impressions (read gate applies)")
    p_search.add_argument("query", nargs="+")
    p_search.add_argument("--limit", type=int, default=3)
    p_search.add_argument("--min-score", type=float, default=api.DEFAULT_MIN_SCORE)
    p_search.set_defaults(func=_cmd_search)

    p_add = sub.add_parser("add", help="remember one impression (always owner=operator)")
    p_add.add_argument("text")
    p_add.add_argument("--keywords", default=None, help="comma-separated keywords")
    p_add.add_argument("--importance", type=importance_arg, default=None, help="0.05..1.0 (default 0.8)")
    p_add.set_defaults(func=_cmd_add)

    p_ep = sub.add_parser("episode", help="manage episodes (Markdown files)")
    p_ep.add_argument("action", choices=["save", "read", "list", "search"])
    p_ep.add_argument("target", nargs="?")
    p_ep.add_argument("--title", default="")
    p_ep.add_argument("--body", default=None)
    p_ep.add_argument("--body-file", default=None)
    p_ep.add_argument("--keywords", default=None)
    p_ep.add_argument("--lesson", default=None)
    p_ep.add_argument("--limit", type=int, default=5)
    p_ep.set_defaults(func=_cmd_episode)

    p_ev = sub.add_parser("events", help="show recent event log lines (detail masked)")
    p_ev.add_argument("--limit", type=int, default=20)
    p_ev.add_argument("--kind", default=None)
    p_ev.set_defaults(func=_cmd_events)
    return parser


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return mcp_server.main([])
    head = argv[0]
    if head in ("--selftest", "--version", "-h", "--help"):
        # --help / --selftest / --version are owned by the MCP entry point so
        # both invocation styles print the same integration instructions.
        return mcp_server.main(argv)
    if head.startswith("-"):
        return mcp_server.main(argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "serve":
        return mcp_server.main([])
    if args.command == "selftest":
        return mcp_server.main(["--selftest"])
    if args.command == "episode" and args.action == "search" and args.target is None:
        args.target = []
    if getattr(args, "func", None) is None:
        parser.print_help()
        return 2
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
