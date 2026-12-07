from __future__ import annotations

import itertools
import json
import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

# The pipeline slots. Each one has a different *ability*, not a different
# persona: the librarian is the only role that reads the workspace, the design
# agent the only one that locks a direction, the fixer the only one that writes
# it, the verifier the only one that runs a command, and the critic the only one
# that can stop a step. `laya` is the pre-flight gate, not a pipeline stage (see
# docs/05).
AgentRole = Literal[
    "laya",
    "librarian",
    "design",
    "planner",
    "fixer",
    "verifier",
    "critic",
    "scribe",
]
ProviderProtocol = Literal[
    "anthropic",
    "openai_compat",
    "ollama",
    "google",
    "antigravity",
    "opencode_cli",
    "claude_cli",
    "web_session",
]
CLI_PROTOCOLS: frozenset[str] = frozenset({"antigravity", "opencode_cli", "claude_cli"})
KEYLESS_PROTOCOLS: frozenset[str] = frozenset({"ollama", "web_session", *CLI_PROTOCOLS})
# How much deliberate reasoning a role asks its provider for. None is the provider's own default, which
# is the only honest setting for a fresh install: a model that has no thinking control is not sent one.
ThinkingEffort = Literal["low", "medium", "high"]
# What a goal is for. "design" inverts the design role's usual relationship to
# the brand file: instead of deriving a contract from an existing one (or from
# nothing), its output becomes the workspace's DESIGN.md — reviewed by the
# critic before it is offered to be pinned.
#
# "chat" is not a pipeline like the other three. It is a *turn*: the Laya gate
# classifies the request, and a question is answered from one model call instead
# of being planned, fixed, verified and critiqued. It is still a goal row, and
# that is deliberate rather than a shortcut — `events.goal_id` is NOT NULL, so
# the event log *is* the WebSocket, the audit trail and the stats feed, and a
# turn that was not a goal would have nowhere to put a single event. Reusing the
# row buys the whole streaming and audit surface for free. See docs/09 §10.
GoalMode = Literal["normal", "design", "knowledge", "chat"]

GoalStatus = Literal[
    "PLANNING", "PENDING", "RUNNING", "PAUSED", "COMPLETED", "FAILED", "CANCELLED"
]
StepStatus = Literal["PENDING", "IN_PROGRESS", "COMPLETED", "FAILED"]

# Why the *engine* paused a goal, on the `goal_status` event of the pause (docs/04 §1.4). `PAUSED` has three
# causes and the status alone says none of them: the person pressed Pause (no code: they know), the critic
# asked for changes, or the conductor could not finish a step. A closed set, so the UI can say something
# specific for each and a new cause cannot arrive without a decision about what to say. The words are the
# engine's own: a pause can be caused by text a model wrote about a repository, which is third-party, so a
# reason never quotes the critic or the model. Where to look (the step's notes, the log) is part of the words.
PAUSE_REASONS: dict[str, str] = {
    "conductor_budget": (
        "The conductor used all the calls it was given on this step before finishing it. "
        "Press Start to let it carry on from where it stopped."
    ),
    "conductor_provider": (
        "The conductor's model could not be reached, so the run stopped before this step was finished. "
        "Check the model in Settings, then press Start to carry on."
    ),
    "conductor_stopped": (
        "The conductor stopped without finishing this step. "
        "Press Start to let it try again, or edit the plan first."
    ),
    "critic_rejected": (
        "The critic asked for changes and stopped the run. Its reasons are on the step. "
        "Press Start to carry on, or edit the plan first."
    ),
    "verify_repeated": (
        "The same check failed twice with the same result, so the run stopped before trying a third time. "
        "Look at the failure on the step, change something, then press Start."
    ),
}
PAUSE_CODES: tuple[str, ...] = tuple(PAUSE_REASONS)

EventType = Literal[
    "goal_status",
    "step_status",
    "log",
    "diff",
    "test_result",
    "file_change_summary",
    "agent_assigned",
    "provider_fallback",
    "library_evidence",
    "design_contract",
    "stage_result",
    "plan_updated",
    "laya_decision",
    "fix_retry",
    "fixer_pass",
    "plan_consult",
    "agent_call_failed",
    "usage",
    "model_delta",
    "error",
    "todo_updated",
    "session_compacted",
    "review_lens",
    "review_report",
]

SYSTEM_PROMPT_OVERRIDE_MAX = 32768
PROVIDER_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
# Ollama's `keep_alive`, as its own duration grammar rather than a bare number.
# Ollama accepts a bare count of seconds ("300"), a suffixed duration ("30s",
# "5m"), a compound one ("1h30m", so the number-with-unit pair repeats), and two
# sentinels: "-1" keeps the model resident until the server stops, "0" unloads
# it on the next request. Validated here rather than passed through because this
# value goes straight into a request body, and a field that cannot say anything
# but a duration is a field that cannot be used to inject one.
_NUM = r"\d{1,6}(?:\.\d{1,3})?"
_UNIT = r"(?:ns|us|ms|s|m|h)"
KEEP_ALIVE_RE = re.compile(rf"^(-1|0|{_NUM}(?:{_UNIT}{_NUM})*{_UNIT}?)$")
ROLES: tuple[AgentRole, ...] = (
    "laya",
    "librarian",
    "design",
    "planner",
    "fixer",
    "verifier",
    "critic",
    "scribe",
)

# What each slot is allowed to do, in one line, for the settings screen. The
# engine is the only place this is defined: a second copy in the UI is how the
# screen and the enforcement drift apart.
ROLE_JOB: dict[str, str] = {
    "laya": "Typed pre-flight decisions (intent, risk, injection). Can stop the goal before any model runs.",
    "librarian": "Reads the workspace: file reads, pattern search, git history, read-only inspect commands. Never writes, never commits.",
    "design": "Locks the creative direction a goal is built against: artifact, design system, tokens, components, acceptance. Reasons only — the fixer still writes the files.",
    "planner": "Turns the goal plus the librarian's evidence into ordered steps. Reasons only — no tools.",
    "fixer": "Writes the file edits a step asks for. The only role whose changes reach the disk.",
    "verifier": "Runs one allowlisted command and reports what actually happened. Can run commands nothing else may.",
    "critic": "Reviews the diff against the request. Can request changes and pause the step.",
    "scribe": "Writes the human summary and the commit subject. Wording only.",
}

# When each slot runs. This is the part users get wrong from the name alone: the
# librarian and planner run once for a goal, the rest run for every step. The move in
# brackets is how the conductor reaches the role (docs/09 §10.6); on an install with no
# conductor the fixed recipe runs the same roles in the same order.
ROLE_TIMING: dict[str, str] = {
    "laya": "once per goal, before any model call",
    "librarian": "once per goal, before planning (the `recon` move)",
    "design": "once per goal, after the librarian (the `design` move)",
    "planner": "once per goal (the `plan` move)",
    "fixer": "once per step (the `write` move)",
    "verifier": "once per step (the `verify` move)",
    "critic": "once per step (the `review` move)",
    "scribe": "once per step (the `summarize` move)",
}

# Display order: the gate, then the pipeline in execution order.
ROLE_ORDER: tuple[AgentRole, ...] = ROLES

BUILTIN_PROVIDERS: dict[str, dict[str, Any]] = {
    "anthropic": {
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com",
        "needs_key": True,
        "local_only": False,
    },
    "openai": {
        "protocol": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "needs_key": True,
        "local_only": False,
    },
    "deepseek": {
        "protocol": "openai_compat",
        "base_url": "https://api.deepseek.com",
        "needs_key": True,
        "local_only": False,
    },
    "ollama": {
        "protocol": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "needs_key": False,
        "local_only": True,
    },
    "google": {
        "protocol": "google",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "needs_key": True,
        "local_only": False,
    },
    "openrouter": {
        "protocol": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "needs_key": True,
        "local_only": False,
    },
    "groq": {
        "protocol": "openai_compat",
        "base_url": "https://api.groq.com/openai/v1",
        "needs_key": True,
        "local_only": False,
    },
    # NVIDIA NIM, which is an OpenAI-compatible endpoint rather than a bespoke
    # dialect: it serves /v1/models and /v1/chat/completions, so the existing
    # openai_compat provider reads it unchanged and the catalogue is discovered
    # live like every other. Added because it is a provider people ask for and
    # were previously reaching for as a "custom" endpoint — which asks them for a
    # protocol and a base URL the engine already knows.
    "nvidia": {
        "protocol": "openai_compat",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "needs_key": True,
        "local_only": False,
    },
    # OpenCode's hosted gateway ("OpenCode Console", formerly Zen): one key, many vendors' models. Its
    # `/models` lists every model it sells, but only some are served on chat/completions (Claude is on
    # `/anthropic/v1/messages`, GPT on `/responses`); each row says which endpoints serve it, and
    # discovery reads that (`docs/06` §2), so a model this protocol cannot reach is marked rather than
    # offered. Its free models answer only inside OpenCode's own client, not to an API key.
    "opencode": {
        "protocol": "openai_compat",
        "base_url": "https://opencode.ai/inference/openai/v1",
        "needs_key": True,
        "local_only": False,
    },
    # Kilo Code's hosted AI Gateway: one key, hundreds of models across providers.
    # Speaks standard OpenAI-compatible `/models` (with `context_length` and
    # `supported_parameters`) and `/chat/completions`.
    "kilo": {
        "protocol": "openai_compat",
        "base_url": "https://ai-gateway.kilo.ai/api/v1",
        "needs_key": True,
        "local_only": False,
    },
    # AxForge: EU-hosted OpenAI-compatible inference gateway (Stockholm).
    # Speaks standard `/v1/models` and `/v1/chat/completions` with Bearer auth.
    "axforge": {
        "protocol": "openai_compat",
        "base_url": "https://api.axforge.ai/v1",
        "needs_key": True,
        "local_only": False,
    },
    # Runcrate: OpenAI-compatible inference gateway with `/v1/models`
    # (reporting `context_length` and `owned_by`) and Bearer auth.
    "runcrate": {
        "protocol": "openai_compat",
        "base_url": "https://api.runcrate.ai/v1",
        "needs_key": True,
        "local_only": False,
    },
    # Google Antigravity CLI (`agy`): uses the user's local `agy` login (no Codify
    # API key), discovers live models via `agy models`, and runs headless turns in
    # an isolated temp cwd under `spawn_guard` (`engine/antigravity.py`). Cloud-backed,
    # so `local_only` stays False and Offline mode refuses it.
    "antigravity": {
        "protocol": "antigravity",
        "base_url": "https://antigravity.google",
        "needs_key": False,
        "local_only": False,
    },
    # OpenCode local CLI (`opencode`): discovers live models via `opencode models`
    # (including free/local models configured in the user's OpenCode CLI) and runs
    # isolated headless turns via `opencode run --standalone --format json`.
    "opencode_cli": {
        "protocol": "opencode_cli",
        "base_url": "https://opencode.ai",
        "needs_key": False,
        "local_only": False,
    },
    # Claude Code local CLI (`claude`): uses the user's local `claude auth login`
    # session and runs isolated headless turns via `claude --print --output-format stream-json`.
    "claude_cli": {
        "protocol": "claude_cli",
        "base_url": "https://claude.ai",
        "needs_key": False,
        "local_only": False,
    },
    # Qwen (Alibaba Cloud DashScope International OpenAI-compatible API).
    "qwen": {
        "protocol": "openai_compat",
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "needs_key": True,
        "local_only": False,
    },
    # Kimi (Moonshot AI OpenAI-compatible API).
    "kimi": {
        "protocol": "openai_compat",
        "base_url": "https://api.moonshot.ai/v1",
        "needs_key": True,
        "local_only": False,
    },
    # Z.AI / GLM (Zhipu International OpenAI-compatible API).
    "zai": {
        "protocol": "openai_compat",
        "base_url": "https://api.z.ai/api/paas/v4",
        "needs_key": True,
        "local_only": False,
    },
    # MiniMax International OpenAI-compatible API.
    "minimax": {
        "protocol": "openai_compat",
        "base_url": "https://api.minimax.io/v1",
        "needs_key": True,
        "local_only": False,
    },
    # Tencent Hunyuan OpenAI-compatible API.
    "tencent": {
        "protocol": "openai_compat",
        "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "needs_key": True,
        "local_only": False,
    },
    # Signed-in Tauri WebView session providers (protocol: "web_session"):
    # manual sign-in inside dedicated zero-capability WebKitGTK windows, no API key,
    # cloud-backed (refused in Offline mode).
    "chatgpt_web": {
        "protocol": "web_session",
        "base_url": "https://chatgpt.com/",
        "needs_key": False,
        "local_only": False,
    },
    "claude_web": {
        "protocol": "web_session",
        "base_url": "https://claude.ai/new",
        "needs_key": False,
        "local_only": False,
    },
    "deepseek_web": {
        "protocol": "web_session",
        "base_url": "https://chat.deepseek.com/",
        "needs_key": False,
        "local_only": False,
    },
    "qwen_web": {
        "protocol": "web_session",
        "base_url": "https://chat.qwen.ai/",
        "needs_key": False,
        "local_only": False,
    },
    "kimi_web": {
        "protocol": "web_session",
        "base_url": "https://www.kimi.ai/en",
        "needs_key": False,
        "local_only": False,
    },
    "zai_web": {
        "protocol": "web_session",
        "base_url": "https://chat.z.ai/",
        "needs_key": False,
        "local_only": False,
    },
    "minimax_web": {
        "protocol": "web_session",
        "base_url": "https://agent.minimax.io/",
        "needs_key": False,
        "local_only": False,
    },
    "tencent_web": {
        "protocol": "web_session",
        "base_url": "https://aistudio.tencent.ai/",
        "needs_key": False,
        "local_only": False,
    },
    "freebuff_web": {
        "protocol": "web_session",
        "base_url": "https://freebuff.com/app",
        "needs_key": False,
        "local_only": False,
    },
    "google_ai_web": {
        "protocol": "web_session",
        "base_url": "https://www.google.com/search?udm=50",
        "needs_key": False,
        "local_only": False,
    },
    "arena_web": {
        "protocol": "web_session",
        "base_url": "https://arena.ai/?mode=direct",
        "needs_key": False,
        "local_only": False,
    },
}


# Wire quirks that belong to a provider's tool-call path, kept out of `BUILTIN_PROVIDERS`: that table is
# served verbatim to the Settings screen and its four-field shape is a contract
# (`tests/test_builtin_providers.py`). DeepSeek's thinking mode requires every earlier assistant turn's
# `reasoning_content` to be sent back when a request carries `tools`, and the conductor's neutral
# transcript has no slot for it: omitting it is a 400. Tool calls ask for thinking off instead (docs/01
# §5.0). Only `complete_with_tools` reads this; roles' own `complete` calls keep thinking on. A custom
# endpoint or an OpenRouter route to the same model is a different provider and is not covered.
TOOL_CALL_THINKING_OFF: frozenset[str] = frozenset({"deepseek"})


class AgentConfig(BaseModel):
    role: AgentRole
    display_name: str = Field(..., min_length=1, max_length=80)
    provider: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    protocol: ProviderProtocol
    # Empty means "not chosen yet", which is a legitimate state: there is no
    # compiled model list to default to (see DEFAULT_AGENTS), and the app says so
    # at run time instead of calling an endpoint with an empty id.
    model_name: str = Field("", max_length=128)
    api_key_ref: str | None = None
    base_url: str | None = None
    system_prompt_override: str | None = Field(None, max_length=SYSTEM_PROMPT_OVERRIDE_MAX)
    temperature: float = Field(0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(4096, gt=0, le=200000)
    # How much thinking this role asks for, where the provider has a control for it. None leaves the
    # provider's default in force — the one value that cannot be wrong for a model with no such field.
    # The translation is per protocol (reasoning_effort, Anthropic/Gemini budgets, Ollama's `think`),
    # and a provider without the control accepts the keyword and ignores it.
    thinking_effort: ThinkingEffort | None = None
    # Ollama's context window for this role, in tokens. Ollama defaults to a
    # small window (4096) and *silently truncates* anything longer — the
    # librarian's evidence pack and the design role's contract simply do not
    # fit, and the model degrades a plan rather than erroring. Every seeded role
    # therefore ships a value (see `DEFAULT_AGENTS`); None is what a role is
    # left at once someone clears it, which is a real setting and the one the
    # server's own default is honestly described by. Only the Ollama provider
    # reads it; OpenAI-style APIs size the window server-side.
    num_ctx: int | None = Field(None, gt=0, le=1_000_000)
    # How long Ollama holds this model resident after a request finishes, as its
    # own duration string ("30m"), a bare number of seconds, "-1" for until the
    # server stops, or "0" to unload immediately. None sends nothing and leaves
    # Ollama's own default window — five minutes — in force, which is the honest
    # setting: role calls inside one goal are seconds apart and already warm, so
    # this is not a fix for a cold first call (that is the checkpoint load, and
    # raising `num_ctx` is what shrinks it). What it is for is the gap *between*
    # goals: a role called every few minutes pays a full reload each time, and on
    # a 7b model that is tens of seconds of nothing happening. Only Ollama reads
    # it — a hosted API has no process to keep alive.
    keep_alive: str | None = Field(None, max_length=32, pattern=KEEP_ALIVE_RE.pattern)
    # A second target this role may be called on when its primary is unusable —
    # no credential stored, the endpoint down, the model retired, or a reply the
    # contract cannot parse. Configured per role because the honest fallback
    # differs by job: a local model is fine for the scribe and a bad idea for the
    # fixer. Temperature and max_tokens stay the role's own: they describe the
    # job, not the model answering it.
    fallback_provider: str | None = Field(
        None, min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$"
    )
    fallback_model_name: str = Field("", max_length=128)
    fallback_protocol: ProviderProtocol | None = None
    fallback_base_url: str | None = None
    updated_at: float = 0

    @property
    def ollama_num_ctx(self) -> int | None:
        """The context window to request from Ollama, or None for its default.

        One indirection so a call site reads as intent (`num_ctx=cfg.ollama_num_ctx`)
        rather than as a field dump, and so a future policy — a floor for roles
        with big packs, say — has one home instead of five.
        """
        return self.num_ctx

    @property
    def ollama_keep_alive(self) -> str | None:
        """The residency window to ask Ollama for, or None to leave its default.

        The normalisation is a guard rather than the main path — `keep_alive` is
        validated on the way in, so a blank normally cannot reach here. It exists
        because the value goes straight into a request body, and an empty
        `keep_alive` is not "unset" to Ollama: it is a value the server has to
        reject, which would turn a cleared field into a failed goal.
        """
        value = (self.keep_alive or "").strip()
        return value or None

    @property
    def has_fallback(self) -> bool:
        """A fallback exists only if it names both a provider and a model.

        Half a fallback is not a fallback: it would fail at exactly the moment it
        was needed, so the engine treats an incomplete pair as unset rather than
        promising a rescue it cannot perform.
        """
        return bool((self.fallback_provider or "").strip() and (self.fallback_model_name or "").strip())


class AgentConfigUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    display_name: str | None = Field(None, min_length=1, max_length=80)
    provider: str | None = Field(None, min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    protocol: ProviderProtocol | None = None
    model_name: str | None = Field(None, max_length=128)
    api_key: str | None = Field(None, min_length=1, max_length=4096)
    base_url: str | None = Field(None, max_length=2048)
    system_prompt_override: str | None = Field(None, max_length=SYSTEM_PROMPT_OVERRIDE_MAX)
    temperature: float | None = Field(None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(None, gt=0, le=200000)
    # Explicit null clears back to the provider's default; absent leaves it unchanged.
    thinking_effort: ThinkingEffort | None = None
    num_ctx: int | None = Field(None, gt=0, le=1_000_000)
    # Explicit null clears back to Ollama's default window, like `num_ctx`.
    keep_alive: str | None = Field(None, max_length=32, pattern=KEEP_ALIVE_RE.pattern)
    # the patch through a typed struct where an explicit `null` and an absent
    # field are the same value, so "no fallback" needs a value of its own — and
    # the pattern allows exactly that one exception.
    fallback_provider: str | None = Field(
        None, max_length=64, pattern=r"^([a-z][a-z0-9_-]*)?$"
    )
    fallback_model_name: str | None = Field(None, max_length=128)
    fallback_protocol: ProviderProtocol | None = None
    fallback_base_url: str | None = Field(None, max_length=2048)


class Workspace(BaseModel):
    id: str
    name: str = Field(..., min_length=1, max_length=120)
    root_path: str
    # The workspace's brand contract: a path *relative to the root*, or "" for
    # unpinned. When set, the design agent reads it before deciding a direction
    # and must obey it instead of proposing one of its own. Convention is the
    # fallback — a `DESIGN.md` at the workspace root is discovered without being
    # pinned — so this field records a deliberate choice, not the only way to have
    # a contract. See docs/04 §4.0a.
    design_contract_path: str = ""
    created_at: float


class WorkspaceDesignContract(BaseModel):
    """Pin, or (with an empty path) unpin, a workspace's brand contract."""
    model_config = {"extra": "forbid"}
    path: str = Field("", max_length=400)


class WorkspaceFileList(BaseModel):
    """Every file path in a workspace, for the editor's quick-open (`GET /workspaces/{id}/files`)."""
    files: list[str]
    truncated: bool
    limit: int
    # Names left out because they are not UTF-8 text (docs/04 section 4.0). The route sends this model with
    # `response_model_exclude_defaults=True`, so the field is absent from the body unless it is non-zero and an ordinary
    # workspace's response is byte-for-byte what it always was. The same option drops any later defaulted field of this
    # model whose value equals its default: give such a field a reason before relying on it being sent.
    non_utf8_names: int = 0


class WorkspaceFile(BaseModel):
    """One file as the editor holds it: exact text, and the version a later save must name."""
    path: str
    content: str
    version: str
    size: int


class WorkspaceFileSave(BaseModel):
    """A person's Save. `extra: "forbid"`: this route replaces one file's text and is not a general file writer."""
    model_config = {"extra": "forbid"}
    path: str = Field(..., min_length=1, max_length=4096)
    content: str
    base_version: str = Field(..., min_length=1, max_length=128)


class WorkspaceFileSaved(BaseModel):
    path: str
    version: str
    size: int


class SkillCreate(BaseModel):
    """The Settings creator's fields. The route writes one file and is not a general body editor."""

    model_config = {"extra": "forbid"}
    name: str = Field(..., min_length=1, max_length=64)
    description: str = Field(..., min_length=1, max_length=200)
    moves: list[str] = Field(default_factory=list, max_length=24)
    instructions: str = Field(..., min_length=1)


# A remote MCP server is admitted from Settings and probed for its tool list;
# nothing here makes a tool callable. `secret` is write-only: the response model
# is a plain dict built by `engine/mcp.py` and carries `has_secret` instead.
McpAuthKind = Literal["none", "bearer", "header"]


class McpServerCreate(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(..., min_length=1, max_length=80)
    url: str = Field(..., min_length=1, max_length=2048)
    auth_kind: McpAuthKind = "none"
    auth_header: str = Field("", max_length=80)
    secret: str = Field("", max_length=4096)
    enabled: bool = True


class McpServerUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    name: str | None = Field(None, min_length=1, max_length=80)
    url: str | None = Field(None, min_length=1, max_length=2048)
    auth_kind: McpAuthKind | None = None
    auth_header: str | None = Field(None, max_length=80)
    # Absent keeps the stored secret; `clear_secret` is the explicit removal.
    secret: str | None = Field(None, max_length=4096)
    clear_secret: bool = False
    enabled: bool | None = None


class McpToolUpdate(BaseModel):
    """A person's authority for one discovered tool (`PUT /settings/mcp/{id}/tools/{tool}`).

    `authority: null` is "not admitted", and an enabled tool needs one. `act` is
    accepted by the model so the route can refuse it in one voice until the ship
    that enforces the goal's stored `RUNNING` status; this build admits `read` only.
    """

    model_config = {"extra": "forbid"}
    authority: Literal["read", "act"] | None = None
    enabled: bool = False


class SkillImport(BaseModel):
    """An uploaded Markdown file. `filename` is a label and a fallback name, never a path."""

    model_config = {"extra": "forbid"}
    filename: str = Field(..., min_length=1, max_length=255)
    content: str = Field(..., min_length=1)


class SkillCreated(BaseModel):
    """A workspace skill the Settings creator just made."""

    workspace_id: str
    name: str
    description: str
    path: str
    source: str
    moves: list[str]
    shadows: bool


class WorkspaceGit(BaseModel):
    """A workspace's repository state, for the panel header (`GET /workspaces/{id}/git`, `docs/04` §6).

    Every field is a quiet answer rather than an error: a folder that is not a repository, a repository with
    no commits and a detached head all return 200 with `branch: null` and a sentence in `reason`, because
    "there is no branch to show" is true, not a failed request. `dirty` counts a change of any kind git's
    porcelain output names — a staged edit, an unstaged one, an untracked file — and `ahead`/`behind` are 0
    when there is no upstream to compare with.
    """

    branch: str | None = None
    detached: bool = False
    dirty: bool = False
    ahead: int = 0
    behind: int = 0
    reason: str | None = None


class WorkspacePush(BaseModel):
    """The result of a person's push (`POST /workspaces/{id}/push`, `docs/04` §6).

    A refused push is a 200 with `ok: false` and the sentence git or the repository gave, not an error:
    "no origin remote" and "your key was refused" are outcomes the panel can show. `pr_url` is
    GitHub's pull-request form for the branch that was pushed, present only when `origin` is GitHub.
    The engine never creates a pull request through GitHub's API, and never stores a GitHub token.
    `remote` is that origin URL with any embedded userinfo removed, so a token in it is not echoed
    into a response the window renders (`engine/git.py` `sanitize_remote_url`).
    """

    ok: bool
    branch: str | None = None
    remote: str | None = None
    sha: str | None = None
    pr_url: str | None = None
    reason: str | None = None


class WorkspaceCheck(BaseModel):
    """One check run GitHub reported for a commit. Its `url` is empty when GitHub did not send one."""

    name: str
    status: str
    conclusion: str | None = None
    url: str = ""


class WorkspaceChecks(BaseModel):
    """The commit's checks as `GET /workspaces/{id}/ci` answers them (`docs/04` §6).

    `state` is `none`, `pending`, `success`, `failure` or `unknown`. The last one carries a `reason` —
    no GitHub origin, no commit, a private repository, an exhausted anonymous rate limit — because
    "could not read" must never be drawn as "passed".
    """

    state: str
    sha: str | None = None
    url: str | None = None
    checks: list[WorkspaceCheck] = Field(default_factory=list)
    reason: str | None = None


class Conversation(BaseModel):
    """A thread of turns in a workspace — the thing a tab points at.

    Deliberately not a goal. A goal is one run: a plan, steps, a verifier, a
    commit. A conversation is the question several runs answer, and a chat that
    could only hold one run at a time is what the transcript's single message
    array was. Held in the engine rather than the client so a thread survives the
    window that opened it.
    """

    id: str
    workspace_id: str
    # Empty until a turn names it; `GoalService.split_title_description` is the
    # normaliser. No default title is invented here — a placeholder in the UI is
    # more honest than a string the user never chose.
    title: str = Field("", max_length=200)
    # Archived rather than deleted: a goal belongs to the thread it was asked in,
    # and dropping the thread would orphan the history.
    archived: bool = False
    # The thread this one was branched from, when it was started from inside
    # another thread rather than from an empty panel. `None` is the ordinary
    # case and is not a lesser one: most threads are top-level, and this says
    # where the *others* came from rather than ranking them.
    parent_id: str | None = None
    # The parent's name at the time this was read, joined in by the query rather
    # than left for the client to resolve.
    #
    # `parent_id` alone is not enough to label a row. The panel lists one
    # workspace's live threads and hides archived ones, so a child whose parent
    # has been archived cannot find its parent's name in that list — and the
    # label degrades to a generic word *permanently*, with the name still in the
    # database and nothing able to reach it. Carrying the name means the lineage
    # is data: it survives the parent being archived, and it is only `None` when
    # the parent row is genuinely gone.
    parent_title: str | None = None
    created_at: float
    updated_at: float


class ConversationCreate(BaseModel):
    """Starting a thread, optionally from inside another one.

    `parent_id` is the whole difference between "a new thread on the chat I am
    looking at" and "a brand-new chat": both are a fresh conversation, and
    without a link from the child to its parent they are the same row. It is
    set here and only here — `ConversationUpdate` is `extra: "forbid"`, so
    there is no route by which a thread can be re-parented after the fact, and
    the shape of a thread's history cannot be rewritten from the client.
    """

    model_config = {"extra": "forbid"}
    # Bounded here as well as at the table, because a lone surrogate in an id is
    # accepted by a plain `str` and then cannot be bound to SQLite: the request
    # used to reach the driver and answer 500. Every id the engine issues is a
    # UUID, so this is a ceiling, not a shape the API relies on.
    workspace_id: str = Field(..., min_length=1, max_length=64)
    title: str = Field("", max_length=20000)
    parent_id: str | None = Field(None, max_length=64)


class ConversationUpdate(BaseModel):
    """The one mutable thing about a conversation is what it is called.

    `extra: "forbid"` here is load-bearing in the same way it is on
    `GoalCreate`: a client cannot reach around the declared shape to set
    `archived` on a rename, or smuggle an `agent_config` through a rename route
    that was never meant to carry one.
    """

    model_config = {"extra": "forbid"}
    title: str = Field(..., min_length=1, max_length=20000)


class ConversationTurn(BaseModel):
    """One turn: the user's question and the goal that answered it.

    Read-only and derived — the stored facts are the goal and its events, so a
    turn is a shape the API draws rather than a row anyone could get out of step
    with. A goal with no `conversation_id` is its own single-turn thread, which
    is how pre-migration history reads.
    """

    goal_id: str
    conversation_id: str | None = None
    prompt: str
    status: GoalStatus
    created_at: float


class ConversationCompaction(BaseModel):
    """One rolling summary of a thread's earlier turns.

    The raw turns stay where they are; this is the second reading the model is
    shown instead of them. `covers_through` is the `created_at` of the last turn
    the summary replaces, so the turns after it are exactly the ones still sent
    verbatim — a timestamp, not a row count, because a turn may be deleted and a
    count would then point at the wrong boundary.
    """

    id: str
    conversation_id: str
    summary: str
    turns: int
    covers_through: float
    created_at: float


class CompactionStatus(BaseModel):
    """What the Session drawer shows about one thread, from one consistent read."""

    conversation_id: str
    latest: ConversationCompaction | None = None
    turns: int
    compactable: int
    keep_turns: int
    auto: bool


class ShellTab(BaseModel):
    """One open tab, as the engine holds it: an identity, a place, and a payload.

    What the engine stores and what the window shows are deliberately different
    amounts of the same thing. `key` and `position` are the shared part — which
    tabs exist, and in what order — because that is the part two windows must
    agree about. `payload` is the rest (a chat tab's thread, a browser tab's
    address and history stack) and is a string of JSON the engine does not
    interpret: it is bounded and parsed for validity, and nothing more. A tab's
    shape belongs to the window showing it, and a store that learns a view's
    shape is how the two drift apart.
    """

    key: str = Field(..., min_length=1, max_length=64)
    position: int = Field(..., ge=0, le=10_000)
    kind: Literal["chat", "browser"]
    # Bounded because this is client-authored text the engine stores on its
    # behalf: 32k is far past any real tab (a 100-entry history is a few
    # kilobytes) and small enough that a client cannot use a tab row to fill the
    # database.
    payload: str = Field(..., max_length=32_000)
    updated_at: float


class ShellTabWrite(BaseModel):
    """One tab's arrival, as a client sends it.

    `extra: "forbid"` for the reason `ConversationUpdate` carries it: a body
    that tried to set `updated_at` here would be a client inventing the one
    fact the engine owns.
    """

    model_config = {"extra": "forbid"}
    key: str = Field(..., min_length=1, max_length=64)
    position: int = Field(..., ge=0, le=10_000)
    kind: Literal["chat", "browser"]
    payload: str = Field(..., max_length=32_000)


class Goal(BaseModel):
    id: str
    workspace_id: str
    # The thread this run belongs to. `None` for a goal that predates
    # conversations, which reads as its own thread.
    conversation_id: str | None = None
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field("", max_length=20000)
    status: GoalStatus
    dry_run: bool = False
    # plan_only: run planning only; execution is blocked until the user
    # explicitly enables it via POST /goals/{id}/enable-execution.
    plan_only: bool = False
    # parallel: independent steps of this goal may run concurrently.
    parallel: bool = False
    # allow_network: this goal's test commands may reach the network. Off by default; the engine-wide
    # `sandbox_network` setting is the other half of the same opt-in.
    allow_network: bool = False
    # mode: what this goal is *for*. "normal" is the default pipeline; "design"
    # makes the workspace's own brand contract the deliverable — the design
    # agent proposes/revises DESIGN.md, a step writes it for real, and the
    # critic reviews it before anyone pins it. "knowledge" inverts the same
    # shape around CODIFY.md: the design agent authors the file, a step writes
    # it, the critic reviews it, and every later goal's librarian reads it as a
    # prior. "chat" is a turn rather than a run — see `GoalMode`. docs/04 §4.0a.2.
    mode: GoalMode = "normal"
    # trace: record this goal's model calls so the run can be replayed without
    # a provider (docs/04 §8). Off by default and per goal, because a
    # recording is a copy of model output about the user's code — something to
    # switch on for one run, not a thing the engine quietly does to every goal.
    trace: bool = False
    version: int = Field(0, ge=0)
    created_at: float
    updated_at: float
    provider: str | None = None
    model: str | None = None


class PlanStep(BaseModel):
    id: str
    goal_id: str
    ordinal: int = Field(..., ge=0)
    title: str
    description: str
    suggested_paths: list[str] = []
    status: StepStatus = "PENDING"
    review_notes: str | None = None
    commit_message: str | None = None
    last_agent_role: AgentRole | None = None


# The largest integer SQLite binds. A client-supplied version above it is an OverflowError in the driver, so the
# models refuse it as a 422 instead.
SQLITE_INT_MAX = 2**63 - 1


class PlanStepUpdate(BaseModel):
    """Patch for a single plan step (pre-execution editing of plan-only goals)."""
    model_config = {"extra": "forbid"}
    expected_version: int = Field(..., ge=0, le=SQLITE_INT_MAX)
    title: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, min_length=1, max_length=20000)
    suggested_paths: list[str] | None = Field(None, max_length=50)


# Any code point in this range inside a Python `str` is a lone surrogate: a valid pair is already
# one astral character by the time it is a `str`, so there is no pair left to protect.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _scrub_text(text: str) -> str:
    if _SURROGATE.search(text) is None:
        return text
    # Through UTF-16, so two halves that happen to sit side by side become the one character they
    # spell (which is what `json.loads` of the stored row would have made of them) and every half
    # that does not becomes U+FFFD. Idempotent: the result holds no surrogate to find again.
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


#: Characters that carry nothing a reader can see, and so can carry instructions only a model reads: zero-width
#: and bidirectional controls (embeddings, overrides and isolates), the word joiners, the BOM, the variation
#: selectors, and the Unicode "tag" block. One definition, because three copies of it had drifted apart.
INVISIBLE_CHARS = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\ufe00-\ufe0f"
    "\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)


def strip_invisible(text: str) -> str:
    """`text` without the characters in `INVISIBLE_CHARS`."""
    return INVISIBLE_CHARS.sub("", text)


def scrub_surrogates(value: Any) -> Any:
    """`value` with every lone surrogate in its strings replaced by U+FFFD.

    A model can put `\\ud800` in a JSON reply, and `json.loads` turns it into a `str` that Python holds
    happily and that cannot be encoded to UTF-8 by anything that follows: pydantic's
    `model_dump_json`, Starlette's JSON response, a WebSocket text frame. The stored row is no
    defence (`db.dumps` escapes it, so it is written fine and comes back as the same poisoned
    `str`), which is how one character made a goal's whole log unreadable. See docs/04 section 6.

    Walks `str`, `dict` (keys as well as values) and `list`; every other type, and every `str` that
    is already clean, is returned as the same object. A container is rebuilt only from the first
    element that changed, and only along the path to it, so the usual payload costs one pass and no
    allocation, and a payload of n strings costs O(n), never O(n^2).

    Keys are scrubbed too, so two keys that differ only in a lone surrogate (`{"\\ud800": 1, "\\udc00": 2}`)
    become the same key and the later value is the one kept; a model's reply is the only place such keys
    come from and nothing reads a payload by one.
    """
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, dict):
        rebuilt: dict[Any, Any] | None = None
        for position, (key, item) in enumerate(value.items()):
            clean_key = scrub_surrogates(key)
            clean_item = scrub_surrogates(item)
            if rebuilt is None:
                if clean_key is key and clean_item is item:
                    continue
                rebuilt = dict(itertools.islice(value.items(), position))
            rebuilt[clean_key] = clean_item
        return value if rebuilt is None else rebuilt
    if isinstance(value, list):
        out: list[Any] | None = None
        for position, item in enumerate(value):
            clean = scrub_surrogates(item)
            if out is None:
                if clean is item:
                    continue
                out = value[:position]
            out.append(clean)
        return value if out is None else out
    return value


# What `db.dumps` writes for a lone surrogate (`\ud800`, lower case; upper case is allowed for here too). A
# stored payload with none of these cannot hold one, so reading it needs no walk.
_ESCAPED_SURROGATE = re.compile(r"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")


def loads_payload(raw: str | None) -> Any:
    """`json.loads` of a stored `events.payload`, with every lone surrogate scrubbed.

    For the readers that take a row from SQL and never build an `Event` (the statistics screen, the model
    list): a row written before `publish` scrubbed still holds the escape, and `json.loads` hands it back
    as a `str` that cannot be put in a response. Raises what `json.loads` raises, so a caller's existing
    `except (TypeError, ValueError)` is unchanged. A row with no escape in it is not walked.
    """
    text = raw or "{}"
    data = json.loads(text)
    return scrub_surrogates(data) if _ESCAPED_SURROGATE.search(text) else data


def scrub_payload_text(raw: str) -> str:
    """A stored payload, still as JSON text, with its lone surrogates replaced; `raw` itself when it has none.

    For `recall_events`, whose rows go to `engine.recall.project` as text. Text that is not JSON is returned
    as it came, because that reader already treats it as an empty payload.
    """
    if _ESCAPED_SURROGATE.search(raw) is None:
        return raw
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    cleaned = scrub_surrogates(data)
    return raw if cleaned is data else json.dumps(cleaned, separators=(",", ":"))


def _scrub_payload(payload: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = scrub_surrogates(payload)
    return cleaned


class Event(BaseModel):
    id: str
    goal_id: str
    step_id: str | None = None
    type: EventType
    # The one door every Event goes through: a new one built by the engine, and a row read back from
    # the table. The second is what heals logs written before this existed, with no migration,
    # because the damage was only ever in how the text is *read*. An `AfterValidator` rather than a
    # `field_validator`, on purpose: tests/test_error_contract.py sweeps the decorated validators of
    # this module and demands a request that trips each into a 422, and this one never rejects, it
    # normalises.
    payload: Annotated[dict[str, Any], AfterValidator(_scrub_payload)]
    timestamp: float
    sequence: int


class WorkspaceCreate(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(..., min_length=1, max_length=120)
    root_path: str


class GoalConversationUpdate(BaseModel):
    """Which thread an existing goal belongs to.

    The write `POST /goals` cannot make: a goal that predates conversations —
    or one restored from history — starts with no thread, and the link has to
    be settable after the row exists (docs/09 §6). `extra: "forbid"` for
    exactly the reason `GoalCreate` and `ConversationUpdate` carry it: this
    route moves one link and refuses to be a general goal editor, the same
    reach-around invariant 2 closes on `POST /goals`.
    """

    model_config = {"extra": "forbid"}
    conversation_id: str = Field(..., min_length=1, max_length=64)


class GoalCreate(BaseModel):
    model_config = {"extra": "forbid"}
    workspace_id: str = Field(..., min_length=1, max_length=64)
    # Which thread to append this run to. Optional, and a *known* field: the
    # `extra: "forbid"` above is invariant 2 (docs/00 §6.2) and adding a field
    # the API actually accepts does not weaken it — `agent_config` and anything
    # else unlisted are still refused.
    conversation_id: str | None = Field(None, max_length=64)
    # Chat UIs send the whole prompt as `title`; accept up to the description
    # cap and let GoalService.split_title_description normalize it down to a
    # 200-char title. The Goal model (storage/response) still enforces 200.
    title: str = Field(..., min_length=1, max_length=20000)
    description: str = Field("", max_length=20000)
    dry_run: bool = False
    plan_only: bool = False
    parallel: bool = False
    # The per-goal network opt-in: a package install or a remote test may need it, and nothing else does.
    allow_network: bool = False
    # Which pipeline this goal runs. "normal", "design" and "knowledge" exist; a
    # client sending anything else gets a 422 from the model itself, not a goal
    # that quietly runs the default.
    #
    # "chat" is refused here even though it is a legal `GoalMode`, because this
    # route is the door to *running a pipeline* and a chat goal has no pipeline.
    # The turn route creates it. One door, so "what can a client start" stays a
    # question with one answer.
    mode: GoalMode = "normal"

    @field_validator("mode")
    @classmethod
    def _refuse_chat(cls, value: str) -> str:
        if value == "chat":
            raise ValueError(
                "mode 'chat' is created by POST /conversations/{id}/turns, which "
                "classifies the request itself; POST /goals starts a pipeline and "
                "cannot make a turn"
            )
        return value
    # Opt this goal into tracing (docs/04 §8). A client may also turn it on
    # later with `PUT /goals/{id}/trace` before the run starts; both are the
    # user asking for a recording they can delete.
    trace: bool = False
    # Recorded on the goal and read back into a JSON response, so these carry
    # the settings' own caps: a plain `str` accepts a lone surrogate, which no
    # response can encode.
    provider: str | None = Field(None, max_length=64)
    model: str | None = Field(None, max_length=128)


class ProviderKeyUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    provider: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    api_key: str = Field(..., min_length=1, max_length=4096)

    @field_validator("api_key")
    @classmethod
    def _a_key_is_one_token(cls, value: str) -> str:
        """A pasted key arrives with a newline on it, and a header cannot carry one.

        Stripped rather than refused, because the newline is the paste and not the key. What is left
        must have no whitespace or control character in it: that is not a key, and an HTTP client
        would refuse it later, with the value in its message.
        """
        value = value.strip()
        if not value or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("an API key has no spaces or control characters in it")
        return value


class HistoryClear(BaseModel):
    """`POST /history/clear`: the phrase a person typed, which the engine checks itself (`engine/history.py`)."""

    model_config = {"extra": "forbid"}
    confirm: str = Field(..., max_length=64)


class StateRestoreRequest(BaseModel):
    """`POST /state/restore`: stage either a saved backup by filename or an uploaded `.db` file (`engine/backup.py`)."""

    model_config = {"extra": "forbid"}
    filename: str | None = Field(None, max_length=200)
    data_base64: str | None = Field(None, max_length=90_000_000)
    source_name: str | None = Field(None, max_length=200)

    @model_validator(mode="after")
    def _one_source(self) -> StateRestoreRequest:
        has_file = bool((self.filename or "").strip())
        has_data = bool((self.data_base64 or "").strip())
        if has_file == has_data:
            raise ValueError("provide either `filename` or `data_base64` (not both)")
        return self


class TurnCreate(BaseModel):
    """One turn in a thread: what the user said, and nothing else.

    Deliberately *not* a `GoalCreate`. The flags that shape a run — `dry_run`,
    `plan_only`, `parallel`, `mode` — are absent rather than defaulted, because
    the whole point of this route is that the caller does not choose the
    pipeline: the gate classifies the request and the engine picks. A turn body
    that could say `mode: "design"` would be a second door onto goal creation,
    and `docs/09` §10 exists so there is exactly one.

    `extra: "forbid"` is invariant 2 (docs/00 §6.2) for the same reason it is on
    every other write here: `agent_config` and anything else unlisted is a 422,
    not a silently accepted field.
    """

    model_config = {"extra": "forbid"}
    # The user's words. A turn with nothing to say is not a turn — `min_length=1`
    # after the strip below is what makes "  " a 422 rather than a goal whose
    # planner is handed an empty request.
    prompt: str = Field(..., min_length=1, max_length=20000)
    # The command bar's model choice. It is recorded on the goal, and it **routes this turn's own model
    # calls**: the conductor's loop and the plain reply, instead of the conductor model the settings name
    # (`AgentOrchestrator.turn_pick`). It is read from the goal row and written nowhere else: no role row,
    # no engine setting (docs/00 §6.2 is about *writing* configuration, and this writes none). The eight roles
    # a move calls keep running on their own configuration, which only the settings routes change — with one
    # exception: a role with no model chosen borrows this pair for the run, because an empty slot is not a
    # choice. That borrow writes nothing either (docs/09 §10.20).
    #
    # Both or neither: half a pair names nothing to call. The caps are the settings' own
    # (`conductor_provider` 64, `conductor_model` 128), because this is the same two strings by another door
    # and a value the settings would refuse must not be accepted here.
    provider: str | None = Field(None, max_length=64)
    model: str | None = Field(None, max_length=128)
    # Record this turn's model calls (docs/04 §8), same opt-in as a goal.
    trace: bool = False

    @model_validator(mode="after")
    def _a_pair_or_nothing(self) -> TurnCreate:
        # A prompt of only whitespace is not a turn: refused here, not only at the route, so a
        # caller that builds a `TurnCreate` directly cannot hand the planner an empty request.
        # The text itself is left as typed (leading indentation can be part of a code paste).
        if not self.prompt.strip():
            raise ValueError("a turn needs words: `prompt` is empty once whitespace is removed")
        provider = (self.provider or "").strip() or None
        model = (self.model or "").strip() or None
        if (provider is None) != (model is None):
            raise ValueError("name both `provider` and `model`, or neither: half a pair names nothing to call")
        self.provider, self.model = provider, model
        return self


class VersionedAction(BaseModel):
    model_config = {"extra": "forbid"}
    expected_version: int = Field(..., ge=0, le=SQLITE_INT_MAX)


class SpeakRequest(BaseModel):
    """Text to read aloud (`POST /audio/speak`). The voice and model are settings, not request fields."""

    model_config = {"extra": "forbid"}
    # Bounded here for memory; the friendlier limit (`speech.MAX_SPEAK_CHARS`) is the route's.
    text: str = Field(..., max_length=20000)


class TraceToggle(BaseModel):
    """Whether a goal records its model calls (docs/04 §8).

    A separate body from `VersionedAction`: turning recording on is not a
    status change and carries no version to guard, because the thing it
    touches (this goal's own recording) is not shared with anybody else.
    """

    model_config = {"extra": "forbid"}
    enabled: bool


class GoalDetail(Goal):
    steps: list[PlanStep] = []


class ErrorBody(BaseModel):
    """The engine's own refusal: a stable `code` and a sentence a person can act on.

    Every coded refusal — every `ApiError`, from a route or from deep inside a
    service — is returned as this, by one exception handler, so the shape does not
    depend on which layer noticed the problem.

    This is declared rather than implied because the alternative is what this file
    carried for a while: a model named `ErrorBody` that nothing referenced, an
    OpenAPI schema that described successes and nothing else, and a client that
    had to guess whether a given failure carried `code`, `message` or `detail`.

    Extras are allowed on purpose, and that is part of the contract rather than a
    loophole. A refusal may attach the facts a caller needs in order to act:
    `workspace_not_empty` carries the goal count, so a confirm dialog can name
    the cascade before the user agrees to it. `code` and `message` are what every
    caller may rely on; the rest is the refusal explaining itself, and a client
    that ignores it loses detail, never correctness.
    """

    model_config = {"extra": "allow"}
    code: str
    message: str


def _role(
    role: AgentRole,
    display_name: str,
    temperature: float,
    max_tokens: int,
    num_ctx: int,
) -> AgentConfig:
    """A seeded role: a local provider and **no model name**.

    Seeding an id here would be a hardcoded model list, which is the exact thing
    this build has none of: a compiled default is wrong within weeks (retired,
    renamed), it cannot know what this machine can actually reach, and shipping
    one meant every role pointed at a provider whose key the user had not added
    yet — so a fresh install failed on the first prompt with nothing to explain
    it.

    The seeded provider is the local one because it is the only provider that
    needs no credential. Which *model* to call is discovered live and chosen in
    Settings → Agent Roles; until then the engine says so plainly instead of
    calling an endpoint with an empty model id.
    """
    return AgentConfig(
        role=role,
        display_name=display_name,
        provider="ollama",
        protocol="ollama",
        model_name="",
        temperature=temperature,
        max_tokens=max_tokens,
        num_ctx=num_ctx,
        updated_at=0,
    )


DEFAULT_AGENTS: list[AgentConfig] = [
    # **Context windows are seeded, not left to the server.** Ollama's own
    # default is 4096 and it *silently truncates* anything longer — the model
    # answers from a partial prompt and returns a degraded result rather than an
    # error, so nothing anywhere points at the cause. A fresh install that never
    # opened Settings therefore ran its whole pipeline truncated, which is the
    # worst possible way for this to be fixed: the field existed, was
    # documented, and was empty.
    #
    # The allocation is by *what the role is handed*, not by how important it
    # is, and that is not the same ranking. Four roles receive payloads built out
    # of the librarian's evidence pack — the librarian quoting what it read, the
    # designer reasoning over it, the planner planning against it, and the fixer
    # receiving it **plus the current contents of every file the step touches**,
    # inlined (`engine/executor.py`, `_write`). Those four get 32768, which is
    # qwen2.5-coder's ceiling, so raising it further would be asking for a
    # window the model cannot use.
    #
    # The two that read *results* rather than material get half: the verifier's
    # test output and the critic's diff are unbounded in principle but are
    # summaries in practice. The gate and the scribe are genuinely small — the
    # gate's state is clipped to 4000 characters by `build_state`, and the
    # scribe answers with a summary and a commit message.
    #
    # Seeding only reaches *new* installs, deliberately. A migration that
    # backfilled existing rows would silently raise memory use under a running
    # user who never chose it, and this value is the user's to set on an install
    # that already exists. An older install keeps Ollama's 4096 until someone
    # opens Settings → Agent Roles and raises it, which is the honest state: the
    # field is there, it says what is in force, and the choice is visible.
    #
    # These are seeds, not policy. Every one of them is a normal stored value the
    # user can change, and clearing the field returns the role to the server's
    # default — which is why `None` still means what it means in the model.
    #
    # Laya is a non-generative System-1 decision engine, not a chat model. When
    # `pip install laya` + local weights are present it runs in-process (~33 ms,
    # no tokens); otherwise this role's LLM answers the same typed contract as a
    # documented fallback. See engine/laya.py.
    _role("laya", "Laya — System-1 Gate", temperature=0.0, max_tokens=512, num_ctx=8192),
    # The seven role slots. Output budgets follow the job: the librarian answers
    # with evidence packs rather than prose but needs room for what it quotes,
    # the fixer emits whole files (largest), and the verifier and scribe answer
    # with a few lines.
    _role("librarian", "Librarian Agent", temperature=0.1, max_tokens=8192, num_ctx=32768),
    # Direction-setting is the most open-ended reasoning job in the pipeline, so
    # it runs warmer than the planner; and it can hand back a whole DESIGN.md
    # body for the fixer to write, which is why its budget is the librarian's
    # rather than the critic's.
    _role("design", "Design Agent", temperature=0.4, max_tokens=8192, num_ctx=32768),
    _role("planner", "Planner Agent", temperature=0.3, max_tokens=4096, num_ctx=32768),
    _role("fixer", "Fixer Agent", temperature=0.1, max_tokens=8192, num_ctx=32768),
    _role("verifier", "Verifier Agent", temperature=0.0, max_tokens=2048, num_ctx=16384),
    _role("critic", "Critic Agent", temperature=0.2, max_tokens=4096, num_ctx=16384),
    _role("scribe", "Scribe Agent", temperature=0.4, max_tokens=1024, num_ctx=8192),
]

# Role ids that earlier builds shipped, and the slot that inherited their job.
# Existing installs keep their configured provider and model (see
# `db.migrate_agent_roles`); without this they would silently lose them and every
# role would look unconfigured after an upgrade.
LEGACY_ROLE_RENAMES: dict[str, str] = {
    "coder": "fixer",
    "tester": "verifier",
    "reviewer": "critic",
    "summarizer": "scribe",
}


# ── the suggestions inbox (engine/suggestions.py, docs/09 §10.22) ─────────────────────────────────────────────────
#
# A closed set, like the pause reasons: the inbox says something specific for each kind, and a new one cannot arrive
# without a decision about what to say.
SuggestionKind = Literal["failing_command", "paused_goal", "stale_health_review", "red_ci"]
SuggestionStatus = Literal["open", "accepted", "dismissed"]


class Suggestion(BaseModel):
    """One thing the engine noticed. An offer: reading it does nothing, and only a person's click can act on it.

    `evidence` is what the finding was read from, as short facts a person can check (ids, counts, times); text that
    came from a repository or a model is a field of those facts, never part of `title` or `prompt` beyond a bounded,
    single-line quotation. `prompt` is what the person's own turn would say if they accept.
    """

    id: str
    workspace_id: str
    kind: SuggestionKind
    title: str
    detail: str
    evidence: list[dict[str, Any]]
    prompt: str
    status: SuggestionStatus
    snoozed_until: float | None
    goal_id: str | None
    created_at: float
    updated_at: float


class SuggestionList(BaseModel):
    """The inbox as a window shows it: what is open now, and how many are asleep."""

    suggestions: list[Suggestion]
    snoozed: int


class SuggestionSnooze(BaseModel):
    model_config = {"extra": "forbid"}
    # A day is the useful unit and a week the longest: a suggestion put off for longer is one to dismiss.
    hours: int = Field(24, ge=1, le=168)


class SuggestionAccept(BaseModel):
    """The turn a person made from a suggestion. The engine records the link; it never makes the turn."""

    model_config = {"extra": "forbid"}
    goal_id: str = Field(..., min_length=1, max_length=200)


class NoteCreate(BaseModel):
    """One standing note (`POST /settings/notes`). The service holds the real limit; this one only bounds the body."""

    model_config = {"extra": "forbid"}
    text: str = Field(..., min_length=1, max_length=2000)
