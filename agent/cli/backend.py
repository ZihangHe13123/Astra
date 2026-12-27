"""Backend — 被 Ink TUI 子进程调用，stdin/stdout JSON 协议"""

import sys
import os
import json
import hashlib
import time

from agent.ui.json_lines import encode_frame


def _write_event(event: dict) -> None:
    payload = encode_frame(event) + "\n"
    try:
        fd = sys.stdout.fileno()
    except (AttributeError, OSError):
        # Embedded/test streams may not have a descriptor.
        sys.stdout.write(payload)
        sys.stdout.flush()
        return
    # No TextIOWrapper lock is held by the daemon writer when a vanished TUI
    # leaves a blocked pipe behind. Shutdown can time out its join safely.
    data = payload.encode("utf-8")
    while data:
        written = os.write(fd, data)
        if written <= 0:
            raise BrokenPipeError("Backend event pipe made no progress")
        data = data[written:]


def _handshake() -> None:
    _write_event({"type": "backend_hello", "protocol_version": 1,
                  "capabilities": ["ui_queries", "session_ownership", "gui_ready", "response_versions", "desktop_permissions", "delivery_actions"]})


_script_startup_started: float | None = None
if __name__ == "__main__":
    _script_startup_started = time.perf_counter()
    from agent.launcher.locking import protect_backend
    protect_backend()
    # IPC is connected after update exclusion, before optional dependencies.
    # gui_ready still marks completion of runtime and session initialization.
    _handshake()

from agent.runtime.paths import sessions_dir, state_dir, state_path
from agent.runtime.appshot_media import AppshotMediaError

import sqlite3
import asyncio
import contextvars
import functools
from collections import deque
from collections.abc import Callable
from dataclasses import replace
import inspect
import logging
import re
import shlex
import uuid
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

from agent.runtime.provider_errors import (
    format_provider_error,
    is_system_message_order_error,
    summarize_provider_error,
)
from agent.logging_config import setup_logging
from agent.core.msg import ContentBlock, Msg
from agent.core.bus import MessageBus
from agent.runtime.llm import LLMClient, LLMConfig
from agent.runtime.react import ReActAgent
from agent.runtime.code_mode import (
    applied_ptc_runtime, ptc_language_notice, register_run_code_tool, run_code_unavailable_reason, uses_quickjs,
)
from agent.cli.mode_preferences import (
    EFFORT_USAGE,
    REASONING_EFFORTS,
    applies_reasoning_effort,
    apply_reasoning_effort,
    reasoning_effort_status,
    set_reasoning_effort,
)
from agent.cli.ptc_preferences import PTC_MODES, PTC_USAGE, legacy_mode_message, read_ptc_mode, save_ptc_mode
from agent.cli.jobs_commands import job_model_key
from agent.cli.turn_budget import execute_budget_command
from agent.cli.turn_changes_command import execute_changes_command
from agent.cli import backend_commands, backend_protocol
from agent.cli.stream_events import tool_progress_event, tool_result_event
from agent.runtime.bar_mode import BAR_SCENE_TOOL_NAMES, BarModeController
from agent.runtime import approval_time, conversation_edits, conversation_folder, conversation_move
from agent.runtime.minimal_mode import MinimalModeController
from agent.runtime.local_mode import load_local_mode
from agent.runtime.harness import RequestLifecycle, build_health_report
from agent.runtime.mcp import initialize_mcp_tools
from agent.runtime.tracing import configure_tracing
from agent.runtime.startup_profiler import StartupProfiler
from agent.runtime.maintenance import RuntimeMaintenance, format_maintenance_report
from agent.runtime.task_store import (
    TaskSessionMismatch,
    TaskStore,
)
from agent.runtime.approval_inbox import (
    APPROVAL_DECISIONS, TERMINAL_APPROVAL_STATES, WEB_READS, ApprovalError, ApprovalInbox, ApprovalRecord,
)
from agent.runtime.context import AgentContext, SessionSaveError, _valid_message_timestamp
from agent.runtime.interrupted_batch import recover_tool_batch
from agent.runtime.idle_compaction import IdleCompactor
from agent.cli.history import history_tool_results
from agent.runtime.event_stream import RuntimeEventStream
from agent.runtime.event_writer import OrderedEventWriter
from agent.cli.followup_ingress import PersonalMessages
from agent.runtime.followups.recent import CONTINUE_SUGGESTION, QUESTION_ANSWER_PREFIX, recent_chat
from agent.runtime.followups.turns import followup_turn, personal_turn_place, weixin_turn_place
from agent.runtime.async_io import durable_io, routine_io
from agent.runtime.latency import RuntimeProfiler, current_profiler, profile_request
from agent.runtime.user_questions import UserQuestionBroker
from agent.runtime.tools.jobs import person_words, register_jobs_tool
from agent.runtime.tools.calendar import register_calendar_tool
from agent.runtime.tools.mail import register_mail_tool
from agent.runtime.tools.registry import ApprovalTier, ToolDef, ToolRegistry, current_approval_snapshot
from agent.cli.session_lifecycle import ControlledRestart, RESTART_EXIT_CODE
from agent.runtime.background_completion import BackgroundCompletions, wake_display, wake_prompt
from agent.runtime.jobs.host import JobsHost
from agent.runtime.jobs.store import note_interaction
from agent.runtime.jobs.thread import thread_recorder
from agent.runtime.session_wakeup import SessionWakeups, visible_wakeup_history, wakeup_prompt
from agent.runtime.browser_control_transport import set_owner_label_provider
from agent.runtime.peer_deliveries import Operation as DeliveryOperation
from agent.runtime.peer_link import (FAILED_START_RETRY_SECONDS, HEARTBEAT_SECONDS, MAX_TEXT, PERSONAL_PEER_NAME, TAKEN_OVER,
                                     LostTasks, PeerError, PeerLink, PeerVersionMismatch, default_name, fallback_name, handed_background,
                                     incoming_prompt, turn_stopped)
from agent.runtime.tools.peers import register_peer_tools
from agent.runtime.tools.work_items import register_work_items_tool
from agent.runtime.work_items import WorkItemError, WorkItems
from agent.runtime.tools.web import register_web_tools, create_browser_extract_fn, create_browser_status_fn
from agent.runtime.tools.workspace import register_workspace_tools
from agent.runtime.tools.image import register_image_tools, select_vision_tiles_from_holder
from agent.runtime.external_agents import ExternalAgentError, find_agent, start_external_agent
from agent.runtime.conversation_opener import OPENED_JOIN_SECONDS, ConversationOpener, ConversationOpenError
from agent.runtime.page_snapshot import PageSnapshotBroker
from agent.runtime.tools.browser import register_browser_tools
from agent.runtime.cdp_backend import CdpBrowserBackend, find_chrome
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.bar import register_bar_tools
from agent.runtime.memory import MemoryStore
from agent.runtime.skills import SkillStore
from agent.runtime.tools.skills import register_skill_tools
from agent.runtime.tools.session_recall import register_session_recall_tools
from agent.runtime.tools.activity import register_activity_tools
from agent.runtime.context_index import create_context_index_broker
from agent.runtime.tools.context_index import register_context_index_tools
from agent.runtime.tools.conclave import ConclaveSearch, register_conclave_tools
from agent.runtime.tools.delegate import register_delegate_tools
from agent.runtime.context_index.workspace import resolve_workspace
from agent.runtime.session_recall import SessionRecall as _SessionRecall
from agent.runtime.session_recall import TurnMessages, configured_session_recall_path
from agent.runtime.session_recall import hide_turn_message, hide_turn_messages, restore_turn_messages, turn_messages
from agent.runtime.memory_proposals import ConsolidationScheduler
from agent.runtime.wiki.history import DELIVERED
from agent.runtime.wiki.writer import WikiScheduler
from agent.runtime.skill_review_idle import SkillReviewScheduler
from agent.runtime.learning import LearningStore
from agent.runtime.goal_verifier import (
    GoalVerifier,
    build_goal_start_message,
    build_goal_resume_message,
    decide_goal_continuation,
    goal_mode_enabled,
    should_verify_goal_turn,
    verification_is_current,
    verdict_is_usable,
)
from agent.runtime.tools.goals import register_goal_tools
from agent.runtime.goal_checks import parse_gated_goal, receipt_lines, verify_with_checks, waiting_for_workspace
from agent.runtime.tools.plans import register_plan_tools
from agent.runtime.tools.user_questions import register_user_question_tools
from agent.runtime.memory_consolidation import MemoryConsolidator
from agent.runtime import auto_authorization
from agent.runtime.auto_review import (
    ReviewInput, ShadowReviewer, auto_no_card, resolve_review_route, sample_auto_allow, shadow_settings,
)
from agent.runtime.json_preferences import update_preferences
from agent.runtime.session_handoff import generate_handoff, save_handoff
from agent.runtime.session_store import SessionStore, SessionWriteConflict
from agent.runtime.conversation_branches import ConversationBranches, branch_scope
from agent.cli.response_versions import ResponseVersions
from agent.cli.images import build_image_message_content, build_user_message_content, message_display_text
from agent.cli.models import ModelProfile, context_limit_for_model, prompt_token_budget
from agent.cli.model_catalog import (
    ModelCatalog,
    CatalogEntry,
    configured_model_catalog,
    discover_model_catalog,
    parse_model_command_argument,
)
from agent.cli.model_preferences import model_settings_path, read_selected_model
from agent.runtime.tools.grants import AllowRules
from agent.runtime.usage import UsageLedger, UsagePreferences, install_usage_ledger, installed_usage_ledger, usage_context
from agent.cli.usage_commands import execute_usage_command, over_budget_message
from agent.cli.bar_preferences import load_bar_output_mode, save_bar_output_mode
from agent.cli.provider_connections import connection_routes_event
from agent.cli.model_catalog import provider_menu_items
from agent.cli.model_preferences import recent_models
from agent.cli.connections import (
    connect_provider,
    create_probe_and_switch,
    is_local_url,
    switch_to_profile,
    sync_context_budget,
)
from agent.cli.environment import enter_workspace, load_project_env
from agent.cli.persona_preferences import startup_persona
from agent.cli.voice_preferences import VoicePreferences, execute_voice_command
from agent.speech.player import PhonePlayer
from agent.speech.service import SpeechService
from agent.cli.search_preferences import (
    resolve_startup_search_provider,
)
from agent.cli.sandbox_preferences import execute_sandbox_command, runs_in_thread, startup_sandbox
from agent.cli.external_agent_preferences import agent_model, agent_refusal, execute_agents_command
from agent.cli.vision_tile_preferences import (
    execute_vision_tiles_command,
    load_vision_tiles_enabled,
)
from agent.cli.context_index_commands import execute_context_index_command
from agent.cli.context_index_preferences import load_context_index_preferences
from agent.cli.browser_commands import execute_browser_command
from agent.cli.computer_commands import ComputerStateEmitter, approval_choices, execute_computer_command
from agent.cli.memory_commands import RECENT_CHAT_NOTICE, execute_memory_command
from agent.cli.memory_consolidation_preferences import (
    consolidation_client, consolidation_model_status, load_memory_consolidation_mode,
    load_memory_consolidation_reasoning, recent_chat_notice_due, save_recent_chat_noticed,
)
from agent.cli.guidance_commands import execute_guidance_or_skill_command, guidance_command_busy
from agent.cli.learning_commands import execute_learning_command
from agent.cli.conversation_commands import register_conversation_tools
from agent.runtime.command_workflows import workflow_message, raw_command as normalize_direct_command
from agent.channels import ChannelManager, load_channels_config
from agent.channels.base import ChannelMessage
from agent.channels.manager import is_address_in_use
from agent.channels.job_push import weixin_job_push
from agent.channels.router import AgentChannelRouter, active_channel, active_channel_message, channel_turn_notices
from agent.channels import approvals as channel_approvals
from agent.channels.approvals import ChatApprovalOutcome, await_chat_approval
from agent.cli.channel_models import ChannelModels
from agent.cli.weixin_commands import WeixinCommands, is_weixin_command
from agent.channels.tools import register_channel_tools
from agent.runtime.prompts import selectable_prompt_profiles
from agent.cli.sessions import (
    ChannelSessionReadOnly,
    SessionNameError,
    bar_session_exists,
    bar_session_msg_count,
    bar_session_path,
    create_bar_session_name,
    create_minimal_session_name,
    delete_session,
    export_session_markdown,
    fresh_session_path,
    list_bar_sessions,
    list_minimal_sessions,
    list_sessions,
    minimal_session_path,
    minimal_session_exists,
    minimal_session_msg_count,
    rename_session,
    startup_session_path,
    session_exists,
    session_msg_count,
    session_path,
    writable_session_path,
    same_saved_session,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# ── Session recall auto-logging ──
_sr_auto: _SessionRecall | None = None
_sr_auto_sessions: dict[str, str] = {}  # context session stem → sr session id
_runtime_event_stream: RuntimeEventStream | None = None
_event_writer: OrderedEventWriter | None = None

def _get_context_limit(model: str) -> int:
    return context_limit_for_model(model)


def _positive_int(value) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _sync_current_context_budget(agent, catalog: ModelCatalog, current_model_key: str) -> bool:
    """Refresh the live prompt budget only from newly discovered metadata."""
    entry = catalog.resolve(current_model_key)
    if entry is None or entry.model_id != agent.llm.config.model:
        return False
    sync_context_budget(agent, entry.profile)
    return True


def _apply_reloaded_model_profile(agent, entry, api_key: str) -> None:
    """Atomically replace every model/profile field used by the live runtime."""
    profile = entry.profile
    agent.llm.switch_model(
        entry.model_id,
        entry.base_url,
        provider_name=profile.provider,
        api_key=api_key,
        capabilities=profile.capabilities,
        **profile.generation_settings(),
    )
    sync_context_budget(agent, profile)
    agent.invalidate_tool_schema_cache()


setup_logging("backend")
logger = logging.getLogger(__name__)

# Kept free in the first task for an outside agent, for what it is told about its copy (three paths and a branch).
AGENT_NOTE_ROOM = 2_000
_SESSION_CONFLICT_RELOAD_HINT = "用 /session <会话名> 重新载入当前会话，或切换到其他会话。"


def _stream_error_message(exc: Exception) -> str:
    """Return a bounded error without reflecting provider text or local paths."""
    from agent.cli.appshots import AppshotValidationError

    if isinstance(exc, SessionSaveError):
        return SessionSaveError.message
    if type(exc) is AppshotValidationError and len(exc.args) == 1 and type(exc.args[0]) is str:
        code = exc.args[0]
        reasons = {
            "context_budget_unavailable": "Image data or context-window metadata could not be validated. Check the attachment and model configuration.",
            "context_budget_exceeded": "The request exceeds the model input budget after accounting for history, tools, images and output reserve. Use /compress or select a larger model.",
            "appshot_vision_unavailable": "The selected model is text-only. Select a vision-capable model to use Appshots.",
        }
        if code in reasons:
            return f"Request blocked ({code}): {reasons[code]}"
    if is_system_message_order_error(exc):
        return (
            "Provider request rejected (400): "
            "System message must be at the beginning."
        )
    return format_provider_error(exc, component="backend-stream")


def _log_stream_provider_error(exc: Exception) -> None:
    """Log a backend provider failure without rendering its traceback value."""
    summary = summarize_provider_error(exc)
    logger.error(
        "backend stream error error_type=%s category=%s status=%s "
        "request_id=%s component=backend-stream",
        summary.error_type,
        summary.category,
        summary.status_code,
        summary.request_id,
    )


def _finish_pending_tool_calls(
    pending: dict[str, str],
    send,
    message: str,
    code: str,
) -> None:
    """Emit one terminal result for every frontend-visible unfinished call."""
    for call_id, name in list(pending.items()):
        send({
            "type": "tool_result",
            "name": name,
            "call_id": call_id,
            "output": "",
            "error": message,
            "code": code,
            "recoverable": False,
        })
        pending.pop(call_id, None)



def _session_recall_auto_logging_enabled(
    *,
    bar_active: bool,
    minimal_active: bool,
    local_active: bool,
) -> bool:
    """Return True when background recall logging is appropriate.

    Minimal is a zero-injection coding session and Bar/local modes are private
    isolated spaces, so none of them should write long-term recall records
    behind the scenes.
    """
    return not (bar_active or minimal_active or local_active)




def _memory_setting_action(command: str) -> str:
    """Keep installation-wide commands outside the conversation and working-memory refresh."""
    parts = command.split(maxsplit=2)
    if len(parts) < 2 or parts[0].lower() != "/memory":
        return ""
    if parts[1].lower() in {"consolidation", "wiki", "diagnostics", "recent"}:
        return parts[1].lower()
    # Quoted subcommands are also accepted by the shared memory parser.
    if not any(symbol in parts[1] for symbol in "'\"\\"):
        return ""
    try:
        args = shlex.split(command)
        if len(args) >= 2 and args[1].lower() == "diagnostics":
            return "diagnostics"
    except ValueError:
        pass
    return ""


def _is_memory_setting(command: str) -> bool:
    return bool(_memory_setting_action(command))


def _is_setting_command(command: str) -> bool:
    """Installation settings answered with a status in every mode, during a turn and while a restart drains."""
    return _is_memory_setting(command) or _is_review_settings_command(command) or is_weixin_command(command)


def _is_review_settings_command(command: str) -> bool:
    return command.lower().split(maxsplit=2)[:2] in (["/approval", "shadow"], ["/approval", "review"])


# Window commands that act through the agent itself, not only on the window's conversation: they end, clear,
# switch, compact or reload the conversation the agent holds, open or leave a mode around it, or apply guidance
# to it. While a chat's reply has borrowed the agent, that conversation is the chat's, so they wait for the reply.
# (Switching with /session <name> waits as well; see _session_command. So does the command of an installed
# local mode, which only that installation names.)
AGENT_COMMANDS = frozenset({"/reset", "/bar", "/minimal", "/sip", "/compress", "/reload",
                            "/guidance", "/skills"})


def _isolated_mode_blocks_command(
    command: str,
    *,
    bar_active: bool,
    minimal_active: bool,
    local_active: bool,
) -> bool:
    """Return True when an isolated mode must keep a work-context command blocked."""
    if not bar_active and not minimal_active and not local_active:
        return False
    command = command.strip()
    if (
        command in {"/cancel", "/reset", "/think", "/vision-tiles", "/budget", "/usage"}
        or command.startswith(("/think ", "/vision-tiles ", "/budget ", "/usage "))
    ):
        return False
    if command in {"/undo", "/retry"} or command.startswith("/undo "):
        # Universal conversation edits; the bar defers them for now.
        return bar_active
    # Approval tiers are meaningful in Minimal, where host tools can still require
    # approval. Bar and local modes expose no approval prompts of their own, so
    # keep it blocked there.
    if minimal_active and command.split(maxsplit=1)[:1] in (["/yolo"], ["/approval"]):
        return False
    return True

def _build_session_list_event(
    current_session_path: str,
    current_message_count: int,
    *,
    include_counts: bool,
) -> dict:
    """Build a cheap startup list or a fully counted session list."""
    current_name = Path(current_session_path).stem if current_session_path else ""
    items = []
    for name in list_sessions():
        items.append({
            "name": name,
            "messages": session_msg_count(name) if include_counts else 0,
            "current": bool(current_name and name == current_name),
        })
    if current_name and not any(item["name"] == current_name for item in items):
        items.insert(0, {
            "name": current_name,
            "messages": current_message_count,
            "current": True,
        })
    if include_counts:
        for item in items:
            try:
                folder, source = conversation_folder.listing_folder(SessionStore(session_path(item["name"])))
            except (OSError, ValueError):
                folder, source = "", ""
            item.update(workspace=folder or None, workspace_source=source)
    return {"type": "session_list", "sessions": items, "workspace": conversation_folder.current_folder()}


async def _handle_conclave(c: str, _send, agent) -> None:
    """Handle /conclave slash command with auto-saved config."""
    from agent.runtime.conclave.config import ConclaveConfig
    from agent.runtime.conclave.core import Conclave, unique_source_count
    parts = c.split(maxsplit=2)
    cmd = parts[1] if len(parts) > 1 else ""
    rest = parts[2] if len(parts) > 2 else ""
    config = ConclaveConfig.load()
    if cmd == "config":
        sub = rest.split(maxsplit=1)
        sc = sub[0] if sub else ""
        sa = sub[1] if len(sub) > 1 else ""
        if not sc:
            _send({"type":"tool_result","name":"conclave","output":config.format(),"error":"","code":""})
        elif sc == "chairperson" and sa:
            try:
                from agent.runtime.conclave.llm import resolve_chairperson_llm

                resolve_chairperson_llm(agent.llm, sa, fallback_to_active=False)
                config.update(chairperson_model=sa)
                _send({"type":"tool_result","name":"conclave","output":f"主席模型已设为: {sa}\n{config.format()}","error":"","code":""})
            except ValueError as exc:
                _send({"type":"tool_result","name":"conclave","output":"","error":f"主席模型不可用: {exc}","code":"invalid_arguments"})
        elif sc == "expert_list" and sa:
            cleaned = sa.strip().rstrip(",").strip()
            config.update(experts=cleaned)
            _send({"type":"tool_result","name":"conclave","output":f"✓ 专家列表: {cleaned}","error":"","code":""})
        elif sc == "sources" and sa:
            try:
                n = max(1, min(20, int(sa)))
                config.update(max_sources_per_expert=n)
                _send({"type":"tool_result","name":"conclave","output":f"每条来源数已设为: {n}\n{config.format()}","error":"","code":""})
            except ValueError:
                _send({"type":"tool_result","name":"conclave","output":"","error":"参数必须是数字","code":""})
        elif sc == "max_tokens" and sa:
            try:
                n = max(256, min(8192, int(sa)))
                config.update(max_tokens=n)
                _send({"type":"tool_result","name":"conclave","output":f"最大token已设为: {n}\n{config.format()}","error":"","code":""})
            except ValueError:
                _send({"type":"tool_result","name":"conclave","output":"","error":"参数必须是数字","code":""})
        elif sc == "discussion":
            en = sa.lower() in ("on","true","1","开")
            config.update(cross_discussion=en)
            _send({"type":"tool_result","name":"conclave","output":f"交叉讨论已{'开启' if en else '关闭'}\n{config.format()}","error":"","code":""})
        elif sc == "reset":
            config = ConclaveConfig()
            config.save()
            _send({"type":"tool_result","name":"conclave","output":f"配置已恢复默认\n{config.format()}","error":"","code":""})
        else:
            _send({"type":"tool_result","name":"conclave","output":"","error":f"未知子命令: {c}","code":""})
        return
    if cmd and cmd != "config":
        q = c[len("/conclave "):].strip()
        _send({"type":"tool_result","name":"conclave","output":f"🔍 Conclave 研究中: {q}\n主席: {config.chairperson_model}","error":"","code":""})
        try:
            from agent.runtime.conclave.llm import chairperson_chat

            cl = Conclave()
            provider = ConclaveSearch(agent.tools)
            r = await cl.run(
                q,
                search=provider.search,
                llm_chat=chairperson_chat(
                    agent.llm,
                    config.chairperson_model,
                    config.max_tokens,
                ),
                expert_llm_chat=chairperson_chat(
                    agent.llm,
                    config.chairperson_model,
                    config.expert_max_tokens,
                    request_role="expert",
                ),
                experts=config.experts,
                max_sources_per_expert=config.max_sources_per_expert,
                cross_discussion=config.cross_discussion,
                max_search_rounds=config.max_search_rounds,
                max_parallel_experts=config.max_parallel_experts,
            )
            total_sources = unique_source_count(r.findings)
            failure = provider.failure(total_sources, r.stats)
            if failure:
                _send({"type": "tool_result", "name": "conclave", "output": "", "error": failure.message,
                       "code": failure.code, "recovery_hint": failure.recovery_hint})
                return
            lo = [r.synthesis.rstrip(), "", "---"]
            lo.append(
                f"*{len(r.experts_selected)} 位专家 · {total_sources} 条来源 · "
                f"{r.duration_ms/1000:.1f}s*"
            )
            _send({"type":"tool_result","name":"conclave","output":"\n".join(lo),"error":"","code":""})
        except Exception as e:
            _send({"type":"tool_result","name":"conclave","output":"","error":f"Conclave 失败: {e}","code":""})
        return
    usage = [
        "## Conclave — 多专家研究面板", "",
        "用法:",
        "  /conclave <问题>              快速研究一个问题",
        "  /conclave config              查看当前配置",
        "  /conclave config chairperson <模型>  设置主席模型",
        "  /conclave config expert_list <列表>  自定义专家名单（逗号分隔）",
        "  /conclave config sources <数字>     每条专家最多来源数",
        "  /conclave config max_tokens <数字>  主席最大token",
        "  /conclave config discussion on/off  交叉讨论开关",
        "  /conclave config reset              恢复默认配置", "",
        "模型格式: provider/model，例如 openai-compatible/gemma4",
        "专家格式: 逗号分隔名称，例如 学术专家,GitHub专家,知乎专家", "",
        config.format(),
    ]
    _send({"type":"tool_result","name":"conclave","output":"\n".join(usage),"error":"","code":""})


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default



def _run_memory_consolidation(memory_store: MemoryStore) -> dict[str, int]:
    """Run deterministic maintenance without letting bookkeeping break chat."""
    try:
        return MemoryConsolidator(memory_store.record_store).run_all()
    except Exception as exc:
        print(f"[backend] memory consolidation failed: {exc}", file=sys.stderr, flush=True)
        return {"expired": 0, "merged_observations": 0, "extracted_observations": 0}


def _save_handoff(agent: ReActAgent, task_store: TaskStore | None, *, notes: str = "",
                  window: AgentChannelRouter.WindowView | None = None) -> Path | None:
    """Persist a redacted handoff for the active work session: ``window``'s conversation when given (the
    window's own while a chat's reply has borrowed the agent), else the agent's."""
    if getattr(agent, "local_mode", False):
        return None
    context, llm = window or (agent.context, agent.llm)
    try:
        session_id = context.session_scope
        text = generate_handoff(
            session_id=session_id,
            task_store=task_store,
            messages=[
                item if isinstance(item, dict) else {"role": item.role, "content": item.get_text()}
                for item in context.messages
            ],
            model=llm.config.model,
            persona_id=context.persona_id or "",
            extra_notes=notes,
        )
        return save_handoff(text, session_id=session_id)
    except Exception as exc:
        print(f"[backend] session handoff failed: {exc}", file=sys.stderr, flush=True)
        return None


async def main():
    global _event_writer
    # Imported callers still establish IPC here; the script already sent it
    # before heavy imports. Keep those imports in the startup time accounting.
    startup_started = _script_startup_started
    if startup_started is None:
        _handshake()
        startup_started = time.perf_counter()
    # Only the launching desktop can opt in. Project configuration cannot grant this capability.
    movable = os.environ.pop("ASTRA_CONVERSATION_MOVABLE", "") == "1" and os.getenv("ASTRA_UI_SURFACE") == "gui"
    move_guard = os.environ.pop("ASTRA_CONVERSATION_MOVE_GUARD", "")
    load_project_env(PROJECT_ROOT)
    # The terminal interface starts this backend in the installation, not in the workspace.
    enter_workspace()
    profile = RuntimeProfiler.from_env(PROJECT_ROOT)
    with ExitStack() as lifetime:
        if profile is not None:
            lifetime.enter_context(profile.activate())
        try:
            return await _main(startup_started, lifetime, movable=movable, move_guard=move_guard)
        finally:
            try:
                if _event_writer is not None:
                    await _event_writer.close()
            finally:
                _event_writer = None
                if profile is not None:
                    await profile.close()


async def _main(startup_started: float, lifetime: ExitStack, *, movable=False, move_guard=""):
    global _runtime_event_stream, _event_writer
    try:
        initial_session_path = startup_session_path()
    except ChannelSessionReadOnly as exc:
        _write_event({"type": "error", "code": exc.code, "message": str(exc)})
        return 1
    restart = ControlledRestart(supported=os.getenv("ASTRA_TUI_RESTART") == "1")
    wakeups = SessionWakeups()
    from agent.ui.submissions import Submissions
    gui_submissions = Submissions()
    wakeup_context: contextvars.ContextVar[dict | None] = contextvars.ContextVar("session_wakeup", default=None)
    latest_user_request = ""
    latest_submission = ""
    exit_code = 0
    terminal_output_failed = False
    from agent.runtime.native_startup import prepare_native_dependencies

    prepare_native_dependencies()
    startup_profiler = StartupProfiler.from_env(PROJECT_ROOT, started=startup_started)
    startup_profiler.mark("environment")

    configure_tracing()

    try:
        _runtime_event_stream = RuntimeEventStream()
    except Exception as exc:
        _runtime_event_stream = None
        print(f"[backend] event replay persistence disabled: {exc}", file=sys.stderr, flush=True)

    _event_writer = OrderedEventWriter(_runtime_event_stream, _write_event)

    from agent.ui.session_ownership import SessionLease, claim_session
    move_from = os.environ.pop("ASTRA_CONVERSATION_MOVE_FROM", "")
    folder_decision = conversation_folder.decide(
        initial_session_path, conversation_folder.current_folder(),
        move_from=move_from,
        system=os.environ.get("ASTRA_PERSONAL_THREAD") == "1")
    if folder_decision.status == "refuse":
        _send({"type": "error", "code": folder_decision.code, "session": initial_session_path.stem,
               "workspace": folder_decision.folder, "message": folder_decision.notice})
        return 1
    try:
        startup_session_lease = claim_session(initial_session_path)
    except OSError as exc:
        _send({"type": "error", "message": str(exc), "code": "session_unavailable"})
        return 1
    transfer = None
    if move_guard:
        try:
            transfer = json.loads(move_guard)
            if not isinstance(transfer, dict):
                raise ValueError("Invalid conversation transfer")
            recovery = transfer.get("recover") is True
            if (not movable or os.environ.get("ASTRA_PERSONAL_THREAD") == "1" or not folder_decision.folder
                    or recovery and (move_from or folder_decision.rebind or folder_decision.folder != transfer["workspace"])
                    or not recovery and (not folder_decision.rebind
                                         or not conversation_folder.same_folder(move_from, folder_decision.folder)
                                         or not conversation_folder.same_folder(move_from, transfer["from_workspace"]))):
                raise ValueError("Expected a saved work conversation in the selected source folder")
            conversation_move.verify_start(transfer, initial_session_path)
        except (KeyError, TypeError, OSError, ValueError) as exc:
            _send({"type": "error", "code": "move_expired", "message": f"无法核对原会话或目标目录，请重新选择。{exc}"})
            return 1
    startup_session_id = initial_session_path.stem
    task_store: TaskStore | None = None
    try:
        task_store = TaskStore()
        lifetime.enter_context(task_store.keep_open())
        await durable_io(task_store.recover_interrupted, session_id=SessionStore(initial_session_path).session_scope,
                         session_path=initial_session_path)
    except Exception as exc:
        print(f"[backend] task persistence disabled: {exc}", file=sys.stderr, flush=True)

    approval_inbox: ApprovalInbox | None = None
    orphaned_approvals = []
    try:
        approval_inbox = ApprovalInbox()
        orphaned_approvals = await durable_io(approval_inbox.recover_orphaned, session_id=startup_session_id)
    except Exception as exc:
        stage = "recovery failed" if approval_inbox is not None else "persistence disabled"
        print(f"[backend] approval inbox {stage}: {exc}", file=sys.stderr, flush=True)
    startup_profiler.mark("durable_state")

    # Startup uses configured metadata and the persisted selection without
    # touching provider /models endpoints. Opening the model menu performs the
    # live discovery, so a sleeping LAN provider cannot hold up the first frame.
    catalog = configured_model_catalog()
    # A conversation opened for a task may have been given a model of its own; the user's choice stays as it is.
    task_entry = catalog.resolve_persisted(os.getenv("ASTRA_SESSION_MODEL"))
    startup_entry = (
        task_entry
        or catalog.resolve_persisted(read_selected_model())
        or catalog.resolve(os.getenv("LLM_MODEL", ""))
        or (catalog.entries[0] if catalog.entries else None)
    )
    if startup_entry is None:
        startup_entry = CatalogEntry("unconfigured::none", "none", "unconfigured", "No provider connected",
                                     "https://unconfigured.invalid/v1",
                                     ModelProfile("https://unconfigured.invalid/v1", 32768,
                                                  api_key_env="ASTRA_UNCONFIGURED_KEY"))
    if not catalog.resolve(startup_entry.key):
        catalog = ModelCatalog((startup_entry, *catalog.entries), catalog.errors)
    current_model_key = startup_entry.key
    startup_model = startup_entry.model_id
    startup_base_url = startup_entry.base_url
    startup_profile = startup_entry.profile
    api_key = startup_profile.api_key()
    if not api_key and (is_local_url(startup_base_url) or not startup_profile.api_key_env):
        api_key = "local"
    # The desktop shows this state above the message box, with a button; there it is no failed request.
    if not api_key and os.getenv("ASTRA_UI_SURFACE") != "gui":
        _send({"type": "error", "message": "No provider connected. Use /connect to choose a provider and model."})

    llm_config = LLMConfig(
        connection_required=not bool(api_key),
        provider=startup_profile.provider,
        model=startup_model,
        api_key=api_key,
        base_url=startup_base_url,
        capabilities=startup_profile.capabilities,
        min_request_interval=_float_env("LLM_MIN_REQUEST_INTERVAL", 0.0),
        max_concurrent_requests=max(1, _int_env("LLM_MAX_CONCURRENT_REQUESTS", 1)),
        **startup_profile.generation_settings(),
    )
    llm_config = apply_reasoning_effort(llm_config)
    startup_profiler.mark("model_config")

    bus = MessageBus()
    sandbox_timeout = int(os.getenv("SANDBOX_TIMEOUT", "30"))
    sandbox_workdir = os.getenv("SANDBOX_WORKDIR", os.getcwd())
    sandbox = await startup_sandbox(
        timeout=sandbox_timeout, workdir=sandbox_workdir,
        # The desktop can display pending verification until first use.
        verify_native=os.getenv("ASTRA_UI_SURFACE") != "gui",
        warn=lambda message: print(f"[backend] {message}", file=sys.stderr, flush=True),
    )
    startup_profiler.mark("sandbox")
    tools = ToolRegistry()
    try:
        stored_settings = json.loads(model_settings_path().read_text(encoding="utf-8"))
        if isinstance(stored_settings, dict) and stored_settings.get("approval_tier") == "auto":
            tools.approval_tier = "auto"
    except (OSError, ValueError):
        pass
    def _question_identity() -> dict[str, str]:
        from agent.runtime.session_identity import session_key
        context = _window().context
        path = Path(context.session_path).resolve()
        return {"session_id": path.stem, "session_scope": session_key(path) + (":" + context.branch_id if context.branch_id != "main" else ""),
                "task_id": str(agent_holder.get("question_task_id", ""))}

    question_broker = UserQuestionBroker(
        _send,
        available=lambda: not active_channel.get(),
        identity=_question_identity,
        journal_dir=sessions_dir(PROJECT_ROOT) / ".questions",
    )
    question_followups: set[str] = set()
    register_user_question_tools(tools, question_broker.ask)
    channel_manager_holder: dict[str, ChannelManager] = {}
    # The channel router, once there is one (see _window).
    channel_router_holder: dict[str, AgentChannelRouter] = {}

    def _window() -> AgentChannelRouter.WindowView:
        """The window's own conversation and model client. A chat's turn borrows agent.context and agent.llm;
        window commands, what the window is shown and a window turn that waits for the agent use the window's
        own meanwhile."""
        router = channel_router_holder.get("router")
        return router.window_view() if router is not None else AgentChannelRouter.WindowView(agent.context, agent.llm)

    def _send_approval_tier(error: str | None = None) -> None:
        """Report the window's tier while a channel may be using the work agent's tier."""
        router = channel_router_holder.get("router")
        tier = router.window_setting("approval_tier") if router is not None else tools.approval_tier
        _send({"type": "yolo_status", "yolo": tier == "yolo", "tier": tier,
               **({"error": error} if error is not None else {})})

    def _chat_reply_note(command: str) -> str:
        """Why a window command that needs the agent itself, not only the window's conversation, cannot run now:
        a chat's reply is using the agent, and the command would reach that chat's conversation. "" when it can."""
        router = channel_router_holder.get("router")
        channel = router.borrower if router is not None else ""
        if not channel:
            return ""
        chat = {"weixin": "WeChat", "qq": "QQ"}.get(channel, channel)
        return f"Astra is answering a {chat} message right now. Run {command} again once that reply has been sent."
    register_channel_tools(
        tools,
        lambda: channel_manager_holder.get("manager"),
        # A voice note in WeChat speaks with the same voice as spoken replies (set up below).
        speaker=lambda text: voice.synthesize(text),
    )
    memory_store = MemoryStore()
    skill_store = SkillStore()
    startup_profiler.mark("memory_and_skills")
    agent_holder = {}
    # The Work-session turn whose background runs and subagents report back by waking the
    # agent (agent/runtime/background_completion.py); set when such a turn starts.
    work_turn = {"task_id": "", "session": ""}
    completion_holder: dict[str, BackgroundCompletions] = {}

    def _process_event(event: dict) -> None:
        completions = completion_holder.get("completions")
        if (completions is not None and event.get("event") == "process_started"
                and work_turn["task_id"] and event.get("task_id") == work_turn["task_id"]):
            completions.watch(str(event["process_id"]), work_turn["session"], work_turn["task_id"])
        _send({"type": "process_status", **event})

    process_manager = register_workspace_tools(
        tools,
        sandbox,
        workdir=os.getcwd(),
        task_store=task_store,
        on_process_event=_process_event,
    )
    completions = BackgroundCompletions(process_manager)
    completion_holder["completions"] = completions
    process_manager.background_note = lambda process: (
        "you are told when it ends, at your next step or in a new turn after you have answered, "
        "so do not poll or sleep waiting for it; process_read shows its output meanwhile."
        if completions.watching(process.process_id) else ""
    )
    register_plan_tools(
        tools, memory_store,
        session_id=lambda: agent_holder["agent"].context.session_scope if agent_holder else "default",
    )
    register_memory_tools(
        tools,
        memory_store,
        session_id=lambda: agent_holder["agent"].context.session_scope if agent_holder else "default",
        messages=lambda: agent_holder["agent"].context.messages if agent_holder else [],
        external=lambda: agent_holder["agent"].external_memory_provider if agent_holder else None,
    )
    # Saved, revised or forgotten memories are shown to the user as they happen.
    memory_store.on_change = lambda change: _send({"type": "memory_notice", **change})
    # While idle, a side model proposes memory changes; the user accepts each one.
    wiki = await durable_io(
        WikiScheduler, memory_store.path, configured_session_recall_path(), sessions_dir(), notify=_send,
    )
    wiki_commands: set[asyncio.Task] = set()
    wiki_command_lock = asyncio.Lock()
    consolidation = ConsolidationScheduler(
        memory_store, configured_session_recall_path(), consolidation_client,
        mode=load_memory_consolidation_mode(), notify=_send, load_mode=load_memory_consolidation_mode,
        load_model_status=consolidation_model_status, load_reasoning=load_memory_consolidation_reasoning,
    )
    register_goal_tools(
        tools,
        task_store,
        session_id=lambda: agent_holder["agent"].context.session_scope if agent_holder else "default",
        workspace=lambda: agent_holder["agent"]._source_tracking_workdir(),
        on_goal_event=lambda goal: _send({"type": "goal_status", "goal": goal}),
    )
    register_skill_tools(
        tools, skill_store,
        workspace=lambda: agent_holder["agent"]._source_tracking_workdir() if agent_holder else Path.cwd(),
        learning_getter=lambda: agent_holder["agent"]._learning_store,
        context_getter=lambda: agent_holder["agent"].context if agent_holder else None,
        session_id=lambda: agent_holder["agent"].context.session_scope if agent_holder else "default",
    )
    from agent.runtime.tools.workspace_dependencies import register_workspace_dependency_tools
    register_workspace_dependency_tools(tools)
    register_session_recall_tools(tools)
    register_activity_tools(tools)
    context_index_broker = create_context_index_broker(
        load_context_index_preferences(), os.getcwd()
    )
    context_index_broker.start_background(memory_store.path)
    register_context_index_tools(tools, context_index_broker)
    register_conclave_tools(
        tools,
        llm_getter=lambda: (
            agent_holder["agent"].llm
            if "agent" in agent_holder
            else None
        ),
    )
    delegate_statuses: dict[str, dict] = {}
    # A switched-away conversation can still receive a report or a worker journal
    # write. Keep its existing writer lease until the parent is opened again.
    background_sessions: dict[str, tuple[str, SessionLease]] = {}

    def _delegate_store(scope: str) -> SessionStore:
        held = agent_holder.get("agent")
        ctx = held.context if held else None
        if re.fullmatch(r"branch_[0-9a-f]{16}_[0-9a-f]{32}", scope):
            branch = scope.rsplit("_", 1)[-1]
            if scope in background_sessions:
                return SessionStore(background_sessions[scope][0], branch_id=branch)
            if ctx is None or branch_scope(ctx.session_path, branch) != scope:
                raise ValueError("Delegate belongs to a different conversation branch")
            return SessionStore(ctx.session_path, branch_id=branch)
        return SessionStore(session_path(scope), branch_id="main")

    def _delegate_conversation_store(scope: str, key: str) -> SessionStore:
        parent = _delegate_store(scope)
        return SessionStore.for_subagent(parent.logical_path, key, branch_id=parent.branch_id)

    def _send_delegate_status(event: dict) -> None:
        # Live state wins over a read-only historical "interrupted" projection
        # when /session, /compress or /undo reloads the current transcript.
        delegate_statuses[event["process_id"]] = dict(event)
        if len(delegate_statuses) > 200:
            for key, value in list(delegate_statuses.items()):
                if value.get("status") not in {"queued", "running", "idle"}:
                    delegate_statuses.pop(key)
                    if len(delegate_statuses) <= 200:
                        break
        _send(event)

    delegate_mailbox = register_delegate_tools(
        tools,
        llm_getter=lambda: (
            agent_holder["agent"].llm
            if "agent" in agent_holder
            else None
        ),
        context_getter=lambda: (
            list(agent_holder["agent"].context.messages)
            if "agent" in agent_holder
            else []
        ),
        session_id_getter=lambda: (
            agent_holder["agent"].context.session_scope
            if "agent" in agent_holder
            and agent_holder["agent"].context.session_path
            else "default"
        ),
        on_process_event=lambda event: _send({
            "type": "agent_team" if event.get("kind") == "agent_team" else "process_status",
            **event,
        }),
        on_delegate_event=_send_delegate_status,
        on_session_event=lambda session_id, event: _delegate_store(session_id).append_subagent_event(event),
        conv_store_for=_delegate_conversation_store,
        task_store=task_store,
        sandbox=sandbox,
    )
    search_provider_state = register_web_tools(
        tools, sandbox, default_provider=resolve_startup_search_provider()
    )
    # Pages are drawn by the desktop alone, so only its backend offers to look at one.
    page_snapshots = PageSnapshotBroker(_send)
    # The desktop's background host holding the personal thread (specs/personal-thread.md): it may ask the
    # desktop to open conversations in projects and hand them tasks.
    personal_thread = os.environ.get("ASTRA_PERSONAL_THREAD", "") == "1"
    conversations = ConversationOpener(_send) if personal_thread else None
    if personal_thread:
        # Handing work to projects and keeping jobs are what this thread is for (specs/tool-disclosure.md §4.7).
        tools.add_core_tools({"jobs", "peer_list", "peer_send", "peer_task_update", "work_items"})
    # The desktop's answers to what this backend asked it for, by answer type.
    desktop_answers = {"page_snapshot_response": page_snapshots.resolve,
                       **({"open_conversation_response": conversations.resolve} if conversations else {})}
    register_image_tools(
        tools,
        workdir=os.getcwd(),
        select_tiles=lambda tile_set_id, tile_ids: select_vision_tiles_from_holder(
            agent_holder,
            tile_set_id,
            tile_ids,
        ),
        render_page=page_snapshots.request if os.getenv("ASTRA_UI_SURFACE") == "gui" else None,
    )
    if os.getenv("ASTRA_UI_SURFACE") == "gui":
        # Canvases are drawn by the desktop alone, like pages (specs/canvas.md).
        from agent.runtime.tools.canvas import register_canvas_tool

        register_canvas_tool(tools, workdir=os.getcwd(), render=page_snapshots.request)
    computer_runtime: Any = None
    if sys.platform == "darwin":
        from agent.runtime.tools.computer import register_local_computer_runtime

        computer_runtime = register_local_computer_runtime(
            tools,
            model_capabilities=lambda: (
                agent_holder["agent"].llm.config.capabilities
                if "agent" in agent_holder
                else llm_config.capabilities
            ),
        )
    chrome_path = find_chrome()
    if chrome_path:
        browser_manager = register_browser_tools(tools, backend=CdpBrowserBackend(chrome_path), enable_extension=True)
    else:
        browser_manager = register_browser_tools(
            tools,
            extract_fn=create_browser_extract_fn(),
            status_fn=create_browser_status_fn(),
            enable_extension=True,
        )
    browser_backend = browser_manager.backend
    browser_lifecycle = browser_manager.lifecycle
    browser_startup = getattr(browser_backend, 'startup', None)
    if callable(browser_startup):
        startup_result = browser_startup()
        if not inspect.isawaitable(startup_result):
            raise TypeError("Browser startup must return an awaitable")
        await startup_result
    startup_profiler.mark("local_tool_registration")
    # Optional MCP services initialize in the background so a slow, offline,
    # or logged-out server never delays the core agent becoming ready.
    mcp_manager = await initialize_mcp_tools(tools, background=True)
    startup_profiler.mark("mcp_background_schedule")

    pending_tool_approvals: dict[str, tuple[asyncio.Future[str], ChatApprovalOutcome]] = {}
    pending_yolo_approvals: set[str] = set()
    pending_foreground_approvals: set[str] = set()
    pending_human_choices: dict[str, tuple[str, ...]] = {}

    approval_resolutions: dict[str, asyncio.Task] = {}

    creating_approvals: set[str] = set()
    approval_audits: set[asyncio.Task] = set()
    approval_deadlines: dict[str, float] = {}
    approval_offers: dict[str, tuple[str, ...]] = {}
    trial_switches: dict[str, asyncio.Future[ApprovalTier]] = {}

    def reject_late_approval(request_id: str, choice: str, source: str, delivery_id: str = "") -> None:
        received_at = time.time()
        winner = approval_resolutions.get(request_id)

        async def reject() -> None:
            code = "approval_storage_error"
            try:
                if winner is not None:
                    await asyncio.shield(winner)
                if approval_inbox is not None:
                    record = await durable_io(approval_inbox.get, request_id)
                    if record is not None and record.state in TERMINAL_APPROVAL_STATES:
                        code = "approval_already_closed"
                        try:
                            await durable_io(approval_inbox.audit_late_response, request_id, choice, source,
                                             received_at, delivery_id)
                        except Exception:
                            logger.exception("late approval audit unavailable request_id=%s", request_id)
                    elif record is not None and record.owner_instance_id and record.owner_instance_id != approval_inbox.owner_id:
                        code = "approval_pending_elsewhere"
            except Exception:
                logger.exception("could not read late approval request_id=%s", request_id)
            _send({"type": "approval_response_rejected", "request_id": request_id,
                   "code": code, "reason": str(ApprovalError(code))})

        task = asyncio.create_task(reject(), name="approval-late-response")
        approval_audits.add(task)
        task.add_done_callback(approval_audits.discard)

    def resolve_tool_approval(request_id: str, decision: str, *, human: bool = True, expired: bool = False,
                              source: str = "", delivery_id: str = "",
                              on_commit: Callable[[], ApprovalError | None] | None = None) -> bool:
        pending = pending_tool_approvals.get(request_id)
        if not source:
            ui_source = "gui" if os.getenv("ASTRA_UI_SURFACE") == "gui" else "tui"
            source = ui_source if human else "policy"
        if pending is None or pending[0].done() or request_id in approval_resolutions:
            if human:
                reject_late_approval(request_id, decision, source, delivery_id)
            return False
        future, outcome = pending
        deadline = approval_deadlines.get(request_id)
        if expired and (human or deadline is None):
            return False
        if not expired and deadline is not None and asyncio.get_running_loop().time() >= deadline:
            resolve_tool_approval(request_id, "", human=False, expired=True, source="timer")
            if human:
                reject_late_approval(request_id, decision, source, delivery_id)
            return False
        normalized = decision if decision in APPROVAL_DECISIONS else "deny"
        if not expired and request_id in pending_human_choices:
            if not human:
                return False
            if normalized not in pending_human_choices[request_id]:
                normalized = "deny"
        else:
            offered = approval_offers.get(request_id, ())
            if normalized not in offered:
                reduce_to_once = normalized in {"task", "session", "always"} and "once" in offered
                normalized = "once" if reduce_to_once else "deny"
        # Capture the input witness now. Only a committed outcome may release it.
        receipt = None
        if not expired:
            receipt = approval_time.TimedApprovalDecision(
                normalized, foreground=human and request_id in pending_foreground_approvals, source=source,
            )
        received_at = time.time()

        async def resolve() -> None:
            try:
                if future.done():
                    return
                if approval_inbox is None:
                    raise ApprovalError("approval_storage_error")
                resolved = await durable_io(approval_inbox.resolve, request_id, normalized, source=source, timeout=expired)
                if resolved is None:
                    previous = await durable_io(approval_inbox.get, request_id)
                    closed = previous is not None and previous.state in TERMINAL_APPROVAL_STATES
                    if previous is not None and closed:
                        outcome.state = previous.state
                    if human and closed:
                        try:
                            await durable_io(approval_inbox.audit_late_response, request_id, decision, source,
                                             received_at, delivery_id)
                        except Exception:
                            logger.exception("late approval audit unavailable request_id=%s", request_id)
                    raise ApprovalError("approval_already_closed" if closed else "approval_storage_error")
                outcome.state = resolved.state
                # Advance denial state in the order decisions commit, including a late-completing write.
                failure = on_commit() if receipt is not None and on_commit is not None else None
                if future.done():
                    return
                if receipt is None:
                    future.set_exception(ApprovalError("approval_timeout"))
                elif failure is not None:
                    future.set_exception(failure)
                else:
                    future.set_result(receipt)
                _send({"type": "approval_resolved", "request_id": request_id, "state": resolved.state,
                       "decision": resolved.decision})
            except Exception as exc:
                if not isinstance(exc, ApprovalError):
                    logger.exception("approval commit failed request_id=%s", request_id)
                    if approval_inbox is not None and not outcome.state:
                        # Another decision may have committed while this write failed.
                        # Its state informs late replies; this failed call still cannot dispatch.
                        try:
                            actual = await durable_io(approval_inbox.get, request_id)
                            if actual is not None and actual.state in TERMINAL_APPROVAL_STATES:
                                outcome.state = actual.state
                        except Exception:
                            logger.exception("could not read approval after failed commit request_id=%s", request_id)
                    exc = ApprovalError("approval_storage_error")
                if outcome.worker_card and future.cancelled():
                    # The cancelled waiter reports the durable outcome, including storage failure.
                    return
                if not future.done():
                    future.set_exception(exc)
                _send({"type": "approval_response_rejected", "request_id": request_id,
                       "code": exc.code, "reason": str(exc)})
            finally:
                outcome.human_reply_pending = False
                approval_resolutions.pop(request_id, None)

        outcome.resolving = True
        outcome.human_reply_pending = human
        approval_resolutions[request_id] = asyncio.create_task(resolve(), name="approval-resolution")
        return True

    # Remember the tier YOLO replaced separately for Work and Minimal.
    tiers_before_yolo: dict[str, ApprovalTier] = {}

    async def _set_approval_tier(tier: ApprovalTier, *, check=None) -> str:
        if tools.approval_tier != tier:
            if tier == "yolo":
                tiers_before_yolo["minimal" if minimal_mode.active else "work"] = tools.approval_tier
            tools.approval_tier = tier
            for switch in trial_switches.values():
                if not switch.done():
                    switch.set_result(tier)
            if tier == "yolo":
                for request_id in tuple(pending_yolo_approvals):
                    resolve_tool_approval(request_id, "once", human=False)
        if tier != "yolo" and not (minimal_mode.active or local_mode.active or bar_mode.active):
            try:
                await durable_io(update_preferences, model_settings_path(),
                                 lambda settings: settings.update(approval_tier=tier), keep_unreadable=True, check=check)
            except OSError:
                return "Approval tier changed for this backend, but could not be saved for restart."
        return ""

    shadow_reviewer = (
        ShadowReviewer(approval_inbox, model_settings_path(), resolve_review_route) if approval_inbox else None
    )
    if shadow_reviewer is not None:
        tools.safety_config_paths.update((shadow_reviewer.settings_path, shadow_reviewer.inbox.path))
    # Keep ingress provenance in memory. Restored model history also contains synthetic user-role turns.
    latest_human_messages: dict[tuple[str, str], deque[str]] = {}
    auto_denials = auto_authorization.AutoDenials()
    interactive_turn = contextvars.ContextVar("interactive_turn", default=False)

    personal_messages = PersonalMessages(state_dir())

    def _window_turn_place(context: AgentContext, *, original_input: bool) -> str:
        return personal_turn_place(
            original_input, Path(context.session_path).stem, channel_host=channel_host,
            personal_thread=personal_thread, in_channel=bool(active_channel.get()),
            isolated=bar_mode.active or minimal_mode.active or local_mode.active,
        )

    def remember_human_message(context: AgentContext, text: str, *, original_input: bool = False) -> None:
        if context.session_path:
            scope = (context.session_path, context.branch_id)
            latest_human_messages.setdefault(scope, deque(maxlen=3)).append(text)
            tools.clear_private_reads(scope)
            auto_denials.human_message(scope)
            place = _window_turn_place(context, original_input=original_input)
            if place:
                personal_messages.accept(place, text)

    def remember_weixin_message(context: AgentContext, message: ChannelMessage) -> str:
        manager = channel_manager_holder.get("manager")
        adapter = manager.weixin() if manager is not None else None
        place = weixin_turn_place(message, adapter.owner() or "") if adapter is not None else ""
        auto_authorization.review_turn.set(auto_authorization.ReviewTurn(
            "person" if place else "other", scope=(context.session_path, context.branch_id)))
        if place:
            remember_human_message(context, message.text)
            personal_messages.accept("weixin", message.text)
        return place

    def review_request_open(request_id: str) -> bool:
        current = pending_tool_approvals.get(request_id)
        cutoff = approval_deadlines.get(request_id)
        return (
            current is not None
            and not current[0].done()
            and request_id not in approval_resolutions
            and (cutoff is None or asyncio.get_running_loop().time() < cutoff)
        )

    def capture_approval_snapshot(request: dict, tool: ToolDef, args: dict) -> auto_authorization.ScopedReview | None:
        generation = tools.approval_generation if tools.approval_tier == "auto" else None
        if shadow_reviewer is None or (generation is None and not shadow_settings(shadow_reviewer.settings_path)[0]):
            return None
        if request.get("kind") == "tool_policy" and tool.name == "browser_click" and tool.permission_check is not None:
            # Locked mode can ask before the per-origin prompt. Give both
            # reviews the same observed click and consequential action facts.
            click = tool.permission_check(args)
            if isinstance(click, dict):
                request = {**request, **click}
        context = agent_holder["agent"].context if agent_holder and agent_holder.get("agent") else None
        candidate = ToolRegistry.persistence_safe_args(tool, args) if tool.argument_persistence != "durable" else None
        env_file = os.environ.get("ASTRA_ENV_FILE")
        safety_paths = (shadow_reviewer.settings_path, shadow_reviewer.inbox.path, *tools.safety_config_paths)
        if env_file:
            safety_paths += (Path(env_file).expanduser(),)
        from agent.runtime.review_sources import WorkerHistory, current_context
        executing = current_context()
        visible_scope = (context.session_path, context.branch_id) if context and context.session_path else None
        scope = request.get("_review_scope") or (visible_scope if executing is None or executing is context else None)
        messages = tuple(latest_human_messages.get(scope, ())) if scope is not None else ()
        execution_context = executing or (context if scope == visible_scope else None)
        turn = auto_authorization.review_turn.get()
        if turn is not None and turn.scope != scope:
            turn = None  # another conversation's call: a chat's reply, or a branch this turn did not start on
        evidence = shadow_reviewer.prepare(request, execution_context, arguments=args, candidate_arguments=candidate,
                                           state_dir=state_dir(), latest_user_message=messages[-1] if messages else "",
                                           earlier_user_messages=messages[:-1],
                                           auto_generation=generation, approval_epoch=tools.approval_generation,
                                           safety_paths=safety_paths, turn=turn)
        command = str(args.get("command") or "") if tool.name in {"execute_shell", "bash"} else ""
        return (auto_authorization.ScopedReview(scope, evidence, turn, isinstance(executing, WorkerHistory), command,
                                                tool.public_web_read)
                if evidence is not None else None)

    async def handed_advice(captured: object) -> str:
        """For a denied call in work another session gave: how its result reaches the person, if that is so."""
        if not isinstance(captured, auto_authorization.ScopedReview):
            return ""
        turn = captured.turn
        if turn is None or turn.origin != "peer_task":
            return ""
        open_task = False
        if not captured.worker and peer_link is not None and tools.get("peer_task_update") is not None:
            try:
                open_task = await routine_io(peer_link.can_report, turn.task_id)
            except Exception:
                logger.warning("could not read the state of the task this turn works on")
        return auto_authorization.handed_advice(turn, worker=captured.worker, open_task=open_task)

    async def apply_trial(persisted: ApprovalRecord, request: dict, future: asyncio.Future[str],
                          evidence: ReviewInput, generation: int, scope: auto_authorization.Scope | None,
                          *, no_card: bool, read_fallback: bool, captured: object = None) -> str | None:
        """Resolve an automatic decision or return the reason for a human approval card."""
        reviewer = shadow_reviewer
        if reviewer is None:
            return ""

        def permitted() -> bool:
            return tools.approval_tier == "auto" and tools.approval_generation == generation

        request_id = persisted.request_id

        def review_permitted() -> bool:
            return permitted() and review_request_open(request_id)

        review: asyncio.Task[dict[str, Any]] | None = None
        disposition: dict[str, Any] = {}
        switch: asyncio.Future[ApprovalTier] | None = None
        action = auto_authorization.Decision("review")
        prediction: dict[str, Any] = {}
        handed = ""
        git_tools: tuple[str, ...] = ()

        def committed_denial() -> ApprovalError:
            count = auto_denials.reject(scope, evidence.call_fingerprint)
            disposition.update(applied="auto_denied", card_reason=action.reason, sampled=False)
            if isinstance(captured, auto_authorization.ScopedReview):
                turn = captured.turn
                if turn and turn.origin == "peer_task" and not turn.denial:
                    turn.denial = auto_authorization.denial_details(action.reason, prediction, evidence.local_reasons)[0]
            if action.reason == "risk_tag" and request.get("tool_name") in WEB_READS:
                disposition["web_rule"] = auto_authorization.web_rule(
                    evidence, prediction, built_in=getattr(captured, "public_web_read", False))
            return ApprovalError("auto_review_denied", auto_authorization.denial_text(
                action.reason, prediction, count, evidence.local_reasons, handed=handed, git_tools=git_tools))

        try:
            if permitted():
                action = auto_authorization.host_decision(
                    evidence, request, scope=scope, denials=auto_denials if no_card else None,
                    bypass_forbidden="once" not in approval_offers[request_id] or (
                        request_id not in pending_yolo_approvals and not (
                            request.get("kind") == "native_directory"
                            and request.get("tool_name") in {"execute_shell", "execute_python"}
                            or request.get("kind") == "native_local_read"
                            and request.get("tool_name") == "native_local_http"
                            or request.get("kind") == "native_public_read"
                            and request.get("tool_name") == "native_public_http"
                        )
                    ),
                )
                if evidence.should_shadow_unseen(action.reason):
                    # For the audit only: the host disposition proceeds without waiting for the prediction.
                    review = asyncio.create_task(
                        reviewer.evaluate_trial(evidence, review_permitted, observation=True), name="approval-unseen-shadow"
                    )
                elif action.action == "allow":
                    disposition.update(model_decision="skipped_rule", final_verdict="allow")
                elif action.action == "review":
                    switch = asyncio.get_running_loop().create_future()
                    trial_switches[request_id] = switch
                    review = asyncio.create_task(
                        reviewer.evaluate_trial(evidence, review_permitted), name="approval-trial-model"
                    )
                    await asyncio.wait((review, switch), return_when=asyncio.FIRST_COMPLETED)
                    if permitted():
                        prediction = review.result()
                        if (prediction.get("model_decision") or (read_fallback and prediction.get("error"))) and (
                            reviewer.current_route(evidence.consent) is None or not review_permitted()
                        ):
                            prediction = {"skip_reason": "permission_revoked"}
                            disposition.update(
                                prediction,
                                model_decision=None,
                                final_verdict=None,
                                reason_code=None,
                                quote_status=None,
                                quote_verified=False,
                                risk_tags="[]",
                            )
                        action = auto_authorization.review_decision(
                            evidence, prediction, no_card=no_card, read_fallback=read_fallback,
                            sample=lambda: sample_auto_allow(reviewer.settings_path),
                        )

            if action.action == "deny":
                handed = await handed_advice(captured)
                if isinstance(captured, auto_authorization.ScopedReview) and captured.command:
                    git_tools = tuple(name for name in auto_authorization.git_tools_for(captured.command)
                                      if tools.get(name) is not None)
            # No await between this generation check and resolve_tool_approval registering the commit.
            # A live tier switch can wake waiting reviews, but cannot replace an approval already committing.
            trial_switches.pop(request_id, None)
            if permitted():
                if action.action == "allow":
                    resolve_tool_approval(request_id, "once", human=False, source=action.source,
                                          on_commit=(lambda: auto_denials.allow(scope)) if no_card else None)
                    decision = await future
                    if isinstance(decision, approval_time.TimedApprovalDecision) and decision.source == action.source:
                        disposition["applied"] = "auto_allowed"
                        if (decision == "once" and action.source == "auto_model" and evidence.task_read
                                and prediction.get("risk_tags") == "[]" and permitted()):
                            task, key = evidence.task_read
                            tools.grants.remember("task", [key], task_id=task)
                    return None
                if action.action == "deny":
                    resolve_tool_approval(request_id, "deny", human=False, source="auto_deny", on_commit=committed_denial)
                    await future
                    return None
                reason = action.reason
            else:
                if review is None and action.source != "auto_rule":
                    disposition["skip_reason"] = "permission_revoked"
                if (request_id in pending_yolo_approvals
                        and (tools.yolo or request_id in approval_resolutions or future.done())):
                    if tools.yolo:
                        resolve_tool_approval(request_id, "once", human=False)
                    decision = await future
                    if isinstance(decision, approval_time.TimedApprovalDecision) and decision.source == "policy":
                        disposition["applied"] = "yolo"
                    return None
                reason = "tier_changed"
            disposition.update(applied="card", card_reason=reason, sampled=reason == "sampled")
            return reason
        except asyncio.CancelledError:
            if review is not None and not review.done():
                review.cancel()
                review = None
            disposition["skip_reason"] = "cancelled"
            raise
        finally:
            trial_switches.pop(request_id, None)
            if switch is not None and not switch.done():
                switch.cancel()
            reviewer.record_trial(persisted, evidence, disposition, review)

    def reuse_task_read(request: dict, evidence: ReviewInput, scope: auto_authorization.Scope | None,
                        no_card: bool) -> bool:
        if not evidence.task_read or shadow_reviewer is None or evidence.auto_generation != tools.approval_generation:
            return False
        task, key = evidence.task_read
        if tools.grants.covering([key], task) != "task":
            return False
        # Skip only the model request. Host policy and the original review authority still apply.
        action = auto_authorization.host_decision(
            evidence, request, scope=scope, denials=auto_denials if no_card else None,
            bypass_forbidden="once" not in request.get("choices", ()) or not request.get("yolo_bypass_allowed"),
        )
        if action.action != "review":
            return False
        from agent.runtime.approval_policy import current
        call = current()
        if call is None:
            return False
        reviewer, access, generation = shadow_reviewer, evidence.consent, evidence.auto_generation
        call.review_current = lambda: (tools.approval_generation == generation
                                       and tools.grants.covering([key], task) == "task"
                                       and reviewer.current_route(access) is not None)
        if no_card:
            auto_denials.allow(scope)
        return True

    async def request_tool_approval(request: dict) -> str:
        from agent.runtime.review_sources import WorkerHistory, current_context

        channel_name = active_channel.get()
        if approval_inbox is None:
            raise ApprovalError("approval_storage_error")
        request_id = str(request.get("request_id") or uuid.uuid4().hex)
        future = asyncio.get_running_loop().create_future()
        surface = "channel" if channel_name else ("gui" if os.getenv("ASTRA_UI_SURFACE") == "gui" else "tui")
        context = agent_holder["agent"].context if agent_holder and agent_holder.get("agent") else None
        # A worker can still be asking after the window has begun a different turn. Its model
        # may even reuse the foreground call ID. Record display ownership before any awaits.
        approval_context = current_context()
        owner_task = active_task_id if not channel_name and context is not None and approval_context is context else ""
        session_path = context.session_path if context else ""
        session_id = Path(session_path).stem if session_path else ""
        scope = (session_path, context.branch_id) if session_path and context else None
        choices = approval_choices(request)
        evidence: ReviewInput | None = None
        trial_generation = None
        no_card = read_fallback = False
        snapshot: object = None
        if shadow_reviewer is not None:
            captured = snapshot = current_approval_snapshot(request_id)
            if isinstance(captured, auto_authorization.ScopedReview):
                scope, captured = captured.scope, captured.evidence
                if scope:
                    session_path = scope[0]
                    session_id = Path(session_path).stem
            if isinstance(captured, ReviewInput):
                evidence = captured
                trial_generation = evidence.auto_generation
            if trial_generation is None and tools.approval_tier == "auto":
                trial_generation = tools.approval_generation
                if evidence is None:
                    # A failed snapshot still belongs to its turn. Keep the refusal route only,
                    # without reconstructing any authorization or outbound evidence.
                    origin = auto_authorization.review_turn.get()
                    if origin and origin.origin == "peer_task" and scope and origin.scope == scope:
                        evidence = ReviewInput({}, turn_origin=origin.origin)
                        snapshot = auto_authorization.ScopedReview(scope, evidence, origin,
                                                                   isinstance(current_context(), WorkerHistory))
                    else:
                        evidence = ReviewInput({})
            if trial_generation is not None and evidence is not None:
                no_card = auto_no_card(shadow_reviewer.settings_path)
                if reuse_task_read(request, evidence, scope, no_card):
                    # Keep the original authority for privacy checks, without claiming a new review.
                    return approval_time.TimedApprovalDecision("once", source="auto_model", reused_task_read=True)
                if no_card and "once" in choices and auto_authorization.can_offer_read_card(evidence, request):
                    # A scheduler wakeup has the desktop handler too, but nobody waiting for a card.
                    if channel_name:
                        message = active_channel_message.get()
                        manager = channel_manager_holder.get("manager")
                        read_fallback = bool(message and message.local_tools and not message.is_group
                                             and manager and manager.approver(channel_name))
                    else:
                        read_fallback = interactive_turn.get()
                    if read_fallback:
                        choices = ["once", "deny"]
                        request = {**request, "choices": choices}
        timeout_seconds = channel_approvals.APPROVAL_SECONDS if channel_name else None
        if request_id in creating_approvals or request_id in pending_tool_approvals:
            raise ApprovalError("approval_storage_error")
        creating_approvals.add(request_id)
        try:
            persisted = await durable_io(approval_inbox.create, request, request_id=request_id,
                                         session_id=session_id, task_id="" if channel_name else active_task_id,
                                         surface=surface, channel=channel_name, offered_choices=choices,
                                         session_path=session_path, branch_id=scope[1] if scope else "main",
                                         timeout_seconds=timeout_seconds, require_new=True)
        except asyncio.CancelledError:
            await durable_io(approval_inbox.cancel, request_id)
            raise
        except ApprovalError:
            raise
        except Exception as exc:
            logger.exception("approval creation failed request_id=%s", request_id)
            raise ApprovalError("approval_storage_error") from exc
        finally:
            creating_approvals.discard(request_id)
        weixin = channel_name == "weixin"
        outcome = ChatApprovalOutcome(finished=asyncio.get_running_loop().create_future() if weixin else None)
        channel_card = False

        def start_channel_clock(cutoff: float) -> None:
            if request_id in pending_tool_approvals:
                approval_deadlines[request_id] = cutoff

        try:
            pending_tool_approvals[request_id] = future, outcome
            approval_offers[request_id] = tuple(choices)
            if request.get("kind") == "computer_foreground_takeover":
                pending_foreground_approvals.add(request_id)
            if "draft" in request or request.get("human_only") is True:
                pending_human_choices[request_id] = tuple(choices)
            elif request.get("yolo_bypass_allowed") is True:
                pending_yolo_approvals.add(request_id)
            card_reason = ""
            if evidence is not None and trial_generation is not None:
                card_reason = await apply_trial(persisted, request, future, evidence, trial_generation, scope,
                                                no_card=no_card, read_fallback=read_fallback, captured=snapshot)
                if card_reason is None:
                    decision = future.result()
                    if isinstance(decision, approval_time.TimedApprovalDecision) and decision.source == "auto_model":
                        from agent.runtime.approval_policy import current
                        call = current()
                        if call is not None and shadow_reviewer is not None:
                            reviewer, access = shadow_reviewer, evidence.consent
                            call.review_current = lambda: (reviewer.current_route(access) is not None
                                                           and (not evidence.requires_long_script or (
                                                               tools.approval_generation == trial_generation
                                                               and not evidence.contains_private_egress())))
                    return decision
                if read_fallback and card_reason == "reviewer_unavailable":
                    pending_yolo_approvals.discard(request_id)
                    pending_human_choices[request_id] = tuple(choices)
                    request = auto_authorization.read_failure_card(request, evidence)
            if timeout_seconds is not None and not weixin:
                approval_deadlines[request_id] = asyncio.get_running_loop().time() + timeout_seconds
            card = request
            if card_reason == "consent_required":
                boundary = request.get("approval_boundary")
                card = {**request, "approval_boundary": " ".join(filter(None, (boundary, auto_authorization.CONSENT_NOTICE)))}
            _send({
                "type": "tool_approval_request",
                **card,
                "request_id": request_id,
                "owner_task": owner_task,
                "surface": surface,
                "channel": channel_name,
                "state": persisted.state,
                "choices": choices,
            })
            channel_card = bool(channel_name)
            outcome.worker_card = not owner_task and not channel_card
            if trial_generation is None and shadow_reviewer is not None and evidence is not None:
                try:
                    epoch = evidence.approval_epoch
                    shadow_reviewer.enqueue(
                        persisted,
                        evidence,
                        lambda: review_request_open(request_id) and epoch == tools.approval_generation,
                    )
                except Exception as exc:
                    logger.warning("approval shadow enqueue failed error_type=%s", type(exc).__name__)
            if tools.yolo and request_id in pending_yolo_approvals:
                # YOLO may have been enabled while the inbox write was waiting.
                resolve_tool_approval(request_id, "once", human=False)
            if channel_name:
                # Chat and desktop answer the same owner. Only the owner may submit an expiry.
                manager = channel_manager_holder.get("manager")
                message = active_channel_message.get()
                approver = manager.approver(channel_name) if manager and message and message.local_tools else None
                return await await_chat_approval(
                    approver, message,
                    request, future, lambda choice: resolve_tool_approval(request_id, choice, source=channel_name),
                    deadline=approval_deadlines.get(request_id), on_deadline=start_channel_clock if weixin else None,
                    timeout=channel_approvals.APPROVAL_SECONDS, outcome=outcome,
                    expire=lambda: resolve_tool_approval(request_id, "", human=False, expired=True, source="timer"),
                    resolve_delivery=lambda choice, identity: resolve_tool_approval(
                        request_id, choice, source=channel_name, delivery_id=identity),
                    reject_late=lambda choice, identity: reject_late_approval(request_id, choice, channel_name, identity),
                )
            return await future
        except asyncio.CancelledError:
            if approval_inbox is not None:
                # No foreground task end retires a worker's card. If its waiter was cancelled,
                # resolve_tool_approval cannot publish even a decision that already committed.
                notify = outcome.worker_card and future.cancelled()
                record = None
                try:
                    record = await durable_io(approval_inbox.cancel, request_id)
                    # On channel shutdown only retire an unanswered card we actually cancelled.
                    # A pending chat reply or expiry keeps its own delivery contract.
                    if channel_card and future.cancelled() and not outcome.resolving and record is not None:
                        notify = record.state == "cancelled"
                    if record is None and (notify or (channel_name and not outcome.state)):
                        # Cancellation may have raced a committed answer or an older backend's recovery.
                        record = await durable_io(approval_inbox.get, request_id)
                    if record is not None and record.state in TERMINAL_APPROVAL_STATES:
                        outcome.state = record.state
                except Exception:
                    logger.exception("approval inbox cancel failed request_id=%s", request_id)
                if notify:
                    if record is not None and record.state in TERMINAL_APPROVAL_STATES:
                        _send({"type": "approval_resolved", "request_id": request_id,
                               "state": record.state, "decision": record.decision})
                    else:
                        error = ApprovalError("approval_storage_error")
                        _send({"type": "approval_response_rejected", "request_id": request_id,
                               "code": error.code, "reason": str(error)})
            raise
        finally:
            if outcome.finished is not None:
                outcome.finished.set_result(None)
            approval_deadlines.pop(request_id, None)
            approval_offers.pop(request_id, None)
            pending_tool_approvals.pop(request_id, None)
            pending_yolo_approvals.discard(request_id)
            pending_foreground_approvals.discard(request_id)
            pending_human_choices.pop(request_id, None)

    async def grant_result(request_id: str, effective: str) -> None:
        notice = "未能保存“以后都允许”规则，这次授权仅本会话有效。下次会话可能需要再次确认。" if effective == "session" else ""
        context = agent_holder["agent"].context
        session_id = Path(context.session_path).stem if context.session_path else ""
        if notice and (notices := channel_turn_notices.get()) is not None:
            notices.append(notice)
        if approval_inbox is not None:
            try:
                original_session = await durable_io(approval_inbox.record_grant_scope, request_id, effective)
                if original_session is None:
                    return
                session_id = original_session
            except Exception:
                logger.exception("grant scope audit unavailable request_id=%s", request_id)
        _send({"type": "approval_grant_result", "request_id": request_id, "effective": effective,
               "session_id": session_id, "message": notice})

    tools.set_approval_handler(request_tool_approval)
    tools.grant_result_handler = grant_result
    tools.approval_snapshot_builder = capture_approval_snapshot
    if approval_inbox is not None:
        tools.local_check_counter = approval_inbox.count_local_check
        tools.web_read_counter = approval_inbox.count_web_read
    # "以后都允许" rules the person adds from a card (settings.json), and when a card may offer one.
    tools.grants.rules = AllowRules(model_settings_path())
    if approval_inbox is not None:
        tools.rule_advisor = approval_inbox.rule_eligible
    # Every model request's tokens, for /usage, the activity page and the daily budget (runtime/usage.py).
    try:
        usage_ledger: UsageLedger | None = UsageLedger(preferences=UsagePreferences(model_settings_path()))
    except Exception:  # noqa: BLE001 - accounting is optional; the conversation is not
        logger.exception("model usage ledger unavailable")
        usage_ledger = None
    install_usage_ledger(usage_ledger)
    if usage_ledger is not None:
        usage_ledger.on_over_budget = lambda summary: _send({
            "type": "usage_notice", "message": over_budget_message(summary), "day": summary["day"]})
    if orphaned_approvals:
        _send({
            "type": "approval_inbox_snapshot",
            "orphaned": [record.public() for record in orphaned_approvals],
        })
        for record in orphaned_approvals:
            _send({
                "type": "approval_resolved",
                "request_id": record.request_id,
                "state": "orphaned",
                "decision": "",
            })

    llm = LLMClient(llm_config)
    learning_store = LearningStore()
    goal_verifier = GoalVerifier(llm)
    _, system_prompt, persona_state = startup_persona(os.getenv("AGENT_PERSONA"))
    agent = ReActAgent(
        name="agent",
        llm_client=llm,
        tool_registry=tools,
        system_prompt=system_prompt,
        max_iterations=max(0, _int_env("AGENT_MAX_REACT_ITERATIONS", 50)),
        tool_concurrency=max(1, int(os.getenv("TOOL_CONCURRENCY", "4"))),
        task_store=task_store,
        memory_store=memory_store,
        skill_store=skill_store,
        context_index_broker=context_index_broker,
        code_mode=read_ptc_mode(),
    )
    agent.set_vision_tiles_enabled(load_vision_tiles_enabled())
    agent.context.compaction_observer = _send
    agent.set_persona(persona_state, system_prompt)
    agent.delegate_mailbox = delegate_mailbox
    agent.recent_chat_provider = recent_chat
    agent.on_memory_recall = lambda recall: _send({"type": "memory_recall", **recall})
    delegate_mailbox.wakes_parent = lambda task_id: bool(task_id) and task_id == work_turn["task_id"]
    agent.background_notices = lambda session: (
        [] if bar_mode.active or minimal_mode.active or local_mode.active else completions.drain(session)
    )
    process_manager.reporting_session = lambda: (
        "" if active_channel.get() or bar_mode.active or minimal_mode.active or local_mode.active
        else agent.context.session_scope
    )
    agent_holder["agent"] = agent
    agent._computer_runtime = computer_runtime
    agent._sandbox = sandbox
    agent._mcp_manager = mcp_manager
    agent._learning_store = learning_store
    skill_reviews = SkillReviewScheduler(agent, busy=lambda: _turn_busy() or restart.draining, notify=_send)
    register_conversation_tools(agent, sandbox=sandbox, mcp_manager=mcp_manager,
                                startup_profile=lambda: startup_profile_report, process_manager=process_manager)
    computer_state_emitter = ComputerStateEmitter(computer_runtime, _send)
    tools.hooks.on_tool_result(computer_state_emitter.observe_tool_result)
    tools.hooks.on_tool_error(computer_state_emitter.observe_tool_error)
    tools.hooks.on_session_end(computer_state_emitter.observe_session_end)
    # Spoken output is presentation only: it hears the reply stream and never touches the context.
    voice_preferences = VoicePreferences()
    # A paired phone plays speech itself when the conversation is used from it (the desktop sets the route).
    phone_audio = os.getenv("ASTRA_PHONE_AUDIO_DIR", "").strip()
    voice = SpeechService(voice_preferences, lambda status: _send({"type": "voice_status", **status}),
                          open_phone_player=(lambda rate: PhonePlayer(rate, Path(phone_audio),
                                                                      lambda audio: _send({"type": "voice_audio", **audio})))
                          if phone_audio else None)
    tools.hooks.on_session_end(lambda _session_id, _reason: voice.stop())
    tools.hooks.on_runtime_event(computer_state_emitter.observe_runtime_event)
    register_run_code_tool(tools, agent_getter=lambda: agent_holder["agent"])
    agent.run_code_unavailable = lambda: run_code_unavailable_reason(getattr(sandbox, "current", sandbox))
    # The configured/discovered profile already carries a safe context limit.
    # Avoid a second synchronous /models request during startup; an explicit
    # model-menu refresh will replace it with current live metadata.
    limit = startup_profile.context_limit or _get_context_limit(startup_model)
    agent.context.max_prompt_tokens = prompt_token_budget(
        limit, llm_config.max_tokens, model=llm_config.model, provider=llm_config.provider,
        auto_compact_token_limit=startup_profile.auto_compact_token_limit,
    )
    agent.llm.config.context_limit = limit
    agent.context.enforce_session_ownership = True
    agent.context.set_session(str(initial_session_path))
    # A desktop host can own several live backends. Only recover records from
    # the session for which this process has already acquired the writer lease.
    del startup_session_lease  # the active context now owns this lease
    bus.register(agent)
    bar_mode = BarModeController(agent, load_bar_output_mode())
    register_bar_tools(tools, bar_mode)
    minimal_mode = MinimalModeController(agent)
    local_mode = load_local_mode(agent)

    def _task_tracking_enabled() -> bool:
        # Runtime turns still stream and cancel in a local mode, but their
        # text/checkpoints must never enter the shared work task database.
        return task_store is not None and not bar_mode.active and not local_mode.active

    startup_profiler.mark("agent_and_session_setup")

    def _current_memory_session() -> str:
        return _window().context.session_scope

    def _send_working_memory() -> None:
        if bar_mode.active or minimal_mode.active or local_mode.active:
            _send({"type": "working_memory", "session_id": "", "memory": {}})
            return
        context = _window().context
        _send({
            "type": "working_memory",
            "session_id": context.session_scope,
            "session_name": Path(context.session_path).stem,
            "branch_id": context.branch_id,
            "memory": memory_store.get_working(context.session_scope),
        })

    def _require_local_work_session() -> None:
        if active_channel.get() or bar_mode.active or minimal_mode.active or local_mode.active:
            raise ValueError("Session lifecycle controls are available in the local Work TUI only.")

    async def _request_restart() -> str:
        _require_local_work_session()
        event = restart.request()
        _send(event)
        return event["message"]

    async def _restart_permission(_args: dict) -> dict | None:
        _require_local_work_session()
        if not restart.supported:
            raise ValueError("Controlled restart requires the current Astra TUI.")
        if restart.draining:
            return None
        return {"reason": "Restart the current backend after its current work is delivered.",
                "approval_title": "Restart Astra backend",
                "approval_question": "Restart this backend after the current reply finishes?",
                "approval_effect": "The TUI stays open; the same session is restored. Other services are not restarted.",
                # Each restart is its own decision.
                "choices": ["once", "deny"]}

    tools.register(ToolDef(
        name="request_restart",
        description="Request a controlled restart of this TUI's backend. Waits for current work and delivery; requires user confirmation. Does not update dependencies or restart other services. Return a final reply after requesting it; do not wait for the restart inside this turn.",
        parameters={"type": "object", "properties": {}},
        fn=_request_restart, risk="write", cache_results=False,
        permission_check=_restart_permission, permission_authoritative=True,
        permission_grant=lambda _args, _request, _decision: None,
    ))

    def _wakeup_event(status: dict, message: str = "") -> None:
        _send({"type": "wakeup_status", "plan": status, "message": message})

    def _failed_wakeup_start(plan: dict | None) -> None:
        # A claimed plan has no model loop to settle it if launching failed.
        # A cancelled or replaced plan must keep its own outcome.
        if plan is not None:
            status = wakeups.finish(plan["id"], outcome="failed", summary="Could not start the wakeup turn.")
            if status is not None:
                _wakeup_event(status, status["summary"])

    async def _schedule_wakeup(prompt: str, delay_seconds: float = 300,
                               interval_seconds: float = 0, lifetime_seconds: float = 3600) -> str:
        _require_local_work_session()
        if wakeup_context.get() is not None or restart.draining:
            raise ValueError("A wakeup cannot create further schedules or run while restart is pending.")
        status = wakeups.schedule(session=Path(_window().context.session_path).stem, prompt=prompt,
                                  original_request=latest_user_request,
                                  delay_seconds=delay_seconds, interval_seconds=interval_seconds,
                                  lifetime_seconds=lifetime_seconds)
        await _stop_wakeup_turn()
        _wakeup_event(status, f"Wakeup scheduled for {status['next_at']}; expires {status['expires_at']}. "
                       + ("The previous plan was replaced. " if status.get("replaced_id") else "")
                       + "Use /wakeup to inspect or /wakeup cancel to stop. Closing Astra stops the plan.")
        return json.dumps(status, ensure_ascii=False)

    async def _wakeup_status() -> str:
        _require_local_work_session()
        return json.dumps(wakeups.status(), ensure_ascii=False)

    async def _cancel_wakeup() -> str:
        _require_local_work_session()
        status = wakeups.cancel()
        await _stop_wakeup_turn()
        _wakeup_event(status, "Session wakeup stopped.")
        return json.dumps(status, ensure_ascii=False)

    async def _report_wakeup(outcome: str, summary: str = "") -> str:
        tick = wakeup_context.get()
        if tick is None:
            raise ValueError("report_wakeup is only available during a scheduled wakeup turn.")
        if outcome not in {"unchanged", "changed", "completed", "failed"}:
            raise ValueError("Invalid wakeup outcome.")
        if tick.get("outcome"):
            raise ValueError("This wakeup already has an outcome. Finish the turn.")
        if outcome != "unchanged" and not summary.strip():
            raise ValueError("A visible wakeup outcome needs a summary.")
        tick.update(outcome=outcome, summary=summary[:4000])
        return "Wakeup outcome recorded. Finish this turn; do not wait or schedule another check."

    tools.register(ToolDef(
        name="schedule_wakeup",
        description="Only when the user explicitly asks to check back later or monitor something, schedule one bounded check in THIS session. Zero interval is one-shot; positive interval repeats until completion, failure, cancellation or expiry. Replaces the current plan. Closing/switching/restarting Astra stops it. Include what to inspect and the stop condition in prompt. Does not grant permission for new actions.",
        parameters={"type": "object", "properties": {
            "prompt": {"type": "string", "maxLength": 4000},
            "delay_seconds": {"type": "number", "minimum": 60, "default": 300,
                              "description": "Seconds until the first check; at least 60 and less than lifetime_seconds."},
            "interval_seconds": {"type": "number", "minimum": 0, "default": 0,
                                 "description": "0 for one check, or at least 60: seconds from the end of one check to the next."},
            "lifetime_seconds": {"type": "number", "minimum": 60, "maximum": 43200, "default": 3600,
                                 "description": "Seconds from now until the plan expires; must be greater than delay_seconds (raise it for a delay of an hour or more) and at most 43200."},
        }, "required": ["prompt"]}, fn=_schedule_wakeup, risk="write", cache_results=False,
    ))
    for name, description, fn in (
        ("wakeup_status", "Inspect the current session's wakeup plan and latest outcome.", _wakeup_status),
        ("cancel_wakeup", "Stop the current session wakeup plan.", _cancel_wakeup),
    ):
        tools.register(ToolDef(name=name, description=description,
                               parameters={"type": "object", "properties": {}}, fn=fn, cache_results=False))
    tools.register(ToolDef(
        name="report_wakeup", description="During a scheduled wakeup only, record one result. unchanged stays quiet; changed notifies; completed/failed notifies and ends repetition. Include the useful result or blocker and relevant links in summary.",
        discover_when=lambda: wakeup_context.get() is not None, keep_in_full=True,
        parameters={"type": "object", "properties": {
            "outcome": {"type": "string", "enum": ["unchanged", "changed", "completed", "failed"]},
            "summary": {"type": "string", "maxLength": 4000},
        }, "required": ["outcome"]}, fn=_report_wakeup, cache_results=False,
    ))

    # The person's own mailbox, read-only (agent/runtime/tools/mail.py).
    from agent.mail163.config import MailConfigurationError, load_mail_accounts
    try:
        mail_configured = bool(load_mail_accounts(PROJECT_ROOT, problems={}))
    except (OSError, UnicodeError, MailConfigurationError):
        logger.warning("Mail tools unavailable: check the local mailbox configuration")
        mail_configured = False
    if mail_configured:
        register_mail_tool(tools, project_root=PROJECT_ROOT)
    # The person's Calendar and Reminders through the macOS helper; each change is approved by them.
    if sys.platform == "darwin":
        register_calendar_tool(tools)
    # Reminders and read-only checks the person schedules; each change is approved by them.
    register_jobs_tool(
        tools, home=state_dir(), workdir=agent._source_tracking_workdir, model_key=lambda: job_model_key(""),
        request=lambda: message.text if (message := active_channel_message.get()) else (
            person_words(agent.context.messages) or latest_user_request),
    )

    # Other Astra sessions on this computer: one shared mailbox (agent/runtime/peer_link.py).
    try:
        peer_link: PeerLink | None = PeerLink(os.getenv("ASTRA_PEER_DB") or state_path("peers.db"))
    except Exception:
        logger.exception("peer mailbox unavailable")
        peer_link = None
    lost_tasks = LostTasks(peer_link) if peer_link is not None else None
    # What the personal thread is pursuing, in the same file as the tasks it hands out.
    personal_path = session_path("personal")
    work_items = WorkItems(peer_link.path, thread=personal_path) if personal_thread and peer_link is not None else None
    shown_items: dict = {}
    peer_clock = {"heartbeat": 0.0, "inbox": 0.0}
    peer_lock = asyncio.Lock()  # identity changes and claim/release share one owner
    delivery_actions: set[asyncio.Task] = set()
    delivery_revision = 0

    def _window_name() -> str:
        if peer_link is not None and peer_link.name:
            return peer_link.name
        path = _window().context.session_path
        return Path(path).stem if path else ""

    # Other Astra windows name this one when it holds the browser channel.
    set_owner_label_provider(_window_name)
    browser_clock = {"handover": 0.0}

    def _peer() -> PeerLink:
        if peer_link is None or not peer_link.peer_id or peer_link.session != _window().context.session_scope:
            raise ValueError("Messaging other Astra sessions is available after the current conversation branch joins the local mailbox.")
        return peer_link

    async def _peer_sync_locked() -> None:
        """Called under peer_lock; never retarget a claimed batch to a new identity."""
        if peer_link is None or active_channel.get() or bar_mode.active or minimal_mode.active or local_mode.active:
            return
        session = agent.context.session_scope
        if peer_link.session == session:
            return
        if peer_link.peer_id:
            await durable_io(peer_link.leave)
        first = _first_request(agent.context.messages)
        # Other sessions see the personal thread by that name: their banner and notices say who manages them.
        name = PERSONAL_PEER_NAME if personal_thread else default_name(first, session)
        peer_link.model = _task_model()
        await durable_io(peer_link.join, session, name, workspace=os.getcwd(),
                         conversation=Path(agent.context.session_path).stem, path=agent.context.session_path)
        peer_clock.update(heartbeat=time.monotonic(), inbox=0.0)
        await _peer_snapshot()

    def _task_model() -> str:
        """The model this conversation was opened with for a task, while it is still on it."""
        return task_entry.key if task_entry is not None and current_model_key == task_entry.key else ""

    def _peer_event(direction: str, peer: str, task_id: str, state: str, text: str, note: str = "",
                    *, delivery_id: str = "") -> None:
        preview = text[:4000]
        _send({"type": "peer_message", "direction": direction, "peer": peer, "task_id": task_id,
               "state": state, "text": preview, **({"truncated": True} if preview != text else {}),
               **({"note": note} if note else {}), **({"delivery_id": delivery_id} if delivery_id else {})})

    async def _peer_snapshot() -> None:
        """This session's open tasks with others, for the window: who manages it, what it waits on."""
        if peer_link is None or not peer_link.peer_id:
            return
        try:
            tasks = await durable_io(peer_link.tasks, personal_path)
        except Exception:
            logger.exception("could not read open peer tasks")
            return
        _send({"type": "peer_tasks", "tasks": tasks})
        await _items_snapshot()

    async def _items_snapshot() -> None:
        """The personal thread's work items with the live state of their tasks, sent when they changed."""
        if work_items is None or peer_link is None or not peer_link.peer_id:
            return
        try:
            overview = await routine_io(work_items.overview, peer_link.peer_id)
        except Exception:
            logger.exception("could not read work items")
            return
        if overview != shown_items.get("sent"):
            shown_items["sent"] = overview
            _send({"type": "work_items", **overview})

    async def _report_peer_work(msg: Msg, stopped: str, turn_start: int, last_chunks: list[str], *, failed: bool = False) -> None:
        """A turn ended. Work it did not finish goes back to the session that asked, with why (``stopped``); a new
        task it said nothing about gets its answer as the result. Mail the conversation never got, because the turn
        ended before that, is unread again."""
        given = msg.metadata.get("peer_tasks") or []
        unread = [] if msg.metadata.get("in_history") else msg.metadata.get("peer_mail") or []
        if not given and not unread:
            return
        try:
            link = _peer()
        except ValueError:
            return  # a chat's reply in this process, or a mode without a mailbox
        # A cancellation may precede the assistant history entry. Compaction can also shrink the list.
        # Only this turn's last output stream can supply missing text.
        answer = _peer_answer(agent.context.messages[turn_start:]) or "".join(last_chunks).strip()
        try:
            if stopped:
                reported = await durable_io(link.stop_unfinished, given, stopped, answer, unread)
                if unread and failed:
                    # A reply put back is due at once. Do not start and fail on it every second.
                    peer_clock["inbox"] = time.monotonic() + FAILED_START_RETRY_SECONDS
            else:
                turn = auto_authorization.review_turn.get()
                denial = turn.denial if turn and turn.origin == "peer_task" and set(given) == {turn.task_id} else ""
                reported = await durable_io(link.finish_unreported, given, answer, denial=denial)
        except Exception:
            logger.exception("could not report peer task results")
            return
        for item in reported:
            _peer_event("out", item["to"], item["task_id"], item["state"], item["text"], item["note"])
        if reported:
            await _peer_snapshot()

    def _peer_overview(link: PeerLink) -> str:
        lines = [f"This session: {link.name} ({link.peer_id})", "Open sessions:"]
        lines += [f"- {p['name']} ({p['peer_id']}) · {p['status']} · {p['workspace']}" for p in link.peers()] or ["- none"]
        lines.append("Open tasks:")
        lines += [f"- {t['task_id']} · {'to' if t['role'] == 'requester' else 'from'} {t['with']} · {t['state']} · {t['title']}"
                  for t in link.tasks()] or ["- none"]
        return "\n".join(lines)

    async def _peer_list(task_id: str = "") -> str:
        link = _peer()
        if task_id:
            from agent.ui.today import task_detail
            if work_items is None:
                raise ValueError("Only the personal thread can inspect a delivery.")
            task, _, ref = task_id.partition("#")
            delivery = ref.split(".", 2)[-1] if ref else ""
            data = await asyncio.to_thread(task_detail, state_dir(), task,
                                           delivery_id=delivery if delivery and delivery != "-" else None,
                                           branch=agent.context.branch_id)
            if ref and data.get("version") != task_id:
                data.pop("version", None)
                data["stale"] = True
            return json.dumps(data, ensure_ascii=False)
        listed = {"you": {"name": link.name, "peer_id": link.peer_id}, "open_sessions": await asyncio.to_thread(link.peers),
                  "open_tasks": await asyncio.to_thread(link.tasks)}
        if unchecked := await asyncio.to_thread(link.unchecked):
            listed["results_to_check"] = unchecked
        if conversations is not None:
            listed["closed_sessions"] = await asyncio.to_thread(link.closed_peers)
        return json.dumps(listed, ensure_ascii=False)

    async def _open_conversation(link: PeerLink, where: str = "", *, closed: dict | None = None, isolated: bool = False,
                                 model: str = "") -> dict:
        """Ask the desktop for a new conversation in ``where``, or for the ``closed`` one again, and wait until it
        is in the mailbox. Returns what the desktop said, with its peer_id."""
        if conversations is None:
            raise ValueError("Only the personal thread can open a conversation; hand the task to an open session instead.")
        try:
            opened = await (conversations.request(session=closed["session"], model=closed["model"]) if closed
                            else conversations.request(where, isolated=isolated, model=model))
        except ConversationOpenError as exc:
            raise ValueError(str(exc)) from None
        peer_id = closed["peer_id"] if closed else f"{link.site}:{opened['session']}"
        # Its backend joins the mailbox once it has started; the task then waits there until it is idle.
        deadline = time.monotonic() + OPENED_JOIN_SECONDS
        while not await durable_io(link.delivery_online, peer_id):
            if time.monotonic() > deadline:
                raise ValueError(f"The conversation in {opened['workspace'] or where} did not start in time, so nothing was "
                                 f"sent. It is open on the desktop: try again with to set to {peer_id}.")
            await asyncio.sleep(0.5)
        return {**opened, "peer_id": peer_id}

    def _usable_model(name: str) -> str:
        """The catalog key of a model named for a new conversation, one this computer can call."""
        def usable(entry: CatalogEntry) -> bool:
            return bool(entry.profile.api_key() or is_local_url(entry.base_url) or not entry.profile.api_key_env)

        entry = catalog.resolve_persisted(name.strip())
        if entry is None or not usable(entry):
            keys = [e.key for e in catalog.entries if usable(e)]
            raise ValueError(f"No usable model called {name!r}. Models here: {', '.join(keys[:40]) or 'none'}"
                             + (f", and {len(keys) - 40} more." if len(keys) > 40 else "."))
        return entry.key

    def _refuse_agent(name: str) -> str:
        """Why this conversation may not give an outside agent a new task; empty when it may."""
        if conversations is None:
            return "Only the user's personal thread can give work to an agent outside Astra."
        return agent_refusal(name)

    async def _run_agent(link: PeerLink, *, name: str, agent_name: str, session: str, model: str, folder: str,
                         read_only: bool = False) -> str:
        """Start an outside agent's worker and return its peer_id. A cancelled turn waits for this to settle; a worker
        that is then sent nothing leaves by itself."""
        return await durable_io(start_external_agent, mailbox=link.path, identity=session, name=name, agent=agent_name,
                                model=model, workspace=folder, read_only=read_only,
                                records=state_path("external-agents", session.split(":", 1)[-1]))

    async def _hand_to_agent(link: PeerLink, text: str, *, agent_name: str, workspace: str, model: str,
                             item_id: str, read_only: bool) -> tuple[dict, dict]:
        """A new task for an outside agent in a new copy of the project. Whatever can be refused is, before the copy."""
        if refusal := _refuse_agent(agent_name):
            raise ValueError(refusal)
        assert conversations is not None
        model = agent_model(agent_name, model)
        find_agent(agent_name)
        if not text.strip() or len(text) > MAX_TEXT - AGENT_NOTE_ROOM:
            raise ValueError(f"A task for an outside agent needs text of at most {MAX_TEXT - AGENT_NOTE_ROOM} characters; what "
                             "it is told about its copy is added to it.")
        await asyncio.to_thread(link.check_new_task)
        copy = await conversations.request(workspace, copy_only=True)
        original_request = text
        place = f"The copy of the project made for it is still there: {copy['workspace']}, on branch {copy['branch']}."
        text = (f"{text}\n\n[You work in {copy['workspace']}, a separate copy of a project on branch {copy['branch']}, made from "
                f"the last commit of {copy['project']}. Files Git ignores, such as installed dependencies, are only "
                "there, not in the copy.]")
        try:
            peer_id = await _run_agent(link, name=agent_name, agent_name=agent_name, session=f"{agent_name}_{uuid.uuid4().hex[:12]}",
                                       model=model, folder=copy["workspace"], read_only=read_only)
        except (ExternalAgentError, OSError, sqlite3.Error) as exc:
            raise ValueError(f"{exc}\nNothing was sent. {place}") from None
        try:
            return copy, await asyncio.to_thread(link.send, text, to=peer_id, item_id=item_id, refuse_agent=_refuse_agent,
                                                branch=copy["branch"], original_request=original_request)
        except (PeerError, WorkItemError, sqlite3.Error) as exc:
            raise ValueError(f"{exc}\nNothing was sent, and the agent leaves by itself shortly. {place}") from None

    async def _peer_send(text: str, to: str = "", task_id: str = "", workspace: str = "", isolated: bool = False,
                         model: str = "", item_id: str = "", agent: str = "", read_only: bool | None = None,
                         *, _receipt: str = "") -> str:
        link = _peer()
        version = task_id if "#" in task_id else ""
        task_id = task_id.partition("#")[0]
        if version and not task_id:
            raise ValueError("Invalid delivery reference.")
        # Some clients fill every optional boolean with false. Only new Codex work can ask for read-only access.
        if read_only is not None and (not isinstance(read_only, bool) or (read_only and (task_id or agent != "codex"))):
            raise ValueError("read_only is only for a new Codex task. Follow-ups keep the original access.")
        if agent and (not workspace or to or task_id):
            raise ValueError("agent starts new work in a project: give workspace with it, and neither to nor task_id. To go on "
                             "with work it has, use task_id alone.")
        if workspace and (to or task_id):
            raise ValueError("Give workspace to open a new conversation, or to/task_id for an existing one, not both.")
        if (isolated or model) and not workspace:
            raise ValueError("isolated and model are for a new conversation: give workspace too.")
        opened: dict = {}
        result: dict = {}
        agent_place = ""
        request = text
        clean_text = str(text or "").strip()
        copy_note = "\n\n[You are working in a separate copy of the project. Commit there. Do not merge it.]"

        async def check_before_open() -> None:
            # The exact workspace and branch arrive only after the desktop creates
            # them. Reserve just the short note so the user's text is never cut.
            limit = MAX_TEXT - len(copy_note) if isolated else MAX_TEXT
            if not clean_text or len(clean_text) > limit:
                raise ValueError(f"A message needs text of at most {limit} characters.")
            if not task_id:
                # Read only. send() checks again at insertion under the mailbox lock.
                await asyncio.to_thread(link.check_new_task)

        try:
            if task_id:
                op = DeliveryOperation(task_id, version, "send", text.strip(), _receipt)
                if prior := await asyncio.to_thread(link.preflight, op):
                    return json.dumps(prior, ensure_ascii=False)
            if item_id:
                if work_items is None or task_id:
                    raise ValueError("item_id goes with a new task of the personal thread.")
                item_id = await asyncio.to_thread(work_items.task_destination, item_id)
            if agent:
                opened, result = await _hand_to_agent(link, text, agent_name=agent, workspace=workspace, model=model,
                                                      item_id=item_id, read_only=bool(read_only))
            elif workspace:
                await check_before_open()
                opened = await _open_conversation(link, workspace, isolated=isolated, model=_usable_model(model) if model else "")
                to = opened["peer_id"]
                if opened["branch"]:
                    note = (f"\n\n[This conversation works in {opened['workspace']}, a separate copy of the project on "
                            f"branch {opened['branch']}, made from its last commit. Commit there. Do not merge it.]")
                    text = clean_text + (note if len(clean_text) + len(note) <= MAX_TEXT else copy_note)
            elif conversations is not None and (closed := await asyncio.to_thread(link.closed_target, to=to, task_id=task_id)):
                if not _receipt and (told := await asyncio.to_thread(link.hear_stop, task_id, version, text.strip())):
                    return json.dumps(told, ensure_ascii=False)
                if closed["agent"] and (refusal := _refuse_agent(closed["agent"])):
                    raise ValueError(refusal)
                await check_before_open()
                if closed["agent"]:
                    # Not a conversation the desktop could open: its worker is started again and goes on in its copy.
                    agent_place = f"Its copy of the project: {closed['workspace']}."
                    try:
                        opened = {"peer_id": await _run_agent(link, name=closed["name"], agent_name=closed["agent"],
                                                              session=closed["peer_id"], model=closed["model"], folder=closed["workspace"])}
                    except (ExternalAgentError, OSError, sqlite3.Error) as exc:
                        raise ValueError(f"{exc}\nNothing was sent. {agent_place}") from None
                else:
                    opened = await _open_conversation(link, closed=closed)
                to = closed["peer_id"]
            if not agent:
                try:
                    result = await asyncio.to_thread(link.send, text, to=to, task_id=task_id, item_id=item_id, reopened=bool(opened),
                                                     refuse_agent=_refuse_agent, version=version, operation_id=_receipt,
                                                     branch=opened.get("branch", ""), original_request=request)
                except (PeerError, WorkItemError, sqlite3.Error) as exc:
                    if agent_place:
                        raise ValueError(f"{exc}\nNothing was sent, and the agent leaves by itself shortly. {agent_place}") from None
                    if isinstance(exc, PeerError):
                        # An agent leaves when its work is done, which can be just after it was seen here.
                        left = None if opened or conversations is None else await asyncio.to_thread(link.closed_target, to=to, task_id=task_id)
                        if left and left["agent"]:
                            raise ValueError(f"{left['name']} finished and left at this moment, so nothing was sent. Send this again: "
                                             "it is then started again and goes on.") from None
                    raise
        except PeerVersionMismatch:
            raise
        except (PeerError, WorkItemError, ConversationOpenError, ExternalAgentError) as exc:
            raise ValueError(str(exc)) from None
        if result.get("sent") is False:
            return json.dumps(result, ensure_ascii=False)
        _peer_event("out", result["to"], result["task_id"], result["state"], request)
        await _peer_snapshot()
        # Live 2026-09-25: the asker slept and polled peer_list for the reply, which can only
        # arrive once its own turn ends, until the repeat guard stopped the turn.
        return json.dumps({**result, **{key: opened[key] for key in ("workspace", "branch") if opened.get(key)},
                           "next": f"Sent to {result['to']}. Its reply arrives here as a new turn after "
                           "this turn ends, so finish this turn now and tell the user what you asked. Do not wait, "
                           "sleep or poll peer_list for it."}, ensure_ascii=False)

    async def _peer_task_update(task_id: str, state: str, text: str = "") -> str:
        link = _peer()
        version = task_id if "#" in task_id else ""
        task_id = task_id.partition("#")[0]
        try:
            result = await asyncio.to_thread(link.update, task_id, state, text, version=version)
        except PeerError as exc:
            raise ValueError(str(exc)) from None
        _peer_event("out", result["to"], result["task_id"], result["state"], text or state)
        await _peer_snapshot()
        return json.dumps(result, ensure_ascii=False)

    register_peer_tools(tools, listing=_peer_list, send=_peer_send, update=_peer_task_update, personal=personal_thread)
    if work_items is not None:
        register_work_items_tool(tools, work_items, requester=lambda: _peer().peer_id, changed=_items_snapshot)

    def _first_request(messages: list[dict]) -> str:
        return next((message_display_text(m.get("content", "")) for m in messages
                     if m.get("role") == "user" and not m.get("provenance")), "")

    def _peer_answer(messages: list[dict]) -> str:
        """The last thing a peer-started turn said, which is the result when it reported nothing."""
        for message in reversed(messages):
            if message.get("role") == "user" and message.get("provenance") == "peer_message":
                break
            if message.get("role") == "assistant" and not message.get("tool_calls"):
                text = message_display_text(message.get("content", "")).strip()
                if text:
                    return text
        return ""

    manual_reviews: set[asyncio.Task] = set()
    startup_tasks: set[asyncio.Task] = set()
    agent_turn_lock = asyncio.Lock()
    goal_tasks: set[asyncio.Task] = set()
    goal_ci_timer: asyncio.TimerHandle | None = None

    async def _run_skill_command(parts: list[str]) -> None:
        _send({"type": "learning_review_status", "status": "running"})
        try:
            output, error = await execute_learning_command(learning_store, skill_store, parts, agent=agent)
            agent._refresh_skill_catalog(force=True)
            _send_startup_status()
            _send({"type": "tool_result", "name": "learn", "output": output, "error": error, "code": ""})
        except asyncio.CancelledError:
            _send({"type": "learning_review_status", "status": "cancelled"})
            _send({"type": "tool_result", "name": "learn", "output": "Skill review cancelled. Completed changes remain in /learn history; it will not restart automatically.", "error": "", "code": ""})
            raise
        finally:
            _send({"type": "learning_review_status", "status": "idle"})
            _send({"type": "done"})

    async def _cancel_manual_reviews() -> None:
        pending = [task for task in manual_reviews if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _cancel_goal_verifications(*, exclude: asyncio.Task | None = None) -> None:
        nonlocal goal_ci_timer
        if goal_ci_timer is not None:
            goal_ci_timer.cancel()
            goal_ci_timer = None
        pending = [
            task for task in goal_tasks
            if task is not exclude and not task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _run_goal_verification(
        session_id: str,
        messages: list[dict],
        turn_generation: int,
        expected_goal: str,
        poll_ci: bool = False,
        explicit: bool = False,
    ) -> None:
        """Verify the live session goal after a completed turn.

        The verifier only accepts concrete evidence. When the goal is not met
        and no user turn started meanwhile, a synthetic continuation round is
        launched automatically (ZCode-style Goal Mode).
        """
        try:
            if task_store is None or not goal_mode_enabled() or bar_mode.active or minimal_mode.active or local_mode.active:
                return
            try:
                goal = await durable_io(task_store.active_goal_for_session, session_id)
            except Exception:
                return
            if goal is None or goal.get("status") != "active" or goal["id"] != expected_goal:
                return
            if not explicit and any(r.get("timed_out") for r in goal.get("check_receipts", [])):
                _send({"type": "goal_status", "goal": goal, "stage": "checks_pending"})
                return
            _send({"type": "goal_status", "goal": goal, "stage": "verifying"})
            token = ""
            if goal.get("checks"):
                store = task_store
                token = await durable_io(store.begin_goal_checks, goal["id"], explicit=explicit)
                if not token:
                    return

                async def execute_check(name: str, args: dict) -> dict:
                    return await tools.execute(name, args, sandbox=sandbox, execution_origin="goal_check",
                                               task_id="goal-" + goal["id"])

                async def save_checks(receipts: list[dict]) -> bool:
                    return await durable_io(store.save_goal_checks, goal["id"], token, receipts)

                verdict = await verify_with_checks(goal, messages, workspace=agent._source_tracking_workdir,
                                                   execute=execute_check, save=save_checks, judge=goal_verifier.verify,
                                                   poll_ci=poll_ci)
                if verdict.get("superseded"):
                    return
            else:
                verdict = await goal_verifier.verify(goal, messages)
            async with agent_turn_lock:
                # Re-check after the LLM call: the user may have paused or
                # cleared the goal, or started a new turn that outranks the
                # continuation. That turn's own hook will re-verify later.
                if not goal_mode_enabled() or bar_mode.active or minimal_mode.active or local_mode.active:
                    return
                if not verification_is_current(
                    captured_session=session_id,
                    captured_generation=turn_generation,
                    current_session=_current_memory_session(),
                    current_generation=goal_turn_generation,
                ):
                    return
                try:
                    current = await durable_io(task_store.active_goal_for_session, session_id)
                except Exception:
                    return
                if current is None or current["id"] != goal["id"] or current.get("status") != "active":
                    return
                if active_task is not None and not active_task.done():
                    return
                if token and agent._source_tracking_workdir() != Path(current["workspace"]):
                    receipts = waiting_for_workspace(current)
                    if not await durable_io(task_store.save_goal_checks, current["id"], token, receipts):
                        return
                    current = {**current, "check_receipts": receipts}
                    verdict = {"pending_checks": True}
                if verdict.get("pending_checks"):
                    _send({"type": "goal_status", "goal": current, "stage": "checks_pending"})
                    if not poll_ci or current["check_receipts"] != goal["check_receipts"]:
                        _send({"type": "tool_result", "name": "goal", "output": "等待目标验收 · /goal check 可复查\n"
                               + receipt_lines(current["check_receipts"]), "error": "", "code": ""})
                    if verdict.get("poll_ci"):
                        schedule_ci_recheck(session_id, expected_goal, turn_generation)
                    return
                if not verdict_is_usable(verdict):
                    _send({
                        "type": "goal_status",
                        "goal": current,
                        "verdict": verdict,
                        "stage": "verification_failed",
                    })
                    print(
                        "[backend] goal verifier returned no usable verdict; "
                        "goal remains active without spending a round",
                        file=sys.stderr,
                        flush=True,
                    )
                    return
                try:
                    updated = await durable_io(task_store.record_goal_round, goal["id"], verdict, check_token=token)
                except (KeyError, ValueError):
                    return
                if updated["round"] == current["round"]:
                    return
                if token:
                    _send({"type": "tool_result", "name": "goal",
                           "output": f"目标验收 · {updated['status']}\n" + receipt_lines(updated["check_receipts"]),
                           "error": "", "code": ""})
                _send({"type": "goal_status", "goal": updated, "verdict": verdict})
                continuation = decide_goal_continuation(updated, verdict)
                if continuation is None:
                    if updated.get("status") == "completed":
                        # stdout is the event protocol: a line printed there can split an event line.
                        print(
                            f"[backend] goal met after {updated.get('round')} round(s): {updated.get('objective', '')}",
                            file=sys.stderr, flush=True,
                        )
                    elif updated.get("status") == "exhausted":
                        print(
                            f"[backend] goal exhausted its round budget: {updated.get('objective', '')}",
                            file=sys.stderr, flush=True,
                        )
                    return
                msg = Msg(sender="user", role="user", content=build_user_message_content(continuation))
                msg.metadata.update(goal_round=True, goal_continued=True)
                await _launch_message(msg, continuation)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[backend] goal verification failed: {exc}", file=sys.stderr, flush=True)

    def schedule_ci_recheck(session_id: str, goal_id: str, generation: int) -> None:
        nonlocal goal_ci_timer

        def due() -> None:
            if (session_id == _current_memory_session() and generation == goal_turn_generation
                    and (active_task is None or active_task.done())):
                task = asyncio.create_task(_maybe_start_goal_verification(generation, poll_goal=goal_id))
                goal_tasks.add(task)
                task.add_done_callback(goal_tasks.discard)

        if goal_ci_timer is not None:
            goal_ci_timer.cancel()
        goal_ci_timer = asyncio.get_running_loop().call_later(60, due)

    async def _maybe_start_goal_verification(
        turn_generation: int, *, poll_goal: str = "", recheck_goal: str = "",
    ) -> None:
        nonlocal goal_ci_timer
        if restart.draining or any(not task.done() and task is not asyncio.current_task() for task in goal_tasks):
            return
        if task_store is None or not goal_mode_enabled() or bar_mode.active or minimal_mode.active or local_mode.active:
            return
        session_id = _current_memory_session()
        try:
            goal = await durable_io(task_store.active_goal_for_session, session_id)
        except Exception:
            return
        expected = recheck_goal or poll_goal
        if goal is None or goal.get("status") != "active" or (expected and goal["id"] != expected):
            return
        if (completions.pending(session_id) or delegate_mailbox.undelivered(session_id)
                or delegate_mailbox.lead_waiting(session_id) or delegate_mailbox.session_working(session_id)):
            # Background work still reports in a turn of its own; the goal is checked after that
            # turn, so a round is not spent, nor a continuation started, while results are on the way.
            return
        if goal_ci_timer is not None:
            goal_ci_timer.cancel()
            goal_ci_timer = None
        verification = asyncio.create_task(
            _run_goal_verification(
                session_id,
                list(agent.context.messages),
                turn_generation,
                goal["id"],
                poll_ci=bool(poll_goal),
                explicit=bool(recheck_goal),
            ),
            name="goal-verification",
        )
        goal_tasks.add(verification)
        verification.add_done_callback(goal_tasks.discard)

    async def archive_channel_message(session_name: str, role: str, text: str, *,
                                      persona: str, workspace: str) -> TurnMessages | None:
        global _sr_auto
        if _sr_auto is None:
            recall = _SessionRecall()
            await durable_io(recall.init_db)
            _sr_auto = recall
        ws = resolve_workspace(Path(workspace))
        sid = await durable_io(_sr_auto.get_or_create_session, session_name, title=session_name,
                               personality=persona, workspace_key=ws.key, workspace_root=ws.root)
        message_id = await durable_io(_sr_auto.log_message, sid, role, text)
        return turn_messages(_sr_auto, message_id) if role == "user" else None

    async def _stream_reply_inner(msg: Msg):
        nonlocal _reply_done
        tick = wakeup_context.get()
        lifecycle = RequestLifecycle(msg.metadata.get("request_id") or msg.id)
        task_id = str(msg.metadata.get("task_id") or "")
        runtime_task_id = str(msg.metadata.get("runtime_task_id") or "")
        # Errors from side commands share this stream. A resumed task may have a new request.
        reply_owner = {"owner_task": runtime_task_id, "request_id": lifecycle.request_id}
        failed_message = ""
        time_budget_exhausted = False
        was_cancelled = False
        turn_completed = False
        write_conflicted = False
        stop_reason = ""
        pending_tool_calls: dict[str, str] = {}
        openings: dict[str, str] = {}

        def send_tool_result(result: dict) -> None:
            # Provider call IDs can repeat. Bind even a cancellation receipt to the
            # precise batch the event journal can replay, without journaling outputs.
            if opening := openings.pop(result.get("call_id", ""), None):
                result["opening_event_id"] = opening
            _send(result)

        turn_start = len(agent.context.messages)
        last_stream, last_chunk_start = None, 0
        _sr_chunks: list[str] = []
        _sr_sid = ""
        hidden_turn = None
        if tick is None:
            voice.begin_turn()
        lifecycle.start()
        try:
            # ── Session recall auto-logging ──
            if tick is None and _session_recall_auto_logging_enabled(
                bar_active=bar_mode.active,
                minimal_active=minimal_mode.active,
                local_active=local_mode.active,
            ):
                try:
                    ctx = agent.context
                    stem = Path(ctx.session_path).stem if ctx and ctx.session_path else ""
                    if stem:
                        global _sr_auto, _sr_auto_sessions
                        if _sr_auto is None:
                            _sr_auto = _SessionRecall()
                            await durable_io(_sr_auto.init_db)
                        persona = ctx.persona_id if ctx else ""
                        workspace = resolve_workspace(Path(os.getcwd()))
                        sr_sid = await durable_io(
                            _sr_auto.get_or_create_session,
                            stem,
                            title=stem,
                            personality=persona,
                            workspace_key=workspace.key,
                            workspace_root=workspace.root,
                        )
                        _sr_auto_sessions[stem] = sr_sid
                        prev = getattr(_stream_reply_inner, "_sr_prev_sid", None)
                        if prev and prev != sr_sid:
                            try:
                                await durable_io(_sr_auto.close_session, prev)
                            except Exception:
                                logger.exception("session recall: close previous session failed")
                        _stream_reply_inner._sr_prev_sid = sr_sid  # type: ignore[attr-defined]
                        text = msg.get_text() or "(empty message)"
                        # The model sees deliveries as input, but the person did not write them.
                        role = "system" if msg.metadata.get("source") in DELIVERED or msg.metadata.get("goal_continued") else "user"
                        message_id = await durable_io(_sr_auto.log_message, sr_sid, role, text)
                        _sr_sid = sr_sid
                        # session_search must not hand this turn its own request back.
                        hidden_turn = hide_turn_messages(turn_messages(_sr_auto, message_id))
                except sqlite3.Error as exc:
                    logger.warning("session recall unavailable; continuing without recall: %s", exc)
                except Exception:
                    logger.exception("session recall: log user failed")

            async for event in agent.reply_stream(msg):
                if _event_writer is not None:
                    await _event_writer.wait_for_capacity()
                if event["type"] == "steering_saved":
                    # The window already shows it. Search and memory read the archive, which got the turn's first message above.
                    if _sr_auto is not None and _sr_sid:
                        try:
                            hide_turn_message(await durable_io(_sr_auto.log_message, _sr_sid, "user", event["text"]))
                        except Exception:
                            logger.exception("session recall: log steering failed")
                    continue
                if event["type"] == "chunk":
                    if event.get("stream_id") != last_stream:
                        last_stream, last_chunk_start = event.get("stream_id"), len(_sr_chunks)
                    _sr_chunks.append(event["content"])
                    if tick is None:
                        _send({"type": "chunk", "content": event["content"],
                               **{key: event[key] for key in ("request_id", "stream_id") if key in event}})
                        voice.feed(event["content"])
                elif event["type"] == "reasoning":
                    if tick is None:
                        _send({"type": "reasoning", "content": event["content"],
                               **{key: event[key] for key in ("request_id", "stream_id") if key in event}})
                elif event["type"] in {"tool_preparing", "message_source"}:
                    if tick is None:
                        _send(event)
                elif event["type"] == "generation_progress":
                    _send({
                        "type": "generation_progress",
                        "phase": event["phase"],
                        "elapsed_seconds": event["elapsed_seconds"],
                        "idle_seconds": event["idle_seconds"],
                    })
                elif event["type"] == "generation_stats":
                    _send({
                        "type": "generation_stats",
                        "completion_tokens": event["completion_tokens"],
                        "elapsed_seconds": event["elapsed_seconds"],
                        "tokens_per_second": event["tokens_per_second"],
                    })
                elif event["type"] == "tool_result":
                    pending_tool_calls.pop(str(event.get("id") or ""), None)
                    if (
                        bar_mode.active
                        and event["name"] in BAR_SCENE_TOOL_NAMES
                        and not event.get("error")
                    ):
                        notices = {
                            "bar_turn": "BAR TURN // SYNCED",
                            "serve_drink": f"LYRA SERVED // {bar_mode.drink.name}",
                            "refill_drink": f"LYRA REFILLED // {bar_mode.drink.name}",
                            "rename_drink": f"LYRA RENAMED // {bar_mode.drink.name}",
                            "set_ambiance": (
                                f"AMBIENCE // {bar_mode.ambiance.weather} · {bar_mode.ambiance.power}"
                            ),
                            "pour_lyra_drink": f"LYRA CUP // {bar_mode.lyra_glass.name}",
                            "sip_lyra_drink": f"LYRA SIPS // {bar_mode.lyra_glass.name}",
                        }
                        _send_bar_state(notices[event["name"]])
                        continue
                    send_tool_result(tool_result_event(event))
                    if event["name"] in {"memory", "plan_update"} and not event.get("error"):
                        _send_working_memory()
                elif event["type"] == "error":
                    if not event.get("recoverable"):
                        failed_message = event.get("message", "Request failed")
                        time_budget_exhausted = event.get("code") == "turn_budget_exhausted"
                    was_cancelled = bool(event.get("cancelled"))
                    error_event = {
                        "type": "error",
                        **reply_owner,
                        "message": event.get("message", "Request failed"),
                        "recoverable": bool(event.get("recoverable")),
                    }
                    for key in (
                        "code",
                        "retryable",
                        "recovery_hint",
                        "tool_name",
                        "call_id",
                        "partial",
                        "duration_ms",
                        "details",
                        "artifact_ref",
                    ):
                        if key in event:
                            error_event[key] = event[key]
                    if tick is None:
                        _send(error_event)
                elif event["type"] == "tool_calls":
                    visible_calls = [
                        call for call in event.get("calls", [])
                        if isinstance(call, dict) and not (
                            bar_mode.active
                            and call.get("name") in BAR_SCENE_TOOL_NAMES
                        )
                    ]
                    if visible_calls:
                        opening = uuid.uuid4().hex
                        for call in visible_calls:
                            call_id = str(call.get("id") or "")
                            if call_id:
                                pending_tool_calls[call_id] = str(call.get("name") or "tool")
                                openings[call_id] = opening
                        _send({"type": "tool_calls", "calls": visible_calls, "request_id": event.get("request_id", ""),
                               "owner_task": runtime_task_id, "event_id": opening})
                elif event["type"] == "tool_progress":
                    if bar_mode.active and event.get("name") in BAR_SCENE_TOOL_NAMES:
                        continue
                    _send(tool_progress_event(event))
                elif event["type"] == "memory_retention":
                    _send({
                        "type": "memory_retention",
                        "decision": event.get("decision", "retained"),
                        "mode": event.get("mode", "conservative"),
                        "retained_ids": event.get("retained_ids", []),
                        "confirmed_ids": event.get("confirmed_ids", []),
                        "superseded_ids": event.get("superseded_ids", []),
                    })
                elif event["type"] == "vision_preprocess":
                    vision_event = {
                        "type": "vision_preprocess",
                        "message": event.get("message", ""),
                        "protected": bool(event.get("protected")),
                        "protected_local_images": int(
                            event.get("protected_local_images") or 0
                        ),
                        "unprotected_external_images": int(
                            event.get("unprotected_external_images") or 0
                        ),
                    }
                    _send(vision_event)
                elif event["type"] == "turn_changes":
                    totals = event.get("totals")
                    _send({
                        "type": "turn_changes",
                        "session_id": event.get("session_id", ""),
                        "request_id": event.get("request_id", ""),
                        "turn_seq": event.get("turn_seq", 0),
                        "files": list(event.get("files") or []),
                        "unknown_count": int(event.get("unknown_count") or 0),
                        "totals": dict(totals) if isinstance(totals, dict) else {},
                    })
                elif event["type"] == "done":
                    turn_completed = True
                    stop_reason = str(event.get("stop_reason") or "")
                    _reply_done = True
                    _finish_pending_tool_calls(
                        pending_tool_calls,
                        send_tool_result,
                        "[ToolInterrupted] Tool ended without a result.",
                        "tool_result_missing",
                    )
                    ctx = agent.context
                    cache_hit = int(ctx.total_cache_hit_tokens or 0)
                    cache_miss = int(ctx.total_cache_miss_tokens or 0)
                    _send({
                        "type": "cache_status",
                        "cache_hit_tokens": cache_hit,
                        "cache_miss_tokens": cache_miss,
                    })
                    if tick is None:
                        _send({"type": "done", **reply_owner})
                        voice.finish()
                    # ── Log assistant response ──
                    try:
                        if _sr_auto is not None and _sr_sid and _sr_chunks:
                            await durable_io(
                                _sr_auto.log_message,
                                _sr_sid, "assistant",
                                "".join(_sr_chunks),
                            )
                    except Exception:
                        logger.exception("session recall: log assistant failed")
        except asyncio.CancelledError:
            lifecycle.cancel()
            was_cancelled = True
            question_broker.supersede("Question expired because its task was cancelled.")
            agent.clear_user_question_answers()
            if task_id:
                await delegate_mailbox.cancel_task(task_id)
                completions.quiet_task(str(task_id))
            logger.info("stream cancelled; saving context and ending turn")
            if tick is None:
                voice.stop()
            _finish_pending_tool_calls(
                pending_tool_calls,
                send_tool_result,
                "[Cancelled] Tool call was cancelled before completion.",
                "cancelled",
            )
            if tick is None:
                _send({"type": "error", **reply_owner, "message": "Request cancelled before completion."})
            _reply_done = True
            if tick is None:
                _send({"type": "done"})
        except Exception as e:
            write_conflicted = isinstance(e, SessionWriteConflict)
            failed_message = str(e) if write_conflicted else _stream_error_message(e)
            lifecycle.fail(failed_message)
            storage_error = isinstance(e, (SessionWriteConflict, SessionSaveError))
            if not storage_error:
                _log_stream_provider_error(e)
            if tick is None:
                voice.stop()
            _finish_pending_tool_calls(
                pending_tool_calls,
                send_tool_result,
                f"[ToolInterrupted] Backend stream failed: {failed_message}",
                "backend_stream_failed",
            )
            if tick is None or storage_error:
                _send({
                    "type": "error",
                    **reply_owner,
                    "code": e.code if storage_error else "provider_request_failed",
                    "message": failed_message,
                })
            _reply_done = True
            if tick is None:
                _send({"type": "done"})
        finally:
            if hidden_turn is not None:
                restore_turn_messages(hidden_turn)
            _finish_pending_tool_calls(
                pending_tool_calls,
                send_tool_result,
                "[ToolInterrupted] Backend stream closed before the tool returned.",
                "backend_stream_closed",
            )
            lifecycle.finish()
            if tick is not None:
                outcome = tick.get("outcome") or "failed"
                summary = tick.get("summary") or "Wakeup stopped: the check ended without a reported result."
                if was_cancelled or failed_message:
                    outcome, summary = "failed", failed_message or "Wakeup was interrupted."
                status = wakeups.finish(tick["plan"]["id"], outcome=outcome, summary=summary)
                if status is not None:
                    _wakeup_event(status)
                    if outcome != "unchanged":
                        agent.context.add_assistant_raw({"role": "assistant", "content": summary,
                                                         "provenance": "wakeup_notification"})
                        _send({"type": "chunk", "content": summary})
                _send({"type": "done"})
            await _report_peer_work(msg, turn_stopped(
                cancelled=was_cancelled, by_user=bool(task_id) and task_id == work_turn.get("cancel_plan"),
                out_of_time=time_budget_exhausted, error=failed_message, stop_reason=stop_reason),
                turn_start, _sr_chunks[last_chunk_start:] if msg.metadata.get("peer_tasks") else [],
                failed=bool(failed_message) and not was_cancelled)
            if not write_conflicted:
                try:
                    await agent.context.save_async()
                except (SessionWriteConflict, SessionSaveError) as exc:
                    if failed_message != str(exc):
                        failed_message = str(exc)
                        _send({"type": "error", **reply_owner, "code": exc.code, "message": failed_message})
            if os.getenv("ASTRA_UI_SURFACE") == "gui":
                _send({"type": "response_versions", **ConversationBranches(agent.context.session_path).state(branch_id=agent.context.branch_id)})
            if bar_mode.active:
                if turn_completed and not was_cancelled and not failed_message:
                    bar_mode.complete_turn()
                _send_bar_session_list()
                _send_bar_state()
            # An explicit /cancel retires this checklist after pending tools
            # drain. A shutdown, timeout or ordinary pause must keep it.
            if task_id and task_id == work_turn.get("cancel_plan"):
                if memory_store.clear_working_plan(work_turn["session"]):
                    _send_working_memory()
            if task_id and task_store is not None:
                if was_cancelled:
                    await durable_io(task_store.request_cancel, task_id)
                    await durable_io(task_store.finish_run, task_id,
                                     "interrupted" if terminal_output_failed else "cancelled",
                                     "Terminal output unavailable; session saved without replaying tools"
                                     if terminal_output_failed else failed_message or "Cancelled by user")
                elif time_budget_exhausted:
                    await durable_io(task_store.finish_run, task_id, "interrupted", failed_message or "Turn budget exhausted; continue or /resume to resume")
                elif failed_message:
                    await durable_io(task_store.finish_run, task_id, "failed", failed_message)
                elif ((await durable_io(task_store.get_task, task_id)) or {}).get("checkpoint", {}).get("resume_kind") == "iteration_budget":
                    await durable_io(task_store.finish_run, task_id, "interrupted", "Iteration budget exhausted; continue or /resume to resume")
                else:
                    await durable_io(task_store.finish_run, task_id, "completed")
                task = await durable_io(task_store.get_task, task_id)
                _send({"type": "task_status", "task": task})
                move = conversation_move.active_move.get()
                if (move and move.decision and turn_completed and not was_cancelled and not failed_message
                        and not time_budget_exhausted and not write_conflicted and not terminal_output_failed
                        and task and task["id"] == move.task and task["status"] == "completed"):
                    move.completed = True
            elif runtime_task_id:
                status = (
                    "cancelled" if was_cancelled else
                    "interrupted" if time_budget_exhausted else
                    "failed" if failed_message else "completed"
                )
                _send({"type": "task_status", "task": {"id": runtime_task_id, "status": status}})
            await _send_model_info()
            _send_startup_status()
            _settle_steering(str(msg.metadata.get("request_id") or msg.id), cancelled=was_cancelled)
            # A message still waiting for its turn is answered before the goal is checked.
            if tick is None and not msg.metadata.get("command_workflow") and not waiting_inputs and should_verify_goal_turn(
                turn_completed=turn_completed,
                was_cancelled=was_cancelled,
                failed_message=failed_message,
            ):
                await _maybe_start_goal_verification(
                    int(msg.metadata.get("goal_turn_generation") or 0)
                )

    async def _stream_reply(msg: Msg, *, appshot_turn_owned: bool = False, on_enter=None):
        if appshot_turn_owned:
            # The scheduling done callback owns release, including cancellation
            # before this coroutine is first resumed.
            if on_enter is not None:
                on_enter()
            await _stream_reply_inner(msg)
        else:
            async with agent_turn_lock:
                plan = msg.metadata.get("wakeup_plan")
                remaining = wakeups.remaining(plan["id"], Path(agent.context.session_path).stem) if plan else 0
                if plan is not None and remaining <= 0:
                    raise asyncio.CancelledError("Scheduled check no longer belongs to this session")
                if on_enter is not None:
                    on_enter()
                if plan is None:
                    await _stream_reply_inner(msg)
                else:
                    token = wakeup_context.set({"plan": plan})
                    previous_timeout, previous_iterations = agent.turn_timeout_seconds, agent.max_iterations
                    agent.turn_timeout_seconds = min(previous_timeout or 300, 300, remaining)
                    agent.max_iterations = min(previous_iterations or 10, 10)
                    try:
                        await _stream_reply_inner(msg)
                    finally:
                        agent.turn_timeout_seconds, agent.max_iterations = previous_timeout, previous_iterations
                        wakeup_context.reset(token)

    catalog_tasks: dict[str, asyncio.Task] = {}

    async def _refresh_model_catalog(provider_id: str | None = None, *, force: bool = False) -> ModelCatalog:
        nonlocal catalog
        refreshed = await discover_model_catalog(provider_id=provider_id, force=force)
        _sync_current_context_budget(_window(), refreshed, current_model_key)
        if provider_id:
            entries = tuple(e for e in catalog.entries if e.provider_id != provider_id) + refreshed.entries
            errors = {k: v for k, v in catalog.errors.items() if k != provider_id}
            errors.update(refreshed.errors)
            refreshed = ModelCatalog(entries, errors, {**catalog.statuses, **refreshed.statuses})
        current_entry = catalog.resolve(current_model_key) or refreshed.resolve_persisted(current_model_key)
        if current_entry is not None and not refreshed.resolve(current_entry.key):
            refreshed = ModelCatalog((*refreshed.entries, replace(current_entry, source="selected")), refreshed.errors, refreshed.statuses)
        catalog = refreshed
        return catalog

    async def _refresh_provider(provider_id: str, force: bool = False) -> None:
        try:
            await _refresh_model_catalog(provider_id, force=force)
            await _send_model_info()
        except (ValueError, OSError):
            _send({"type": "error", "message": "Could not read provider configuration. Check local connection files."})

    async def _connect_provider(request: dict) -> None:
        nonlocal catalog
        request_id = str(request.get("request_id", ""))
        try:
            async def auth_progress(challenge):
                _send({"type": "connection_auth", "request_id": request_id, **challenge})
            provider_id, discovered = await connect_provider(
                str(request.get("route_id", "")), base_url=str(request.get("base_url", "")),
                api_key=str(request.pop("api_key", "")), api_key_env=str(request.get("api_key_env", "")),
                on_progress=auth_progress)
            error = discovered.errors.get(provider_id, "")
            catalog = ModelCatalog(tuple(e for e in catalog.entries if e.provider_id != provider_id) + discovered.entries,
                                   {**{k: v for k, v in catalog.errors.items() if k != provider_id}, **discovered.errors}, {**catalog.statuses, **discovered.statuses})
            await _send_model_info()
            _send({"type": "connection_result", "request_id": request_id, "provider_id": provider_id,
                   "error": "", "notice": error or "Connection saved. Select a model; chat access is checked on use."})
        except asyncio.CancelledError:
            _send({"type": "connection_result", "request_id": request_id, "error": "Connection cancelled."})
            raise
        except Exception as exc:
            # Only validation errors are suitable for display; never include filesystem/HTTP payloads.
            message = (str(exc) if isinstance(exc, ValueError) else "Device login timed out; try again."
                       if isinstance(exc, TimeoutError) else "Could not connect or save connection; current model unchanged.")
            _send({"type": "connection_result", "request_id": request_id, "error": message})
        finally:
            request.pop("api_key", None)

    def _send_model_result(result: dict, request_id: str) -> None:
        if request_id:
            _send({**result, "type": "model_selection_result",
                   "request_id": request_id, "model_key": current_model_key})
        else:
            _send(result)

    def _served_model() -> str:
        """The concrete model behind an alias such as claude-code's `sonnet`, once a request has shown it."""
        llm = _window().llm
        served = getattr(llm, "served_model", "")
        return served if isinstance(served, str) and served != llm.config.model else ""

    async def _send_model_info(*, refresh: bool = False):
        if refresh:
            await _refresh_model_catalog()
        served = _served_model()
        ctx, llm = _window()
        used = ctx.estimate_prompt_tokens()
        limit = ctx.max_prompt_tokens
        pct = (used / limit * 100) if limit > 0 else 0.0
        personas = [
            {"name": profile.name, "description": profile.description}
            for profile in selectable_prompt_profiles().values()
        ]
        _send({"type": "model_info", "model": llm.config.model,
               "model_key": current_model_key,
               "reasoning_effort": (llm.config.reasoning_effort if applies_reasoning_effort(
                   llm.config.provider, llm.config.model,
                   base_url=llm.config.base_url, reasoning_levels=llm.config.reasoning_levels,
               ) else None),
               "code_mode": agent.code_mode_for(ctx),
               "personas": personas,
               "models": [entry.to_event(current=entry.key == current_model_key)
                          for entry in catalog.entries],
               "provider_errors": catalog.errors,
               "providers": provider_menu_items(catalog),
               "connection_routes": connection_routes_event(),
               "recent_models": recent_models(),
               "total_tokens": ctx.total_tokens,
               "prompt_tokens": ctx.total_prompt_tokens,
               "completion_tokens": ctx.total_completion_tokens,
               "cache_hit_tokens": ctx.total_cache_hit_tokens,
               "cache_miss_tokens": ctx.total_cache_miss_tokens,
               "context_used": used,
               "context_pct": round(pct, 1),
               "context_limit": limit,
               "show_reasoning": ctx.show_reasoning,
               **({"usage_today": _usage_today()} if _usage_today() else {}),
               **({"served_model": served} if served else {})})

    def _usage_today() -> dict:
        """Today's tokens, cost and budget for the status line; empty when nothing is accounted."""
        ledger = installed_usage_ledger()
        if ledger is None:
            return {}
        try:
            day = ledger.day()
        except Exception:  # noqa: BLE001 - a status line must not fail the session
            return {}
        return {key: day[key] for key in ("tokens", "cost", "currency", "budget", "over_budget")}

    async def _send_history(*, replaces_tail: bool = False):
        from agent.runtime.message_source import message_source_ref
        from agent.ui.reasoning import legacy_reasoning_text, reasoning_display_fields
        hist = []
        gui_history = os.getenv("ASTRA_UI_SURFACE") == "gui"
        # The window's conversation, also while a chat's reply has borrowed agent.context.
        context = _window().context
        source_positions = {id(message): index for index, message in enumerate(context.messages)}
        history_mode = "bar" if bar_mode.active else "minimal" if minimal_mode.active else "local" if local_mode.active else "work"
        history_session = Path(context.session_path).stem if context.session_path else ""
        # The messages a client shows, by id(): a tool result goes after the last one before it.
        shown: dict[int, str] = {}
        for position, message in enumerate(visible_wakeup_history(context.messages)):
            if message.get("role") not in ("user", "assistant"):
                continue
            legacy_reasoning = legacy_reasoning_text(message) if gui_history else None
            if (message.get("_meta") or {}).get("type") == "reasoning_context" and not legacy_reasoning:
                continue
            item = {
                "id": f"{history_mode}:{history_session}:{position}",
                "role": "system" if message.get("provenance") in {"peer_message", "background_completion", "background_run"}
                else message["role"],
                "content": message_display_text(message.get("display_command", message.get("content", ""))),
            }
            provenance = message.get("provenance")
            if (personal_thread and message["role"] == "assistant" and isinstance(provenance, str)
                    and re.fullmatch(r"followup:[0-9a-f]{32}", provenance)):
                item["id"] = provenance
            elif message["role"] == "assistant" and isinstance(provenance, str) and re.fullmatch(r"job:[0-9a-f]{32}", provenance):
                item["run_id"] = provenance[4:]
            if legacy_reasoning:
                item.update(role="reasoning", content=legacy_reasoning)
            elif gui_history:
                item.update(reasoning_display_fields(message))
            raw_index = source_positions.get(id(message))
            if raw_index is not None:
                item["source_ref"] = message_source_ref(message, raw_index)
            timestamp = _valid_message_timestamp(message.get("timestamp"))
            if timestamp is not None:
                item["timestamp"] = timestamp
            hist.append(item)
            if item["content"].strip() or item.get("reasoning_content"):
                shown[id(message)] = item["id"]
        saved_results = []
        if _task_tracking_enabled() and task_store is not None and context.session_path:
            try:
                saved_results = await durable_io(task_store.recent_tool_results, context.session_scope)
            except Exception:
                logger.exception("could not restore saved tool details")
        results = history_tool_results(context.messages, saved_results, shown=shown, include_batches=gui_history)
        if bar_mode.active:
            results = [result for result in results if result["name"] not in BAR_SCENE_TOOL_NAMES or result["error"]]
        delegates = {}
        session_id = Path(context.session_path).stem if context.session_path else ""
        if context.session_path and history_mode == "work":
            from agent.ui.delegates import delegate_history
            store = SessionStore(context.session_path, branch_id=context.branch_id)
            restored_delegates = await durable_io(delegate_history, store)
            delegates = {item["process_id"]: item for item in restored_delegates}
            delegates.update({pid: item for pid, item in delegate_statuses.items()
                              if item.get("session_id") == context.session_scope
                              and (pid in delegates or item.get("status") in {"queued", "running", "idle"})})
        result_ids = [row["id"][9:] for row in hist if row["id"].startswith("followup:")]
        if result_ids:
            from agent.runtime.jobs.personal import restored
            from agent.runtime.jobs.store import JobStore
            unread = await durable_io(restored, JobStore(state_dir()), result_ids)
            for row in hist:
                if row["id"].startswith("followup:") and row["id"][9:] in unread:
                    row["unread"] = True
        _send({"type": "history", "session_id": session_id, "mode": history_mode, "messages": hist,
               **({"replaces_tail": True} if replaces_tail else {}),
               "branch_id": context.branch_id, "storage_scope": context.session_scope,
               "tool_results": results, "delegates": list(delegates.values())})
        if os.getenv("ASTRA_UI_SURFACE") == "gui":
            _send({"type": "response_versions", **ConversationBranches(context.session_path).state(branch_id=context.branch_id)})
        identity = _question_identity()
        question_broker.expire_other_sessions(identity["session_id"], identity["session_scope"])
        question_broker.recover_expired(identity["session_id"], identity["session_scope"])

    def _send_session_info(notice: str = ""):
        if bar_mode.active or minimal_mode.active or local_mode.active:
            return
        context = _window().context
        current = Path(context.session_path).stem if context.session_path else ""
        event = {"type": "session_info", "name": current, "branch_id": context.branch_id, "storage_scope": context.session_scope,
                 "messages": len(context.messages),
                 "workspace": context.workspace or conversation_folder.current_folder()}
        if notice:
            event["folder_notice"] = notice
        _send(event)

    def _send_mode_info() -> None:
        _send({
            "type": "mode_info",
            "mode": "bar" if bar_mode.active else ("minimal" if minimal_mode.active else ("local" if local_mode.active else "work")),
            "ephemeral": False,
            "bar_session": bar_mode.session_name if bar_mode.active else "",
            "minimal_session": minimal_mode.session_name if minimal_mode.active else "",
            "local_session": local_mode.session_name if local_mode.active else "",
            "memory_enabled": not bar_mode.active and not minimal_mode.active and not local_mode.active,
            "tools_enabled": not bar_mode.active and not minimal_mode.active and not local_mode.active,
            "learning_enabled": not bar_mode.active and not minimal_mode.active and not local_mode.active,
        })

    def _send_bar_session_list() -> None:
        current = bar_mode.session_name
        _send({
            "type": "bar_session_list",
            "sessions": [
                {
                    "name": name,
                    "messages": bar_session_msg_count(name),
                    "current": bool(current and name == current),
                }
                for name in list_bar_sessions()
            ],
        })

    def _send_minimal_session_list() -> None:
        current = minimal_mode.session_name
        _send({
            "type": "minimal_session_list",
            "sessions": [
                {
                    "name": name,
                    "messages": minimal_session_msg_count(name),
                    "current": bool(current and name == current),
                }
                for name in list_minimal_sessions()
            ],
        })

    def _send_local_mode_info() -> None:
        _send(local_mode.menu_event())

    def _send_bar_state(notice: str = "") -> None:
        _send({
            "type": "bar_state",
            "session": bar_mode.session_name,
            "drink": bar_mode.drink.to_event(),
            "ambiance": bar_mode.ambiance.to_event(),
            "lyra_glass": bar_mode.lyra_glass.to_event(),
            "shift": bar_mode.shift.to_event(),
            "output_mode": bar_mode.output_mode,
            "notice": notice,
        })

    session_list_revision = 0

    def _send_session_list(*, include_counts: bool = True) -> int:
        nonlocal session_list_revision
        if bar_mode.active or minimal_mode.active or local_mode.active:
            return session_list_revision
        session_list_revision += 1
        context = _window().context
        _send(_build_session_list_event(
            context.session_path,
            len(context.messages),
            include_counts=include_counts,
        ))
        return session_list_revision

    async def _hydrate_startup_session_counts(expected_revision: int) -> None:
        try:
            event = await asyncio.to_thread(
                _build_session_list_event,
                agent.context.session_path,
                len(agent.context.messages),
                include_counts=True,
            )
        except Exception:
            logger.exception("startup session count hydration failed")
            return
        # A user may switch/rename/delete a session while the background scan
        # is running. Never overwrite that newer list with the startup snapshot.
        if session_list_revision == expected_revision and not bar_mode.active and not minimal_mode.active and not local_mode.active:
            _send(event)

    # Send the minimum state needed for the first useful frame before scanning
    # hundreds of historical session files for sidebar message counts.
    restored = agent.context.load()
    if transfer and (not restored or transfer["branch_id"] != agent.context.branch_id):
        _send({"type": "error", "code": "move_expired", "message": "无法恢复原会话及分支。"})
        return 1
    startup_folder_notice = conversation_folder.apply_decision(agent.context, folder_decision)
    if transfer:
        try:
            conversation_move.verify_start(transfer, initial_session_path)
            if conversation_move.history_id(agent.context.messages) != transfer["history_id"]:
                raise ValueError("Restored messages differ from the original session")
            if not transfer.get("recover"):
                await agent.context.save_async()
            conversation_move.verify_start(transfer, initial_session_path, saved=True)
        except Exception as exc:
            _send({"type": "error", "code": "move_unconfirmed", "message": f"未能确认会话保存结果。{exc}"})
            return 1
    if restored:
        await durable_io(recover_tool_batch, agent.context, task_store)
    startup_profiler.mark("session_restore")
    await _send_model_info()
    _send_session_info(notice=startup_folder_notice)
    startup_profile_report = startup_profiler.finish("ready")
    from agent.runtime.runtime_identity import runtime_identity
    startup_profile_report["runtime"] = runtime_identity()
    agent.context.append_diagnostic({"type": "runtime_started", **runtime_identity()})

    # ── Startup dashboard ──
    def _send_startup_status(_statuses=None) -> None:
        from agent.runtime.skill_learning import LearnedSkills
        from agent.runtime.skill_provenance import automatic_names

        learning_mode = learning_store.mode()
        learned_count: int | None = None
        learning_error = ""
        try:
            learned_count = len(automatic_names(LearnedSkills(skill_store)._state()))
        except (OSError, ValueError, KeyError) as exc:
            # A damaged maintenance record must not prevent normal chat.
            # /learn reports the error; leave the original record for recovery.
            learning_error = str(exc)
        _send({"type": "startup_banner",
               "skills": len(skill_store.list()),
               "mcp": [{"name": s.name, "state": s.state, "tools": s.tools, "error": s.error}
                       for s in mcp_manager.statuses],
               "learning": {
                   "mode": learning_mode,
                   "auto": False,
                   "pending": 0,
                   "learned": learned_count,
                   "error": learning_error,
               },
               "tools": len(tools.tool_names),
               "model": agent.llm.config.model,
               "startup_profile": startup_profile_report})

    # The welcome screen remains mounted after its animation finishes, so
    # repeating the same state event updates MCP/tool counts in place.
    mcp_manager.set_status_listener(_send_startup_status)
    _send_startup_status()

    startup_session_revision = _send_session_list(include_counts=False)
    session_count_task = asyncio.create_task(
        _hydrate_startup_session_counts(startup_session_revision),
        name="startup-session-counts",
    )
    startup_tasks.add(session_count_task)
    session_count_task.add_done_callback(startup_tasks.discard)
    _send_working_memory()
    _send_mode_info()
    _send(consolidation.status_event())
    _send_bar_session_list()
    _send_minimal_session_list()
    _send_local_mode_info()
    if bar_mode.active:
        _send_bar_state()

    if os.getenv("ASTRA_UI_SURFACE") == "gui":
        await durable_io(ConversationBranches(agent.context.session_path).recover_interrupted)
    if restored:
        await _send_history()
    if approval_inbox is None:
        _send({"type": "approval_storage_unavailable",
               "message": "审批库无法打开，需要审批的操作不会执行。请检查审批库路径和读写权限，修复后重新启动后端。"})

    voice.report(force=True)
    _send_approval_tier()
    if os.getenv("ASTRA_UI_SURFACE") == "gui":
        _send({"type": "gui_ready", "workspace": str(Path(sandbox_workdir).resolve()),
               "session_id": Path(agent.context.session_path).stem,
               **({"move_id": transfer["move_id"]} if transfer else {})})

    channel_models = ChannelModels(lambda: catalog, lambda: current_model_key,
                                   channels=functools.partial(channel_manager_holder.get, "manager"))
    channel_router = AgentChannelRouter(agent, agent_turn_lock, sessions_dir(PROJECT_ROOT),
                                        admission=lambda: not restart.draining, model_for=channel_models.client,
                                        tasks=task_store, archive=archive_channel_message,
                                        on_weixin_message=remember_weixin_message,
                                        # At most one of the private modes is open at a time.
                                        work_settings=lambda: {**bar_mode.work_settings(),
                                                               **minimal_mode.work_settings(),
                                                               **local_mode.work_settings()})
    channel_router_holder["router"] = channel_router
    def _idle_write_conflict(exc: SessionWriteConflict, attribution: dict) -> None:
        if attribution.get("source") == "channel":
            logger.error("channel idle summary not saved: %s", exc)
        else:
            _send({"type": "error", "code": exc.code, "message": str(exc)})

    # Between turns: the desktop's conversation and each chat's, with how the ledger attributes them.
    idle_compactor = IdleCompactor(lambda: [(agent.context, {}), *(
        (context, {"source": "channel", "session": name}) for name, context in channel_router.parked_contexts())],
        on_write_conflict=_idle_write_conflict)

    async def release_channel_contexts() -> None:
        async with agent_turn_lock:
            # Cancel and drain a cached context's pending save before dropping its lease.
            await idle_compactor.close()
            channel_router.release_contexts()

    # The desktop's channel host takes WeChat over from other backends. Popped so nothing this
    # backend starts inherits the claim.
    channel_host = os.environ.pop("ASTRA_CHANNEL_HOST", "") == "1"
    followup_planner = None
    if channel_host and personal_thread:
        from agent.cli.followup_preferences import followup_route, load_followups_mode, load_reasoning
        from agent.runtime.followups.delivery import attach_note
        from agent.runtime.followups.planner import FollowupPlanner
        from agent.runtime.followups.store import FollowupStore

        followup_store = FollowupStore(state_dir())
        if load_followups_mode() == "off":
            try:
                await durable_io(followup_store.clear_disabled_copies, load_followups_mode)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Follow-up cleanup deferred until re-enable: %s", type(exc).__name__)
        agent.runtime_turn_context_provider = lambda: attach_note(followup_store)
        followup_planner = FollowupPlanner(followup_store, route=followup_route,
                                          mode=load_followups_mode, reasoning=load_reasoning)
    if channel_host:
        # WeChat and QQ turns run here, and they send files back.
        from agent.runtime.followups.stops import legacy_jobs_note

        agent.transient_tool_guidance = functools.partial(legacy_jobs_note, state_dir())
        agent.tools.add_core_tools({"channel_send_file"})
    channel_manager = ChannelManager(load_channels_config(), channel_router.handle, channel_host=channel_host,
                                     settings=functools.partial(load_channels_config, strict=True),
                                     on_weixin_release=release_channel_contexts)
    channel_manager_holder["manager"] = channel_manager
    weixin_commands = WeixinCommands(lambda: channel_manager_holder.get("manager"), _send,
                                     models=channel_models)
    # The QQ reverse-WebSocket port is a process-wide resource, while the CLI
    # backend itself is intentionally multi-instance. If another backend owns
    # the channel, keep this CLI useful and leave only that optional adapter
    # disabled in this process.
    await _start_channel_manager(channel_manager)
    weixin_commands.send_status()

    def _idle_personal() -> AgentChannelRouter.WindowView | None:
        if (not personal_thread or active_channel.get() or _turn_busy() or launching["messages"]
                or restart.draining or _response_regenerating or bar_mode.active or minimal_mode.active
                or local_mode.active or Path(agent.context.session_path).stem != "personal"
                or agent.context.session_write_conflicted or not _response_head_current(notify=False)):
            return None
        return _window()

    # The background host also runs scheduled jobs and pushes their results to the desktop and WeChat.
    # When it holds the personal thread, every result is written into that conversation too.
    jobs_host = JobsHost(state_dir(), desktop=_send, weixin=weixin_job_push(channel_manager, channel_router),
                         thread=thread_recorder(agent, agent_turn_lock, _send) if personal_thread else None,
                         idle_personal=_idle_personal if personal_thread else None,
                         ).start() if channel_host else None

    def _schedule_openai_warmup(*, delay: float = 0.25) -> None:
        provider = getattr(agent.llm, "provider", None)
        warmup = getattr(provider, "warmup_in_background", None)
        if not callable(warmup) or getattr(agent.llm.config, "connection_required", False):
            return
        if delay <= 0:
            try:
                warmup()
            except Exception:
                logger.debug("immediate openai warmup schedule failed", exc_info=True)
            return

        async def _delayed_warmup() -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            current_provider = getattr(agent.llm, "provider", None)
            current_warmup = getattr(current_provider, "warmup_in_background", None)
            if callable(current_warmup) and not getattr(agent.llm.config, "connection_required", False):
                try:
                    current_warmup()
                except Exception:
                    logger.debug("delayed openai warmup schedule failed", exc_info=True)

        warmup_task = asyncio.create_task(_delayed_warmup(), name="startup-openai-warmup")
        startup_tasks.add(warmup_task)
        warmup_task.add_done_callback(startup_tasks.discard)

    _schedule_openai_warmup(delay=0.25)

    active_task: asyncio.Task | None = None
    active_task_id = ""
    active_request_id = ""
    active_task_persisted = False
    active_wakeup = False
    goal_turn_generation = 0
    _reply_done = False  # True once {"type": "done"} is sent; post-processing may still run
    _response_regenerating = False
    # Messages sent into a running turn as steering: (its request id, message, text).
    steering_inputs: list[tuple[str, Msg, str, bool]] = []
    # Accepted messages that still wait for a turn of their own, oldest first.
    waiting_inputs: list[tuple[Msg, str, dict | None, bool]] = []

    def _not_run(msg: Msg, reason: str) -> None:
        sid = msg.metadata.get("submission_id")
        if sid and sid in gui_submissions.records:
            _send({**gui_submissions.finish(sid, False), "reason": reason})
        else:
            _send({"type": "error", "code": "message_not_run", "message": reason})

    def _settle_steering(request_id: str, *, cancelled: bool) -> None:
        """A turn has ended: steering its model never saw waits for a turn of its own.

        A turn reads steering only when an iteration starts, so a message sent
        while the final answer streams would otherwise get no answer and no
        saved record. Stopping a turn also drops what waits behind it.
        """
        undelivered = agent.take_undelivered_steering(request_id)
        sent = [item for item in steering_inputs if item[0] == request_id]
        steering_inputs[:] = [item for item in steering_inputs if item[0] != request_id]
        late = [(msg, text, None, original) for _, msg, text, original in sent if text in undelivered]
        if not cancelled:
            waiting_inputs.extend(late)
            return
        for msg, _, _, _ in [*late, *waiting_inputs]:
            _not_run(msg, "回复已停止，这条消息没有交给 Astra；需要时请重新发送。")
        waiting_inputs.clear()

    def _start_waiting_input() -> None:
        # Called as a turn ends, with no await before the next starts, so no
        # message, wakeup or restart can come between them.
        while waiting_inputs:
            msg, text, resume_task, original = waiting_inputs.pop(0)
            if _start_message(msg, text, resume_task=resume_task, original_input=original):
                return
            _not_run(msg, "这条消息没能开始新的一轮；请重新发送。")

    async def _stop_wakeup_turn() -> None:
        # A tool inside this turn may stop repetition without awaiting its own parent.
        if (wakeup_context.get() is None and active_wakeup
                and active_task is not None and not active_task.done()):
            active_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await active_task

    def _response_head_current(*, notify: bool = True) -> bool:
        try:
            context = _window().context
            if os.getenv("ASTRA_UI_SURFACE") != "gui":
                from agent.runtime.conversation_branches import branch_state_absent
                if not context.session_path or (context.branch_id == "main" and branch_state_absent(context.session_path)):
                    return True
            selected, _ = ConversationBranches(context.session_path).resolve()
            if selected == context.branch_id:
                return True
        except Exception:
            logger.exception("could not verify the selected conversation branch")
        if notify:
            _send({"type": "error", "message": "Conversation selection could not be verified. Reopen this session before sending more messages."})
        return False

    launching = {"messages": 0}

    recent_chat_notice = {"shown": False}

    async def _recent_chat_notice() -> None:
        """Say once, when the person first speaks in the personal conversation, that WeChat and it see each other."""
        if recent_chat_notice["shown"] or not await durable_io(recent_chat_notice_due):
            return
        recent_chat_notice["shown"] = True
        _send({"type": "memory_notice", "event": "wiki_command", "message": RECENT_CHAT_NOTICE})
        try:
            await durable_io(save_recent_chat_noticed)
        except OSError as exc:
            logger.warning("recent chat notice could not be recorded: %s", type(exc).__name__)

    async def _launch_message(msg: Msg, input_text: str, resume_task: dict | None = None, *,
                              human_text: str | None = None, original_input: bool = False) -> bool:
        # Launching awaits before the turn starts; a background wake started meanwhile
        # would turn this message into steering for an automatic turn.
        nonlocal latest_submission
        launching["messages"] += 1
        try:
            if original_input:
                latest_submission = msg.metadata.get("submission_id", "")
            accepted = await _launch_message_now(msg, input_text, resume_task, original_input=original_input)
            if accepted and original_input:
                question_broker.expire_move()
            if accepted and msg.sender == "user" and human_text is not None:
                remember_human_message(_window().context, human_text, original_input=original_input)
            return accepted
        finally:
            launching["messages"] -= 1

    async def _launch_message_now(msg: Msg, input_text: str, resume_task: dict | None = None, *,
                                  original_input: bool = False) -> bool:
        nonlocal active_task, active_task_id, goal_turn_generation, _reply_done
        if _response_regenerating or not _response_head_current():
            return False
        if restart.draining:
            _send({"type": "restart_status", "state": restart.state, "request_id": restart.request_id,
                   "message": "Restart is pending. Use /restart cancel before starting more work."})
            return False
        if active_wakeup and active_task is not None and not active_task.done():
            _wakeup_event(wakeups.cancel("user_interrupted"), "Wakeup stopped for your new request.")
            await _stop_wakeup_turn()
        if appshot_admission.reserved:
            return False
        await _cancel_goal_verifications(exclude=asyncio.current_task())
        if appshot_admission.reserved:
            return False
        while True:
            if waiting_inputs:
                # Earlier messages still wait for their own turns; this one goes after them.
                waiting_inputs.append((msg, input_text, resume_task, original_input))
                return True
            if active_task is None or active_task.done():
                break
            if not _reply_done:
                # Auto-steering: user typed while the agent is working.
                # Inject as a mid-run correction instead of rejecting.
                if agent.queue_steering(input_text, request_id=active_request_id):
                    steering_inputs.append((active_request_id, msg, input_text, original_input))
                voice.stop()
                _send({"type": "steering", "message": f"Steering injected into running task {active_task_id}.", "text": input_text})
                return True
            finishing = active_task
            with suppress(asyncio.CancelledError, Exception):
                await finishing
            # The finished turn may have started the turn of a message sent before this one.
        active_task = None
        active_task_id = ""

        # A user request cancels manual skill maintenance. This
        # also releases the shared LLM request slot immediately.
        await _cancel_manual_reviews()

        if appshot_admission.reserved:
            return False
        if (resume_task is None and _task_tracking_enabled() and task_store is not None
                and all(block.type == "text" for block in msg.content)):
            from agent.runtime.task_resume import budget_resume_candidate, resume_prompt
            session_id = _window().context.session_scope
            path = _window().context.session_path
            candidate = await durable_io(budget_resume_candidate, task_store, session_id, input_text, session_path=path)
            if candidate is not None:
                # The task may have moved between finding it and claiming it.
                with suppress(TaskSessionMismatch):
                    resume_task = await durable_io(task_store.prepare_resume, candidate["id"],
                                                   session_id=session_id, session_path=path)
            if resume_task is not None:
                msg = Msg(sender="user", role="user",
                          content=build_user_message_content(resume_prompt(resume_task)),
                          metadata=dict(msg.metadata))
                input_text = resume_task["input_text"]
                _send({"type": "tool_result", "name": "resume",
                       "output": f"Resuming task {resume_task['id']} from its iteration checkpoint.",
                       "error": "", "code": ""})
        return _start_message(msg, input_text, resume_task=resume_task, original_input=original_input)

    def _start_message(msg: Msg, input_text: str, resume_task: dict | None = None, *, appshot_turn_owned: bool = False,
                       original_input: bool = False, turn: auto_authorization.ReviewTurn | None = None) -> bool:
        nonlocal active_task, active_task_id, active_request_id, active_task_persisted, active_wakeup, goal_turn_generation, _reply_done
        if _response_regenerating or not _response_head_current():
            return False
        active_wakeup = msg.metadata.get("source") == "session_wakeup"
        if _window().llm.config.connection_required:
            sid = msg.metadata.get("submission_id")
            if sid in gui_submissions.records:
                gui_submissions.refuse(sid, "model_not_connected", "还没有连接模型，连接后再发送。")
            else:
                _send({"type": "error", "message": "Use /connect and select a model before sending a message."})
            _send({"type": "done"})
            return False
        if appshot_turn_owned and active_task is not None and not active_task.done():
            return False
        if msg.metadata.get("source") != "user_question_answer":
            for question_id in question_broker.queued_request_ids:
                if agent.user_question_answer_consumed(question_id):
                    question_broker.acknowledge_answer(question_id)
            question_broker.supersede("Question expired because a new task replaced its original request.")
            agent.clear_user_question_answers()
            question_followups.clear()
        request_id = msg.metadata.get("request_id") or msg.id
        active_task_persisted = _task_tracking_enabled()
        persisted = active_task_persisted and task_store is not None
        active_task_id = str(resume_task["id"] if resume_task is not None else request_id)
        active_request_id = str(request_id)
        goal_turn_generation += 1
        _reply_done = False
        agent_holder["question_task_id"] = active_task_id
        msg.metadata["request_id"] = str(request_id)
        msg.metadata["goal_turn_generation"] = goal_turn_generation
        # Retries and checkpoint continuations can replay input from a different
        # project. Keep that input in the conversation without recertifying it.
        if not original_input or resume_task is not None:
            msg.metadata["skip_skill_evidence"] = True
        entered = False
        stopped = False

        async def return_peer_mail(error: str = "") -> None:
            """The turn ended before the conversation got its request."""
            by_user = work_turn.get("stopped") in {str(request_id), active_task_id}
            await _report_peer_work(msg, turn_stopped(cancelled=not error, by_user=by_user, out_of_time=False, error=error,
                                                      stop_reason=""), len(agent.context.messages), [], failed=bool(error))

        async def start_and_stream() -> None:
            nonlocal active_task_id, _reply_done, entered, stopped
            interactive = original_input or (msg.sender == "user" and not msg.metadata.get("goal_round"))
            interactive_turn.set(interactive)
            entered = True
            # This runs before the turn waits for the agent, which a chat's reply may hold meanwhile.
            window_context, window_llm = _window()
            context_path = window_context.session_path
            origin = turn or auto_authorization.ReviewTurn("person" if interactive else "other")
            origin.scope = (context_path, window_context.branch_id) if context_path else None
            auto_authorization.review_turn.set(origin)
            with profile_request(str(request_id)), usage_context(
                    source="chat", session=Path(context_path).stem if context_path else ""):
                run = resume_task
                streaming = False

                def create_run() -> None:
                    nonlocal run
                    assert task_store is not None
                    run = task_store.start_run(
                        str(request_id), input_text,
                        session_id=window_context.session_scope,
                        session_path=window_context.session_path,
                        model=window_llm.config.model,
                        source="desktop" if os.getenv("ASTRA_UI_SURFACE") == "gui" else "terminal",
                    )

                try:
                    if persisted and run is None:
                        await durable_io(create_run)
                    if run is None:
                        run = {"id": str(request_id), "status": "running", "input_text": input_text}
                    active_task_id = str(run["id"])
                    agent_holder["question_task_id"] = active_task_id
                    msg.metadata.pop("task_id", None)
                    if not bar_mode.active and not local_mode.active:
                        msg.metadata["task_id"] = active_task_id
                    if not (bar_mode.active or local_mode.active or minimal_mode.active):
                        work_turn.update(task_id=active_task_id, session=window_context.session_scope, cancel_plan="")
                    if not bar_mode.active:
                        msg.metadata["runtime_task_id"] = active_task_id
                        _send({"type": "task_started", "task": run})
                    def enter_stream() -> None:
                        nonlocal streaming
                        streaming = True

                    place = _window_turn_place(window_context, original_input=original_input)
                    move = None
                    submission = msg.metadata.get("submission_id")
                    if (movable and persisted and original_input and submission and resume_task is None
                            and not personal_thread and not channel_host and not msg.metadata.get("source")
                            and msg.sender == "user" and not msg.metadata.get("goal_round")
                            and not msg.metadata.get("command_workflow") and not active_channel.get()):
                        branch = window_context.branch_id
                        owner = active_task_id
                        owning_task = asyncio.current_task()

                        def current_turn() -> bool:
                            return (not (bar_mode.active or minimal_mode.active or local_mode.active or restart.draining
                                         or active_channel.get() or _response_regenerating or waiting_inputs or steering_inputs)
                                    and agent.context is window_context and window_context.session_path == context_path
                                    and window_context.branch_id == branch and owner == active_task_id
                                    and latest_submission == submission and active_task is owning_task
                                    and owning_task is not None and not owning_task.cancelling()
                                    and _response_head_current(notify=False))

                        if current_turn():
                            try:
                                source = conversation_move.Directory.read(conversation_folder.current_folder())
                                move = conversation_move.MoveTurn(Path(context_path), branch, owner, submission, source, current_turn)
                            except ValueError:
                                pass  # The turn still works without a transferable folder.
                    token = conversation_move.active_move.set(move)
                    try:
                        if place:
                            await _recent_chat_notice()
                        with followup_turn(place):
                            await _stream_reply(msg, appshot_turn_owned=appshot_turn_owned, on_enter=enter_stream)
                        if move and move.completed and _event_writer is not None:
                            try:
                                event = await durable_io(move.finish)
                            except (OSError, ValueError):
                                _send({"type": "error", "code": "move_expired", "message": "目录或会话已变化，未移动。请重新选择。"})
                            else:
                                if event and move.current():
                                    await _event_writer.send_async(event, private=True)
                    finally:
                        conversation_move.active_move.reset(token)
                except (asyncio.CancelledError, Exception) as exc:
                    if streaming:
                        raise
                    cancelled = isinstance(exc, asyncio.CancelledError)
                    stopped = cancelled
                    _failed_wakeup_start(msg.metadata.get("wakeup_plan"))
                    await return_peer_mail("" if cancelled else type(exc).__name__)
                    if persisted and run is not None and task_store is not None:
                        if cancelled:
                            await durable_io(task_store.request_cancel, str(run["id"]))
                        await durable_io(task_store.finish_run, str(run["id"]),
                                         "cancelled" if cancelled else "failed",
                                         "Cancelled before model execution" if cancelled else type(exc).__name__)
                        task = await durable_io(task_store.get_task, str(run["id"]))
                        _send({"type": "task_status", "task": task})
                    _reply_done = True
                    _send({"type": "error", "code": "cancelled" if cancelled else "task_start_failed",
                           "message": "Cancelled before model execution." if cancelled else "Task could not be started."})
                    _send({"type": "done"})
                    if not cancelled:
                        logger.exception("task start failed")

        async def run_turn() -> None:
            nonlocal stopped
            try:
                await start_and_stream()
            except asyncio.CancelledError:
                stopped = True
                raise
            finally:
                if turn is not None:
                    turn.handoff = None  # a subagent that goes on after this turn no longer has the task behind it
                _settle_steering(str(request_id), cancelled=stopped)
                if not stopped:
                    _start_waiting_input()

        def cancelled_before_start(task: asyncio.Task) -> None:
            nonlocal _reply_done
            if task.cancelled() and not entered:
                _failed_wakeup_start(msg.metadata.get("wakeup_plan"))
                _reply_done = True
                _send({"type": "error", "code": "cancelled", "message": "Cancelled before model execution."})
                _send({"type": "done"})
                _settle_steering(str(request_id), cancelled=True)
                if msg.metadata.get("peer_mail"):
                    returning = asyncio.create_task(return_peer_mail())
                    startup_tasks.add(returning)
                    returning.add_done_callback(startup_tasks.discard)

        coroutine = run_turn()
        if appshot_turn_owned:
            active_task = schedule_reserved_turn(coroutine, agent_turn_lock, name=f"task-{active_task_id}")
        else:
            active_task = asyncio.create_task(coroutine, name=f"task-{active_task_id}")
        active_task.add_done_callback(cancelled_before_start)
        return True

    from agent.cli.appshot_admission import AppshotAdmission, prepare_appshot_message, schedule_reserved_turn

    async def _prepare_appshot(msg):
        await _cancel_goal_verifications(exclude=asyncio.current_task())
        await _cancel_manual_reviews()
        # The turn's own place is only set once it starts. Read here, for the preview and the turn alike.
        place = _window_turn_place(agent.context, original_input=True)
        if place:
            msg.metadata["recent_chat"] = (await recent_chat(place),)
        return await prepare_appshot_message(agent, msg)

    def _launch_appshot(msg: Msg, text: str) -> bool:
        nonlocal latest_submission
        accepted = _start_message(msg, text, appshot_turn_owned=True, original_input=True)
        if accepted:
            latest_submission = msg.metadata["submission_id"]
            remember_human_message(_window().context, text, original_input=True)
        return accepted

    appshot_admission = AppshotAdmission(
        lock=agent_turn_lock,
        busy=lambda: restart.draining or (active_task is not None and not active_task.done()),
        context=lambda: agent.context,
        prepare=_prepare_appshot,
        launch=_launch_appshot,
        send=_send,
    )

    async def _question_answer_tick() -> None:
        # Never inject a previous task's answer into an unrelated active turn.
        if (active_channel.get() or restart.draining or appshot_admission.reserved
                or agent.llm.config.connection_required):
            return
        identity = _question_identity()
        busy = active_task is not None and not active_task.done() and not _reply_done
        if agent_turn_lock.locked() and not busy:
            return
        question_broker.expire_other_sessions(identity["session_id"], identity["session_scope"])
        answer = question_broker.next_answer(session_id=identity["session_id"], session_scope=identity["session_scope"],
                                              task_id=active_task_id, busy=busy)
        if answer is None:
            return
        text = (QUESTION_ANSWER_PREFIX + "Apply this answer to the original request "
                "identified below. It does not grant risky-tool approval.\n" + json.dumps(answer, ensure_ascii=False))
        msg = Msg(sender="user", role="user", content=build_user_message_content(text),
                  metadata={"source": "user_question_answer", "question_request_id": answer["request_id"],
                            "question_task_id": answer.get("task_id", "")})
        if agent.user_question_answer_consumed(answer["request_id"]):
            question_broker.acknowledge_answer(answer["request_id"])
            agent.remove_user_question_answer(answer["request_id"])
            question_followups.discard(answer["request_id"])
        elif answer["request_id"] in question_followups:
            if not busy:
                question_broker.supersede("Answer delivery expired before session persistence; please answer again.")
                question_followups.discard(answer["request_id"])
        elif busy:
            agent.queue_user_question_answer(answer["request_id"], text,
                                             session_scope=answer.get("session_scope", ""), task_id=answer.get("task_id", ""))
        else:
            # A final model response may end before the inbox is drained. Start
            # one follow-up instead of acknowledging transient steering early.
            agent.remove_user_question_answer(answer["request_id"])
            if await _launch_message(msg, text):
                question_followups.add(answer["request_id"])

    background_clock = {"checked": 0.0}

    def _background_turn_allowed() -> bool:
        # Starting either kind of background turn would supersede a pending question
        # or an answer still waiting to reach the conversation that asked for it.
        return bool(agent.context.session_scope) and not (
            _turn_busy() or launching["messages"] or _response_regenerating or restart.draining
            or active_channel.get() or bar_mode.active or minimal_mode.active or local_mode.active
            or agent.llm.config.connection_required or question_broker.pending_count
            or question_broker.queued_request_ids
        )

    async def _background_tick() -> None:
        """Start a turn for background work that ended after the agent answered."""
        session = agent.context.session_scope
        if not _background_turn_allowed():
            # A busy turn takes what ends meanwhile at its next step; the wait restarts after it.
            completions.ready(False)
            return
        now = time.monotonic()
        if now - background_clock["checked"] < 0.5:
            return
        background_clock["checked"] = now
        waiting = [*completions.pending(session), *delegate_mailbox.undelivered(session)]
        if delegate_mailbox.lead_waiting(session):
            waiting.append("队友来信")
        if not completions.ready(bool(waiting)):
            if waiting and completions.limited and not completions.limit_notified:
                completions.limit_notified = True
                _send({"type": "background_wakeup", "state": "limited", "message": (
                    f"后台任务完成，但已连续自动继续 {completions.wake_limit} 次；"
                    "结果会在你下一条消息时交给 Astra。")})
            return
        if not _response_head_current():
            background_clock["checked"] = now + 30  # the error above is not repeated every tick
            return
        notices = [notice for notice, _ in completions.drain(session)]
        envelopes = delegate_mailbox.drain_session(session)
        if not notices and not envelopes:
            return
        display = wake_display(waiting)
        msg = Msg(sender="scheduler", role="user", content=build_user_message_content(wake_prompt([*notices, *envelopes])),
                  metadata={"source": "background_completion", "display_command": display})
        if _start_message(msg, display):
            completions.started_turn()
            _send({"type": "background_wakeup", "state": "started", "message": display})
        else:
            logger.warning("background completion turn could not start; %d result(s) dropped",
                           len(notices) + len(envelopes))

    async def _lifecycle_tick() -> None:
        failing: set[str] = set()

        @contextmanager
        def step(name: str):
            # One broken store must not stop independent timers. Report the
            # first failure per outage, without recording private payloads.
            try:
                yield
            except Exception as exc:
                if name not in failing:
                    logger.warning("Lifecycle step %s failed (%s)", name, type(exc).__name__)
                    failing.add(name)
            else:
                failing.discard(name)

        while True:
            busy = True
            with step("restart"):
                busy = _turn_busy()
                event = restart.advance(busy=busy, session=Path(agent.context.session_path).stem)
                if event is not None:
                    _send(event)
            with step("wakeup"):
                previous = wakeups.status()
                # A channel turn temporarily borrows agent.context under the same lock.
                # Only an idle context is authoritative for a Work session switch.
                session = (previous.get("session", "") if agent_turn_lock.locked()
                           else Path(agent.context.session_path).stem)
                plan = wakeups.claim(session=session, busy=busy or restart.draining)
                if plan is None:
                    current = wakeups.status()
                    if previous["state"] != current["state"]:
                        await _stop_wakeup_turn()
                        _wakeup_event(current, f"Session wakeup stopped: {current['state']}.")
                else:
                    started = False
                    try:
                        text = wakeup_prompt(plan)
                        msg = Msg(sender="scheduler", role="user", content=build_user_message_content(text),
                                  metadata={"source": "session_wakeup", "wakeup_plan": plan})
                        started = _start_message(msg, plan["prompt"])
                    finally:
                        if not started:
                            _failed_wakeup_start(plan)
            with step("questions"):
                await _question_answer_tick()
            if peer_link is not None:
                with step("peers"):
                    await _peer_tick()
            with step("background"):
                await _background_tick()
            with step("consolidation"):
                consolidation.tick(busy=busy)
            with step("wiki"):
                wiki.tick(busy=busy or restart.draining)
            with step("skill_reviews"):
                skill_reviews.tick(busy=busy or restart.draining)
            if followup_planner is not None:
                with step("followups"):
                    await followup_planner.tick(busy or restart.draining)
            with step("idle_compaction"):
                # A chat's turn may have started since, borrowing agent.context.
                idle_compactor.tick(busy=_turn_busy() or restart.draining)
            with step("weixin"):
                weixin_commands.tick()
            if browser_lifecycle is not None:
                with step("browser"):
                    await _browser_handover_tick()
            await asyncio.sleep(0.25)

    def _turn_busy(*, include_reviews: bool = True) -> bool:
        return (agent_turn_lock.locked() or appshot_admission.reserved or bool(delivery_actions)
                or (active_task is not None and not active_task.done())
                or any(not task.done() for task in goal_tasks)
                or (include_reviews and any(not task.done() for task in manual_reviews)))

    def _history_busy() -> bool:
        return bool(_turn_busy(include_reviews=False) or launching["messages"] or waiting_inputs)

    def _reply_in_progress() -> bool:
        return active_task is not None and not active_task.done() and not _reply_done

    async def _response_changed() -> None:
        question_broker.supersede("Question expired because the reply version changed.")
        question_followups.clear()
        agent_holder["question_task_id"] = ""
        # The selected head already changed. Finish/release an older inbox read
        # before rebinding; a failed directory refresh cannot undo publication.
        try:
            async with peer_lock:
                await _peer_sync_locked()
        except Exception:
            logger.exception("could not refresh conversation branch mailbox")
        await _send_history(replaces_tail=True)
        await _send_model_info()
        _send_session_info()
        _send_session_list()
        _send_working_memory()

    response_versions = ResponseVersions(agent, _send, _response_changed)
    response_receipts: dict[str, tuple[str, dict | None]] = {}
    rewind_receipts: dict[str, tuple[str, dict]] = {}

    async def _response_guard() -> None:
        if restart.draining or _turn_busy():
            raise ValueError("Finish or stop the current work before changing reply versions.")
        if (creating_approvals or pending_tool_approvals or any(not item.done() for item in approval_resolutions.values())
                or question_broker.pending_count or question_broker.queued_request_ids
                or wakeups.status()["state"] in {"scheduled", "running"}):
            raise ValueError("Resolve pending questions, approvals and scheduled work before changing reply versions.")
        # A retained teammate/process can still write or deliver a report after
        # the main answer. Wait for it to stop before changing its parent context.
        processes = await durable_io(process_manager.list, include_completed=False)
        delegates = await durable_io(delegate_mailbox.manager.list, include_completed=False)
        if processes or delegates or any(item.get("status") in {"queued", "running", "idle"}
                                        for item in delegate_statuses.values()):
            raise ValueError("Stop active processes and teammates before changing reply versions.")
        # A finished run may still owe its report to this exact branch. Switching
        # heads or rewinding the parent must not strand it on an inactive version.
        if not (bar_mode.active or minimal_mode.active or local_mode.active):
            context = _window().context
            mailbox = delegate_mailbox.store
            if (_has_background_work(context.session_scope)
                    or (mailbox is not None and await durable_io(
                        mailbox.has_pending_report, context.session_scope, context.session_path))):
                raise ValueError("Ask for the pending background results before changing reply versions.")
        if peer_link is not None:
            async with peer_lock:
                await _peer_sync_locked()
                if (await durable_io(peer_link.tasks) or await durable_io(peer_link.has_mail)):
                    raise ValueError("Finish peer tasks and read pending replies before changing reply versions.")
        if _turn_busy():
            raise ValueError("The conversation became busy; try again after it finishes.")

    async def _rewind(command: dict) -> None:
        nonlocal latest_user_request
        rid = command.get("request_id")
        action = command.get("action")
        if not isinstance(rid, str) or not 0 < len(rid) <= 128 or action not in ("list", "read", "switch", "submit"):
            _send({"type": "rewind_result", "request_id": "", "error": "Invalid rewind request."})
            return
        reply: dict[str, Any] = {"type": "rewind_result", "request_id": rid}
        mutation = action in ("switch", "submit")
        digest = hashlib.sha256(json.dumps(command, sort_keys=True).encode()).hexdigest() if mutation else ""
        if rid in rewind_receipts:
            old, saved = rewind_receipts[rid]
            _send(saved if old == digest else {**reply, "error": "Request ID already used."})
            return
        try:
            if _reply_done and active_task is not None and not _response_regenerating:
                with suppress(asyncio.CancelledError, Exception):
                    await active_task
            if mutation:
                await _response_guard()
            if _turn_busy() or restart.draining or waiting_inputs:
                raise ValueError("Finish the current turn before rewinding.")
            async with agent_turn_lock:
                context = agent.context
                mode = "bar" if bar_mode.active else "minimal" if minimal_mode.active else "local" if local_mode.active else "work"
                session = Path(context.session_path).stem
                if (session != command.get("session_id") or mode != command.get("mode") or
                        context.branch_id != command.get("branch_id") or _window().context is not context):
                    raise ValueError("Conversation changed. Open rewind again.")
                branches = response_versions.branches
                if action == "list":
                    reply["page"] = await durable_io(branches.rewind_page, context.branch_id,
                                                     before=command.get("before"), revision=command.get("revision"))
                else:
                    identity = response_versions._identity(command)
                    ref = command.get("source_ref")
                    if action == "switch":
                        await response_versions.rewind_select(command, fork=False)
                    elif not isinstance(ref, dict):
                        raise ValueError("Choose a prompt from the rewind list.")
                    elif action == "read":
                        _, _, reply["text"] = await durable_io(branches.rewind_source, ref, **identity)
                    else:
                        text = command.get("text")
                        if not isinstance(text, str) or not text.strip():
                            raise ValueError("Enter a prompt to send.")
                        if type(command.get("fork")) is not bool:
                            raise ValueError("Choose whether to send here or start a fork.")
                        if agent.llm.config.connection_required:
                            raise ValueError("Connect a model before sending a prompt.")
                        if command.get("fork") is True:
                            await response_versions.rewind_select(command, fork=True)
                        else:
                            await response_versions.rewind_here(command)
                            latest_human_messages.pop((context.session_path, context.branch_id), None)
                        completions.user_turn()
                        note_interaction(state_dir())
                        latest_user_request = text[:8000]
                        msg = Msg(sender="user", role="user", content=[ContentBlock.text(text)], metadata={"request_id": rid})
                        # This is a new turn at the selected prompt, even if its text looks like
                        # a request to resume a budget-limited task from the old continuation.
                        if not _start_message(msg, text, original_input=True):
                            raise ValueError("History was rewound, but the prompt could not start. Reopen the conversation before sending.")
                        remember_human_message(context, text, original_input=True)
                reply.update(session_id=session, mode=mode, branch_id=agent.context.branch_id)
        except Exception as exc:
            reply["error"] = str(exc)
        if mutation:
            rewind_receipts[rid] = (digest, reply)
            if len(rewind_receipts) > 256:
                rewind_receipts.pop(next(iter(rewind_receipts)))
        _send(reply)

    async def _response_operation(command: dict) -> None:
        nonlocal active_task, active_task_id, active_task_persisted, _reply_done, _response_regenerating
        request_id = command.get("request_id")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            _send({"type": "response_operation_result", "request_id": "", "error": "Invalid request identity"})
            return
        payload = json.dumps(command, sort_keys=True)
        if request_id in response_receipts:
            previous, stored = response_receipts[request_id]
            if previous != payload:
                _send({"type": "response_operation_result", "request_id": request_id, "error": "Request identity was reused"})
            elif stored is not None:
                _send(stored)
            return
        response_receipts[request_id] = (payload, None)

        def receipt(error: str = "") -> None:
            result = {"type": "response_operation_result", "request_id": request_id, "error": error}
            response_receipts[request_id] = (payload, result)
            _send(result)
            if len(response_receipts) > 256:
                for old_id, (_, old_result) in list(response_receipts.items()):
                    if old_result is not None and old_id != request_id:
                        response_receipts.pop(old_id)
                        break

        try:
            if _reply_done and active_task is not None and not _response_regenerating:
                with suppress(asyncio.CancelledError, Exception):
                    await active_task
            await _response_guard()
            response_versions._identity(command)
            if command["type"] == "response_select":
                async with agent_turn_lock:
                    await response_versions.select(command)
                receipt()
                return
            if agent.llm.config.connection_required:
                raise ValueError("Connect a model before regenerating a reply.")
        except Exception as exc:
            receipt(str(exc))
            return

        _response_regenerating = True
        _reply_done = False
        active_task_id = request_id
        active_task_persisted = False
        _send({"type": "task_started", "task": {"id": request_id, "status": "running", "input_text": "Regenerate reply"}})
        entered = False

        async def generate() -> None:
            nonlocal _response_regenerating, _reply_done, entered
            entered = True
            outcome, error = "completed", ""
            try:
                async with agent_turn_lock:
                    await response_versions.regenerate(command)
            except asyncio.CancelledError:
                outcome, error = "cancelled", "Regeneration cancelled. The previous reply is still selected."
            except Exception as exc:
                outcome, error = "failed", str(exc)
                logger.exception("response regeneration failed")
            finally:
                _response_regenerating = False
                _reply_done = True
                _send({"type": "task_status", "task": {"id": request_id, "status": outcome}})
                receipt(error)

        def before_start(task: asyncio.Task) -> None:
            nonlocal _response_regenerating, _reply_done
            if task.cancelled() and not entered:
                _response_regenerating = False
                _reply_done = True
                _send({"type": "task_status", "task": {"id": request_id, "status": "cancelled"}})
                receipt("Regeneration cancelled before starting.")

        active_task = asyncio.create_task(generate(), name=f"response-{request_id}")
        active_task.add_done_callback(before_start)

    async def _browser_handover_tick() -> None:
        """Hand the browser channel to another Astra window that asked for it, while this one is idle."""
        lifecycle = browser_lifecycle
        if lifecycle is None:
            return
        now = time.monotonic()
        if now - browser_clock["handover"] < 0.5:
            return
        browser_clock["handover"] = now
        try:
            request = await lifecycle.hand_over_if_requested(busy=_turn_busy())
        except Exception:
            logger.exception("browser handover failed")
            return
        if request:
            window = request.get("label") or f"PID {request['pid']}"
            _send({"type": "tool_result", "name": "browser", "code": "", "error": "",
                   "output": f"Browser control handed to Astra window {window}, which asked for it. "
                             "The next browser task here reconnects and observes again."})

    handed_turn: dict[str, auto_authorization.ReviewTurn] = {}

    async def _review_tick(link: PeerLink, current_idle) -> None:
        """Only an explicit, still-current request on the original personal thread starts a review."""
        review: dict = {}
        admitted = False

        def claim() -> None:
            # durable_io drains the worker before re-raising cancellation. Keep
            # the committed claim here even if its return value never arrives.
            if pending := link.take_review():
                review.update(pending)

        try:
            await durable_io(claim)
            if not review or not current_idle():
                return
            goals = await routine_io(work_items.goals, [review["item_id"]]) if work_items else {}
            prompt = incoming_prompt([review], link.peer_id, goals, review=True)
            prompt += ("\nThe person asked you to review this exact delivery. The request itself grants no approval. "
                       "Consider the original instructions and later corrections.")
            display = "请 Lyra 复核交付 · " + review["title"]
            msg = Msg(sender="peer", role="user", content=build_user_message_content(prompt),
                      metadata={"source": "peer_message", "display_command": display, "peer_tasks": [], "peer_mail": []})
            turn = auto_authorization.ReviewTurn("peer_reply", "")
            admitted = current_idle() and _start_message(msg, display, turn=turn)
            if admitted:
                handed_turn["current"] = turn
                peer_clock["heartbeat"] = 0.0
        finally:
            if review and not admitted:
                await durable_io(link.release_review, review)

    async def _peer_tick() -> None:
        """Claim mail only for the same idle branch observed before the read."""
        assert peer_link is not None
        link = peer_link  # the nested functions below do not inherit the assert's narrowing
        async with peer_lock:
            session = agent.context.session_scope
            claimed_revision = delivery_revision
            now = time.monotonic()
            messages: list[dict] = []
            goals: dict[str, str] = {}
            admitted = False

            def current_idle() -> bool:
                # A task-page answer may have started and finished while the claim
                # was in flight. Release that snapshot and reread its instructions.
                return (agent.context.session_scope == session == link.session
                        and claimed_revision == delivery_revision and _background_turn_allowed())

            try:
                if not _turn_busy() and not _response_regenerating:
                    await _peer_sync_locked()
                if peer_link.peer_id and now - peer_clock["heartbeat"] >= HEARTBEAT_SECONDS:
                    peer_clock["heartbeat"] = now
                    if current_idle() and peer_link.name == fallback_name(session):
                        first = _first_request(agent.context.messages)
                        if first:
                            with suppress(PeerError):
                                await durable_io(peer_link.rename, default_name(first, session))
                    peer_link.model = _task_model()
                    await routine_io(peer_link.heartbeat, "idle" if current_idle() else "busy")
                    if lost_tasks is not None and await routine_io(lost_tasks.reclaim):
                        await _peer_snapshot()
                    await _items_snapshot()
                if not current_idle() or now - peer_clock["inbox"] < 1.0:
                    return
                peer_clock["inbox"] = now
                if not await routine_io(peer_link.has_mail):
                    if work_items is not None and current_idle():
                        await _review_tick(link, current_idle)
                    return
                if not current_idle():
                    return

                def claim() -> None:
                    # Keep the claimed batch even if cancellation arrives while
                    # the durable database operation finishes in its worker.
                    messages.extend(link.claim_inbox())
                    if work_items is not None:
                        goals.update(work_items.goals([m["item_id"] for m in messages]))

                await durable_io(claim)
                if not messages or not current_idle():
                    return
                display = "\n\n".join(f"PEER ← {m['sender_name']} · {m['state'] or m['task_state']} · {m['task_id']}\n{m['body']}"
                                      for m in messages)
                given = [m["task_id"] for m in messages if m["assignee"] == peer_link.peer_id and m["state"] != "canceled"]
                msg = Msg(sender="peer", role="user",
                          content=build_user_message_content(incoming_prompt(messages, peer_link.peer_id, goals)),
                          metadata={"source": "peer_message", "display_command": display, "peer_tasks": given,
                                    "peer_mail": [m["seq"] for m in messages]})
                if given and link.name == fallback_name(session):
                    # Opened for this task, with nothing of the user's in it: it goes by what it was given to do.
                    with suppress(PeerError):
                        await durable_io(link.rename, default_name(
                            next(m["title"] for m in messages if m["task_id"] in given), session))
                # A withdrawal can commit while the claim or rename is returning.
                # Release the stale claim below. The withdrawal itself stays in the inbox.
                if given and not await routine_io(link.can_report, given[0]):
                    return
                if not current_idle():
                    return
                # A claim is one task given to this session, or replies on tasks it gave; see claim_inbox().
                replies = any(m["assignee"] != link.peer_id for m in messages)
                turn = auto_authorization.ReviewTurn("peer_task" if given else "peer_reply" if replies else "other",
                                                     given[0] if given else "",
                                                     handoff=handed_background(messages) if given else None,
                                                     task_open=link.can_report if given else None)
                # No await between the final scope/busy proof and admission.
                admitted = _start_message(msg, display, turn=turn)
                if admitted:
                    handed_turn["current"] = turn
                    peer_clock["heartbeat"] = 0.0  # the session that asked sees at once that this one is at it
                    for message in messages:
                        # The report this notice came from, even if a newer delivery has already arrived.
                        report = personal_thread and message["state"] == "completed" and message["requester"] == link.peer_id
                        _peer_event("in", message["sender_name"], message["task_id"],
                                    message["state"] or message["task_state"], message["body"], message["note"],
                                    delivery_id=message["message_id"] if report else "")
                    await _peer_snapshot()
            except Exception:
                logger.exception("peer mailbox tick failed")
            finally:
                if messages and not admitted:
                    # peer_lock prevents join/leave from changing release's
                    # recipient filter while this old branch batch is owned.
                    await durable_io(peer_link.release, messages)

    # Slash commands with many branches run in their own coroutines, which keeps the
    # command loop below within the type checker's per-function complexity limit (past
    # it, pyright stops checking the function at all). They are called last in a loop
    # pass, so a `return` here is that loop's `continue`.
    async def _peers_command(argument: str) -> None:
        output, error = "", ""
        try:
            link = _peer()
            if argument.startswith("name "):
                output = f"This session is now called {await asyncio.to_thread(link.rename, argument[5:])}."
            elif argument == "takeover" or argument.startswith("takeover "):
                # The person carries on here: the session that handed the task over stops following it.
                # The inbox holds this lock through admission or release. An admitted reply may finish normally.
                async with peer_lock:
                    taken = await durable_io(_peer().take_over, argument[len("takeover"):].strip())
                working = handed_turn.get("current")
                if working is not None and working.task_id in {item["task_id"] for item in taken}:
                    working.handoff = None  # it is the person's own work from here on
                for item in taken:
                    _peer_event("out", item["to"], item["task_id"], item["state"], TAKEN_OVER)
                await _peer_snapshot()
                output = (f"Taken over: {', '.join(item['task_id'] for item in taken)}. "
                          f"{taken[0]['to']} will not send more on it." if taken else "No task here to take over.")
            elif argument:
                raise ValueError("Usage: /peers [name NEW_NAME | takeover [TASK_ID]]")
            else:
                output = await asyncio.to_thread(_peer_overview, link)
        except (ValueError, PeerError) as exc:
            error = str(exc)
        _send({"type": "tool_result", "name": "peers", "output": output, "error": error, "code": ""})
        _send({"type": "done"})

    def _memory_setting_command(c: str) -> None:
        action = _memory_setting_action(c)
        session_id = _current_memory_session()
        if action in {"wiki", "diagnostics", "recent"}:
            issued_during_reply = _turn_busy()
            workspace = agent._source_tracking_workdir() if action == "diagnostics" else None

            async def local_memory_command():
                async with wiki_command_lock:
                    try:
                        output, error = await durable_io(
                            execute_memory_command,
                            memory_store,
                            shlex.split(c)[1:],
                            session_id=session_id,
                            wiki=wiki,
                            skill_store=skill_store,
                            workspace=workspace,
                        )
                    except Exception as exc:
                        kind = type(exc).__name__
                        label = {"wiki": "Wiki", "recent": "Recent chat"}.get(action, "Diagnostics")
                        logger.warning("%s command failed (%s)", label, kind)
                        output, error = "", f"{label} command failed ({kind})."
                    if issued_during_reply or _turn_busy():
                        _send({"type": "memory_notice", "event": "wiki_command", "message": error or output})
                    else:
                        _send({"type": "tool_result", "name": "memory", "output": output, "error": error, "code": ""})
                        _send({"type": "done"})

            task = asyncio.create_task(local_memory_command(), name=f"{action}-command")
            wiki_commands.add(task)
            task.add_done_callback(wiki_commands.discard)
            return
        try:
            output, error = execute_memory_command(
                memory_store,
                shlex.split(c)[1:],
                session_id=session_id,
                consolidation=consolidation,
            )
        except ValueError as exc:
            output, error = "", f"Invalid memory command: {exc}"
        _send(consolidation.status_event(message=output, error=error))

    def _mode_session_target(name, resolver):
        try:
            return writable_session_path(name, resolver)
        except ChannelSessionReadOnly as exc:
            _send({"type": "error", "code": exc.code, "message": str(exc)})
            _send({"type": "done"})
            return None

    async def _await_finished_reply() -> None:
        if _reply_done and active_task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await active_task

    def _mode_command_error(exc: Exception, was_active: bool, prefix: str = "") -> tuple[str, str]:
        error = f"{prefix}: {exc}" if prefix else str(exc)
        if not isinstance(exc, SessionWriteConflict):
            return error, ""
        if not was_active:
            error = f"{error}\n{_SESSION_CONFLICT_RELOAD_HINT}"
        return error, exc.code

    async def _bar_command(c: str) -> None:
        """/bar: open, leave or switch the night bar, sip, or set its output mode."""
        if minimal_mode.active:
            _send({"type": "tool_result", "name": "bar", "output": "", "error": "Minimal mode is open. Use /minimal leave first.", "code": ""})
            _send({"type": "done"})
            return
        if local_mode.active:
            _send({"type": "tool_result", "name": "bar", "output": "", "error": f"{local_mode.label} mode is open. Use {local_mode.command} leave first.", "code": ""})
            _send({"type": "done"})
            return
        await _await_finished_reply()
        if active_task is not None and not active_task.done():
            _send({"type": "tool_result", "name": "bar", "output": "", "error": "Finish or cancel the current reply before changing bar mode.", "code": ""})
            _send({"type": "done"})
            return
        argument = c.split(maxsplit=1)[1].strip() if " " in c else "enter"
        action = argument.lower()
        refresh_history = False
        was_active = bar_mode.active
        output = code = ""
        await _cancel_manual_reviews()
        if action in {"enter", "open"}:
            try:
                available = list_bar_sessions()
                name = available[0] if available else create_bar_session_name()
                target = _mode_session_target(name, bar_session_path)
                if target is None:
                    return
                entered = bar_mode.enter(target)
            except (SessionNameError, OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active, "Night bar could not open")
            else:
                if entered:
                    refresh_history = True
                    output, error = (
                        f"Night bar opened: {name}. Work context is parked; memory, work tools, tasks, and learning are off.\n"
                        "This bar session is saved separately. Use /bar leave to return or /bar new for another shift.",
                        "",
                    )
                else:
                    output, error = "Night bar is already open. Use /bar leave to return to work.", ""
        elif action in {"leave", "close", "exit"}:
            try:
                if bar_mode.leave():
                    refresh_history = True
                    output, error = "Night bar closed. Restored the untouched work context.", ""
                else:
                    error = "Night bar is not open. Use /bar to enter."
            except (OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active, "Night bar could not close")
        elif action in {"new", "reset"}:
            try:
                name = create_bar_session_name()
                if bar_mode.active:
                    bar_mode.switch(bar_session_path(name))
                else:
                    bar_mode.enter(bar_session_path(name))
                refresh_history = True
                output, error = f"Started a new saved bar session: {name}.", ""
            except (SessionNameError, OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active, "Bar session could not start")
        elif action in {"sip", "drink"}:
            if bar_mode.active:
                _, output = bar_mode.sip()
                error = ""
            else:
                output, error = "", "Night bar is not open. Use /bar to enter."
        elif action == "status":
            output, error = (
                f"Night bar: open · session {bar_mode.session_name} · output {bar_mode.output_mode} · saved separately · memory off · work tools off · scene actions on · learning off"
                if bar_mode.active
                else f"Night bar: closed · output {bar_mode.output_mode} · work context active",
                "",
            )
        elif action == "output" or action.startswith("output "):
            output_args = action.split()
            if len(output_args) == 1 or output_args[1] == "status":
                output, error = (
                    f"Bar output mode: {bar_mode.output_mode}. Use /bar output atomic or /bar output stream.",
                    "",
                )
            elif len(output_args) == 2 and output_args[1] in {"atomic", "stream"}:
                selected_mode = output_args[1]
                explanation = (
                    "Replies wait for one validated bar_turn, keeping text and glass state atomic."
                    if selected_mode == "atomic"
                    else "Replies stream immediately; individual scene tools update the bar as they complete."
                )
                try:
                    save_bar_output_mode(selected_mode)
                except OSError as exc:
                    output, error = "", f"Could not save the bar output mode; nothing changed: {exc}"
                else:
                    bar_mode.set_output_mode(selected_mode)
                    output, error = f"Bar output mode set to {selected_mode}. {explanation}", ""
            else:
                output, error = "", "Usage: /bar output [atomic|stream|status]"
        else:
            name = argument
            try:
                target = _mode_session_target(name, bar_session_path)
                if target is None:
                    return
                existed = bar_session_exists(name)
                if bar_mode.active:
                    bar_mode.switch(target)
                else:
                    bar_mode.enter(target)
                refresh_history = True
                output, error = (
                    f"Switched to saved bar session: {name}."
                    if existed else f"Opened new saved bar session: {name}.",
                    "",
                )
            except (SessionNameError, OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active)
        await _send_model_info()
        _send_session_info()
        _send_session_list()
        _send_working_memory()
        _send_mode_info()
        # Set the frontend mode before restoring history so its
        # renderer cannot format a private-mode transcript with
        # the previous mode's role prefixes.
        if refresh_history:
            await _send_history()
        _send_bar_session_list()
        _send_bar_state(output if action in {"sip", "drink"} and not error else "")
        if error or action not in {"sip", "drink"}:
            _send({"type": "tool_result", "name": "bar", "output": output, "error": error, "code": code})
        _send({"type": "done"})


    async def _minimal_command(c: str) -> None:
        """/minimal: open, leave, switch or list Minimal mode sessions."""
        if bar_mode.active:
            _send({"type": "tool_result", "name": "minimal", "output": "", "error": "Night bar is open. Use /bar leave first.", "code": ""})
            _send({"type": "done"})
            return
        if local_mode.active:
            _send({"type": "tool_result", "name": "minimal", "output": "", "error": f"{local_mode.label} mode is open. Use {local_mode.command} leave first.", "code": ""})
            _send({"type": "done"})
            return
        await _await_finished_reply()
        if active_task is not None and not active_task.done():
            _send({"type": "tool_result", "name": "minimal", "output": "", "error": "Finish or cancel the current reply before changing minimal mode.", "code": ""})
            _send({"type": "done"})
            return
        argument = c.split(maxsplit=1)[1].strip() if " " in c else "enter"
        action = argument.lower()
        refresh_history = False
        was_active = minimal_mode.active
        output = code = ""
        await _cancel_manual_reviews()
        if action in {"enter", "open"}:
            available = list_minimal_sessions()
            name = available[0] if available else create_minimal_session_name()
            try:
                target = _mode_session_target(name, minimal_session_path)
                if target is None:
                    return
                entered = minimal_mode.enter(target)
            except Exception as exc:
                error, code = _mode_command_error(exc, was_active, "Minimal mode could not open")
            else:
                if entered:
                    refresh_history = True
                    output, error = (
                        f"Minimal mode opened: {name}. Work context is parked; memory, skills, tasks, and work tools are off.\n"
                        "PTC sandbox is forced ON for this isolated session; read-only web tools are available. Use /minimal leave to return.",
                        "",
                    )
                elif minimal_mode.active:
                    output, error = "Minimal mode is already open. Use /minimal leave to return.", ""
                else:
                    output, error = "", "Minimal mode could not open."
        elif action in {"new", "reset"}:
            name = create_minimal_session_name()
            try:
                if minimal_mode.active:
                    minimal_mode.switch(minimal_session_path(name))
                else:
                    minimal_mode.enter(minimal_session_path(name))
                refresh_history = True
                output, error = f"Started a new saved Minimal session: {name}.", ""
            except (SessionNameError, OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active, "Minimal session could not start")
        elif action in {"leave", "close", "exit"}:
            try:
                if minimal_mode.leave():
                    refresh_history = True
                    output, error = "Minimal mode closed. Restored the untouched work context.", ""
                else:
                    error = "Minimal mode is not open. Use /minimal to enter."
            except (OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active, "Minimal mode could not close")
        elif action == "status":
            output, error = (
                minimal_mode.status_text()
                if minimal_mode.active
                else "Minimal mode: closed · work context active",
                "",
            )
        elif action == "sessions":
            names = list_minimal_sessions()
            output = "Minimal sessions:\n" + "\n".join(
                f"  {'*' if name == minimal_mode.session_name else ' '} {name} ({minimal_session_msg_count(name)} msgs)"
                for name in names
            ) if names else "Minimal sessions: none"
            error = ""
        else:
            try:
                target = _mode_session_target(argument, minimal_session_path)
                if target is None:
                    return
                existed = minimal_session_exists(argument)
                if minimal_mode.active:
                    minimal_mode.switch(target)
                else:
                    minimal_mode.enter(target)
                refresh_history = True
                output, error = (
                    f"Switched to saved Minimal session: {argument}."
                    if existed else f"Opened new saved Minimal session: {argument}.",
                    "",
                )
            except (SessionNameError, OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active)
        await _send_model_info()
        _send_session_info()
        _send_session_list()
        _send_working_memory()
        _send_mode_info()
        _send_approval_tier()
        if refresh_history:
            await _send_history()
        _send_minimal_session_list()
        _send({"type": "tool_result", "name": "minimal", "output": output, "error": error, "code": code})
        _send({"type": "done"})


    async def _local_command(c: str) -> None:
        """The local mode command: open, leave, switch or list its sessions; undo or retry the last reply."""
        if bar_mode.active:
            _send({"type": "tool_result", "name": local_mode.tool_name, "output": "", "error": "Night bar is open. Use /bar leave first.", "code": ""})
            _send({"type": "done"})
            return
        if minimal_mode.active:
            _send({"type": "tool_result", "name": local_mode.tool_name, "output": "", "error": "Minimal mode is open. Use /minimal leave first.", "code": ""})
            _send({"type": "done"})
            return
        await _await_finished_reply()
        if active_task is not None and not active_task.done():
            _send({"type": "tool_result", "name": local_mode.tool_name, "output": "", "error": f"Finish or cancel the current reply before changing {local_mode.label.lower()} mode.", "code": ""})
            if _reply_done:
                _send({"type": "done"})
            return
        argument = c.split(maxsplit=1)[1].strip() if " " in c else "enter"
        action = argument.lower()
        refresh_history = False
        was_active = local_mode.active
        output = code = ""
        resend_text = ""
        await _cancel_manual_reviews()
        if action in {"enter", "open"}:
            available = local_mode.list_sessions()
            name = available[0] if available else local_mode.new_session_name()
            try:
                target = _mode_session_target(name, local_mode.session_path)
                if target is None:
                    return
                entered = local_mode.enter(target)
            except Exception as exc:
                error, code = _mode_command_error(exc, was_active, f"{local_mode.label} mode could not open")
            else:
                if entered:
                    refresh_history = True
                    output, error = (
                        f"{local_mode.label} mode opened: {name}. Work context is parked; memory, skills, tasks, and work tools are off.\n"
                        f"This {local_mode.label.lower()} session is saved separately. Use {local_mode.command} leave to return to work.",
                        "",
                    )
                elif local_mode.active:
                    output, error = f"{local_mode.label} mode is already open. Use {local_mode.command} leave to return.", ""
                else:
                    output, error = "", f"{local_mode.label} mode could not open."
        elif action in {"new", "reset"}:
            name = local_mode.new_session_name()
            try:
                if local_mode.active:
                    local_mode.switch(local_mode.session_path(name))
                else:
                    local_mode.enter(local_mode.session_path(name))
                refresh_history = True
                output, error = f"Started a new saved {local_mode.label.lower()} session: {name}.", ""
            except (SessionNameError, OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active, f"{local_mode.label} session could not start")
        elif action in {"leave", "close", "exit"}:
            try:
                if local_mode.leave():
                    refresh_history = True
                    output, error = f"{local_mode.label} mode closed. Restored the untouched work context.", ""
                else:
                    output, error = "", f"{local_mode.label} mode is not open. Use {local_mode.command} to enter."
            except (OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active, f"{local_mode.label} mode could not close")
        elif action == "status":
            output, error = (
                local_mode.status_template.format(session=local_mode.session_name)
                if local_mode.active
                else f"{local_mode.label} mode: closed · work context active",
                "",
            )
        elif action == "undo" or action.startswith("undo "):
            count = conversation_edits.parse_undo_count(action[len("undo"):])
            if count is None:
                ok, message = False, f"Usage: {local_mode.command} undo [count] · count must be an integer between 1 and 50."
            else:
                ok, message = local_mode.undo_last_exchanges(count)
            if ok:
                refresh_history = True
                output, error = message, ""
            else:
                output, error = "", message
        elif action == "retry":
            ok, message, retry_text = local_mode.take_last_request()
            if ok:
                refresh_history = True
                snippet = retry_text if len(retry_text) <= 40 else f"{retry_text[:40]}…"
                output, error = f'Retrying the last request: "{snippet}"', ""
                resend_text = retry_text
            else:
                output, error = "", message
        elif action == "sessions":
            names = local_mode.list_sessions()
            output = f"{local_mode.label} sessions:\n" + "\n".join(
                f"  {'*' if name == local_mode.session_name else ' '} {name} ({local_mode.session_msg_count(name)} msgs)"
                for name in names
            ) if names else f"{local_mode.label} sessions: none"
            error = ""
        else:
            try:
                target = _mode_session_target(argument, local_mode.session_path)
                if target is None:
                    return
                existed = local_mode.session_exists(argument)
                if local_mode.active:
                    local_mode.switch(target)
                else:
                    local_mode.enter(target)
                refresh_history = True
                output, error = (
                    f"Switched to saved {local_mode.label.lower()} session: {argument}."
                    if existed else f"Opened new saved {local_mode.label.lower()} session: {argument}.",
                    "",
                )
            except (SessionNameError, OSError, RuntimeError) as exc:
                error, code = _mode_command_error(exc, was_active)
        await _send_model_info()
        _send_session_info()
        _send_session_list()
        _send_working_memory()
        _send_mode_info()
        _send_approval_tier()
        if refresh_history:
            await _send_history(replaces_tail=(action == "retry" or action == "undo" or action.startswith("undo ")))
        _send_local_mode_info()
        _send({"type": "tool_result", "name": local_mode.tool_name, "output": output, "error": error, "code": code})
        if resend_text:
            retry_msg = Msg(sender="user", role="user", content=build_user_message_content(resend_text, image_paths=[]))
            launched = await _launch_message(retry_msg, resend_text, human_text=resend_text)
            if not launched:
                _send({"type": "tool_result", "name": local_mode.tool_name, "output": "", "error": "Retry could not start; resend the request manually.", "code": ""})
                _send({"type": "done"})
        else:
            _send({"type": "done"})


    async def _undo_or_retry_command(c: str) -> None:
        """Undo whole exchanges, or take back the last request and send it again."""
        command_name = "retry" if c == "/retry" else "undo"
        if _reply_done and active_task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await active_task
        if active_task is not None and not active_task.done():
            _send({"type": "tool_result", "name": command_name, "output": "", "error": "Finish or cancel the current reply before editing history.", "code": ""})
            if _reply_done:
                _send({"type": "done"})
            return
        resend_text = ""
        refresh_history = False
        # The window's conversation: a chat's reply may have borrowed agent.context meanwhile.
        context = _window().context
        if command_name == "retry":
            ok, message, retry_text = conversation_edits.take_last_request(context)
            if ok:
                refresh_history = True
                snippet = retry_text if len(retry_text) <= 40 else f"{retry_text[:40]}…"
                output, error = f'Retrying the last request: "{snippet}"', ""
                resend_text = retry_text
            else:
                output, error = "", message
        else:
            count = conversation_edits.parse_undo_count(c[len("/undo"):])
            if count is not None:
                ok, message = conversation_edits.undo_last_exchanges(context, count)
                if ok:
                    refresh_history = True
                    output, error = message, ""
                else:
                    output, error = "", message
            else:
                output, error = "", "Usage: /undo [count] · count must be an integer between 1 and 50."
        if refresh_history:
            await _send_history(replaces_tail=True)
            if minimal_mode.active:
                _send_minimal_session_list()
            elif local_mode.active:
                _send_local_mode_info()
            else:
                _send_session_info()
                _send_session_list()
        _send({"type": "tool_result", "name": command_name, "output": output, "error": error, "code": ""})
        if resend_text:
            retry_msg = Msg(sender="user", role="user", content=build_user_message_content(resend_text, image_paths=[]))
            launched = await _launch_message(retry_msg, resend_text, human_text=resend_text)
            if not launched:
                _send({"type": "tool_result", "name": "retry", "output": "", "error": "Retry could not start; resend the request manually.", "code": ""})
                _send({"type": "done"})
        else:
            _send({"type": "done"})


    async def _goal_command(c: str) -> None:
        """/goal: show, set, pause, resume or clear the session goal."""
        goal_start_text = ""
        goal_human_text = None
        if task_store is None:
            output, error = "", "Task persistence is disabled; see backend logs."
        else:
            argument = c.split(maxsplit=1)[1].strip() if " " in c else ""
            goal_session = _current_memory_session()
            lowered = argument.lower()
            goal = None
            try:
                if not argument:
                    output, error = (await durable_io(task_store.format_goal_status, goal_session)), ""
                elif lowered == "history":
                    output, error = await durable_io(task_store.format_goal_history, goal_session), ""
                elif lowered == "check":
                    goal = await durable_io(task_store.active_goal_for_session, goal_session)
                    if not goal or goal["status"] != "active" or not goal.get("checks"):
                        raise ValueError("No active goal with executable checks.")
                    if active_task is not None and not active_task.done():
                        if any(r.get("timed_out") for r in goal["check_receipts"]):
                            raise ValueError("After the current turn, use /goal check to retry the timed-out command.")
                        raise ValueError("Checks will run when the current work turn finishes.")
                    await _maybe_start_goal_verification(goal_turn_generation, recheck_goal=goal["id"])
                    output, error = "Requested a recheck of this goal's acceptance criteria.", ""
                elif lowered == "pause":
                    goal = await durable_io(task_store.pause_goal, goal_session)
                    await _cancel_goal_verifications()
                    output, error = (
                        (f"Goal paused at round {goal['round']}/{goal['max_rounds']}. Use /goal resume to continue.", "")
                        if goal else ("", "No active goal to pause.")
                    )
                elif lowered == "resume":
                    goal = await durable_io(task_store.resume_goal, goal_session)
                    if goal is None:
                        current = await durable_io(task_store.active_goal_for_session, goal_session)
                        goal = current if current and current.get("status") == "active" else None
                    if goal is not None:
                        output, error = f"Goal resumed: {goal['objective']}", ""
                        goal_start_text = build_goal_resume_message(goal)
                    else:
                        output, error = "", "No paused or active goal to resume."
                elif lowered == "clear":
                    goal = await durable_io(task_store.clear_goal, goal_session, allow_gated=True)
                    await _cancel_goal_verifications()
                    output, error = (f"Goal cleared: {goal['objective']}", "") if goal else ("", "No live goal to clear.")
                else:
                    replacing = lowered.startswith("replace ")
                    objective = argument.split(maxsplit=1)[1].strip() if replacing else argument
                    options = {}
                    if objective.split(maxsplit=1)[0].lower() == "gated":
                        options = parse_gated_goal(objective.partition(" ")[2])
                        objective = options.pop("objective")
                        options["workspace"] = agent._source_tracking_workdir()
                    goal = await durable_io(task_store.set_goal, goal_session, objective, replace_gated=replacing, **options)
                    output, error = (
                        f"Goal set (round 0/{goal['max_rounds']}): {goal['objective']}\n"
                        "Every completed turn is now checked by an independent verifier against real "
                        "evidence; unmet rounds continue automatically. /goal pause | clear to stop.",
                        "",
                    )
                    goal_start_text = build_goal_start_message(goal)
                    goal_human_text = objective
            except ValueError as exc:
                output, error = "", str(exc)
            if goal is not None:
                _send({"type": "goal_status", "goal": goal})
        _send({"type": "tool_result", "name": "goal", "output": output, "error": error, "code": ""})
        _send({"type": "done"})
        if goal_start_text:
            # ZCode semantics: setting a goal starts the work, not
            # just records it. Launch the first goal round now.
            goal_msg = Msg(sender="user", role="user", content=build_user_message_content(goal_start_text))
            goal_msg.metadata["goal_round"] = True
            await _launch_message(goal_msg, goal_start_text, human_text=goal_human_text)


    async def _cancel_command(c: str) -> None:
        """/cancel: stop a skill review, the reply being spoken, the running task, or a stored task by id."""
        target_id = c.split(maxsplit=1)[1].strip() if " " in c else active_task_id
        was_speaking = c == "/cancel" and voice.speaking
        if was_speaking:
            voice.stop()
        if c == "/cancel" and any(not task.done() for task in manual_reviews):
            await _cancel_manual_reviews()
            output, error = "Skill review cancelled.", ""
        elif was_speaking and (active_task is None or active_task.done() or _reply_done):
            # The reply itself is complete; only its audio was still running.
            output, error, target_id = "Stopped speaking.", "", ""
        elif not target_id:
            output, error = "", "No active task. Usage: /cancel [task-id]"
        elif active_task is not None and not active_task.done() and target_id == active_task_id:
            question_broker.close("The task was cancelled.")
            work_turn["stopped"] = target_id
            if work_turn["task_id"] == target_id:
                work_turn["cancel_plan"] = target_id
            active_task.cancel()
            # The owning turn records cancellation during cleanup.
            # Keep this command free to accept the next live control
            # even while a previous task-store write is settling.
            output, error = f"Cancellation requested for task {target_id}.", ""
        elif task_store is None:
            output, error = "", "Task persistence is disabled; see backend logs."
        else:
            task = await durable_io(task_store.get_task, target_id)
            if task is None:
                output, error = "", f"Unknown task: {target_id}"
            elif task["status"] in {"completed", "failed", "cancelled"}:
                output, error = "", f"Task {target_id} is already {task['status']}."
            else:
                scope = task.get("session_id")
                await durable_io(task_store.request_cancel, target_id)
                await durable_io(task_store.finish_run, target_id, "cancelled", "Cancelled while not active")
                if scope and await durable_io(task_store.last_started_task_id, scope) == target_id:
                    if memory_store.clear_working_plan(scope) and scope == _current_memory_session():
                        _send_working_memory()
                output, error = f"Task {target_id} marked cancelled.", ""
        _send({"type": "tool_result", "name": "cancel", "output": output, "error": error, "code": ""})
        # A side command cannot finish a different, still-streaming task.
        if active_task is None or active_task.done() or _reply_done:
            _send({"type": "done"})


    async def _resume_command(c: str) -> None:
        """/resume: continue a stored task of this session from its checkpoint."""
        parts = c.split(maxsplit=1)
        if len(parts) < 2:
            _send({"type": "tool_result", "name": "resume", "output": "", "error": "Usage: /resume <task-id>", "code": ""})
            _send({"type": "done"})
        elif task_store is None:
            _send({"type": "tool_result", "name": "resume", "output": "", "error": "Task persistence is disabled; see backend logs.", "code": ""})
            _send({"type": "done"})
        elif active_task is not None and not active_task.done():
            _send({"type": "tool_result", "name": "resume", "output": "", "error": f"Task {active_task_id} is still running.", "code": ""})
            _send({"type": "done"})
        else:
            task_id = parts[1].strip()
            task = await durable_io(task_store.get_task, task_id)
            current_session = _window().context.session_scope
            if task is None:
                _send({"type": "tool_result", "name": "resume", "output": "", "error": f"Unknown task: {task_id}", "code": ""})
                _send({"type": "done"})
            elif task.get("session_id") and task["session_id"] != current_session:
                _send({"type": "tool_result", "name": "resume", "output": "", "error": f"Task belongs to session '{task['session_id']}'. Switch to it before resuming.", "code": ""})
                _send({"type": "done"})
            else:
                try:
                    previous = await durable_io(task_store.last_started_task_id, current_session)
                    resumed = await durable_io(task_store.prepare_resume, task_id, session_id=current_session,
                                               session_path=_window().context.session_path)
                    # An explicit switch to another stored run must not import
                    # the previous task's checklist. Ordinary user turns may
                    # continue work under new run IDs and do not pass here.
                    if previous and previous != task_id and memory_store.clear_working_plan(current_session):
                        _send_working_memory()
                    from agent.runtime.task_resume import resume_prompt
                    prompt = resume_prompt(resumed)
                    msg = Msg(sender="user", role="user", content=build_user_message_content(prompt))
                    msg.metadata["request_id"] = resumed["request_id"]
                    _send({"type": "tool_result", "name": "resume", "output": f"Resuming task {task_id} from checkpoint.", "error": "", "code": ""})
                    await _launch_message(msg, resumed["input_text"], resume_task=resumed)
                except (KeyError, ValueError) as exc:
                    _send({"type": "tool_result", "name": "resume", "output": "", "error": str(exc), "code": ""})
                    _send({"type": "done"})


    async def _maintenance_command(c: str) -> None:
        """/maintenance: preview or apply the cleanup of generated files, or checkpoint the databases."""
        try:
            maintenance_parts = shlex.split(c)[1:]
            maintenance_action = maintenance_parts[0].lower() if maintenance_parts else "preview"
            maintenance_days = int(maintenance_parts[1]) if len(maintenance_parts) > 1 else 30
            if len(maintenance_parts) > 2:
                raise ValueError("too many arguments")
            database_paths = [
                path for owner in (
                    task_store,
                    approval_inbox,
                    _runtime_event_stream,
                    memory_store,
                    learning_store,
                )
                if owner is not None and (path := getattr(owner, "path", None)) is not None
            ]
            maintenance = RuntimeMaintenance(
                PROJECT_ROOT,
                artifact_dirs=[agent.tools.artifact_dir],
                database_paths=database_paths,
            )
            output = format_maintenance_report(
                maintenance,
                action=maintenance_action,
                artifact_days=maintenance_days,
            )
            error = ""
        except (TypeError, ValueError) as exc:
            output = ""
            error = f"Invalid maintenance command: {exc}. Usage: /maintenance [preview [days]|apply [days]|checkpoint]"
        _send({
            "type": "tool_result",
            "name": "maintenance",
            "output": output,
            "error": error,
            "code": "",
        })
        _send({"type": "done"})


    async def _model_command(c: str, cmd: dict) -> None:
        """/model: list the models, or switch to one and save it as the startup default."""
        nonlocal catalog, current_model_key
        arg = parse_model_command_argument(c)
        # Desktop selections have their own correlated receipt. A
        # late receipt must never settle another model selection.
        selection_id = cmd.get("request_id")
        if not isinstance(selection_id, str):
            selection_id = ""
        if active_task is not None and not active_task.done():
            _send_model_result({"type": "tool_result", "name": "model", "output": "",
                   "error": "Wait for the current reply or cancel it before switching models.", "code": "busy"}, selection_id)
            return
        if arg:
            # An explicit provider::model also supports unlisted/custom IDs.
            # Resolve from current metadata without refreshing other providers.
            entry = catalog.resolve(arg) or catalog.resolve_persisted(arg)
            if entry is not None:
                try:
                    settings_path = switch_to_profile(
                        _window(),
                        entry.key,
                        entry.profile,
                        valid_models=set(catalog.profiles) | {entry.key},
                    )
                except (ValueError, OSError) as exc:
                    _send_model_result({
                        "type": "tool_result",
                        "name": "model",
                        "output": "",
                        "error": f"Model switch rejected; current model unchanged: {exc}",
                        "code": "provider_not_configured",
                    }, selection_id)
                else:
                    current_model_key = entry.key
                    if not catalog.resolve(entry.key):
                        catalog = ModelCatalog((*catalog.entries, entry), catalog.errors, catalog.statuses)
                    _schedule_openai_warmup(delay=0.0)
                    _send_model_result({"type": "tool_result", "name": "model",
                           "output": f"Model connection switched to: {entry.model_id}\n"
                                     f"Provider: {entry.provider_label} @ {entry.base_url}\n"
                                     f"Saved as startup default in {settings_path}.\n"
                                     "Model access and tool support are checked when used.",
                           "error": "", "code": ""}, selection_id)
            else:
                lines = [f"Unknown model: {arg}. Available:"]
                for provider in dict.fromkeys(item.provider_label for item in catalog.entries):
                    lines.append(f"  [{provider}]")
                    for item in catalog.entries:
                        if item.provider_label == provider:
                            marker = "*" if item.key == current_model_key else " "
                            lines.append(f"    {marker} {item.model_id} ({item.key})")
                _send_model_result({"type": "tool_result", "name": "model",
                       "output": "\n".join(lines),
                       "error": f"Unknown model: {arg}. Current model unchanged." if selection_id else "",
                       "code": "unknown_model" if selection_id else ""}, selection_id)
        else:
            served = _served_model()
            serving = f" (serving {served})" if served else ""
            window_config = _window().llm.config
            lines = [f"Current model: {window_config.model}{serving} @ {window_config.base_url}", "Available:"]
            for provider in dict.fromkeys(item.provider_label for item in catalog.entries):
                lines.append(f"  [{provider}]")
                for item in catalog.entries:
                    if item.provider_label == provider:
                        marker = "*" if item.key == current_model_key else " "
                        lines.append(f"    {marker} {item.model_id} ({item.key})")
            for provider_id, error in catalog.errors.items():
                lines.append(f"  [{provider_id}] unavailable: {error}")
            _send_model_result({"type": "tool_result", "name": "model",
                   "output": "\n".join(lines), "error": "", "code": ""}, selection_id)
        _send({"type": "done"})
        # update status bar with new model name
        await _send_model_info()


    async def _reload_command(c: str) -> None:
        """/reload: reload code, persona, skills or the model configuration without a restart."""
        nonlocal catalog, current_model_key
        import importlib
        t0 = time.perf_counter()
        parts = c.split(maxsplit=1)
        target = parts[1].strip().lower() if len(parts) > 1 else "all"
        if target in {"all", "skills"} and await guidance_command_busy(active_task, _reply_done, manual_reviews, apply_now=True):
            _send({"type": "tool_result", "name": "reload", "output": "", "error": "Finish or cancel the active task before applying guidance.", "code": ""})
            return
        results: dict[str, str] = {}
        # --- code: reload core Python modules + swap agent class ---
        if target in ("all", "code"):
            agent.end_session("reload")
            await agent.context.save_async()
            _reload_targets = [
                "agent.runtime.tool_failure",
                "agent.runtime.context_compressor",
                "agent.runtime.prompts",
                "agent.runtime.react",
            ]
            reloaded: list[str] = []
            for _mod_name in _reload_targets:
                _mod = sys.modules.get(_mod_name)
                if _mod is not None:
                    try:
                        importlib.reload(_mod)
                        reloaded.append(_mod_name.rsplit(".", 1)[-1])
                    except Exception as exc:
                        logger.warning("reload failed for %s: %s", _mod_name, exc)
            from agent.runtime.react import ReActAgent as _FreshReAct
            agent.__class__ = _FreshReAct
            agent.invalidate_tool_schema_cache()
            agent.begin_session()
            results["code"] = f"reloaded {', '.join(reloaded) or 'nothing'}"
        if target in ("all", "persona"):
            _, new_prompt, new_state = startup_persona(
                os.getenv("AGENT_PERSONA"), own=agent.context.persona_id if personal_thread else None)
            agent.set_persona(new_state, new_prompt)
            results["persona"] = f"→ {new_state.persona_id}"
        if target in ("all", "skills"):
            agent.refresh_session_guidance()
            await agent.context.save_async(allow_empty=True)
            results["skills"] = f"{len(agent._available_skill_names)} skills"
        if target in ("all", "model"):
            new_catalog = configured_model_catalog()
            new_selected = read_selected_model()
            new_entry = (
                new_catalog.resolve_persisted(new_selected)
                or new_catalog.resolve(os.getenv("LLM_MODEL", ""))
                or (new_catalog.entries[0] if new_catalog.entries else None)
            )
            if new_entry is not None:
                new_profile = new_entry.profile
                new_api_key = new_profile.api_key()
                if not new_api_key and (is_local_url(new_entry.base_url) or not new_profile.api_key_env):
                    new_api_key = "local"
                if new_api_key:
                    _apply_reloaded_model_profile(
                        agent,
                        new_entry,
                        new_api_key,
                    )
                    _schedule_openai_warmup(delay=0.0)
                    catalog = new_catalog
                    current_model_key = new_entry.key
                    results["model"] = f"→ {new_entry.model_id}"
                else:
                    results["model"] = f"skipped (no API key for {new_entry.model_id})"
            else:
                results["model"] = "skipped (no configured model)"
        if target not in ("all", "code", "persona", "skills", "model"):
            results["error"] = f"Unknown target: {target}. Available: all, code, persona, skills, model"
        elapsed = time.perf_counter() - t0
        lines = [f"/reload {target} ({elapsed:.2f}s):"]
        for k, v in results.items():
            lines.append(f"  {k}: {v}")
        _send({"type": "tool_result", "name": "reload",
               "output": "\n".join(lines), "error": "", "code": ""})
        _send({"type": "done"})
        await _send_model_info()


    def _session_command_done() -> bool:
        # A window task can be queued behind a chat. While the chat has the
        # agent, a command in the parked window still needs its own receipt.
        return bool(channel_router.borrower) or not _reply_in_progress()

    async def _refuse_live_session_change() -> bool:
        await _await_finished_reply()
        note = _chat_reply_note("/session")
        if not note and not _history_busy():
            return False
        _finish_command("session", "", note or "Finish or cancel the current reply before changing sessions.",
                        code="busy", done=_session_command_done())
        return True

    def _has_background_work(scope: str) -> bool:
        return bool(completions.holds_session(scope) or delegate_mailbox.session_working(scope)
                    or delegate_mailbox.undelivered(scope) or delegate_mailbox.lead_waiting(scope)
                    or any(item.get("session_id") == scope and item.get("status") in {"queued", "running", "idle"}
                           for item in delegate_statuses.values()))

    def _park_background_work(candidate: AgentContext) -> None:
        scope = agent.context.session_scope
        if scope != candidate.session_scope and _has_background_work(scope):
            original = agent.context.session_path
            background_sessions[scope] = (original, claim_session(original))

    def _require_session_change_safe(path: Path) -> None:
        # claim_session is deliberately reentrant in this process. Check the owner
        # here as well as keeping other backends out with the kernel lease.
        plan = wakeups.status()
        if plan.get("session") == path.stem and plan["state"] in {"scheduled", "running"}:
            raise SessionNameError("Wait for the session wakeup or stop it with /wakeup cancel first.")
        ctx = _window().context
        scopes = [scope for scope, (_, lease) in background_sessions.items() if lease.owns(path)]
        if same_saved_session(ctx.session_path, path):
            scopes.append(ctx.session_scope)
        for scope in scopes:
            if _has_background_work(scope):
                raise SessionNameError("This session has background work or pending reports. "
                                       "Return to it and wait for completion or stop the work first.")
            background_sessions.pop(scope, None)

    async def _session_command(c: str) -> None:
        """/session: list, export, rename, delete or switch saved sessions."""
        # The window's conversation, also while a chat's reply has borrowed agent.context.
        window_context = _window().context
        current = window_context.session_path
        if c in {"/session", "/session --all"}:
            sessions = list_sessions()
            show_all = c == "/session --all"
            workdir = conversation_folder.current_folder()
            current_path = str(Path(current).resolve())
            lines = []
            for name in sessions:
                is_current = False
                try:
                    path = session_path(name)
                    is_current = str(path.resolve()) == current_path
                    folder, _ = conversation_folder.listing_folder(SessionStore(path))
                except (OSError, ValueError):
                    folder = ""
                if show_all or is_current or conversation_folder.same_folder(folder, workdir):
                    marker = "*" if is_current else " "
                    suffix = f" — {conversation_folder.folder_label(folder)}" if show_all else ""
                    lines.append(f"  {marker} {name} ({session_msg_count(name)} msgs){suffix}")
            count = len(lines)
            hidden = len(sessions) - count
            if show_all:
                lines.insert(0, f"All sessions ({count}):")
            else:
                lines.insert(0, f"Sessions in {conversation_folder.folder_label(workdir)} ({count}):")
                if hidden:
                    lines.append(f"{hidden} more in other folders: /session --all")
            _finish_command("session", "\n".join(lines), done=_session_command_done())
        elif c.startswith("/session "):
            parts = c.split()
            try:
                if len(parts) >= 3 and parts[1] == "export":
                    name = parts[2]
                    out = export_session_markdown(name)
                    _send({"type": "tool_result", "name": "session",
                           "output": f"Exported session '{name}' to {out}", "error": "", "code": ""})
                elif len(parts) >= 4 and parts[1] == "rename":
                    old_name, new_name = parts[2], parts[3]
                    old_path = writable_session_path(old_name)
                    new_path = writable_session_path(new_name)
                    rename_current = same_saved_session(current, old_path)
                    if rename_current or same_saved_session(current, new_path):
                        if await _refuse_live_session_change():
                            return
                    # Renaming is synchronous. No new turn can start before the context changes.
                    _require_session_change_safe(old_path)
                    _require_session_change_safe(new_path)
                    rename_lease = claim_session(new_path)
                    try:
                        notice = rename_session(old_name, new_name)
                        delegate_mailbox.rebind_session(old_path.stem, new_path.stem)
                        if rename_current:
                            window_context.follow_session_rename(str(new_path))
                    finally:
                        del rename_lease
                    _send_session_info()
                    _send_session_list()
                    _send_working_memory()
                    _send({"type": "tool_result", "name": "session",
                           "output": f"Renamed session '{old_name}' to '{new_name}'\n{notice}".rstrip(), "error": "", "code": ""})
                elif len(parts) >= 3 and parts[1] == "delete":
                    name = parts[2]
                    if same_saved_session(current, session_path(name)):
                        raise SessionNameError("Switch to another session before deleting the active session.")
                    old_path = writable_session_path(name)
                    _require_session_change_safe(old_path)
                    notice = delete_session(name)
                    delegate_mailbox.rebind_session(old_path.stem, "")
                    _send_session_list()
                    _send_working_memory()
                    _send({"type": "tool_result", "name": "session",
                           "output": f"Deleted session '{name}'\n{notice}".rstrip(), "error": "", "code": ""})
                else:
                    name = parts[1]
                    target = writable_session_path(name)
                    if await _refuse_live_session_change():
                        return
                    here = "--here" in parts[2:]
                    decision = conversation_folder.decide(target, conversation_folder.current_folder(), here=here)
                    if decision.status == "refuse":
                        _send({"type": "tool_result", "name": "session", "output": "", "error": decision.notice,
                               "code": decision.code, "workspace": decision.folder})
                    else:
                        # Keep channel and background turns out across save, adoption and history replay.
                        async with agent_turn_lock:
                            await _switch_work_session(name, target, decision)
            except (ChannelSessionReadOnly, SessionWriteConflict) as exc:
                _send({"type": "error", "message": str(exc), "code": exc.code})
            except (SessionNameError, OSError, AppshotMediaError) as e:
                _send({"type": "tool_result", "name": "session",
                       "output": "", "error": str(e), "code": ""})
            if _session_command_done():
                _send({"type": "done"})

    async def _switch_work_session(name: str, target: Path, decision: conversation_folder.FolderDecision) -> None:
        conflict_notice = ""
        try:
            await agent.context.save_async()
        except SessionWriteConflict as exc:
            conflict_notice = str(exc)
        candidate = agent.context.stage_session(str(target))
        _park_background_work(candidate)
        # Both switches of a round trip may complete between scheduler ticks.
        if (candidate.session_scope != agent.context.session_scope
                and wakeups.status()["state"] in {"scheduled", "running"}):
            _wakeup_event(wakeups.cancel("session_changed"), "Session wakeup stopped: session_changed.")
        agent.end_session("session_switch")
        agent.reset_conversation()
        agent.context.adopt_session(candidate)
        background_sessions.pop(agent.context.session_scope, None)
        await durable_io(recover_tool_batch, agent.context, task_store, mark=True)
        notice = conversation_folder.apply_decision(agent.context, decision)
        agent.begin_session()
        if not session_exists(name):
            await agent.context.save_async()
        await _send_history()
        await _send_model_info(refresh=True)
        _send_session_info()
        _send_session_list()
        _send_working_memory()
        output = f"Switched to session '{name}'"
        if conflict_notice:
            output += f"\n{conflict_notice}"
        if notice:
            output += f"\n{notice}"
        _send({"type": "tool_result", "name": "session", "output": output, "error": "", "code": ""})

    def _finish_command(name: str, output: str, error: str = "", *, code: str = "", done: bool = True) -> None:
        _send({"type": "tool_result", "name": name, "output": output, "error": error, "code": code})
        if done:
            _send({"type": "done"})

    async def _wakeup_command(c: str) -> None:
        nonlocal latest_user_request
        try:
            _require_local_work_session()
            if c == "/wakeup cancel":
                await _cancel_wakeup()
            elif c == "/wakeup":
                _wakeup_event(wakeups.status(), await _wakeup_status())
            else:
                parts = c.split(maxsplit=3)
                if len(parts) != 4 or parts[1] not in {"after", "every"}:
                    raise ValueError("Usage: /wakeup [cancel | after SECONDS PROMPT | every SECONDS PROMPT]")
                latest_user_request = c[:8000]
                seconds = float(parts[2])
                await _schedule_wakeup(parts[3], delay_seconds=seconds,
                                       interval_seconds=seconds if parts[1] == "every" else 0)
        except ValueError as exc:
            _wakeup_event(wakeups.status(), str(exc))

    def _restart_command(c: str) -> None:
        try:
            _require_local_work_session()
            if c == "/restart cancel":
                _send(restart.cancel())
            elif c == "/restart":
                _send(restart.request())
            else:
                raise ValueError("Usage: /restart [cancel]")
        except ValueError as exc:
            _send({"type": "restart_status", "state": restart.state,
                   "request_id": restart.request_id, "message": str(exc)})

    async def _approval_command(c: str, head: str) -> None:
        # Tier commands remain available while a reply waits for an approval.
        error = ""
        parts = c.lower().split()
        legacy = head == "/yolo"
        action = parts[1] if len(parts) == 2 else ("toggle" if legacy and len(parts) == 1 else "")
        target: ApprovalTier | None = None
        if action == "manual":
            target = "manual"
        elif action == "yolo" or action == "on":
            target = "yolo"
        elif action == "auto":
            target = "auto"
        elif action in {"toggle", "off"}:
            if tools.yolo:
                target = tiers_before_yolo.get("minimal" if minimal_mode.active else "work", "manual")
            else:
                target = tools.approval_tier if action == "off" else "yolo"
        if _isolated_mode_blocks_command(
            c.lower(), bar_active=bar_mode.active,
            minimal_active=minimal_mode.active, local_active=local_mode.active,
        ):
            error = ("YOLO is available in Work and Minimal modes." if legacy
                     else "Approval tiers are available in Work and Minimal modes.")
        elif legacy and action not in {"toggle", "on", "off", "status"}:
            error = "Usage: /yolo [on|off|status]"
        elif not legacy and action not in {"manual", "auto", "yolo", "status"}:
            error = "Usage: /approval manual|auto|yolo|status"
        elif target is not None and (note := _chat_reply_note(head)):
            error = note
        elif target is not None:
            error = await _set_approval_tier(target)
        _send_approval_tier(error)
        if not error and target == "auto":
            from agent.cli.review_commands import public_review_status, review_onboarding

            path = model_settings_path()
            notice = await durable_io(review_onboarding, path, resolve_review_route, "auto")
            if notice:
                enabled, model = await durable_io(public_review_status, path)
                _send(
                    {
                        "type": "approval_shadow_status",
                        "enabled": enabled,
                        "model": model,
                        "error": "",
                        "message": notice,
                    }
                )

    def _voice_command(c: str) -> None:
        # Like /yolo, a control acknowledgement: it works in every mode and
        # during a turn, and is neither a task nor part of the conversation.
        try:
            message, error = execute_voice_command(voice, voice_preferences, shlex.split(c)[1:])
        except ValueError as exc:
            message, error = "", f"Invalid voice command: {exc}"
        voice.report(force=True, message=message, error=error)

    async def _review_settings_command(c: str) -> None:
        from agent.cli.review_commands import public_review_status, review_command

        path = model_settings_path()
        error = message = ""
        try:
            if active_channel.get():
                raise ValueError("请在本机 Astra 客户端设置审查数据外发同意。")
            message = await durable_io(review_command, path, c)
        except ValueError as exc:
            error = str(exc)
        except OSError:
            error = "Could not update approval review settings."
        enabled, model = await durable_io(public_review_status, path)
        _send({"type": "approval_shadow_status", "enabled": enabled, "model": model, "error": error, "message": message})

    def _sip_command() -> None:
        if active_task is not None and not active_task.done():
            _send({"type": "tool_result", "name": "sip", "output": "", "error": "Finish or cancel the current reply before drinking.", "code": ""})
        elif not bar_mode.active:
            _send({"type": "tool_result", "name": "sip", "output": "", "error": "Night bar is not open. Use /bar to enter.", "code": ""})
        else:
            _, output = bar_mode.sip()
            _send_bar_state(output)
        _send({"type": "done"})

    async def _changes_command(c: str) -> None:
        if _reply_done and active_task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await active_task
        if active_task is not None and not active_task.done():
            _send({"type": "tool_result", "name": "changes", "output": "", "error": "Finish or cancel the current reply before viewing changes.", "code": ""})
            if _reply_done:
                _send({"type": "done"})
            return
        _finish_command("changes", *execute_changes_command(agent, c[len("/changes"):].strip()))

    async def _reset_command() -> None:
        nonlocal latest_user_request
        if minimal_mode.active:
            try:
                minimal_mode.reset()
            except SessionWriteConflict as exc:
                _send({"type": "error", "code": exc.code, "message": str(exc)})
                _send({"type": "done"})
                return
            await _send_history()
            await _send_model_info(refresh=True)
            _send_mode_info()
            _send_approval_tier()
            _send_minimal_session_list()
            _send_working_memory()
            _finish_command("minimal", "Minimal session reset. Work context remains parked.")
            return
        if bar_mode.active:
            name = create_bar_session_name()
            bar_mode.switch(bar_session_path(name))
            await _send_history()
            await _send_model_info()
            _send_mode_info()
            _send_bar_session_list()
            _send_bar_state()
            _finish_command("bar", f"Started a new saved bar session: {name}.")
            return
        if local_mode.active:
            name = local_mode.new_session_name()
            local_mode.switch(local_mode.session_path(name))
            await _send_history()
            await _send_model_info()
            _send_mode_info()
            _send_local_mode_info()
            _finish_command(local_mode.tool_name, f"Started a new saved {local_mode.label.lower()} session: {name}.")
            return

        if personal_thread:
            await _send_history()
            _finish_command("reset", "", "个人对话需要保留原来的会话和交付记录。请在项目里新建对话。")
            return
        try:
            await agent.context.save_async()
            candidate = agent.context.stage_session(str(fresh_session_path()), require_new=True)
        except (OSError, SessionNameError) as exc:
            await _send_history()
            hint = f"\n{_SESSION_CONFLICT_RELOAD_HINT}" if isinstance(exc, SessionWriteConflict) else ""
            _send({"type": "error", "code": getattr(exc, "code", "session_reset_failed"),
                   "message": f"{exc}{hint}"})
            _send({"type": "done"})
            return
        await _cancel_manual_reviews()
        question_broker.supersede("Question expired because the conversation was reset.")
        question_followups.clear()
        if wakeups.status()["state"] in {"scheduled", "running"}:
            _wakeup_event(wakeups.cancel("session_reset"), "Session wakeup stopped because the conversation was reset.")
            await _stop_wakeup_turn()
        latest_user_request = ""
        # Reset starts a fresh saved conversation. The old one can still be reopened.
        _park_background_work(candidate)
        current_memory_session = agent.context.session_scope
        memory_store.clear_working(current_memory_session)
        agent.end_session("reset")
        agent.reset_conversation()
        agent.context.adopt_session(candidate)
        agent.begin_session()
        await _send_history()
        await _send_model_info(refresh=True)
        _send_session_info()
        _send_session_list()
        _send_working_memory()
        _send_startup_status()

    async def _compress_command() -> None:
        before = len(agent.context.messages)
        try:
            error = await backend_commands.manual_compression(agent.context)
        except SessionWriteConflict as exc:
            _send({"type": "error", "code": exc.code, "message": str(exc)})
            _send({"type": "done"})
            return
        if error:
            _finish_command("compress", "", error, code="summary_unavailable")
            return
        after = len(agent.context.messages)
        maintenance = _run_memory_consolidation(memory_store)
        await _send_history()
        await _send_model_info()
        summary = (f"Compressed: {before} -> {after} messages ({before - after} removed)"
                   if before > after else "Nothing to compress")
        _finish_command("compress", f"{summary}\nMemory maintenance: {maintenance['expired']} expired, "
                        f"{maintenance['merged_observations']} merged, {maintenance['extracted_observations']} extracted.")

    async def _think_command(c: str) -> None:
        # A command sent beside a streaming reply must not end that reply.
        done = not _reply_in_progress()
        parts = c.split(maxsplit=1)
        window_context = _window().context
        previous = window_context.show_reasoning
        if len(parts) == 1:
            window_context.show_reasoning = not window_context.show_reasoning
        else:
            value = parts[1].strip().lower()
            if value not in {"on", "off"}:
                _finish_command("think", "", "Usage: /think [on|off]", done=done)
                return
            window_context.show_reasoning = value == "on"
        try:
            await window_context.save_async()
        except OSError as exc:
            window_context.show_reasoning = previous
            _finish_command("think", "", str(exc), code=getattr(exc, "code", "session_save_failed"), done=done)
            return
        await _send_model_info()
        _finish_command("think", f"Thinking display: {'ON' if window_context.show_reasoning else 'OFF'}", done=done)

    def _memory_command(c: str) -> None:
        try:
            memory_parts = shlex.split(c)[1:]
        except ValueError as exc:
            memory_parts = []
            output, error = "", f"Invalid memory command: {exc}"
        else:
            output, error = execute_memory_command(
                memory_store,
                memory_parts,
                session_id=_current_memory_session(),
                retainer=agent.memory_retainer,
                consolidation=consolidation,
            )
        _send({"type": "tool_result", "name": "memory", "output": output, "error": error, "code": ""})
        if memory_parts[:1] in (["accept"], ["dismiss"]):
            _send(consolidation.status_event())
        if not error:
            _send_working_memory()
        _send({"type": "done"})

    def _jobs_command(c: str) -> None:
        from agent.cli.jobs_commands import execute_jobs_command

        try:
            job_parts = shlex.split(c)[1:]
            if job_parts[:1] == ["followups"] and any(part.startswith("suggestion-") for part in job_parts):
                raise ValueError("请从个人对话的建议列表查看和处理建议。")
            output, error = execute_jobs_command(
                job_parts, workdir=agent._source_tracking_workdir(),
                request_followups=followup_planner.request_now if followup_planner else None)
        except ValueError as exc:
            output, error = "", f"Invalid jobs command: {exc}"
        _send({"type": "tool_result", "name": "jobs", "output": output, "error": error, "code": ""})
        if active_task is None or active_task.done() or _reply_done:
            _send({"type": "done"})

    async def _guidance_command(c: str) -> None:
        busy = await guidance_command_busy(active_task, _reply_done, manual_reviews, apply_now="--now" in c.split())
        parts = c.split()
        if parts[0] == "/skills" and len(parts) > 1 and parts[1].lower() in {
            "health", "feedback", "flag", "resolve", "dormant", "archive", "broken", "restore",
        }:
            name, output, error = await durable_io(execute_guidance_or_skill_command, agent, skill_store, c, busy=busy)
        else:
            name, output, error = execute_guidance_or_skill_command(agent, skill_store, c, busy=busy)
        _send_startup_status()
        _send({"type": "tool_result", "name": name, "output": output, "error": error, "code": ""})
        if not busy or _reply_done:
            _send({"type": "done"})

    async def _learn_command(c: str) -> None:
        try:
            learn_parts = shlex.split(c)[1:]
        except ValueError as exc:
            _finish_command("learn", "", f"Invalid learn command: {exc}")
            return
        if learn_parts and learn_parts[0].lower() in {"review", "migrate"}:
            if active_task is not None and not active_task.done():
                _send({"type": "tool_result", "name": "learn", "output": "", "error": "Finish or cancel the active task before skill maintenance.", "code": ""})
                return
            if any(not task.done() for task in manual_reviews):
                _send({"type": "learning_review", "message": "A skill review is already running. Use Ctrl+C to cancel it.", "proposal_ids": []})
                return
            task = asyncio.create_task(_run_skill_command(learn_parts), name="manual-skill-review")
            manual_reviews.add(task)
            task.add_done_callback(manual_reviews.discard)
        else:
            output, error = await execute_learning_command(learning_store, skill_store, learn_parts, agent=agent)
            if not learn_parts or learn_parts[0].lower() != "background":
                agent._refresh_skill_catalog(force=True)
                _send_startup_status()
            _send({"type": "tool_result", "name": "learn", "output": output, "error": error, "code": ""})
            if not any(not task.done() for task in manual_reviews):
                _send({"type": "done"})

    async def _computer_command(c: str) -> None:
        try:
            computer_args = shlex.split(c)[1:]
        except ValueError as exc:
            output, error = "", f"Invalid computer command: {exc}"
        else:
            output, error = await execute_computer_command(
                computer_args,
                computer_runtime,
                emit_state=computer_state_emitter.emit,
            )
        _finish_command("computer", output, error)

    async def _connect_command(c: str) -> None:
        nonlocal catalog, current_model_key
        parts = c.split()
        if len(parts) < 3:
            output, error = "", "Usage: /connect <model-name> <base-url> [api-key-env]"
        else:
            api_key_env = parts[3] if len(parts) > 3 else "LLM_API_KEY"
            try:
                probe, settings_path = await create_probe_and_switch(
                    _window(), parts[1], parts[2], api_key_env
                )
            except (OSError, ValueError) as exc:
                _finish_command("connect", "", f"Could not save the connection; current model unchanged: {exc}")
                return
            if probe.ok:
                _schedule_openai_warmup(delay=0.0)
                catalog = configured_model_catalog()
                connected_entry = next((e for e in catalog.entries if e.model_id == parts[1]
                                        and e.base_url.rstrip("/") == parts[2].rstrip("/")), None)
                if connected_entry:
                    current_model_key = connected_entry.key
                output = f"{probe.message}\nSaved profile and startup selection in {settings_path}."
                error = ""
            else:
                output, error = "", f"Connection failed; current model unchanged: {probe.message}"
        _finish_command("connect", output, error)
        await _send_model_info()

    async def _effort_command(c: str) -> None:
        argument = c[len("/effort"):].strip().lower()
        # The window's own client, also while a chat's turn has borrowed agent.llm.
        window_llm = _window().llm
        if not argument:
            output = f"{reasoning_effort_status(window_llm.config)}\n{EFFORT_USAGE}"
            error = ""
        elif argument in REASONING_EFFORTS:
            try:
                set_reasoning_effort(window_llm, argument)
            except OSError as exc:
                output, error = "", f"Could not save reasoning effort; nothing changed: {exc}"
            else:
                output = f"{reasoning_effort_status(window_llm.config)}\nSaved as startup default."
                error = ""
                await _send_model_info()
        else:
            output = ""
            error = f"Unknown reasoning effort: {argument}. {EFFORT_USAGE}"
        _finish_command("effort", output, error)

    async def _ptc_command(c: str) -> None:
        argument = c[len("/ptc"):].strip().lower()
        changing = argument in PTC_MODES
        if changing:
            if note := _chat_reply_note("/ptc"):
                _finish_command("ptc", "", note)
                return
            try:
                save_ptc_mode(argument)
            except OSError as exc:
                _finish_command("ptc", "", f"Could not save the tool form; nothing changed: {exc}")
                return
            agent.code_mode = argument
        elif argument not in ("", "status"):
            _finish_command("ptc", "", f"Unknown tool form: {argument}. {PTC_USAGE}")
            return

        context = _window().context
        current = agent.code_mode_for(context)
        preference = agent.code_mode
        reason = agent.run_code_unavailable() if preference != "native" else ""
        if reason:
            new = f"native (saved default {preference}; run_code cannot run here: {reason})"
        else:
            new = f"{preference} (saved default)"
        output = f"Tool form for this conversation: {current}\nNew conversations: {new}"
        quickjs = uses_quickjs(sandbox)
        if notice := ptc_language_notice(agent, context):
            output += "\n" + notice
        elif current != "native":
            runtime = applied_ptc_runtime(agent, context) or ("quickjs" if quickjs else "python")
            language = "restricted JavaScript (QuickJS)" if runtime == "quickjs" else "Python"
            output += f"\nThis conversation's run_code language is {language}."
        elif not reason and preference != "native" and quickjs:
            output += "\nNew conversations use restricted JavaScript (QuickJS)."
        if quickjs and not reason and (current != "native" or preference != "native"):
            output += " Tools retain Local permissions."
        if not changing:
            output += f"\n{PTC_USAGE}"
        _finish_command("ptc", output)
        if changing:
            await _send_model_info()

    argument_commands = {
        "/permissions": lambda args: backend_commands.permissions(agent.tools.policy, args),
        "/search": functools.partial(backend_commands.search, search_provider_state),
        "/sandbox": lambda args: execute_sandbox_command(sandbox, args, registry=tools, context=_window().context),
        "/vision-tiles": functools.partial(execute_vision_tiles_command, agent),
        "/agents": execute_agents_command,
        "/context-index": functools.partial(execute_context_index_command, agent),
    }

    async def _persona_command(c: str) -> None:
        """The personal thread keeps its own persona: a choice made there is saved with that conversation only."""
        context = _window().context
        before = context.persona_id
        output, error = backend_commands.persona(c, context, own=personal_thread)
        # A running turn saves the choice with its own messages.
        if personal_thread and context.persona_id != before and not _turn_busy():
            try:
                await context.save_async(allow_empty=True)
            except SessionWriteConflict as exc:
                output, error = "", str(exc)
        _finish_command("persona", output, error)

    async def _run_slash_command(c: str, cmd: dict, head: str) -> None:
        # Only these two commands use the CLI's case and whitespace rules.
        name = head if head in backend_commands.EXACT_COMMANDS else c.partition(" ")[0]
        if name == "/changes":
            await _changes_command(c)
        elif name == "/undo" or c == "/retry":
            try:
                await _undo_or_retry_command(c)
            except SessionWriteConflict as exc:
                _send({"type": "error", "code": exc.code, "message": str(exc)})
                _send({"type": "done"})
        elif c in {"/reset", "/compress"}:
            if _history_busy():
                if c == "/reset" and os.getenv("ASTRA_UI_SURFACE") != "gui":
                    await _send_history()  # the terminal cleared its transcript on submit
                _finish_command(name[1:], "", "Finish or cancel the current reply before editing history.",
                                code="busy", done=not _reply_in_progress())
                return
            # A wakeup, peer or channel must not start while we await disk or model I/O.
            async with agent_turn_lock:
                if c == "/reset":
                    await _reset_command()
                else:
                    await _compress_command()
        elif name == "/tasks" or c == "/today":
            _finish_command(name[1:], *await backend_commands.task_list(c, task_store))
        elif name == "/goal":
            await _goal_command(c)
        elif name == "/cancel":
            await _cancel_command(c)
        elif c.startswith("/resume"):
            await _resume_command(c)
        elif name == "/handoff":
            path = _save_handoff(agent, task_store, notes=c[len("/handoff"):].strip(), window=_window())
            _finish_command("handoff", f"Saved redacted session handoff to {path}" if path else "",
                            "" if path else "Failed to save session handoff; see backend log.")
        elif name == "/think":
            await _think_command(c)
        elif c == "/tools":
            details = sorted(agent.tools.describe(), key=lambda item: item["name"])
            _finish_command("tools", "\n".join(f"{item['name']} [{item['risk']}]" for item in details))
        elif c.startswith("/memory"):
            _memory_command(c)
        elif c.split(maxsplit=1)[0] == "/jobs":
            _jobs_command(c)
        elif c.split(maxsplit=1)[0] in {"/guidance", "/skills"}:
            await _guidance_command(c)
        elif name == "/learn":
            await _learn_command(c)
        elif name == "/browser":
            _finish_command("browser", *await execute_browser_command(c.split()[1:], tools))
        elif name == "/computer":
            await _computer_command(c)
        elif c == "/health":
            _finish_command("health", build_health_report(_window().llm.config, agent.tools, _window().context.max_prompt_tokens, sandbox))
        elif name == "/doctor":
            from agent.cli.diagnostics import build_doctor_report

            section = c.split(maxsplit=1)[1] if " " in c else ""
            _finish_command("doctor", await build_doctor_report(agent, sandbox, mcp_manager, section))
        elif name == "/diagnostics":
            from agent.cli.diagnostics import build_runtime_diagnostics

            section = c.split(maxsplit=1)[1] if " " in c else ""
            _finish_command("diagnostics", build_runtime_diagnostics(
                agent, startup_profile=startup_profile_report, mcp_manager=mcp_manager,
                task_store=task_store, process_manager=process_manager, section=section,
            ))
        elif name == "/maintenance":
            await _maintenance_command(c)
        elif name in argument_commands:
            generation = sandbox.selection_generation if name == "/sandbox" else None
            handler = argument_commands[name]
            try:
                threaded = name == "/sandbox" and runs_in_thread(backend_commands.command_parts(c)[1:])
            except ValueError:
                threaded = False
            result = (await asyncio.to_thread(backend_commands.argument_command, c, handler)
                      if threaded else backend_commands.argument_command(c, handler))
            switched = generation is not None and sandbox.selection_generation != generation
            if switched and not result[1]:
                if notice := ptc_language_notice(agent, _window().context):
                    result = (result[0] + "\n" + notice, "")
            _finish_command(name[1:], *result)
            if switched:
                await _send_model_info()
        elif name == "/usage":
            context_path = _window().context.session_path
            _finish_command("usage", *execute_usage_command(c[len("/usage"):].strip(),
                                                            session=Path(context_path).stem if context_path else ""))
        elif name == "/budget":
            _finish_command("budget", *execute_budget_command(agent, c[len("/budget"):].strip()))
        elif c == "/mcp":
            _finish_command("mcp", mcp_manager.report())
        elif head.startswith(backend_commands.EXACT_COMMANDS):
            # Previously these prefixes also accepted misspellings. Always finish the request.
            _finish_command(head[1:], "", f"Unknown command: {head}")
        elif c.startswith("/connect"):
            await _connect_command(c)
        elif c.startswith("/model"):
            await _model_command(c, cmd)
        elif name == "/effort":
            await _effort_command(c)
        elif name == "/mode":
            _finish_command("mode", "", legacy_mode_message(c[len("/mode"):].strip().lower()))
        elif name == "/ptc":
            await _ptc_command(c)
        elif c.startswith("/persona"):
            await _persona_command(c)
            await _send_model_info()
        elif name == "/reload":
            try:
                await _reload_command(c)
            except SessionWriteConflict as exc:
                _send({"type": "error", "code": exc.code, "message": str(exc)})
                _send({"type": "done"})
        elif c.startswith("/session"):
            await _session_command(c)
        elif c.startswith("/conclave"):
            await _handle_conclave(c, _send, agent)
            _send({"type": "done"})
        else:
            _send({"type": "tool_result", "name": "command", "output": "",
                   "error": "Unknown command. Use /help to see available commands.", "code": ""})
            if active_task is None or active_task.done():
                _send({"type": "done"})

    async def _handle_command_frame(cmd: dict) -> None:
        raw_command = cmd.get("cmd")
        if not isinstance(raw_command, str):
            _send({
                "type": "error",
                "message": "Invalid command event: expected a string field 'cmd'.",
            })
            _send({"type": "done"})
            return
        c = raw_command.strip()
        if c == "/retry" and os.getenv("ASTRA_UI_SURFACE") == "gui":
            state = response_versions.state()
            if state["targets"]:
                await _response_operation({"type": "response_regenerate", "request_id": uuid.uuid4().hex,
                                           "branch_id": state["branch_id"], "revision": state["revision"],
                                           "source_ref": state["targets"][-1]["source_ref"]})
            else:
                _finish_command("retry", "", "No complete reply is available to regenerate.")
            return
        try:
            workflow = workflow_message(c)
            if workflow is not None:
                _require_local_work_session()
                if active_task is not None and not active_task.done() and not _reply_done:
                    _send({"type": "error", "message": "Finish or cancel the active task before starting a command workflow."})
                else:
                    await _launch_message(workflow, c)
                return
            c = normalize_direct_command(c)
        except (ValueError, RuntimeError) as exc:
            _send({"type": "error", "message": str(exc)})
            _send({"type": "done"})
            return
        if c == "/wakeup" or c.startswith("/wakeup "):
            await _wakeup_command(c)
            return
        if c == "/peers" or c.startswith("/peers "):
            await _peers_command(c[len("/peers"):].strip())
            return
        if c == "/restart" or c.startswith("/restart "):
            _restart_command(c)
            return
        if (restart.draining and c.split(maxsplit=1)[:1] not in (["/cancel"], ["/yolo"], ["/approval"], ["/voice"])
                and not _is_setting_command(c)):
            _send({"type": "restart_status", "state": restart.state,
                   "request_id": restart.request_id,
                   "message": "Restart is pending; use /restart cancel before changing the session."})
            return
        head = c.split(maxsplit=1)[0].lower() if c else ""
        if c in {"/reset", "/compress"}:
            # A reply can still be saving its old message count after
            # the UI receives done. Finish it before checking who owns the agent.
            await _await_finished_reply()
        if (head in AGENT_COMMANDS or local_mode.matches(head)) and (note := _chat_reply_note(head)):
            if head == "/reset":
                await _send_history()  # the terminal clears its transcript as it sends /reset
            _send({"type": "tool_result", "name": head[1:], "output": "", "error": note, "code": "busy"})
            _send({"type": "done"})
            return
        work_reset = c == "/reset" and not (bar_mode.active or minimal_mode.active or local_mode.active)
        if (c.lower().split(maxsplit=1)[:1] not in (["/learn"], ["/yolo"], ["/approval"], ["/cancel"], ["/voice"])
                and head != "/mode" and not _is_setting_command(c) and not work_reset):
            await _cancel_manual_reviews()
        if head in {"/yolo", "/approval"} and not _is_review_settings_command(c):
            await _approval_command(c, head)
        elif head == "/voice":
            _voice_command(c)
        elif _is_memory_setting(c):
            _memory_setting_command(c)
        elif _is_review_settings_command(c):
            await _review_settings_command(c)
        elif is_weixin_command(c):
            await weixin_commands.handle(c)
        elif c == "/bar" or c.startswith("/bar "):
            await _bar_command(c)
        elif c == "/minimal" or c.startswith("/minimal "):
            await _minimal_command(c)
        elif local_mode.matches(c):
            await _local_command(c)
        elif c == "/sip":
            _sip_command()
        elif _isolated_mode_blocks_command(
            c, bar_active=bar_mode.active, minimal_active=minimal_mode.active, local_active=local_mode.active,
        ):
            mode_name = "bar" if bar_mode.active else ("minimal" if minimal_mode.active else local_mode.tool_name)
            _finish_command(mode_name, "", f"This command belongs to the work context. Use /{mode_name} leave first.")
        else:
            await _run_slash_command(c, cmd, head)

    async def _continue_suggestion(run_id: object) -> None:
        from agent.runtime.followups.suggestions import finish_selection, reserve_selection
        from agent.runtime.instance_lock import InstanceLock

        if (not isinstance(run_id, str) or not re.fullmatch("[0-9a-f]{32}", run_id)
                or followup_planner is None or _idle_personal() is None):
            _send({"type": "error", "message": "请在空闲的个人对话中继续这条建议。"})
            return
        jobs = followup_planner.store.jobs
        try:
            with InstanceLock(jobs.root / "personal-delivery.lock"):
                item = await durable_io(reserve_selection, jobs, run_id, time.time())
                push = {"run_id": run_id, "job_id": item["job_id"], "run_state": "completed",
                        "spec": {"kind": "followup", "assistance": True}, "already_read": True}
                saved = await thread_recorder(agent, agent_turn_lock, _send)(push, "", item["material"])
                await durable_io(finish_selection, jobs, run_id, time.time(), saved)
        except Exception:
            # The writer may have saved the message. Recovery checks its provenance, never replay the click.
            _send({"type": "error", "message": "无法确认建议是否已写入，请查看个人对话和建议列表。"})
            return
        if not saved:
            _send({"type": "error", "message": "个人对话忙，建议仍在列表里。"})
            return
        text = CONTINUE_SUGGESTION
        _send({"type": "gui_user", "text": text})
        await _launch_message(Msg(sender="user", role="user", content=[ContentBlock.text(text)]), text)

    async def _handle_message_frame(cmd: dict) -> None:
        nonlocal latest_user_request
        completions.user_turn()
        note_interaction(state_dir())
        if isinstance(cmd.get("text"), str):
            latest_user_request = cmd["text"][:8000]
        if cmd.get("appshots") or ("submission_id" in cmd and os.getenv("ASTRA_UI_SURFACE") != "gui"):
            if active_wakeup and active_task is not None and not active_task.done():
                _wakeup_event(wakeups.cancel("user_interrupted"), "Wakeup stopped for your new request.")
                await _stop_wakeup_turn()
            await appshot_admission.submit(cmd)
            return
        text = cmd.get("text")
        if not isinstance(text, str):
            _send({
                "type": "error",
                "message": "Invalid message event: expected a string field 'text'.",
            })
            _send({"type": "done"})
            return
        sid = cmd.get("submission_id") if os.getenv("ASTRA_UI_SURFACE") == "gui" else None
        if sid:
            receipt = gui_submissions.begin(cmd)
            if receipt is not None:
                _send(receipt)
                return
        try:
            max_bytes = int(os.getenv("MAX_IMAGE_UPLOAD_BYTES", str(10 * 1024 * 1024)))
            # The GUI authorizes selected files in the main process. Never infer
            # a second, unapproved attachment from the renderer's message text.
            selected = cmd.get("image_paths", [] if os.getenv("ASTRA_UI_SURFACE") == "gui" else None)
            blocks = build_user_message_content(
                text, max_bytes=max_bytes, image_paths=selected,
                on_notice=lambda message: _send({"type": "attachment_notice", "message": message}),
            )
            msg = Msg(sender="user", role="user", content=blocks)
            if sid:
                msg.metadata["submission_id"] = sid
            accepted = await _launch_message(msg, text, human_text=text, original_input=True)
        except Exception as exc:
            accepted = False
            _send({"type": "error", "message": str(exc)})
        if sid:
            _send(gui_submissions.finish(sid, accepted))

    async def _handle_image_frame(cmd: dict) -> None:
        nonlocal latest_user_request
        sid = cmd.get("submission_id") if os.getenv("ASTRA_UI_SURFACE") == "gui" else None
        if sid:
            receipt = gui_submissions.begin(cmd)
            if receipt is not None:
                _send(receipt)
                return
        completions.user_turn()
        try:
            latest_user_request = str(cmd.get("prompt", ""))[:8000]
            max_bytes = int(os.getenv("MAX_IMAGE_UPLOAD_BYTES", str(10 * 1024 * 1024)))
            command = f"/image {cmd.get('path', '')} {cmd.get('prompt', '')}".strip()
            blocks = build_image_message_content(
                cmd.get("path", ""),
                cmd.get("prompt", ""),
                max_bytes=max_bytes,
                original_command=command,
                on_notice=lambda message: _send({"type": "attachment_notice", "message": message}),
            )
            msg = Msg(sender="user", role="user", content=blocks)
            if sid:
                msg.metadata["submission_id"] = sid
            accepted = await _launch_message(msg, command,
                                             human_text=str(cmd.get("prompt") or ""), original_input=True)
        except Exception as e:
            accepted = False
            _send({"type": "error", "message": str(e)})
        if sid:
            _send(gui_submissions.finish(sid, accepted))

    async def _handle_provider_frame(cmd: dict) -> None:
        if cmd["type"] == "refresh_models":
            provider_id = str(cmd.get("provider_id", ""))
            if not provider_id:
                await _send_model_info()  # Opening the provider list performs no network I/O.
            elif provider_id not in catalog_tasks or catalog_tasks[provider_id].done():
                catalog_tasks[provider_id] = asyncio.create_task(_refresh_provider(provider_id, bool(cmd.get("force"))))
        elif cmd["type"] == "connect_provider":
            if restart.draining:
                _send({"type": "connection_result", "request_id": str(cmd.get("request_id") or ""),
                       "error": "Restart is pending. Cancel it before changing connections."})
                return
            if "connect" not in catalog_tasks or catalog_tasks["connect"].done():
                catalog_tasks["connect"] = asyncio.create_task(_connect_provider(dict(cmd)),
                    name="connection:" + str(cmd.get("request_id", "")))
            else:
                _send({"type": "connection_result", "request_id": str(cmd.get("request_id", "")),
                       "error": "A connection request is still running."})
            cmd.pop("api_key", None)
        else:
            connection_task = catalog_tasks.get("connect")
            if connection_task and connection_task.get_name() == "connection:" + str(cmd.get("request_id", "")):
                connection_task.cancel()

    async def _restart_acknowledged(cmd: dict) -> bool:
        if not restart.acknowledge(str(cmd.get("request_id") or "")):
            return False
        try:
            await agent.context.save_async(allow_empty=True)
        except Exception:
            _send(restart.cancel("Restart cancelled because the session could not be saved."))
            return False
        return True

    async def _shutdown() -> None:
        global _runtime_event_stream
        wakeups.cancel("backend_closed")
        lifecycle_task.cancel()
        try:
            await lifecycle_task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Lifecycle loop exited before shutdown (%s)", type(exc).__name__)
        await idle_compactor.close()
        if wiki_commands:
            await asyncio.gather(*wiki_commands, return_exceptions=True)
        await wiki.close()
        await skill_reviews.close()
        if jobs_host is not None:
            await jobs_host.close()
        await channel_manager.stop()
        await personal_messages.drain()
        if followup_planner is not None:
            await followup_planner.close()
        pending_startup = [task for task in [*startup_tasks, *catalog_tasks.values()] if not task.done()]
        for task in pending_startup:
            task.cancel()
        if pending_startup:
            await asyncio.gather(*pending_startup, return_exceptions=True)
        await _cancel_manual_reviews()
        pending_goals = [task for task in (*goal_tasks, *delivery_actions) if not task.done()]
        for task in pending_goals:
            task.cancel()
        if pending_goals:
            await asyncio.gather(*pending_goals, return_exceptions=True)
        question_broker.close("Backend is shutting down.")
        if active_task is not None and not active_task.done():
            active_task.cancel()
            if active_task_persisted and task_store is not None and active_task_id:
                await durable_io(task_store.request_cancel, active_task_id)
            with suppress(asyncio.CancelledError, Exception):
                await active_task
        # After the turn has ended: it says there that the tasks it was on are not finished.
        if peer_link is not None:
            with suppress(Exception):
                peer_link.leave()
        await agent.code_runtime.close()
        pending_resolutions = list(approval_resolutions.values())
        for resolution in pending_resolutions:
            resolution.cancel()
        if pending_resolutions:
            await asyncio.gather(*pending_resolutions, return_exceptions=True)
        if approval_audits:
            await asyncio.gather(*list(approval_audits), return_exceptions=True)
        if shadow_reviewer is not None:
            await shadow_reviewer.close()
        if approval_inbox is not None:
            await durable_io(approval_inbox.close)
        await delegate_mailbox.cancel_all()
        with suppress(Exception):
            await voice.close()
        try:
            if computer_runtime is not None:
                await computer_runtime.shutdown()
        except Exception as exc:  # noqa: BLE001 - remaining shutdown cleanup must continue
            logger.warning("Computer Use shutdown failed error_type=%s", type(exc).__name__)
        finally:
            try:
                if not agent.context.session_write_conflicted:
                    await agent.context.save_async()
            except (SessionWriteConflict, SessionSaveError) as exc:
                _send({"type": "error", "code": exc.code, "message": str(exc)})
            finally:
                agent.end_session("terminal_output_failure" if terminal_output_failed else "shutdown")
            if not bar_mode.active:
                _save_handoff(agent, task_store)
                _run_memory_consolidation(memory_store)
            if browser_backend is not None:
                stop_browser = tools.get("browser_stop")
                if stop_browser is not None:
                    await stop_browser.fn()
            await agent.close_external_memory()
            await mcp_manager.close()
            close = getattr(sandbox, "close", None)
            if close:
                await close()
            _runtime_event_stream = None

    from agent.cli.desktop_permissions import DesktopPermissions, EditorRowError, SettingsConflict, display, revision
    async def delivery_action(frame: dict) -> None:
        """Handle one confirmed intent. Keep the command reader free to answer open_conversation."""
        nonlocal delivery_revision
        reply = {"type": "delivery_action_result", "request_id": frame.get("request_id")}
        try:
            if (not personal_thread or active_channel.get() or os.getenv("ASTRA_UI_SURFACE") != "gui"
                    or restart.draining or _response_regenerating or bar_mode.active or minimal_mode.active or local_mode.active
                    or frame.get("branch_id") != agent.context.branch_id):
                raise ValueError("请切回派发任务的 Lyra 回复版本后再操作。")
            task_id, version = frame.get("task_id"), frame.get("version")
            operation, text = frame.get("operation_id"), frame.get("text")
            if (not isinstance(task_id, str) or not isinstance(version, str) or not isinstance(operation, str)
                    or not isinstance(text, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,64}", operation)
                    or not task_id or "#" in task_id
                    or not version.startswith(task_id + "#") or len(version) > 200 or len(text) > MAX_TEXT):
                raise ValueError("无效的交付请求。")
            link = _peer()
            if frame.get("action") == "review" and not text:
                await durable_io(link.request_review, task_id, version, operation)
                peer_clock["inbox"] = 0.0
            elif frame.get("action") == "supplement" and text.strip():
                result = json.loads(await _peer_send(text, task_id=version, _receipt=operation))
                if result.get("sent") is False:
                    _send({**reply, "error": "执行方已停下，补充要求尚未发送。请等 Lyra 收到停止原因后再继续。"})
                    return
                delivery_revision += 1
            else:
                raise ValueError("无效的交付操作。")
            reply["result"] = True
        except PeerVersionMismatch:
            reply["error"] = "执行会话当前打开了其他回复版本，补充要求未发送。请先切回接收任务的回复版本。"
        except (ValueError, sqlite3.Error, OSError):
            # No local paths or external process errors in a reply also returned to a phone.
            reply["error"] = "交付已变化或执行方不可用。请刷新核对，勿重复发送。"
        except Exception:
            logger.exception("delivery operation failed")
            reply["error"] = "未能确认结果，请先刷新查看任务。"
        _send(reply)

    permissions_panel = DesktopPermissions(sandbox, model_settings_path())

    async def desktop_permissions(frame: dict) -> None:
        request_id = frame.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,64}", request_id):
            return
        reply: dict = {"type": "desktop_permissions_result", "request_id": request_id}
        generation = sandbox.selection_generation
        try:
            if os.getenv("ASTRA_UI_SURFACE") != "gui" or active_channel.get():
                raise ValueError("权限设置仅可在本机桌面操作。")
            request = frame.get("request")
            if not isinstance(request, dict):
                raise ValueError("无效的权限设置请求。")
            isolated = bar_mode.active or minimal_mode.active or local_mode.active
            identity = _question_identity()
            scope = revision(permissions_panel.instance, identity["session_scope"], isolated,
                             minimal_mode.active, local_mode.active)
            sandbox_allowed = not (isolated or restart.draining or _response_regenerating or _chat_reply_note("/sandbox"))
            result: dict
            tier_allowed = not (bar_mode.active or local_mode.active or _chat_reply_note("/approval") or _response_regenerating)
            if request.get("action") == "tier":
                if request.get("scope") != scope:
                    raise SettingsConflict()
                tier = request.get("value")
                if tier not in ("manual", "auto", "yolo"):
                    raise ValueError("未知的审批档位。")
                if not tier_allowed:
                    raise ValueError("当前会话暂时不能切换审批档位。")
                warning = await _set_approval_tier(tier, check=permissions_panel.check_installation)
                _send_approval_tier(warning)
                result = {"warning": warning}
            elif request.get("action") == "sandbox":
                # Keep the route change on the owning event loop, as for the interactive command.
                result = permissions_panel.handle(request, scope=scope, sandbox_allowed=sandbox_allowed)
            else:
                result = await durable_io(permissions_panel.handle, request, scope=scope, sandbox_allowed=sandbox_allowed)
            if request.get("action") == "overview":
                result.update(tierAllowed=tier_allowed, sessionLabel=display(identity["session_id"]))
            if result.get("sandbox") and ptc_language_notice(agent, _window().context):
                result["sandbox"]["detail"].append(
                    "当前对话的 run_code 语言与沙箱不一致。请切回原沙箱，或在对话空闲时执行 /guidance refresh --now。"
                )
            reply["result"] = result
        except EditorRowError as exc:
            reply["result"] = {"error": display(str(exc)), "field": exc.field}
        except SettingsConflict as exc:
            reply["result"] = {"error": str(exc), "conflict": True}
        except (ValueError, OSError) as exc:
            reply["result"] = {"error": display(str(exc)) if isinstance(exc, ValueError) else "无法访问设置，请重新载入。"}
        except Exception:
            reply["result"] = {"error": "权限设置无法完成，请重新载入核实结果。"}
        if _event_writer is not None:
            await _event_writer.send_async(reply, private=True)
        else:
            _write_event(reply)
        if sandbox.selection_generation != generation:
            await _send_model_info()

    lifecycle_task = asyncio.create_task(_lifecycle_tick(), name="session-lifecycle")
    try:
        async for cmd in backend_protocol.read_frames(sys.stdin.readline, _send):
            kind = cmd.get("type")
            if kind == "exit":
                terminal_output_failed = cmd.get("reason") == "terminal_output_failure"
                break
            if kind in {"response_regenerate", "response_select"}:
                await _response_operation(cmd)
            elif kind == "rewind":
                await _rewind(cmd)
            elif _response_regenerating and backend_protocol.reject_regenerating_input(cmd, gui_submissions, _send):
                continue
            elif kind == "delivery_action":
                if delivery_actions:
                    _send({"type": "delivery_action_result", "request_id": cmd.get("request_id"),
                           "error": "上一个交付操作尚未结束，请稍候。"})
                else:
                    operation = asyncio.create_task(delivery_action(cmd))
                    delivery_actions.add(operation)
                    operation.add_done_callback(delivery_actions.discard)
            elif kind == "desktop_permissions":
                await desktop_permissions(cmd)
            elif kind == "ui_query":
                await backend_protocol.answer_ui_query(cmd, agent, _send)
            elif kind == "restart_ack":
                if await _restart_acknowledged(cmd):
                    exit_code = RESTART_EXIT_CODE
                    _wakeup_event(wakeups.cancel("backend_restarted"), "Session wakeups stop on backend restart.")
                    break
            elif kind == "performance_ack":
                profile = current_profiler()
                if profile is not None:
                    profile.acknowledge(cmd.get("samples"))
            elif kind == "tool_approval_response":
                backend_protocol.handle_approval_reply(cmd, resolve_tool_approval)
            elif kind == "event_replay":
                _replay_events(cmd)
            elif kind in desktop_answers:
                desktop_answers[kind](cmd)
            elif kind in {"user_question_response", "user_question_editing", "user_question_cancel"}:
                backend_protocol.handle_question_reply(cmd, question_broker, _send)
            elif kind == "submission_status":
                backend_protocol.send_submission_status(cmd, gui_submissions, appshot_admission, _send)
            elif kind == "continue_suggestion":
                await _continue_suggestion(cmd.get("run_id"))
            elif kind == "message":
                await _handle_message_frame(cmd)
            elif kind == "image":
                await _handle_image_frame(cmd)
            elif kind in {"refresh_models", "connect_provider", "cancel_connection"}:
                await _handle_provider_frame(cmd)
            elif kind == "command":
                try:
                    await _handle_command_frame(cmd)
                except Exception as exc:
                    # A failed command must not take down the protocol or imply
                    # that a concurrent reply ended. Never replay it automatically.
                    logger.error("Backend command failed (%s)", type(exc).__name__)
                    _finish_command("command", "", "命令执行出错，请核对当前状态后再继续。",
                                    code="command_failed", done=not _reply_in_progress())
    finally:
        await _shutdown()

    return exit_code


def _replay_events(cmd: dict) -> None:
    after_cursor = _positive_int(cmd.get("after_cursor")) or 0
    limit = min(_positive_int(cmd.get("limit")) or 500, 2_000)
    if _event_writer is not None:
        _event_writer.replay(after_cursor, limit=limit)
        return
    replayed = (
        _runtime_event_stream.replay(after_cursor, limit=limit)
        if _runtime_event_stream is not None
        else []
    )
    for event in replayed:
        _write_event(event)
    _send({
        "type": "event_replay_complete",
        "after_cursor": after_cursor,
        "next_cursor": (
            int(replayed[-1]["cursor"])
            if replayed
            else after_cursor
        ),
        "cursor": (
            _runtime_event_stream.cursor
            if _runtime_event_stream is not None
            else after_cursor
        ),
        "count": len(replayed),
        "has_more": len(replayed) >= limit,
    })


async def _start_channel_manager(channel_manager: ChannelManager) -> OSError | None:
    """Start optional channels without making their port a CLI singleton.

    OneBot/NapCat uses a reverse-WebSocket listener, so only one backend can
    own a configured port. A second CLI should still be able to use its own
    session and TUI; only the optional channel adapter is skipped there.
    """
    try:
        await channel_manager.start()
    except OSError as exc:
        if is_address_in_use(exc):
            logger.warning(
                "[backend] QQ channel port is already in use; "
                "this CLI remains available without the QQ channel"
            )
            return exc
        # A broken optional channel must not take down the TUI/backend core.
        print(f"[backend] channel startup failed: {type(exc).__name__}", file=sys.stderr, flush=True)
    except Exception as exc:
        # A broken optional channel must not take down the TUI/backend core.
        print(f"[backend] channel startup failed: {type(exc).__name__}", file=sys.stderr, flush=True)
    return None


def _send(event: dict):
    """Send one enveloped JSON event to the Ink TUI."""
    if _event_writer is not None:
        _event_writer.send(event)
        return
    if _runtime_event_stream is not None:
        try:
            event = _runtime_event_stream.publish(event)
        except Exception:
            logger.exception("runtime event persistence failed type=%s", event.get("type", ""))
    _write_event(event)


def run() -> int:
    """Run one independent backend process."""
    import faulthandler

    # Dump the Python stack on a native crash (segfault/access violation), so
    # an exit-without-traceback can still be located from the backend log.
    try:
        faulthandler.enable()
    except (OSError, ValueError):
        # Pytest and some embedders replace stderr with an object without a
        # Windows file descriptor; crash diagnostics must not block startup.
        pass
    return asyncio.run(main()) or 0


if __name__ == "__main__":
    raise SystemExit(run())
