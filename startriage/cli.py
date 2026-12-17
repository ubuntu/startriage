"""CLI argument parsing for startriage."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .config import (
    DEFAULT_USER_CONFIG,
    NO_TEAM,
    AIProvider,
    ConfigError,
    StarTriageConfig,
    UpdateFilter,
    init_user_config,
    load_config,
    update_user_config,
)
from .log import log_setup
from .output import OutputConfig, OutputFormat
from .report import emit_triage_outputs, gather_triage, print_fetch_errors, todo
from .savebugs import BugPersistor, SaveConfig
from .source import TaskFilterOptions
from .sources.github.auth import github_device_flow_login
from .sources.launchpad.finder import connect_launchpad, login_launchpad
from .triage import SOURCES, build_filter, format_login_hint, unauthenticated_sources


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="startriage",
        description="Unified triage tool for Ubuntu bugs, documentation, and forum posts.",
    )

    # Global options
    parser.add_argument(
        "-t",
        "--team",
        metavar="TEAM",
        help="Team config to use (defaults to general.default_team; use 'none' to apply no team config)",
    )
    parser.add_argument(
        "-c",
        "--config",
        metavar="PATH",
        type=Path,
        help=(f"Path to config TOML (default: {DEFAULT_USER_CONFIG})"),
    )
    parser.add_argument(
        "-v", "--verbose", action="count", default=0, help="Increase logging verbosity (repeatable)"
    )
    parser.add_argument("-q", "--quiet", action="count", default=0, help="Reduce logging verbosity")

    # Shared parent parser for subcommands that support --markdown output
    output_p = argparse.ArgumentParser(add_help=False)
    output_p.add_argument(
        "--markdown",
        metavar="PATH",
        help=(
            "Write parallel markdown output to PATH (for Discourse post template). "
            "As a snap, /tmp is private; use a path under your home directory (e.g. ~/triage.md)."
        ),
    )
    output_p.add_argument(
        "--html",
        metavar="PATH",
        help=(
            "Also write a single-page html report to PATH, with rows to check off during a meeting. "
            "As a snap, /tmp is private; use a path under your home directory."
        ),
    )
    output_p.add_argument(
        "--format",
        choices=OutputFormat,
        default=OutputFormat.TERMINAL,
        help="Output format (default: %(default)s)",
    )
    output_p.add_argument(
        "-o", "--open", action="store_true", dest="open_in_browser", help="Open items in web browser"
    )
    output_p.add_argument("--fullurls", action="store_true", help="Show full URLs instead of hyperlinks")

    taskfilter_p = argparse.ArgumentParser(add_help=False)
    interval_exclusive_group = taskfilter_p.add_mutually_exclusive_group()

    interval_exclusive_group.add_argument(
        "-i",
        "--interval",
        default=None,
        metavar="DATE[:DATE]",
        help=(
            "Date interval to select only tasks changed on that day/inside the range: "
            "YYYY-MM-DD, YYYY-MM-DD:YYYY-MM-DD, "
            "or a relative date ('yesterday'). make open ended by ':', e.g. 'yesterday:'."
        ),
    )

    interval_exclusive_group.add_argument(
        "-d",
        "--triage-day",
        default=None,
        metavar="DAY",
        help=("Triage task day to deduce interval from. 'monday' -> fri,sa,sun. tuesday -> mon."),
    )

    taskfilter_p.add_argument(
        "-s",
        "--source",
        default=None,
        metavar="SOURCE[,SOURCE]",
        help=f"Comma-separated sources to include: {', '.join(SOURCES.keys())} (default: all)",
    )
    taskfilter_p.add_argument(
        "--flag-recent",
        type=int,
        default=7,
        metavar="DAYS",
        help="Mark bugs updated within N days with `U` flag (default: %(default)s)",
    )
    taskfilter_p.add_argument(
        "--flag-old",
        type=int,
        default=30,
        metavar="DAYS",
        help="Mark bugs inactive for more than N days with `O` flag (default: %(default)s)",
    )
    taskfilter_p.add_argument("--no-ignore-list", action="store_true", help="Include ignored ubuntu packages")
    pkg_exclusive_group = taskfilter_p.add_mutually_exclusive_group()
    pkg_exclusive_group.add_argument(
        "-p",
        "--package",
        action="append",
        metavar="PKG[,PKG]",
        help=(
            "Query only these Launchpad source packages (repeatable or comma-separated); "
            "works without a team config and defaults to -s launchpad"
        ),
    )
    pkg_exclusive_group.add_argument(
        "--extra-package",
        action="append",
        metavar="PKG[,PKG]",
        help=(
            "Additional Launchpad source packages to include alongside the team's or your subscriptions "
            "(repeatable or comma-separated)"
        ),
    )

    # Shared parent parser for commands that can run the AI agent.
    ai_p = argparse.ArgumentParser(add_help=False)
    ai_p.add_argument(
        "--ai",
        action="store_true",
        help=(
            "Also run AI triage. The agent can only use the tools enabled with "
            "'startriage config ai-tools' (read-only by default)"
        ),
    )
    ai_p.add_argument(
        "--ai-keep-workdir",
        action="store_true",
        help="Keep the AI agent's scratch directory (fetched sources, session files) and print its path",
    )
    ai_p.add_argument(
        "--ai-show-thinking",
        action="store_true",
        help="Stream the AI agent's thinking and tool steps to the terminal while analyzing",
    )
    ai_p.add_argument(
        "--ai-json",
        metavar="PATH",
        help=(
            "Write structured AI analysis and recommended actions as JSON to PATH. "
            "As a snap, /tmp is private; use a path under your home directory."
        ),
    )

    list_p = argparse.ArgumentParser(
        add_help=False,
        epilog="""\
Terminal output — bug flags column (left to right):
  *  direct subscription by the team
  +  last activity NOT from the team (reply pending)
  U  updated recently (within --flag-recent days)
  O  old / dormant (beyond --flag-old days)
  X  expiring (not seen in today's window, --expire-level1/2 days)
  N  new bug since last --compare file
  v  verification-needed-* tag set
  V  verification-done-* tag set

Colors:
RED = needs attention
BLUE = waiting in unapproved queue
GREEN = done
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    sp = parser.add_subparsers(required=True, metavar="COMMAND")

    # --- triage ---
    triage_p = sp.add_parser(
        "triage",
        help="Daily triage",
        parents=[output_p, taskfilter_p, list_p, ai_p],
        epilog=list_p.epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    triage_p.add_argument("--no-expiration", action="store_true", help="Skip expiring bugs subsection")
    triage_p.add_argument(
        "--expire-level1",
        type=int,
        metavar="DAYS",
        help="Days to re-display old expiring bugs (level 1)",
    )
    triage_p.add_argument(
        "--expire-level2",
        type=int,
        metavar="DAYS",
        help="Days to re-display old expiring bugs (level 2)",
    )
    triage_p.add_argument(
        "--extended",
        type=_bool_flag,
        metavar="BOOL",
        help="Display more bug information (assignee). default: %(default)s",
    )
    triage_p.add_argument(
        "--update",
        choices=UpdateFilter,
        help=(
            "Filter by who last updated bugs (default: general.triage_updates); "
            "GitHub items by their last comment, only if team.github_team can be read"
        ),
    )
    triage_p.add_argument(
        "--proposed-min-age",
        type=int,
        metavar="DAYS",
        help="Minimum days of being stuck in proposed to be included in triage",
    )
    triage_p.set_defaults(func=_run_triage)

    # --- todo ---
    todo_p = sp.add_parser(
        "todo",
        help="Tagged bug housekeeping",
        parents=[output_p, taskfilter_p, list_p],
        epilog=list_p.epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    todo_p.add_argument(
        "--subscribed",
        action="store_true",
        help="Show subscription backlog (directly subscribed, tag excluded)",
    )

    todo_p.add_argument("--save-bugs-dir", metavar="PATH", help="Directory to track previous bugs in")
    todo_p.add_argument("-S", "--save", metavar="PATH", help="Set filename to save bugs in")
    todo_p.add_argument("--no-save", action="store_true", help="Do not actually save bug list to file")
    todo_p.add_argument("-C", "--compare", metavar="PATH", help="Set path to saved file to compare bugs to")
    todo_p.set_defaults(func=_run_todo)

    # --- analyze ---
    analyze_p = sp.add_parser(
        "analyze",
        help="Show metadata for one or more Launchpad bugs (add --ai to run the agent)",
        parents=[ai_p],
    )
    analyze_p.add_argument(
        "bug",
        nargs="+",
        metavar="BUG",
        help="Launchpad bug to analyze: full URL, NNNNNN, or #NNNNNN",
    )
    analyze_p.set_defaults(func=_run_analyze)

    # --- config ---
    config_p = sp.add_parser("config", help="Manage configuration")
    config_sp = config_p.add_subparsers(required=True)

    config_setdefaults_p = config_sp.add_parser("set", help="Persist settings to config file")
    config_setdefaults_p.add_argument("--discourse-site", help="Discourse website base URL")
    config_setdefaults_p.add_argument("--discourse-categories", help="Discourse category (comma separated)")
    config_setdefaults_p.add_argument(
        "--default-team",
        help="Set general.default_team in config (use 'none' to clear)",
    )
    config_setdefaults_p.add_argument(
        "--save-bugs-dir", metavar="PATH", help="Directory to track previous bugs in"
    )
    config_setdefaults_p.add_argument(
        "--proposed-min-age",
        type=int,
        metavar="DAYS",
        help="Set days of being stuck in proposed (config's general.proposed_min_age)",
    )
    config_setdefaults_p.add_argument(
        "--github-token",
        metavar="TOKEN",
        help=(
            "Set GitHub API token in config (use 'gh' to auto-fetch from GitHub CLI). "
            "Alternatively set the GITHUB_TOKEN environment variable."
        ),
    )
    config_setdefaults_p.add_argument(
        "--ai-provider",
        choices=AIProvider,
        help="Set AI triage provider in config (ai.provider)",
    )
    config_setdefaults_p.add_argument(
        "--ai-model",
        metavar="MODEL",
        help="Set AI triage model in config (ai.model)",
    )
    config_setdefaults_p.add_argument(
        "--ai-github-token",
        metavar="TOKEN",
        help=(
            "Set Copilot GitHub token in config (ai.github_token). "
            "Alternatively set the COPILOT_GITHUB_TOKEN environment variable."
        ),
    )
    config_setdefaults_p.add_argument(
        "--ai-openrouter-key",
        metavar="KEY",
        help=(
            "Set OpenRouter API key in config (ai.openrouter_api_key). "
            "Alternatively set the OPENROUTER_API_KEY environment variable."
        ),
    )
    config_setdefaults_p.add_argument(
        "--ai-openrouter-base-url",
        metavar="URL",
        help="Set OpenRouter base URL in config (ai.openrouter_base_url)",
    )
    config_setdefaults_p.set_defaults(func=_set_config_settings)

    config_show_p = config_sp.add_parser("show", help="Display resolved configuration")
    config_show_p.set_defaults(func=_show_config)

    config_ai_tools_p = config_sp.add_parser(
        "ai-tools",
        help="Choose the tools the AI agent may use (interactive checklist on a terminal)",
    )
    config_ai_tools_p.add_argument("--list", action="store_true", help="List the tools and their state")
    config_ai_tools_p.add_argument("--enable", metavar="TOOL[,TOOL]", help="Enable these tools")
    config_ai_tools_p.add_argument("--disable", metavar="TOOL[,TOOL]", help="Disable these tools")
    config_ai_tools_p.set_defaults(func=_config_ai_tools)

    # --- init ---
    init_p = sp.add_parser(
        "init",
        help="Interactively set up a user config file and default team",
    )
    init_p.set_defaults(func=_run_init)

    # --- login ---
    login_p = sp.add_parser("login", help="Authorize startriage to access a service")
    login_p.add_argument(
        "service",
        choices=["launchpad", "github"],
        help="launchpad: store credentials in general.lp_credentials_file; "
        "github: store a token via device flow in general.github_token",
    )
    login_p.add_argument(
        "--private",
        action="store_true",
        help="github: also request the read:org scope to recognize github_team members "
        "(the organization may require admin approval)",
    )
    login_p.set_defaults(func=_run_login)

    return parser


def _bool_flag(value: str) -> bool:
    """
    parse a boolean flag from argument.
    we do this to also allow None (= unset, which doesn't work with action=store_true).
    """
    match value.lower():
        case "true" | "1" | "yes" | "y":
            return True
        case "false" | "0" | "no" | "n":
            return False
        case _:
            raise argparse.ArgumentTypeError(f"Invalid boolean value: {value!r}")


def _filter_from_args(
    config: StarTriageConfig, args: argparse.Namespace, source_filter: set[str] | None = None
) -> TaskFilterOptions:
    return build_filter(
        config,
        team=args.team,
        interval=args.interval,
        triage_day=args.triage_day,
        sources=args.source,
        source_filter=source_filter,
        flag_recent=args.flag_recent,
        flag_old=args.flag_old,
        show_expiration=not getattr(args, "no_expiration", False),
        update_filter=getattr(args, "update", None),  # only for triage command
        packages=getattr(args, "package", None),
        extra_packages=getattr(args, "extra_package", None),
        ignore_disabled=args.no_ignore_list,
    )


def _outputcfg_from_args(args: argparse.Namespace, persistor: BugPersistor | None = None) -> OutputConfig:
    ai_json = getattr(args, "ai_json", None)
    return OutputConfig(
        fmt=args.format,
        out=sys.stdout,
        open_in_browser=args.open_in_browser,
        terminal_links=not args.fullurls,
        markdown_path=Path(args.markdown) if args.markdown else None,
        html_path=Path(args.html) if args.html else None,
        ai_json_path=Path(ai_json) if ai_json else None,
        bug_persistor=persistor,
    )


def main() -> None:
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        sys.exit(130)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
    except KeyError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        sys.exit(2)


async def _run() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    log_setup(args.verbose - args.quiet)

    config = load_config(args.config)

    await args.func(args, config)


def _check_unauthenticated_sources(
    config: StarTriageConfig,
    opts: TaskFilterOptions,
    *,
    explicit_sources: str | None,
    source_filter: set[str] | None = None,
) -> None:
    """Without a team (no -t, -p, or -s), hint about unauthenticated sources or fail if none."""
    if explicit_sources or opts.team is not None or opts.packages:
        return
    missing = unauthenticated_sources(config, opts, source_filter)
    if not opts.sources:
        raise ConfigError(format_login_hint(missing, none_logged_in=True))
    if missing:
        print(format_login_hint(missing), file=sys.stderr)


async def _run_triage(args: argparse.Namespace, config: StarTriageConfig) -> None:
    provider = None
    output_cfg = _outputcfg_from_args(args)
    if args.ai:
        # Build the provider up-front so a misconfigured [ai] section fails
        # before the (slow) normal triage run rather than after it. A missing
        # credential raises AIConfigError, which propagates to the top.
        from .ai import build_provider
        from .ai.tool_choice import resolve_tools

        provider = build_provider(config.ai)
        resolve_tools(config, args.config)

    filter = _filter_from_args(config, args)
    _check_unauthenticated_sources(config, filter, explicit_sources=args.source)

    general = config.general
    if args.expire_level1 is not None:
        general = general.model_copy(update={"lp_expire_level1_days": args.expire_level1})
    if args.expire_level2 is not None:
        general = general.model_copy(update={"lp_expire_level2_days": args.expire_level2})
    if args.extended is not None:
        general = general.model_copy(update={"lp_extended": args.extended})
    if args.proposed_min_age is not None:
        general = general.model_copy(update={"proposed_min_age": args.proposed_min_age})
    config.general = general

    # Stage 1: gather sources and stream terminal output.
    results = await gather_triage(config, filter, output_cfg)

    if print_fetch_errors(results):
        sys.exit(1)

    # Stage 2: optional per-item AI analysis (live progress on stderr).
    ai_run = None
    ai_markdown = None
    if args.ai:
        from .ai import RunOptions, analyze_triage_results

        batch = await analyze_triage_results(
            config,
            results,
            provider=provider,
            options=RunOptions(
                keep_workdir=args.ai_keep_workdir,
                verbose=args.verbose > 0,
                show_thinking=args.ai_show_thinking,
            ),
        )
        if batch is not None:
            ai_run = batch.run
            ai_markdown = batch.to_markdown()

    # Stage 3: emit requested outputs (markdown, html, json, or stdout AI report).
    await emit_triage_outputs(
        results,
        filter,
        output_cfg,
        ai_run=ai_run,
        ai_markdown=ai_markdown,
    )


async def _run_todo(args: argparse.Namespace, config: StarTriageConfig) -> None:
    if args.subscribed and (args.package or args.extra_package):
        raise ConfigError("--subscribed cannot be combined with -p/--package or --extra-package")
    if args.flag_recent is None and not args.subscribed:
        args.flag_recent = 6  # default flag-recent for todo mode

    todo_sources = {"launchpad", "github"}
    filter = _filter_from_args(config, args, source_filter=todo_sources)
    _check_unauthenticated_sources(config, filter, explicit_sources=args.source, source_filter=todo_sources)

    save_cfg = SaveConfig(
        savebugs_dir=Path(args.save_bugs_dir) if args.save_bugs_dir else config.general.savebugs_dir,
        override_save=Path(args.save) if args.save else None,
        override_compare=Path(args.compare) if args.compare else None,
        no_save=args.no_save,
    )

    output_cfg = _outputcfg_from_args(args, BugPersistor(save_cfg))

    results = await todo(
        config,
        filter,
        output_cfg=output_cfg,
        subscribed=args.subscribed,
    )

    if print_fetch_errors(results):
        sys.exit(1)


async def _run_init(args: argparse.Namespace, config: StarTriageConfig) -> None:
    init_user_config(config, config_path=args.config)


async def _run_login(args: argparse.Namespace, config: StarTriageConfig) -> None:
    match args.service:
        case "launchpad":
            name = login_launchpad(config.general.lp_credentials_file)
            print(f"Logged into Launchpad as {name}")
        case "github":
            token = await github_device_flow_login(private=args.private)
            path = update_user_config(
                {"general": {"github_token": token}}, config_path=args.config, sensitive=True
            )
            print(f"GitHub token saved to: {path}")
        case _:
            raise NotImplementedError(args.service)


async def _run_analyze(args: argparse.Namespace, config: StarTriageConfig) -> None:
    if not args.ai:
        from .ai import describe_bug_specs

        lp = await asyncio.to_thread(connect_launchpad, config.general.lp_credentials_file)
        report = await describe_bug_specs(lp, args.bug)
        if report is None:
            print("No valid bugs found.", file=sys.stderr)
            return
        print(report)
        return

    from .ai import RunOptions, analyze_bug_specs, build_provider
    from .ai.tool_choice import resolve_tools

    provider = build_provider(config.ai)
    resolve_tools(config, args.config)
    lp = await asyncio.to_thread(connect_launchpad, config.general.lp_credentials_file)
    batch = await analyze_bug_specs(
        config,
        lp,
        args.bug,
        team_name=args.team,
        provider=provider,
        options=RunOptions(
            keep_workdir=args.ai_keep_workdir,
            verbose=args.verbose > 0,
            show_thinking=args.ai_show_thinking,
        ),
    )
    if batch is None:
        print("No valid bugs to triage.", file=sys.stderr)
        return
    if args.ai_json:
        path = batch.run.write_json(Path(args.ai_json))
        print(f"AI analysis JSON written to {path}", file=sys.stderr)
    else:
        print(batch.to_markdown())


async def _set_config_settings(args: argparse.Namespace, _config: StarTriageConfig) -> None:
    updates: dict[str, dict] = {}

    if args.default_team is not None:
        if not args.default_team:
            raise ConfigError("default_team cannot be empty (use '--default-team none' to clear)")
        if args.default_team.lower() == NO_TEAM:
            val: str | None = None
        else:
            _config.get_team(args.default_team)
            val = args.default_team
        updates.setdefault("general", {})["default_team"] = val
    if args.discourse_site:
        updates.setdefault("general", {})["discourse_site"] = args.discourse_site
    if args.discourse_categories:
        if not args.team:
            raise ValueError("error: --discourse-categories requires -t/--team")
        updates.setdefault("team", {}).setdefault(args.team, {})["discourse_categories"] = (
            args.discourse_categories.split(",")
        )
    if args.save_bugs_dir:
        if not Path(args.save_bugs_dir).is_dir():
            raise ValueError(f"error: --save-bugs-dir {args.save_bugs_dir!r} is not a directory")
        updates.setdefault("general", {})["savebugs_dir"] = args.save_bugs_dir
    if args.proposed_min_age is not None:
        updates.setdefault("general", {})["proposed_min_age"] = args.proposed_min_age
    if args.github_token is not None:
        updates.setdefault("general", {})["github_token"] = args.github_token
    if args.ai_provider is not None:
        updates.setdefault("ai", {})["provider"] = str(args.ai_provider)
    if args.ai_model is not None:
        updates.setdefault("ai", {})["model"] = args.ai_model
    if args.ai_github_token is not None:
        updates.setdefault("ai", {})["github_token"] = args.ai_github_token
    if args.ai_openrouter_key is not None:
        updates.setdefault("ai", {})["openrouter_api_key"] = args.ai_openrouter_key
    if args.ai_openrouter_base_url is not None:
        updates.setdefault("ai", {})["openrouter_base_url"] = args.ai_openrouter_base_url

    if not updates:
        print("No settings to update.")
        return

    sensitive = "github_token" in updates.get("general", {}) or bool(
        {"github_token", "openrouter_api_key"} & updates.get("ai", {}).keys()
    )
    path = update_user_config(updates, config_path=args.config, sensitive=sensitive)
    print(f"Settings saved to {path!r}")


async def _show_config(args: argparse.Namespace, config: StarTriageConfig) -> None:
    print(config.show())


async def _config_ai_tools(args: argparse.Namespace, config: StarTriageConfig) -> None:
    from .ai.tool_choice import choose_tools, format_tools, save_tools
    from .ai.tools import REGISTRY, enabled_tool_names

    enabled = set(enabled_tool_names(config.ai))
    if args.enable or args.disable:
        enable = {n.strip() for n in (args.enable or "").split(",") if n.strip()}
        disable = {n.strip() for n in (args.disable or "").split(",") if n.strip()}
        unknown = sorted((enable | disable) - REGISTRY.keys())
        if unknown:
            raise ConfigError(
                f"unknown tool(s): {', '.join(unknown)} (see 'startriage config ai-tools --list')"
            )
        enabled = (enabled | enable) - disable
    elif args.list or not sys.stdin.isatty():
        print(format_tools(enabled))
        return
    else:
        chosen = choose_tools(enabled)
        if chosen is None:
            print("Cancelled, nothing saved.")
            return
        enabled = chosen
    path = save_tools(enabled, args.config)
    print(format_tools(enabled))
    print(f"Saved to {path}")
