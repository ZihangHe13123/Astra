"""SQL reference for synthetic equivalence tests and timing, frozen from 2deca4235."""

import sqlite3

from agent.runtime.activity_store import _redact_text
from agent.runtime.context_index.lexical import LexicalQuery, idf_enabled, time_only_recent
from agent.runtime.context_index.models import RecommendationCandidate, SourceLocator, SourceResult
from agent.runtime.context_index.query import QueryPlan
from agent.runtime.context_index.record_source import RecordSource, _eligible_metadata, _epoch, _revision
from agent.runtime.context_index.session_source import content_fingerprint
from agent.runtime.context_index.sqlite_reader import database_error_category, open_readonly
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.memory_records import holds_at


_ELIGIBLE = """status = 'active'
               AND memory_epoch(created_at) <= ?
               AND memory_epoch(last_confirmed_at) <= ?
               AND memory_epoch(last_confirmed_at) >= ?
               AND (? = 0 OR memory_epoch(last_confirmed_at) < ?)
               AND memory_epoch(valid_from) <= ?
               AND memory_holds(valid_until, ?)
               AND memory_eligible(metadata_json)"""


class SqlRecordSource(RecordSource):
    def recommend(self, plan: QueryPlan, workspace: WorkspaceIdentity, active: frozenset[str], *,
                  minimum: int | None = None) -> SourceResult:
        """``minimum`` lowers how many query terms a record must contain, for a search the model asked for."""
        self._workspace = workspace.root or None
        self._workspace_key = workspace.key
        lexical = LexicalQuery.from_text(plan.query, use_switches=True)
        recent = time_only_recent(plan, lexical)
        if not plan.should_recall or not (lexical.terms or recent):
            return SourceResult("available")
        try:
            with open_readonly(self.path, self.deadline_ms) as db:
                db.create_function("memory_epoch", 1, _epoch, deterministic=True)
                db.create_function("memory_holds", 2, holds_at, deterministic=True)
                db.create_function("memory_eligible", 1, lambda raw: _eligible_metadata(
                    raw, self._workspace, workspace_key=self._workspace_key), deterministic=True)
                eligible_params = (plan.cutoff, plan.cutoff, plan.time_start, plan.time_end, plan.time_end,
                                   plan.cutoff, plan.cutoff)
                if recent:
                    rows = db.execute(
                        f"SELECT *, 0 AS query_coverage FROM memory_records WHERE {_ELIGIBLE} "
                        "ORDER BY memory_epoch(last_confirmed_at) DESC, id ASC LIMIT 40", eligible_params,
                    ).fetchall()
                else:
                    if idf_enabled():
                        # A tool's one-term fallback uses the same request and population.
                        key = (plan, workspace, active, lexical)
                        if minimum is not None and self._idf is not None and self._idf[0] == key:
                            lexical = self._idf[1]
                        else:
                            where = _ELIGIBLE
                            if active:
                                db.create_function("memory_outside_active", 1, lambda text: content_fingerprint(text) not in active,
                                                   deterministic=True)
                                where += " AND memory_outside_active(content)"
                            lexical = lexical.with_idf(db, "memory_records", "content", where, eligible_params)
                            self._idf = (key, lexical)
                    mask, params = lexical.mask_sql("content")
                    anchors, anchor_params = lexical.anchor_sql("content")
                    rows = db.execute(
                        f"""WITH matched AS MATERIALIZED (
                            SELECT *, ({mask}) AS query_match_mask FROM memory_records WHERE {_ELIGIBLE}
                            AND ({anchors}) AND query_match_mask != 0)
                            SELECT *, ({lexical.coverage_sql('query_match_mask')}) AS query_coverage
                            FROM matched WHERE ({lexical.count_sql('query_match_mask')}) >= ?
                            ORDER BY query_coverage DESC, salience DESC, last_confirmed_at DESC, id ASC LIMIT 40""",
                        (*params, *eligible_params, *anchor_params, lexical.minimum if minimum is None else minimum),
                    ).fetchall()
            candidates = []
            for row in rows:
                content = str(row["content"])
                if content_fingerprint(content) in active:
                    continue
                timestamp = _epoch(row["last_confirmed_at"])
                if not plan.contains(timestamp):
                    continue
                key = str(row["id"])
                revision = _revision(row)
                self._versions[key] = revision
                candidates.append(
                    RecommendationCandidate(
                        source="memory",
                        identity=key,
                        description=" ".join(_redact_text(content).split())[:240],
                        timestamp=timestamp,
                        workspace_tier=1 if workspace.label.casefold() in content.casefold() else 2,
                        native_query_rank=-float(row["query_coverage"]),
                        topic_key=str(row["kind"]),
                        trust_label="historical_context",
                        locator=SourceLocator("memory_record", key),
                        private_text=content[:6000],
                        revision=revision,
                        available_at=_epoch(row["created_at"]),
                    )
                )
            candidates.sort(key=lambda item: (item.native_query_rank, -item.timestamp, item.identity))
            ranked = tuple(candidates[:12])
            if recent:
                return SourceResult("available", recency=ranked)
            return SourceResult("available", relevance=ranked, lexical=lexical if lexical.idf_positions else None)
        except FileNotFoundError:
            return SourceResult("absent")
        except sqlite3.DatabaseError as exc:
            return SourceResult("error", error_category=database_error_category(exc))
