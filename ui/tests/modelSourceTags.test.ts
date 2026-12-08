import test from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { registerTsx } from "./tsxLoader.ts";
registerTsx();

const React = (await import("react")).default;
const { modelSourceTag, modelSourceMeta } = await import("../src/providerLabels.ts");
const { orderModelMenu } = await import("../src/modelSignals.ts");
const { searchModels } = await import("../src/providerSetup.ts");
const { ModelTagPill, ModelTagFilterBar } = await import("../src/components/ModelSourceTag.tsx");
import type { ModelOption } from "../src/types.ts";

function model(
  provider: string,
  id: string,
  protocol: ModelOption["protocol"],
  extra: Partial<ModelOption> = {},
): ModelOption {
  return { id, name: id, provider, protocol, description: "", ...extra };
}

test("modelSourceTag classifies local, cli, web, and api providers accurately", () => {
  assert.equal(modelSourceTag({ provider: "ollama", protocol: "ollama" }), "local");
  assert.equal(modelSourceTag({ provider: "local", protocol: "openai_compat" }), "local");
  assert.equal(modelSourceTag({ provider: "antigravity", protocol: "antigravity" }), "cli");
  assert.equal(modelSourceTag({ provider: "opencode_cli", protocol: "opencode_cli" }), "cli");
  assert.equal(modelSourceTag({ provider: "claude_cli", protocol: "claude_cli" }), "cli");
  assert.equal(modelSourceTag({ provider: "chatgpt_web", protocol: "web_session" }), "web");
  assert.equal(modelSourceTag({ provider: "arena_web", protocol: "web_session" }), "web");
  assert.equal(modelSourceTag({ provider: "kimi_web" }), "web");
  assert.equal(modelSourceTag({ provider: "openai", protocol: "openai_compat" }), "api");
  assert.equal(modelSourceTag({ provider: "kimi", protocol: "openai_compat" }), "api");
  assert.equal(modelSourceTag({ provider: "google", protocol: "google" }), "api");
  assert.equal(modelSourceMeta("local").label, "Local");
  assert.equal(modelSourceMeta("cli").label, "CLI");
  assert.equal(modelSourceMeta("web").label, "Web");
  assert.equal(modelSourceMeta("api").label, "API");
});

test("orderModelMenu filters by tag chip and multi-term tag + name queries", () => {
  const catalog = [
    model("ollama", "qwen3-coder:30b", "ollama"),
    model("antigravity", "gemini-4-hydrogen-medium", "antigravity"),
    model("arena_web", "claude-sonnet-5-5-high", "web_session"),
    model("openai", "gpt-5", "openai_compat"),
  ];

  const webOnly = orderModelMenu(catalog, { tag: "web" }).flatMap((s) => s.models);
  assert.deepEqual(webOnly.map((m) => m.id), ["claude-sonnet-5-5-high"]);

  const cliOnly = orderModelMenu(catalog, { tag: "cli" }).flatMap((s) => s.models);
  assert.deepEqual(cliOnly.map((m) => m.id), ["gemini-4-hydrogen-medium"]);

  const typedWeb = orderModelMenu(catalog, { filter: "web claude" }).flatMap((s) => s.models);
  assert.deepEqual(typedWeb.map((m) => m.id), ["claude-sonnet-5-5-high"]);

  const typedLocal = orderModelMenu(catalog, { filter: "local qwen" }).flatMap((s) => s.models);
  assert.deepEqual(typedLocal.map((m) => m.id), ["qwen3-coder:30b"]);

  const typedProviderLabel = orderModelMenu(catalog, { filter: "arena.ai" }).flatMap((s) => s.models);
  assert.deepEqual(typedProviderLabel.map((m) => m.id), ["claude-sonnet-5-5-high"]);
});

test("searchModels matches source tags and provider labels in ModelPicker", () => {
  const catalog = [
    model("ollama", "llama3.1:8b", "ollama"),
    model("chatgpt_web", "gpt-5", "web_session"),
    model("openai", "gpt-5", "openai_compat"),
  ];
  assert.deepEqual(
    searchModels(catalog, "web gpt").map((m) => m.provider),
    ["chatgpt_web"],
  );
  assert.deepEqual(
    searchModels(catalog, "api gpt").map((m) => m.provider),
    ["openai"],
  );
  assert.deepEqual(
    searchModels(catalog, "local llama").map((m) => m.provider),
    ["ollama"],
  );
});

test("ModelTagPill renders distinct theme-token badges and ModelTagFilterBar hides single-tag lists", () => {
  const localHtml = renderToStaticMarkup(React.createElement(ModelTagPill, { tag: "local" }));
  assert.match(localHtml, /Local/);
  assert.match(localHtml, /bg-codify-success\/40/);

  const webHtml = renderToStaticMarkup(React.createElement(ModelTagPill, { tag: "web" }));
  assert.match(webHtml, /Web/);
  assert.match(webHtml, /bg-codify-warning\/40/);

  const singleBar = renderToStaticMarkup(
    React.createElement(ModelTagFilterBar, {
      counts: { api: 5 },
      total: 5,
      active: "all",
      onChange: () => {},
    }),
  );
  assert.equal(singleBar, "");

  const multiBar = renderToStaticMarkup(
    React.createElement(ModelTagFilterBar, {
      counts: { local: 2, cli: 4, web: 6, api: 8 },
      total: 20,
      active: "all",
      onChange: () => {},
    }),
  );
  assert.match(multiBar, /All/);
  assert.match(multiBar, /Local/);
  assert.match(multiBar, /CLI/);
  assert.match(multiBar, /Web/);
  assert.match(multiBar, /API/);
});
