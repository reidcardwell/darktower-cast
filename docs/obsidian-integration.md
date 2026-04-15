# Obsidian Integration

## Why Obsidian?

Dark Tower plans live in [Obsidian](https://obsidian.md) — a local-first, plain-markdown knowledge vault. The design choice is deliberate: **plans are living documents**, not transient artifacts. They accumulate phase annotations, completion stamps, and commit hashes as execution unfolds, and they're readable (and editable) by humans at every step.

## Where plans live

Every registered project has a vault sub-path, for example:

```
<vault>/Plans/BuildABlogTodo.md
<vault>/Plans/RefactorAuthTodo.md
<vault>/Plans/Archive/...
```

The path is configured per-project via an `OBSIDIAN_VAULT_PATH` environment variable (e.g., `~/Primary/Efforts/Work/MyProject`). The driver reads from and writes to files relative to this root.

## How agents read and write plans

Claude Code's MCP (Model Context Protocol) server for Obsidian exposes vault operations as tools. You'll see them referenced throughout the agent definitions in this repo:

| Tool | Purpose |
|------|---------|
| `mcp__obsidian__read_note` | Read a note by vault-relative path |
| `mcp__obsidian__write_note` | Write or overwrite a note |
| `mcp__obsidian__patch_note` | Append to a specific heading within a note |
| `mcp__obsidian__list_directory` | List notes under a folder |

The agents here are written assuming these tools are available. Examples:

- `phase-getter.md` calls `mcp__obsidian__read_note` to pull phase content out of a plan file.
- `plan-updater.md` calls `mcp__obsidian__patch_note` to stamp task completion annotations (`✅ Completed: {timestamp}`, `commit: {hash}`) under each task bullet.
- `vault-validator.md` calls `mcp__obsidian__list_directory` to confirm the vault is reachable before a run begins.

## Could you use something else?

Yes — the architecture isn't Obsidian-specific. Any backing store with comparable operations (read, write, append-at-heading, list) would work: a Git repository of plain markdown, a Notion workspace wrapped in an MCP server, or a bespoke filesystem hierarchy. Obsidian is convenient because:

1. It's local, plain-text, and version-controllable.
2. It has a mature MCP server with a small, well-scoped tool surface.
3. Graph view makes cross-plan relationships navigable for humans.

Swapping the backing store would mean rewriting the `mcp__obsidian__*` invocations in the agent definitions to target whatever equivalent tool surface your MCP server exposes.

## What the driver expects

From the driver's perspective, a plan is just a markdown string parsed by the routines in `scripts/doplan_driver.py` (`extract_phases`, `parse_depends_on`, etc.). The Obsidian layer is how that string gets *fetched* — but the parser is agnostic to source. If you built a file-reading shim that skipped MCP entirely, the downstream pipeline would be unchanged.
