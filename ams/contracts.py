from typing import Annotated, Generic, Literal, TypeVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
ScopeType = Literal["session", "user", "project", "team"]
MemoryType = Literal[
    "user_preference", "project_decision", "tested_rule", "environment_fact", "workflow_state",
    "reference", "episodic_summary", "hypothesis",
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Scope(Input):
    type: ScopeType
    id: Identifier


class SessionCreate(Input):
    session_id: Identifier | None = None
    project_id: Identifier | None = None
    team_id: Identifier | None = None
    audience: Literal["private", "project", "team"] = "private"

    @model_validator(mode="after")
    def audience_target(self):
        if (self.audience == "project" and not self.project_id) or (self.audience == "team" and not self.team_id):
            raise ValueError("A shared session requires its corresponding scope ID")
        return self


class Evidence(Input):
    session_id: Identifier
    event_id: Identifier


class Attestation(Input):
    kind: Literal["user_confirmation", "project_decision", "tool_verified", "document_cited"]
    scope: Scope
    memory_type: MemoryType
    content: Note
    subject: Short | None = None
    predicate: Short | None = None
    environment: Short | None = None
    version: Short | None = None
    comparison: Short | None = None
    comparison_result: Literal["required", "not_required"] | None = None
    condition_present: bool | None = None
    outcome: Literal["pass", "fail"] | None = None
    source_ref: Short | None = None


class Event(Input):
    event_id: Identifier
    seq: int = Field(ge=0, le=2**63 - 1)
    occurred_at: AwareDatetime
    role: Literal["user", "assistant", "tool", "system"]
    kind: Literal["message", "tool_call", "tool_result", "document", "confirmation"]
    text: str = Field(min_length=1, max_length=256_000)
    tool_name: Short | None = None
    sensitivity: Literal["public", "internal", "confidential", "restricted"] = "internal"
    attestation: Attestation | None = None


class EventBatch(Input):
    session_id: Identifier
    events: list[Event] = Field(min_length=1, max_length=100)


class Propose(Input):
    scope: Scope
    type: MemoryType
    content: Note
    subject: Short | None = None
    predicate: Short | None = None
    object: Short | None = None
    tags: list[Short] = Field(default_factory=list, max_length=20)
    evidence: list[Evidence] = Field(default_factory=list, max_length=20)
    expires_at: AwareDatetime | None = None
    write_mode: Literal["propose", "verified_user_statement"] = "propose"
    trigger: Literal["automatic", "explicit_user"] = "automatic"


class Search(Input):
    scopes: list[Scope] = Field(min_length=1, max_length=16)
    query: str = Field(default="", max_length=2000)
    types: list[MemoryType] = Field(default_factory=list, max_length=8)
    tags: list[Short] = Field(default_factory=list, max_length=20)
    limit: int = Field(default=8, ge=1, le=50)
    min_confidence: float = Field(default=0, ge=0, le=1)
    include_evidence: bool = True
    search_mode: Literal["keyword", "hybrid"] = "keyword"


class Context(Input):
    session_id: Identifier
    query: str = Field(default="", max_length=2000)
    scopes: list[Scope] = Field(min_length=1, max_length=16)
    token_budget: int | None = Field(default=None, ge=0, le=1_000_000)
    max_items: int = Field(default=12, ge=1, le=50)
    include_index: bool = False
    include_evidence_refs: bool = True
    policy: Literal["safe_default"] = "safe_default"


class Feedback(Input):
    action: Literal["confirm", "correct", "dispute", "mark_stale"]
    expected_revision: int = Field(ge=1)
    corrected_content: Note | None = None
    reason: Short
    evidence: list[Evidence] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def correction_content(self):
        if (self.action == "correct") != (self.corrected_content is not None):
            raise ValueError("corrected_content is required exactly for correct")
        return self


class Settings(Input):
    automatic_memory_enabled: bool


class DreamCreate(Input):
    scope: Scope
    reason: Short
    session_ids: list[Identifier] = Field(default_factory=list, max_length=50)
    mode: Literal["incremental", "full"] = "incremental"
    publish_policy: Literal["manual_review", "auto"] = "manual_review"
    focus: list[Short] = Field(default_factory=list, max_length=20)


class ExportCreate(Input):
    scope: Scope
    format: Literal["markdown", "json"] = "markdown"


Payload = TypeVar("Payload")


class Envelope(BaseModel, Generic[Payload]):
    request_id: str
    data: Payload
    warnings: list[str] | None = None


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorEnvelope(BaseModel):
    request_id: str
    error: ErrorDetail


class ScopeVersion(Scope):
    version: str | None


class ContextItem(BaseModel):
    memory_id: str | None = None
    revision: int | None = None
    kind: Literal["wiki_index"] | None = None
    text: str
    evidence: list[Evidence]


class ContextResult(BaseModel):
    snapshot_id: str
    scope_versions: list[ScopeVersion]
    estimated_tokens: int
    context_prefix: str
    context_text: str
    items: list[ContextItem]
