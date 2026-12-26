"""One portable command adapter for launcher, text CLI, TUI and GUI."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn
from collections.abc import Callable

from agent.runtime.jobs.calendar import quiet_hours, set_quiet_hours, zone
from agent.runtime.jobs.store import DEFAULT_TARGETS, NOTIFY_POLICIES, ONE_SHOT_GRACE, JobStore, finite
from agent.runtime.paths import state_dir


class JobParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def jobs_parser() -> JobParser:
    parser = JobParser(prog="astra jobs", description="Persistent reminders and bounded read-only agent checks.",
                       epilog="Run 'astra jobs serve' separately, or invoke 'astra jobs tick' from your OS scheduler. "
                       "Results go to the local inbox; unknown executions are never retried automatically.")
    commands = parser.add_subparsers(dest="action")
    add = commands.add_parser("add", help="create an explicitly authorized job")
    add.add_argument("name")
    schedule = add.add_mutually_exclusive_group()
    schedule.add_argument("--at", help="one-shot or first UTC/offset ISO timestamp")
    schedule.add_argument("--after", type=float, help="first run after at least 60 seconds")
    schedule.add_argument("--time", help="local time of day, HH:MM on a 24-hour clock; repeats on --days")
    add.add_argument("--every", type=float, default=0, help="fixed interval in seconds, at least 60")
    add.add_argument("--days", default="", help="with --time: weekdays such as mon,wed,fri (default every day)")
    add.add_argument("--tz", default="", help="with --time: IANA time zone (default this computer's)")
    add.add_argument("--notify", choices=sorted(NOTIFY_POLICIES), default="always",
                     help="on_change: deliver a check's result only when it reports something new")
    add.add_argument("--on-mail-from", default=None, help="start on new mail whose sender contains this")
    add.add_argument("--on-mail-subject", default=None, help="start on new mail whose subject contains this")
    add.add_argument("--on-mail-folder", default="INBOX", help="with --on-mail-*: the folder to watch")
    add.add_argument("--on-mail-account", default="", help="with --on-mail-*: the mailbox to watch, by name or "
                                                          "address (default: every configured mailbox)")
    add.add_argument("--on-new-file", metavar="PATTERN", default=None,
                     help="start when a new file matching PATTERN (such as '*.pdf') appears in --workdir")
    add.add_argument("--on-webhook", metavar="EVENT", help="start on a signed delivery, e.g. workflow_run.completed or *")
    add.add_argument("--targets", default=",".join(DEFAULT_TARGETS),
                     help="where results are pushed besides the personal thread and the inbox: desktop "
                          "(default; also notifies a paired phone), weixin, or empty for no push")
    add.add_argument("--catch-up", type=float, help="maximum lateness in seconds, from 1 to 86400")
    add.add_argument("--series", default="", help="a name shared with related checks: each run is given what the "
                                                  "others reported in the last 36 hours, so they do not repeat it")
    add.add_argument("--prompt", required=True)
    add.add_argument("--request", help="original user authorization; required for agent checks")
    add.add_argument("--reminder", action="store_true", help="deliver the text without using a model")
    add.add_argument("--attach", action="append", metavar="FILE", help="send an exact workspace-relative file to your own WeChat (repeatable)")
    add.add_argument("--workdir", type=Path)
    add.add_argument("--model", default="", help="configured model key; without it a check follows the default model")
    add.add_argument("--web", action="store_true", help="allow existing web search/fetch tools for this check")
    add.add_argument("--mail", action="store_true", help="let this check read the configured mailboxes (read-only)")
    add.add_argument("--read-calendar", action="store_true",
                     help="let this check read Calendar and Reminders on macOS (read-only)")
    add.add_argument("--idle", type=float, default=120)
    add.add_argument("--timeout", type=float, default=None,
                     help="hard limit in seconds per run (default 2700 with --web, else 900)")
    add.add_argument("--iterations", type=int, default=None,
                     help="most model rounds per run, 1 to 50 (default 30 with --web, else 10)")
    update = commands.add_parser("update", help="change a job's rounds, time limit, model, targets or catch-up window")
    update.add_argument("id")
    update.add_argument("--iterations", type=int, help="most model rounds per run, 1 to 50")
    update.add_argument("--timeout", type=float, help="hard limit in seconds per run")
    update.add_argument("--model", help="configured model key, or 'default' to follow the default model")
    files = update.add_mutually_exclusive_group()
    files.add_argument("--attach", action="append", metavar="FILE", help="replace WeChat attachments (repeatable)")
    files.add_argument("--clear-attachments", action="store_true")
    update.add_argument("--targets", help="where results are pushed besides the personal thread: desktop, weixin, "
                                          "both comma-separated, or empty for no push")
    update.add_argument("--catch-up", type=float,
                        help="maximum lateness in seconds, from 1 to 86400: a run missed by more is skipped")
    update.add_argument("--series", help="the series shared with related checks, or empty to leave it")
    update.add_argument("--on-webhook", metavar="EVENT", help="also trigger this job on signed events; empty removes an additional webhook")
    for command_parser in (add, update):
        command_parser.add_argument("--monitor-url", help="compare this public URL before calling the model; empty to disable")
        command_parser.add_argument("--monitor-pointer", help="compare only this JSON Pointer, e.g. /tag_name (default: full source)")
    update.add_argument("--request", default="", help="why it changed, kept with the job's authorization")
    followups = commands.add_parser("followups", help="view and manage personal follow-ups")
    followups.add_argument("operation", nargs="?", default="status", choices=(
        "status", "on", "off", "model", "reasoning", "research", "allow", "revoke", "list", "dismiss", "now", "stats",
        "assistance", "assistance-web", "assistance-projects", "executor", "executor-allow", "executor-revoke",
        "read-result", "suggestion-open", "suggestion-later", "suggestion-weekend", "suggestion-ignore",
        "suggestion-decline", "suggestion-archive-delete"))
    followups.add_argument("value", nargs="?")
    followups.add_argument("--days", type=int, help="trial statistics window, 1–90 days (default 14)")
    commands.add_parser("list", help="show jobs and their schedules")
    key = commands.add_parser("webhook-key", help="print a job's signing secret in the local CLI")
    key.add_argument("id")
    key.add_argument("--rotate", action="store_true", help="replace the signing secret")
    listen = commands.add_parser("listen", help="receive signed HTTP webhooks for this home")
    listen.add_argument("--host", default="127.0.0.1")
    listen.add_argument("--port", type=int, default=8901)
    for action in ("show", "pause", "resume", "remove", "run"):
        item = commands.add_parser(action)
        item.add_argument("id")
        if action == "run":
            item.add_argument("--queue", action="store_true",
                              help="leave the extra run to the running scheduler instead of running it here")
    saved = commands.add_parser("transcripts", help="list the saved processes of background runs, or delete them")
    saved.add_argument("--delete-run", default="", metavar="RUN", help="delete one run's process; its result stays")
    saved.add_argument("--delete-group", default="", metavar="JOB",
                       help="delete every process of a job, or of 'assistance' (proactive research) or 'followup'")
    proceed = commands.add_parser("continue", help="copy a run's process into a new ordinary conversation")
    proceed.add_argument("run")
    history = commands.add_parser("history", help="show occurrence outcomes, including missed slots")
    history.add_argument("id", nargs="?", default="")
    history.add_argument("--limit", type=int, default=50)
    inbox = commands.add_parser("inbox", help="read results and delivery receipts")
    inbox.add_argument("--read", default="", help="acknowledge one result by occurrence ID")
    inbox.add_argument("--limit", type=int, default=50)
    quiet = commands.add_parser("quiet", help="show or set the hours when results wait instead of being pushed")
    quiet.add_argument("hours", nargs="*", help="START END as HH:MM (default 23:00 08:00), or 'off'")
    commands.add_parser("tick", help="recover receipts and execute currently due jobs once")
    serve = commands.add_parser("serve", help="foreground standalone scheduler; stop with Ctrl+C")
    serve.add_argument("--poll", type=float, default=5)
    return parser


def job_model_key(selected: str) -> str:
    from agent.cli.model_catalog import configured_model_catalog
    from agent.cli.model_preferences import read_selected_model
    from agent.cli.models import model_profiles

    catalog = configured_model_catalog()
    value = selected or read_selected_model() or os.getenv("LLM_MODEL", "deepseek-flash")
    entry = catalog.resolve_persisted(value)
    if entry is None:
        alias = model_profiles().get(value)
        matches = [item for item in catalog.entries if alias is not None
                   and item.model_id == (alias.model_id or value)
                   and item.base_url.rstrip("/") == alias.base_url.rstrip("/")]
        entry = matches[0] if len(matches) == 1 else None
    if entry is None:
        raise ValueError("Unknown configured model. Choose an explicit --model key.")
    return entry.key


def _with_times(job: dict) -> None:
    if job["spec"].get("trigger"):
        # An event starts it; its stored time is a far-future sentinel that Windows cannot even format.
        job["next_at_utc"] = None
        return
    job["next_at_utc"] = datetime.fromtimestamp(job["next_at"], timezone.utc).isoformat()
    calendar = job["spec"].get("calendar")
    if calendar:
        job["next_at_local"] = datetime.fromtimestamp(job["next_at"], zone(calendar["tz"])).isoformat()


def followups_command(home: Path, operation: str, value: str | None, request_now: Callable[[], None] | None) -> dict:
    from agent.cli import followup_preferences as prefs
    from agent.runtime.followups.planner import planning_status
    from agent.runtime.followups.store import FollowupStore

    if (operation in ("allow", "reasoning", "research", "model", "dismiss", "assistance", "assistance-web",
                      "executor", "executor-allow", "read-result", "assistance-projects", "suggestion-open",
                      "suggestion-later", "suggestion-weekend", "suggestion-ignore", "suggestion-decline",
                      "suggestion-archive-delete")) != (value is not None):
        raise ValueError("Invalid argument for followups " + operation)
    store = FollowupStore(home)
    if operation == "read-result":
        from agent.runtime.jobs.personal import read
        read(store.jobs, value or "")
        return {"read": value}
    now = time.time()
    if operation == "suggestion-archive-delete":
        from agent.runtime.followups import suggestion_archive
        return suggestion_archive.delete(store.jobs, value or "", now)
    if operation.startswith("suggestion-"):
        from agent.runtime.followups.suggestions import feedback
        return feedback(store.jobs, value or "", operation.removeprefix("suggestion-"), now)
    if operation == "list":
        from agent.runtime.followups.view import item_view
        return {group: [item_view(i) for i in items] for group, items in store.list_items(now).items()}
    if operation == "dismiss":
        with store.jobs.transaction() as db:
            if not value or not store.close_item(db, value, "dismissed", now):
                raise ValueError("Unknown or closed follow-up ID.")
    elif operation == "now":
        if request_now is None:
            raise ValueError("Only the personal conversation backend can start follow-up planning.")
        request_now()
    elif operation == "on":
        prefs.set_preference("on", before_enable=store.clear_disabled_copies)
    elif operation != "status":
        prefs.set_preference(operation, value or "")
        if operation == "off":
            store.clear_disabled_copies(prefs.load_followups_mode)
    status = {**prefs.preferences(), **planning_status(store, now)}
    status.pop("latest_new")
    if operation == "assistance":
        level = {"off": "安静", "low": "克制", "active": "积极", "high": "高主动"}[status["assistance"]["level"]]
        status["message"] = f"个人对话的主动帮助已设为「{level}」。" + ("现有建议已归档。" if value == "off" else "")
    if operation in ("off", "revoke", "executor-revoke"):
        status["message"] = ("跟进已关闭，现有建议已归档。" if operation == "off" else
                             "授权已撤回，现有建议已归档，正在进行的后台任务会停下。")
    if operation == "assistance-web":
        status["message"] = (f"已开启主动帮助联网调研。联网、不联网和项目回顾每天合计最多 {status['research_limit']} 件，每件最多 15 轮、15 分钟。"
                             if value == "on" else "已关闭主动帮助的公开检索。")
    if operation == "assistance-projects":
        status["message"] = ("已允许主动帮助参考本机项目资料，成果只进入个人对话。"
                             if value == "on" else "已停止参考本机项目资料。")
    if operation == "revoke" and status["grant_source"] == "consolidation":
        status["message"] = prefs.INHERITED_NOTICE
    return status


def execute_jobs_command(argv: list[str], *, home: Path | None = None,
                         workdir: Path | None = None, allow_execution: bool = False,
                         request_followups: Callable[[], None] | None = None) -> tuple[str, str]:
    parser = jobs_parser()
    if not argv or argv in (["help"], ["--help"], ["-h"]):
        return parser.format_help(), ""
    if "--help" in argv or "-h" in argv:
        # argparse's normal help exits the process; a GUI command must not do so.
        subcommands = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
        child = subcommands.choices.get(argv[0])
        return (child or parser).format_help(), ""
    try:
        args = parser.parse_args(argv)
        if args.action == "followups":
            if args.operation == "stats" and args.value is None:
                from agent.runtime.followups.stats import stats

                value = stats(home or state_dir(), 14 if args.days is None else args.days)
            else:
                if args.days is not None or args.operation == "stats":
                    raise ValueError("Use followups stats [--days N].")
                value = followups_command(home or state_dir(), args.operation, args.value, request_followups)
            return json.dumps(value, ensure_ascii=False, indent=2), ""
        if args.action in ("update", "pause", "resume", "remove", "run"):
            JobStore(home or state_dir()).user_job(args.id)
        if args.action == "run" and args.queue:
            return json.dumps(JobStore(home if home is not None else state_dir()).request_run(args.id),
                              ensure_ascii=False, indent=2), ""
        if args.action in {"run", "tick", "serve"} and not allow_execution:
            raise ValueError("Start execution with 'astra jobs run ID', 'astra jobs tick', or 'astra jobs serve' "
                             "in a separate terminal. Job checks never run inside the active conversation.")
        if args.action == "listen":
            if not allow_execution:
                raise ValueError("Run astra jobs listen in a separate terminal.")
            try:
                from agent.cli.jobs_webhook import listen
                listen(home or state_dir(), args.host, args.port)
            except ModuleNotFoundError as exc:
                if exc.name not in ("starlette", "uvicorn"):
                    raise
                raise ValueError("Install Astra's server extra to use the webhook listener.") from exc
            return "", ""
        store = JobStore(home if home is not None else state_dir())
        if args.action == "webhook-key":
            if not allow_execution:
                raise ValueError("Use astra jobs webhook-key in a local terminal to retrieve a signing secret.")
            return store.webhook_key(args.id, rotate=args.rotate), ""
        if args.action == "add":
            period = finite(args.every, 0, 365 * 86400, "Interval")
            now = time.time()
            calendar = None
            next_at: float | None = None
            trigger = None
            mail_trigger = args.on_mail_from is not None or args.on_mail_subject is not None
            if sum((mail_trigger, args.on_webhook is not None, args.on_new_file is not None)) > 1:
                raise ValueError("Choose one type of event trigger.")
            if args.on_webhook is not None:
                trigger = {"type": "webhook", "event": args.on_webhook}
            elif mail_trigger:
                trigger = {"type": "mail", "from": args.on_mail_from or "", "subject": args.on_mail_subject or "",
                           "folder": args.on_mail_folder, "account": args.on_mail_account}
            elif args.on_new_file is not None:
                trigger = {"type": "file", "pattern": args.on_new_file}
            if trigger and (args.time or args.at or args.after is not None or period):
                raise ValueError("A job starts on a schedule or on an event, not both.")
            if trigger is None:
                if args.time:
                    if period:
                        raise ValueError("Choose --every or --time, not both.")
                    calendar = {"time": args.time, "days": [day for day in args.days.split(",") if day.strip()],
                                "tz": args.tz}
                elif args.days or args.tz:
                    raise ValueError("--days and --tz apply to --time.")
                elif args.at:
                    instant = datetime.fromisoformat(args.at.replace("Z", "+00:00"))
                    if instant.tzinfo is None:
                        raise ValueError("--at needs an explicit UTC Z or numeric timezone offset.")
                    next_at = instant.timestamp()
                elif args.after is not None or period:
                    delay = finite(args.after if args.after is not None else period, 60, 365 * 86400, "Delay")
                    next_at = now + delay
                else:
                    raise ValueError("Choose --at, --after, --every or --time.")
            if not args.reminder and not args.request:
                raise ValueError("Agent checks require --request with the original user authorization.")
            model = args.model
            if not args.reminder:
                # Without --model a check follows the default model, read at each run; there must be one now.
                key = job_model_key(model)
                model = key if model else ""
            value = store.add(name=args.name, prompt=args.prompt, original_request=args.request or args.prompt,
                              attachments=args.attach, workdir=args.workdir or workdir or Path.cwd(), next_at=next_at,
                              interval_seconds=period, calendar=calendar, trigger=trigger, notify=args.notify,
                              targets=[target for target in args.targets.split(",") if target.strip()],
                              grace_seconds=args.catch_up if args.catch_up is not None
                              else 3600 if calendar else min(period / 2, 3600) if period else ONE_SHOT_GRACE,
                              kind="reminder" if args.reminder else "check", model=model, web=args.web, mail=args.mail,
                              read_calendar=args.read_calendar,
                              idle_seconds=args.idle, timeout_seconds=args.timeout, max_iterations=args.iterations,
                              series=args.series, monitor_url=args.monitor_url or "", monitor_pointer=args.monitor_pointer or "")
            _with_times(value)
        elif args.action == "update":
            if (args.iterations is None and args.timeout is None and args.model is None and args.targets is None
                    and args.attach is None and not args.clear_attachments
                    and args.catch_up is None and args.series is None and args.monitor_url is None
                    and args.monitor_pointer is None and args.on_webhook is None):
                raise ValueError("Give a job setting to update, such as --model, --series or --monitor-url.")
            model = None if args.model is None else "" if args.model == "default" else job_model_key(args.model)
            targets = None if args.targets is None else [target for target in args.targets.split(",") if target.strip()]
            value = store.update(args.id, request=args.request.strip() or "Changed from the command line.",
                                 max_iterations=args.iterations, timeout_seconds=args.timeout, model=model,
                                 targets=targets, attachments=[] if args.clear_attachments else args.attach,
                                 grace_seconds=args.catch_up, series=args.series,
                                 monitor_url=args.monitor_url, monitor_pointer=args.monitor_pointer, on_webhook=args.on_webhook)
            _with_times(value)
        elif args.action == "list":
            value = [j for j in store.jobs() if j["spec"]["kind"] != "followup"]
            for job in value:
                _with_times(job)
        elif args.action == "show":
            value = {"job": store.user_job(args.id), "occurrences": store.history(args.id)}
        elif args.action in {"pause", "resume", "remove"}:
            value = store.set_state(args.id, {"pause": "paused", "resume": "enabled", "remove": "removed"}[args.action])
        elif args.action == "quiet":
            if args.hours == ["off"]:
                value = {"quiet_hours": set_quiet_hours(store.home, None)}
            elif len(args.hours) == 2:
                value = {"quiet_hours": set_quiet_hours(store.home, {"start": args.hours[0], "end": args.hours[1]})}
            elif not args.hours:
                value = {"quiet_hours": quiet_hours(store.home)}
            else:
                raise ValueError("Give START END, or 'off'.")
        elif args.action == "transcripts":
            from agent.runtime.jobs import transcripts
            from agent.ui.background_runs import background_runs

            if args.delete_run and args.delete_group:
                raise ValueError("Choose --delete-run or --delete-group.")
            if args.delete_run or args.delete_group:
                value = transcripts.delete(store, run_id=args.delete_run, group=args.delete_group)
            else:
                value = background_runs(store.home, sizes=True)
        elif args.action == "continue":
            from agent.runtime.jobs.transcripts import continue_run

            value = continue_run(store, args.run)
        elif args.action == "history":
            value = store.history(args.id, limit=args.limit, include_internal=False)
        elif args.action == "inbox":
            if args.read:
                store.mark_read(args.read)
            value = store.inbox(limit=args.limit, include_internal=False)
        else:
            from agent.runtime.jobs.scheduler import tick

            from agent.runtime.jobs.triggers import LOOK_SECONDS, TriggerWatcher

            if args.action == "serve":
                poll = finite(args.poll, 1, 60, "Poll interval")
                print(json.dumps({"scheduler": "serving", "home": str(store.home)}, ensure_ascii=False), flush=True)
                watcher = TriggerWatcher(store)
                next_look = 0.0
                while True:
                    if time.monotonic() >= next_look:
                        watcher.look()
                        next_look = time.monotonic() + LOOK_SECONDS
                    result = tick(store)
                    if result["executed"] or result["recovered_unknown"] or result["delivered"]:
                        print(json.dumps(result, ensure_ascii=False), flush=True)
                    time.sleep(poll)
            if args.action == "tick":
                TriggerWatcher(store).look()
            value = tick(store, manual_job=args.id if args.action == "run" else "")
        return json.dumps(value, ensure_ascii=False, indent=2), ""
    except (ValueError, OSError, sqlite3.Error) as exc:
        return "", str(exc) if isinstance(exc, ValueError) else f"Job operation failed: {type(exc).__name__}"


def main(argv: list[str] | None = None) -> int:
    from agent.launcher.installation import discover
    from agent.launcher.locking import RuntimeLease

    # Capture the selected home before loading optional model/provider modules.
    home = state_dir()
    arguments = sys.argv[1:] if argv is None else argv
    with RuntimeLease(discover(), "jobs scheduler" if arguments[:1] == ["serve"] else "jobs command"):
        if (home / ".env").is_file():
            os.environ["ASTRA_ENV_FILE"] = str(home / ".env")
        from agent.cli.environment import load_project_env

        load_project_env(Path(__file__).resolve().parents[2])
        os.environ["ASTRA_HOME"] = str(home)
        try:
            output, error = execute_jobs_command(arguments, home=home,
                                                  workdir=Path(os.getenv("ASTRA_WORKSPACE", str(Path.cwd()))),
                                                  allow_execution=True)
        except KeyboardInterrupt:
            return 130
        print(error or output, file=sys.stderr if error else sys.stdout)
        return 1 if error else 0


if __name__ == "__main__":
    raise SystemExit(main())
