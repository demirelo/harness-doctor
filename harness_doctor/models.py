"""Normalized events. Adapters keep raw log text out of these records."""

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class TurnMetric:
    timestamp: float | None
    model: str
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    tool_call_count: int = 0
    is_cold_start: bool = False
    declared_window: int = 0
    carried_over: bool = False

    @property
    def context_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def non_cache_tokens(self) -> int:
        return self.input_tokens + self.cache_write_tokens + self.output_tokens

    @property
    def total_tokens(self) -> int:
        return self.context_tokens + self.output_tokens


@dataclass(slots=True)
class Action:
    project_hash: str
    family: str
    input_hash: str
    call_hash: str
    source_hash: str
    call_line: int
    result_line: int = 0


@dataclass(slots=True)
class ToolMetric:
    timestamp: float
    tool_name: str
    duration_ms: float | None
    error_category: str | None
    started_at: float | None = None
    block_reason: str | None = None
    inner_nonzero_exits: int = 0
    process_wrapper: str | None = None
    hook_call_id: str = ""
    action: Action | None = None

    @property
    def is_error(self) -> bool:
        return self.error_category is not None


@dataclass(slots=True)
class HookMetric:
    timestamp: float
    hook_event: str
    hook_name: str
    duration_ms: float | None
    denied: bool
    tool_use_id: str = ""
    identity: tuple[str, int] | None = None


@dataclass(frozen=True, slots=True)
class StartupAttachment:
    timestamp: float
    initial_skills: int | None = None
    skill_tokens_estimate: int | None = None
    prompt_parts: int | None = None
    prompt_chars: int = 0
    tool_definitions: int | None = None


@dataclass(slots=True)
class PendingCall:
    timestamp: float | None
    name: str
    process_wrapper: str | None = None
    action: Action | None = None


@dataclass(slots=True)
class UsageMetric:
    timestamp: float
    label: str


@dataclass(slots=True)
class QuotaSample:
    timestamp: float
    window_minutes: int
    used_percent: float
    resets_at: float | None = None
    slot: str = "primary"
    plan_type: str | None = None
    limit_reached: bool = False


@dataclass(slots=True)
class Session:
    session_hash: str
    project_hash: str
    transcript_bytes: int = 0
    first_seen_ts: float | None = None
    first_turn_ts: float | None = None
    unknown_first_turn: bool = False
    turns: list[TurnMetric] = field(default_factory=list)
    tools: list[ToolMetric] = field(default_factory=list)
    pending: list[float] = field(default_factory=list)
    hooks: list[HookMetric] = field(default_factory=list)
    compactions: list[float] = field(default_factory=list)
    api_errors: list[float] = field(default_factory=list)
    kind: str = "main"
    usage: list[UsageMetric] = field(default_factory=list)
    quota_samples: list[QuotaSample] = field(default_factory=list)
    startup_attachments: dict[str, StartupAttachment] = field(default_factory=dict)
    identified_turns: dict[str, TurnMetric] = field(default_factory=dict)
    project_path: Path | None = None

    def active(self) -> bool:
        return any((self.turns, self.tools, self.pending, self.hooks, self.compactions, self.api_errors,
                    self.startup_attachments))

    def merge(self, other: "Session") -> None:
        if other.kind == "subagent":
            self.kind = other.kind
        if other.first_turn_ts is not None:
            self.see_turn(other.first_turn_ts)
        self.unknown_first_turn |= other.unknown_first_turn
        if self.project_path is None and other.project_path is not None:
            self.project_path = other.project_path
            self.project_hash = other.project_hash
        if other.first_seen_ts is not None:
            self.see(other.first_seen_ts)
        self.transcript_bytes += other.transcript_bytes
        self.turns.extend(other.turns)
        self.tools.extend(other.tools)
        self.pending.extend(other.pending)
        hook_ids = {hook.identity for hook in self.hooks if hook.identity is not None}
        self.hooks.extend(hook for hook in other.hooks if hook.identity not in hook_ids)
        self.compactions.extend(other.compactions)
        self.api_errors.extend(other.api_errors)
        self.usage.extend(other.usage)
        self.quota_samples.extend(other.quota_samples)
        self.startup_attachments.update(other.startup_attachments)
        for identity, turn in other.identified_turns.items():
            self.add_identified_turn(identity, turn)

    def add_identified_turn(self, identity: str, turn: TurnMetric) -> None:
        current = self.identified_turns.setdefault(identity, turn)
        if current is turn:
            return
        if current.timestamp is None or turn.timestamp is not None and turn.timestamp < current.timestamp:
            current.timestamp = turn.timestamp
        if turn.context_tokens > current.context_tokens:
            current.input_tokens = turn.input_tokens
            current.cache_read_tokens = turn.cache_read_tokens
            current.cache_write_tokens = turn.cache_write_tokens
        if current.model == "unknown":
            current.model = turn.model
        current.carried_over |= turn.carried_over
        current.output_tokens = max(current.output_tokens, turn.output_tokens)
        current.tool_call_count = max(current.tool_call_count, turn.tool_call_count)

    def see_turn(self, timestamp: float | None) -> None:
        if timestamp is None:
            self.unknown_first_turn |= self.first_turn_ts is None
        elif self.first_turn_ts is None or timestamp < self.first_turn_ts:
            self.first_turn_ts = timestamp

    def see(self, timestamp: float) -> None:
        if self.first_seen_ts is None or timestamp < self.first_seen_ts:
            self.first_seen_ts = timestamp


@dataclass(slots=True)
class ProviderCoverage:
    roots_logical: list[str]
    roots_existing: list[str] = field(default_factory=list)
    files_matched: int = 0
    files_scanned: int = 0
    files_skipped_stale: int = 0
    unreadable_files: int = 0
    parse_warnings: int = 0
    invalid_timestamps: int = 0
    status: str = "no_sources"


Coverage = ProviderCoverage


@dataclass(slots=True)
class CollectedData:
    sessions: dict[tuple[str, str], Session] = field(default_factory=dict)
    coverage: dict[str, Coverage] = field(default_factory=dict)

    @property
    def turns(self) -> list[TurnMetric]:
        return [turn for session in self.sessions.values() for turn in session.turns]

    @property
    def tools(self) -> list[ToolMetric]:
        return [tool for session in self.sessions.values() for tool in session.tools]

    @property
    def hooks(self) -> list[HookMetric]:
        return [hook for session in self.sessions.values() for hook in session.hooks]
