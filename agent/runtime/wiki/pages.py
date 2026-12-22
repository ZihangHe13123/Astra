"""Validate digest claims and versioned page operations. Render only accepted content."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from copy import copy, deepcopy
from dataclasses import asdict, dataclass
from datetime import date
from hashlib import sha256
import re

from agent.channels.approvals import hide_credentials

from ..token_estimator import estimate_messages_tokens, estimate_value_tokens
from .clean import Evidence, Part
from .common import GRADES, PAGE_SCOPES, PAGE_TYPES, SECTIONS, compact
from .evidence import EvidenceRef, evidence_day, select_evidence
from .prompts import MERGE_PROMPT
from .session import Session

LABELS = {"verified": "已核实", "external": "外部", "assistant": "助手说的"}
PAGE_CHARS = 4000
MAX_WRITES = 8


class MergeTooLarge(Exception):
    """A full digest or its essential page context needs a smaller batch."""


def merge_tokens(text):
    return estimate_messages_tokens([{"role": "system", "content": MERGE_PROMPT},
                                     {"role": "user", "content": text}])


@dataclass
class Claim:
    id: str
    kind: str
    subject: str
    text: str
    date: str
    grade: str
    session: str
    title: str
    project: str
    workspace: str
    refs: list[Evidence]

    def wire(self):
        return asdict(self)


def claim_evidence(refs: Iterable[Evidence]) -> EvidenceRef | None:
    return select_evidence(EvidenceRef(r.grade, r.ts, r.ref) for r in refs if r.ref)


def stage1_stats():
    return {
        "returned": 0,
        "kept": 0,
        "dropped": Counter(),
        "cites_kept": Counter(),
        "cites_removed": Counter(),
        "grades": Counter(),
        "howto": 0,
        "out_of_window": 0,
        "failed_parts": 0,
        "retried_parts": 0,
    }


def string(v, maximum=None):
    return isinstance(v, str) and bool(v.strip()) and (maximum is None or len(v) <= maximum)


def digest(session: Session, part: Part, items: list, claims: dict[str, Claim], stats: dict) -> list[Claim]:
    kept = []
    for i, row in enumerate(items):
        stats["returned"] += 1
        row = row if isinstance(row, dict) else {}
        cites = row.get("cites")
        typed = isinstance(cites, list) and all(isinstance(k, str) for k in cites)
        count = (
            Counter(k[0] for k in cites if isinstance(k, str) and k and k[0] in "uat")
            if isinstance(cites, list)
            else Counter()
        )
        reason = ""
        evidence = []
        selected = None
        if i >= 40:
            reason = "limit"
        elif row.get("kind") not in ("state", "decision", "finding", "open", "howto"):
            reason = "kind"
        elif not string(row.get("subject"), 60):
            reason = "subject"
        elif not string(row.get("text"), 300):
            reason = "text"
        elif not typed or not cites:
            reason = "cites"
        elif any(k not in part.ids or k not in session.clean.evidence for k in cites):
            reason = "invalid_cite"
        else:
            evidence = [session.clean.evidence[k] for k in cites if session.clean.evidence[k].ref is not None]
            selected = claim_evidence(evidence)
            if selected is None:
                reason = "unmapped"
            elif selected.ts is None:
                reason = "undated"
            elif any(hide_credentials(row[k]) != row[k] for k in ("subject", "text")):
                reason = "secret"
        if reason:
            stats["dropped"][reason] += 1
        else:
            assert selected is not None
            c = Claim(
                f"c{len(claims) + 1}",
                row["kind"],
                row["subject"],
                row["text"],
                evidence_day(selected.ts),
                selected.grade,
                session.key,
                session.title,
                session.project or "global",
                session.workspace,
                evidence,
            )
            claims[c.id] = c
            kept.append(c)
            stats["kept"] += 1
            stats["grades"][c.grade] += 1
            stats["howto"] += int(c.kind == "howto")
            accepted = Counter(v.short[0] for v in evidence)
            stats["cites_kept"].update(accepted)
            count.subtract(accepted)
        stats["cites_removed"].update(+count)
    return kept


def words(s: str) -> set[str]:
    result = set(re.findall(r"[a-z]{3,}", s.lower()))
    for run in re.findall(r"[\u3400-\u9fff]+", s):
        result.update(run[i : i + 2] for i in range(len(run) - 1))
    return result


def page_claims(page):
    return {c for section in SECTIONS for line in page[section] for c in line.get("cites", [])}


def is_merge_note(item):
    return isinstance(item, dict) and item.get("op") in ("skip", "read")


def removed_citations(before, after):
    removed = page_claims(before) - page_claims(after)
    if not removed:
        return {}
    lines = sum(1 for section in SECTIONS for row in before[section]
                if row.get("cites") and removed.issuperset(row["cites"]))
    return {"removed": sorted_claim_ids(removed), "uncited_lines": lines}


def line_grade(line, claims):
    return max((claims[c].grade for c in line.get("cites", [])), key=GRADES.index, default=None)


def source_label(claim: Claim) -> str:
    title = claim.title.strip()
    if title and title != claim.session:
        return hide_credentials(claim.title).replace("\n", " ").replace("\r", " ")
    if claim.session.startswith("channel_") and "_private_" in claim.session:
        channel = claim.session.removeprefix("channel_").partition("_private_")[0]
        return {"weixin": "微信私聊", "qq": "QQ 私聊"}.get(channel, f"{channel} 私聊")
    return "个人对话" if claim.session == "personal" else "本机对话"


def _number_ranges(numbers: Iterable[int]) -> str:
    ranges: list[tuple[int, int]] = []
    for number in numbers:
        if ranges and ranges[-1][1] + 1 == number:
            ranges[-1] = (ranges[-1][0], number)
        else:
            ranges.append((number, number))
    return ", ".join(str(first) if first == last else f"{first}–{last}" for first, last in ranges)


def _source_date_range(dates: list[str]) -> str:
    first, last = min(dates), max(dates)
    if first == last:
        return first[5:]
    if first[:4] == last[:4]:
        return f"{first[5:]}～{last[5:]}"
    return f"{first}～{last}"


def render(page, claims, *, rendered_lines=None):
    numbers = {}
    out = ["# " + page["title"], page["summary"]]
    for section, heading in zip(SECTIONS, ("现状", "经过", "没定的事")):
        out.extend(["", "## " + heading])
        for line in page[section]:
            ids = line.get("cites", [])
            refs = "".join(f"[{numbers.setdefault(c, len(numbers) + 1)}]" for c in ids)
            grade = line_grade(line, claims)
            stamp = line["date"] + " " if section == "history" else ""
            marker = "（" + LABELS[grade] + "）" if grade in ("assistant", "external") else ""
            visible = "- " + stamp + line["text"] + (" " + refs if refs else "") + marker
            out.append(visible)
            if rendered_lines is not None:
                rendered_lines.append((line, visible))
    out.extend(["", "出处"])
    # Both the entries within each group and the groups themselves follow
    # first reference order, which is also the order of their numbers.
    groups: dict[tuple[str, str, bool], list[tuple[int, Claim]]] = defaultdict(list)
    for cid, num in numbers.items():
        claim = claims[cid]
        groups[(claim.session, claim.grade, bool(claim.date))].append((num, claim))
    for (_, grade, dated), group in groups.items():
        nums = _number_ranges(number for number, _ in group)
        dates = _source_date_range([claim.date for _, claim in group]) if dated else "日期未知"
        out.append(f"[{nums}] {dates}「{source_label(group[0][1])}」· {LABELS[grade]}")
    return "\n".join(out) + "\n"


def model_page(page):
    return {k: page[k] for k in ("title", "summary", "kind", "scope", "project", *SECTIONS) if k in page}


def address(page):
    """A model-visible binding to this exact page projection, not a write grant."""
    return {"page": page["id"], "version": page["version"], "target": sha256(compact(page).encode()).hexdigest()[:16]}


def version_error(op, prior):
    version = op.get("version")
    if "version" not in op:
        cause = "version_missing"
    elif type(version) is not int:
        cause = "version_type"
    elif version != prior["version"]:
        cause = "version_value"
    else:
        return {}
    result = {"cause": cause, "expected_version": prior["version"],
              "received_type": type(version).__name__ if "version" in op else "missing"}
    if type(version) is int and abs(version) <= 2**31 - 1:
        result["received_version"] = version
    return result


def _leaks(value):
    if isinstance(value, str):
        return hide_credentials(value) != value
    if isinstance(value, dict):
        return any(_leaks(k) or _leaks(v) for k, v in value.items())
    return isinstance(value, list) and any(_leaks(v) for v in value)


def _date(v):
    try:
        return isinstance(v, str) and date.fromisoformat(v).isoformat() == v
    except ValueError:
        return False


def sorted_claim_ids(ids: Iterable[str]) -> list[str]:
    return sorted(set(ids), key=lambda cid: int(cid[1:]))


def rejected_cites(op, claims):
    if not isinstance(op, dict) or op.get("op") == "retire":
        return []
    cited = set()
    if is_merge_note(op) and isinstance(op.get("claims"), list):
        cited.update(k for k in op["claims"] if isinstance(k, str) and k in claims)
    for section in SECTIONS:
        rows = op.get(section)
        if not isinstance(rows, list):
            continue
        for row in rows:
            cites = row.get("cites") if isinstance(row, dict) else None
            if isinstance(cites, list):
                cited.update(cid for cid in cites if isinstance(cid, str) and cid in claims)
    return sorted_claim_ids(cited)


class Wiki:
    def __init__(self, claims: dict[str, Claim], projects: dict[str, str], *, single_line_headings: bool = False):
        self.claims = claims
        self.projects = projects
        self.presented: dict[str, dict] | None = None
        self.catalog: set[str] = set()
        self.pages: dict[str, dict] = {}
        self.single_line_headings = single_line_headings
        self.next_page = 1
        self.stats = {
            "merges": 0,
            "failed_merges": 0,
            "retried_merges": 0,
            "proposed": 0,
            "applied": 0,
            "rejected": Counter(),
            "created": 0,
            "updated": 0,
            "retired": 0,
        }

    def active(self):
        return [rec["versions"][-1] for rec in self.pages.values() if rec["active"]]

    def prompt(self, day, n, new, *, requested=(), input_limit=None):
        workspaces = {c.workspace for c in new}
        projects = {name for name, ws in self.projects.items() if ws in workspaces}
        pages = [p for p in self.active() if p["scope"] == "global" or p.get("project") in projects]
        self.catalog = {p["id"] for p in pages}
        self.presented = {}
        lines = [f"Date: {day} (pass {n})", "Projects: " + ", ".join(sorted(projects)), "", "## New claims"]
        for c in new:
            project = (
                "project " + c.project if c.workspace and self.projects.get(c.project) == c.workspace else "global"
            )
            stamp = c.date or "unknown"
            lines.append(f"{c.id} | {stamp} | {c.grade} | {project} | subject: {c.subject} | {c.kind} | {c.text}")
        requested = self.catalog.intersection(requested)
        if requested:
            lines.extend(["", "This is the single follow-up for the remaining claims. Reassess using the "
                          "current bodies. Previously requested pages: " + ", ".join(sorted(requested))])
        lines.extend(["", "## Page catalog"])
        catalog = {}
        for p in pages:
            scope = "project " + p["project"] if p["scope"] == "project" else "global"
            catalog[p["id"]] = (
                f"{p['id']} | version {p['version']} | {scope} | {p['kind']} | {p['title']} | {p['summary']} | updated {p['updated']}"
            )
        bodies = ["", "## Related pages"]
        available = float("inf") if input_limit is None else input_limit - merge_tokens(
            "\n".join([*lines, *catalog.values(), *bodies]))
        if available < 0:
            raise MergeTooLarge

        terms = [words(c.subject + " " + c.text) for c in new]

        def rank(p):
            tokens = words(" ".join([p["title"], p["summary"], *(r["text"] for r in p["current"])]))
            return p["id"] in requested, sum(bool(t & tokens) for t in terms), p["updated"], p["pass"]

        ranked = sorted(pages, key=rank, reverse=True)
        # Give each represented project a first choice before filling unused space by the same ranking.
        first = {}
        if len(workspaces) > 1:
            for p in ranked:
                if p["scope"] == "project":
                    first.setdefault(p["project"], p["id"])
        priority = set(first.values())
        if priority:
            ranked.sort(key=lambda p: (p["id"] in requested, p["id"] in priority), reverse=True)
        for p in ranked:
            pid = p["id"]
            target = address(p)
            suffix = " | address " + compact(target)
            body = f"\n{pid} version {p['version']}:\n" + compact(model_page(p))
            cost = estimate_value_tokens(suffix) + estimate_value_tokens(body)
            if cost > available:
                if pid in requested or (not requested and pid in priority):
                    raise MergeTooLarge
                continue
            available -= cost
            catalog[pid] += suffix
            bodies.append(body[1:])
            self.presented[pid] = target
        return "\n".join([*lines, *catalog.values(), *bodies])

    def preview(self, operations: list, new: list[Claim], day: str, pass_no: int) -> list[dict]:
        trial = copy(self)
        trial.pages = deepcopy(self.pages)
        trial.stats = deepcopy(self.stats)
        return trial.apply(operations, new, day, pass_no)

    def apply(self, operations: list, new: list[Claim], day: str, pass_no: int):
        new_ids = {c.id for c in new}
        changes = []
        touched = set()
        # The offline evaluator applies the model reply directly, including non-writing notes.
        for i, op in enumerate(item for item in operations if not is_merge_note(item)):
            self.stats["proposed"] += 1
            action = op.get("op") if isinstance(op, dict) else None
            pid = f"p{self.next_page}" if action == "create" else op.get("page") if isinstance(op, dict) else None
            details = {}
            if i >= MAX_WRITES:
                reason = "limit"
            elif isinstance(pid, str) and pid in touched and action in ("update", "retire") and self.pages[pid]["active"]:
                reason = "duplicate_page"
            else:
                reason = self._apply(op, new_ids, day, pass_no, details)
            if reason == "page" and isinstance(pid, str) and re.fullmatch(r"p[1-9][0-9]{0,12}", pid):
                details.update(page=pid, cause="page_not_in_snapshot")
            if reason:
                self.stats["rejected"][reason] += 1
                rejected = {
                    "op": action if action in ("update", "retire", "create") else "invalid",
                    "skipped": reason,
                    "cites": rejected_cites(op, self.claims),
                    **details,
                }
                if isinstance(op, dict) and isinstance(op.get("title"), str):
                    rejected["title"] = hide_credentials(op["title"])[:40]
                if action in ("update", "retire") and isinstance(pid, str) and pid in self.pages:
                    rejected["page"] = pid
                changes.append(rejected)
            else:
                self.stats["applied"] += 1
                assert isinstance(pid, str)
                touched.add(pid)
                change = {"op": action, "page": self.pages[pid]["versions"][-1]}
                if action == "retire":
                    change["reason"] = op["reason"]
                changes.append(change)
        return changes

    def _apply(self, op, new_ids, day, pass_no, details):
        if not isinstance(op, dict) or op.get("op") not in ("create", "update", "retire"):
            return "op"
        if _leaks(op):
            return "secret"
        action = op["op"]
        prior = None
        if action == "create":
            pid = f"p{self.next_page}"
            required = {"op", "title", "summary", "kind", "scope", *SECTIONS}
            if not required <= op.keys() or op.keys() - required - {"project"}:
                return "fields"
            if op["kind"] not in PAGE_TYPES or op["scope"] not in PAGE_SCOPES:
                return "kind_or_scope"
            if op["scope"] == "project" and (
                not isinstance(op.get("project"), str) or op["project"] not in self.projects
            ):
                return "project"
            # An open question can legitimately have no citations. Check the destination
            # against the offered projects even when there are no references to validate.
            if op["scope"] == "project" and self.presented is not None and not any(
                self.projects[op["project"]] == self.claims[cid].workspace for cid in new_ids
            ):
                return "cross_project"
            if op["scope"] == "global" and op.get("project") not in (None, ""):
                return "project"
            page = {k: v for k, v in op.items() if k != "op"}
        else:
            pid = op.get("page")
            if not isinstance(pid, str) or pid not in self.pages or not self.pages[pid]["active"]:
                return "page"
            rec = self.pages[pid]
            prior = rec["versions"][-1]
            if self.presented is not None and pid not in self.catalog:
                return "cross_project"
            if self.presented is not None and self.presented.get(pid) != address(prior):
                return "unread"
            if "target" in op:
                if op["target"] != address(prior)["target"]:
                    details.update(cause="stale_snapshot", expected_version=prior["version"])
                    return "target"
                op = {k: v for k, v in op.items() if k != "target"}
            if error := version_error(op, prior):
                details.update(error)
                return "version"
            if action == "retire":
                if set(op) != {"op", "page", "version", "reason"} or not string(op["reason"]):
                    return "fields"
                rec.update(active=False, retired_on=day, reason=op["reason"], retired_pass=pass_no)
                self.stats["retired"] += 1
                return ""
            required = {"op", "page", "version", "summary", *SECTIONS}
            if not required <= op.keys() or op.keys() - required - {"title"}:
                return "fields"
            page = {**model_page(prior), **{k: op[k] for k in ("title", "summary", *SECTIONS) if k in op}}
        if not string(page["title"], 40) or not string(page["summary"], 160):
            return "title_or_summary"
        if self.single_line_headings and any(v.splitlines() != [v] for v in (page["title"], page["summary"])):
            return "title_or_summary"
        allowed = new_ids | (page_claims(prior) if prior else set())
        for sec in SECTIONS:
            if not isinstance(page[sec], list):
                return "fields"
            for row in page[sec]:
                if (
                    not isinstance(row, dict)
                    or not string(row.get("text"))
                    or row.keys() - ({"text", "cites", "date"} if sec == "history" else {"text", "cites"})
                ):
                    return "fields"
                if sec == "history" and not _date(row.get("date")):
                    return "date"
                cites = row.get("cites", [])
                if not isinstance(cites, list) or (sec != "open" and not cites):
                    return "cites"
                if any(not isinstance(c, str) or c not in allowed for c in cites):
                    return "invalid_cite"
                if page["scope"] == "project" and any(
                    self.claims[c].workspace != self.projects[page["project"]] for c in cites
                ):
                    return "cross_project"
        page["history"] = sorted(page["history"], key=lambda r: r["date"])
        chars = len(render(page, self.claims))
        if chars > PAGE_CHARS:
            details["chars"] = chars
            return "length"
        page.update(id=pid, version=prior["version"] + 1 if prior else 1, updated=day)
        page["pass"] = pass_no
        if prior:
            self.pages[pid]["versions"].append(page)
            self.stats["updated"] += 1
        else:
            self.pages[pid] = {"active": True, "versions": [page]}
            self.next_page += 1
            self.stats["created"] += 1
        return ""

    def summary(self):
        grades = Counter(
            line_grade(row, self.claims) or "uncited" for p in self.active() for sec in SECTIONS for row in p[sec]
        )
        return {**self.stats, "final_pages": len(self.active()), "line_grades": grades}
