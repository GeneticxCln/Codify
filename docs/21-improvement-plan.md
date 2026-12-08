# Codify — The improvement plan: goldfish review, project health, cache diagnostics, a size budget, skill contracts

This is a plan, audited against the code before it was written down, in the shape of `docs/11`–`20`: what was claimed,
what the repository showed, what is decided, what is built, and what reopens a row. **Every phase below carries a
status. A phase is "planned" until the commit that builds it flips its status in the same change** (`CLAUDE.md`: the
docs have lied before).

The plan began as a seven-workstream proposal of 21–24 working days. Checked against the repository it became six
workstreams of roughly 13–14 days, because four of its premises did not hold (§1).

## 1. What the audit changed

| The proposal assumed | The repository shows | Consequence |
|---|---|---|
| The step pipeline and the conductor's `review` move build review prompts independently | `ConductorTools.review` calls `ExecutorService._critic`. There is one critic path | Review work is inside `_critic`; there is no second call site to unify |
| Deep review costs "4 calls" | The critic may already ask for up to `MAX_CRITIC_COMMANDS` (2) read-only commands, each a model round | The cap is stated as measured: see §3 |
| The entry chunk is 640 KB | An in-flight change lazy-loads Settings and Stats; the entry chunk is about 448 KB and `ui/dist` about 2.03 MB. `ui/tests/entryChunk.test.ts` already guards the split | A budget baseline is set after that change lands, not from the old number |
| The UI suite needs real DOM smoke tests | 86 of the 196 UI test files already mount through `ui/tests/dom.ts` / `appHarness.ts` | Dropped |
| Startup time can be budgeted from the existing smoke script | `scripts/tabs_smoke.py` needs a display and times seeding, not startup | Dropped; no startup budget |
| `CLAUDE.md` can be ≤10 KB | The invariants and the gate table are about 8.5 KB; `tests/test_skills.py` also required `CLAUDE.md` to name every built-in | The cap is 12 KB, and that test names `docs/01` and `docs/09` only |
| A new `docs/README.md`, `docs/adr/` and `CONTEXT.md` | Registration of every numbered doc is already enforced in three tables (`docs/00` §5, `CLAUDE.md`, the README). The repository's idiom for a decision is one design doc (`docs/20`) | One doc: this one |
| A `drift-report` skill sequencing `summarize` | `summarize` is the commit move. `wide-audit` already checks claims against code with search and read tools | No new skill |
| `settings_rev` in the usage event | It does not exist. `cache_read_tokens` and `cache_write_tokens` are already recorded and audited (`docs/16` items 6–7) | Fingerprint and length only |
| Every built-in must say "Use when" and "Do not use" | 2 of 33 descriptions say "use when"; none say "do not use". A description is clipped at 200 characters and is in every conductor call | The contract asks for "Use when" only |

## 2. Decisions

1. **Review lenses are parameters, never roles.** `AgentRole` stays eight values (invariant 1). A lens is a prompt
   section passed to the existing `critic` role; its calls are booked under `critic`.
2. **A review packet excludes author context.** The packet holds the step title and request, the acceptance lines, the
   diff and the cited paths. It holds no librarian evidence, no fixer summary and no plan rationale — that is what makes
   the reader a goldfish. The standard critic prompt is unchanged, byte for byte, and a golden test holds it.
3. **The review move takes no `depth` argument.** Depth is the `review_deep` switch (0 or 1, default 0) in
   `engine_settings`, written only by `PUT /settings/engine` (invariant 2). A model or a skill cannot raise spend.
   It is a 0/1 switch like `laya_required` rather than a `standard`/`deep` string, because it has two states.
4. **A health verdict is recorded by a person, not an agent.** An agent may propose verdicts in a plan-only goal; it
   records nothing, and no tool reaches the recording route. (Invariants 2 and 9 in spirit: the person owns the outcome.)
5. **Health records, if built, live in SQLite** (`~/.codify/codify.db`, invariant 7), never in a workspace file, because
   no agent writes a report or checklist file.
6. **Cache diagnostics are content-free.** A hash and a length are recorded, never prompt text; a test asserts no
   diagnostic field can hold content.
7. **Budgets are baselines with a tolerance, not absolute limits.** A baseline is raised only with a written reason in
   the file that holds it.

None of this adds a gate mechanism: a new check joins `make check` or an existing target.

## 3. Phases

**P0 — Clarity. Status: built in this change.** `CLAUDE.md` trimmed from 21.8 KB to under 12 KB with every invariant
quote byte-identical; a byte cap in `tests/test_claude_md_contracts.py`; this document registered in all four places.

**P1 — Goldfish review. Status: engine and UI built (`engine/review.py`, deep path in `_critic`, `review_deep`, the two events, `ReviewReport.tsx`, `DeepReviewCard.tsx`, the audit lane); the review tier is built (`benchmarks/review_tier.py`, `make bench-review`). The measured recall is not yet: it needs a real provider, and the default stays `standard` until it is.**
- `engine/review.py`, pure: `ReviewPacket`, one `build_packet`, `parse_findings` (severity `blocker|major|nit`, non-empty
  scope and recommendation), a deterministic `synthesize` (dedupe by file, line and category; severity max; lens list kept),
  `render_report`. Lenses: *zoom-out* (YAGNI, reuse, premature abstraction), *comprehension* (can a fresh reader follow
  the change from the packet alone?), *readiness* (paths, symbols and tests exist).
- Deep mode is inside `_critic`: two single-shot model lenses (zoom-out, comprehension) with no command rounds; readiness
  is a deterministic engine check with no model call; then the existing critic runs once with the report appended as
  independent findings. A finding's text is a model's words about a diff, and the diff is the one input an outsider writes, so every field is
  collapsed to one visible line (invisible characters removed, line breaks included) before it can reach a prompt, and the critic is told the
  text is drawn from the diff and addresses nobody. **The critic still decides.** A lens that fails is recorded `not_run` and not retried, so a
  failure cannot raise the cost; if all fail, the standard single call runs and the event says so.
- Cost, stated as it is: typically 3 model calls per step, at most 5 (two lenses plus the critic's own three rounds).
- New events `review_lens` and `review_report` join `EventType` and `docs/04`.
- Proof: a review tier of seeded-defect tasks (off-by-one, missing call site, path escape, untested branch), several
  attempts each. Under the canned provider only the wiring is checked and quality checks report `skipped`, never `passed`.
  The default stays `standard`; the measured recall and false-positive counts are reported as they come out.
- Rollback: set `review_deep` to 0. No migration.

**P2 — Project health. Status: built as a skill only.** `engine/builtin_skills/health-review.md` walks fifteen items in six
groups (foundations, source control, quality, safety, design and UX, shipping). Each item names the existing tool that
checks it (`read_file`, `search_code`, `scan_code`, `git_history`, `read_ci`, and `design-review` for the one visual
item), and the skill returns a *proposed* verdict with evidence for each. Its declared moves are all read-only, so it
records nothing and cannot; a not-applicable item is never counted as a pass; a pass without evidence is refused by the
skill's own rules. The checklist lives in the skill body, not in an engine JSON file: a skill is read in a workspace
whose root is not the engine's directory, and an engine file no tool can reach would be a checklist nobody could run.
The `health_checks` table, its routes and a Settings tab are **not** built, and are not built until someone has run the
skill enough to want a record.

**P3 — Cache and context diagnostics. Status: built.** `usage` events gain `prompt_fingerprint`, `prompt_parts` and
`prompt_chars` (digests and a length, never text). `engine/cache_diagnostics.py` is pure and names only reasons the engine
can observe (`first_request`, `model_switch`, `system_changed`, `tools_changed`, `compaction`, `idle_ttl`, `none`);
`audit_usage` gains a cache section with reads, writes, the read share of input, and the reasons for each call that read
nothing right after a call that used the cache; Stats shows the read share per role and model (null, not 0%, where no
cache activity was reported). Tokens are never converted to money. `tests/test_prompt_prefix_stability.py` holds that the
conductor's system prompt, every role prompt and the skills menu are byte-identical across clocks, ids and seeds, and fails
on an injected volatile string; the conductor's prompt moved into `conductor_system_prompt` so it can be tested. There is
no target for the read ratio: it is measured first.

**P4 — Size budget. Status: built.** `scripts/check_budgets.py` reads `ui/dist` after `make build-ui` and fails when the
entry chunk (the module script `index.html` loads on first paint) or the whole build grows more than 10% over the baseline
in `ui/budgets.json`; every baseline must carry a `reason` and a `measured_at`, so raising one is a reviewed edit. It runs
as `make budgets` inside `make check` and as a step of the CI UI job; it needs no display and no network. The baselines are
the measured build: entry chunk 450,680 bytes (about 640 kB before Settings and Stats became lazy chunks), whole build
2,030,178 bytes. A startup-time budget and new DOM smoke tests were dropped (§1): `scripts/tabs_smoke.py` needs a display
and times seeding, and 86 of 196 UI test files already mount through the DOM harness.

**P5 — Skill contracts. Status: built.** `tests/test_skill_contracts.py` holds every built-in to the routing contract:
no loader problems, existing moves only, a description that is a sentence, unique and uncut at 200 characters, a
`## Stop when` for any skill that declares `write` or `run_command`, and only citations of files that exist; each rule is
shown able to fail. Six built-ins lacked a stop condition and gained one (`encode-a-lesson`, `merge-ready`,
`ship-a-change`, `test-first`, `watch-ci`, `working-style`). The proposal's "Use when" and "Do not use" clauses were not
adopted: 31 of 33 descriptions are clear without them, each extra clause is paid for in every conductor call, and 200
characters leave no room for two. The six security profiles carry `reviewed` and `sources`, and `docs/19` §7 says what
the monthly pass is and what the first `reviewed` date does and does not attest.

**P6 — Parked, with gates.** A deferred tool tier (only if tools exceed 25% of prompt tokens after P3; reordering tools
is forbidden because it invalidates the prefix), a skill A/B (needs benchmark variants), and a reference corpus (a new
trust boundary; only with the `benchmarks/vendor.py` pattern). Subscription OAuth is out of scope. Cross-platform was out of scope until the spike in `docs/18` §7, which lists the Linux-only parts and decides to stay Linux-only for now.

## 4. What reopens a row

- P1's default changes only if a measured run, on a real provider and with enough seeded defects to mean something, shows a
  recall gain at an acceptable false-positive rate. That is a new decision recorded here, not a flag flip.
- P2's table and tab are built when someone uses the skill and asks for a record.
- The 10% tolerance in P4 is revisited when a deliberate dependency upgrade moves the baseline; the reason goes in the
  baseline file.

## 5. Runtime and product audit roadmap

Tracked in execution order (`0 → 10`), one change per PR, under three standing decisions:

- **Decision A — Tokens only in cost accounting.** Usage and statistics report tokens and call counts only; dollar price
  tables are omitted because provider pricing changes silently and stale numbers mislead.
- **Decision B — Keyring primary, `0600` fallback file unchanged.** Provider secrets live in the OS keyring first and a
  mode-`0600` fallback file when no keyring service is present; no master-password wrapper is added.
- **Decision C — Local stand-in verification when live cloud keys are absent.** Provider wire formats and runtime flows
  are proven against local HTTP stand-ins (`scripts/fake_ollama.py` and protocol test servers) whenever live cloud keys
  are not supplied, with the proof scope stated plainly.

| # | Item | Status |
|---|---|---|
| 0 | Real delete for threads and messages | **Built** (`DELETE /conversations/{id}`, `DELETE /goals/{id}` from chat turns) |
| 1 | Thinking in chat for cloud models | **Built** (`conductor_thinking` across provider tool calls + composer thinking control) |
| 2 | OpenCode provider | **Built** (`opencode_cli` local CLI provider + live model discovery; hosted `opencode` HTTP endpoint removed) |
| 3 | "Delete all history" in Settings | **Built** (`POST /history/clear` with typed confirmation + `VACUUM` scrub, PR #137) |
| 4 | Context inspector + record-next-turn toggle | **Built** (`GET /goals/{id}/trace/{seq}`, expandable prompts and replies in `TracePanel.tsx`, one-shot `Record` toggle in `BottomCommandBar.tsx`) |
| 5 | Backup and restore of Codify's state | **Built** (`/state/backup` and `/state/restore`, `StateBackupCard.tsx`; §6) |
| 6 | Per-project usage | **Built** (`workspace_id` filter on `/stats/overview` and `/stats/failures` + Project picker in `StatsPanel.tsx`, tokens only) |
| 7 | Provider health | **Built** (reachability, auth status and latency in `model_catalog.py`, `provider_health_changed` transitions in `catalog_watch.py`, status dot in `ProviderRow.tsx`, down/recovery notice in `notifications.ts`, skips remote pings in offline mode) |
| 8 | Replay from the app | **Built** (`engine/replay.py`, `POST /goals/{id}/trace/replay`, Replay control and verdict banner in `TracePanel.tsx`) |
| 9 | Offline switch | **Built** (`offline_mode` engine setting restricting chat/roles to local loopback endpoints and disabling web fetch, MCP, CI inbox checks, update checks, and remote provider discovery pings together; `OfflineModeCard.tsx` + `AboutPane.tsx`) |
| 10 | App-wide audit view | **Built in this change** (`engine/audit_feed.py`, `GET /audit/changes`, lazy `AuditPanel.tsx` drawer with cross-project filter, commits, changed files, and goal jump) |

## 6. State backup and restore

- **Status: built in this change** (`engine/backup.py`, `/state/backup` and `/state/restore` routes in `engine/app.py`,
  `apply_pending_restore` in `engine/db.py`, `ui/src/components/StateBackupCard.tsx` in Settings → Sessions).
- Online backups use `sqlite3.Connection.backup` so a snapshot taken while the engine is serving WAL writes is
  point-in-time consistent and stored mode `0600` under `<state_dir>/backups/`.
- Restores validate SQLite header, integrity (`PRAGMA quick_check`), required Codify tables, `SCHEMA_VERSION` and that
  the file holds no trigger or view (docs/04 §8.3), stage
  `<db_path>.restore`, and swap in at the start of the next `db.connect` after clearing stale `-wal`/`-shm` sidecars.
  Keyring / `secrets.json` credentials are never included or overwritten.
- Snapshots are manual and retained until a person removes them; the engine does not prune them, and `POST /history/clear`
  does not touch `<state_dir>/backups/`.
- A scheduled rolling-copy design is not part of this change; it would need to be reconciled with this module before it is
  built.
