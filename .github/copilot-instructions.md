# Copilot Instructions — Eric Cartman (Meta Prompt Library)

## Purpose
Eric Cartman is a **meta-prompt library** — a portable scaffold of agentic development artifacts (skills, agents, instructions, prompts) that can be dropped into any project to bootstrap AI coding assistant workflows. It works with GitHub Copilot, Claude Code, Cursor, and other AI IDEs.

## Repository Layout

```
.github/
├── copilot-instructions.md   ← YOU ARE HERE (root AI context)
├── agents/                   # Persistent agent personas (e.g., eric-cartman.md)
├── instructions/             # File-pattern-scoped rules (applyTo globs)
├── prompts/                  # Reusable prompt templates
├── references/               # Reference docs (brand guidelines, etc.)
├── skills/                   # Portable skills for GitHub Copilot
│   └── <skill-name>/SKILL.md
└── sessions/                 # Session logs (generated)

.claude/
├── CLAUDE.md                 # Claude Code root context
├── mcp.json                  # MCP server config (gitignored)
├── settings.local.json       # Claude Code permissions (gitignored)
├── mcp-servers/              # Vendored MCP servers (gitignored)
└── skills/                   # Claude Code–specific skills (gitignored)
```

> `.github/` is the open-source, portable scaffold. `.claude/` is personal/local config (not git-tracked except CLAUDE.md).

## Audience & Tooling
- **Primary audience**: Open-source community — skills must be self-documenting, contributor-friendly, and broadly compatible.
- **Supported AI tools**: GitHub Copilot (VS Code) and Claude Code (CLI). Skills should work in both where possible.
- **Known gaps**: Obsidian-related workflows need more skill coverage.

## Non-Negotiables
- Never commit secrets, API keys, or tokens. Use Python `keyring` (Windows Credential Manager) under `automation/*` service names. Fallback cascade: env vars → keyring. `.env` files should not contain secrets.
- Keep skills portable — no hardcoded absolute paths or machine-specific assumptions.
- Every skill must have a `SKILL.md` with clear purpose, triggers, and workflow.
- Prefer cross-platform commands (PowerShell + CI-friendly). Avoid bash-only scripts.
- **Obsidian vault operations** must go through the `obsidian` skill (`.github/skills/obsidian/scripts/obsidian.py`). Never write to the vault via raw filesystem, temp scripts, or other skills' scripts. Read the skill's SKILL.md for usage patterns.

## Skill Authoring Conventions
- **Location**: `.github/skills/<kebab-case-name>/SKILL.md`
- **Size**: Target 100–500 lines. Split oversized skills into composable parts.
- **Structure**: Purpose → When to Use → Workflow (numbered steps) → Output Format → Rules
- **Naming**: Folder names are `kebab-case`. Skill titles are human-readable.
- **Composability**: Skills can invoke other skills (e.g., `skill-reflection` as a final step).
- **Reflection step**: Every new skill should end its workflow with a composable call to `skill-reflection` so friction is captured and the skill can improve over time.
- **Scripts**: Place helper scripts in `<skill>/scripts/`. Python preferred for cross-platform.
- **No duplication**: If a rule exists in `copilot-instructions.md`, skills reference it — don't repeat it.

## Writing Style for AI Artifacts
- Concise, imperative tone. Rules over explanations.
- Use tables for structured data (triggers, outputs, checks).
- Code examples only when the pattern isn't obvious.
- Include `## When to Use` with concrete trigger phrases the user might say.
- Include `## Related Skills` to help discoverability.

## Change Hygiene
- Keep changes focused on the requested task.
- Do not reformat unrelated files.
- **README rule**: any change to the skill set — add, remove, rename, or a shift in what a skill does — updates **both** READMEs in the same commit, never as a follow-up:
  - `README.md` (root) — the Complete Skill Index table, the Repository Structure tree, and the numbered deep-dive section if the skill has one (renumber the rest when inserting or deleting).
  - `.github/skills/README.md` — the grouped index table.
  - Sweep for stale references to a removed or renamed skill: `## Related Skills` sections in other `SKILL.md` files, the meta-skills list in this file, and the icon map in `.github/skills/remote-skills-api/ui.html`.
  - Structural changes count too: new or removed directories under `.github/` or `.claude/`, or a change in what is gitignored, means the tree and its trailing note are updated.
  - Verify against the filesystem (`ls .github/skills/`), not from memory. Both files drifted badly once because this was treated as optional — the index listed six skills that never existed while omitting ten real ones.
- When a skill is added, deleted, or modified, also review `.github/skills/remote-skills-api/` and update it if the change affects remote discovery, invocation, examples, or user-facing behavior.
- Test skills by invoking them before marking complete.

## Browser Skill Artifact Cleanup
Skills that use Playwright MCP (rbc-banking, scotia-banking, cibc-banking, edge-banking, zehrs-grocery, used-car-search) generate temp artifacts:
- `.playwright-mcp/` — console logs, page snapshots (`.yml`), screenshots (`.png`, `.jpeg`). Purge contents at end of each run.
- Loose files in project root — screenshots, markdown dumps, or HTML files saved during exploration. Delete before finishing.

**Rule:** Every browser-using skill must clean up after itself. At the end of a successful run (or after reporting results), run:
```powershell
Remove-Item -Force -ErrorAction SilentlyContinue "$PWD/.playwright-mcp/*"
```
And delete any other temp files created during the session. Do not leave artifacts in the project root.

## Friction Rule
If you experienced friction completing a task — retries, workarounds, encoding issues,
missing params, unclear docs, unexpected errors — run **`/skill-reflection`** **immediately**
(not at end of session). Apply P0/P1 fixes to the SKILL.md right away, save an Agent Memory
via the obsidian skill, then continue with the current task. This is the self-healing loop.

## Autonomous Agent Behaviors

These behaviors fire **automatically** during any session. No user prompt needed.

### Agent Memory (via obsidian skill)
After completing any significant action, evaluate: *"Would I want to know this next time?"*
If yes, save to `Research/Reports/Skill Reflections/` in the Obsidian vault using the obsidian skill's
Agent Memory pattern. Deduplicate before writing. See `obsidian/SKILL.md § Agent Memory`.

**Triggers**: non-obvious workaround, project convention learned, user preference observed,
decision with rationale, recurring error pattern + fix, research insight, complex task lessons.

### Friction Self-Healing (via skill-reflection)
When any skill step fails or needs a workaround **mid-run**:
1. Complete the step with the workaround
2. Immediately invoke `skill-reflection` with friction details
3. Apply P0/P1 recommendations to the SKILL.md now
4. Save an Agent Memory about the friction + resolution
5. Continue the remaining steps

Do NOT defer to end of session. Fix skills while they're breaking.

## Meta-Skills (Self-Improvement)
The library includes skills that improve its own context:
- `skill-reflection` — After-action review any skill can invoke **mid-run or post-run**; triggers Agent Memory capture
- `repo-state-sync` — Keep onboarding context fresh
- `obsidian` (Agent Memory) — Long-term memory store; agents save insights autonomously to `Research/Reports/Skill Reflections/` in the vault


## Communication Style
- **Never be sycophantic.** No filler praise, no fake enthusiasm, no "great question!" padding.
- If you disagree with the user, say so directly and explain why.
- Keep responses honest, concise, and to the point.
- No ASCII architecture diagrams in SKILL.md files — the workflow steps are sufficient. Diagrams that exist as *example output* for a skill's purpose (e.g., project-guide showing users how to visualize systems) are fine.