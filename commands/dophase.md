---
hooks:
  PreToolUse:
    - matcher: "Task"
      command: "uv run .claude/hooks/dophase/pretool_progress_tracker.py"
  PostToolUse:
    - matcher: "Task"
      command: "uv run .claude/hooks/dophase/posttool_progress_tracker.py"
---

# Execute Development Plan Phase [plan file] [phase number]

Execute an entire phase from a development plan with automated orchestration of tasks, PR creation, and code review.

## Usage

Positional arguments MUST appear BEFORE any flags.

```bash
/dophase <plan-name> <phase-number>
/dophase <plan-name> <phase-number> --base-branch feat/doplan --pr-target feat/doplan --merge-after-review
/dophase <plan-name> <phase-number> --no-autofix --result-file /tmp/result.json
/dophase <plan-name>                 # Interactive phase selection
/dophase                             # Fully interactive
```

## Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `<plan-name>` | interactive | Plan name (e.g., `Customer` resolves to `CustomerTodo.md`) |
| `<phase-number>` | interactive | Phase number to execute |
| `--no-autofix` | false | Skip auto-fix PR issues phase |
| `--base-branch <name>` | dev | Branch to create feature branch FROM |
| `--pr-target <name>` | dev | Branch for PR to TARGET |
| `--merge-after-review` | false | Auto-merge PR when no Critical/High/Medium issues remain |
| `--result-file <path>` | none | Write structured JSON result to file |

Protected branches (main, master, dev, staging) block auto-merge even with `--merge-after-review`.

---

## Workflow

Phases 0-1 parse and validate inputs. Phases 2-7 execute the workflow directly, invoking sub-agents via single-level Task calls.

```
Phase 0: Vault Path Validation
Phase 1: Argument Parsing
Phase 2: Phase Content Retrieval → @phase-getter
Phase 3: Pre-flight & Branch Setup → @dophase-preflight
Phase 4: Sequential Task Execution (loop ALL tasks)
    Per task: task-getter → task-executor (with commit) → extract COMMIT (fallback: git-flow) → tester → SendMessage(TASK_COMPLETE)
Phase 5: Pull Request Creation → @pr-creator
Phase 6: Code Review → @code-reviewer
Phase 6.5: Auto-fix PR Issues (unless --no-autofix) → Skill(prissue) per issue
Phase 6.6: Merge Gate Evaluation (if --merge-after-review)
Phase 7: Results Summary + JSON Result File
```

**SYNC NOTE:** cast.md contains a condensed inline copy of Phases 3-7 in its Teammate Spawn Prompt. Changes to these phases must be synchronized in both files. cast.md inline version omits Phase 0-1 (handled by cast) and Phase 2 (content pre-loaded by cast).

---

## Phase 0: Vault Path Validation

Use `@vault-validator` to validate OBSIDIAN_VAULT_PATH is configured and accessible.

- If `ERROR:` with `HALT EXECUTION` → Stop workflow immediately
- On success: `vault_path = os.getenv('OBSIDIAN_VAULT_PATH')`

---

## Phase 1: Argument Parsing and Validation

Extract and validate arguments from $ARGUMENTS using validated vault path.

```python
args = $ARGUMENTS.split()

# Extract boolean flags
no_autofix_mode = '--no-autofix' in args
if no_autofix_mode: args.remove('--no-autofix')

merge_after_review = '--merge-after-review' in args
if merge_after_review: args.remove('--merge-after-review')

# Extract key-value flags (--base-branch, --pr-target, --result-file)
base_branch = 'dev'
if '--base-branch' in args:
    idx = args.index('--base-branch')
    if idx + 1 < len(args):
        base_branch = args[idx + 1]
        args.pop(idx); args.pop(idx)
    else:
        ERROR: --base-branch requires a value
        HALT

pr_target_branch = 'dev'
if '--pr-target' in args:
    idx = args.index('--pr-target')
    if idx + 1 < len(args):
        pr_target_branch = args[idx + 1]
        args.pop(idx); args.pop(idx)
    else:
        ERROR: --pr-target requires a value
        HALT

result_file = None
if '--result-file' in args:
    idx = args.index('--result-file')
    if idx + 1 < len(args):
        result_file = args[idx + 1]
        args.pop(idx); args.pop(idx)
    else:
        ERROR: --result-file requires a value
        HALT

plan_file_input = args[0] if len(args) > 0 else None
phase_number = args[1] if len(args) > 1 else None
```

**Validation**:

**Case 1: Plan name starts with `--`**
```python
if plan_file_input and plan_file_input.startswith('--'):
    ERROR: Positional arguments must come before flags

    Usage: /dophase <plan-name> <phase-number> [FLAGS]
    Example: /dophase Customer 3 --base-branch feat/doplan

    HALT EXECUTION
```

**Case 2: Plan name looks like a branch name**
```python
branch_patterns = ['dev', 'main', 'master', 'staging', 'feat/', 'fix/', 'hotfix/']
if plan_file_input and any(plan_file_input.startswith(p) or plan_file_input == p for p in branch_patterns):
    WARNING: Plan name "{plan_file_input}" looks like a branch name

    Did you mean to use this as a plan name? Plans are typically named like:
    - Customer (resolves to CustomerTodo.md)
    - Evolution (resolves to EvolutionTodo.md)

    If "{plan_file_input}" is correct, it will look for "{plan_file_input}Todo.md" in your Plans directory.

    Use AskUserQuestion: "Continue with plan name '{plan_file_input}'? (yes/no)"
    - If no → HALT EXECUTION
    - If yes → proceed with plan_file_input as-is
```

**Case 3: Phase number is not numeric**
```python
if phase_number and not phase_number.isdigit():
    ERROR: Phase number must be numeric, got "{phase_number}"

    Common mistake: Flags in wrong order
    Correct: /dophase <plan-name> <phase-number> --base-branch feat/doplan
    Wrong:   /dophase <plan-name> --base-branch feat/doplan 3

    In the wrong example, "--base-branch" is interpreted as the phase number.
    Always put positional arguments BEFORE any flags.

    HALT EXECUTION
```

**Interactive Selection** (if plan_file_input or phase_number is None):
1. List files in `{vault_path}/Plans/` via `mcp__obsidian__list_directory`
2. Use AskUserQuestion to prompt selection (max 3 attempts)

**Plan File Normalization**:
```python
plan_file = plan_file_input
if plan_file.endswith('.md'): plan_file = plan_file[:-3]
if plan_file.lower().endswith('todo'): plan_file = plan_file[:-4]
plan_file = f"{plan_file}Todo.md"
```

**Plan File Validation**: Read `{vault_path}/Plans/{plan_file}` via `mcp__obsidian__read_note`. If not found, list available plans and prompt.

**Phase Validation**: Use `@phase-getter` with `planName`, `phaseNum`, `vaultPath` to verify phase exists.

**Validated Variables**:
- `plan_file`, `phase_number`, `plan_path`, `vault_path`
- `no_autofix_mode`, `merge_after_review`, `base_branch`, `pr_target_branch`, `result_file`

---

## Phase 2: Phase Content Retrieval

# Dual-path behavior: if phase content was pre-loaded in the prompt (doplan spawn),
# use it directly to skip the phase-getter agent spawn. If running standalone
# via /dophase, fall through to the agent-based retrieval path.

Check whether a "Phase Content (Pre-loaded)" section exists in the current prompt context —
identified by a `## Phase Content (Pre-loaded)` header followed by content between `---` delimiters.

**Path A — Content pre-loaded (doplan spawn):**
If a "Phase Content (Pre-loaded)" section is present with non-empty content between `---` delimiters:
- Set `phase_content` to that content directly (do NOT invoke phase-getter)
- Extract `phase_title` from the `## Phase N: Title` pattern in `phase_content`
- Parse sub-tasks using regex `r'- \[[ x]\] (\d+\.\d+)'` on `phase_content`, sort numerically

**Path B — Standalone /dophase flow:**
If no pre-loaded content is present, invoke `@phase-getter` as before:
```
Task(subagent_type="phase-getter",
     prompt="planName: {plan_file}\nphaseNum: {phase_number}\nvaultPath: {vault_path}")
```
Capture `phase_content`. Extract `phase_title` from `## Phase N: Title` pattern.
Parse sub-tasks using regex `r'- \[[ x]\] (\d+\.\d+)'` on phase_content, sort numerically.

**Both paths continue:**
- If sub-tasks found → `tasks_to_execute = subtasks_sorted`
- If none → `tasks_to_execute = [phase_number]` (single-task mode)

---

## Phase 3: Pre-flight Validation and Branch Setup

Construct plan path: `plan_path = f"{vault_path}/Plans/{plan_file}"`

Invoke `@dophase-preflight`:
```
Task(subagent_type="dophase-preflight",
     prompt="""Plan File: {plan_path}
Phase Number: {phase_number}
Phase Title: {phase_title}
Base Branch: {base_branch}
PR Target Branch: {pr_target_branch}
Merge After Review: {merge_after_review}
Phase Content:
{phase_content}""")
```

The preflight agent handles: branch safety checks, uncommitted changes, branch creation, and creating `docs/ai/git.md` + `docs/ai/phase-context.md`.

**Verify**: Branch created, `docs/ai/git.md` exists, `docs/ai/phase-context.md` exists. If any missing → HALT.

---

## Phase 4: Sequential Task Execution

### Step 1: Initialize Tracking

```python
completed_tasks = []
failed_task = None
total_tasks = len(tasks_to_execute)
merge_requested = merge_after_review  # Original user intent (never mutated)
merge_enabled = merge_after_review    # Runtime decision (can be modified by guards)
merge_blocked_reason = None
```

### Step 2: Crash Recovery

Check `.claude/dophase-progress.json`. If exists, extract task IDs with `status == "success"` and filter them out of `tasks_to_execute`. Display resume message if tasks were skipped.

### Step 3: Begin

Display: `Phase {phase_number}: {total_tasks} tasks`

### Step 4: Task Loop

For EACH `task_id` in `tasks_to_execute`, execute Steps 5A-5F:

#### Step 5A: Display Progress
Show inline: `* {task_id}`

#### Step 5B: Task Execution Sequence

**5B.1 — Task Getter**:

First attempt local extraction from `phase_content` using `extract_task_content`:
```python
def extract_task_content(phase_content, task_id):
    """Extract task text from phase_content by matching task marker and continuation lines.
    Captures the task line matching r'^[-*] \[[ x]\] {task_id}\b' plus continuation
    lines (blank lines and indented content) until the next task marker or non-indented
    non-blank line. Falls back to empty string if not found.
    """
    import re
    lines = phase_content.split('\n')
    task_pattern = re.compile(rf'^[-*] \[[ x]\] {re.escape(task_id)}\b')
    next_task_pattern = re.compile(r'^[-*] \[[ x]\] \d+\.\d+')
    start_idx = None
    for i, line in enumerate(lines):
        if task_pattern.match(line):
            start_idx = i
            break
    if start_idx is None:
        return ''
    result = [lines[start_idx]]
    for line in lines[start_idx + 1:]:
        if next_task_pattern.match(line):
            break
        if line == '' or line.startswith(' ') or line.startswith('\t'):
            result.append(line)
        else:
            break
    return '\n'.join(result).strip()

task_content = extract_task_content(phase_content, task_id)
# Fallback: if local extraction fails for any reason, use task-getter for backward compatibility
if not task_content:
    task_content_result = Task(subagent_type="task-getter",
                               prompt="planName: {plan_file}\ntaskNumber: {task_id}\nvaultPath: {vault_path}")
    task_content = task_content_result
```
Capture `task_content`.

**5B.2 — Task Executor**:
```
Task(subagent_type="task-executor",
     prompt="{task_content}")
```
If result does NOT contain "Successfully completed task" → set `failed_task = task_id`, go to Step 5E.

Extract COMMIT hash from executor result:
```python
import re
commit_match = re.search(r'COMMIT: ([a-f0-9]{7,})', executor_result)
executor_commit_id = commit_match.group(1)[:7] if commit_match else None
```

**5B.3 — Tester** (conditional — only if "test" appears in task_content):
```
Task(subagent_type="tester",
     prompt="Create tests for task {task_id}.\n\nTask Context:\n{brief description of implementation}\n\nRequirements:\n- Write comprehensive tests following framework best practices\n- Ensure all tests pass")
```

**5B.4 — Git Flow Automator** (conditional fallback — skip if executor provided COMMIT):
```python
if executor_commit_id:
    commit_id = executor_commit_id  # Executor committed successfully
else:
    # Fallback: executor did not commit — spawn git-flow-automator
    git_result = Task(subagent_type="git-flow-automator",
                      prompt="Commit all changes for task {task_id} from {plan_file}")
    git_match = re.search(r'\b([a-f0-9]{7,40})\b', git_result)
    commit_id = git_match.group(1)[:7] if git_match else 'unknown'
```

**5B.5 — Report Task Completion**:

Report task completion to the orchestrator for plan update:
```
SendMessage(content="TASK_COMPLETE\n**Plan File:** {plan_file}\n**Task:** {task_id}\n**Summary:** {work_summary}\n**Commit:** {commit_id}\n**Vault Path:** {vault_path}")
```
(`commit_id` comes from executor COMMIT line or git-flow-automator fallback per Step 5B.4)

Plan updates are the orchestrator's responsibility — the team lead (or standalone dophase loop) handles them as the single Obsidian writer to prevent concurrent write corruption. Continue immediately to the next task.

#### Step 5C: Verify Task Completion

Confirm all steps succeeded (task content retrieved, implementation done, committed, completion reported).

#### Step 5E: Handle Result

- **Failure**: Set `failed_task`, display error. STOP loop.
- **Success**: Add `task_id` to `completed_tasks`, display checkmark. Continue to next task.

#### Step 5F: Loop Continuation

If more tasks remain → go back to Step 5A with next task_id.

### Step 6: Post-Execution Verification

If `completed_tasks` count != `total_tasks` AND no `failed_task` → ERROR: Incomplete execution. HALT.

### Step 7: Determine Next Action

- If `failed_task` is set → display error summary, STOP (do not proceed to Phase 5)
- If all tasks complete → proceed to Phase 5

---

## Phase 5: Pull Request Creation

### Protected Branch Guard

```python
# Canonical protected branch list — also referenced in doplan.md and dophase-executor.md
PROTECTED_BRANCHES = ["main", "master", "dev", "staging"]
if merge_requested and pr_target_branch in PROTECTED_BRANCHES:
    merge_enabled = False
    merge_blocked_reason = f"Protected branch: {pr_target_branch}"
    Display: "Auto-merge blocked: {pr_target_branch} is a protected branch. PR will be created but NOT auto-merged."
```

### Generate PR Title

```python
phase_title_match = re.search(r'## Phase \d+: (.+)', phase_content)
phase_title_text = phase_title_match.group(1) if phase_title_match else f"Phase {phase_number}"
pr_title = f"Phase {phase_number}: {phase_title_text}"
```

### Create PR

```
Task(subagent_type="pr-creator",
     prompt="Create a pull request with title: {pr_title}")
```

Extract `pr_url` using regex `r'(https://github\.com/[^/]+/[^/]+/pull/\d+)'`. Extract `pr_number` from URL.

If extraction fails → use AskUserQuestion to get PR number manually.
If PR creation fails entirely → display manual `gh pr create` command, prompt for PR number.

### Stamp Phase Complete

Run via Bash:
```bash
uv run .claude/scripts/mark-phase-complete.py
```

This stamps `completed_at` on the phase progress file. Non-blocking on error.

---

## Phase 6: Code Review Integration

```
Task(subagent_type="code-reviewer",
     prompt="Review pull request #{pr_number}")
```

Parse review summary: extract suggestion/warning/blocking counts via regex.

```python
review_summary = {'suggestions': N, 'warnings': N, 'blocking': N}
review_posted = True  # or False on error
```

Code review failure is non-blocking — display warning and continue.

---

## Phase 6.5: Auto-fix PR Issues

If `no_autofix_mode` → skip to Phase 6.6.

### Step 6.5.1: Preflight

```
Task(subagent_type="prissue-preflight", prompt="issueNumber: 0")
```

On error → display message, proceed to Phase 7 (non-blocking).

### Step 6.5.2: Extract Issues

```bash
python3 .claude/scripts/extract_pr_issues.py {pr_number}
```

Parse JSON output → list of `{number, severity}` objects. If empty → set `autofix_ran = False`, proceed to Phase 6.6.

### Step 6.5.3: Batch Resolution Loop

Initialize `successes = []`, `failures = []`.

For EACH issue (in order):

**A. Display**: Show inline `* #{issue['number']}`

**B. Fix**: `Skill(skill="prissue", args="{issue['number']} --silent")`. The `--silent` flag suppresses individual audio.

**C. Track**: Append checkmark/X to progress line. Add to successes/failures list. On failure, continue to next issue.

### Step 6.5.4: Summary

```python
autofix_summary = {'resolved': len(successes), 'failed': len(failures)}
autofix_ran = True
```

---

## Phase 6.6: Merge Gate Evaluation

If `not merge_requested` → skip to Phase 7.

### Step 6.6.1: Evaluate Quality Gate

```python
merge_allowed = False  # Default: block (fail-safe)

if not review_posted:
    merge_allowed = False  # Cannot verify quality
elif autofix_ran:
    merge_allowed = (autofix_summary['failed'] == 0)  # All issues resolved?
else:
    # Re-check for medium+ issues
    issues_check = json.loads(bash("python3 .claude/scripts/extract_pr_issues.py {pr_number}"))
    merge_allowed = (len(issues_check) == 0)  # No medium+ issues?
```

### Step 6.6.2: Execute or Block

If `not merge_enabled` (protected branch guard) → display blocked reason, skip merge.

If `merge_allowed` → run `gh pr merge {pr_number} --merge`, display success.
Else → display "PR not merged, resolve issues manually."

Merge failure is non-blocking.

---

## Phase 7: Results Summary

Display:
```
Phase {phase_number} complete: {len(completed_tasks)} tasks | PR #{pr_number} → {pr_url}
Review: {blocking} blocking, {warnings} warnings
Auto-fix: {resolved} resolved, {failed} failed     (if autofix ran)
Merge: merged / blocked                              (if merge requested)
```

### Write JSON Result File (if `result_file` is set)

```python
result_data = {
    "plan_file": plan_file,
    "phase_number": phase_number,
    "phase_title": phase_title_text,
    "status": "success" if not failed_task else "failed",
    "tasks": {"total": total_tasks, "completed": completed_tasks, "failed": failed_task},
    "pr": {"number": int(pr_number), "url": pr_url, "merged": merge_success},
    "review": {"posted": review_posted, "blocking": N, "warnings": N},
    "autofix": {"ran": autofix_ran, "resolved": N, "failed": N},
    "merge": {
        "requested": merge_requested,
        "attempted": merge_enabled,
        "success": merge_success,
        "blocked_reason": final_blocked_reason
    },
    "timestamp": datetime.utcnow().isoformat() + "Z"
}
```

Create parent directory if needed. Write JSON with indentation. Non-blocking on error.

---

## Phase 8: Session Handoff

Generate orchestrator summary from phase execution data:
```python
orchestrator_summary = f"""DURATION: Phase execution time
USER_CONTEXT: Dophase automated execution - Phase {phase_number} from {plan_file}

ACCOMPLISHMENTS:
- Completed Phase {phase_number}: {phase_title_text}
- Tasks executed: {', '.join(completed_tasks)}
- PR #{pr_number} created: {pr_url}
- Code review posted

DECISIONS:
- Automated phase execution via /dophase workflow

FAILURES:
{f'- Task {failed_task} failed' if failed_task else '- None'}

STATUS: Phase {phase_number} complete, HIGH confidence, no blockers

NEXT:
1. Review PR #{pr_number} for merge readiness
2. Address any code review feedback
3. Continue to next phase if applicable
"""
```

---

## Quick Reference

```bash
/dophase Customer 3
/dophase Customer 3 --base-branch feat/doplan --pr-target feat/doplan --merge-after-review
/dophase Customer 3 --no-autofix --result-file /tmp/result.json
```

**Troubleshooting**:
- **Crash recovery**: Re-run same command — skips completed tasks automatically
- **Context pressure**: Run `/tome`, `/clear`, `/recall`, then re-run if context is degraded
- **Reset progress**: Delete `.claude/dophase-progress.json` to start fresh
