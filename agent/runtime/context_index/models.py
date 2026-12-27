"""Value objects shared by context-index producers and consumers."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from .retrieval_config import RetrievalStrategy

if TYPE_CHECKING:
    from .lexical import LexicalQuery

ContextSource = Literal["session", "activity", "habit", "memory"]
TrustLabel = Literal["historical_context", "untrusted_observation", "inferred_pattern"]
OPEN_OUTPUT_LIMIT = 6_000


@dataclass(frozen=True)
class SourceLocator:
    kind: Literal["session_message", "activity_summary", "activity_event", "habit", "memory_record"]
    primary: str = field(repr=False)
    secondary: int = field(default=0, repr=False)
    revision: str = field(default="", repr=False)
    wiki_page: bool = field(default=False, repr=False)


@dataclass(frozen=True)
class RecommendationCandidate:
    source: ContextSource
    identity: str = field(repr=False)
    description: str
    timestamp: float
    workspace_tier: int
    native_query_rank: float
    topic_key: str
    trust_label: TrustLabel
    locator: SourceLocator = field(repr=False)
    private_text: str = field(default="", repr=False)
    project_label: str = ""
    cache_state: str = ""
    support_days: int = 0
    support_weeks: int = 0
    slot: str = ""
    reason: str = ""
    channel_ranks: tuple[tuple[str, int], ...] = ()
    revision: str = field(default="", repr=False)
    available_at: float = 0.0
    utility: float = 0.0
    cited_messages: tuple[int, ...] = field(default=(), repr=False)
    # Presentation only. Ranking and deduplication use description.
    display_title: str = field(default="", repr=False)


@dataclass(frozen=True)
class RetrievalStage:
    name: str
    latency_ms: float
    error_category: str = ""


@dataclass(frozen=True)
class SourceResult:
    availability: str
    relevance: tuple[RecommendationCandidate, ...] = ()
    recency: tuple[RecommendationCandidate, ...] = ()
    habit: RecommendationCandidate | None = None
    cache_state: str = ""
    error_category: str = ""
    diagnostics: tuple[str, ...] = ()
    stages: tuple[RetrievalStage, ...] = ()
    lexical: "LexicalQuery | None" = field(default=None, repr=False)
    vector_scores: dict[str, tuple[str, float]] | None = field(default=None, repr=False)
    pages: "SourceResult | None" = field(default=None, repr=False)

    @property
    def all_candidates(self) -> tuple[RecommendationCandidate, ...]:
        habit = (self.habit,) if self.habit is not None else ()
        return self.relevance + self.recency + habit + (self.pages.relevance if self.pages is not None else ())


@dataclass(frozen=True)
class EvidenceResult:
    source: ContextSource
    trust_label: TrustLabel
    title: str
    items: tuple[str, ...]
    page_record_id: str = field(default="", repr=False)
    outside_content: str = field(default="", repr=False)
    anchor_index: int = 0
    message_ids: tuple[int, ...] = field(default=(), repr=False)
    anchor_note: str = field(default="", repr=False)
    session_id: str = field(default="", repr=False)


@dataclass(frozen=True)
class MemoryChainNote:
    change: Literal["revised"]
    date: str
    memory_id: str
    summary: str = ""
    revision: str = field(default="", repr=False)
    handle: str = ""
    saved_in_turn: bool = False

    @property
    def link_description(self) -> str:
        return "saved during this turn" if self.saved_in_turn else "saved from this message"


@dataclass(frozen=True)
class WikiCitationNote:
    page: str
    title: str = field(repr=False)


@dataclass(frozen=True)
class ContextIndexRow:
    handle: str
    source: ContextSource
    slot: str
    description: str
    reason: str
    project_label: str = ""
    cache_state: str = ""
    timestamp: float = 0.0
    channels: tuple[str, ...] = ()
    # The record id of a structured-memory row, for usage counts.
    memory_id: str = ""
    memory_chain: tuple[MemoryChainNote, ...] = ()
    wiki_page: bool = False
    scroll: tuple[str, int] | None = field(default=None, repr=False)
    # A preview too long for its room is cut around these words. Its first ``lead`` characters, a title, stay.
    terms: tuple[str, ...] = field(default=(), repr=False)
    lead: int = field(default=0, repr=False)


@dataclass(frozen=True)
class ContextIndexPack:
    request_id: str
    rendered: str
    rows: tuple[ContextIndexRow, ...] = ()


@dataclass(frozen=True)
class HandleEntry:
    request_id: str
    source: ContextSource
    locator: SourceLocator = field(repr=False)


@dataclass
class ContextIndexTrace:
    request_id: str
    session_id: str
    mode: str
    workspace_label: str
    displayed: list[ContextIndexRow] = field(default_factory=list)
    opened: list[tuple[str, str]] = field(default_factory=list)
    source_status: dict[str, str] = field(default_factory=dict)
    source_errors: dict[str, str] = field(default_factory=dict)
    source_diagnostics: dict[str, tuple[str, ...]] = field(default_factory=dict)
    latency_ms: float = 0.0
    rendered_chars: int = 0
    intent: str = "lookup"
    decision: str = "no-match"
    candidate_count: int = 0
    rendered_tokens: int = 0
    opened_tokens: int = 0
    submitted: bool = False
    # Whether the turn's latest request still carried the index; None before any request.
    in_last_request: bool | None = None
    semantic_status: dict[str, str] = field(default_factory=dict)
    semantic_errors: dict[str, str] = field(default_factory=dict)
    source_stages: dict[str, tuple[RetrievalStage, ...]] = field(default_factory=dict)
    semantic_stages: dict[str, tuple[RetrievalStage, ...]] = field(default_factory=dict)
    selected_count: int = 0
    max_items: int = 4
    char_budget: int = 900
    render_omissions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    retrieval_strategy: RetrievalStrategy | None = None
    memory_chains: dict[str, int] = field(default_factory=dict)
    memory_chain_dropped: list[str] = field(default_factory=list)
    folded_by_page: int = 0
