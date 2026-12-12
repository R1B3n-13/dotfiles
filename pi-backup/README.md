# My pi Setup

A backup of my [pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) coding-agent configuration — extensions, agents, skills, policies, and the scripts that move it between machines.

pi is a terminal coding agent. Out of the box it is a single agent talking to you in one context window. This setup turns it into something closer to a small team: one orchestrator that plans and reviews, and short-lived subagents (scouts, workers, researchers) that do the legwork in their own isolated contexts and report back summaries. The orchestrator's context window stays small and clean; the raw work happens elsewhere and lands on disk where it can be traced later.

This repository is the whole setup, minus secrets and anything regenerable.

---

## The big picture

```
                         you
                          │  (normal pi session, or /mode orchestrator)
                          ▼
              ┌───────────────────────┐
              │    ORCHESTRATOR       │   plans · dispatches · reviews
              │  (your main session)  │   keeps only summaries in context
              └──────────┬────────────┘
        fire-and-forget  │  spawn: pi --mode rpc (headless, JSONL)
        ┌────────────────┼────────────────┐
        ▼                ▼                ▼
   ┌─────────┐      ┌─────────┐      ┌──────────┐
   │  scout  │      │ worker  │      │researcher│   each in its own isolated
   │ (recon, │      │ (edits, │      │  (web)   │   context + own session file
   │ read-   │      │ tests,  │      │          │
   │  only)  │      │ builds) │      │          │
   └────┬────┘      └────┬────┘      └────┬─────┘
        │                │ can spawn its  │
        │                │ own scouts     │
        ▼                ▼                ▼
   full transcripts on disk (.jsonl) ── nothing is lost, nothing floods you
```

Three agent types exist:

- **scout** — read-only recon. Semantic search, LSP, AST queries, grep. Answers "where does X live / how does Y work" questions.
- **worker** — implements. Has edit tools, runs builds/tests, may ask you questions, may spawn its own scouts.
- **researcher** — external knowledge. Web search and fetch for library docs, API changes, "how do I do X in Y".

The orchestrator dispatches them fire-and-forget and ends its turn. When a subagent finishes, its final report is delivered back automatically as a steer message. The orchestrator never polls, never waits, and never sees the subagent's tool calls or thinking — only the distilled result.

## How scout thinks — the routing ladder

Scout is deliberately opinionated about *which tool answers which question*, because search cost and precision vary wildly:

1. **Exploratory or intent-based questions** ("how does X work", "where is Y handled", unfamiliar territory) → **[semble](https://github.com/MinishLab/semble)** semantic search first. It embeds the codebase and finds by meaning, not keywords — cheaper than grepping blind, more precise than reading whole files.
2. **A symbol is already named** (definition, callers, type, file outline) → **LSP** tools: precise, language-aware, no guessing.
3. **The question is about code shape** ("every class extending Base", "empty catch blocks") → **ast-grep**: structural, exact where semble is fuzzy.
4. **Every literal occurrence of an exact string** → **anchor_grep** — the last resort for search.
5. **read / find / ls** — only to pull context a snippet didn't give, or locate files by name.

The parent can also set a **thoroughness level** per dispatch: *quick* (first sufficient answer), *medium* (the main surface), *thorough* (every caller, every variant — completeness over brevity). And scout never edits anything: it has no write tools, so it can't break what it explores.

## The three workflow modes

Four modes — normal is a first-class state, not an absence:

| Footer | Mode | Writes | Gate policy |
|---|---|---|---|
| `💬 normal · gate <policy>` | normal | governed by the permission system + gate preset | ✓ applies |
| `🧭 orchestrator · gate <policy>` | orchestrator | same | ✓ applies |
| `📋 plan` | plan | **nothing — structurally read-only** | n/a |
| `🔍 qa` | qa | **nothing — structurally read-only** | n/a |

`/mode orchestrator|plan|qa|academic` switches (no args shows current; `/mode off`/`/orchestrator` menu exits). `/gate ask|auto|strict` presets the permission-system posture in the writer modes (auto = permission yolo: asks become allows, `deny` rules still enforce); `/gate` in plan/qa reports n/a.

**Session-scoped state.** Mode + gate live in the session's own artifacts dir — a fresh session always boots 💬 normal with gate `ask` (popups on); a session that ever changed its gate keeps that policy on reopen. Gate enforcement is per-session: `fixup.js` patches the permission system to prefer the `PI_SESSION_YOLO` env var over the shared config file (each session is its own process → independent policies, no last-boot-wins). Children spawn from the parent's env, so they inherit the parent's gate policy — auto is auto in children too, while yolo still only rewrites ask→allow (deny rules like `rm -rf`, `.env`, `~/.ssh` stay enforced everywhere).

**Closing menus (deliverables).** Plan and QA end with a mandatory `ask_user` menu: `[Selecting 1-3 switches to Normal mode]` — every numbered action exits to normal first, so all writes happen under normal's rules. Plan: `⚡ Execute plan now` / `💾 Save plan to disk (plans/plan-<slug>.md)` / `💬 Exit plan mode`. QA: `🛠️ Fix identified issues automatically` / `💾 Save report to disk (reports/qa-YYYY-MM-DD.md)` / `💬 Exit QA mode`. The freeform field stays in the current mode (refine the plan / dig deeper) and re-runs the menu.

While **plan** or **qa** is active, the session is *structurally* read-only — nothing is written while planning or reviewing: `write`/`edit`, anchor-based `replace`/`insert`, and bash commands matching write patterns are all rejected at the tool-call layer, with the rejection pointing at the closing menu. MCP is deliberately **not** gated here — per-server MCP tool policy belongs to the permission system's config. `browser-probe`/`reviewer` children are unaffected (they have their own allowlists). The bash gate is pattern-based — strong but not a sandbox; `/mode off` is the honest escape hatch. Gate policies (`/gate`) do not apply in plan/qa — there is nothing to gate: the mode is the gate.

### Orchestrator mode

Turn on `/mode orchestrator` and the session follows a fixed discipline instead of freelancing:

```
        ┌────────────────────────────────────────────────────┐
        │  ORCHESTRATOR                                      │
        │  0. triage — is dispatch even needed?              │
        │  1. plan — what's known / unknown / ambiguous?     │
        └───────┬────────────────────────────────────────────┘
                │ dispatch (parallel when independent)
                ▼
        scout / researcher          ← discovery: map the unknowns
                │ results arrive as steers
                ▼
        ┌────────────────────────────────────────────────────┐
        │  ORCHESTRATOR — integrate findings, adjust plan    │
        └───────┬────────────────────────────────────────────┘
                │ finalized plan + concrete intent
                ▼
        worker                      ← implements, tests, may ask_user
                │ result
                ▼
        ┌────────────────────────────────────────────────────┐
        │  ORCHESTRATOR — reviews the diff, runs diagnostics │
        └───────┬────────────────────────────────────────────┘
                │ issues found? surgical fix dispatch
                ▼
        worker (max 2 fix cycles)   ← then surface to the human
```

The point is context economics: the orchestrator spends its own window only on planning, integration, and review — never on raw exploration or bulk edits. Ambiguity is resolved with the user *before* a dispatch, because an underspecified task that reaches a worker comes back as an expensive round trip.

### Plan mode

`/mode plan` turns the session into a planning session: scout and researcher run the discovery in parallel (files, web), the orchestrator integrates and clarifies with the user, then drafts a reviewed spec. Skill visibility is two-tier: the seven adopted **gstack workflow lenses** (`office-hours`, `plan-ceo-review`, `plan-eng-review`, `review`, `investigate`, `context-save`, `context-restore`) are scoped per mode — each discipline-carrying mode keeps only the lenses built for it, so office-hours never fights the orchestrator workflow. Everything else — package skills like `shopify`/`ucp`, `ask-user`, `ponytail`, `caveman` — is visible in every mode, so orchestrator/qa/plan keep doc access; the output is a spec, not code. When a plan genuinely needs a live page (JS-rendered docs, a visual reference), the orchestrator dispatches `browser-probe` with a narrowly-scoped read-only browse task — on explicit request, not by default.

### QA mode

`/mode qa` keeps two review paths:

- **Code-only review (default)** — the `reviewer` subagent inspects the diff with read/lsp/grep/ast-grep tools and returns an APPROVE/FIX verdict. No browser, no writes, no screenshots.
- **Live verification (on demand)** — the `browser-probe` subagent drives a real browser through `agent-browser`: assertions on text/selectors/console by default, screenshots only for visual steps or failure evidence (saved as file paths, not pasted into context).

### Two mode-agnostic subagents: reviewer and browser-probe

Neither subagent belongs to one mode — both are spawnable from any session, and each mode's workflow only says when to prefer them.

- **`reviewer`** — code-only static reviewer. Tools: `read`, `lsp_diagnostics`, `anchor_grep`, `ast_grep`, `bash` (for running tests). Strict verdict format (APPROVE/FIX with reasons). QA mode's default review path; equally usable for a second opinion anywhere.
- **`browser-probe`** — live-browser probe. Tools: `agent_browser`, `agent_browser_qa`, `agent_browser_action`, `read`, `bash`. Assert-first browser verification (text/selector/console); screenshots file-first and only for visual steps or failure evidence. QA mode's live-verification path; plan mode's on-demand live-page reader.

#### Academic mode (🎓) — literature research pipeline

`/mode academic` appends the research discipline and exposes the `research` tool — the ONLY mode with either. The tool wraps the pipeline CLI (`pipeline.py`: search / screen / extract / table / download / set-aa / index / recall / ideas / novelty / report / export-bibtex / failures) with an allowlist, per-command timeouts (index 15 min), 30KB output cap, and execFile (no shell). The agent does the LLM steps between commands per the workflow (screening/extraction via read-only subagent fan-out, grounding rules, AA-fallback browser flow — one batch call max 3/run). Pipeline ships with pi at `~/.pi/agent/research-pipeline` — scripts, **`papers.db`** (the corpus: papers, chunks, runs, failure audit), **`pdfs/`** (downloaded fulltexts), **`report_run*.md`**, **`.env`** AND **`env.example`** are all carried by backup and restored by install.sh. Dir resolution: `$RESEARCH_PIPELINE_DIR` → shipped → ask.

**Env vars** (documented in `env.example`): `RESEARCH_EMAIL` (required — OpenAlex polite-pool identity; set in `.env` once, restored on new installs; change it in the pipeline dir and the next backup carries it), `RESEARCH_PIPELINE_DIR` (optional override of the pipeline location).

**No state ships at all.** The pipeline dir carries only code + `env.example`. The corpus (`papers.db`), PDFs, and reports are **per-project session data** in the working dir's `research/` folder — created on demand there, never inside pi. Point `RESEARCH_DB` at a shared file to reuse a corpus across projects. **Corpus — fully yours to manage.** `papers.db` is research data, not pi installation; it never appears in this backup. Back up `<project>/research/papers.db` yourself (a plain file copy or `gzip` is all it needs — SQLite compresses ~60%). Features beyond the base flow: run diffing (NEW badge + "only new in this run" filter for papers first seen in the current run), read-state (`research set-read <id> read|unread`, report "hide read" filter), parallel OA downloads (4 workers), persistent embedding-model cache (`~/.cache/fastembed` — no more per-reboot re-download).

**Python deps** (`sqlite-vec`, `httpx`, `fastembed`, `onnxruntime`) are auto-installed by install.sh, best effort (PEP-668 boxes may need a venv; the pipeline names the missing module loudly on first use). The bge-small embedding model (~65MB) is NOT shipped — fastembed downloads it once to the persistent `~/.cache/fastembed` on the first `research index` (override with `FASTEMBED_CACHE_PATH`). Skill `research-pipeline` was deleted (the workflow carries the flow; skill + mode = duplicate context). Gate posture: normal (generic writes go through the permission system; the pipeline's own writes go through the `research` tool).

**Report artifacts:** `research report` writes `report_run<N>.html` (self-contained interactive report — sortable/filterable paper table, idea cards with grounding chips, copy-citation buttons, BibTeX tab; inline CSS/JS, no CDN, works offline from `file://`) plus the plain `.md`, both into `<session cwd>/research/`. `research export-bibtex` prints BibTeX for kept papers. PDFs, reports, and the `research/` dir are **session outputs in the working directory** — per-project, never shipped; `papers.db` (the corpus — the only non-reconstructible state) ships with backup, gzipped automatically past 20MB.

## Adopted skills + their helper CLIs

Seven workflow skills were adopted from [gstack](https://github.com/garrytan/gstack) (`office-hours`, `plan-ceo-review`, `plan-eng-review`, `review`, `investigate`, `context-save`, `context-restore`) with Claude-specific machinery stripped, tool names rewritten for pi, and every reference to unavailable helper CLIs removed. gstack's own browsing machinery (the Aside agent, the /browse skill, gstack-render) was removed and remapped: live-page lookups go through browser-probe / the native agent_browser tools. The three helper CLIs the skills actually need are vendored at `agent/skills/bin/` — de-gstaccked and renamed: `project-slug` (derive project slug + branch), `skill-config` (key-value config store), `skill-paths` (portable state-root paths).

---

## What's in this repo

```
pi-backup/
├── agent/                                    ← the backed-up ~/.pi/agent directory
│   ├── extensions/
│   │   ├── subagents/                        ← the orchestration extension (see below)
│   │   │   └── tests/                        ← deterministic selftest
│   │   └── pi-permission-system/
│   │       └── config.json                   ← the allow/ask/deny policy
│   ├── agents/                               ← scout.md, worker.md, researcher.md, reviewer.md, browser-probe.md
│   ├── skills/                               ← ask-user skill + 7 adopted workflow skills + bin/ helper CLIs
|   ├── pi-blackhole/pi-blackhole-config.json ← pi-blackhole extension config
│   ├── orchestrator-workflow.md, plan-workflow.md,
│   │   qa-workflow.md                        ← mode workflow files (appended by /mode)
│   │   academic-workflow.md                  ← literature-research pipeline discipline (🎓 mode)
│   ├── GIT_PACKAGES.txt                      ← git package manifest
│   └── npm/package.json                      ← npm package manifest
│   ├── mcp-adapter.json, caveman.json,
│   │   settings.json …                       ← other configs
└── scripts/
    ├── backup.sh                             ← refresh this repo's agent/ from ~/.pi/agent
    └── install.sh                            ← set up a new machine from this repo
```

`agent/` intentionally does **not** contain: `auth.json` (API keys — never leave your machine), `node_modules` (397 MB, rebuilt from the lockfile), `sessions/` (private transcripts), caches, or runtime logs.

---

## The subagents extension

The centerpiece, built for this setup. It lives in `agent/extensions/subagents/`.

**Spawning.** A subagent is a real, separate `pi --mode rpc` process — headless, driven over JSON-lines on stdin/stdout. No tmux, no pseudo-terminals, no terminal emulation. The parent writes the task as an RPC prompt and moves on immediately.

**Result delivery.** When the child exits, the extension extracts its final assistant message and injects it into the orchestrator as a steer message with a `subagent_result` marker. The orchestrator model wakes up with the answer already in its context.

**ask_user, unified.** If a subagent needs a decision, it doesn't guess. Its `ask_user` parks the child (a sidecar file), the question is routed to whoever can answer — the parent agent, escalating to the human — and the reply is written back via another sidecar. The child resumes exactly where it stopped. At the top level, `ask_user` renders a real interactive dialog. Same tool contract everywhere.

**Safety rails.** An execution-level interceptor rejects any tool call outside the child's allowlist before it runs, and never allows generic MCP gateways into children. Bash and filesystem policies come from the permission system (below), with `ask` decisions forwarded up to the root session so a headless child never silently fails an approval.

**The ribbon.** A live view above the editor: one box per running subagent (2 columns default), showing tool calls with their arguments, result summaries, and model thinking (dimmed). Alt+H/L move focus (the focused box is outlined), Alt+E zooms one pane full-width with the complete untruncated stream, Alt+J/K scroll a pane's history. Subagents spawned by workers — invisible to the orchestrator by design — are mirrored read-only from their on-disk activity files, so you can still see the whole tree working.

**Traceability.** Every subagent writes a full session transcript (every tool call, every result, every thought) to disk, plus a loadout snapshot of how it was spawned. `/subagent-tree` prints the whole spawn tree — names, session file paths, costs — so any run can be audited months later.

**Testing.** `agent/extensions/subagents/tests/selftest.mjs` verifies the whole extension deterministically — compile against the installed pi's type definitions, unit tests for every renderer and buffer, a real extension-load probe, an RPC round-trip, and the permission-system contract (installed major vs. tested major, plus the integration surface) — all without a single LLM token. Run it after every pi update. `--live` adds one cheap real-model spawn check. The browse stack (agent-browser CLI, Chromium, browser tool registration) is probed token-free too and reports as unwired rather than failing when absent.

---

## How the pieces depend on each other

- **subagents → pi core**: spawns `pi --mode rpc` children; steers results back; uses pi's session files as the audit trail. Verified against each pi release by the selftest's compile + RPC probes.
- **subagents → pi-permission-system**: children inherit the permission policy. `ask` decisions are forwarded from the headless child to the root session's inbox, where the human approves. The extension checks the installed major version at startup and warns visibly if the contract surface may have drifted.
- **subagents → pi-blackhole**: children run with `PI_BLACKHOLE_PASSIVE=1`. Blackhole's observer/reflector/dropper machinery and its compaction override are tuned for long-running main sessions; a subagent does one task and exits, rarely touching a 1M-token window. Pi's native compaction remains active in children as a safety net. The orchestrator keeps full blackhole behavior.
- **workflow modes → subagents**: every mode's workflow text (orchestrator, plan, qa) assumes the dispatch/result machinery exists; the workflows are shipped and versioned alongside the extension.
- **scout → semble**: scout's semantic search runs as an MCP server ([semble](https://github.com/MinishLab/semble), started on demand via `uvx`). The server entry lives in `agent/mcp-adapter.json` with `directTools: true`, so the search tools register directly in the tool list instead of behind the MCP gateway. It powers the routing ladder's first rung — meaning-based code search before any grep.

---

## Why it's built this way

**Token economy.** The orchestrator's context is the scarcest resource in a long session. Every file it reads itself is context it pays for on every later turn. Delegation converts that into one compact summary per subagent, while the full transcripts live on disk at zero per-turn cost. A bug six hours later isn't a hallucinated memory — it's `/subagent-tree`, a session path, and the complete transcript.

**Clean context window.** Subagent contexts are isolated and short-lived. Their exploratory mess — failed greps, long file dumps, dead ends — never enters the orchestrator's window. Compaction pressure on the main session drops dramatically.

**Parallelism.** Independent scouts dispatch in the same turn and run concurrently. Discovery that would take twenty serial minutes takes one round trip.

**Discipline over vibes.** The workflow nudges the orchestrator to resolve ambiguity with the user before spending a dispatch, to write plans a worker can execute without guessing, and to cap fix loops (three worker runs, then surface to the human) instead of looping silently.

**Honest failure.** No API key, a 429-quota, a permission denial — each surfaces as an explicit, attributable error in the subagent's result rather than a hallucinated "done". The selftest gates pi updates mechanically: if the RPC surface changed upstream, the test says so before you've spent a token on a real session.

---

## Credits

- **Base architecture**: the subagent spawn/watch/lifecycle design is derived from [pi-interactive-subagents](https://github.com/amosblomqvist/pi-interactive-subagents) — that repo's source is the original this was built from, reworked to drop tmux/node-pty in favor of pi's native RPC mode and to integrate with the permission system.
- **ask_user**: the interactive UI is vendored from [pi-ask-user](https://github.com/edlsh/pi-ask-user) (MIT), with its decision-gate skill installed alongside. The tool contract is theirs; the headless sidecar parking/resume layer around it is custom.
- **Workflow skills + helper CLIs**: adopted and adapted from [gstack](https://github.com/garrytan/gstack) (Garry Tan's skill stack) — the review lenses, decision-brief formats, and the three helper CLIs are theirs; the pi porting, tool-name rewrites, dead-CLI stripping, and the bin renames are ours.
- **pi** itself: [@earendil-works/pi-coding-agent](https://www.npmjs.com/package/@earendil-works/pi-coding-agent).

## Packages this setup uses

| Package | Role | Source |
|---|---|---|
| @earendil-works/pi-coding-agent | The agent runtime | [github](https://github.com/earendil-works/pi), [npm](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) |
| @gotgenes/pi-permission-system | Tool/bash/path allow-ask-deny policy, ask forwarding | [github](https://github.com/gotgenes/pi-packages) |
| pi-blackhole | Observational memory + compaction for main sessions | [github](https://github.com/k0valik/pi-blackhole) |
| pi-ask-user | Original of the vendored ask_user UI | [github](https://github.com/edlsh/pi-ask-user) |
| pi-hashline-edit-pro | Hashline-anchored editing tools | [github](https://github.com/YuGiMob/pi-hashline-edit-pro) |
| pi-lsp-adapter | LSP tools (definitions, refs, diagnostics) | [github](https://github.com/nikmmd/pi-lsp-adapter) |
| pi-ast-grep | Structural code search | [npm](https://www.npmjs.com/package/pi-ast-grep) |
| pi-agent-browser-native | pi extension exposing the external agent-browser CLI as native tools (open/act/qa assert) | [npm](https://www.npmjs.com/package/pi-agent-browser-native) |
| browser-web | In-house web tools (`web_search` via Bing on the agent-browser read pipeline; `web_fetch`/`batch_web_fetch` with `browser:true` rendered-DOM mode). Replaced pi-smart-web-search + pi-smart-fetch. | local extension |
| agent-browser | External browser-automation CLI (needs Node ≥ 24; Chromium installed via `agent-browser install`) | [npm](https://www.npmjs.com/package/agent-browser) |
| pi-mcp-adapter | MCP server integration | [github](https://github.com/nicobailon/pi-mcp-adapter) |
| pi-caveman | Personality/terse-output layer | [github](https://github.com/jonjonrankin/pi-caveman) |
| pi-list-tools | Tool listing helper | [github](https://github.com/robobryce/pi-list-tools) |
| better-pi-rewind | Session rewind | [npm](https://www.npmjs.com/package/better-pi-rewind) |
| ponytail | Minimal-solution discipline (skill) | [github](https://github.com/DietrichGebert/ponytail) |
| semble | Semantic code search engine (MCP server; scout's first-rung search). Requires `uv`/`uvx` on PATH. | [github](https://github.com/MinishLab/semble) |

---

## Installing on a new machine

1. **Install pi and Node.js ≥ 24.** The browser stack hard-requires Node 24 (`agent-browser` refuses to run on older releases); pi itself is happy with it. If you manage Node with nvm, note that login shells often keep the system Node — the browser step below assumes `node -v` prints 24.
2. **Clone this repo:** `git clone <this-repo> ~/pi-backup`
3. **Run the installer:** `bash ~/pi-backup/scripts/install.sh` — copies configs, extensions, agents, skills, and the workflow `.md` files into `~/.pi/agent`, runs `npm install` against the stored lockfile (restores `pi-agent-browser-native` and every other extension package), and reinstalls the git packages. On Node ≥ 24 it also installs the `agent-browser` CLI globally and fetches Chromium; on older Node it prints the exact commands to run after upgrading.
4. **Add your API key:** `pi /login` (or edit `~/.pi/agent/auth.json`). This file is deliberately not in the repo.
5. **Install semble (semantic code search):**

   ```bash
   # install uv (provides uvx, which launches the semble MCP server)
   curl -LsSf https://astral.sh/uv/install.sh | sh
   # install the semble CLI and confirm it is on PATH
   uv tool install semble
   semble --version
   ```

   No MCP configuration step is needed: the server entry already ships in `agent/mcp-adapter.json` (restored by the installer in step 3) with `directTools: true`, which registers `semble_search` / `semble_find_related` as direct tools in the agent's tool list instead of behind the MCP gateway. When you upgrade semble, bump the pinned version (`semble[mcp]==X.Y.Z`) in `agent/mcp-adapter.json` to match.

6. **Verify the browser stack** (skip if you don't need live-page QA):

   ```bash
   agent-browser --version        # CLI on PATH (install.sh links it into ~/.local/bin on nvm setups)
   agent-browser doctor           # Chrome for Testing installed, environment sane
   ```

   `pi-agent-browser-native` (restored by the lockfile in step 3) wraps this CLI and exposes the `agent_browser*` tools inside pi — no further configuration. If `doctor` reports a missing Chrome, run `agent-browser install`.

7. **Smoke-test:** start `pi` anywhere, then run the zero-token selftest:

   ```bash
   node ~/.pi/agent/extensions/subagents/tests/selftest.mjs
   ```

   It compiles the extension against the installed pi, loads it, round-trips RPC, checks the permission-system contract, and probes the browse stack — all without a single model token. Then spawn a scout from any session to confirm dispatch works end to end.

## Backing up after changes

```bash
bash ~/pi-backup/scripts/backup.sh   # refresh agent/ from ~/.pi/agent
cd ~/pi-backup && git add -A && git commit -m "describe the change" && git push
```

## After a pi update

```bash
node ~/.pi/agent/extensions/subagents/tests/selftest.mjs --live
```

Zero-token checks run first (compile, load, RPC plumbing). If they pass, the extension is compatible; `--live` adds one real spawn as final proof. Only if something fails do you need to look closer — the failing step names the exact layer.

### When the permission system was also updated

If you upgraded `@gotgenes/pi-permission-system` and its major version differs from the one the extension was tested against, the selftest **fails on purpose** — a version-drift notice, plus a check that the integration surface (the env var, inbox, and config-path contract) is still intact in the installed package.

- If the surface check passed, nothing else broke, and you're comfortable accepting the new major, rerun with:

  ```bash
  node ~/.pi/agent/extensions/subagents/tests/selftest.mjs --bump-permission
  ```

  This records the new tested major in the extension. The startup warning ("Permission popups for subagents may not appear…") disappears — it was only ever a reminder to run this exact acceptance flow.

- If the surface check **failed**, don't bump. The upstream package restructured something our forwarding depends on — diff `src/authority/permission-forwarding.ts` and `src/config/config-paths.ts` against the previous version first, fix the extension, then bump.

Until a drift is accepted, sessions show a visible warning so an unreviewed update can't silently affect subagent permission popups.
