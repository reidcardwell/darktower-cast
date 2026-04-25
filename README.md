# Dark Tower Cast

> Wave-based parallel agent orchestration for multi-phase development plans in [Claude Code](https://www.anthropic.com/claude-code).

**This is a read-only showcase repository.** It documents the architecture and design of the `/cast` workflow — a system that takes a markdown plan file, computes an execution DAG, and spawns isolated Claude Code sub-agents in parallel git worktrees to build each phase, review, and open PRs. No installer, no runtime, no hooks. Just the story, the code, and enough of the scaffolding to read.

---

## See It In Production

[![Live metrics from /cast pipeline runs — 56 plans executed, 177 phases completed, 708 tasks shipped across 5 production projects.](assets/scrying-glass.png)](https://reidcardwell.ai/scrying)

📊 **Live dashboard:** **[reidcardwell.ai/scrying](https://reidcardwell.ai/scrying)** — auto-updating metrics from real `/cast` runs across 5 production projects. Every plan, phase, and task on that page was orchestrated by the workflow described below.

---

## What It Does

You hand `/cast` a markdown plan file annotated with phase dependencies:

```markdown
## Phase 2: Backend API
**Depends on:** Phase 1

- [ ] 2.1 Implement posts CRUD endpoints...
- [ ] 2.2 Implement JWT authentication...
```

It:

1. **Parses** the plan into a dependency DAG.
2. **Groups** phases into execution waves — phases with no unsatisfied dependencies run concurrently.
3. **Spawns** a sub-agent per phase, each in its own `git worktree`, with a tightly-scoped prompt.
4. **Watches** each teammate through a structured result protocol (`PHASE_COMPLETE` / `PHASE_FAILED` / `TASK_COMPLETE`).
5. **Opens** a PR per phase, invokes code review, optionally auto-fixes qualifying issues.
6. **Merges** phase PRs into a plan branch, reconciling conflicts per wave.
7. **Opens** a final summary PR targeting the base branch for human review.

Each task within a phase gets its own commit. Each phase gets its own PR. Each wave runs concurrently without branches stepping on each other.

---

## The Core Idea

Conventional multi-agent orchestration runs agents in the same workspace and coordinates them with locks, queues, or turn-taking. That works, but it serializes concurrency and makes recovery painful.

`/cast` takes a different tack: **isolation by worktree**. Git worktrees give each agent a parallel checkout of the same repository, on its own branch, at the same commit. Agents never see each other's in-flight work. Merges happen at phase boundaries, not mid-execution. Crash recovery is free — a failed worktree is just a dirty directory, and a deterministic driver script tracks phase-level progress in a JSON file.

The execution model:

```
Plan File (markdown)
        │
        ▼
  ┌─────────────┐
  │   Driver    │  parses DAG → computes waves → emits JSON contracts
  │   (Python)  │
  └─────┬───────┘
        │
        ▼
  ┌──────────────────────────────────────────────────┐
  │                  Wave Scheduler                  │
  │                                                  │
  │   For each wave:                                 │
  │     spawn 1..N teammates in worktrees            │
  │     collect results via structured messages      │
  │     merge successful PRs into plan branch        │
  │     clean up worktrees                           │
  │     if failures: retry or abort                  │
  └──────────────────────────────────────────────────┘
```

---

## How a Plan Becomes Execution

Walk through [`examples/BuildABlogTodo.md`](examples/BuildABlogTodo.md):

```
Phase 1: Foundation       (no dependencies)
     │
     ├─────────────┐
     ▼             ▼
Phase 2: API    Phase 3: Frontend
     │             │
     └─────┬───────┘
           ▼
Phase 4: Integration & Deploy
```

The driver produces three waves:

| Wave | Phases | Why |
|------|--------|-----|
| 1 | `[1]` | Nothing blocks Phase 1. |
| 2 | `[2, 3]` | Both depend only on Phase 1, which is complete. Run concurrently. |
| 3 | `[4]` | Depends on Phase 2 *and* Phase 3. |

Each teammate receives a prompt containing **only** its own phase content — the plan file is scoped down before spawning. Inside its worktree, the teammate runs a condensed inline copy of the [`dophase`](commands/dophase.md) pipeline: fetch tasks, execute them one at a time, commit per task, open a PR, invoke code review, emit a `PHASE_COMPLETE` message back to the lead.

The lead parses that message (see the `parse_teammate_result` helper at the top of [`commands/cast.md`](commands/cast.md)), merges the PR into the plan branch, cleans up the worktree, and moves on. At the end, a final summary PR is opened from the plan branch to `dev` (the project's integration branch) — never auto-merged. Humans merge.

---

## The Key Files

### [`commands/cast.md`](commands/cast.md)

The top-level command. Reads like a script: argument parsing, resume detection, wave loop, result collection, retry logic, completion workflow, abort handler. The `parse_teammate_result` helper at the top defines the structured message contract between lead and teammates.

### [`commands/dophase.md`](commands/dophase.md)

The per-phase pipeline — 8 stages from vault validation through argument parsing, preflight, task loop, PR creation, code review, auto-fix, and summary. Cast teammates run a condensed inline copy of Phases 3–7 inside their worktrees.

### [`scripts/doplan_driver.py`](scripts/doplan_driver.py)

The deterministic Python orchestration driver. Exposes a small CLI of subcommands (`setup`, `init-progress`, `spawn-wave`, `record-result`, `merge-wave`, `cleanup-wave`, `update-plan`, `complete`, `cleanup-phase-prs`) that the command file invokes via `Bash`. All state transitions happen here — JSON in, JSON out. Keeping orchestration in Python (not prose-inside-a-prompt) makes it testable, diffable, and crash-recoverable.

### [`agents/`](agents/)

Single-purpose sub-agents invoked by the pipeline:

| Agent | Role |
|-------|------|
| `task-executor.md` | Implements code for one task. Never runs tests. Emits a `COMMIT` hash. |
| `tester.md` | Runs tests. Nothing else. |
| `pr-creator.md` | Opens a PR against the right base branch. |
| `code-reviewer.md` | Reviews the PR; posts structured comments with markers for auto-fix. |
| `phase-getter.md` | Extracts one phase's content from a plan file. |
| `task-getter.md` | Extracts one task's content from a plan file. |
| `dophase-preflight.md` | Branch safety, feature branch creation, metadata setup. |
| `plan-updater.md` | Stamps completion annotations and commit hashes into the plan. |
| `git-flow-automator.md` | Stage → commit → push, with conventional commit messages. |
| `vault-validator.md` | Confirms the Obsidian vault is reachable before a run begins. |

Strict separation of concerns: the executor never tests, the tester never commits, the reviewer never fixes. Each agent is a narrow tool with a predictable contract.

### [`docs/parallel-task-orchestration.md`](docs/parallel-task-orchestration.md)

Design deep-dive on the worktree concurrency model — why worktrees, wave computation, conflict reconciliation, crash recovery, abort semantics.

### [`docs/obsidian-integration.md`](docs/obsidian-integration.md)

How plan files live in Obsidian and how agents read/write them via MCP. Short; mostly a pointer.

### [`examples/BuildABlogTodo.md`](examples/BuildABlogTodo.md)

A fictional four-phase plan demonstrating the DAG annotations Cast consumes. The phase dependencies are deliberately shaped to produce a non-trivial wave structure.

---

## Design Notes

**Why git worktrees?** Worktrees give you N parallel checkouts of the same repo at zero overhead. Each agent gets isolation without cloning. Conflicts are deferred to merge time, where they're a known problem with known tools.

**Why a deterministic driver?** Orchestration logic that lives in a prompt is hard to test, hard to diff, and hard to recover when a run crashes mid-wave. Moving state transitions into `doplan_driver.py` means every state transition has a pre-condition, a post-condition, and a test suite. The command file (`cast.md`) is left to do what prompts are good at — orchestration glue.

**Why phase-level PRs?** Phases are the largest unit of work that's still reviewable by a human in one sitting. Committing per task gives you granular history; opening a PR per phase gives you reviewable chunks. The final summary PR is the only one targeting the default branch, and it's never auto-merged.

**Why never auto-merge to default branches?** Because auto-merge plus agents plus a large plan is exactly how you lose a weekend of work to a subtle bug that passed all checks. Merging is a human call.

**Why JSON between driver and command?** Prompt output is prose. Prose is ambiguous. JSON is a contract. The driver always emits structured JSON; the command always parses it. Keeps the prompt/code boundary crisp.

---

## Prior Art & Inspiration

- **[Claude Code](https://www.anthropic.com/claude-code)** — the agent framework this is built on. Sub-agents, slash commands, `Task` tool spawning, MCP integrations.
- **[Anthropic's Model Context Protocol](https://modelcontextprotocol.io/)** — the tool-use spec that makes the Obsidian plan vault readable by agents.
- **Build-system DAG schedulers** (Bazel, Buck, Nx, Turborepo) — the wave-computation logic is a direct borrow from topological scheduling in build tools.
- **git-worktree** — added to git in 2.5 (2015), woefully underused. This project leans on it hard.

---

## What This Repo Is Not

- **Not runnable.** The command files reference paths like `.claude/scripts/doplan_driver.py` as they appear in a live Claude Code deployment — those paths are flattened here for readability. You can't `git clone` this and run it.
- **Not a framework.** The full production framework (hooks, installer, learning system, Obsidian sync, multi-project registration) is out of scope. What's here is the `/cast` workflow and the minimum supporting cast of agents.
- **Not maintained for external use.** Issues and PRs may be ignored; this is a snapshot for reference.

But you _can_ see it run — the [Scrying Glass dashboard](https://reidcardwell.ai/scrying) reflects live metrics from the production version of this pipeline.

---

## License

[MIT](LICENSE).
