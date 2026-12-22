"""Opt-in skill review settings and annotations on the existing skill usage ledger."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import math
from pathlib import Path
from uuid import uuid4

from agent.cli import memory_consolidation_preferences as selection
from .json_preferences import update_preferences
from .learning_scope import learning_scope, scope_key
from .paths import sessions_dir, state_dir
from .session_identity import session_key
from .skill_health import _update, _usage
from .skill_learning import LearnedSkills, _now
from .skill_provenance import library_id
from .skill_review_evidence import evidence, excerpt, local_session
from .wiki.common import local_day

HELP = """ /learn background [off|suggest|auto]
 /learn background resume <name>
 /learn background model <key|default>
 /learn background allow <destination-id> | revoke
 /learn background budget <daily-requests> [daily-cost]"""


class Review:
    def __init__(self, agent):
        self.agent = agent
        self.skills, self.tasks = agent.skill_store, agent.task_store
        self.learning = getattr(agent, "_learning_store", None)
        self.memory = getattr(agent, "memory_store", None)
        self.workspace = Path(agent._source_tracking_workdir()).resolve()
        self.directory = sessions_dir().resolve()
        self.scope = scope_key(learning_scope(self.workspace))
        self.learned = LearnedSkills(self.skills, recover=False)
        # The local owner is scoped by the installation, task journal and session namespace.
        owner = (state_dir(), self.directory, self.tasks.path, self.skills.root)
        self.owner = sha256("".join(library_id(p) for p in owner).encode()).hexdigest()
        self.path = self.learned._state_path(self.learned.home / "review" / self.owner / (self.scope + ".json"))

    def state(self):
        return selection._read_settings(self.path)

    def update(self, change):
        update_preferences(self.path, change, keep_unreadable=True)

    def enabled(self, state):
        return (state.get("mode") in ("suggest", "auto") and self.learning is not None and self.learning.mode() != "off"
                and self.skills is self.agent.skill_store and self.tasks is self.agent.task_store
                and self.skills.can_read(self.workspace) and self.agent._source_tracking_workdir() == self.workspace)

    def rows(self):
        return _usage(self.learned)["scopes"].get(self.scope, {})

    def flags(self, row):
        return [f for f in row.get("flags", []) if f.get("review") == self.owner and not f.get("closed")]

    def command(self, args):
        from .skill_review_idle import choose, model_key, route_for

        if not self.skills.can_read(self.workspace):
            raise ValueError("Project skills are disabled until the project is trusted.")

        def edit(data):
            if args in (["off"], ["suggest"], ["auto"]):
                if "off" in (data.get("mode", "off"), args[0]):
                    data.update(mode=args[0], since=_now(), after=self.tasks.skill_review_runs()[0], watches=[])
                else:
                    data["mode"] = args[0]
            elif args[0] == "resume" and len(args) == 2:
                name = self.skills._validate_name(args[1])
                with self.learned.locked():
                    index = self.learned._state()
                    paused = index.get("curation_paused", {}).get(self.scope, {})
                    if not paused.pop(name, None):
                        raise ValueError("该技能未暂停后台整理。")
                    self.learned._json(self.learned.home / "index.json", index)
            elif args == ["revoke"]:
                data.pop("egress", None)
            elif args[0] == "model" and len(args) == 2:
                old = model_key(data)
                if args[1] == "default":
                    data.pop("model", None)
                else:
                    data["model"] = selection._require_destination(choose({"model": args[1]})).entry.key
                if model_key(data) != old:
                    data.pop("egress", None)
            elif args[0] == "allow" and len(args) == 2:
                selected = choose(data)
                dest = selection._require_destination(selected)
                if args[1] != dest.identifier:
                    raise ValueError("目的地已变化，请重新查看 /learn background。")
                if not dest.local:
                    route = route_for(selected)
                    data["egress"] = {**dest.fields, "consent": uuid4().hex, "route": route.destination.identifier,
                                      "bodies": data.get("mode") == "auto",
                                      "key": selected.status.model}
            elif args[0] == "budget" and len(args) in (2, 3):
                count = int(args[1])
                cost = float(args[2]) if len(args) == 3 else None
                if count < 0 or (cost is not None and (not math.isfinite(cost) or cost < 0)):
                    raise ValueError("预算须为非负数。")
                data.update(limit=count, cost_limit=cost)
            else:
                raise ValueError(HELP)
            data.update(generation=uuid4().hex, pause="")

        if args:
            self.update(edit)
        data = self.state()
        selected = choose(data)
        status = selected.status
        counters = data.get("usage", {})
        if counters.get("day") != local_day(datetime.now().timestamp()):
            counters = {}
        reason = ("learning_off" if self.learning is None or self.learning.mode() == "off" else "off" if not self.enabled(data)
                  else status.reason or data.get("pause") or "无")
        expired = sum(bool(f.get("expired") and not f.get("shown")) for r in self.rows().values() for f in self.flags(r))
        notes = []
        index = self.learned._state()
        if data.get("mode") == "auto":
            notes.append("auto 会自主改写、合并或归档模型维护的技能，可能误改。可用 /learn history 查看和撤销。")
            notes.append("本模式下 allow 还授权发送 SKILL.md 正文、名称、描述和健康计数，不含附件正文或历史来源。")
            if selected.destination and not selected.destination.local and data.get("egress", {}).get("bodies") is not True:
                notes.append(f"正文整理暂停 (egress_scope)。授权请用 /learn background allow {status.destination_id}")
            log = data.get("curation", {})
            notes.append(f"今日整理 {int(bool(counters.get('curation')))}/1 · 上次整理 {log.get('last', '无')}")
            notes.extend(f"{name} · {why}" for name, why in log.get("skipped", {}).items())
            for name, item in log.get("versions", {}).items():
                if (item.get("status") in ("failed", "solo")
                        and item["digest"] == index["skills"].get(name, {}).get("digest")):
                    notes.append(f"{name} · {item['status']} · {item['reason']}")
        for name in index.get("curation_paused", {}).get(self.scope, {}):
            notes.append(f"{name} 整理已暂停。恢复请用 /learn background resume {name}")
        detail = "".join(note + "\n" for note in notes)
        return (f"技能复盘 {data.get('mode', 'off')} · 暂停原因 {reason}\n"
                f"技能库 {self.skills.root} · 工作区 {self.workspace} · {learning_scope(self.workspace)['platform']}\n"
                f"模型来源 {'单独指定' if data.get('model') else '跟随记忆整理'} · {model_key(data) or 'no_model'}\n"
                f"目的地 {status.endpoint_host or '未配置'} · {status.destination_id} · {status.egress}\n"
                "单独授权后可发送技能名和版本、脱敏的工具参数与失败摘录、后续用户反馈摘录。"
                "本地端点也可能转发请求。\n"
                f"今日请求 {counters.get('requests', 0)}/{data.get('limit', 4)} · 费用 "
                f"{'未知' if counters.get('unknown') else counters.get('spent', 0)} "
                f"{counters.get('currency', '')} · 金额上限 {data.get('cost_limit') if data.get('cost_limit') is not None else '未设'}\n"
                f"未展示即换版失效 {expired}\n{detail}{HELP}")

    def publish(self, anchor, proof, issues):
        """Only verified references and the model's hypothesis can become a flag."""
        if not self.enabled(self.state()):
            return
        current = evidence(self, anchor, previous=proof)
        if not current:
            return
        calls = {c["id"] for c in current[1]["calls"]}
        if not isinstance(issues, list) or len(issues) > 2:
            return
        additions = []
        for issue in issues:
            if not isinstance(issue, dict) or set(issue) != {"step", "hypothesis"}:
                return
            note = issue["hypothesis"]
            if not isinstance(note, str) or not note or note != excerpt(note) or "\n" in note or "\r" in note:
                return
            if not isinstance(issue["step"], str) or (issue["step"] not in calls and not (
                    issue["step"] == "" and proof["feedback"])):
                return
            if any(quote in note for quote in current[1]["feedback"]):
                return
            if any(f["note"] == note for f in additions):
                continue
            additions.append({"review": self.owner, "id": "f" + uuid4().hex[:10], "file": "SKILL.md",
                              "digest": anchor["version"], "note": note, "source": anchor, "proof": proof,
                              "step": issue["step"]})

        def add(row):
            flags = row.setdefault("flags", [])
            if any(f.get("review") == self.owner and f.get("source") == anchor and f.get("proof") == proof
                   for f in flags):
                return
            flags.extend(additions)

        if additions:
            _update(self.skills, anchor["name"], add, self.workspace)

    def expire(self, name, version, flags):
        expired = {f["id"] for f in flags if not f.get("expired") and f["digest"] != version
                   and evidence(self, f["source"], previous=f["proof"], allow_changed=True)}
        if expired:
            def mark(row):
                for item in self.flags(row):
                    if item["id"] in expired:
                        item["expired"] = True
            _update(self.skills, name, mark, self.workspace)

    def expire_unseen(self):
        for name, row in self.rows().items():
            flags = [f for f in self.flags(row) if not f.get("expired")]
            if flags:
                try:
                    text = self.skills.view(name, workspace=self.workspace)
                    self.expire(name, sha256(text.encode()).hexdigest(), flags)
                except (OSError, ValueError):
                    continue

    def display(self, stamp):
        if not self.enabled(self.state()) or self.memory is None:
            return ""
        if stamp["scope"] != self.scope or stamp["library"] != library_id(self.skills.root):
            return ""
        ctx = self.agent.context
        path = Path(ctx.session_path).resolve()
        if path.parent != self.directory or not local_session(self.directory, path.stem):
            return ""
        name = stamp["name"]
        flags = self.flags(self.rows().get(name, {}))
        self.expire(name, stamp["version"], flags)
        ids, lines = [], []
        for f in flags:
            if f["digest"] != stamp["version"] or f.get("expired"):
                continue
            current = evidence(self, f["source"], previous=f["proof"])
            if not current:
                continue
            proof, packet, _, _, at = current
            same = session_key(path) == proof["reply"]["session_key"]
            if same and ctx.branch_id != proof["reply"]["branch"]:
                continue
            ids.append(f["id"])
            lines.append(f"[待核实 · 后台复盘] #{f['id']}")
            date = datetime.fromisoformat(at).astimezone().strftime("%m-%d")
            if packet["feedback"]:
                lines.append(f"{date} 那次使用后，用户接着说「{'」「'.join(packet['feedback'])}」" if same else
                             "用户接着回复了一条反馈（在另一会话，原话不在此显示）。")
            call = next((c for c in packet["calls"] if c["id"] == f["step"]), None)
            if call:
                arg = call.get("argument", "")
                if not same:
                    words = arg.split()
                    arg = " ".join(w for i, w in enumerate(words)
                                   if (i == 0 or w.startswith("-")) and "/" not in w and "\\" not in w)
                result = f"退出码 {call['exit_code']}" if "exit_code" in call else call["outcome"]
                lines.append(f"{date} 那次使用 {arg or call['tool']}，{result}。"
                             + (call.get("error", "") if same else ""))
            lines.append(f"复盘推测（未验证）　{f['note']}")
            if len(ids) == 2:
                break
        if not ids:
            return ""
        lines.append("本次任务用到这一步时再核实，用不到就忽略。用只读方式核实（--help、版本号、文档），不要为核实重复执行有副作用的步骤。")
        schemas = self.agent._applied_tool_schemas()
        manage = next((s["function"] for s in schemas or [] if s["function"]["name"] == "skill_manage"), None)
        if schemas is not None and (not manage or "issue_id" not in manage["parameters"]["properties"]):
            lines.append("旧工具清单缺少 resolve。请用户用 /skills resolve 关闭误报，或空闲时 /guidance refresh --now。")
        else:
            lines.append("逐条核实。仅对已证伪的推测，在回复里说明并用 skill_manage(action=resolve, issue_id=编号, note=核实结论)"
                         "关闭对应误报，不为消除误报改写技能。确认有错的那条不要调用 resolve。模型维护的技能直接修正，"
                         "修正后旧标记自动失效。用户维护的技能只在回复里给出修订建议。")
        def shown(row):
            for flag in self.flags(row):
                if flag["id"] in ids:
                    flag["shown"] = True
        if any(f["id"] in ids and not f.get("shown") for f in flags):
            _update(self.skills, name, shown, self.workspace)
        stamp["issues"] = ids
        return "\n".join(lines) + "\n\n"

    def resolve(self, run, name, identity, note):
        if not self.enabled(self.state()) or not note or excerpt(note) != note:
            raise ValueError("Resolution requires an active review and a short verification note.")
        task = self.tasks.get_task(run)
        if not task or task["status"] != "running" or task["session_id"] != self.agent.context.session_scope:
            raise ValueError("Resolution requires the current task.")
        shown = {}
        for step in task["steps"]:
            if step["name"] == "skill_view" and step["status"] == "completed":
                stamp = step["output"].get("_skill_read", {})
                if (stamp.get("name") == name and stamp.get("scope") == self.scope
                        and stamp.get("library") == library_id(self.skills.root)):
                    shown.update(dict.fromkeys(stamp.get("issues", []), stamp["version"]))
        if not identity and len(shown) == 1:
            identity = next(iter(shown))
        identity = identity.removeprefix("#")
        if identity not in shown:
            raise ValueError("Specify one issue_id shown for this skill in the current task.")
        def close(row):
            for f in self.flags(row):
                if f["id"] == identity and shown[identity] == f["digest"]:
                    if not evidence(self, f["source"], previous=f["proof"], allow_changed=True):
                        raise ValueError("Source is no longer available.")
                    f.update(closed=_now(), conclusion=note)
                    return
            raise ValueError("Issue already closed or unavailable.")
        _update(self.skills, name, close, self.workspace)
        return {"issue_id": identity, "status": "resolved", "note": note}
