"""agent-history: index agent transcripts into ParadeDB and query them.

Writer commands (init, index, rebuild, reclassify-prompts, backfill-pi-lane-usage, create-indexes,
postpass, embed, enrich, collect-git, vocab) connect with the writer DSN: --dsn, else $AGENT_HISTORY_DSN, else `dsn`
in the config file. Reader commands (search, efficiency) use the reader DSN when one is configured,
else the writer DSN. `tag` connects as the narrow ah_tagger role: --dsn, else the PG variables in
$AGENT_HISTORY_TAGGER_ENV or ~/.config/agent-history/tagger.env; it never falls back to the writer.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from contextlib import ExitStack, redirect_stderr, redirect_stdout, suppress
from pathlib import Path

from . import load, telemetry
from .config import ConfigError, load_config
from .drain import Drain

SQL_DIR = Path(__file__).resolve().parent / "sql"

# Commands whose stdout/stderr is shipped as worker logs. A failure there is reported as one line with
# a fixed category and the exception type, never the exception message: driver, provider and OS
# messages can quote a DSN, a path, a provider response body or row text.
WORKER_COMMANDS = frozenset(
    {
        "index",
        "embed",
        "enrich",
        "postpass",
        "collect-git",
        "collect",
        "init",
        "seed-pricing",
        "rebuild",
        "reclassify-prompts",
        "backfill-pi-lane-usage",
        "create-indexes",
        "embed-gc",
        "create-vector-index",
        "vocab",
    }
)
# Commands that accept --every and drain on SIGTERM/SIGINT instead of dying mid-pass.
PERIODIC = ("index", "embed", "enrich")
_command: str | None = None  # the parsed subcommand of the current process, for run()
# Set by the latest main() call so a periodic loop and the pass span can say what went wrong without
# the nested output: the config error that ended it, and a usage source left unknown by an index pass.
_config_failure: ConfigError | None = None
_usage_unknown: str | None = None


def failure_category(error: BaseException) -> str:
    """A fixed, content-free category for an exception."""
    if isinstance(error, ConfigError):
        return "config"
    if type(error).__name__ == "ProviderError":
        return "provider"
    if type(error).__module__.split(".")[0] == "psycopg":
        return "database"
    if isinstance(error, OSError):
        return "io"
    if isinstance(error, LookupError):
        return "provider"
    return "error"


def config_category(error: ConfigError) -> str:
    """`config`, plus the fixed config key at fault when known: never a value or a path."""
    return f"config: {error.key}" if error.key else "config"


def failure_line(command: str, error: BaseException) -> str:
    return f"agent-history: {command} failed ({failure_category(error)}: {type(error).__name__})"


class _WithheldLog(logging.Handler):
    """Last-resort handler: a library warning names its logger and level, never its message."""

    def emit(self, record: logging.LogRecord) -> None:
        # A broken diagnostic sink must not interrupt the original command.
        with suppress(Exception):
            sys.stderr.write(
                f"agent-history: {record.name} {record.levelname} (message withheld)\n"
            )


def _thread_failure(hook: threading.ExceptHookArgs) -> None:
    if hook.exc_type is SystemExit:
        return
    category = failure_category(hook.exc_value) if hook.exc_value is not None else "error"
    print(
        f"agent-history: background thread failed ({category}: {hook.exc_type.__name__})",
        file=sys.stderr,
    )


def _unraisable(hook) -> None:
    print(f"agent-history: ignored exception ({type(hook.exc_value).__name__})", file=sys.stderr)


def bound_diagnostics() -> None:
    """Process-wide: unhandled-thread, unraisable and unconfigured-logging output stays content-free."""
    logging.lastResort = _WithheldLog(logging.WARNING)
    threading.excepthook = _thread_failure
    sys.unraisablehook = _unraisable


def run(argv: list[str] | None = None) -> int:
    """Console entry point. A worker command fails loudly with one bounded line instead of a traceback."""
    bound_diagnostics()
    try:
        return main(argv)
    except Exception as error:
        if _command not in WORKER_COMMANDS:
            raise
        print(failure_line(_command, error), file=sys.stderr)
        return 1


def _sources(config, overrides: list[str] | None) -> dict[str, Path]:
    if not overrides:
        return dict(config.sources)
    out: dict[str, Path] = {}
    for item in overrides:
        namespace, sep, directory = item.partition("=")
        if not sep:
            # Never echo the supplied value: a worker's stderr is shipped as logs.
            raise SystemExit("--source expects NAMESPACE=DIR")
        from .config import NAMESPACE

        if not NAMESPACE.match(namespace):
            raise SystemExit(
                "--source namespace must look like claude-<name>, codex-<name>, pi-<name>, opencode-<name> or antigravity-<name>"
            )
        out[namespace] = Path(directory).expanduser().resolve()
    return out


def _ensure_search_indexes(conn) -> bool:
    """Create the BM25 indexes after the first load (they are built after bulk loads, not before)."""
    present = conn.execute("SELECT to_regclass('ah.message_search_idx') IS NOT NULL").fetchone()[0]
    conn.commit()
    if present:
        return False
    load.create_post_load_indexes(conn)
    return True


def _writer_dsn(args, config) -> str:
    # "" rather than None: load.connect must not go looking in another config file.
    return args.dsn or os.environ.get("AGENT_HISTORY_DSN") or config.dsn or ""


def _reader(args, config):
    import psycopg

    dsn = (
        args.dsn
        or os.environ.get("AGENT_HISTORY_READER_DSN")
        or config.reader_dsn
        or os.environ.get("AGENT_HISTORY_DSN")
        or config.dsn
    )
    if not dsn:
        raise SystemExit(
            "agent-history: no database DSN (set AGENT_HISTORY_DSN or dsn in the config)"
        )
    conn = psycopg.connect(dsn, application_name="agent-history-cli", autocommit=False)
    conn.read_only = True
    return conn


def _print_rows(rows, columns, as_json: bool) -> None:
    if as_json:
        print(
            json.dumps([dict(zip(columns, row)) for row in rows], default=str, ensure_ascii=False)
        )
        return
    for row in rows:
        print("\t".join("" if v is None else str(v).replace("\n", " ")[:200] for v in row))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-history",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dsn", help="database DSN (overrides AGENT_HISTORY_DSN and the config file)"
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="config file (default $AGENT_HISTORY_CONFIG or ~/.config/agent-history/config.toml)",
    )
    parser.add_argument(
        "--format", choices=("aligned", "csv", "json", "expanded"), default="aligned"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="apply the baseline schema, migrations and analytics SQL")
    seed = sub.add_parser(
        "seed-pricing",
        help="run the optional list-price seed, or --file <sql>, such as ah.price_adjustment rows",
    )
    seed.add_argument("--file", type=Path, default=SQL_DIR / "seed_pricing.sql")

    idx = sub.add_parser("index", help="incremental index of new or changed transcript bytes")
    idx.add_argument(
        "--source",
        action="append",
        metavar="NAMESPACE=DIR",
        help="index these homes instead of the configured ones (repeatable)",
    )
    idx.add_argument(
        "--archive-root",
        type=Path,
        help="index an archive laid out as <root>/<namespace>/... instead of the source map",
    )
    idx.add_argument(
        "--namespace", action="append", help="with --archive-root: only these namespaces"
    )
    idx.add_argument("--limit-files", type=int)
    idx.add_argument("--every", type=float, help="repeat index every N seconds (positive)")

    reb = sub.add_parser("rebuild", help="empty every derived table and re-index from the sources")
    reb.add_argument("--source", action="append", metavar="NAMESPACE=DIR")
    recl = sub.add_parser(
        "reclassify-prompts",
        help="reparse, in one transaction, sessions whose stored prompts the current classifier would split",
    )
    recl.add_argument("--source", action="append", metavar="NAMESPACE=DIR")
    recl.add_argument("--dry-run", action="store_true", help="report counts only; write nothing")
    lane_usage = sub.add_parser(
        "backfill-pi-lane-usage",
        help="restore missing pi lane summary identity for one indexed session",
    )
    lane_usage.add_argument("--namespace", required=True, help="configured pi source namespace")
    lane_usage.add_argument("--session", required=True, help="owning pi session UID")
    lane_usage.add_argument("--source", action="append", metavar="NAMESPACE=DIR")
    lane_usage.add_argument(
        "--dry-run", action="store_true", help="report counts only; write nothing"
    )
    check = sub.add_parser(
        "rebuild-check", help="read-only source-tier counts and rebuild refusal decision"
    )
    check.add_argument("--source", action="append", metavar="NAMESPACE=DIR")

    sub.add_parser(
        "create-indexes", help="create the BM25 indexes (done automatically after the first index)"
    )
    sub.add_parser(
        "postpass", help="run link resolution, rollups and loop tagging for dirty sessions"
    )
    sub.add_parser("stats", help="row counts and meta")

    srch = sub.add_parser(
        "bm25-search", help="BM25 search over prompts, replies, briefs, reports and summaries"
    )
    srch.add_argument("query")
    srch.add_argument(
        "--context", help="named namespace set from the config (default: default_context)"
    )
    srch.add_argument("--since", help="ISO timestamp lower bound")
    srch.add_argument("--limit", type=int, default=20)
    srch.add_argument("--mode", choices=("all", "any", "phrase"), default="all")
    srch.add_argument("--json", action="store_true")

    eff = sub.add_parser(
        "efficiency", help="classify each LLM call by what triggered it (ah.efficiency)"
    )
    eff.add_argument("--session", help="session_uid (root or child)")
    eff.add_argument("--agent-id", default="")
    eff.add_argument(
        "--calls", action="store_true", help="one row per call instead of per-session totals"
    )
    eff.add_argument("--context", help="named namespace set (default: default_context)")
    eff.add_argument("--json", action="store_true")

    emb = sub.add_parser(
        "embed", help="embed new message chunks (needs [embedding] enabled = true)"
    )
    emb.add_argument("--cap", type=int, default=3_000_000, help="token cap for this run (0 = none)")
    emb.add_argument(
        "--daily-cap", type=int, default=30_000_000, help="UTC-day token cap (0 = none)"
    )
    emb.add_argument("--every", type=float, help="repeat embed every N seconds (positive)")
    enr = sub.add_parser(
        "enrich",
        help="summarise and tag settled root sessions (needs [enrich] enabled = true)",
    )
    enr.add_argument("--every", type=float, help="repeat enrich every N seconds (positive)")
    enr.add_argument("--once", action="store_true", help="one pass and exit (the default)")
    enr.add_argument(
        "--limit", type=int, default=200, help="at most this many sessions per pass (default 200)"
    )
    enr.add_argument("--session", help="only this root session_uid, if it is due")
    enr_sub = enr.add_subparsers(dest="enrich_command")
    retag = enr_sub.add_parser(
        "retag", help="mark tags (or, with --summaries, summaries) stale for the normal queue"
    )
    retag_scope = retag.add_mutually_exclusive_group()
    retag_scope.add_argument("--topic", help="only sessions now tagged with this topic")
    retag_scope.add_argument(
        "--summaries", action="store_true", help="mark every catalogue summary stale instead"
    )
    gcp = sub.add_parser("embed-gc", help="delete orphan ah.embedding rows")
    gcp.add_argument("--dry-run", action="store_true")
    gcp.add_argument("--max-rows", type=int, default=50_000)
    sub.add_parser(
        "create-vector-index", help="build the HNSW index on ah.embedding (after a backfill)"
    )

    usage = sub.add_parser(
        "litellm-usage", help="fill unknown proxied usage from LiteLLM spend logs ([litellm])"
    )
    usage.add_argument("--days", type=int, default=90, help="look back this many days (default 90)")
    sub.add_parser(
        "collect-git", help="ingest commits of the configured [git] repos into ah.git_commit"
    )
    sub.add_parser("mcp", help="run the read-only MCP server on stdio")
    from . import reader

    reader_parser = reader.build_parser()
    reader_sub = next(
        a for a in reader_parser._actions if isinstance(a, argparse._SubParsersAction)
    )
    reader_commands = set(reader_sub.choices)
    for name, child in reader_sub.choices.items():
        sub.add_parser(name, parents=[child], add_help=False, help=child.description or child.prog)
    col = sub.add_parser(
        "collect", help="collect repository, CI, tracker, feature and permission metadata"
    )
    col.add_argument("--dry-run", action="store_true")
    col.add_argument("--rescan-days", type=int)
    voc = sub.add_parser("vocab", help="load the controlled tag vocabulary, or print its version")
    voc_sub = voc.add_subparsers(dest="vocab_command", required=True)
    voc_load = voc_sub.add_parser(
        "load", help="upsert the file's tags as active and deactivate the tags it no longer lists"
    )
    voc_load.add_argument(
        "file", type=Path, help='JSON file: {"work_kind": [...], "topics": [...]}'
    )
    voc_sub.add_parser("version", help="sha256 of the active vocabulary")
    tag = sub.add_parser(
        "tag", help="manual session tags: add, remove or list them (as ah_tagger, tagger.env)"
    )
    tag_sub = tag.add_subparsers(dest="tag_command", required=True)
    from .tagging import AGENTS

    tag_add = tag_sub.add_parser("add", help="tag a root session (a sub-agent uid tags its root)")
    tag_add.add_argument("session_uid")
    tag_add.add_argument("tag", help="a-z, 0-9 and . _ : -, at most 64 characters (project:name)")
    tag_add.add_argument(
        "--agent", choices=AGENTS, help="the session's agent; required before it is indexed"
    )
    tag_add.add_argument("--note", help="optional note, at most 500 characters")
    tag_add.add_argument("--by", default="cli", help="short client label (default cli)")
    tag_rm = tag_sub.add_parser("rm", help="remove a tag from a session")
    tag_rm.add_argument("session_uid")
    tag_rm.add_argument("tag")
    tag_rm.add_argument("--agent", choices=AGENTS)
    tag_ls = tag_sub.add_parser(
        "ls", help="every tag with its session count, or one session's tags"
    )
    tag_ls.add_argument("session_uid", nargs="?")
    tag_ls.add_argument("--agent", choices=AGENTS)

    args = parser.parse_args(argv)
    global _command, _config_failure, _usage_unknown
    _command = args.command
    _config_failure = _usage_unknown = None
    workers = {
        "index": "index.pass",
        "embed": "embed.pass",
        "enrich": "enrich.pass",
        "postpass": "postpass.pass",
        "collect-git": "collect_git.pass",
        "collect": "collect.pass",
    }
    if args.command == "enrich":
        if args.enrich_command and (args.every is not None or args.once or args.session):
            parser.error("enrich retag takes no pass options")
        if args.every is not None and args.once:
            parser.error("--once and --every are exclusive")
        if args.limit < 1:
            parser.error("--limit must be positive")
    if args.command == "index":
        if args.namespace and not args.archive_root:
            parser.error("--namespace requires --archive-root")
        if args.source and args.archive_root:
            parser.error("--source cannot be used with --archive-root")
    # These print their own rows instead of going through psql, as the other readers do.
    if args.format in ("csv", "expanded") and (
        args.command in ("bm25-search", "efficiency")
        and not args.json
        or args.command == "tag"
        and args.tag_command == "ls"
    ):
        parser.error("bm25-search, efficiency and tag ls support only --format aligned or json")
    if args.command not in workers or getattr(args, "enrich_command", None):
        return _dispatch(args, parser, argv, reader_commands)
    with telemetry.lifecycle("agent-history-" + args.command):
        if args.command in PERIODIC and args.every is not None:
            return _dispatch(args, parser, argv, reader_commands)
        with telemetry.pass_span(workers[args.command]) as span:
            result = _dispatch(args, parser, argv, reader_commands)
            if result:
                span.counts({"errors": 1})
                if _config_failure is not None:
                    span.failed("config", _config_failure.key)
            return result


def _start_collection(args, runs_directory: Path):
    """Start the metric collectors beside the periodic indexer, or return None.

    Collection exists only to feed OTLP metrics: with metric export disabled nothing is collected and
    no collector state is touched. Any setup failure leaves the indexer running without metrics; the
    staleness alert on the collection runs counter makes that visible. Collector settings are read
    once, at startup: a change to them needs a restart.
    """
    from .metrics.otlp import Bridge, Refresher

    bridge = Bridge.create()
    if bridge is None:
        return None
    try:
        from .metrics import Collector
        from .metrics.archive import ArchiveCollector
        from .metrics.catalogue import CatalogueCollector, RunCollector
        from .metrics.collection import Collection, State
        from .metrics.self import SelfCollector

        config = load_config(args.config)
        setting = config.exporter
        dsn: str | None = (
            args.dsn
            or os.environ.get("AGENT_HISTORY_READER_DSN")
            or config.reader_dsn
            or os.environ.get("AGENT_HISTORY_DSN")
            or config.dsn
        )
        builders = {
            "archive": lambda: ArchiveCollector(
                setting.hot,
                setting.cold,
                setting.incoming,
                setting.conflicts,
                retention_days=setting.retention_days,
                retention_exclude_namespaces=setting.retention_exclude_namespaces,
                namespaces=config.sources,
                labels=config.metrics_labels,
            ),
            "runs": lambda: RunCollector(runs_directory),
            "self": SelfCollector,
        }
        if "efficiency" in setting.collectors:
            from .metrics.efficiency import EfficiencyCollector

            builders["efficiency"] = lambda: EfficiencyCollector(config, setting.state_dir)
        if dsn:
            # No database to read otherwise: collect everything else rather than nothing.
            builders["catalogue"] = lambda: CatalogueCollector(dsn)
        collectors: list[Collector] = [
            builders[name]() for name in setting.collectors if name in builders
        ]
        collection = Collection(
            collectors,
            State(setting.state_dir, config.metrics_labels),
            setting.refresh_interval,
            bridge=bridge,
        )
    except Exception:  # noqa: BLE001 - Opaque metric setup failures must leave indexing running.
        # Fixed event and line: never the exception text, which could carry a path or DSN.
        telemetry.emit("telemetry.configuration.invalid", {})
        print("agent-history: metric collection disabled (config)", file=sys.stderr)
        return None
    refresher = Refresher(collection)
    refresher.start()
    return refresher


def _tag(args) -> int:
    import psycopg

    from . import tagging

    try:
        if args.tag_command != "ls":
            tagging.check_tag(args.tag)  # refuse a malformed tag before connecting
        with tagging.connect(args.dsn) as conn:
            if args.tag_command == "add":
                result = tagging.add(
                    conn, args.session_uid, args.tag, args.agent, args.note, args.by
                )
            elif args.tag_command == "rm":
                result = tagging.remove(conn, args.session_uid, args.tag, args.agent)
            else:
                columns, rows = tagging.listing(conn, args.session_uid, args.agent)
                _print_rows(rows, columns, args.format == "json")
                return 0
    except tagging.TagError as exc:
        print(f"agent-history: tag: {exc}", file=sys.stderr)
        return 2
    except psycopg.Error as exc:
        # The server's primary message names a privilege or constraint, never the connection.
        detail = exc.diag.message_primary
        reason = type(exc).__name__ + (f": {detail}" if detail else "")
        print(f"agent-history: tag: {reason}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def _dispatch(args, parser, argv, reader_commands):
    global _config_failure, _usage_unknown
    from . import reader

    if args.command == "tag":
        return _tag(args)

    # Periodic workers reload config inside the suppressed single-shot iteration.
    if args.command in PERIODIC and args.every is not None:
        if args.every <= 0:
            parser.error("--every must be positive")
        once = list(argv if argv is not None else sys.argv[1:])
        # Match argparse's accepted long-option abbreviations and =value form.
        # Other options keep their original spelling and ordering.
        for position, token in enumerate(once):
            option, separator, _ = token.partition("=")
            if option.startswith("--") and "--every".startswith(option):
                del once[position : position + (1 if separator else 2)]
                break
        # The public single-shot commands intentionally do not write private Alloy
        # textfiles. Periodic container workers supply a shared-volume destination
        # to the existing producer emitters without changing their catalogue logic.
        output = Path("/var/lib/alloy/textfile-agent-history")
        refresher = None
        if args.command == "index":
            original_refresh = load.refresh

            def observed_refresh(conn, *call_args, **call_kwargs):
                parameters = list(call_args)
                if len(parameters) >= 5:
                    parameters[4] = output / "agent-history.prom"
                else:
                    call_kwargs["textfile"] = output / "agent-history.prom"
                return original_refresh(conn, *parameters, **call_kwargs)

            load.refresh = observed_refresh
        elif args.command == "embed":
            from . import embed

            original_embed_run = embed.run

            def observed_embed_run(conn, *call_args, **call_kwargs):
                try:
                    stats = original_embed_run(conn, *call_args, **call_kwargs)
                except Exception:
                    embed.write_metrics(
                        conn, embed.EmbedStats(), False, output / "agent-history-embed.prom"
                    )
                    raise
                embed.write_metrics(conn, stats, True, output / "agent-history-embed.prom")
                return stats

            embed.run = observed_embed_run
        stack = ExitStack()
        try:
            if args.command == "index":
                # The periodic indexer also hosts the metric collectors, on their own thread and cadence,
                # so a slow or failing index pass never stops metrics and a collector never fails a pass.
                refresher = _start_collection(args, output)
            drain = stack.enter_context(Drain(args.command))
            while not drain.requested:
                category = None
                try:
                    # A bounded sink: discard routine nested output, including diagnostics
                    # emitted before an exception. Never retain transcript/error text in memory.
                    with (
                        open(os.devnull, "w") as sink,
                        redirect_stdout(sink),
                        redirect_stderr(sink),
                    ):
                        result = main(once)
                    if result and _config_failure is not None:
                        # The nested diagnostic was discarded: name the failing key instead.
                        category = config_category(_config_failure)
                    elif result:
                        category = "status"
                except SystemExit as exc:
                    # Escape, do not retry; the interpreter must never print a raw payload.
                    print(
                        f"agent-history: {args.command} stopped "
                        "(message withheld; run one pass without --every to see it)",
                        file=sys.stderr,
                    )
                    raise SystemExit(exc.code if isinstance(exc.code, int) else 1) from None
                except ConfigError as exc:
                    category = config_category(exc)
                except Exception as exc:  # noqa: BLE001 - Retry opaque pass failures with a fixed category.
                    category = failure_category(exc)
                if category:
                    print(
                        f"agent-history: {args.command} failed ({category}); retrying",
                        file=sys.stderr,
                    )
                elif _usage_unknown:
                    print(
                        f"agent-history: {args.command} succeeded (usage unknown: {_usage_unknown})",
                        file=sys.stderr,
                    )
                else:
                    print(f"agent-history: {args.command} succeeded", file=sys.stderr)
                # Ended iteration spans/logs reach OTLP before the idle interval.
                telemetry.force_flush()
                drain.wait(args.every, sleep=time.sleep)
            drain.drained()
            return 0
        finally:
            stack.close()
            if args.command == "index":
                load.refresh = original_refresh
                if refresher is not None:
                    refresher.stop()
                    refresher.collection.quiesce()
            elif args.command == "embed":
                embed.run = original_embed_run

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        _config_failure = exc
        print(f"agent-history: config: {exc}", file=sys.stderr)
        return 2
    from .common import set_automation_prefixes

    set_automation_prefixes(config.classification.automation_prefixes)

    if args.command in reader_commands or args.command == "mcp":
        # Preserve the reader's arguments, SQL and output shape, including search's hybrid modes.
        previous = {
            key: os.environ.get(key) for key in ("AGENT_HISTORY_CONFIG", "AGENT_HISTORY_READER_DSN")
        }
        try:
            if args.config:
                os.environ["AGENT_HISTORY_CONFIG"] = str(args.config)
            if args.dsn:
                os.environ["AGENT_HISTORY_READER_DSN"] = args.dsn
            if args.command == "mcp":
                from .mcp_server import main as mcp_main

                return mcp_main()
            args.cmd = args.command
            return reader.execute(args)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    if args.command == "collect":
        from .collect_git import main as collect_main

        options = ["--config", str(args.config)] if args.config else []
        if args.dry_run:
            options.append("--dry-run")
        if args.rescan_days is not None:
            options.extend(["--rescan-days", str(args.rescan_days)])
        return collect_main(options, dsn=args.dsn)

    if args.command == "vocab":
        from . import vocab

        entries = None
        if args.vocab_command == "load":
            try:
                entries = vocab.parse(json.loads(args.file.read_text()))
            except (OSError, ValueError) as exc:
                # A JSON or shape error names a position, never the operator's vocabulary text.
                reason = exc if isinstance(exc, vocab.VocabError) else type(exc).__name__
                print(f"agent-history: vocab: {reason}", file=sys.stderr)
                return 2
        with load.connect(_writer_dsn(args, config)) as conn:
            if entries is None:
                print(vocab.version(conn))
            else:
                load.apply_schema(conn)
                conn.commit()
                print(json.dumps(vocab.load(conn, entries)))
        return 0

    if args.command == "rebuild-check":
        with _reader(args, config) as conn:
            _, report = load.check_rebuild_sources(
                conn, _sources(config, args.source), config.cold_sources
            )
            print(json.dumps(report, sort_keys=True))
            return 1 if any(r["refused"] for r in report.values()) else 0

    if args.command in ("bm25-search", "efficiency"):
        conn = _reader(args, config)
        try:
            namespaces = config.namespaces(args.context)
            if args.command == "bm25-search":
                cur = conn.execute(
                    "SELECT ts, namespace, session_uid, agent_id, message_class, round(score::numeric, 3), snippet "
                    "FROM ah.search(%s, %s, %s::timestamptz, %s, %s)",
                    (args.query, namespaces, args.since, args.limit, args.mode),
                )
            elif args.calls:
                cur = conn.execute(
                    "SELECT e.session_uid, e.agent_id, e.ts, e.response_id, e.role, e.trigger, e.model "
                    "FROM ah.efficiency_calls(%s, %s, %s) e ORDER BY e.session_uid, e.agent_id, e.ts, e.response_id",
                    (namespaces, args.session, args.agent_id if args.session else None),
                )
            elif args.session is not None:
                cur = conn.execute(
                    "SELECT * FROM ah.efficiency(%s, %s, %s)",
                    (namespaces, args.session, args.agent_id),
                )
            else:
                from psycopg.rows import dict_row

                from .efficiency.summary import bounded_efficiency_summary

                with conn.cursor(row_factory=dict_row) as summary_cur:
                    summary_rows, coverage = bounded_efficiency_summary(
                        summary_cur, namespaces, None
                    )
                columns = list(summary_rows[0].keys()) if summary_rows else []
                _print_rows(
                    [tuple(row[col] for col in columns) for row in summary_rows],
                    columns,
                    args.json or args.format == "json",
                )
                print(
                    f"agent-history: efficiency: {coverage.note(session_arg='--session')}",
                    file=sys.stderr,
                )
                return 0
            rows = cur.fetchall()
            _print_rows(rows, [d.name for d in cur.description], args.json or args.format == "json")
            return 0
        except ConfigError as exc:
            print(f"agent-history: {exc}", file=sys.stderr)
            return 2
        finally:
            conn.close()

    try:
        conn = load.connect(_writer_dsn(args, config))
    except load.MissingDSN as exc:
        if args.command not in PERIODIC:
            raise
        # A configuration error like any other: a periodic worker names the key and retries.
        _config_failure = ConfigError(str(exc), key="dsn")
        print(exc, file=sys.stderr)
        return 2
    try:
        if args.command == "index":
            if args.archive_root:
                stats = load.refresh(
                    conn, args.archive_root, None, args.namespace, args.limit_files, None
                )
            else:
                from . import litellm_usage

                stats = load.refresh(
                    conn,
                    None,
                    None,
                    None,
                    args.limit_files,
                    None,
                    sources=_sources(config, args.source),
                    cold_sources=config.cold_sources,
                    usage_fill=litellm_usage.filler(config.litellm),
                )
                _usage_unknown = stats.usage_fill_failed
            if not stats.lock_held:
                _ensure_search_indexes(conn)
            return 1 if stats.errors else 0
        if args.command == "rebuild":
            stats = load.rebuild(
                conn,
                None,
                None,
                None,
                sources=_sources(config, args.source),
                cold_sources=config.cold_sources,
            )
            return 1 if stats.errors else 0
        if args.command == "reclassify-prompts":
            load.reclassify_prompts(
                conn,
                None,
                None,
                sources=_sources(config, args.source),
                cold_sources=config.cold_sources,
                dry_run=args.dry_run,
            )
            return 0
        if args.command == "backfill-pi-lane-usage":
            result = load.backfill_pi_lane_usage(
                conn,
                _sources(config, args.source),
                args.namespace,
                args.session,
                dry_run=args.dry_run,
            )
            return 1 if result["refused_sources"] else 0
        if args.command == "stats":
            print(json.dumps(load.stats_report(conn), indent=2, default=str))
            return 0
        if args.command in ("embed", "embed-gc", "create-vector-index"):
            from . import embed

            if args.command == "embed":
                try:
                    provider = embed.provider_from_config(config)
                except LookupError as exc:
                    print(f"agent-history: {exc}", file=sys.stderr)
                    return 2
                stats = embed.run(
                    conn,
                    provider,
                    args.cap,
                    args.daily_cap,
                    gc_interval_hours=embed.GC_INTERVAL_HOURS,
                )
                print(json.dumps(stats.__dict__, default=str))
            elif args.command == "embed-gc":
                print(
                    json.dumps(
                        embed.gc_stats_dict(
                            embed.gc(conn, dry_run=args.dry_run, max_rows=args.max_rows)
                        )
                    )
                )
            else:
                embed.create_vector_index(conn)
            return 0
        if args.command == "enrich":
            from . import enrich

            if args.enrich_command == "retag":
                print(json.dumps(enrich.retag(conn, args.topic, args.summaries)))
                return 0
            try:
                settings, client = enrich.from_config(config)
            except LookupError as exc:
                print(f"agent-history: {exc}", file=sys.stderr)
                return 2
            stats = enrich.run(conn, settings, client, limit=args.limit, session=args.session)
            print(json.dumps(stats.__dict__, default=str))
            return 0
        if args.command == "collect-git":
            from .collect_git import collect

            print(json.dumps(collect(conn, config)))
            return 0
        if not load.try_lock(conn):
            print("another index run holds the lock; exiting")
            return 0
        try:
            if args.command == "init":
                print("applied" if load.apply_schema(conn, force=True) else "unchanged")
                conn.commit()
            elif args.command == "seed-pricing":
                load.apply_schema(conn)
                conn.execute(args.file.read_text())
                conn.commit()
                print("seeded")
            elif args.command == "create-indexes":
                load.create_post_load_indexes(conn)
            elif args.command == "litellm-usage":
                from . import litellm_usage

                if args.days < 1:
                    parser.error("--days must be positive")
                run_fill = litellm_usage.filler(config.litellm, days=args.days)
                if run_fill is None:
                    print("agent-history: [litellm] needs a dsn and namespaces", file=sys.stderr)
                    return 2
                try:
                    print(json.dumps(run_fill(conn)))
                except litellm_usage.SourceUnavailable as exc:
                    conn.rollback()
                    print(f"agent-history: litellm-usage failed ({exc.label})", file=sys.stderr)
                    return 1
                conn.commit()
            elif args.command == "postpass":
                print(json.dumps(load.post_passes(conn)))
                conn.commit()
        finally:
            load.unlock(conn)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(run())
