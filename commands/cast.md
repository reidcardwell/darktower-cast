---
color: magenta
model: sonnet
---

# Cast the Spell

Execute all phases of a development plan with automated orchestration, PR management, and progress tracking. Runs concurrently by default using wave-based parallel worktrees.

**Usage:** `/cast <plan-name> [--voice] [--start-phase N] [--teammate-model <model>] [--sequential]`

**Flags:**
- `--voice` — Enable TTS audio notifications (default: off)
- `--start-phase N` — Start from phase N (default: auto-detect or 1)
- `--teammate-model <model>` — Model for teammates: `sonnet` (default), `opus`, `haiku`
- `--sequential` — Force sequential execution (default: concurrent wave-based)

**Concurrent mode requires** `DARKTOWER_HOME` env var. Plans need `**Depends on:**` annotations per phase.

---

## parse_teammate_result() Helper

```python
def parse_teammate_result(message: str) -> dict:
    """
    Parse teammate result message into structured data.
    Returns dict with 'type' key and type-specific fields.
    """
    import re
    try:
        if message.startswith("PHASE_COMPLETE"):
            pr_number_match = re.search(r'\*\*Pull Request:\*\* #(\d+)', message)
            pr_number = int(pr_number_match.group(1)) if pr_number_match else None
            pr_url_match = re.search(r'\*\*URL:\*\* (https://[^\s]+)', message)
            pr_url = pr_url_match.group(1) if pr_url_match else None
            completed_tasks = 0
            total_tasks = 0
            tasks_match = re.search(r'\*\*Tasks Completed:\*\* (\d+)/(\d+)', message)
            if tasks_match:
                completed_tasks = int(tasks_match.group(1))
                total_tasks = int(tasks_match.group(2))
            merged_match = re.search(r'\*\*Merge Status:\*\* (Merged|Awaiting review)', message)
            merged = merged_match.group(1) == "Merged" if merged_match else False
            return {
                "type": "complete",
                "pr_number": pr_number,
                "pr_url": pr_url,
                "tasks": f"{completed_tasks}/{total_tasks}",
                "completed_tasks": completed_tasks,
                "total_tasks": total_tasks,
                "merged": merged
            }
        elif message.startswith("PHASE_FAILED"):
            failed_task_match = re.search(r'\*\*Failed Task:\*\* ([\d.]+)', message)
            failed_task = failed_task_match.group(1) if failed_task_match else None
            error_match = re.search(r'\*\*Error:\*\* (.+?)(?:\n|$)', message)
            error = error_match.group(1) if error_match else None
            completed_count = 0
            total_count = 0
            tasks_match = re.search(r'\*\*Tasks Completed:\*\* (\d+)/(\d+)', message)
            if tasks_match:
                completed_count = int(tasks_match.group(1))
                total_count = int(tasks_match.group(2))
            return {
                "type": "failed",
                "failed_task": failed_task,
                "error": error,
                "completed_tasks": completed_count,
                "total_tasks": total_count
            }
        elif message.startswith("TASK_COMPLETE"):
            plan_file_match = re.search(r'\*\*Plan File:\*\* (.+)', message)
            task_id_match = re.search(r'\*\*Task:\*\* ([\d.]+)', message)
            summary_match = re.search(r'\*\*Summary:\*\* (.+?)(?:\n|$)', message)
            commit_id_match = re.search(r'\*\*Commit:\*\* ([a-f0-9]+)', message)
            vault_path_match = re.search(r'\*\*Vault Path:\*\* (.+)', message)
            return {
                "type": "task_complete",
                "plan_file": plan_file_match.group(1) if plan_file_match else None,
                "task_id": task_id_match.group(1) if task_id_match else None,
                "summary": summary_match.group(1) if summary_match else None,
                "commit_id": commit_id_match.group(1) if commit_id_match else None,
                "vault_path": vault_path_match.group(1) if vault_path_match else None
            }
        else:
            return {
                "type": "failed",
                "failed_task": "unknown",
                "error": "Received unparseable result message from teammate",
                "completed_tasks": 0,
                "total_tasks": 0,
                "raw_message": message
            }
    except Exception as e:
        return {
            "type": "failed",
            "failed_task": "unknown",
            "error": f"Error parsing teammate result: {str(e)}",
            "completed_tasks": 0,
            "total_tasks": 0,
            "raw_message": message
        }
```

---

## Step 1: Setup

Run the driver setup subcommand to parse arguments, resolve the plan file, compute execution waves, and detect resume state:

```bash
uv run .claude/scripts/doplan_driver.py setup $ARGUMENTS
```

Parse the JSON response. Key fields:

```python
setup = json.loads(setup_output)

plan_file       = setup['plan_file']          # e.g., "CustomerTodo.md"
plan_name       = setup['plan_name']          # e.g., "customer"
plan_branch     = setup['plan_branch']        # e.g., "feat/customer"
vault_path      = setup['vault_path']         # Obsidian vault path
plan_path       = setup['plan_path']          # e.g., "Efforts/.../Plans/CustomerTodo.md"
total_phases    = setup['total_phases']
phases          = setup['phases']             # [{number, title, depends_on, task_ids}, ...]
execution_waves = setup['execution_waves']    # [[1], [2, 3], [4]] for concurrent; [[1],[2],[3],[4]] for sequential
phase_content   = setup['phase_content']      # {str(num): content_text, ...}
concurrent_mode = setup['concurrent_mode']
voice_mode      = setup['voice_mode']
teammate_model  = setup['teammate_model']
team_name       = setup['team_name']          # e.g., "doplan-customer"
start_phase     = setup['start_phase']
resume          = setup['resume']             # {has_progress, same_plan, completed_phases, first_incomplete, merge_pending}
```

If `setup.get('darktower_home_warning')` exists, display it (concurrent mode fell back to sequential).

---

## Step 2: Resume Detection & Progress Init

### Resume Prompt

**If `resume['has_progress']` and `resume['same_plan']`:**

Use AskUserQuestion to prompt:
```
Progress file found for this plan: {plan_file}

Completed phases: {len(resume['completed_phases'])} / {total_phases}
First incomplete: Phase {resume['first_incomplete']}

Options:
1. Resume - Continue from last incomplete phase
2. Start fresh - Delete progress and restart
3. Abort - Cancel execution

Your choice?
```

- **Resume**: Set `start_from = resume['first_incomplete']`. Handle any `resume['merge_pending']` phases by checking PR merge status with `gh pr view {pr_number} --json merged`. If merged, sync plan branch. If not merged, HALT with instructions.
- **Start fresh**: Pass `--fresh` to init-progress.
- **Abort**: HALT.

**If `resume['has_progress']` and NOT `resume['same_plan']`:**

Prompt user: different plan progress exists. Continue (overwrite) or Abort.

### Initialize Progress

```bash
uv run .claude/scripts/doplan_driver.py init-progress \
    --plan-file "{plan_file}" \
    --plan-branch "{plan_branch}" \
    --total-phases {total_phases} \
    --team-name "{team_name}" \
    --teammate-model "{teammate_model}" \
    --execution-mode {"concurrent" if concurrent_mode else "sequential"} \
    {--fresh if user chose "Start fresh" or new plan}
```

Parse JSON response. Capture `plan_started_at` from response for metrics.

```python
init_result = json.loads(init_output)
plan_started_at = init_result['started_at']
progress_data = init_result['progress']  # Full progress file content (for validation & abort handler)
metrics_file = init_result.get('metrics_file', '')  # May be empty/missing for backward compat — metrics_push.py will fall back to scatter files
```

---

## Step 3: Preflight — Plan Branch

**Step 3.1: Validate Current Branch**

```bash
current_branch=$(git rev-parse --abbrev-ref HEAD)
```

If not on `dev` or `feat/{plan_name}`:
- Warn and prompt user to continue or abort.

**Step 3.2: Handle Uncommitted Changes**

```bash
git status --porcelain
```

If changes exist, commit or stash them before proceeding.

**Step 3.3: Plan Branch Handling**

Check if `feat/{plan_name}` exists locally or remotely:
```bash
git branch --list "feat/{plan_name}"
git ls-remote --heads origin "feat/{plan_name}"
```

- **Exists**: Checkout and pull. If resuming with `--start-phase`, use existing branch.
- **Doesn't exist**: Create from dev: `git checkout -b feat/{plan_name} dev` and push.

**Step 3.4: Initialize Workflow Tracking**

Write `docs/ai/git.md` with plan metadata:
```markdown
# Git Workflow Metadata

**Plan File**: {plan_file}
**Plan Branch**: feat/{plan_name}
**Base Branch**: dev
**Started**: {timestamp}
**Total Phases**: {total_phases}
```

**Step 3.5: Clean Stale Scatter Files (backward compat)**

Remove any stale per-phase scatter files left over from previous runs. These files are a legacy artifact of the old harvest-timing flow; the current flow writes metrics to Obsidian directly during execution. The cleanup is retained for backward compat so old scatter files from interrupted runs do not pollute future `complete` subcommand fallback logic.

```bash
rm -f .claude/dophase-progress-phase-*.json
```

**Step 3.6: Background Context Regeneration**

Check file ages of `docs/ai/context.md`, `docs/ai/framework.md`, `docs/ai/review-checklist.md`. If any >= 24 hours old:
```
Task(subagent_type="context-generator", run_in_background=True, prompt="Force regeneration mode")
```

---

## Step 4: Team Initialization

```python
TeamCreate(team_name=team_name, description=f"Executing plan: {plan_file}")

task_ids = []
for phase in phases:
    result = TaskCreate(
        subject=f"Phase {phase['number']}: {phase['title']}",
        description=f"Execute phase {phase['number']} of {plan_file}.",
        activeForm=f"Executing Phase {phase['number']}"
    )
    task_ids.append(result['taskId'])

# Sequential dependencies only if not concurrent
if not concurrent_mode:
    for i in range(1, len(task_ids)):
        TaskUpdate(taskId=task_ids[i], addBlockedBy=[task_ids[i - 1]])
```

---

## Step 5: Phase Execution

```python
import os
MAX_ATTEMPTS = int(os.getenv('DOPHASE_MAX_RETRIES', '3'))
```

### Concurrent Mode

```python
if concurrent_mode:
    all_concurrent_failures = {}
    all_merge_conflicts = []
    all_spawned_teammates = {}
```

**For each wave** in `execution_waves`:

#### W1: Create Worktrees & Get Spawn Prompts

Write `phase_content` dict to a temp JSON file, then call spawn-wave:

```bash
uv run .claude/scripts/doplan_driver.py spawn-wave \
    --wave-phases "{','.join(str(p) for p in wave_phases)}" \
    --plan-branch "{plan_branch}" \
    --plan-file "{plan_file}" \
    --vault-path "{vault_path}" \
    --plan-path "{plan_path}" \
    --teammate-model "{teammate_model}" \
    --wave-num {wave_num} \
    --phase-content-file "{temp_file_path}"
```

Parse JSON response:
```python
spawn_result = json.loads(output)
wave_wt_paths = spawn_result['worktrees']    # {"2": "/path/to/worktree", ...}
spawn_prompts = spawn_result['prompts']       # {"2": "full prompt text", ...}
```

If spawn-wave fails, add all wave phases to `all_concurrent_failures` and `continue` to next wave.

#### W2: Spawn Teammates

```python
spawned_teammates = {}
for phase_num in wave_phases:
    phase_task_id = task_ids[phase_num - 1]
    TaskUpdate(taskId=phase_task_id, status="in_progress")

    teammate_name = f"phase-{phase_num}-executor"
    Task(
        subagent_type="general-purpose",
        team_name=team_name,
        name=teammate_name,
        model=teammate_model,
        prompt=spawn_prompts[str(phase_num)]
    )
    spawned_teammates[phase_num] = teammate_name
    all_spawned_teammates[phase_num] = teammate_name
```

#### W3: Collect Results

```python
wave_results = {}
pending = set(spawned_teammates.keys())

while pending:
    # Messages arrive automatically via SendMessage
    phase_match = re.search(r'phase-(\d+)-executor', sender_name)
    recv_phase_num = int(phase_match.group(1))
    result = parse_teammate_result(result_message)

    # Handle per-task plan updates via driver
    if result['type'] == 'task_complete':
        task_id = result.get('task_id', '?')
        Bash(command=f"""uv run .claude/scripts/doplan_driver.py update-plan \
            --plan-path "{plan_path}" \
            --task-id "{result['task_id']}" \
            --summary "{result['summary']}" \
            --commit-id "{result['commit_id']}" """)
        continue  # Wait for PHASE_COMPLETE/PHASE_FAILED

    wave_results[recv_phase_num] = result
    pending.discard(recv_phase_num)

# Reconcile unreported phases
if pending:
    for unreported in pending:
        wave_results[unreported] = {
            "type": "failed", "failed_task": "unknown",
            "error": f"Teammate did not send a result (crash or silent exit)",
            "completed_tasks": 0, "total_tasks": 0
        }
    pending.clear()
```

Separate successes from failures:
```python
wave_successes = {p: r for p, r in wave_results.items() if r['type'] == 'complete'}
wave_failures = {p: r for p, r in wave_results.items() if r['type'] != 'complete'}
all_concurrent_failures.update(wave_failures)
```

#### W4: Record Results & Merge PRs

Record each phase result via driver:

```bash
# For successes:
uv run .claude/scripts/doplan_driver.py record-result \
    --phase-num {phase_num} --status complete \
    --plan-file "{plan_file}" \
    --pr-number {pr_number} --pr-merged \
    --tasks-completed "{','.join(task_ids)}" \
    --feature-branch "doplan-wt-phase-{phase_num}"

# For failures:
uv run .claude/scripts/doplan_driver.py record-result \
    --phase-num {phase_num} --status failed \
    --error "{error}" --failed-task "{failed_task}"
```

Merge successful PRs via driver:

```bash
uv run .claude/scripts/doplan_driver.py merge-wave \
    --phase-prs '{"2": 125, "3": 126}' \
    --plan-branch "{plan_branch}"
```

Parse response: `merge_result['merged']`, `merge_result['conflicts']`, `merge_result['branch_synced']`.

Add any merge conflicts to `all_merge_conflicts`.

#### W5: Cleanup Worktrees

```bash
uv run .claude/scripts/doplan_driver.py cleanup-wave \
    --worktrees '{json.dumps(wave_wt_paths)}'
```

**End of wave loop.**

#### Concurrent Summary & Shutdown

Send shutdown requests to all spawned teammates (non-blocking):
```python
for phase_num, t_name in all_spawned_teammates.items():
    try:
        SendMessage(type="shutdown_request", recipient=t_name, content="Shutting down.")
    except Exception:
        pass
```

#### Degraded Fallback Retry

Only execution-failed phases are retried (not merge conflicts). For each failed phase, attempts 2..MAX_ATTEMPTS:

1. Call `spawn-wave` with single phase + retry worktree path
2. Spawn retry teammate: `phase-{N}-executor-retry-{attempt}`
3. Collect result (process TASK_COMPLETE via `update-plan` driver, wait for PHASE_COMPLETE/FAILED)
4. Shutdown teammate
5. Call `record-result` with outcome
6. If success: call `merge-wave` for the retry PR, sync plan branch
7. Call `cleanup-wave` for retry worktree
8. On consecutive same-task failure: call `handle_doplan_abort()` immediately

---

### Sequential Mode

```python
for phase_num in (execution_range if not concurrent_mode else []):
```

For each phase, up to MAX_ATTEMPTS:

**Step A: Cross-Verification**

Before executing, cross-verify `doplan-progress.json` vs Obsidian plan file checkboxes. If discrepancy, prompt user to resolve (trust progress, trust Obsidian, or abort).

**Step B: Spawn Teammate**

Build spawn prompt using the template at `.claude/templates/doplan-teammate-prompt.md`. Fill variables from setup:
- `{plan_file}`, `{phase_num}`, `{vault_path}`, `{plan_path}`, `{plan_branch}`, `{plan_name}`, `{teammate_model}`, `{phase_content}` from `phase_content[str(phase_num)]`
- For sequential mode: set `worktree_path` to `os.getcwd()` (project root — no worktree), `wave_num` to "N/A"

```python
teammate_name = f"phase-{phase_num}-executor" if attempt_num == 1 else f"phase-{phase_num}-executor-retry-{attempt_num}"
Task(
    subagent_type="general-purpose",
    team_name=team_name,
    name=teammate_name,
    model=teammate_model,
    prompt=spawn_prompt
)
```

**Step C: Collect Result**

```python
while True:
    result = parse_teammate_result(result_message)
    if result['type'] == 'task_complete':
        # Update plan via driver (non-blocking background)
        Bash(command=f"""uv run .claude/scripts/doplan_driver.py update-plan \
            --plan-path "{plan_path}" \
            --task-id "{result['task_id']}" \
            --summary "{result['summary']}" \
            --commit-id "{result['commit_id']}" """)
        continue
    break
```

**Step D: Shutdown Teammate**

```python
SendMessage(type="shutdown_request", recipient=teammate_name, content="Phase result received. Shutting down.")
```

**Step E: Record Result via Driver**

```bash
# Success:
uv run .claude/scripts/doplan_driver.py record-result \
    --phase-num {phase_num} --status {"complete" if merged else "merge_pending"} \
    --plan-file "{plan_file}" --pr-number {pr_number} \
    {"--pr-merged" if merged else ""} \
    --tasks-completed "{completed_tasks}" --attempt {attempt_num}

# Failure:
uv run .claude/scripts/doplan_driver.py record-result \
    --phase-num {phase_num} --status failed \
    --error "{error}" --failed-task "{failed_task}" --attempt {attempt_num}
```

**Step F: Post-Success Operations**

If phase succeeded:
- Mark task completed: `TaskUpdate(taskId=phase_task_id, status="completed")`
- If merged: sync plan branch (`git checkout feat/{plan_name} && git pull`)
- If voice_mode: trigger TTS summary via `@work-completion-summary` agent
- Refresh plan_content from Obsidian for cross-verification
- If NOT merged: call `handle_doplan_abort()` with merge pending reason

**Step G: Retry on Failure**

- Track `last_failed_task` for consecutive failure detection
- If same task fails twice: call `handle_doplan_abort()` immediately
- If attempts remain: spawn replacement teammate (continue loop)
- If max attempts exhausted: call `handle_doplan_abort()`

---

### Post-Execution Validation

```python
completed_count = len([p for p in progress_data['phases'] if p['status'] == 'complete'])
failed_count = len([p for p in progress_data['phases'] if p['status'] == 'failed'])
merge_pending_count = len([p for p in progress_data['phases'] if p['status'] == 'merge_pending'])

if completed_count < total_phases:
    ERROR: Not all phases completed successfully
    HALT
```

---

## Step 6: Completion

### Plan Completion Workflow

After all phases complete successfully:

**6.1: Update git.md**

```python
git_md_content = f"""# Git Workflow Tracking

**Base Branch**: {base_branch}
**Feature Branch**: {plan_branch}
**Created At**: {plan_started_at}
**Workflow Type**: Plan Completion (cast final PR)

## Plan Summary

**Phases Completed**: {len(completed_phases)}
**Total Tasks**: {total_tasks}
"""

# Add per-phase details
for phase in sorted(completed_phases, key=lambda p: p['phase_number']):
    git_md_content += f"### Phase {phase['phase_number']}\n\n"
    git_md_content += f"- **PR**: PR #{phase.get('pr_number', 'N/A')}\n"
    git_md_content += f"- **Completed**: {phase.get('completed_at', 'Unknown')}\n\n"
```

**6.2: Create Summary PR**

```python
pr_title = f"Plan Completion: {plan_file}"
pr_summary = f"""## Plan Completion Summary

**Plan**: {plan_file}
**Total Phases**: {len(completed_phases)}
**Total Tasks**: {total_tasks}
**Plan Branch**: `{plan_branch}` → `{base_branch}`

### Phase Breakdown

{phase_details}

**DO NOT MERGE THIS PR AUTOMATICALLY** - Manual review required.
"""

Task(subagent_type="pr-creator", prompt=f"Create a pull request with title: {pr_title}\n\nBody:\n{pr_summary}")
```

Extract `final_pr_number` from the pr-creator result.

**6.2.5: Code Review Final PR**

```python
Skill(skill="pr-code-review", args=str(final_pr_number))
```

**6.2.6: Auto-Fix PR Review Issues**

Automatically fix qualifying issues (Critical, High, Medium) found by the code review:

```python
Skill(skill="prfix", args=str(final_pr_number))
```

**6.2.7: Context Rescue**

Save session context to ContextHistory after all PR work (review + fixes) is complete:

```python
Skill(skill="tome")
```

**6.3: Cleanup Phase PRs and Branches**

Close all phase-specific PRs and delete their remote branches. The final PR targeting dev is NOT affected.

```bash
uv run .claude/scripts/doplan_driver.py cleanup-phase-prs
```

Parse response:
```python
cleanup_result = json.loads(output)
# cleanup_result contains: prs_closed, branches_deleted, errors
```

Display cleanup summary:
```
Phase PR Cleanup: {len(prs_closed)} PRs closed, {len(branches_deleted)} branches deleted
```

If errors exist, display them as warnings but do NOT abort — the final PR is already created.

**6.5: Finalize via Driver**

```bash
uv run .claude/scripts/doplan_driver.py complete \
    --plan-file "{plan_file}" \
    --started-at "{plan_started_at}" \
    --teammate-model "{teammate_model}" \
    --metrics-file "{metrics_file}" \
    --status completed
```
Note: `metrics_file` may be empty/missing for backward compat — `metrics_push.py` will fall back to scatter files if the path is absent or invalid.

Parse response for timing metrics and display:
```python
complete_result = json.loads(output)
# complete_result contains: metrics_status, total_duration, phases, fastest_phase, slowest_phase, avg_task_duration
```

**6.6: Display Final Summary**

```
PLAN EXECUTION COMPLETE - SUMMARY

Plan: {plan_file}
Plan Branch: {plan_branch}
Base Branch: {base_branch}
Phases: {len(completed_phases)}
Tasks: {total_tasks}
Duration: {formatted_duration}
Metrics: {complete_result['metrics_status']}
```

**6.7: TTS Summary (if voice_mode)**

```python
if voice_mode:
    Task(subagent_type="work-completion-summary",
         prompt=f"Plan {plan_file} completed. {total_tasks} tasks across {len(completed_phases)} phases.",
         run_in_background=True)
```

**6.8: Team Cleanup**

```python
TeamDelete()
```

---

## Abort Handler

```python
def handle_doplan_abort(
    abort_reason: str,
    failed_phase_num: int,
    failed_task_id: str = None,
    error_message: str = None,
    attempts: int = None,
    progress_data: dict = None,
    plan_file: str = None,
    team_name: str = None,
    plan_started_at=None,
    teammate_model: str = None
):
```

**Step 0: Record in-progress phase as failed (skip if already recorded by caller)**

Only call record-result if the caller has NOT already recorded this phase's failure (e.g., abort triggered by cross-verification or merge-pending before any record-result ran):

```bash
uv run .claude/scripts/doplan_driver.py record-result \
    --phase-num {failed_phase_num} --status failed \
    --error "{error_message}" \
    --failed-task "{failed_task_id}" \
    --attempt {attempts}
```

**Step 1: Cleanup active worktrees**

If concurrent mode was active and worktrees exist:

```bash
uv run .claude/scripts/doplan_driver.py cleanup-wave \
    --worktrees '{json.dumps(worktree_paths)}'
```

**Step 2: Team cleanup**

```python
if team_name is not None:
    try:
        TeamDelete()
    except Exception:
        pass
```

**Step 3: Display failure summary**

```
SPELL INTERRUPTED

Abort Reason: {abort_reason}
Failed Phase: Phase {failed_phase_num}
Failed Task: {failed_task_id}
Error: {error_message}
Attempts: {attempts} / {MAX_ATTEMPTS}
```

Show progress summary: completed phases, their PR numbers.

**Step 4: Metrics push**

```bash
uv run .claude/scripts/doplan_driver.py complete \
    --plan-file "{plan_file}" \
    --started-at "{plan_started_at}" \
    --teammate-model "{teammate_model}" \
    --status failed
```

**Step 5: Session handoff**

Run `/tome` to save abort context to ContextHistory.

**Step 6: Display resume instructions**

```
RESUMPTION INSTRUCTIONS

After resolving the issue, resume with:
  /cast {plan_name} --start-phase {failed_phase_num}

This will:
  • Skip completed phases (1-{failed_phase_num - 1})
  • Resume from failed phase {failed_phase_num}
  • Create a new team
  • Retry with fresh context
```

HALT

---

## Teammate Shutdown Flow

After receiving and parsing a result from a teammate, send non-blocking shutdown:

```python
SendMessage(type="shutdown_request", recipient=teammate_name, content="Phase result received. Shutting down.")
```

**Teammate Name Format:**
- First attempt: `phase-{phase_num}-executor`
- Retry: `phase-{phase_num}-executor-retry-{attempt_num}`

Do NOT block waiting for shutdown response. Errors logged but do not halt execution.

---

## Result Parsing Reference

### PHASE_COMPLETE Fields
- `pr_number` (int) — from `**Pull Request:** #{N}`
- `pr_url` (string) — from `**URL:** {url}` (transient display field, not persisted)
- `completed_tasks` / `total_tasks` (int) — from `**Tasks Completed:** {N}/{M}`
- `merged` (bool) — from `**Merge Status:**`

### PHASE_FAILED Fields
- `failed_task` (string) — from `**Failed Task:** {id}`
- `error` (string) — from `**Error:** {msg}`
- `completed_tasks` / `total_tasks` (int)

### TASK_COMPLETE Fields
- `plan_file`, `task_id`, `summary`, `commit_id`, `vault_path` — extracted from structured message

### Team Lead Action on TASK_COMPLETE

Update plan via driver (non-blocking):
```bash
uv run .claude/scripts/doplan_driver.py update-plan \
    --plan-path "{plan_path}" \
    --task-id "{task_id}" \
    --summary "{summary}" \
    --commit-id "{commit_id}"
```

TASK_COMPLETE messages do NOT affect phase completion tracking. Only PHASE_COMPLETE/PHASE_FAILED remove a phase from the pending set.

---

## Cross-Verification (Sequential Mode Only)

Before executing each phase, cross-verify `doplan-progress.json` vs Obsidian plan file checkboxes:

1. Read progress file phase status
2. Read plan file via `mcp__obsidian__read_note` and count checked vs unchecked task checkboxes
3. Compare: if progress says "not started" but all checkboxes checked → conflict
4. If conflict: prompt user (trust progress / trust Obsidian / abort)
5. If abort chosen: call `handle_doplan_abort()` with cross-verification reason
