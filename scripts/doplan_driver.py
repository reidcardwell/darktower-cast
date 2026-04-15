#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.8"
# ///
"""
doplan_driver.py — Deterministic orchestration driver for /doplan pipeline.

Replaces the monolithic doplan.md command with discrete, testable subcommands.
Each subcommand reads arguments, performs a single operation, and outputs JSON
to stdout. The LLM orchestrator calls subcommands sequentially, making all
decisions (user prompts, error handling, retries) itself.

Subcommands:
    setup           Parse plan file and compute execution metadata
    init-progress   Create or update doplan-progress.json
    spawn-wave      Create worktrees and render spawn prompts for a wave
    record-result   Record phase completion/failure in progress file
    update-plan     Mark tasks/phases complete in Obsidian plan file
    merge-wave      Merge completed phase branches back to plan branch
    cleanup-wave    Remove worktrees for completed wave
    complete        Finalize plan execution
    recover         Attempt recovery from failed state
"""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# Add .claude/hooks/utils/ to path for dophase_metrics import
sys.path.insert(0, str(Path(__file__).parent.parent / "hooks" / "utils"))
try:
    import dophase_metrics
except ImportError:
    dophase_metrics = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------

def json_output(data):
    """Print JSON to stdout and exit 0."""
    print(json.dumps(data, indent=2, default=str))
    sys.exit(0)


def error_exit(message):
    """Print error to stderr and exit 1."""
    print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(1)


def atomic_write(path, content):
    """Write *content* (str) to *path* atomically via temp-file + rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_json_write(path, data):
    """Write JSON to *path* atomically via temp-file + rename."""
    atomic_write(path, json.dumps(data, indent=2, default=str) + "\n")


def locked_json_read(path):
    """Read *path* under a shared advisory lock and return the parsed dict.

    Uses ``LOCK_SH`` per project convention — multiple readers may hold the
    lock simultaneously, and no write is performed.  Returns ``{}`` if the
    file does not exist or contains invalid JSON.
    """
    path = Path(path)
    if not path.exists():
        return {}
    with open(path, "r") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_SH)
        try:
            return json.load(f)
        except (json.JSONDecodeError, ValueError):
            return {}
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def locked_json_update(path, updater_func):
    """Read-modify-write *path* under an exclusive advisory lock.

    *updater_func* receives the current data dict (or ``{}`` if the file does
    not exist) and must return the updated dict.  The result is written back
    atomically while the lock is held, closing the race window described in
    ``dophase_progress.py``.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    lock_path = path.with_suffix(path.suffix + ".lock")
    with open(lock_path, "w") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            if path.exists():
                try:
                    with open(path, "r") as f:
                        data = json.load(f)
                except json.JSONDecodeError:
                    data = {}
            else:
                data = {}
            data = updater_func(data)
            atomic_json_write(path, data)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    return data


# ---------------------------------------------------------------------------
# Plan-name normalization helpers
# ---------------------------------------------------------------------------

def normalize_plan_file(raw_name):
    """Normalize a user-supplied plan name to ``{Base}Todo.md``.

    Strips ``.md`` and a trailing ``Todo`` (case-insensitive) then
    re-appends the canonical suffix.
    """
    name = raw_name
    if name.endswith(".md"):
        name = name[:-3]
    if name.lower().endswith("todo"):
        name = name[:-4]
    return f"{name}Todo.md"


def derive_plan_name(plan_file):
    """Derive a kebab-case plan name from a normalized plan file name.

    ``"SoapAuthTodo.md"`` → ``"soap-auth"``
    """
    base = plan_file[:-7]  # strip "Todo.md"
    words = re.findall(r"[A-Z][a-z]*|[a-z]+|[0-9]+", base)
    if not words:
        return base.lower()
    return "-".join(words).lower()


# ---------------------------------------------------------------------------
# Phase / dependency helpers
# ---------------------------------------------------------------------------

def extract_phases(plan_content):
    """Return a list of phase dicts parsed from plan markdown.

    Each dict has keys: ``number``, ``title``, ``depends_on`` (set of ints),
    ``task_ids`` (list of str).
    """
    lines = plan_content.split("\n")
    phases = []
    header_re = re.compile(r"^## Phase (\d+):\s*(.+)")
    dep_re = re.compile(r"\*\*Depends on:\*\*\s*(.+)")
    task_re = re.compile(r"^[-*]\s*\[[ x]\]\s*(\d+\.\d+)")

    for i, line in enumerate(lines):
        m = header_re.match(line)
        if not m:
            continue
        pnum = int(m.group(1))
        title = m.group(2).strip()

        # Parse depends_on from next few lines
        depends_on = set()
        found_dep = False
        for j in range(i + 1, min(i + 5, len(lines))):
            dm = dep_re.match(lines[j])
            if dm:
                dep_text = dm.group(1).strip()
                if dep_text.lower() != "none":
                    for dep in re.findall(r"Phase\s+(\d+)", dep_text):
                        depends_on.add(int(dep))
                found_dep = True
                break

        if not found_dep and pnum > 1:
            depends_on = {pnum - 1}

        # Collect task IDs until next phase header or EOF
        task_ids = []
        for k in range(i + 1, len(lines)):
            if header_re.match(lines[k]):
                break
            tm = task_re.match(lines[k])
            if tm:
                task_ids.append(tm.group(1))

        phases.append({
            "number": pnum,
            "title": title,
            "depends_on": depends_on,
            "task_ids": task_ids,
        })

    return phases


def extract_phase_content(plan_content, phase_number):
    """Extract the full markdown content for a single phase."""
    lines = plan_content.split("\n")
    header_re = re.compile(r"^## Phase \d+:")
    capturing = False
    result = []
    for line in lines:
        if header_re.match(line):
            if capturing:
                break
            if line.startswith(f"## Phase {phase_number}:"):
                capturing = True
        if capturing:
            result.append(line)
    return "\n".join(result)


def compute_execution_waves(phases, execution_range=None):
    """Group phases into waves based on dependency graph.

    Returns list of sorted lists, e.g. ``[[1], [2, 3], [4]]``.
    Phases outside *execution_range* are treated as already completed.
    """
    if execution_range is None:
        execution_range = [p["number"] for p in phases]
    phase_deps = {p["number"]: p.get("depends_on", set()) for p in phases}
    exec_set = set(execution_range)
    completed = {p for p in phase_deps if p not in exec_set}
    remaining = set(exec_set)
    waves = []
    while remaining:
        wave = sorted(
            p for p in remaining
            if phase_deps.get(p, set()).issubset(completed)
        )
        if not wave:
            # Circular dependency fallback — run sequentially
            waves.extend([[p] for p in sorted(remaining)])
            break
        waves.append(wave)
        completed.update(wave)
        remaining -= set(wave)
    return waves


# ---------------------------------------------------------------------------
# Subcommand: setup
# ---------------------------------------------------------------------------

def cmd_setup(args):
    """Parse plan file and compute execution metadata."""
    raw_name = args.plan_name
    plan_file = normalize_plan_file(raw_name)
    plan_name = derive_plan_name(plan_file)

    # Resolve vault path
    vault_path = os.environ.get("OBSIDIAN_VAULT_PATH", "")
    if not vault_path:
        error_exit("OBSIDIAN_VAULT_PATH environment variable is not set")
    vault_root = Path(os.environ.get("OBSIDIAN_VAULT_ROOT", str(Path("~/Primary").expanduser())))
    plan_path = str(Path(vault_path) / "Plans" / plan_file)
    full_plan_path = vault_root / plan_path

    if not full_plan_path.is_file():
        # List available plans for helpful error
        plans_dir = vault_root / vault_path / "Plans"
        available = []
        if plans_dir.is_dir():
            available = [f.name for f in plans_dir.iterdir() if f.name.endswith("Todo.md")]
        error_exit(
            f"Plan file not found: {full_plan_path}\n"
            f"Available plans: {', '.join(available) if available else 'none'}"
        )

    with open(full_plan_path, "r") as f:
        plan_content = f.read()

    phases = extract_phases(plan_content)
    if not phases:
        error_exit(
            f"No phases found in plan file: {plan_file}\n"
            "Expected format: '## Phase N: Title' headers"
        )

    total_phases = len(phases)

    # Determine execution range
    start_phase = args.start_phase or 1
    execution_range = [p["number"] for p in phases if p["number"] >= start_phase]

    # Compute waves (sequential mode = one phase per wave)
    if args.sequential:
        execution_waves = [[p] for p in execution_range]
    else:
        execution_waves = compute_execution_waves(phases, execution_range)

    # Phase content dict
    phase_content = {}
    for p in phases:
        phase_content[str(p["number"])] = extract_phase_content(plan_content, p["number"])

    # Resume detection
    progress_file = Path(".claude/doplan-progress.json")
    resume = {"has_progress": False, "same_plan": False, "completed_phases": [], "first_incomplete": start_phase, "merge_pending": []}
    if progress_file.is_file():
        try:
            with open(progress_file, "r") as f:
                existing = json.load(f)
            resume["has_progress"] = True
            existing_plan = existing.get("plan_file", "")
            existing_branch = existing.get("plan_branch", "")
            plan_branch = f"feat/{plan_name}"
            if existing_plan == plan_file and existing_branch == plan_branch:
                resume["same_plan"] = True
                completed = [
                    p.get("phase_number", p.get("phase_id"))
                    for p in existing.get("phases", [])
                    if p.get("status") == "complete"
                ]
                resume["completed_phases"] = [int(c) for c in completed if c is not None]
                merge_pending = [
                    {"phase": p.get("phase_number", p.get("phase_id")), "pr_number": p.get("pr_number")}
                    for p in existing.get("phases", [])
                    if p.get("status") == "merge_pending"
                ]
                resume["merge_pending"] = merge_pending
                # First incomplete
                all_done = set(resume["completed_phases"])
                for pn in execution_range:
                    if pn not in all_done:
                        resume["first_incomplete"] = pn
                        break
                else:
                    resume["first_incomplete"] = None
        except (json.JSONDecodeError, KeyError):
            pass  # treat as no progress

    # Validate DARKTOWER_HOME for concurrent mode
    darktower_home_missing = False
    concurrent_mode = not args.sequential
    if concurrent_mode and not os.environ.get("DARKTOWER_HOME"):
        darktower_home_missing = True
        concurrent_mode = False

    # Serialize phases for output (convert sets to lists)
    phases_out = []
    for p in phases:
        phases_out.append({
            "number": p["number"],
            "title": p["title"],
            "depends_on": sorted(p["depends_on"]),
            "task_ids": p["task_ids"],
        })

    result = {
        "plan_file": plan_file,
        "plan_name": plan_name,
        "plan_branch": f"feat/{plan_name}",
        "vault_path": vault_path,
        "plan_path": plan_path,
        "total_phases": total_phases,
        "phases": phases_out,
        "execution_waves": execution_waves,
        "phase_content": phase_content,
        "concurrent_mode": concurrent_mode,
        "voice_mode": args.voice,
        "teammate_model": args.teammate_model,
        "team_name": f"doplan-{plan_name}",
        "start_phase": args.start_phase,
        "resume": resume,
    }
    if darktower_home_missing:
        result["darktower_home_warning"] = "DARKTOWER_HOME not set; falling back to sequential mode"
    json_output(result)


# ---------------------------------------------------------------------------
# Subcommand: init-progress
# ---------------------------------------------------------------------------

def cmd_init_progress(args):
    """Create or update doplan-progress.json."""
    progress_file = Path(".claude/doplan-progress.json")

    if args.fresh or not progress_file.exists():
        now = datetime.now(timezone.utc).isoformat()
        progress = {
            "plan_file": args.plan_file,
            "plan_branch": args.plan_branch,
            "started_at": now,
            "plan_started_at": now,
            "total_phases": args.total_phases,
            "team_name": args.team_name or "",
            "teammate_model": args.teammate_model or "sonnet",
            "execution_mode": args.execution_mode or "concurrent",
            "phases": [],
        }
        atomic_json_write(progress_file, progress)

        # Create Obsidian metrics file; store path in doplan-progress.json
        metrics_file_path = None
        if dophase_metrics is not None:
            try:
                metrics_path = dophase_metrics.create_metrics_file(
                    args.plan_file, now, args.teammate_model or "sonnet"
                )
                metrics_file_path = str(metrics_path)
                locked_json_update(progress_file, lambda d: {**d, "metrics_file": metrics_file_path})
            except Exception as exc:
                print(f"Warning: failed to create Obsidian metrics file: {exc}", file=sys.stderr)

        out = {
            "progress_file": str(progress_file),
            "started_at": now,
            "progress": progress,
            "first_incomplete": 1,
            "completed_phases": [],
            "merge_pending_resolved": [],
            "merge_pending_blocked": [],
        }
        if metrics_file_path:
            out["metrics_file"] = metrics_file_path
        json_output(out)
        return  # json_output exits, but guard against refactors

    # Resume path — load existing
    with open(progress_file, "r") as f:
        progress = json.load(f)

    # Backward compatibility auto-fill
    changed = False
    if "team_name" not in progress:
        progress["team_name"] = args.team_name or ""
        changed = True
    if "teammate_model" not in progress:
        progress["teammate_model"] = args.teammate_model or "sonnet"
        changed = True
    if "execution_mode" not in progress:
        progress["execution_mode"] = args.execution_mode or "sequential"
        changed = True
    if "metrics_file" not in progress and dophase_metrics is not None:
        try:
            started_at = progress.get("started_at", datetime.now(timezone.utc).isoformat())
            metrics_path = dophase_metrics.create_metrics_file(
                progress.get("plan_file", args.plan_file),
                started_at,
                progress.get("teammate_model", args.teammate_model or "sonnet"),
            )
            progress["metrics_file"] = str(metrics_path)
            changed = True
        except Exception as exc:
            print(f"Warning: failed to create Obsidian metrics file on resume: {exc}", file=sys.stderr)

    # Check merge-pending phases
    merge_resolved = []
    merge_blocked = []
    for phase in progress.get("phases", []):
        if phase.get("status") != "merge_pending":
            continue
        pr_num = phase.get("pr_number")
        if not pr_num:
            continue
        try:
            result = subprocess.run(
                ["gh", "pr", "view", str(pr_num), "--json", "merged"],
                capture_output=True, text=True, timeout=15,
            )
            if result.returncode == 0:
                pr_data = json.loads(result.stdout)
                if pr_data.get("merged"):
                    phase["status"] = "complete"
                    merge_resolved.append(pr_num)
                    changed = True
                else:
                    merge_blocked.append(pr_num)
        except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
            merge_blocked.append(pr_num)

    if changed:
        atomic_json_write(progress_file, progress)

    # Compute first incomplete
    completed = []
    for p in progress.get("phases", []):
        pnum = p.get("phase_number", p.get("phase_id"))
        if p.get("status") == "complete" and pnum is not None:
            completed.append(int(pnum))

    first_incomplete = 1
    total = progress.get("total_phases", 0)
    for i in range(1, total + 1):
        if i not in completed:
            first_incomplete = i
            break
    else:
        first_incomplete = None

    resume_out = {
        "progress_file": str(progress_file),
        "started_at": progress.get("started_at", ""),
        "progress": progress,
        "first_incomplete": first_incomplete,
        "completed_phases": sorted(completed),
        "merge_pending_resolved": merge_resolved,
        "merge_pending_blocked": merge_blocked,
    }
    if progress.get("metrics_file"):
        resume_out["metrics_file"] = progress["metrics_file"]
    json_output(resume_out)


# ---------------------------------------------------------------------------
# Template rendering
# ---------------------------------------------------------------------------

def render_template(template, variables):
    """Replace ``{{name}}`` placeholders with values from *variables*.

    Only known variable names are substituted — arbitrary double-brace
    patterns (e.g. regex ``{7,}`` or runtime placeholders ``{task_id}``)
    are left untouched.
    """
    result = template
    for name, value in variables.items():
        result = result.replace("{{" + name + "}}", str(value))
    return result


# ---------------------------------------------------------------------------
# Subcommand: spawn-wave
# ---------------------------------------------------------------------------

def _rollback_worktrees(created, init_script):
    """Remove all worktrees in *created* list during failure rollback."""
    for phase_num, wt_path in created:
        if init_script:
            subprocess.run(
                [init_script, "--cleanup", wt_path],
                capture_output=True, text=True, timeout=60,
            )
        subprocess.run(
            ["git", "worktree", "remove", "--force", wt_path],
            capture_output=True, text=True, timeout=60,
        )
        subprocess.run(
            ["git", "branch", "-D", f"doplan-wt-phase-{phase_num}"],
            capture_output=True, text=True, timeout=30,
        )


def cmd_spawn_wave(args):
    """Create worktrees and render spawn prompts for a wave."""
    try:
        wave_phases = [int(p) for p in args.wave_phases.split(",")]
    except ValueError:
        error_exit(f"Invalid --wave-phases value: {args.wave_phases!r} (expected comma-separated integers)")
    plan_branch = args.plan_branch
    cwd = Path.cwd()
    worktree_base = cwd / ".doplan-worktrees"

    # Read phase content mapping
    with open(args.phase_content_file, "r") as f:
        phase_content_map = json.load(f)

    # Read template
    template_path = cwd / ".claude" / "templates" / "doplan-teammate-prompt.md"
    if not template_path.is_file():
        error_exit(f"Template not found: {template_path}")
    with open(template_path, "r") as f:
        template = f.read()

    # Derive plan_name from plan_file for PR target branch
    plan_name = derive_plan_name(args.plan_file)

    # Create worktrees
    created = []
    worktrees = {}

    worktree_base.mkdir(parents=True, exist_ok=True)

    darktower_home = os.environ.get("DARKTOWER_HOME", "")
    init_script = str(Path(darktower_home) / "darktower-worktree-init.sh") if darktower_home else ""

    for phase_num in wave_phases:
        wt_path = worktree_base / f"phase-{phase_num}"
        wt_branch = f"doplan-wt-phase-{phase_num}"

        result = subprocess.run(
            ["git", "worktree", "add", "-b", wt_branch, wt_path, plan_branch],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            _rollback_worktrees(created, init_script)
            error_exit(f"Failed to create worktree for phase {phase_num}: {result.stderr.strip()}")

        created.append((phase_num, wt_path))

        # Provision with darktower init script if available
        if init_script:
            prov = subprocess.run(
                [init_script, "--worktree", wt_path, "--source", cwd],
                capture_output=True, text=True, timeout=120,
            )
            if prov.returncode != 0:
                _rollback_worktrees(created, init_script)
                error_exit(f"Failed to provision worktree for phase {phase_num}: {prov.stderr.strip()}")

        worktrees[str(phase_num)] = str(wt_path.resolve())

    # Seed each worktree's dophase-progress.json with metrics_file if present
    main_progress = locked_json_read(cwd / ".claude" / "doplan-progress.json")
    metrics_file_path = main_progress.get("metrics_file")
    if metrics_file_path:
        for phase_num in wave_phases:
            wt_path = Path(worktrees[str(phase_num)])
            seed_path = wt_path / ".claude" / "dophase-progress.json"
            try:
                atomic_json_write(seed_path, {"metrics_file": metrics_file_path})
            except Exception as exc:
                print(
                    f"Warning: failed to seed dophase-progress.json for phase {phase_num}: {exc}",
                    file=sys.stderr,
                )

    # Render per-phase prompts
    prompts = {}
    for phase_num in wave_phases:
        pn = str(phase_num)
        phase_content = phase_content_map.get(pn, "")
        variables = {
            "plan_file": args.plan_file,
            "phase_num": pn,
            "vault_path": args.vault_path,
            "plan_path": args.plan_path,
            "plan_branch": plan_branch,
            "plan_name": plan_name,
            "teammate_model": args.teammate_model,
            "phase_content": phase_content,
            "worktree_path": worktrees[pn],
            "wave_num": str(args.wave_num),
            "max_attempts": "3",
            "retry_context": "",
        }
        prompts[pn] = render_template(template, variables)

    json_output({"worktrees": worktrees, "prompts": prompts})


# ---------------------------------------------------------------------------
# Subcommand: cleanup-wave
# ---------------------------------------------------------------------------

def cmd_cleanup_wave(args):
    """Remove worktrees for a completed wave."""
    try:
        worktree_map = json.loads(args.worktrees)
    except json.JSONDecodeError as e:
        error_exit(f"Invalid --worktrees JSON: {e}")

    darktower_home = os.environ.get("DARKTOWER_HOME", "")
    cleanup_script = str(Path(darktower_home) / "darktower-worktree-init.sh") if darktower_home else ""

    cleaned = []
    failed = []

    for phase_num_str, wt_path in worktree_map.items():
        phase_num = int(phase_num_str)

        # Run cleanup script if available
        if cleanup_script:
            subprocess.run(
                [cleanup_script, "--cleanup", wt_path],
                capture_output=True, text=True, timeout=60,
            )

        # Remove git worktree
        result = subprocess.run(
            ["git", "worktree", "remove", wt_path, "--force"],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            failed.append(phase_num)
            continue

        # Delete temporary branch
        subprocess.run(
            ["git", "branch", "-D", f"doplan-wt-phase-{phase_num}"],
            capture_output=True, text=True, timeout=30,
        )
        cleaned.append(phase_num)

    # Remove empty parent directory
    if worktree_map:
        wt_base = Path(next(iter(worktree_map.values()))).parent
        try:
            wt_base.rmdir()
        except OSError:
            pass

    # Update progress file to remove worktree_paths if present
    progress_file = Path(".claude/doplan-progress.json")
    if progress_file.exists():
        try:
            def remove_worktree_paths(data):
                data.pop("worktree_paths", None)
                return data
            locked_json_update(progress_file, remove_worktree_paths)
        except Exception:
            pass  # non-critical

    json_output({"cleaned": sorted(cleaned), "failed": sorted(failed)})


# ---------------------------------------------------------------------------
# Subcommand: record-result
# ---------------------------------------------------------------------------

def git_commit_timestamps(branch):
    """Get first and last commit timestamps from a branch's unique commits.

    Returns (started_at, completed_at) as ISO 8601 strings, or (None, None)
    if git history is unavailable.
    """
    if not branch:
        return None, None
    try:
        # Get commits unique to this branch (not on plan branch or dev)
        result = subprocess.run(
            ["git", "log", "--format=%aI", "--reverse", branch,
             "--not", "--remotes=origin/dev", "--remotes=origin/main"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0 or not result.stdout.strip():
            # Fallback: just get all commits on the branch
            result = subprocess.run(
                ["git", "log", "--format=%aI", "--reverse", branch, "-20"],
                capture_output=True, text=True, timeout=10,
            )
        if result.returncode != 0 or not result.stdout.strip():
            return None, None
        timestamps = result.stdout.strip().split("\n")
        return timestamps[0], timestamps[-1]
    except Exception:
        return None, None


def write_synthetic_phase_progress(phase_num, plan_file, tasks_completed,
                                   feature_branch, pr_number,
                                   _emit_warning=True):
    """Write synthetic dophase-progress-phase-{N}.json as fallback.

    Skips writing if the file already exists (harvested real timing data
    takes precedence over synthetic timestamps).

    When worktree progress was missing, derives approximate start/end times
    from git commit timestamps on the feature branch. Falls back to current
    time only if git history is also unavailable.

    .. deprecated:: Use Obsidian metrics file (dophase_metrics.py) instead.

    :param _emit_warning: Internal callers (cmd_record_result) pass False to
        avoid per-phase stderr spam during normal plan execution. External
        callers still see the deprecation warning.
    """
    if _emit_warning:
        print(
            "DEPRECATED: write_synthetic_phase_progress() — timing data now stored in"
            " Obsidian metrics file. Will be removed in a future release.",
            file=sys.stderr,
        )
    out_path = Path(f".claude/dophase-progress-phase-{phase_num}.json")
    if out_path.exists():
        return str(out_path)  # Harvested data already present

    # Try to derive timing from git commits on the feature branch
    git_start, git_end = git_commit_timestamps(feature_branch)
    now = datetime.now(timezone.utc).isoformat()
    started_at = git_start or now
    completed_at = git_end or now

    tasks = [
        {"task_id": tid, "status": "success", "completed_at": completed_at}
        for tid in (tasks_completed or [])
    ]
    task_count = len(tasks)
    progress = {
        "phase_id": str(phase_num),
        "plan_file": plan_file or "",
        "started_at": started_at,
        "completed_at": completed_at,
        "feature_branch": feature_branch or "",
        "pr_number": pr_number,
        "tasks": tasks,
        "total_tasks": task_count,
        "completed_tasks": task_count,
        "timing_source": "git_commits" if git_start else "synthetic",
    }
    atomic_json_write(out_path, progress)
    return str(out_path)


def cmd_record_result(args):
    """Record phase completion/failure in progress file."""
    progress_file = Path(".claude/doplan-progress.json")
    phase_num = args.phase_num
    status = args.status

    tasks_completed = []
    if args.tasks_completed:
        tasks_completed = [t.strip() for t in args.tasks_completed.split(",")
                          if t.strip()]

    now = datetime.now(timezone.utc).isoformat()

    def updater(data):
        phases = data.setdefault("phases", [])
        phase_entry = None
        for p in phases:
            if p.get("phase_number") == phase_num:
                phase_entry = p
                break
        if phase_entry is None:
            phase_entry = {"phase_number": phase_num}
            phases.append(phase_entry)

        phase_entry["status"] = status
        if args.pr_number is not None:
            phase_entry["pr_number"] = args.pr_number
        if args.pr_merged:
            phase_entry["pr_merged"] = True
        if tasks_completed:
            phase_entry["tasks_completed"] = tasks_completed
        if args.total_tasks is not None:
            phase_entry["total_tasks"] = args.total_tasks
        if args.error:
            phase_entry["error"] = args.error
        if args.failed_task:
            phase_entry["failed_task"] = args.failed_task
        if args.attempt is not None:
            phase_entry["attempt"] = args.attempt
        if args.worktree_path:
            phase_entry["worktree_path"] = args.worktree_path
        if args.feature_branch:
            phase_entry["feature_branch"] = args.feature_branch
        if status == "complete":
            phase_entry["completed_at"] = now
        return data

    locked_json_update(progress_file, updater)

    synthetic_written = False
    metrics_file_stamped = False
    if status == "complete":
        # Stamp phase completion in the Obsidian metrics file: flip Status to
        # completed and record the Completed / Branch / PR metadata.
        if dophase_metrics is not None:
            try:
                progress_data = locked_json_read(progress_file) or {}
                metrics_file = progress_data.get("metrics_file")
                if metrics_file:
                    dophase_metrics.record_phase_complete(
                        Path(metrics_file),
                        phase_num,
                        branch=args.feature_branch or None,
                        pr_number=args.pr_number,
                    )
                    metrics_file_stamped = True
            except Exception as exc:
                print(
                    f"Warning: failed to stamp phase {phase_num} complete in "
                    f"Obsidian metrics file: {exc}",
                    file=sys.stderr,
                )

        write_synthetic_phase_progress(
            phase_num, args.plan_file, tasks_completed,
            args.feature_branch, args.pr_number,
            _emit_warning=False,
        )
        synthetic_written = True

    json_output({
        "phase_number": phase_num,
        "status": status,
        "progress_file_updated": True,
        "synthetic_progress_written": synthetic_written,
        "metrics_file_stamped": metrics_file_stamped,
    })


# ---------------------------------------------------------------------------
# Subcommand: update-plan
# ---------------------------------------------------------------------------

def cmd_update_plan(args):
    """Mark a task complete in the Obsidian plan file."""
    vault_root = Path(
        os.environ.get("OBSIDIAN_VAULT_ROOT", str(Path.home() / "Primary"))
    )
    plan_abs = vault_root / args.plan_path

    if not plan_abs.is_file():
        error_exit(f"Plan file not found: {plan_abs}")

    content = plan_abs.read_text()
    task_id = args.task_id
    summary = args.summary
    commit_id = args.commit_id

    # Match unchecked checkbox line for this task_id
    # Use [ \t]* (not \s*) to avoid matching across newlines in MULTILINE
    pattern = re.compile(
        r"^([ \t]*[-*][ \t]*)\[ \][ \t]*" + re.escape(task_id) + r"\b",
        re.MULTILINE,
    )
    match = pattern.search(content)

    if not match:
        already_pattern = re.compile(
            r"^([ \t]*[-*][ \t]*)\[x\][ \t]*" + re.escape(task_id) + r"\b",
            re.MULTILINE,
        )
        if already_pattern.search(content):
            json_output({
                "task_id": task_id,
                "updated": False,
                "note": "Task already checked",
                "file_path": str(plan_abs),
            })
        else:
            json_output({
                "task_id": task_id,
                "updated": False,
                "note": "Task ID not found in plan",
                "file_path": str(plan_abs),
            })
        return  # guard against json_output refactors removing sys.exit

    # Find the full line boundaries
    line_start = content.rfind("\n", 0, match.start()) + 1
    line_end = content.find("\n", match.start())
    if line_end == -1:
        line_end = len(content)

    original_line = content[line_start:line_end]
    updated_line = original_line.replace("[ ]", "[x]", 1)
    if summary and commit_id:
        updated_line += f" \u2713 {summary} ({commit_id})"

    new_content = content[:line_start] + updated_line + content[line_end:]

    atomic_write(plan_abs, new_content)

    json_output({
        "task_id": task_id,
        "updated": True,
        "file_path": str(plan_abs),
    })


# ---------------------------------------------------------------------------
# Subcommand: merge-wave
# ---------------------------------------------------------------------------

def _update_phase_status(progress_file, phase_str, *, merged=False, conflict=False):
    """Update a single phase's merge status in the progress file."""
    def _updater(data):
        for p in data.get("phases", []):
            if str(p.get("phase_number")) == phase_str:
                if conflict:
                    p["status"] = "merge_conflict"
                if merged:
                    p["pr_merged"] = True
        return data
    locked_json_update(progress_file, _updater)


def cmd_merge_wave(args):
    """Merge completed phase PRs into the plan branch."""
    try:
        phase_prs = json.loads(args.phase_prs)
    except json.JSONDecodeError as e:
        error_exit(f"Invalid --phase-prs JSON: {e}")

    plan_branch = args.plan_branch
    progress_file = Path(".claude/doplan-progress.json")

    merged = {}
    conflicts = {}

    for phase_str in sorted(phase_prs.keys(), key=int):
        pr_number = phase_prs[phase_str]
        result = subprocess.run(
            ["gh", "pr", "merge", str(pr_number), "--merge"],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            conflicts[phase_str] = result.stderr.strip() or result.stdout.strip()
            if progress_file.exists():
                _update_phase_status(progress_file, phase_str, conflict=True)
            continue

        merged[phase_str] = pr_number
        if progress_file.exists():
            _update_phase_status(progress_file, phase_str, merged=True)

    # Stash uncommitted changes if any
    stashed = False
    status_result = subprocess.run(
        ["git", "status", "--porcelain"],
        capture_output=True, text=True, timeout=30,
    )
    if status_result.stdout.strip():
        subprocess.run(
            ["git", "stash", "push", "-m", "doplan: auto-stash before branch sync"],
            capture_output=True, text=True, timeout=30,
        )
        stashed = True

    # Sync plan branch
    branch_synced = False
    fetch = subprocess.run(
        ["git", "fetch", "origin", plan_branch],
        capture_output=True, text=True, timeout=60,
    )
    if fetch.returncode == 0:
        checkout = subprocess.run(
            ["git", "checkout", plan_branch],
            capture_output=True, text=True, timeout=30,
        )
        if checkout.returncode == 0:
            pull = subprocess.run(
                ["git", "pull", "origin", plan_branch],
                capture_output=True, text=True, timeout=60,
            )
            branch_synced = pull.returncode == 0

    # Unstash if we stashed
    stash_pop_failed = False
    if stashed:
        pop_result = subprocess.run(
            ["git", "stash", "pop"],
            capture_output=True, text=True, timeout=30,
        )
        if pop_result.returncode != 0:
            stash_pop_failed = True

    json_output({
        "merged": merged,
        "conflicts": conflicts,
        "branch_synced": branch_synced,
        "stash_pop_failed": stash_pop_failed,
    })


# ---------------------------------------------------------------------------
# Subcommand: cleanup-phase-prs
# ---------------------------------------------------------------------------

def _resolve_phase_branch(phase):
    """Resolve the actual feature branch for a phase.

    Priority: query PR head branch via gh > progress feature_branch > fallback.
    """
    pr_number = phase.get("pr_number")
    if pr_number:
        try:
            result = subprocess.run(
                ["gh", "pr", "view", str(pr_number), "--json", "headRefName", "-q", ".headRefName"],
                capture_output=True, text=True, timeout=15,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
    stored = phase.get("feature_branch")
    if stored:
        return stored
    return f"doplan-wt-phase-{phase['phase_number']}"


def cmd_cleanup_phase_prs(args):
    """Close phase-specific PRs and delete their remote and local branches."""
    progress_file = Path(".claude/doplan-progress.json")
    if not progress_file.exists():
        error_exit("No doplan-progress.json found")

    with open(progress_file, "r") as f:
        data = json.load(f)

    phases = data.get("phases", [])
    closed = []
    deleted = []
    errors = []

    for phase in phases:
        pr_number = phase.get("pr_number")
        branch = _resolve_phase_branch(phase)

        # Close the phase PR if it exists
        if pr_number:
            try:
                result = subprocess.run(
                    ["gh", "pr", "close", str(pr_number), "--comment",
                     "Closed: merged into plan branch. Final PR created targeting dev."],
                    capture_output=True, text=True, timeout=30,
                )
                if result.returncode == 0:
                    closed.append({"phase": phase["phase_number"], "pr": pr_number})
                else:
                    errors.append({
                        "phase": phase["phase_number"],
                        "action": "close_pr",
                        "error": result.stderr.strip(),
                    })
            except (subprocess.TimeoutExpired, FileNotFoundError) as e:
                errors.append({
                    "phase": phase["phase_number"],
                    "action": "close_pr",
                    "error": str(e),
                })

        # Delete the remote branch
        try:
            result = subprocess.run(
                ["git", "push", "origin", "--delete", branch],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0:
                deleted.append({"phase": phase["phase_number"], "branch": branch, "scope": "remote"})
            else:
                if "remote ref does not exist" in result.stderr:
                    deleted.append({"phase": phase["phase_number"], "branch": branch, "note": "already_deleted"})
                else:
                    errors.append({
                        "phase": phase["phase_number"],
                        "action": "delete_remote_branch",
                        "error": result.stderr.strip(),
                    })
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            errors.append({
                "phase": phase["phase_number"],
                "action": "delete_remote_branch",
                "error": str(e),
            })

        # Delete the local branch
        try:
            result = subprocess.run(
                ["git", "branch", "-D", branch],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0:
                deleted.append({"phase": phase["phase_number"], "branch": branch, "scope": "local"})
            else:
                if "not found" not in result.stderr:
                    errors.append({
                        "phase": phase["phase_number"],
                        "action": "delete_local_branch",
                        "error": result.stderr.strip(),
                    })
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            errors.append({
                "phase": phase["phase_number"],
                "action": "delete_local_branch",
                "error": str(e),
            })

    json_output({
        "prs_closed": closed,
        "branches_deleted": deleted,
        "errors": errors,
    })


# ---------------------------------------------------------------------------
# Subcommand: complete
# ---------------------------------------------------------------------------

def cmd_complete(args):
    """Finalize plan execution with timing metrics."""
    plan_file = args.plan_file
    started_at = args.started_at
    status = args.status
    teammate_model = args.teammate_model

    # Finalize Obsidian metrics file if present
    metrics_file_path = None
    progress_data = locked_json_read(Path(".claude/doplan-progress.json"))
    metrics_file_str = progress_data.get("metrics_file")
    if metrics_file_str and dophase_metrics is not None:
        metrics_file_path = Path(metrics_file_str)
        try:
            dophase_metrics.finalize_metrics(metrics_file_path, status, None)
        except Exception as exc:
            print(f"Warning: failed to finalize Obsidian metrics file: {exc}", file=sys.stderr)

    # Collect dophase-progress-phase-*.json files
    phase_files = sorted(Path(".claude").glob("dophase-progress-phase-*.json"))
    phase_timings = []

    for pf in phase_files:
        try:
            with open(pf, "r") as f:
                pdata = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue

        phase_id = pdata.get("phase_id", "")
        p_started = pdata.get("started_at", "")
        p_completed = pdata.get("completed_at", "")

        phase_duration = None
        if p_started and p_completed:
            try:
                t_start = datetime.fromisoformat(p_started.replace("Z", "+00:00"))
                t_end = datetime.fromisoformat(p_completed.replace("Z", "+00:00"))
                phase_duration = (t_end - t_start).total_seconds()
            except (ValueError, TypeError):
                pass

        task_durations = []
        for task in pdata.get("tasks", []):
            t_started = task.get("started_at", "")
            t_completed = task.get("completed_at", "")
            if t_started and t_completed:
                try:
                    ts = datetime.fromisoformat(t_started.replace("Z", "+00:00"))
                    te = datetime.fromisoformat(t_completed.replace("Z", "+00:00"))
                    task_durations.append((te - ts).total_seconds())
                except (ValueError, TypeError):
                    pass

        phase_timings.append({
            "phase_id": phase_id,
            "duration_seconds": phase_duration,
            "task_count": len(pdata.get("tasks", [])),
            "task_durations": task_durations,
        })

    # Compute total duration
    total_duration = None
    if started_at:
        try:
            t_start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            t_end = datetime.now(timezone.utc)
            total_duration = (t_end - t_start).total_seconds()
        except (ValueError, TypeError):
            pass

    # Find fastest/slowest phases
    valid_phases = [p for p in phase_timings if p["duration_seconds"] is not None]
    fastest = None
    slowest = None
    if valid_phases:
        fastest = min(valid_phases, key=lambda p: p["duration_seconds"])["phase_id"]
        slowest = max(valid_phases, key=lambda p: p["duration_seconds"])["phase_id"]

    # Average task duration
    all_task_durations = []
    for p in phase_timings:
        all_task_durations.extend(p["task_durations"])
    avg_task_duration = (
        sum(all_task_durations) / len(all_task_durations)
        if all_task_durations else None
    )

    # Invoke metrics_push.py
    metrics_cmd = [
        "uv", "run", ".claude/scripts/metrics_push.py",
        "--plan-file", plan_file,
        "--status", status,
        "--started-at", started_at,
    ]
    if teammate_model:
        metrics_cmd.extend(["--teammate-model", teammate_model])
    if metrics_file_path and metrics_file_path.exists():
        metrics_cmd.extend(["--metrics-file", str(metrics_file_path)])

    metrics_status = "skipped"
    try:
        result = subprocess.run(
            metrics_cmd, capture_output=True, text=True, timeout=30,
        )
        exit_map = {0: "pushed", 2: "backed_up", 3: "skipped"}
        metrics_status = exit_map.get(result.returncode, "failed")
    except subprocess.TimeoutExpired:
        metrics_status = "timeout"
    except FileNotFoundError:
        metrics_status = "skipped"

    # Delete progress file on successful completion
    progress_file = Path(".claude/doplan-progress.json")
    if status == "completed" and progress_file.exists():
        progress_file.unlink()

    json_output({
        "metrics_status": metrics_status,
        "total_duration": total_duration,
        "phases": phase_timings,
        "fastest_phase": fastest,
        "slowest_phase": slowest,
        "avg_task_duration": avg_task_duration,
    })


# ---------------------------------------------------------------------------
# Subcommand: recover
# ---------------------------------------------------------------------------

def cmd_recover(args):
    """Attempt recovery from failed plan state."""
    progress_file = Path(".claude/doplan-progress.json")
    if not progress_file.exists():
        error_exit("No doplan-progress.json found — nothing to recover")

    # Read under shared lock for consistency
    progress = locked_json_read(progress_file)

    plan_file = progress.get("plan_file", "")
    teammate_model = progress.get("teammate_model", "")
    started_at = progress.get("started_at", progress.get("plan_started_at", ""))

    phases_recovered = []
    phases_already_present = []
    phases_missing_pr = []
    synthetic_files_written = []

    for phase_entry in progress.get("phases", []):
        phase_num = phase_entry.get("phase_number")
        if phase_num is None:
            continue

        pr_number = phase_entry.get("pr_number")
        synth_path = Path(f".claude/dophase-progress-phase-{phase_num}.json")

        # Check if progress file already exists
        if synth_path.exists():
            phases_already_present.append(phase_num)
            continue

        if not pr_number:
            phases_missing_pr.append(phase_num)
            continue

        # Query PR for timestamps
        try:
            result = subprocess.run(
                ["gh", "pr", "view", str(pr_number),
                 "--json", "createdAt,mergedAt,merged,title,number"],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode != 0:
                phases_missing_pr.append(phase_num)
                continue
            pr_data = json.loads(result.stdout)
        except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
            phases_missing_pr.append(phase_num)
            continue

        created_at = pr_data.get("createdAt", "")
        merged_at = pr_data.get("mergedAt", "")
        tasks_completed = phase_entry.get("tasks_completed", [])

        if not args.dry_run:
            # Write synthetic progress file
            now = datetime.now(timezone.utc).isoformat()
            tasks = [
                {
                    "task_id": tid,
                    "status": "success",
                    "completed_at": merged_at or now,
                }
                for tid in tasks_completed
            ]
            synthetic = {
                "phase_id": str(phase_num),
                "plan_file": plan_file,
                "started_at": created_at or now,
                "completed_at": merged_at or now,
                "feature_branch": phase_entry.get("feature_branch", ""),
                "pr_number": pr_number,
                "tasks": tasks,
                "total_tasks": len(tasks),
                "completed_tasks": len(tasks),
            }
            atomic_json_write(synth_path, synthetic)
            synthetic_files_written.append(str(synth_path))

        phases_recovered.append(phase_num)

    # Push metrics if requested
    metrics_pushed = False
    if args.push_metrics and not args.dry_run:
        metrics_cmd = [
            "uv", "run", ".claude/scripts/metrics_push.py",
            "--plan-file", plan_file,
            "--status", "completed",
            "--started-at", started_at,
        ]
        if teammate_model:
            metrics_cmd.extend(["--teammate-model", teammate_model])
        try:
            result = subprocess.run(
                metrics_cmd, capture_output=True, text=True, timeout=30,
            )
            metrics_pushed = result.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

    json_output({
        "phases_recovered": sorted(phases_recovered),
        "phases_already_present": sorted(phases_already_present),
        "phases_missing_pr": sorted(phases_missing_pr),
        "synthetic_files_written": synthetic_files_written,
        "metrics_pushed": metrics_pushed,
        "notes": "Learning observations cannot be recovered from PR data alone",
    })


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        prog="doplan_driver",
        description="Deterministic orchestration driver for /doplan pipeline",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # setup
    p_setup = sub.add_parser("setup", help="Parse plan file and compute execution metadata")
    p_setup.add_argument("plan_name", metavar="plan-name", help="Plan name (e.g. 'Customer', 'SoapAuthTodo.md')")
    p_setup.add_argument("--voice", action="store_true", default=False)
    p_setup.add_argument("--start-phase", type=int, default=None)
    p_setup.add_argument("--teammate-model", default="sonnet", choices=["sonnet", "opus", "haiku"])
    p_setup.add_argument("--sequential", action="store_true", default=False)
    p_setup.set_defaults(func=cmd_setup)

    # init-progress
    p_init = sub.add_parser("init-progress", help="Create or update doplan-progress.json")
    p_init.add_argument("--plan-file", required=True)
    p_init.add_argument("--plan-branch", required=True)
    p_init.add_argument("--total-phases", type=int, required=True)
    p_init.add_argument("--team-name", default=None)
    p_init.add_argument("--teammate-model", default=None)
    p_init.add_argument("--execution-mode", choices=["concurrent", "sequential"], default=None)
    p_init.add_argument("--fresh", action="store_true", default=False)
    p_init.set_defaults(func=cmd_init_progress)

    # spawn-wave
    p_sw = sub.add_parser("spawn-wave", help="Create worktrees and render spawn prompts")
    p_sw.add_argument("--wave-phases", required=True, help="Comma-separated phase numbers")
    p_sw.add_argument("--plan-branch", required=True)
    p_sw.add_argument("--plan-file", required=True)
    p_sw.add_argument("--vault-path", required=True)
    p_sw.add_argument("--plan-path", required=True)
    p_sw.add_argument("--teammate-model", default="sonnet")
    p_sw.add_argument("--wave-num", type=int, required=True)
    p_sw.add_argument("--phase-content-file", required=True, help="Path to JSON file with phase content mapping")
    p_sw.set_defaults(func=cmd_spawn_wave)

    # record-result
    p_rr = sub.add_parser("record-result", help="Record phase completion/failure")
    p_rr.add_argument("--phase-num", type=int, required=True, dest="phase_num")
    p_rr.add_argument("--status", required=True, choices=["complete", "failed", "merge_conflict"])
    p_rr.add_argument("--plan-file", default=None, dest="plan_file")
    p_rr.add_argument("--pr-number", type=int, default=None, dest="pr_number")
    p_rr.add_argument("--pr-merged", action="store_true", default=False, dest="pr_merged")
    p_rr.add_argument("--tasks-completed", default=None, dest="tasks_completed")
    p_rr.add_argument("--total-tasks", type=int, default=None, dest="total_tasks")
    p_rr.add_argument("--error", default=None)
    p_rr.add_argument("--failed-task", default=None, dest="failed_task")
    p_rr.add_argument("--attempt", type=int, default=None)
    p_rr.add_argument("--worktree-path", default=None, dest="worktree_path")
    p_rr.add_argument("--feature-branch", default=None, dest="feature_branch")
    p_rr.set_defaults(func=cmd_record_result)

    # update-plan
    p_up = sub.add_parser("update-plan", help="Mark tasks/phases complete in plan file")
    p_up.add_argument("--plan-path", required=True, dest="plan_path")
    p_up.add_argument("--task-id", required=True, dest="task_id")
    p_up.add_argument("--summary", required=True)
    p_up.add_argument("--commit-id", required=True, dest="commit_id")
    p_up.set_defaults(func=cmd_update_plan)

    # merge-wave
    p_mw = sub.add_parser("merge-wave", help="Merge completed phase branches")
    p_mw.add_argument("--phase-prs", required=True, dest="phase_prs",
                       help='JSON string: {"2": 125, "3": 126}')
    p_mw.add_argument("--plan-branch", required=True, dest="plan_branch")
    p_mw.set_defaults(func=cmd_merge_wave)

    # cleanup-wave
    p_cw = sub.add_parser("cleanup-wave", help="Remove worktrees for completed wave")
    p_cw.add_argument("--worktrees", required=True, help="JSON string mapping phase_num to worktree path")
    p_cw.set_defaults(func=cmd_cleanup_wave)

    # cleanup-phase-prs
    p_cp = sub.add_parser("cleanup-phase-prs", help="Close phase PRs and delete remote branches")
    p_cp.set_defaults(func=cmd_cleanup_phase_prs)

    # complete
    p_co = sub.add_parser("complete", help="Finalize plan execution")
    p_co.add_argument("--plan-file", required=True, dest="plan_file")
    p_co.add_argument("--started-at", required=True, dest="started_at")
    p_co.add_argument("--teammate-model", default=None, dest="teammate_model")
    p_co.add_argument("--status", required=True, choices=["completed", "failed"],
                       dest="status")
    p_co.set_defaults(func=cmd_complete)

    # recover
    p_re = sub.add_parser("recover", help="Attempt recovery from failed state")
    p_re.add_argument("plan_name", metavar="plan-name", help="Plan name to recover")
    p_re.add_argument("--push-metrics", action="store_true", default=False,
                       dest="push_metrics")
    p_re.add_argument("--dry-run", action="store_true", default=False,
                       dest="dry_run")
    p_re.set_defaults(func=cmd_recover)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
