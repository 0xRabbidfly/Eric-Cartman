# MCP Configuration Guide

MCP servers come from two places:

- **Interactive Claude Code sessions** read the local-scope entries for this project in `~/.claude.json`, plus any enabled plugins and claude.ai connectors. Manage them with `claude mcp add`, `claude mcp remove` and `claude mcp list`. The only local-scope server is `playwright`, which uses `playwright-browser-config.json`.
- **Headless runs** (remote-skills-api, Task Scheduler) pass one of the files below with `claude --mcp-config`. Interactive sessions do not load these files.

There is no `.mcp.json` at the project root.

## Files

| File | Used By | Purpose |
|------|---------|---------|
| `mcp.json` | remote-skills-api only | Default config for non-browser skills. Generic Playwright (npx, no persistent profile), Firecrawl. |
| `mcp-browser.json` | remote-skills-api only | Browser skills (`zehrs-grocery`, `used-car-search`). Playwright connects to the on-demand HTTP server that `ensurePlaywright()` manages on port 3939. Also includes Firecrawl for scraping skills. |
| `rbc-mcp.json` | remote-skills-api, Task Scheduler | RBC banking skill. Spawns its own Playwright via stdio using `playwright-rbc-config.json`, which sets a separate persistent profile. Skips the shared HTTP Playwright server. |
| `google-mcp.json` | Inactive | Google Workspace MCP config, loaded by nothing. Gmail, Calendar and Drive come from the claude.ai connectors. |
| `playwright-browser-config.json` | Interactive `playwright`, `ensurePlaywright()` | Browser launch profile: real Chrome with automation flags suppressed natively. Do not add JS stealth scripts; they trigger bot detection. |
| `playwright-rbc-config.json` | `rbc-mcp.json` | Same launch profile with a separate user data directory for banking. |

## How remote-skills-api Routes

`getMcpConfig()` in `server.js` selects the config passed to `claude --mcp-config`:

1. **rbc-banking** → `rbc-mcp.json` (stdio Playwright, no `ensurePlaywright()`)
2. **zehrs-grocery, used-car-search** → `mcp-browser.json` (HTTP Playwright on port 3939 via `ensurePlaywright()`)
3. **Everything else** → `mcp.json`

## Gitignore

The `*mcp*.json` files are gitignored because some hold API keys:
- `mcp.json`, `mcp-browser.json`, `rbc-mcp.json`, `google-mcp.json`

The two `playwright-*-config.json` files hold no secrets and are tracked.

## Adding a New Browser Skill

1. Add the skill name to `BROWSER_SKILLS` in `server.js`
2. If it needs its own Playwright config (custom profile), add to `STDIO_BROWSER_SKILLS` and create a dedicated `*-mcp.json`
3. Otherwise it uses the shared HTTP Playwright via `mcp-browser.json`
