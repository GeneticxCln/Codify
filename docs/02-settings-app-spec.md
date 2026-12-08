# Codify — Settings App Spec (Sub-Agent Configuration)

## 1. Principle

Agent configuration is edited only at **Settings → Agents**. Enforced at three layers:

1. **API** — only the settings routes in `engine/app.py` write agent configuration (`PUT /settings/agents/{role}`, `POST /settings/agents/repair`, `PUT /settings/engine`; `00` §6.2). Goal payloads `extra=forbid`.
2. **Tauri** — only `SettingsPanel.tsx` / `AgentConfigCard.tsx` call `codify_update_agent_config`.
3. **Display** — `StepStatus` / `GoalDetail` render `agent_assigned` as text. Click MAY deep-link to Settings → Agents → `{role}`.

## 2. Layout files

```
ui/src/
  components/
    SettingsModal.tsx         # the tabs: providers, agent roles, agent skills, sessions, MCP, audio, appearance, about
    SettingsPanel.tsx
    AgentConfigCard.tsx
    ProviderRow.tsx           # one provider: key field, model picker, apply button
    ModelPicker.tsx           # searchable + scrollable model dropdown
    ProviderSelect.tsx        # builtins + free-text slug
    ProtocolSelect.tsx        # anthropic | openai_compat | ollama (custom slugs)
    ModelSelect.tsx            # free-text model id, role-scoped
    ApiKeyField.tsx            # hidden when protocol===ollama and no key needed
    BaseUrlField.tsx           # shown for ollama OR any custom slug
    TestConnectionButton.tsx
    PromptOverrideEditor.tsx
    ConductorSettingsCard.tsx  # the conductor's own model + budgets, not a role
    SandboxCard.tsx            # Workspace command jail: mode, network, unjailed-run acknowledgement, host bwrap availability
    LayaRequiredToggle.tsx     # Fail closed when the pre-flight gate cannot answer
    AgentSkillsPane.tsx        # Agent skills: one on/off switch per skill in this workspace's menu
    SessionSettingsPane.tsx    # Sessions: auto-compaction, recent-turn budget, backup and restore
    StateBackupCard.tsx        # Sessions: online codify.db snapshots and next-start restore
    McpPane.tsx                # MCP: remote HTTPS servers admitted and probed; no call path
    AudioPane.tsx              # microphone, dictation, read-aloud — engine settings only
    UiScalePanel.tsx           # Appearance → UI scale: how big the whole window is
    AboutPane.tsx              # About: version, engine, data folder, shortcuts — read-only
  providerSetup.ts            # search, apply plan, and the wording beside them
  conductorSettings.ts        # what a conductor pair means, and when to refuse it
  modelMenu.ts                # menu placement, shared by both pickers
  modelFreshness.ts           # which models are new since the last visit
  speech.ts                   # what an answer sounds like, where dictation lands, the one player
  uiScale.ts                  # the window's size: one percentage on <html>, stored and followed
  hooks/
    useAgentConfigs.ts        # ONLY hook that reads/writes agent config
```

`AgentConfigCard` MUST call `useAgentConfigs()` (plural) and select `configs.find(c => c.role === role)`. There is no `useAgentConfig` hook.

### 2.1 The provider tab: key and model, in one row

`ProviderRow` is the first place a model is chosen *next to* a credential rather
than on a role card, and the two sit side by side on purpose: the key field and
the model picker used to be on different tabs, so a person was asked to trust a
provider before they could see what it served, and then asked to choose a model
after they had left that provider's row. Side by side is the order the two
decisions are actually made in.

* **The key is written immediately.** `POST /settings/keys` is its own route, there
  is no "apply" for a credential, and a save re-runs discovery so the picker beside
  it fills without a second visit.
* **The model is staged, never applied by picking.** Only
  `PUT /settings/agents/{role}` may mutate agent config (§1), so a provider row
  has no provider-wide default to set. It stages a choice and offers a button that
  calls that one route, once per role, for **the roles already on this provider**.
* **The button names its blast radius.** It says how many roles it will write
  (`Apply to 3 roles`), the summary names the first role and its move
  (`planner old-model → new-model, and 2 more`), and it is disabled with a
  tooltip naming the reason. A bulk edit whose reach is hidden is the kind that
  repoints eight roles on a stray click.
* **With nothing staged it says "Choose a model."** It MUST NOT report
  `3 roles already on it` — there is no plan, and that label claims a state
  nobody is in. (`applyLabel` in `providerSetup.ts` is where all four states
  live, because two of them need a keystroke and are unreachable from markup.)
* **Widening the apply to every role is a different button, in the roles tab.**
  The roles tab's bulk assign already does that across providers.
* **No key for a local provider.** `needs_key` false renders the base URL and
  "no key to paste", not an empty password field. A key typed into a
  `type="text"` field is a key on screen, so a keyed provider's field MUST be
  `type="password"`.
* **`ModelPicker` and `ModelSelect` share one menu geometry** (`modelMenu.ts`) and
  one search (`searchModels`). Two pickers computing a menu's shape is how they
  end up disagreeing about it.
* **A provider's new releases are counted in the row's header** (`3 new`) and
  floated to the top of its picker, badged `new` — the baseline is the last visit,
  per provider, in `modelFreshness.ts`. The marker's rules are docs/06 §6; the
  row owns the count because a badge that only exists after opening a dropdown is
  a badge nobody opens a dropdown for.
* **The tab keeps its own list current, and admits it.** The engine pushes every
  sweep (docs/06 §6), so while that channel is up this tab owns no timer at all —
  one sweep serves every open screen. When the socket is down the tab falls back
  to re-discovering every 60 s and on window focus, because a stale list is worse
  than one extra discovery. Either way the footer says when the providers last
  answered (`checked 40s ago`) or that a check is running, because a list that
  updates itself while you read it and says nothing is indistinguishable from a
  model disappearing.

## 3. Screen

Eight cards, fixed order as in `ROLES`: laya, librarian, design, planner, fixer, verifier, critic,
scribe. No
add/remove. Each card shows what the slot is for and when it runs, read from `GET /settings/roles` —
the ability text lives in the engine (`models.ROLE_JOB` / `ROLE_TIMING`), so the screen cannot describe
a grant the engine no longer makes.

Each card: Provider (builtin or custom slug), Protocol (when custom), Model, API Key (if needs_key), Base URL (ollama/custom), Temperature, Max tokens, prompt override, Save, Test Connection.

The **Providers** tab sits beside this one and is a row per provider from
`GET /settings/providers` — see §2.1. It MUST render the providers it is handed
rather than keeping a list of its own: a copy went stale once, and when it did,
`openrouter` and `groq` were treated as custom endpoints, so the screen asked for
a protocol and a base URL the engine already knew.

### 3.0 The engine runtime card

One card, above the gate card, reading `GET /settings/runtime`: which interpreter the engine is
actually running under, and whether *that interpreter* can import the gate's SDK. It exists
because a capability installed into the wrong environment is otherwise invisible — the SDK in
`.venv` makes `make test` fast while a shell-spawned engine silently pays the fallback model's
latency, with no error anywhere.

It is a separate card from the gate status rather than part of it, because the two answer
different questions: *which engine is gating goals* versus *what this engine is*. A gate can be
off because it was told to be or because the package is not there, and the fixes are deleting a
line of config and running `pip install`.

The wording lives in `ui/src/engineRuntime.ts`, not the component: the suite runs with no DOM, and
`api.ts` reads `localStorage` at import. The one decision worth a test is which interpreter
paths get shown — inside a venv `sys.executable` is `…/.venv/bin/python` while the shell's choice
is `…/.venv/bin/python3`, so the card compares *prefixes* and shows the "checkout's interpreter"
line only when it is genuinely a different environment. A card that reports a difference which
is not there trains people to skim past the one that is.

The same report carries `sandbox`: whether this host has `bwrap`, and the path. It is a fact
about the host, not the selected mode; the sandbox card below combines the two.

### 3.0a The sandbox card

`SandboxCard.tsx` (Settings → Agents, titled *Workspace command jail*, above the deep-review card) shows `sandbox_isolation` (`auto` / `required` / `off`), the network permission
(`sandbox_network`), and the host's bwrap availability from `GET /settings/runtime` together,
because the mode alone is not the guarantee. **`auto` on a host without bubblewrap is the one
combination that must be said out loud:** the card says the project's own code is refused until a
person ticks *Allow the project's own code to run on this machine without a jail*
(`sandbox_unjailed_ok`, shown only for `auto` on a host that cannot jail), and `required` says every
command will be refused instead. The same sentence appears in the goal's event stream when a
command actually runs, but a person should not have to start a run to discover which mode they are
in. All of its settings write only through `PUT /settings/engine`; an engine that predates the keys
shows no card, never one whose save would be refused.

The copy keeps the limit: the jail bounds what a command can reach outside the workspace, but the
command still runs the repository's own code. It is not a permission to trust a repository.

The engine-wide network permission is separate from a goal's per-run `allow_network`: the setting
says commands may use the network at all, the goal says this run may. The per-goal flag is a field of `POST /goals` and nothing else: the app has no control that sends it, so the person's own switch is the engine-wide one.

### 3.0a Deep review

`DeepReviewCard.tsx` (Settings → Agents, below the sandbox card) writes the `review_deep` engine setting through
`PUT /settings/engine`; it is absent on an engine that does not report the key. Off by default: on, two
fresh-context readers look at each step before the critic decides, at about two extra model calls per reviewed step
(`docs/01`, deep review). Only a person can turn it on; `POST /goals` refuses a body that carries it. The result is
drawn by `ReviewReport.tsx` in the goal's timeline and as a "Deep review" section of the audit report.

### 3.0a The inbox switches

Three engine settings behind the suggestions inbox (`docs/09` §10.22), written through `PUT /settings/engine`. `SuggestionsCard.tsx`
in Settings → Agent Roles writes all three: the two switches and, through the shared `NumberSetting.tsx` field, the number of hours. **`suggestions`** (default on) lets the engine look for a command that keeps
failing, a goal paused for hours and a stale health review; it reads rows it already holds, makes no model call and
starts nothing. **`suggest_paused_hours`** (default 6, 1 to 168) is how long a paused goal waits before it is raised.
**`suggest_ci`** (default **off**) lets it also ask GitHub whether the workspace's current commit is red. It is the only
detector that contacts another machine without a button being pressed, so the card says exactly what it sends: the
workspace's own `origin` and HEAD commit to `api.github.com`, no credential, at most every thirty minutes, for a workspace
that did something that day. `POST /goals` and `POST /conversations/{id}/turns` refuse a body that carries any of them.

### 3.0c Notes and the profile file

Two person-only features with an API and a command line (`codify-cli notes` and `codify-cli profile`, `docs/09` §10.23).
**Standing notes** have a screen: `NotesCard.tsx` in Settings → Agent Roles holds the switch and the list. **`cross_workspace_notes`**
(default off) is the switch that lets the notes (`docs/10` §8) reach a run; it is not written by a profile, and the card is its
only door in the app (`PUT /settings/engine` is the same door by hand). The card lists the notes (one a profile brought is marked),
adds one (refused when empty, a duplicate, over 500 characters, or a 51st: the engine's sentence is shown and the text stays in the
box), and deletes one. **The profile** (`docs/09` §10.24) is still API and CLI only: `GET /profile/export` and `POST /profile/import`.
An import applies a role's tuning and its model name only while the provider stays the same; it never changes a provider, the
conductor's routing or a system prompt, and the report lists each one it left. A screen for the profile would be a thin card over
these routes, in the style of §3.0a; it is not built.

### 3.0d Goal timelines and saved keys

`EventRetentionCard.tsx` (Settings → Agent Roles, *Goal timelines*) writes **`event_retention_days`** (default 365, 0 to 3650, `0`
keeps everything): how long the timeline of an *ended* goal, which is the store's copy of its prompts, diffs and command output, is
kept before Codify deletes it at the next start (`docs/04` §8.3). The card says what is deleted and what never is. The provider row
(Settings → Provider Keys) has **Remove saved key**, which asks first and then calls `DELETE /settings/keys/{provider}`; when the
engine had nothing saved the row says the key comes from an environment variable, which Codify does not change.

### 3.0b The fail-closed gate switch

`LayaRequiredToggle.tsx` sits in the gate card and writes `laya_required`. Off by default, because
a fresh install with no gate model is a deliberate skip and must keep working; on, an `unavailable`
gate refuses the turn or goal (`docs/05` §3). A gate nobody configured remains a skip, so the
setting cannot lock a fresh install out. The card says that distinction rather than presenting a
single "require the gate" switch that would be false for an unconfigured install.

### 3.1 The Conductor card

One card, above the eight, for the model that decides which sub-agent runs. It
is **not** a role card: the conductor is a loop rather than a ninth `AgentRole`
(docs/01 §5), so its provider and model are `engine_settings` keys written
through `PUT /settings/engine` and nothing else. It sits among the role cards
because that is where a user looks when a turn reaches for the wrong sub-agent.

It carries two model fields, a second pair for the fallback, the two budgets
(`conductor_max_turns`, `conductor_max_moves`) and
`conductor_drives_execution` as a checkbox. Every key is optional on the way in:
an engine that predates the setting answers without it, and a hidden card beats a
card whose save 400s.

The fallback pair follows the same rules as the primary — a half pair is refused,
clearing is a separate button — and the card MUST state which of the two sources
is in force. A conductor still borrowing the scribe's row takes the *scribe's*
fallback and never reads the pair below it; one with a model of its own takes
the pair below and never reads the scribe's. The two are not merged, because a
chain with two fallbacks is a shape nothing else in the product has. Saying so
is the whole reason the fields can be filled in without a user watching them do
nothing.

It MUST NOT offer to save a provider without a model. The engine stores that
half-pair — clearing has to be one call — and then ignores it, so a Save that
accepted it would be a setting the user can change and watch nothing happen.
Clearing is a separate, explicit button, offered only for a *complete* stored
pair the draft has begun to empty. When nothing is configured it states which
model the conductor is borrowing, and when the scribe has no model either it
says there is no conductor on this install rather than naming a model that does
not exist.

### 3.2 The Agent skills tab

One switch per skill the selected workspace's menu would contain: the built-ins, plus any
`.codify/skills/*.md` or `<name>/SKILL.md` in that workspace, each labelled `Built-in` or
`Workspace`. The list comes from `GET /settings/skills?workspace_id=…`, which loads it through the
same `load_skills` the conductor uses — a second list here would be a menu that can disagree with
the turn. `problems` (a malformed or refused workspace skill) is shown above the rows, because a
file the person can see in their repository and not in this list is otherwise a mystery.

**The switch belongs to the workspace.** `PUT /settings/skills/{name}?workspace_id=…` stores the
exact name in `workspace_disabled_skills` for that workspace, not in an engine-wide key: the same
built-in or workspace skill may be on in one repository and off in another. It is a **filter over
the menu**, not a grant: a disabled skill is not offered to the conductor here, `use_skill` cannot
reach it, and the file remains on disk. Nothing is imported, executed or deleted. Only disabled
names have rows, so enabling removes one and a fresh workspace starts with every skill on. An
unknown name, unknown workspace or missing `workspace_id` is refused rather than stored.

**Search and filtering appear once there are many skills.** From six rows, the pane shows a
search field (`name`, `description` and declared `moves`) plus one-of `All` / `Enabled` /
`Disabled` / `Built-in` / `Workspace` filters, with a live `n of m skills` count. The rows and
their switches are otherwise unchanged; the controls are local to the pane and send no request.

**Preview reads the body on demand.** `GET /settings/skills/{name}?workspace_id=…` returns the
loaded skill's full instructions, declared moves and header notes. The list never carries a body,
for the same reason the conductor's menu does not: a body costs context until somebody asks for
it. The preview is read-only and the conductor's own path is still `use_skill`, so opening it
neither enables the skill nor adds it to a prompt.

**The creator writes one new workspace file.** `New skill` opens a small inline form with two
modes. `Write` takes a name, a one-line description, optional moves and instructions, and posts
them to `POST /settings/skills?workspace_id=…`; the engine renders the same `---` header the
loader reads and creates `.codify/skills/<name>.md`. `Upload` takes one `.md` file, reads it as
UTF-8 in the window and posts the text to `POST /settings/skills/import?workspace_id=…`; the
header name wins over the filename, and the body is written unchanged. An uploaded filename is
never a path, a folder or an archive. Both routes return the created path, and the pane then
re-reads the list.

This is a person-only write door, not an agent capability (`docs/00` §6.9). It creates a file and
never replaces, deletes or edits one: a name that already exists is a 409 `skill_exists`, and the
file is left alone. It writes only under this workspace's `.codify/skills/`, and it refuses a
`.codify` or `skills` directory that resolves elsewhere. A new skill is on for this workspace
when it is created, because a person who just made it means the conductor to be offered it; a
stale disabled row for the same name is cleared. The response also says when it shadows a
built-in, which is the existing workspace-over-built-in rule, not a new grant.

**Refresh in the corner re-reads the menu.** The button beside `New skill` calls the same list
route again, with a spinner while it is in flight. It keeps the current search and filter and
closes a preview only when that skill is no longer there; on failure it keeps the old list and
shows the error instead of blanking the pane. The conductor already re-reads skills at the start
of each turn, so this button is for the screen and does not restart anything.

Enabled is the default for every skill in every workspace, including built-ins. Turning all of
them off is allowed: the conductor is then shown no skill menu and answers from its own moves.
When no workspace is selected, the pane asks for one instead of offering switches with no scope.

### 3.2a The Sessions tab

Settings → Sessions (`SessionSettingsPane.tsx`) holds the two engine-wide defaults for thread
compaction (`engine/compaction.py`, docs/09 §10.21) and the **Backup and restore** card:

* **Compact automatically** (`session_compact_auto`, on by default). A turn summarises the older
  part of its thread before answering once four turns have accumulated past the kept ones. Off
  still allows `Compact now` in the Session drawer; it only stops the automatic spend.
* **Recent turns kept verbatim** (`session_compact_keep_turns`, default 6, clamped 2–40). These
  stay beside the summary in the prompt, because a follow-up refers to the latest exchange and a
  summary of what was just said is strictly worse than what was said.

Both are `engine_settings` keys written through `PUT /settings/engine` and nothing else. They are
not a role and not per thread: a thread's own summary and its manual Compact/Undo buttons live in
the Session drawer beside the transcript, where the person can see what they act on.

The tab also holds **Backup and restore** (`StateBackupCard.tsx`, `engine/backup.py`, docs/04 §8.3).
*Back up* writes a consistent online snapshot of `codify.db` into `<state_dir>/backups/` with SQLite's
own backup API; a saved snapshot can be downloaded or staged for restore, and an uploaded `.db` can be
staged instead. A restore is validated (SQLite header, integrity, required Codify tables, schema
version, and no trigger or view: a restore brings back data, never behaviour) and swapped in at the start of the next engine launch, never under live connections;
*Cancel restore* removes the staged file. API keys are not in the database and are neither copied nor
replaced. Snapshots are kept until a person removes them, and *Delete all history* does not delete them.
The *Delete all history* card says so in words before anything is deleted and again in its result: how many saved
backups still hold the history and the folder they are in (`backupsNote`, read from `GET /state/backup` when the card
opens and when it is armed). It used to promise every thread and message "permanently" removed while those copies
stayed on disk.

### 3.2b The MCP tab

Settings → MCP (`McpPane.tsx`) admits **remote HTTPS servers only**. A person adds a name, an HTTPS URL, and
optionally a bearer token or one custom header. The secret is write-only: the engine stores it in its secret
store (the OS keychain, or the 0600 local file when none) and every response carries `has_secret`, never the value. `POST /settings/mcp` stores the server and runs
`initialize` then `tools/list`; a failed probe leaves the row with the engine's reason, and **Probe now** tries
again. Removing a server removes its tools and its secret-store entry.

Each discovered tool starts **Not admitted**. Choosing **Read** or **Act** and switching **Enabled** on admits
it; the conductor then has `list_mcp_tools` and `call_mcp`, and the engine re-reads the stored rows before
every call. A Read tool is callable on any turn; an Act tool only while the goal's stored status is `RUNNING`,
where it is announced in the transcript before it is sent and is never retried. Switching the server itself off
removes all of its tools from the menu, and switching a tool off keeps its authority but makes it uncallable.
Each tool's input schema is shown on disclosure, and a tool's result is labelled as the server's data, never as
instructions.

Validation happens before a request: HTTPS, a public address, port 443 or 8443, no userinfo, query or fragment,
no redirect followed, no environment proxy, a timeout and a byte cap. `localhost`, private, link-local and
metadata addresses are refused, and the connection is made to an address that was checked rather than to a name
that may answer differently the second time (`docs/20` §3).

### 3.3 The Audio tab

Settings → Audio (`AudioPane.tsx`) is where voice is set up. It has three sections:

* **Microphone:** the input, read from `GET /audio/inputs`.
* **Dictation:** provider, model and an optional language.
* **Read aloud:** provider, model, a voice name, and the "read each answer aloud as it arrives"
  switch, which is off by default. Which answers that switch reads is docs/09 §9.1.

Like the Conductor card, it is **not** agent config. Every field is an `engine_settings` key
(`stt_*`, `tts_*`, `audio_input`, `tts_auto_read`), written through `PUT /settings/engine` and
nothing else. The engine is what records and what calls the speech providers (docs/04 §3.0.2), so
the pane holds no audio state of its own.

* **The status lines are the engine's.** Under each section, `GET /audio/status` says whether that
  feature can run and, if it cannot, why, in the engine's words. The pane reads it again after every
  save. A pane that worked out "ready" for itself could say so about a provider the engine refuses
  (a non-OpenAI protocol, a key that may not go to that address).
* **Trials use what is saved.** "Try dictation" and "Play sample" go through the same routes the
  composer and the answers use, so they are disabled while the draft differs from what is saved.
  Testing an unsaved draft would test something other than what Save would keep.
* **PipeWire missing is a reason, not a list.** Without `pw-dump` the Microphone section shows the
  engine's reason in place of the input select. The engine records with PipeWire's tools, and
  `make doctor` notes their absence without failing (docs/04 §3.0.2).
* **An engine without the keys is told so.** An engine that predates voice answers without them.
  The pane then says the engine needs updating and offers nothing to save, because a save it
  offered would be refused.

## Browser actions card

A separate card for model-driven navigation, clicks and typing in the user's embedded browser. Reading the current
page (`read_page`) and fetching a web page (`fetch_page`) are different powers, so neither permission implies this
one. The switch is the `browser_actions` engine setting, written only through `PUT /settings/engine`.

* **Off on a fresh install.** The conductor menu omits `navigate_page`, `click_page` and `type_page` until a person
  explicitly enables the switch. `read_page` remains available. The conductor also checks the setting again at
  dispatch, so an action already in a model reply cannot run after permission is withdrawn.
* **The warning is the consent.** Navigation can send data in a URL, a page can observe text as it is typed, and a
  click can submit it or act in a logged-in account. This switch is independent from Settings → Web pages.
* **An engine without the setting shows no card.** The control does not invent or assume a permission on older engines.

## Web pages card

A card of its own, under the Conductor's: whether the assistant may fetch web pages (`web_fetch`, `web_fetch_hosts`,
`docs/12`). It is not part of the Conductor card because it is a different decision, what may leave the machine and
not which model thinks, and it should be findable by someone who has never opened the conductor's budgets. Like
the Conductor and Audio it is `engine_settings` keys written through `PUT /settings/engine` and nothing else.

* **Three choices, off first:** Off (the default), Only the sites I list, Any public site. The site field appears only for
  the list. **The sentence under the picker is the consent** (`webAccessStatus`): both on-states say that each
  address is sent to the site and can carry anything the assistant has read in the person's files, and that every
  fetch is shown in the transcript before it is made; "any public site" says so more plainly, and an empty list
  says it allows nothing and that the tool is not offered.
* **The engine owns what a site name is.** The card sends what is typed and shows the engine's refusal sentence
  (`refusalSentence`, reading the `{code, message}` body); it keeps no copy of the rule and keeps the person's draft
  so the entry can be fixed. After a save it shows what the engine kept, which is the list in the engine's spelling.
* **An engine without the keys shows no card**, because a save it offered would be refused.
* **No model or voice lists of its own.** The model fields browse the same discovered models as a
  role card, with free text allowed. The voice is free text, because the provider owns its voice
  names.
* **A custom provider gets a Server address field; a built-in one does not.** This is how a local
  speech server (speaches, LocalAI, on `127.0.0.1`) is set up without any agent role naming it. The
  engine ignores an address beside a built-in provider, and a field that does nothing is a trap,
  so it is not shown.

### 3.3 UI scale

Settings → Appearance opens with a **UI scale** panel (`UiScalePanel.tsx`): 100, 112.5, 125, 150
or 175%, **125% by default**. It is client-side display state, like the theme: it is stored in
`localStorage` under `codify.uiScale`, never sent to the engine, and not agent config.

* **It is a percentage on `<html>`, and everything written in rem follows.** The type ramp, the radii
  and Tailwind's spacing are rem (`tailwind.config.js`, `DESIGN.md` §3), so text, icons and padding
  grow together. It is not CSS `zoom` and not the webview's own zoom, because the browser pane's
  native webview is placed from `getBoundingClientRect()` in logical pixels (docs/09 §7.3), and
  either of those would make that number disagree with the pixels the shell places it in.
* **It is applied before the first render** (`startUiScale` in `main.tsx`), so the window never paints
  at 100% and then jumps. `startUiScale` also follows another window's change (the `storage` event
  fires only in other windows).
* **Only the steps are accepted.** A stored value that is not exactly one of them is refused and the
  default is used, so a hand-edited `3` or `900` cannot produce a window nobody can read or reach
  this panel in to repair. Steps, not a slider, because layout is only checked at these sizes.
* **Applied at once, remembered, and the same store as the keyboard.** The preview line in the panel
  is the window itself at that size. Ctrl +, Ctrl - and Ctrl 0 (docs/09 §8) write the same store, so
  the panel and the keys cannot disagree.
* **Layout is checked at these sizes, in the real build.** Rendered in Chromium at 1280×800 and at the
  900×600 minimum window, at 100, 125 and 175%, with the Stats and History drawers open and the left
  panel shown and hidden, across the Settings tabs. That found three things a unit test cannot see, all
  fixed: icon buttons drew their icon at 8px instead of 20px (`IconButton`'s `p-0` was outranked by
  `Button`'s `px-*`), the Settings tab bar clipped its last tabs and scrolled the whole modal sideways
  at 175% (it now wraps), and the left panel took nearly half of a 900px window at 175% (it is capped
  at 35% of the row). At 175% in a 600px-tall window the Settings body is short and scrolls: that is
  the extreme corner, and 125% is the default.
* **A drawer and the left panel do not both fit at 125%, so the panel gives way.** Rendering the real
  build with Stats open found the transcript squeezed to about 400px, a step's status pill broken a
  letter to a line while its title kept its width, the "TOKEN USAGE" label broken while the totals kept
  theirs, and the composer's placeholder cut mid-word. The panel now yields to a drawer when the row
  cannot hold both (`docs/09` §8.1); the step header lets its title shrink and its status not, the usage
  header wraps its totals under the label, and the placeholder is short with the long sentence in its
  `title`. `ui/tests/layoutWrapping.test.ts` pins which side may shrink.
* **Notifications are a third drawer, in the same slot.** A **Notifications** button (a bell, with the
  unread count as a badge that is absent at zero) sits between Stats and History in the header. The three
  drawers are one state, so at most one is open and each button is armed only for its own. It is a flex
  sibling of the centre column and not a popover, for the reason the others are (`docs/09` §8.1: a native
  browser view paints above any overlay), and it takes the same width as History, so the left panel's
  yield rule (`ui/src/drawers.ts`) treats it the same. What it collects, and what it refuses to, is
  `docs/09` §10.18. The button's title does not begin with Browser, Terminal, Keys or Settings, which is
  how the panel's own buttons are found.
* **The clipboard is a fourth drawer, in the same slot.** An icon-only **Clipboard** button (its name is its
  `aria-label`) sits immediately after Notifications, so the header reads Stats, Notifications, Clipboard,
  History. The four drawers are one state, the drawer takes History's width and the left panel's yield rule
  treats it the same (`ui/src/drawers.ts`). What it keeps, what it refuses and what its buttons do is
  `docs/09` §11; the rules it is held to are `docs/03` §1.10.
* **A split shows two panes in the centre column.** A chat beside a terminal, an editor or a browser page, or two terminals; made from a tab's right-click
  menu, the palette, or Ctrl+. (also in the About tab's shortcut list). Two browser pages and two conversations cannot be paired, and the
  menu says why. The left panel gives way to a split as it does to a drawer, and a window too narrow for two panes draws the focused one.
  Rules and layout: `docs/09` §12. It is never written to storage: only the divider's position is.
* **An editor is a fourth kind of tab, and has no settings.** Ctrl+K finds a file and opens it; it can sit in a split with a chat, a
  terminal or another editor. Nothing about it is configured here and nothing about it is stored: it is local like a terminal, so
  the tab strip's storage and the engine's `/shell/tabs` never see it (`docs/09` §13.2), and no agent setting can grant the assistant
  more than eyes on it and edits to its open text (`docs/00` §6.9). What it does is `docs/09` §13.
* **A machine is a fifth kind of tab, and has no settings.** A **Machine** button in the left panel (its title begins "Machine", which is how the panel's own
  buttons are found) opens a jailed shell with no network; the palette has a second row that opens one with a network, and the choice cannot be changed afterwards. Like a
  terminal and an editor it is local: the strip's storage and `/shell/tabs` never see it (`docs/09` §14.5), and no agent setting grants the assistant more than eyes on it,
  keystrokes into it and a **Reset** (the pane's header has the same button, which asks first; `docs/09` §14.7a). Nothing here opens, closes or reconfigures one for it.
  The pane's header says in words whether the project at `/work` is the machine's own copy or read-only (and why), as it says whether the jail has a network. What it is, and what it is not, is `docs/09` §14; the claims its jail makes are `docs/03` §1.11.
* **Providers are read by name, not by slug.** The Provider Keys row printed the slug through CSS
  `capitalize` ("Openai", "Nvidia") and the protocol as the raw tag `openai_compat`, and the provider
  select printed every slug in capitals. `ui/src/providerLabels.ts` supplies the words (OpenAI,
  OpenRouter, DeepSeek, NVIDIA, OpenCode CLI, Kilo Gateway, AxForge, Runcrate, Groq, Google, Anthropic, Ollama; any other slug title-cased) and the
  protocol's name ("OpenAI-compatible"; the choice list keeps its endpoint). The slug stays the
  identifier everywhere: it is the name's tooltip and what every request carries. The table is a
  spelling guide for twelve names and is not a catalogue (`docs/06` §1): which providers exist, and every
  model, still come from the engine and from live discovery.
* **What does not follow a root font size is handled where it lives.** The xterm terminal draws its own
  canvas, so `TerminalPane` sets its font size from the scale and re-fits when it changes, and the
  prompt box's 180px height cap is multiplied by the scale. A new text size is `text-xs` and friends,
  **never `text-[Npx]`**, which would stay small while the window grew around it.

### 3.4 The About tab

Settings → About (`AboutPane.tsx`, last tab) says what this app is and what it is running on. It
**writes no configuration** — never a second writer of agent config (§1) — and prints only what the app
can truthfully know. It has exactly one write in it, the update package below, and exactly one request
that is not a model provider's, the update check; both are a person's to start, and both are specified
in `18` §4.

* **Version.** The desktop shell's own name, version and Tauri version, read through Tauri's app API
  (`getAppFacts` in `api.ts`; `core:app` is already granted, so no capability of its own). Under the
  shell, a version that comes back blank or not a string is shown as "unavailable", never as an empty
  fact. In the standalone browser preview there is no shell, and the pane says so instead of a version.
* **The engine.** Health (`running`, `not answering`, or `running, but this window's token is stale`),
  the port the window is connected to, and the existing engine runtime card (§3.0: the interpreter and
  what it can import). The engine has no version of its own, so none is invented: it ships in the same
  checkout as the app, and the interpreter line is what tells two installs apart. **The boot token is
  never shown.**
* **Updates.** A **Check for updates** button, and what it answers with: the release's version and
  publication date and the file for this install, or a sentence (`1.0.0 is the newest release.`, a
  newer release with no package for this machine, or why the check could not run — `null` is never
  rendered as "up to date"). The second press downloads that file into the downloads folder — showing
  how far it has come, from the shell's own `update-progress` announcements (`18` §4) — and shows
  where it went and the command to run; the shell installs nothing. The button is absent in the
  standalone browser preview, which has no shell to ask, and the pane says so instead. Nothing is
  checked until it is pressed, which is the property the pane's own sentence about what leaves this
  machine now names: one unauthenticated request to `github.com/GeneticxCln/Codify` with nothing about
  this machine in it. A push is a separate request, and only a person's: `POST /workspaces/{id}/push`
  runs git against the workspace's own `origin`, and `GET /workspaces/{id}/ci` reads that commit's
  checks from `api.github.com` unauthenticated (`04` §6). The release's page is shown as text, like the project facts below, because this
  pane opens no browser. Full behaviour, refusals and where the file lands: `18` §4.
* **Where things live.** `~/.codify` (or `$CODIFY_HOME`), as text: no route exposes the data folder, and
  adding one only to print a path was not worth a new engine contract.
* **Keyboard shortcuts**, from `SHORTCUT_HELP` in `shortcuts.ts`. Each line carries a real key event
  that `shortcuts.test.ts` resolves through `resolveShortcut`, and a second assertion pins the set of
  actions, so a binding that changes, or a shortcut added without a line, fails a test instead of
  leaving this tab describing keys that no longer do that.
* **Project facts** (repository, licence, where the specification is, the release page) as plain text
  rather than links: the page is not a browser, and an external link opened from here would be a
  navigation the app has no reason to offer.

The palette (Ctrl+K) lists it as `About Codify`, and Appearance as `Appearance, themes & UI scale` so
that searching "scale" finds the UI scale.

General / Commands tabs MAY exist; they MUST NOT call `codify_update_agent_config`.

## 4. Components

### 4.1 `AgentConfigCard.tsx`

```tsx
export function AgentConfigCard({ role }: { role: AgentRole }) {
  const { configs, update, testConnection } = useAgentConfigs();
  const config = configs.find(c => c.role === role);
  const [draft, setDraft] = useState<AgentConfig | undefined>(config);
  // sync draft when config arrives / updates from server

  const onSave = async () => {
    if (!draft) return;
    await update(role, {
      provider: draft.provider,
      model_name: draft.model_name,
      api_key: draft.pendingApiKey,
      base_url: draft.base_url,
      protocol: draft.protocol,
      temperature: draft.temperature,
      max_tokens: draft.max_tokens,
      thinking_effort: active.thinking_effort ?? null,
      num_ctx: active.num_ctx ?? null,
      keep_alive: active.keep_alive?.trim() || null,
      system_prompt_override: draft.systemPromptOverride,
    });
    setDraft(d => d ? { ...d, pendingApiKey: undefined } : d);
  };

  return (
    <Card title={config?.display_name ?? role}>
      <ProviderSelect value={draft.provider} onChange={p => setDraft({ ...draft, provider: p })} />
      <ModelSelect provider={draft.provider} value={draft.model_name}
                   onChange={m => setDraft({ ...draft, model_name: m })} />
      {draft.provider !== "local" && (
        <ApiKeyField onChange={k => setDraft({ ...draft, pendingApiKey: k })} />
      )}
      {(draft.provider === "ollama" || !BUILTIN.has(draft.provider)) && (
        <BaseUrlField value={draft.base_url ?? ""}
                      localOnly={draft.protocol === "ollama"}
                      onChange={u => setDraft({ ...draft, base_url: u })} />
      )}
      <NumberField label="Temperature" value={draft.temperature} min={0} max={2} step={0.05}
                   onChange={t => setDraft({ ...draft, temperature: t })} />
      <NumberField label="Max tokens" value={draft.max_tokens}
                   onChange={m => setDraft({ ...draft, max_tokens: m })} />
      <SelectField label="Thinking Effort" value={active.thinking_effort} placeholder="Provider default"
                   options={["low", "medium", "high"]}
                   onChange={e => setDraft({ ...draft, thinking_effort: e })} />
      {draft.protocol === "ollama" && (
        <NumberField label="Context window" value={active.num_ctx} placeholder="4096"
                     onChange={n => setDraft({ ...draft, num_ctx: n })} />
      )}
      {draft.protocol === "ollama" && (
        <TextField label="Keep alive" value={active.keep_alive} placeholder="5m"
                   onChange={k => setDraft({ ...draft, keep_alive: k })} />
      )}
      <PromptOverrideEditor value={draft.systemPromptOverride} maxLength={32768}
                             onChange={p => setDraft({ ...draft, systemPromptOverride: p })} />
      <Button onClick={onSave}>Save</Button>
      <TestConnectionButton onClick={() => testConnection(role)} />
    </Card>
  );
}
```

### 4.2 `useAgentConfigs.ts`

```ts
export function useAgentConfigs() {
  const [configs, setConfigs] = useState<AgentConfig[]>([]);
  useEffect(() => { invoke<AgentConfig[]>("codify_list_agent_configs").then(setConfigs); }, []);
  const update = async (role: AgentRole, patch: AgentConfigPatch) => {
    const updated = await invoke<AgentConfig>("codify_update_agent_config", { role, patch });
    setConfigs(cs => cs.map(c => (c.role === role ? updated : c)));
  };
  const testConnection = (role: AgentRole) =>
    invoke<{ ok: boolean; message: string }>("codify_test_agent_connection", { role });
  return { configs, update, testConnection };
}
```

Imported only by Settings components. Goal UI never imports this hook.

`PromptOverrideEditor`: free-text, `maxLength={32768}`. Blank/whitespace on Save → `null` inherit. No `max_calls_per_goal` field.

**The card also states how the role has been doing**, from the engine's measured stage results (`04` §4.7): `did its job <rate> over N runs`, with the outcome histogram as the tooltip and `runs`/`success_rate` optional in the type so an engine that does not measure stages still renders. Three rules the view inherits and must not re-invent: a role that never ran shows no rate at all rather than 0%, the rate is about the *role* (a verifier that reported `fail` worked), and the histogram travels with the rate so the percentage can be checked rather than trusted. This is on the card because that is where someone decides whether to re-prompt a role.

`BaseUrlField` client-side: hostname `127.0.0.1` or `localhost`, scheme `http`. Engine re-validates.

## 5. Tauri

Commands: `codify_list_agent_configs`, `codify_update_agent_config`, `codify_test_agent_connection` as previously specified.

`AgentConfigPatch` includes `api_key` and `base_url`. `api_key` never written to Tauri store or logs.

Every engine call the UI makes (`ui/src/api.ts`) attaches the boot Bearer token (`04` §6).

## 6. Read-only elsewhere

```tsx
<Badge>{payload.role} · {payload.provider}/{payload.model}</Badge>
```

No edit. Optional deep-link to Settings.
