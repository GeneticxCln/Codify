/**
 * A turn is a conversation, not a gate report.
 *
 * Two layers, because a rule can be right and still not reach the screen:
 *
 * 1. **the rules** — `turnTranscript.ts`: what a turn's reply is, when the live
 *    streamed text stands in for it, and what counts as something to act on;
 * 2. **the screen** — `ChatTimeline`, rendered through `react-dom/server`: a
 *    benign turn shows the answer as prose and *nothing about Laya*, no status
 *    badge and no role spine, while a blocked turn shows the verdict, because a
 *    refusal with no reason is a bug report.
 *
 * The events in the fixtures are the ones the engine now publishes for each case
 * (`ExecutorService.run_chat`): a benign turn logs its reply and a `goal_status`,
 * and never a `laya_decision` — the stage record is where the gate's having run
 * is measured, and that is a Python-side pin (`tests/test_turns.py`).
 */
import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { registerTsx } from "./tsxLoader.ts";
registerTsx();

// Dynamic, and after the hook: a static import is hoisted and resolved before
// `registerTsx()` has run, which fails with ERR_UNKNOWN_FILE_EXTENSION.
const { isConversationalTurn, turnAlerts, turnLiveActivity, turnLiveText, turnReply } = await import(
  "../src/turnTranscript.ts"
);
const { ChatTimeline } = await import("../src/components/ChatTimeline.tsx");

import type { Event, Goal, PlanStep } from "../src/types.ts";

const event = (
  sequence: number,
  type: Event["type"],
  payload: Record<string, any>,
): Event => ({
  id: `e${sequence}`,
  goal_id: "g1",
  step_id: null,
  type,
  payload,
  timestamp: sequence,
  sequence,
});

const goal = (overrides: Partial<Goal> = {}): Goal => ({
  id: "g1",
  workspace_id: "w1",
  conversation_id: "c1",
  title: "hi",
  description: "hi",
  status: "COMPLETED",
  dry_run: false,
  plan_only: false,
  parallel: false,
  mode: "chat",
  trace: false,
  version: 3,
  created_at: 0,
  updated_at: 0,
  steps: [],
  ...overrides,
});

// ── the rules ─────────────────────────────────────────────────────────────

test("the reply is the log line the engine flagged as this turn's", () => {
  const events = [
    event(1, "log", { level: "info", message: "conductor called read_file({})" }),
    event(2, "log", { level: "info", message: "Hello! What would you like to work on?", turn: true }),
    event(3, "goal_status", { status: "COMPLETED" }),
  ];
  assert.equal(turnReply(events), "Hello! What would you like to work on?");
});

test("an unfiled log line is never mistaken for the answer", () => {
  // The flag, not "the last log", is the contract: a run's telemetry is a log
  // line too, and reading the newest one as the reply would quote a warning as
  // if the assistant had said it.
  const events = [
    event(1, "log", { level: "info", message: "Hello!", turn: true }),
    event(2, "log", { level: "warn", message: "risk score 2.00/2 — destructive" }),
  ];
  assert.equal(turnReply(events), "Hello!");
});

test("a turn with no reply yet has none, rather than an empty string", () => {
  assert.equal(turnReply([event(1, "goal_status", { status: "PLANNING" })]), null);
  assert.equal(turnReply([]), null);
  assert.equal(turnReply(undefined), null);
});

test("the live text is the newest snapshot, not every snapshot concatenated", () => {
  // `Conductor.on_text` hands over the whole reply each time the model finishes
  // talking, so the events are snapshots of one answer: joining them would print
  // the sentence three times.
  const events = [
    event(1, "model_delta", { role: "conductor", text: "Look" }),
    event(2, "model_delta", { role: "conductor", text: "Looking at the file." }),
  ];
  assert.equal(turnLiveText(events), "Looking at the file.");
  assert.equal(turnLiveText([event(1, "log", { message: "x", turn: true })]), null);
});

test("only what a person can act on is an alert", () => {
  const events = [
    event(1, "agent_assigned", { role: "laya", provider: "laya", model: "m" }),
    event(2, "log", { level: "info", message: "conductor called read_file({})" }),
    event(3, "log", { level: "warn", message: "risk score 2.00/2 — destructive" }),
    event(4, "log", { level: "info", message: "the answer", turn: true }),
    event(5, "error", { code: "laya_blocked", message: "blocked by Laya" }),
    event(6, "laya_decision", { engine: "sdk", blocked: true }),
  ];
  assert.deepEqual(
    turnAlerts(events).map((a) => [a.kind, a.text]),
    [
      ["warn", "risk score 2.00/2 — destructive"],
      ["error", "[laya_blocked] blocked by Laya"],
      ["gate", ""],
    ],
  );
});

test("an answer that came from another model says so", () => {
  // The model the user picked was not the model that replied. That is a fact
  // about the answer, and a conversation silent about it reads as though the
  // chosen model answered.
  const events = [
    event(1, "provider_fallback", {
      role: "scribe",
      from: { provider: "openai", model: "gpt-4o" },
      to: { provider: "ollama", model: "qwen2.5-coder:7b" },
      code: "provider_unreachable",
      detail: "connection refused",
    }),
    event(2, "agent_call_failed", {
      role: "scribe",
      target: "primary",
      code: "http_500",
      message: "the provider answered 500",
    }),
  ];
  assert.deepEqual(
    turnAlerts(events).map((a) => [a.kind, a.text]),
    [
      ["warn", "openai/gpt-4o → ollama/qwen2.5-coder:7b (provider_unreachable)"],
      ["error", "[http_500] the provider answered 500"],
    ],
  );
});

test("a turn that planned is a run, so the conversation rules stand aside", () => {
  assert.equal(isConversationalTurn(goal()), true);
  assert.equal(
    isConversationalTurn(goal({ steps: [{ id: "s1" } as PlanStep] })),
    false,
    "a plan to approve is the whole point of the run's card",
  );
  assert.equal(isConversationalTurn(goal({ mode: "normal" })), false);
  assert.equal(isConversationalTurn(undefined), false);
});

// ── the screen ────────────────────────────────────────────────────────────

const noop = (): void => {};

const timeline = (events: Event[], goalOverrides: Partial<Goal> = {}): string =>
  renderToStaticMarkup(
    React.createElement(ChatTimeline, {
      messages: [
        { id: "u1", role: "user", content: "hi", timestamp: 0 },
        {
          id: "a1",
          role: "assistant",
          content: "",
          timestamp: 1,
          goal: goal(goalOverrides),
          events,
        },
      ],
      pinnedContracts: {},
      onStartGoal: noop,
      onEnableExecution: noop,
      onApplyGoal: noop,
      onEditStep: () => true,
      onPauseGoal: noop,
      onCancelGoal: noop,
      onSetGoalTrace: noop,
      onDeleteGoal: noop,
      onRetryStep: noop,
      onOpenSettings: noop,
      onImportAudit: noop,
      onPinDesignContract: async () => {},
    }) as never,
  );

const text = (markup: string): string =>
  markup
    .replace(/<[^>]+>/g, " ")
    .replace(/&#x27;/g, "'")
    .replace(/\s+/g, " ")
    .trim();

test("a benign turn renders as the reply, and says nothing about the gate", () => {
  const markup = timeline([
    event(1, "stage_result", { stage: "laya", role: "laya", outcome: "allow" }),
    event(2, "agent_assigned", { role: "scribe", provider: "ollama", model: "m" }),
    event(3, "log", { level: "info", message: "conductor called read_file({})" }),
    event(4, "log", {
      level: "info",
      message: "Hello! What would you like to work on?",
      turn: true,
    }),
    event(5, "goal_status", { status: "COMPLETED" }),
  ]);
  const words = text(markup);
  assert.match(words, /Hello! What would you like to work on\?/);
  assert.doesNotMatch(words, /Laya/i, "the gate is not a thing the conversation reports");
  assert.doesNotMatch(
    words,
    /scribe|conductor called/,
    "the answer is not narrated by the machinery under it",
  );
  assert.doesNotMatch(
    words,
    /COMPLETED/,
    "a status badge belongs to a run; a conversation ends by not being busy",
  );
});

test("a conversation renders the fallback that answered it", () => {
  const markup = timeline([
    event(1, "provider_fallback", {
      role: "scribe",
      from: { provider: "openai", model: "gpt-4o" },
      to: { provider: "ollama", model: "qwen2.5-coder:7b" },
      code: "provider_unreachable",
      detail: "connection refused",
    }),
    event(2, "log", { level: "info", message: "Hello! What would you like to work on?", turn: true }),
    event(3, "goal_status", { status: "COMPLETED" }),
  ]);
  assert.match(
    text(markup),
    /openai\/gpt-4o → ollama\/qwen2\.5-coder:7b \(provider_unreachable\)/,
    "an answer from a model the user did not pick must not pass as one from the one they did",
  );
});

test("a blocked turn still shows the verdict, because a refusal needs a reason", () => {
  const markup = timeline(
    [
      event(1, "laya_decision", {
        engine: "sdk",
        blocked: true,
        block_reason: "prompt-injection probability 0.99 >= 0.85",
        answers: { prompt_injection: { noul: 0.99 } },
      }),
      event(2, "error", { code: "laya_blocked", message: "blocked by Laya", role: "laya" }),
      event(3, "goal_status", { status: "FAILED" }),
    ],
    { status: "FAILED" },
  );
  const words = text(markup);
  assert.match(words, /Laya gate blocked/);
  assert.match(words, /blocked by Laya/);
});

test("a turn that planned keeps the run's card", () => {
  const markup = timeline(
    [
      event(1, "log", { level: "info", message: "PLANNING_DONE", turn: false }),
      event(2, "agent_assigned", { role: "planner", provider: "ollama", model: "m" }),
      event(3, "goal_status", { status: "PENDING" }),
    ],
    { status: "PENDING", steps: [{ id: "s1", title: "S1" } as PlanStep] },
  );
  const words = text(markup);
  assert.match(words, /PENDING/, "a plan awaiting approval shows the status it awaits it in");
  assert.match(words, /planner/, "and the roles that produced it");
});

test("a turn's reply and its live snapshot are both drawn as Markdown", () => {
  const finished = timeline([
    event(1, "log", { level: "info", message: "## Plan\n\nRun **make test** first.", turn: true }),
  ]);
  assert.match(finished, /<h4[^>]*>Plan<\/h4>/, "the reply's heading is raw text");
  assert.match(finished, /<strong[^>]*>make test<\/strong>/);
  assert.ok(!text(finished).includes("**make test**") && !text(finished).includes("## Plan"));

  // The streamed snapshot is the same answer in progress, and goes through the same component, so a
  // half-written fence already looks like code instead of snapping into shape at the end.
  const streaming = timeline(
    [event(1, "model_delta", { role: "conductor", text: "Try:\n\n```sh\nmake te" })],
    { status: "RUNNING" },
  );
  assert.match(streaming, /<pre[^>]*><code>make te<\/code><\/pre>/);
  assert.ok(!text(streaming).includes("```"), "an open fence showed its backticks while it streamed");
});

test("a compacted thread shows a boundary marker, and says the transcript is untouched", () => {
  const markup = timeline([
    event(1, "session_compacted", {
      summary: "We chose SQLite and finished the parser.",
      turns: 8,
      automatic: true,
      covers_through: 1,
    }),
  ]);
  const words = text(markup);
  assert.match(markup, /data-compaction-marker="true"/);
  assert.match(words, /Conversation compacted/);
  assert.match(words, /8 earlier turns replaced by a rolling summary automatically/);
  assert.match(words, /The transcript itself is unchanged/);
  assert.doesNotMatch(words, /We chose SQLite/, "the marker is not a second copy of the summary");

  const manual = text(
    timeline([
      event(1, "session_compacted", {
        summary: "summary",
        turns: 1,
        automatic: false,
        covers_through: 1,
      }),
    ]),
  );
  assert.match(manual, /1 earlier turn replaced by a rolling summary when you pressed Compact/);
});

test("a plan step's description keeps its marks, and the person's own message wraps", () => {
  const markup = timeline([event(1, "goal_status", { status: "PENDING" })], {
    status: "PENDING",
    steps: [
      { id: "s1", title: "S1", description: "Fix `parse()` in **utils**", status: "PENDING" } as unknown as PlanStep,
    ],
  });
  assert.match(markup, /<code[^>]*>parse\(\)<\/code>/, "a step description's `code` is raw text");
  assert.match(markup, /<strong[^>]*>utils<\/strong>/);
  assert.ok(!markup.includes("`parse()`"), "the backticks of a step description are on screen");
  // The person's own words: line breaks kept, and a long word wraps instead of widening the column.
  assert.match(markup, /<div class="[^"]*\bwhitespace-pre-wrap\b[^"]*\bbreak-words\b[^"]*">hi<\/div>/);
});

test("deleting a turn removes the person's message with its reply", async () => {
  // Only the reply carries the goal; the person's bubble before it has no goal id at all. Deleting by goal id
  // alone left the question on screen after the engine had forgotten the turn.
  const { withoutTurn } = await import("../src/turnTranscript.ts");
  const goal = (id: string) => ({ id, mode: "chat", steps: [] }) as never;
  const messages = [
    { id: "u1", role: "user", content: "keep", timestamp: 1 },
    { id: "a1", role: "assistant", content: "", timestamp: 2, goal: goal("g1") },
    { id: "u2", role: "user", content: "delete me", timestamp: 3 },
    { id: "a2", role: "assistant", content: "", timestamp: 4, goal: goal("g2") },
    { id: "u3", role: "user", content: "keep too", timestamp: 5 },
    { id: "a3", role: "assistant", content: "", timestamp: 6, goal: goal("g3") },
  ] as never[];
  assert.deepEqual(withoutTurn(messages, "g2").map((m: { id: string }) => m.id), ["u1", "a1", "u3", "a3"]);
  assert.deepEqual(withoutTurn(messages, "g1").map((m: { id: string }) => m.id), ["u2", "a2", "u3", "a3"]);
  assert.equal(withoutTurn(messages, "missing"), messages, "an unknown turn changes nothing");
});

test("a finished chat message offers Delete, and one still being answered does not", () => {
  const reply = [event(1, "log", { level: "info", message: "Hello!", turn: true })];
  assert.match(timeline(reply, { status: "COMPLETED" }), /aria-label="Delete message"/);
  assert.match(timeline(reply, { status: "FAILED" }), /aria-label="Delete message"/);
  // A turn with a live driver is stopped with Cancel; deleting it would leave a coroutine writing events for rows
  // that no longer exist, which the engine refuses anyway.
  assert.doesNotMatch(timeline(reply, { status: "PLANNING" }), /aria-label="Delete message"/);
});

test("an active turn surfaces live tool activity and clears it once the final reply arrives", () => {
  const toolEvents = [
    event(1, "model_delta", { role: "conductor", text: "Starting audit." }),
    event(2, "log", { level: "info", message: 'conductor called use_skill({"name": "security-review"})' }),
    event(3, "log", { level: "info", message: 'conductor called read_file({"path": "arena/code_graph.py"})' }),
  ];
  const activity = turnLiveActivity(toolEvents);
  assert.deepEqual(activity, {
    latest: "Reading arena/code_graph.py",
    steps: 2,
    recent: ["Loading security-review skill", "Reading arena/code_graph.py"],
  });

  const activeMarkup = timeline(toolEvents, { status: "PLANNING" });
  assert.match(activeMarkup, /data-live-activity="true"/);
  assert.match(text(activeMarkup), /Starting audit\./);
  assert.match(text(activeMarkup), /Reading arena\/code_graph\.py · 2 steps/);
  assert.match(text(activeMarkup), /Loading security-review skill/);

  // Once the turn finishes with a reply, the live activity strip disappears completely.
  const finishedMarkup = timeline(
    [...toolEvents, event(4, "log", { level: "info", message: "Audit complete.", turn: true })],
    { status: "COMPLETED" },
  );
  assert.doesNotMatch(finishedMarkup, /data-live-activity="true"/);
  assert.doesNotMatch(text(finishedMarkup), /Reading arena\/code_graph\.py/);
  assert.match(text(finishedMarkup), /Audit complete\./);
  // Copy button sits beside Read aloud on finished answers, and not before a reply exists.
  assert.match(finishedMarkup, /aria-label="Copy reply"/);
  assert.doesNotMatch(activeMarkup, /aria-label="Copy reply"/);
});
