---
status: active
progress: 100
next_date: ""
updated: 2026-12-02
---

# STATUS

## Now

v0.9.1 is released and installed: PR #17 merged as `4453e02`, tagged `v0.9.1` (the
build-slots test checks overlap, not wall-clock time). v0.9.0 (`ew-fable`, PR #16, `2697d03`)
is tagged and included; it was never installed on its own. The 2026-11-19 session check
reports runtime v0.9.1, integrity verified, but its source commit is `f29662e` on the local
`feat/wool-mode` branch (v0.9.1 plus Wool mode, graph overlay and workspace commits), which
is not pushed or merged. `package.json` is 0.9.1. Not published to npm.

This repo lives under the Ares project (`~/Projects/Ares/engineering-workflow`, a child repo
with its own GitHub remote) and is declared an Ares workspace:
`.engineering-workflow-workspace.json` = `{"project":"ares","workspace":"engineering-workflow"}`
(the tool stores the name lowercased); the session report shows `declared: true`.

Review: `.scratch/factory-review/report.md` + `.html`.

## Next

1. Remaining review recommendations, in order: R7 (independent AO reviewer), R8
   (`factory doctor`), R9 (docs).
2. Skill routing: spec written (`.scratch/skill-routing/spec.md`); next
   `/ew-matt-to-tickets` for it.
3. npm: `npm login`, then `npm publish` of `ares-workflow` from the latest tag.
4. `feat/wool-mode` (the installed runtime's source): PR, merge and tag it, or reinstall from
   `v0.9.1`, so the installed commit matches a release tag.
5. Existing `climb.md` files need a `**Harness:**` line (paths or `none`) before a factory
   installs or queues them.
6. Orca follow-ups: remove the `orca-spike` repo entry in Orca's UI (no CLI for it); confirm
   the `terminal read` and `terminal show` reply shapes on a real run.

## Decisions
- 2026-12-02: v0.10.0 renames the skill prefix `ew-` to `aew-` (owner's choice: prefix only; the
  `.engineering-workflow` runtime folder, repo, package and hook files keep their names). The
  installer removes pre-0.10.0 `ew-*` links that point at the same runtime skill (symlink, junction
  or Git's plain-file stand-in) and leaves anything else alone. Windows fixes in the same release:
  `.gitattributes` forces LF so a fresh Windows clone passes `verify`; Windows user installs create
  junctions and the installer recognises junctions (it used to refuse them as conflicts).
- 2026-12-02: v0.9.2 (branch `fix/windows-project-hooks`): project hooks no longer use `$(git rev-parse --show-toplevel)`, which no Windows hook runner expands (Agy also runs hooks from `.agents/`). They now run `python3 -P -c "<launcher>"`: Python walks up from the working directory to `.engineering-workflow/workflow.py` and runs it with `runpy` (stdin, stdout and exit code pass through; exit 2 if none found). The launcher avoids `"`, `$`, backticks, `%`, `!`, `^`, `&`, `|`, `<`, `>` so cmd.exe, PowerShell, bash and argv runners read it the same. Also: user-scope hook paths use forward slashes, UTF-8 reads everywhere, lock keys use POSIX separators, and reinstall accepts Git's plain-file symlink placeholders (Windows `core.symlinks=false`). Tests on Windows: the 5 new tests pass; 6 failures remain that also fail on unchanged `main` (graphify on Windows, `${CLAUDE_PLUGIN_ROOT}` not expanded by the test's shell).
- 2026-11-22: consolidated leftover branches via consolidate/2026-11-22, reviewed by Fable. Merged `feature/linux-systemd-heartbeat` (AO runner heartbeat: systemd user timer on Linux; unreleased, tests 179/179); skipped `claude/npm-package-check-cf8fd4` (one stale 2026-11-10 STATUS note about publishing npm 0.5.0, superseded by v0.9.1).
- 2026-11-22: Consolidation pass: merged 2 finished branches into main, saved uncommitted work on wip/*-2026-11-22 branches, refreshed the code graph and added/migrated GLOSSARY.md.

- 2026-11-13: Graphify overlay (branch `feat/wool-mode`, not released). Graphify is mandatory and
  never copied per project: `workflow.py graph` builds code-only with the global CLI, keeps the heavy
  graph in `~/.graphify/projects/<project>/<workspace>/` (`graphify-out/` = gitignored symlink),
  commits only `docs/map/MAP.md` (+ `labels.json`). SessionStart refreshes in the background when
  stale. Workspace vs project: `.engineering-workflow-workspace.json` via `workflow.py workspace --of`.
  Building and area naming hand off to AO MiMo workers (`graph --handoff <ao-project> --spawn`).

- 2026-11-13: Wool mode (`install --wool`, branch `feat/wool-mode`, not released). Completion
  verification and docs upkeep (docs-health, glossary/ADR) become optional, run only
  when asked. Graphify stays mandatory. Opt-in; the default stays strict. Integrity, Guard, TDD and review gates unchanged.

- 2026-11-19: `engineering-workflow` is a workspace of the Ares project
  (`workflow.py workspace --of Ares`); it moved under `~/Projects/Ares/`.
- 2026-11-11: v0.9.1, the build-slots test checks overlap, not wall-clock time.
  `test_more_build_slots_let_gates_run_together` allowed 1.9 s for two parallel 1 s gates. On a
  busy Mac (load average 8 to 31) it took 2.0 to 2.9 s in 9 of 10 runs, passed in CI, and
  stopped `ew-workflow-update v0.9.0` at its test step. A diagnostic run showed both gates start
  and end together; the time went to process start-up. The test now reads the gate run log and
  expects start, start, end, end. It fails with one build slot and passes under the same load.
  Test-only change; `factory.py` is untouched. v0.9.0 stays tagged but was never installed.
- 2026-11-11: `ew-fable`, a Fable 5.2 adapter skill (v0.9.0). Source: Matt Shumer's video
  "You're Prompting Fable 5.2 Wrong" (2026-11-11), one practitioner's report, recorded in
  SOURCES.md and labelled in the skill as unmeasured here. It covers the shape of the work (one
  thread first, parallel agents share nothing), how to write a brief for a Fable agent (exact
  words, a shown reference, done as a proof, "you own this"), steering (look early, remove
  ceremony, find bottlenecks) and the gauntlet loop: ew-hill-climb with a blind judge for goals
  a program can't score, restarted in a fresh context when it stalls. It does not change
  core's model choice, review budgets or permissions, and the gauntlet loop is interactive
  only (the factory climb still needs a command metric). The Claude adapter loads it when the
  session model or a delegated agent is Fable 5.2; other adapters are unchanged.
- 2026-11-10: R4, gate the merged tree (v0.8.0). Before a ticket (or the climb) merges, `tick`
  merges the integration tip into the ticket branch, in the ticket's own worktree, and gates
  that; the `--no-ff` merge into the integration branch then has the gated tree. A conflict is
  found there, before the gate is paid for. This replaces the Idea Shelf's "post-merge verifier
  on the integration tip". The ticket branch gains a merge commit made by the factory.
  A worktree left off its claim branch is refused, a join that fails without a conflict says
  so, and a ticket whose integration branch moved during the gate goes back to needs-you
  (`approve` gates the new tip) instead of merging ungated.
- 2026-11-10: R5, the final review is supervised (v0.7.0). It is ledger entry `review` on
  `factory/<feature>-review` with its own worktree at the integration tip on both runners (it
  used to run unsupervised in the integration checkout on Orca), so liveness, caps, Guard and
  requeue apply. It merges nothing; branch and worktree are dropped when it reports. `approved`
  = nothing needs you; `blocked` parks it, then `factory approve review` accepts the findings
  or `factory requeue review` re-reviews at the new tip. The factory now stays `running` until
  the review is in and only then pauses or starts the next queued feature (it used to do both
  at dispatch). A failed review launch parks the review instead of pausing the factory.
  `approve review` works only after the reviewer reported findings. A factory an older version
  left at "dispatched" counts as reviewed. Orca ledger entries are now valid only for the
  ticket's own worktree path (a tampered entry could get a sibling's worktree removed).
- 2026-11-10: R6, the factory scores the climb (v0.6.0). `climb.md` must carry a backticked
  metric command, a direction (`lower|higher is better`, or a target starting `<=` / `>=`) and
  a `**Harness:**` line (paths, or `none`); `install` and `queue` refuse it otherwise. `tick`
  runs the metric in a throwaway checkout of committed code, never the worker's tree, and never
  trusts the ledger's baseline: at the integration tip before the worker starts, then before
  merging at the climb's merge-base and at its tip. No gain or a changed harness path parks the
  climb; `approve` overrides. One run per measurement (no median yet). The log moves to
  `hill-climb/<feature>/log.md`, and the unattended climb uses no parallel worktrees.
  Not built from R6: climb-specific turn and time caps (no live climb has capped yet).
- 2026-11-10: Review fixes R2 and R3, released as v0.5.0. `factory report` waits at most 1 s
  for the tick lock; when a tick holds it (through a merge gate, say) the report goes to
  `reports/<ticket>.json` in the factory state dir and the next lock holder files it. Reconcile
  leaves a working ticket alone while its report file waits. `daily_ticket_cap` now counts
  every start of the UTC day across queued features (`carried_starts` in `state.json`).
- 2026-11-04: New `ew-hill-climb` skill. The factory runs it once per feature after every
  ticket merges, when the feature has an approved `.scratch/<feature>/climb.md`. The climb is
  ledger entry `climb` on `factory/<feature>-climb`, gated and merged like a ticket, and the
  final review waits for it. `factory queue <feature>` continues into the next approved
  feature after the final review is dispatched (same integration branch, archived ledger)
  instead of pausing, and pings you with `BUILT:` on each ticket that feature merges.
  Tested with the fake Orca only; no live Orca or AO run yet. Climbs share
  `max_minutes`/`max_turns` with tickets.
- 2026-10-31: Factory gets `--runner ao` (Agent Orchestrator) beside Orca, default still `orca`.
  AO owns ticket worktrees (`ao spawn --branch` on the claim branch, then the brief via `ao send`
  once the marker is written); a launchd job runs `precheck && tick` hourly (no agent session);
  NEEDS YOU goes by `ao send` to the project's AO orchestrator, reused or spawned, which only relays.
  AO handles are `ao:<session>`, so Orca ledgers are untouched. Dry run on Chazak (2 tickets):
  both merged, final review ran on `factory/<feature>-final-review`, relay answered, uninstall
  removed the heartbeat. Found and fixed: brief said `main` (now default branch); AO workers
  can't use subagents, so the reviewer pass may run inline; AO's PR workflow is ruled out in the brief.
- 2026-10-30: v0.3.1 fixes the first real factory run (Herculean, Iolaus-columns): real Orca `agent launch` replies `{outcome: {handle}}` with no `launch` wrapper, so every launch started the worker, then the tick crashed with `KeyError: 'launch'` and recorded no handle. `launch_worker` now reads `outcome` at the top and still accepts the old wrapped shape; the fake orca replies in the real shape.
- 2026-10-29: Publish "Ares Workflow" publicly on npmjs.com as `ares-workflow`, so anyone
  can `npx ares-workflow` with no token (overrides the GitHub Packages choice below).
  The package's code and docs become public; the GitHub repos stay private.
- 2026-10-29: Publish "Ares Workflow" privately on GitHub Packages as
  `@jasonjosephit/ares-workflow` (repos are private; public npm would expose the code).
  `package.json` + `bin/ares-workflow.js` (node wrapper running `python3 workflow.py`)
  are in; tarball install, verify and user install tested locally. Ships with the current release (0.5.0); not yet published.
  `engineering-workflow` on public npm belongs to an unrelated package.
- 2026-10-29: PR #6 merged to main (merge commit c398dd6) at your request.
- 2026-10-29: At the turn cap the hook lets exactly one command through: the worker's
  own `workflow.py factory report <NN> blocked` (no shell operators), so a capped ticket
  lands in needs-you with the worker's reason; every other tool call stays refused.
  `build/factory-mode` lands by push + PR against main (your choice); nothing merges
  to main until you approve the PR.
- 2026-10-29: Final-review fixes for factory mode: tick and approve gate with the
  integration branch's `gates.sh`, never the ticket's; a ticket that changes workflow
  control files (`.engineering-workflow/`, `.claude/`, `CLAUDE.md`, `AGENTS.md`, the
  feature's tickets, ...) is held for approval; hooks inside factory worktrees never
  yield to a project pin found there and fail closed instead of hanging; person-only
  commands are refused from ticket worktrees; uninstall stops workers and archives the
  ledger; `precheck` wakes tick whenever a ticket is working, even when paused, so caps
  keep running; `report`/heartbeat ticks run detached so a Bash timeout can't kill a
  merge. README states that Guard is not a sandbox in bypass mode.
- 2026-10-29: The factory's final review runs only when the whole feature is done:
  nothing ready, working or approved, and nothing waiting on you (needs-you, capped,
  interrupted). Until then a running factory idles at no cost; `precheck` wakes it
  when the review becomes due (e.g. after the last `factory approve`). This tightens
  the spec's "nothing ready, working or approved" so a held high-radius ticket is
  never reviewed before it merges.
- 2026-10-29: Factory turn counts and the "permission needed" flag live in a small file
  in each ticket worktree (`.engineering-workflow-state/factory-turns.json`), not in
  `ledger.json`, so hooks never wait on the tick lock while a pre-merge gate runs;
  `tick` copies the count into the ledger. A relaunched (requeued) ticket starts with
  its turn count reset.
- 2026-10-29: The factory's final review writes its findings to
  `.engineering-workflow-state/factory/final-review.md` (agents writing ledger JSON is
  fragile); `factory status` points at that file and the integration card gets a
  `NEEDS YOU: final review ready` comment. `factory uninstall` removes the heartbeat and
  `state.json` only, keeping the ledger, worktrees and branches.
- 2026-10-29: `factory approve` merges only a held ticket, one whose worker reported
  approved (held for high blast radius, failed gate re-run, merge conflict or
  uncommitted changes). Blocked, permission-needed, bypass-stopped and launch-failed
  tickets are refused with "requeue it instead".
- 2026-10-29: Ticket 07 (caps) now waits for 04 as well as 05+06: one generic
  `factory requeue` (needs-you, capped or interrupted → ready, keeping branch and
  worktree) lives in ticket 04, so 07 needs it. The "requeue an interrupted ticket"
  test moves from 05 to 07.
- 2026-10-29: Factory build details fixed for ticket 02 onward: gate script is
  `.engineering-workflow/gates.sh` (from the design doc); factory state and ticket
  worktrees live under `.engineering-workflow-state/factory/` (worktrees in
  `worktrees/<feature>-<NN>`); install ignores the state dir through
  `.git/info/exclude`, not `.gitignore`, so the integration checkout stays clean for
  merges; `state.json` also records `integration_checkout`. Workers launch without
  `--model`; only the heartbeat uses `--model sonnet`.
- 2026-10-29: Orca spike done (ticket 01): Orca launches Claude with
  `--dangerously-skip-permissions` by default and the factory can't change that.
  Bypass becomes an opt-in: `factory install --allow-bypass`. Without it, `tick`
  detects a bypass-launched worker, stops it, sends the ticket to needs-you and pauses.
  In ticket worktrees, Guard `ask` becomes `deny` + needs-you ("permission needed")
  so no worker waits on a prompt. Heartbeat uses `--model sonnet` (haiku hit an API
  400). Spec, tickets 02 and 07 updated.
- 2026-10-29: `factory set` is back in the factory spec and ticket 08 (overrides the
  ponytail cut below): it changes concurrency, build slots, caps and the pile limit,
  rejecting unknown settings and invalid values. The other three cuts stand.
- 2026-10-29: Ponytail (full) governs all factory-mode and skill-routing work until
  v0.4.0 is pushed: reuse what exists, stdlib first, shortest working diff, cut
  speculative commands.
- 2026-10-29: Ponytail cuts to both specs: no `factory set` (edit the factory
  `state.json` by hand; `tick` validates it), no `digest.md` (`factory status`
  summarises the last wave from the ledger), no `addon list` (the session report
  shows add-ons), no `pack list` (the packs file and project links show it). Factory
  ticket 08 updated to match.
- 2026-10-28: Skill routing spec written (`.scratch/skill-routing/spec.md`,
  ready-for-agent), release v0.4.0. Settled: add-ons fetched by git tag and pinned by
  tag + commit + file hashes, verified at session start (tampered = reported, not
  trusted); Claude-only add-ons skipped on other platforms with a report; packs are
  defined in user config, never in the repo; new `ticket start|update|done` command
  writes format-1 state files that ew-flightdeck reads, shared by SDD and factory;
  `docs --decline-graph` remembers a "no" to the graph offer. Test seam: the
  `workflow.py` CLI with fake add-on git repos and a temp HOME.
- 2026-10-28: Factory mode split into 10 tickets under `.scratch/factory-mode/issues/`:
  01 Orca spike (manual), 02 tracer, 03 order/limits, 04 risk/needs-you, 05 modes,
  06 build queue, 07 caps (high radius: Guard hook path), 08 back-pressure/reporting,
  09 final review/brief/install offer, 10 release v0.3.0.
- 2026-10-28: Factory spec written (`.scratch/factory-mode/spec.md`, ready-for-agent).
  Changes from the design draft: state lives in `.engineering-workflow-state/factory/`;
  ticket worktrees come from `git worktree add` on the claimed branch, then
  `orca agent launch`; the turn hook finds its ticket via a marker file in the
  worktree, not an env var; needs-you is the Orca card (`in-review`, `NEEDS YOU:`
  comment, unread dot), not orchestration gates; a ticket without a blast radius is
  treated as high; v1 reads tickets only from the local `.scratch/` tracker. Added
  `factory approve` and `factory requeue` for clearing the pile. Test seam: the
  `workflow.py` CLI as a subprocess with a fake `orca` on PATH.
- 2026-10-28: Build queue in v1: workers and `tick` run `gates.sh` only through
  `workflow.py factory gate`, which holds one of `build_slots` (default 1) lock-file
  slots (`fcntl.flock`). Queue wait is logged per ticket and excluded from
  `max_minutes`. Each worker reports one `--slowed-by` line; the cycle digest shows
  them next to total queue wait.
- 2026-10-28: Factory loop is owned by code (from Super Simple Software Factory):
  `workflow.py factory tick` (Python, idempotent, lock file) does sequencing, caps,
  merges and mode changes. The LLM controller is dropped; `ew-factory` becomes the
  one-ticket worker brief; the hourly heartbeat agent only runs `tick` on a cheap
  model. Workers end with `factory report`, which runs `tick`.
- 2026-10-28: Branch claims (from addyosmani/factory): `tick` claims a ticket by
  creating `factory/<ticket-id>`; an existing branch means claimed. With a remote,
  first push wins.
- 2026-10-28: Gate script (from addyosmani/factory): per-project
  `.engineering-workflow/gates.sh` ending in `GATES: PASS|FAIL <checks>`; a missing
  required check is a FAIL; `tick` re-runs it before merging. The reviewer also proves
  the new test fails without the change.
- 2026-10-28: Review-pile back-pressure (from addyosmani/factory): `stop_if_waiting`
  (default 5) counts gates, high-radius approvals and capped tickets; at the cap `tick`
  starts no new tickets until the pile is cleared.
- 2026-10-28: Factory mode and skill routing are one plan: the factory's final review
  is multi-model-review (it always runs on Orca), its workers use the routed skills,
  and its hooks write the same ticket state files `ew-flightdeck` reads. Both designs
  merged to main together.
- 2026-10-28: design-genius (`JasonJosephIT/design-genius`) is an EW add-on and the
  one global design skill; it replaces frontend-team, which is removed. EW routes any
  spec or ticket that changes UI to `design-director`, and runs its `critique` at
  branch review when UI changed. Design asks outside tickets stay user-prompted.
- 2026-10-28: Add-ons install via `workflow.py addon install|list|remove`, pinned and
  verified like EW skills. Domain packs link into one project via `workflow.py pack add`
  (`web-design`, `output-engine`, `personal`).
- 2026-10-28: With Orca available, multi-model-review replaces ew-matt-code-review +
  ew-ponytail-review at branch review. Its repo is private
  (`JasonJosephIT/multi-model-review`).
- 2026-10-28: The dashboard is a fork of FlightDeck (`ew-flightdeck` add-on). Panels:
  main, architect, tickets, last prompt. Tickets come from per-ticket state files that
  EW hooks write; factory mode uses the same files.
- 2026-10-28: Skill routing (`docs/skill-routing.md`, branch `feature/skill-routing`)
  ships right after factory mode, not before it.
- 2026-10-28: EW routes to graphify, multi-model-review and codebase-explainer only
  when installed, and gets an install endpoint for them as EW add-ons.
- 2026-10-28: multi-model-review gets its own versioned repo. With Orca available it
  runs at every branch review; without Orca it runs only when the user asks.
- 2026-10-28: EW offers to build a graph in an engineering repo that has none.
- 2026-10-28: Only frontend-team, graphify and watch-lite/plus stay global; every other
  non-EW skill becomes a domain pack.
- 2026-10-28: FlightDeck gets a full EW revamp: keep the main (context/cost) and
  architect panels; replace agents and gate with the tickets in progress (across
  sessions); drop the session log but keep "last prompt" time.
- 2026-10-28: Per-ticket turn cap: 100 agent turns (counted by the workflow's
  PostToolUse hook via `EW_FACTORY_TICKET`) plus a 90-minute wall-clock backstop
  (`worker-stop`). A capped ticket goes to Needs-Human with a "what factory change
  prevents this?" note for the Idea Shelf.
- 2026-10-28: Tickets carry `blast_radius: low | medium | high`, set by `/to-tickets`
  and approved with the tickets. v1: `high` needs human approval before merging into
  the integration branch; v3 auto-merge reads the same field.
- 2026-10-27: Factory mode keeps the planning front half unchanged (grill / Wayfinder →
  to-spec → to-tickets); the install offer comes after tickets are approved.
- 2026-10-27: Runs on Orca: one hourly `orca automations` heartbeat with a precheck
  (`workflow.py factory precheck`) so empty or paused runs cost nothing.
- 2026-10-27: Pause has two kinds: drain (no new tickets; in-flight tickets finish, then
  pause) and stop (`pause --now`, interrupt mid-ticket; worktrees stay, ledger marks
  `interrupted`, next cycle resumes).
- 2026-10-27: Default concurrency is 3 tickets.
- 2026-10-27: Lives in this repo as a new `ew-factory` skill plus a `workflow.py factory`
  subcommand, released as v0.3.0.
- 2026-10-27: One cycle = one wave (every ticket ready at that moment), then pause.
  Default kept; not yet confirmed.
- 2026-10-27: Code lands on the integration branch only; the factory never merges to
  main, deploys, publishes issues or uses bypass permissions.

## Open items / waiting on

- `factory gate` (run by workers) still takes the tick lock after its run to record times, so
  it can wait behind a tick; with `build_slots 1` it already waits for the slot, so no change yet.
- Unverified on real Orca: `terminal read` output shape (bypass check now fails
  closed if it can't read), and that `terminal show` reports `connected: false` only
  for dead workers.
- Untested paths: git timeouts on worktree add/merge/remove; requeue of a leftover
  claim whose branch is gone. A claim rejected by another host's push retries each tick.
- Follow-up: `factory.state_dir` trusts the `state_dir` in a worktree's marker file,
  which the worker can rewrite; derive it from the worktree's location instead.
- Guard is not a sandbox in bypass mode: a worker can edit its own counters/marker or
  any reachable file; the time cap and the control-file merge hold are the backstops.

## Idea Shelf

- v2: post-merge verifier on the integration tip; stale-ticket requeue; CI shepherd for
  the integration → main PR.
- v3: operate stations (incident-response, perf watch); feedback → draft tickets for
  human approval; risk-tiered auto-merge to main.
- Cross-project Needs-you queue across every factory on one Orca host.
- From theSeniorDev's software-factory video (watched 2026-10-28):
  - Deterministic quality gates fed back to the implementer: lint, types, duplication,
    cyclomatic complexity, dead code.
  - Before/after screenshots and videos per ticket, using Orca's built-in browser.
  - Smoke-test subset on every merge, plus a QA agent that only knows the user and
    the feature.
  - Intake agents: triage from Sentry/Slack, refinement with repro evidence, prioritizer.
  - Anonymized, production-shaped seed data so agents can reproduce bugs.
  - Monthly bug-cluster review of closed tickets to find architecture problems.
  - Docs/changelog agent; strip issue-reference comments agents leave in code.
  - Not adopting: his "TDD is a waste of tokens" stance; the workflow keeps TDD at
    public seams.
- From Theo's "How To Give Claude Unlimited Usage" (watched 2026-10-28):
  - Remote build compute when queue wait grows: Orca SSH hosts first, then disposable
    VMs (he uses a service the captions call "boat.dev"; unverified).
  - Snapshot a warm, built checkout so workers skip full setup.
  - Goal tickets that climb a measurable target ("2x faster, all checks pass"). Built
    2026-11-04 as the per-feature climb (`climb.md`, ew-hill-climb).
  - AI judge panel comparing screenshots for goals with no code check.
