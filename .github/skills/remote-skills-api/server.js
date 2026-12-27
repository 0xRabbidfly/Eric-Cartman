/**
 * Remote Skills API Server
 * 
 * Chat with and invoke Eric Cartman skills from your phone via Tailscale.
 * Generalised from rbc-banking/simple-api.js.
 *
 * Architecture:
 *   - Auto-discovers all SKILL.md files from .github/skills/ and .claude/skills/
 *   - Mobile-first chat UI with skill picker
 *   - Claude CLI backend (one-shot or conversational)
 *   - Request queue prevents concurrent Claude processes
 *   - Token auth via API_SECRET in .env
 *   - SSE streaming for real-time responses
 *   - Binds 127.0.0.1 — reached through Tailscale Serve, never the LAN
 */

require('dotenv').config({ path: require('path').join(__dirname, '../../../.env') });

process.title = 'Remote Skills API';

const express = require('express');
const cors    = require('cors');
const path    = require('path');
const fs      = require('fs');
const crypto  = require('crypto');
const { spawn, execSync } = require('child_process');
const { createGymStore } = require('./gym-store');

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------
const PORT        = process.env.SKILLS_PORT || 3838;
const PROJECT_DIR = path.resolve(__dirname, '../../..');
const CLAUDE_PATH = process.env.CLAUDE_PATH || 'claude';
const API_SECRET  = process.env.API_SECRET || (() => {
  try { return execSync('python -c "import keyring; print(keyring.get_password(\'automation/api\', \'api_secret\'))"', { encoding: 'utf8' }).trim(); }
  catch { return undefined; }
})();
const CLAUDE_MODEL = process.env.CLAUDE_MODEL || 'sonnet';
const ALLOW_QUERY_TOKEN = (process.env.ALLOW_QUERY_TOKEN || '').toLowerCase() === 'true';

// Listen address. Loopback only: Tailscale Serve proxies to 127.0.0.1, so
// nothing on the LAN has a reason to reach this port directly.
const HOST = process.env.SKILLS_HOST || '127.0.0.1';

// Tailscale sign-in: accounts let in on Tailscale's word, with no key, link
// or cookie. Tailscale Serve stamps every request it proxies with the
// signed-in account (Tailscale-User-Login) and overwrites any copy of that
// header the client sent. TAILSCALE_HOST is this machine's Tailscale name,
// e.g. my-pc.tailnet.ts.net. Either one unset turns this off.
const TAILSCALE_LOGINS = new Set((process.env.TAILSCALE_ALLOWED_LOGINS || '')
  .split(',').map((s) => s.trim().toLowerCase()).filter(Boolean));
const TAILSCALE_HOST = (process.env.TAILSCALE_HOST || '').trim().toLowerCase();

// Other origins allowed to call the API from a browser (comma-separated).
// The UI is served from this origin, so by default there are none.
const CORS_ORIGINS = (process.env.CORS_ORIGINS || '')
  .split(',').map((s) => s.trim()).filter(Boolean);
const RESTART_EXIT_CODE = process.env.RESTART_EXIT_CODE
  ? parseInt(process.env.RESTART_EXIT_CODE, 10)
  : 75;

// LLM caps: token budget and tool-call limit
// MAX_BUDGET_USD  — max dollars per request (passed as --max-budget-usd to Claude CLI)
// MAX_TOOL_CALLS  — max tool invocations before the request is killed (0 = unlimited)
const MAX_BUDGET_USD  = process.env.MAX_BUDGET_USD  ? parseFloat(process.env.MAX_BUDGET_USD)  : null;
const MAX_TOOL_CALLS  = process.env.MAX_TOOL_CALLS  ? parseInt(process.env.MAX_TOOL_CALLS, 10) : 0;

// Request timeout — kill Claude if it hangs (default 5 min, 0 = no timeout)
const CLAUDE_TIMEOUT_MS = process.env.CLAUDE_TIMEOUT_MS
  ? parseInt(process.env.CLAUDE_TIMEOUT_MS, 10)
  : 5 * 60 * 1000;

// Stability: max concurrent sessions before oldest is evicted
const MAX_SESSIONS = process.env.MAX_SESSIONS
  ? parseInt(process.env.MAX_SESSIONS, 10) : 20;

// Stability: RSS threshold (MB) for automatic restart (0 = disabled)
const MAX_RSS_MB = process.env.MAX_RSS_MB
  ? parseInt(process.env.MAX_RSS_MB, 10) : 512;

if (!API_SECRET) {
  console.error('❌  API_SECRET not set in .env — aborting');
  process.exit(1);
}

// ---------------------------------------------------------------------------
// Usage Stats (persisted to disk)
// ---------------------------------------------------------------------------
const USAGE_FILE = path.join(__dirname, 'usage-stats.json');
// Gym tracker data lives outside the repo tree by default (it is gitignored).
// GYM_DATA_ROOT lets the route tests point at a temp directory.
const GYM_DATA_ROOT = process.env.GYM_DATA_ROOT
  || path.join(PROJECT_DIR, '.claude', 'skills', 'gym-cyclist', 'data');
// The exercise library ships with the app in gym-library/. GYM_LIBRARY_PATH lets
// the route tests swap in a fixture.
const gymStore = createGymStore(GYM_DATA_ROOT,
  process.env.GYM_LIBRARY_PATH ? { libraryPath: process.env.GYM_LIBRARY_PATH } : {});
// Lets a caller log or backfill sessions without triggering a model run. The route
// tests set it, so a test run can never spend a real Claude call by accident.
const GYM_ASSESSMENT_DISABLED = /^(1|true|yes)$/i.test(process.env.GYM_ASSESSMENT_DISABLED || '');
let usageStats = { skills: {} };
try {
  if (fs.existsSync(USAGE_FILE)) {
    const raw = JSON.parse(fs.readFileSync(USAGE_FILE, 'utf-8'));
    usageStats = { skills: {}, ...raw };
  }
} catch {}

function trackSkillUsage(skillName) {
  if (!skillName) return;
  usageStats.skills[skillName] = (usageStats.skills[skillName] || 0) + 1;
  try { fs.writeFileSync(USAGE_FILE, JSON.stringify(usageStats, null, 2)); } catch {}
}

// ---------------------------------------------------------------------------
// Session Management (in-memory + persisted JSON, configurable TTL)
// ---------------------------------------------------------------------------
// Set SESSION_TTL_HOURS=0 to disable expiry. Default: 24 hours.
const SESSION_TTL_HOURS = parseFloat(process.env.SESSION_TTL_HOURS ?? '24');
const SESSION_TTL_MS = SESSION_TTL_HOURS > 0 ? SESSION_TTL_HOURS * 60 * 60 * 1000 : Infinity;
// Context reuse window is intentionally much shorter than session persistence.
// Only same-scope conversations within this freshness window can reuse history.
const SESSION_CONTEXT_TTL_HOURS = parseFloat(process.env.SESSION_CONTEXT_TTL_HOURS ?? '2');
const SESSION_CONTEXT_TTL_MS = SESSION_CONTEXT_TTL_HOURS > 0
  ? SESSION_CONTEXT_TTL_HOURS * 60 * 60 * 1000
  : Infinity;
const SESSIONS_FILE  = path.join(__dirname, 'sessions.json');
const activeSessions = new Map();
const GENERAL_SCOPE = '__general__';

function makeSessionId() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
}

function loadSessions() {
  try {
    if (!fs.existsSync(SESSIONS_FILE)) return;
    const data = JSON.parse(fs.readFileSync(SESSIONS_FILE, 'utf-8'));
    const now  = Date.now();
    for (const [id, sess] of Object.entries(data || {})) {
      if (now - sess.lastActivity <= SESSION_TTL_MS) activeSessions.set(id, sess);
    }
    console.log(`[Sessions] Loaded ${activeSessions.size} active session(s) from disk`);
  } catch {}
}

function saveSessions() {
  try {
    const obj = {};
    for (const [id, sess] of activeSessions) obj[id] = sess;
    fs.writeFileSync(SESSIONS_FILE, JSON.stringify(obj, null, 2));
  } catch {}
}

function getOrCreateSession(id) {
  const now = Date.now();
  if (id && activeSessions.has(id)) {
    const sess = activeSessions.get(id);
    if (now - sess.lastActivity <= SESSION_TTL_MS) return sess;
    activeSessions.delete(id);
  }
  // Evict oldest session if at capacity
  if (activeSessions.size >= MAX_SESSIONS) {
    let oldestId = null, oldestTime = Infinity;
    for (const [sid, s] of activeSessions) {
      if (s.lastActivity < oldestTime) { oldestTime = s.lastActivity; oldestId = sid; }
    }
    if (oldestId) {
      activeSessions.delete(oldestId);
      console.log(`[Sessions] Evicted oldest session ${oldestId} (cap ${MAX_SESSIONS})`);
    }
  }

  const sess = {
    id: makeSessionId(),
    createdAt: now,
    lastActivity: now,
    messageCount: 0,
    skills: [],
    history: [],
    contextScope: GENERAL_SCOPE,
    contextStartedAt: now,
    contextLastActivity: now,
  };
  activeSessions.set(sess.id, sess);
  saveSessions();
  return sess;
}

function appendHistory(sess, role, content, maxTurns = 6) {
  if (!sess.history) sess.history = [];
  sess.history.push({ role, content: content.substring(0, 2000) });
  if (sess.history.length > maxTurns * 2) {
    sess.history = sess.history.slice(-(maxTurns * 2));
  }
  saveSessions();
}

function formatInvokeHistoryEntry(skillName, args) {
  const trimmedArgs = typeof args === 'string' ? args.trim() : '';
  return trimmedArgs ? `/${skillName} ${trimmedArgs}` : `/${skillName}`;
}

function getConversationScope(skillName) {
  return skillName || GENERAL_SCOPE;
}

// ---------------------------------------------------------------------------
// Job Buffer (server-side result cache for mobile reconnects)
// ---------------------------------------------------------------------------
const JOB_TTL_MS = 30 * 60 * 1000; // 30 minutes
const jobs = new Map();

function makeJobId() {
  return 'j_' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
}

function createJob() {
  const job = { id: makeJobId(), status: 'running', text: '', result: null, error: null, createdAt: Date.now() };
  jobs.set(job.id, job);
  return job;
}

/**
 * Run Claude in the background and report through the jobs map.
 *
 * Every other Claude call site awaits its result. The gym assessment cannot:
 * the phone needs its "workout saved" response straight away, and the model run
 * takes minutes. The caller gets a job id and polls GET /api/jobs/:id.
 */
function runJobDetached(prompt, opts = {}) {
  const job = createJob();
  enqueue(() => runClaudeStreaming(prompt, (evt) => {
    if (evt.type === 'text' && evt.text) job.text += evt.text;
  }, opts))
    .then((result) => {
      job.result = result;
      job.status = 'done';
    })
    .catch((err) => {
      job.error = classifyError(err, 'gym_assessment_failed').error;
      job.status = 'error';
    });
  return job;
}

// Prune expired jobs periodically
setInterval(() => {
  const now = Date.now();
  for (const [id, job] of jobs) {
    if (now - job.createdAt > JOB_TTL_MS) jobs.delete(id);
  }
}, 5 * 60 * 1000).unref();

function isContextExpired(sess, now = Date.now()) {
  if (!isFinite(SESSION_CONTEXT_TTL_MS)) return false;
  const lastContextActivity = sess.contextLastActivity || sess.lastActivity || 0;
  return (now - lastContextActivity) > SESSION_CONTEXT_TTL_MS;
}

function rewriteSessionsFile(reason, keepSession = null) {
  try {
    if (fs.existsSync(SESSIONS_FILE)) fs.unlinkSync(SESSIONS_FILE);
  } catch (err) {
    console.warn(`[Sessions] Failed to delete sessions file during reset (${reason}): ${err.message}`);
  }

  activeSessions.clear();
  if (keepSession) activeSessions.set(keepSession.id, keepSession);
  saveSessions();
  console.log(`[Sessions] Reset persisted history (${reason})`);
}

function resetSessionContext(sess, scope, reason) {
  const now = Date.now();
  sess.history = [];
  sess.skills = scope === GENERAL_SCOPE ? [] : [scope];
  sess.contextScope = scope;
  sess.contextStartedAt = now;
  sess.contextLastActivity = now;
  sess.lastActivity = now;
  rewriteSessionsFile(reason, sess);
  return sess;
}

function getScopedHistory(sess, scope) {
  if (!sess.history || sess.history.length === 0) return [];
  if ((sess.contextScope || GENERAL_SCOPE) !== scope) return [];
  if (isContextExpired(sess)) return [];
  return sess.history;
}

function prepareSessionContext(sess, scope) {
  const previousScope = sess.contextScope || GENERAL_SCOPE;
  if (previousScope !== scope) {
    // Leaving a browser skill scope — shut down Playwright
    if (BROWSER_SKILLS.has(previousScope) && isPlaywrightRunning()) {
      console.log(`[Playwright] Scope changed from "${previousScope}" → "${scope}" — stopping browser`);
      stopPlaywright();
    }
    return resetSessionContext(sess, scope, `scope changed: ${previousScope} -> ${scope}`);
  }
  if (isContextExpired(sess)) {
    return resetSessionContext(sess, scope, `context expired for scope ${scope}`);
  }

  const now = Date.now();
  sess.contextScope = scope;
  sess.contextLastActivity = now;
  sess.lastActivity = now;
  if (scope !== GENERAL_SCOPE && !sess.skills.includes(scope)) sess.skills = [scope];
  saveSessions();
  return sess;
}

function touchSession(sessionId, skillName) {
  const sess = getOrCreateSession(sessionId);
  sess.lastActivity = Date.now();
  sess.messageCount++;
  if (skillName && !sess.skills.includes(skillName)) sess.skills.push(skillName);
  saveSessions();
  return sess;
}

// Purge expired sessions every 10 minutes (skipped if TTL is infinite)
if (isFinite(SESSION_TTL_MS)) {
  setInterval(() => {
    const now = Date.now();
    let purged = 0;
    for (const [id, sess] of activeSessions) {
      if (now - sess.lastActivity > SESSION_TTL_MS) { activeSessions.delete(id); purged++; }
    }
    if (purged) { console.log(`[Sessions] Purged ${purged} expired session(s)`); saveSessions(); }
  }, 10 * 60_000);
}

// Memory watchdog — restart if RSS exceeds threshold (default 512 MB)
if (MAX_RSS_MB > 0) {
  const MAX_RSS_BYTES = MAX_RSS_MB * 1024 * 1024;
  setInterval(() => {
    const rss = process.memoryUsage().rss;
    const rssMB = (rss / 1024 / 1024).toFixed(1);
    console.log(`[Memory] RSS: ${rssMB} MB (limit: ${MAX_RSS_MB} MB, sessions: ${activeSessions.size})`);
    if (rss > MAX_RSS_BYTES) {
      console.warn(`[Memory] RSS ${rssMB} MB exceeds ${MAX_RSS_MB} MB limit — scheduling restart`);
      scheduleRestart(`memory watchdog: RSS ${rssMB} MB > ${MAX_RSS_MB} MB`);
    }
  }, 5 * 60_000).unref();
}

loadSessions();

// ---------------------------------------------------------------------------
// Skill Discovery
// ---------------------------------------------------------------------------

/**
 * Parse YAML-ish frontmatter from a SKILL.md string.
 * Doesn't need a full YAML parser — just key: value pairs.
 */
function parseFrontmatter(text) {
  const match = text.match(/^```+skill\s*\n([\s\S]*?)\n```+/m)
              || text.match(/^---\s*\n([\s\S]*?)\n---/m);
  if (!match) return {};
  const meta = {};
  for (const line of match[1].split('\n')) {
    const kv = line.match(/^(\w[\w-]*):\s*"?(.+?)"?\s*$/);
    if (kv) meta[kv[1]] = kv[2];
  }
  return meta;
}

/**
 * Scan skill directories and return a registry Map<name, { dir, meta, snippet }>.
 */
function discoverSkills() {
  const skills = new Map();
  const dirs = [
    path.join(PROJECT_DIR, '.github', 'skills'),
    path.join(PROJECT_DIR, '.claude', 'skills'),
  ];

  for (const base of dirs) {
    if (!fs.existsSync(base)) continue;
    for (const name of fs.readdirSync(base)) {
      const skillFile = path.join(base, name, 'SKILL.md');
      if (!fs.existsSync(skillFile)) continue;
      try {
        const raw = fs.readFileSync(skillFile, 'utf-8');
        const meta = parseFrontmatter(raw);
        // Grab first meaningful paragraph after the frontmatter as a snippet
        const body = raw.replace(/^```+skill[\s\S]*?```+/m, '')
                        .replace(/^---[\s\S]*?---/m, '')
                        .trim();
        const snippet = body.split('\n').filter(l => l.trim() && !l.startsWith('#'))
                            .slice(0, 2).join(' ').substring(0, 200);
        const source = base.includes('.claude') ? 'personal' : 'oss';
        skills.set(meta.name || name, {
          dir: path.join(base, name),
          file: skillFile,
          meta,
          snippet,
          source,
          rawLength: raw.length,
        });
      } catch (e) {
        console.warn(`[Skills] Error reading ${skillFile}:`, e.message);
      }
    }
  }
  return skills;
}

let skillRegistry = discoverSkills();
console.log(`[Skills] Discovered ${skillRegistry.size} skills`);
for (const [name, s] of skillRegistry) {
  const tag = s.source === 'personal' ? '🔒' : '🌐';
  console.log(`  ${tag} ${name}: ${(s.meta.description || s.snippet || '').substring(0, 80)}`);
}

// ---------------------------------------------------------------------------
// Express Setup
// ---------------------------------------------------------------------------

const app = express();
// One line per gym request, so a phone that says "Load failed" can be told
// apart from one whose request never arrived. Aborted = the phone hung up.
app.use((req, res, next) => {
  if (!req.path.startsWith('/api/gym')) return next();
  const t0 = Date.now();
  const who = req.get('Tailscale-User-Login') || '-';
  const len = req.get('Content-Length') || 0;
  let done = false;
  const line = s => console.log(`[Gym] ${new Date().toISOString()} ${req.method} ${req.originalUrl} ${s} ${Date.now() - t0}ms ${len}B ${who} ${req.get('Sec-Fetch-Site') || ''}`);
  res.on('finish', () => { done = true; line(res.statusCode); });
  res.on('close', () => { if (!done) line('aborted'); });
  next();
});
// No cross-origin access unless CORS_ORIGINS names it. A refused preflight is
// what stops a page open in a browser on this PC from calling
// http://localhost:3838 with headers of its choosing.
app.use(cors({ origin: CORS_ORIGINS.length ? CORS_ORIGINS : false }));
app.use(express.json());

// Auth middleware
// A device that has typed the key once stays signed in. iOS can wipe a page's
// localStorage (Safari's 7-day script-storage cap, a cleared site, a home-screen
// app that keeps its own storage), and each wipe used to mean typing the key
// again. A server-set HttpOnly cookie is not subject to that cap. It holds an
// HMAC of the secret, not the secret, so rotating API_SECRET signs every
// device out. SameSite=Strict keeps other sites from riding on it.
const AUTH_COOKIE = 'skills_auth';
const AUTH_COOKIE_MS = 400 * 24 * 60 * 60 * 1000;   // the longest browsers keep one
const hmac = (text) => crypto.createHmac('sha256', API_SECRET).update(text).digest('hex');
const authCookieValue = () => hmac(AUTH_COOKIE);

// Device links: a link that signs one device in by itself every time it is
// opened, https://<host>/#device=<token>. It works where neither the saved key
// nor the cookie survives (a private tab, a browser that clears site data, a
// chat app's in-app browser), because the credential travels in the link. The
// token sits in the URL fragment, which browsers never send to a server or in
// a Referer. Only its SHA-256 is stored, each link can be removed on its own,
// and the API secret itself never has to be typed on that device again.
const DEVICE_TOKENS_PATH = process.env.DEVICE_TOKENS_PATH || path.join(__dirname, 'device-tokens.json');
const DEVICE_LIMIT = 20;
const sha256 = (text) => crypto.createHash('sha256').update(text).digest('hex');
let devices = [];
try { devices = JSON.parse(fs.readFileSync(DEVICE_TOKENS_PATH, 'utf8')); } catch { devices = []; }

function saveDevices() {
  fs.writeFileSync(DEVICE_TOKENS_PATH, `${JSON.stringify(devices, null, 2)}\n`, 'utf8');
}

const deviceCookieValue = (id) => `${id}.${hmac(`device:${id}`)}`;

function deviceFromToken(token) {
  const hash = sha256(token);
  return devices.find((d) => d.hash === hash) || null;
}

function deviceFromCookie(value) {
  const [id, mac] = String(value).split('.');
  if (!id || !mac || mac !== hmac(`device:${id}`)) return null;
  return devices.find((d) => d.id === id) || null;
}

// Last used is for the device list, not for security, so it is written at
// most hourly.
function touchDevice(device) {
  const now = Date.now();
  if (device.lastUsedAt && now - Date.parse(device.lastUsedAt) < 60 * 60 * 1000) return;
  device.lastUsedAt = new Date(now).toISOString();
  try { saveDevices(); } catch { /* the list is a nicety */ }
}

// Why a request was turned away, with nothing secret in it: the kind of
// device and browser is enough to tell a private tab from a chat app's
// in-app browser from a mistyped key.
function deviceKind(req) {
  const ua = req.headers['user-agent'] || '';
  const os = /iPhone/.test(ua) ? 'iPhone' : /iPad/.test(ua) ? 'iPad' : /Android/.test(ua) ? 'Android'
    : /Macintosh/.test(ua) ? 'Mac' : /Windows/.test(ua) ? 'Windows' : 'unknown device';
  const browser = /CriOS|Chrome\//.test(ua) ? 'Chrome' : /FxiOS|Firefox\//.test(ua) ? 'Firefox'
    : /EdgiOS|Edg\//.test(ua) ? 'Edge' : /Safari\//.test(ua) ? 'Safari or Brave'
    : /iPhone|iPad/.test(ua) ? 'an in-app browser' : 'another client';
  return `${os}, ${browser}`;
}

function denied(req, res, why) {
  console.log(`[Auth] 401 ${req.method} ${req.path} · ${why} · ${deviceKind(req)}`);
  return res.status(401).json({ error: 'Unauthorized' });
}

function readCookie(req, name) {
  for (const part of (req.headers.cookie || '').split(';')) {
    const at = part.indexOf('=');
    if (at > 0 && part.slice(0, at).trim() === name) return decodeURIComponent(part.slice(at + 1).trim());
  }
  return '';
}

function authCookieOptions(req, maxAge) {
  const https = req.secure || req.headers['x-forwarded-proto'] === 'https';
  return { httpOnly: true, sameSite: 'strict', secure: https, path: '/', maxAge };
}

// The Tailscale account behind a request, or '' when there is none to trust.
// The header is believed only when all of this holds:
//   - the request came over loopback, which is how Tailscale Serve proxies;
//   - it names this machine's Tailscale host, so a page that reaches the port
//     by DNS rebinding (it arrives under its own host name) is not believed;
//   - our own page sent it. Tailscale signs in every request from a device,
//     including one another website makes the browser send, so a cross-site
//     request has to fall back to a key, link or cookie.
const isLoopback = (addr) => addr === '127.0.0.1' || addr === '::1' || addr === '::ffff:127.0.0.1';

function fromOwnPage(req) {
  const site = req.headers['sec-fetch-site'];
  if (site) return site === 'same-origin';
  // Browsers too old to send Sec-Fetch-Site still send Origin on a POST.
  return String(req.headers.origin || '').toLowerCase() === `https://${TAILSCALE_HOST}`;
}

function tailscaleLogin(req) {
  if (!TAILSCALE_LOGINS.size || !TAILSCALE_HOST) return '';
  if (!isLoopback(req.socket.remoteAddress)) return '';
  const host = String(req.headers.host || '').toLowerCase().replace(/:\d+$/, '');
  if (host !== TAILSCALE_HOST || !fromOwnPage(req)) return '';
  const login = String(req.headers['tailscale-user-login'] || '').toLowerCase();
  return TAILSCALE_LOGINS.has(login) ? login : '';
}

function auth(req, res, next) {
  const login = tailscaleLogin(req);
  if (login) {
    req.authUser = login;
    return next();
  }
  const headerToken = (req.headers.authorization || '').replace('Bearer ', '');
  const queryToken = ALLOW_QUERY_TOKEN
    ? req.query.token?.replace('Bearer ', '')
    : '';
  const token = headerToken || queryToken;
  if (token) {
    if (token === API_SECRET) {
      // Refreshed on every keyed request, so a device in use never ages out.
      res.cookie(AUTH_COOKIE, authCookieValue(), authCookieOptions(req, AUTH_COOKIE_MS));
      return next();
    }
    const device = deviceFromToken(token);
    if (!device) return denied(req, res, 'wrong key or a removed device link');
    touchDevice(device);
    req.authDevice = device.id;
    res.cookie(AUTH_COOKIE, deviceCookieValue(device.id), authCookieOptions(req, AUTH_COOKIE_MS));
    return next();
  }
  const cookie = readCookie(req, AUTH_COOKIE);
  if (cookie && cookie === authCookieValue()) return next();
  const device = cookie ? deviceFromCookie(cookie) : null;
  if (device) {
    touchDevice(device);
    req.authDevice = device.id;
    return next();
  }
  return denied(req, res, cookie ? 'a cookie that no longer matches' : 'no key, link or cookie');
}

// ---------------------------------------------------------------------------
// Claude CLI Runner (queue-based, one at a time)
// ---------------------------------------------------------------------------

// Skills that require a browser (Playwright MCP via HTTP).
// These get an on-demand Playwright server that starts when the skill is
// first invoked and stops when the skill scope ends or goes idle.
const BROWSER_SKILLS = new Set([
  'rbc-banking', 'zehrs-grocery', 'used-car-search',
]);
// Skills that spawn their own Playwright via stdio (skip ensurePlaywright HTTP server)
const STDIO_BROWSER_SKILLS = new Set(['rbc-banking']);

// On-demand Playwright MCP server management
const PLAYWRIGHT_PORT = 3939;
const PLAYWRIGHT_CLI = path.join(PROJECT_DIR, '.claude', 'skills', 'rbc-banking', 'node_modules', '@playwright', 'mcp', 'cli.js');
// Browser launch profile: real Chrome channel + native automation suppression.
// See the _comment in that file — JS-based stealth init scripts are a detection
// signal, not a defence, and must not be reintroduced.
const BROWSER_CONFIG = path.join(PROJECT_DIR, '.claude', 'playwright-browser-config.json');
let playwrightProc = null;
let playwrightIdleTimer = null;
// Kill after inactivity. This is a human-in-the-loop budget, not just a resource
// cap: browser skills pause mid-run to ask the user for a 2FA/SMS code, and the
// browser must still be alive when they reply. 5 min was too tight — a slow reply
// killed the session and forced a fresh login and a new code. Overridable via env.
const PLAYWRIGHT_IDLE_MS = process.env.PLAYWRIGHT_IDLE_MS
  ? parseInt(process.env.PLAYWRIGHT_IDLE_MS, 10)
  : 30 * 60 * 1000;

function isPlaywrightRunning() {
  return playwrightProc && !playwrightProc.killed;
}

async function killStalePlaywright() {
  // Kill any process holding port 3939 before starting a new one
  try {
    const { execSync } = require('child_process');
    const out = execSync(`netstat -ano | findstr ":${PLAYWRIGHT_PORT}.*LISTENING"`, { encoding: 'utf8', timeout: 5000 });
    const lines = out.trim().split('\n');
    for (const line of lines) {
      const pid = line.trim().split(/\s+/).pop();
      if (pid && pid !== '0') {
        console.log(`[Playwright] Killing stale process on port ${PLAYWRIGHT_PORT} (PID ${pid})`);
        try { execSync(`taskkill /PID ${pid} /F`, { timeout: 5000 }); } catch {}
      }
    }
    // Brief pause for port release
    await new Promise(r => setTimeout(r, 1000));
  } catch {
    // No process on the port — good
  }
}

async function ensurePlaywright(retryCount = 0) {
  const MAX_RETRIES = 2;
  const STARTUP_TIMEOUT_MS = 30000; // 30s instead of 10s
  const POLL_INTERVAL_MS = 500;
  const MAX_POLLS = STARTUP_TIMEOUT_MS / POLL_INTERVAL_MS;

  if (isPlaywrightRunning()) {
    resetPlaywrightIdleTimer();
    return true;
  }
  if (!fs.existsSync(PLAYWRIGHT_CLI)) {
    console.error('[Playwright] CLI not found at', PLAYWRIGHT_CLI);
    return false;
  }

  // Kill any stale process holding the port
  await killStalePlaywright();

  console.log(`[Playwright] Starting on-demand server on port ${PLAYWRIGHT_PORT}${retryCount ? ` (retry ${retryCount})` : ''}`);
  playwrightProc = spawn('node', [
    PLAYWRIGHT_CLI,
    '--port', String(PLAYWRIGHT_PORT),
    '--config', BROWSER_CONFIG.replace(/\\/g, '/'),
    '--shared-browser-context',
  ], {
    cwd: PROJECT_DIR,
    stdio: ['ignore', 'pipe', 'pipe'],
    detached: false,
  });
  playwrightProc.stdout.on('data', d => {
    const msg = d.toString().trim();
    if (msg) console.log(`[Playwright] ${msg}`);
  });
  playwrightProc.stderr.on('data', d => {
    const msg = d.toString().trim();
    if (msg) console.warn(`[Playwright:err] ${msg}`);
  });
  playwrightProc.on('close', code => {
    console.log(`[Playwright] Server exited (code ${code})`);
    playwrightProc = null;
  });
  // Wait for it to be ready (30s timeout, was 10s)
  for (let i = 0; i < MAX_POLLS; i++) {
    await new Promise(r => setTimeout(r, POLL_INTERVAL_MS));
    try {
      const res = await fetch(`http://localhost:${PLAYWRIGHT_PORT}/mcp`, { method: 'OPTIONS' });
      if (res.ok || res.status === 405 || res.status === 400) {
        console.log('[Playwright] Server ready');
        resetPlaywrightIdleTimer();
        return true;
      }
    } catch {}
  }
  console.error(`[Playwright] Server failed to start within ${STARTUP_TIMEOUT_MS / 1000}s`);
  stopPlaywright();

  // Retry once after cleanup
  if (retryCount < MAX_RETRIES) {
    console.log(`[Playwright] Retrying in 5s... (attempt ${retryCount + 2}/${MAX_RETRIES + 1})`);
    await new Promise(r => setTimeout(r, 5000));
    return ensurePlaywright(retryCount + 1);
  }
  return false;
}

function stopPlaywright() {
  if (playwrightIdleTimer) { clearTimeout(playwrightIdleTimer); playwrightIdleTimer = null; }
  if (playwrightProc && !playwrightProc.killed) {
    console.log('[Playwright] Stopping server');
    try { playwrightProc.kill('SIGTERM'); } catch {}
    playwrightProc = null;
  }
}

function resetPlaywrightIdleTimer() {
  if (playwrightIdleTimer) clearTimeout(playwrightIdleTimer);
  playwrightIdleTimer = setTimeout(() => {
    console.log(`[Playwright] Idle for ${PLAYWRIGHT_IDLE_MS / 1000}s — shutting down`);
    stopPlaywright();
  }, PLAYWRIGHT_IDLE_MS);
}

function getMcpConfig(skillName) {
  const rbcMcp     = path.join(PROJECT_DIR, '.claude', 'rbc-mcp.json');
  const browserMcp = path.join(PROJECT_DIR, '.claude', 'mcp-browser.json');
  const defaultMcp = path.join(PROJECT_DIR, '.claude', 'mcp.json');
  // RBC gets its own stdio Playwright with stealth + persistent profile
  if (skillName && STDIO_BROWSER_SKILLS.has(skillName) && fs.existsSync(rbcMcp)) {
    console.log(`[MCP] Stdio browser skill "${skillName}" → .claude/rbc-mcp.json`);
    return rbcMcp.replace(/\\/g, '/');
  }
  if (skillName && BROWSER_SKILLS.has(skillName) && fs.existsSync(browserMcp)) {
    console.log(`[MCP] Browser skill "${skillName}" → .claude/mcp-browser.json`);
    return browserMcp.replace(/\\/g, '/');
  }
  if (fs.existsSync(defaultMcp)) {
    return defaultMcp.replace(/\\/g, '/');
  }
  return null;
}

let requestQueue = [];
let isProcessing = false;
let currentGoal   = '';
let activeProcess  = null;
let serverHandle   = null;
let restartScheduled = false;

async function enqueue(handler) {
  return new Promise((resolve, reject) => {
    requestQueue.push({ handler, resolve, reject });
    processQueue();
  });
}

async function processQueue() {
  if (isProcessing || requestQueue.length === 0) return;
  isProcessing = true;
  const { handler, resolve, reject } = requestQueue.shift();
  try {
    const result = await handler();
    resolve(result);
  } catch (err) {
    reject(err);
  } finally {
    isProcessing = false;
    currentGoal = '';
    activeProcess = null;
    processQueue();
  }
}

function scheduleRestart(reason) {
  if (restartScheduled) return;
  restartScheduled = true;
  console.log(`[Admin] Restart requested: ${reason}`);
  stopPlaywright();

  const exitWithRestartCode = () => {
    console.log(`[Admin] Exiting with restart code ${RESTART_EXIT_CODE}`);
    process.exit(RESTART_EXIT_CODE);
  };

  setTimeout(exitWithRestartCode, 1500);

  if (serverHandle) {
    try {
      serverHandle.close(() => exitWithRestartCode());
    } catch {
      // Fallback timer above will still terminate the process.
    }
  }
}

/**
 * Run Claude CLI once and return the full result text.
 */
/**
 * Env for the spawned claude CLI.
 * ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN must NOT be inherited: either one makes the
 * CLI authenticate per-token against the API (fails outright once the credit balance is
 * empty) and disables claude.ai connectors. Set USE_ANTHROPIC_API_KEY=true to opt back in.
 */
function claudeEnv() {
  const env = { ...process.env };
  // Python's UTF-8 mode. Without it a bare open() in a model-written script
  // reads UTF-8 files as cp1252 on Windows, so "×" is saved back as "Ã—".
  // That corrupted a gym week file on 2026-09-14.
  env.PYTHONUTF8 = '1';
  if ((process.env.USE_ANTHROPIC_API_KEY || '').toLowerCase() !== 'true') {
    delete env.ANTHROPIC_API_KEY;
    delete env.ANTHROPIC_AUTH_TOKEN;
  }
  return env;
}

async function runClaude(prompt, opts = {}) {
  // Start Playwright on-demand for browser skills (skip for stdio skills that spawn their own)
  if (opts.skill && BROWSER_SKILLS.has(opts.skill) && !STDIO_BROWSER_SKILLS.has(opts.skill)) {
    const ok = await ensurePlaywright();
    if (!ok) throw new Error('Failed to start Playwright browser server');
  }

  return new Promise((resolve, reject) => {
    const model = opts.model || CLAUDE_MODEL;
    const args = [
      '--print',
      '--output-format', 'json',
      '--input-format', 'text',
      '--model', model,
      '--permission-mode', 'bypassPermissions',
    ];

    if (MAX_BUDGET_USD != null) args.push('--max-budget-usd', String(MAX_BUDGET_USD));

    // Pick the right MCP config — browser skills get the persistent Playwright SSE server
    const mcpConfig = opts.mcpConfig || getMcpConfig(opts.skill);
    if (mcpConfig) args.push('--mcp-config', mcpConfig);

    console.log(`[Claude] ${model}${opts.skill ? ` [${opts.skill}]` : ''} | ${prompt.substring(0, 100)}…`);
    const start = Date.now();

    const proc = spawn(CLAUDE_PATH, args, {
      cwd: PROJECT_DIR,
      stdio: ['pipe', 'pipe', 'pipe'],
      env: claudeEnv(),
      shell: false,
    });
    activeProcess = proc;
    proc.stdin.end(prompt);

    let killTimeout;
    const resetTimeout = () => {
      if (CLAUDE_TIMEOUT_MS > 0) {
        if (killTimeout) clearTimeout(killTimeout);
        killTimeout = setTimeout(() => {
          console.warn(`[Claude] Timeout (${CLAUDE_TIMEOUT_MS / 1000}s since last output) — killing hung process`);
          try { proc.kill('SIGTERM'); } catch {}
        }, CLAUDE_TIMEOUT_MS);
      }
    };
    resetTimeout();

    let stdout = '', stderr = '';
    proc.stdout.on('data', d => { stdout += d; resetTimeout(); if (isPlaywrightRunning()) resetPlaywrightIdleTimer(); });
    proc.stderr.on('data', d => { stderr += d; resetTimeout(); if (isPlaywrightRunning()) resetPlaywrightIdleTimer(); });

    proc.on('close', code => {
      if (killTimeout) clearTimeout(killTimeout);
      const elapsed = ((Date.now() - start) / 1000).toFixed(1);
      console.log(`[Claude] Done in ${elapsed}s (exit ${code})`);
      if (code === 0) {
        try {
          const json = JSON.parse(stdout);
          resolve(json.result || stdout.trim());
        } catch {
          resolve(stdout.trim() || 'Done (no output)');
        }
      } else {
        let apiErrorText = '';
        try {
          const json = JSON.parse(stdout);
          if (json.is_error) apiErrorText = json.result || json.error || '';
        } catch {}
        reject(new Error(apiErrorText || stderr || `Claude exited ${code}`));
      }
    });

    proc.on('error', err => reject(new Error(`Claude spawn error: ${err.message}`)));
  });
}

/**
 * Run Claude CLI with streaming output.
 * Uses --output-format stream-json to get real-time JSONL events.
 * Calls onEvent(event) for each parsed event.
 * Returns a promise that resolves with the final result text.
 */
async function runClaudeStreaming(prompt, onEvent, opts = {}) {
  // Start Playwright on-demand for browser skills (skip for stdio skills that spawn their own)
  if (opts.skill && BROWSER_SKILLS.has(opts.skill) && !STDIO_BROWSER_SKILLS.has(opts.skill)) {
    const ok = await ensurePlaywright();
    if (!ok) throw new Error('Failed to start Playwright browser server');
  }

  return new Promise((resolve, reject) => {
    const model = opts.model || CLAUDE_MODEL;
    const args = [
      '--print',
      '--output-format', 'stream-json',
      '--input-format', 'text',
      '--verbose',
      '--model', model,
      '--permission-mode', 'bypassPermissions',
    ];

    if (MAX_BUDGET_USD != null) args.push('--max-budget-usd', String(MAX_BUDGET_USD));

    // Pick the right MCP config — browser skills get the persistent Playwright SSE server
    const mcpConfig = opts.mcpConfig || getMcpConfig(opts.skill);
    if (mcpConfig) args.push('--mcp-config', mcpConfig);

    console.log(`[Claude:stream] ${model}${opts.skill ? ` [${opts.skill}]` : ''} | ${prompt.substring(0, 100)}…`);
    const start = Date.now();

    const proc = spawn(CLAUDE_PATH, args, {
      cwd: PROJECT_DIR,
      stdio: ['pipe', 'pipe', 'pipe'],
      env: claudeEnv(),
      shell: false,
    });
    activeProcess = proc;
    proc.stdin.end(prompt);

    let killTimeout;
    const resetTimeout = () => {
      if (CLAUDE_TIMEOUT_MS > 0) {
        if (killTimeout) clearTimeout(killTimeout);
        killTimeout = setTimeout(() => {
          console.warn(`[Claude:stream] Timeout (${CLAUDE_TIMEOUT_MS / 1000}s since last output) — killing hung process`);
          try { proc.kill('SIGTERM'); } catch {}
          onEvent({ type: 'error', code: 'timeout', error: `Request timed out after ${CLAUDE_TIMEOUT_MS / 1000}s of inactivity` });
        }, CLAUDE_TIMEOUT_MS);
      }
    };
    resetTimeout();

    let stderr = '';
    let buffer = '';
    let resultText = '';
    let apiErrorText = '';
    let toolCallCount = 0;

    proc.stdout.on('data', chunk => {
      resetTimeout();
      if (isPlaywrightRunning()) resetPlaywrightIdleTimer();
      buffer += chunk.toString();
      // Process complete lines
      const lines = buffer.split('\n');
      buffer = lines.pop(); // Keep incomplete line in buffer
      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        try {
          const evt = JSON.parse(trimmed);
          // Extract useful events and forward them
          if (evt.type === 'content_block_delta' && evt.delta?.type === 'text_delta') {
            onEvent({ type: 'text', text: evt.delta.text });
          } else if (evt.type === 'content_block_start' && evt.content_block?.type === 'tool_use') {
            toolCallCount++;
            if (MAX_TOOL_CALLS > 0 && toolCallCount > MAX_TOOL_CALLS) {
              console.warn(`[Claude:stream] Tool call limit (${MAX_TOOL_CALLS}) reached — killing process`);
              try { proc.kill('SIGTERM'); } catch {}
              onEvent({ type: 'error', code: 'tool_limit_exceeded', error: `Tool call limit of ${MAX_TOOL_CALLS} reached` });
              return;
            }
            onEvent({ type: 'tool_start', tool: evt.content_block.name, id: evt.content_block.id });
          } else if (evt.type === 'content_block_start' && evt.content_block?.type === 'tool_result') {
            onEvent({ type: 'tool_result', id: evt.content_block.tool_use_id });
          } else if (evt.type === 'content_block_start' && evt.content_block?.type === 'thinking') {
            onEvent({ type: 'thinking_start' });
          } else if (evt.type === 'content_block_delta' && evt.delta?.type === 'thinking_delta') {
            onEvent({ type: 'thinking', text: evt.delta.thinking });
          } else if (evt.type === 'content_block_stop') {
            onEvent({ type: 'block_stop', index: evt.index });
          } else if (evt.type === 'system' && evt.subtype === 'init') {
            onEvent({ type: 'init', session_id: evt.session_id });
          } else if (evt.type === 'result') {
            resultText = evt.result || '';
            // The CLI reports billing/API failures here, not on stderr — keep the text so
            // the non-zero exit below reports the real cause instead of a stray warning.
            if (evt.is_error) apiErrorText = evt.result || evt.error || '';
            const elapsed = ((Date.now() - start) / 1000).toFixed(1);
            onEvent({
              type: 'done',
              result: resultText,
              duration: elapsed,
              cost: evt.cost_usd,
              totalCost: evt.total_cost_usd,
              numTurns: evt.num_turns,
            });
          }
        } catch {
          // Skip non-JSON lines (e.g. stderr leaking into stdout)
        }
      }
    });

    proc.stderr.on('data', d => stderr += d);

    proc.on('close', code => {
      if (killTimeout) clearTimeout(killTimeout);
      const elapsed = ((Date.now() - start) / 1000).toFixed(1);
      console.log(`[Claude:stream] Done in ${elapsed}s (exit ${code})`);
      if (code === 0) {
        resolve(resultText || 'Done (no output)');
      } else {
        reject(new Error(apiErrorText || stderr || `Claude exited ${code}`));
      }
    });

    proc.on('error', err => reject(new Error(`Claude spawn error: ${err.message}`)));
  });
}

/**
 * Build a system prompt that tells Claude about available skills.
 */
function buildSystemPrompt() {
  const lines = [
    'You are a helpful assistant running on the user\'s home PC, accessed remotely via phone.',
    'You have access to the following skills from the Eric Cartman meta-prompt library.',
    'When the user\'s request matches a skill, use it. Otherwise answer normally.',
    'Do not shorten, summarize, or simplify skill execution because the user is on mobile.',
    'When a skill is selected, follow the skill exactly and preserve complete output.',
    '',
    '## Available Skills',
  ];
  for (const [name, s] of skillRegistry) {
    const desc = s.meta.description || s.snippet || 'No description';
    lines.push(`- **${name}**: ${desc.substring(0, 150)}`);
  }
  lines.push('', 'When invoking a skill, read its SKILL.md from disk first for full instructions.');
  return lines.join('\n');
}

function buildHistoryBlock(history) {
  if (!history || history.length === 0) return '';
  const lines = ['', '## Conversation History'];
  for (const msg of history) {
    const label = msg.role === 'user' ? 'User' : 'Assistant';
    lines.push(`**${label}**: ${msg.content}`);
  }
  return lines.join('\n');
}

function buildChatPrompt(message, skill, history = []) {
  const historyBlock = buildHistoryBlock(history);

  if (skill && skillRegistry.has(skill)) {
    const s = skillRegistry.get(skill);
    const skillContent = fs.readFileSync(s.file, 'utf-8');
    return [
      buildSystemPrompt(),
      '',
      `## Active Skill: ${skill}`,
      'IMPORTANT: When this skill has workflow steps with shell commands, you MUST execute them',
      'using the Bash tool. Do not just describe or explain the commands — actually run them.',
      'Run each step, check output, and proceed to the next. The working directory is the project root.',
      '```',
      skillContent,
      '```',
      historyBlock,
      '',
      `User request: ${message}`,
    ].join('\n');
  }

  return [
    buildSystemPrompt(),
    historyBlock,
    '',
    `User request: ${message}`,
  ].join('\n');
}

function buildInvokePrompt(name, args) {
  const skill = skillRegistry.get(name);
  const skillContent = fs.readFileSync(skill.file, 'utf-8');
  return [
    `Execute the following skill by RUNNING the actual commands listed in the workflow steps.`,
    `You MUST use the Bash tool to execute each shell command — do not just describe or explain them.`,
    `Run each step in sequence, check the output, and proceed to the next step.`,
    `The working directory is the project root. Python and node are available on PATH.`,
    '',
    '## SKILL.md',
    '```',
    skillContent,
    '```',
    '',
    `User arguments: ${args || '(none — use defaults)'}`,
  ].join('\n');
}

function parseSlashInvocation(message) {
  const m = (message || '').trim().match(/^\/([a-zA-Z0-9][\w-]*)\s*(.*)$/);
  if (!m) return null;
  return {
    skill: m[1],
    args: (m[2] || '').trim(),
  };
}

function classifyError(err, fallbackCode = 'request_failed') {
  const msg = (err?.message || 'Unknown error').trim();
  const low = msg.toLowerCase();

  if (low.includes('spawn error')) {
    return {
      code: 'claude_spawn_failed',
      error: msg,
      hint: 'Check CLAUDE_PATH and that Claude CLI is installed and runnable.',
    };
  }

  if (low.includes('exited')) {
    return {
      code: 'claude_exit_nonzero',
      error: msg,
      hint: 'Claude process failed. Check server logs for stderr details.',
    };
  }

  if (low.includes('invalid choice') || low.includes('unrecognized arguments')) {
    return {
      code: 'invalid_skill_args',
      error: msg,
      hint: 'The invoked skill command arguments are unsupported by its script.',
    };
  }

  return {
    code: fallbackCode,
    error: msg,
  };
}

function resolveChatRequest(message, selectedSkill, history = []) {
  const slash = parseSlashInvocation(message);
  if (!slash) {
    const skill = selectedSkill && skillRegistry.has(selectedSkill) ? selectedSkill : null;
    return {
      mode: 'chat',
      skill,
      message,
      prompt: buildChatPrompt(message, skill, history),
      currentGoal: message.substring(0, 60),
    };
  }

  if (!skillRegistry.has(slash.skill)) {
    return {
      error: {
        status: 404,
        code: 'skill_not_found',
        error: `Skill "${slash.skill}" not found`,
        hint: 'Use an existing skill name from /api/skills or the skill picker.',
      },
    };
  }

  return {
    mode: 'invoke',
    skill: slash.skill,
    args: slash.args,
    prompt: buildInvokePrompt(slash.skill, slash.args),
    currentGoal: `/${slash.skill} ${slash.args.substring(0, 40)}`.trim(),
  };
}

// ---------------------------------------------------------------------------
// API Routes
// ---------------------------------------------------------------------------

// Health / status
// Signing out has to reach the cookie: the page cannot clear an HttpOnly one.
app.post('/api/auth/logout', (req, res) => {
  res.cookie(AUTH_COOKIE, '', authCookieOptions(req, 0));
  res.json({ ok: true });
});

// The origin a device link points at: PUBLIC_URL when set, else this
// machine's Tailscale name (the Funnel address, reachable off the tailnet),
// else however this request arrived. A link made on the tailnet IP would only
// work for devices on the tailnet.
let publicOrigin = process.env.PUBLIC_URL ? process.env.PUBLIC_URL.replace(/\/$/, '') : null;
function linkOrigin(req) {
  if (publicOrigin) return publicOrigin;
  try {
    const status = JSON.parse(execSync('tailscale status --json', { encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'] }));
    const name = ((status.Self && status.Self.DNSName) || '').replace(/\.$/, '');
    if (name) {
      publicOrigin = `https://${name}`;
      return publicOrigin;
    }
  } catch { /* no Tailscale here: fall back to how this request arrived */ }
  return `${req.protocol}://${req.get('host')}`;
}

// Device links: list, create, remove. The token is returned once, at
// creation; only its hash is kept, and the list never shows it.
app.get('/api/auth/devices', auth, (req, res) => {
  res.json({
    devices: devices.map(({ id, name, createdAt, lastUsedAt }) =>
      ({ id, name, createdAt, lastUsedAt: lastUsedAt || null, current: id === req.authDevice })),
  });
});

app.post('/api/auth/devices', auth, (req, res) => {
  const name = String((req.body && req.body.name) || '').trim().slice(0, 60) || 'A device';
  const token = crypto.randomBytes(24).toString('base64url');
  const device = {
    id: crypto.randomBytes(6).toString('hex'), name, hash: sha256(token),
    createdAt: new Date().toISOString(), lastUsedAt: null,
  };
  devices.push(device);
  // Past the limit, the links unused the longest go first.
  if (devices.length > DEVICE_LIMIT) {
    devices.sort((a, b) => Date.parse(b.lastUsedAt || b.createdAt) - Date.parse(a.lastUsedAt || a.createdAt));
    devices = devices.slice(0, DEVICE_LIMIT);
  }
  saveDevices();
  res.json({ id: device.id, name, token, url: `${linkOrigin(req)}/#device=${token}` });
});

app.delete('/api/auth/devices/:id', auth, (req, res) => {
  const before = devices.length;
  devices = devices.filter((d) => d.id !== req.params.id);
  if (devices.length === before) return res.status(404).json({ error: 'No such device link.' });
  saveDevices();
  res.json({ ok: true });
});

app.get('/api/status', auth, (req, res) => {
  res.json({
    active: isProcessing,
    goal: currentGoal,
    queueLength: requestQueue.length,
    skillCount: skillRegistry.size,
    auth: {
      queryTokenEnabled: ALLOW_QUERY_TOKEN,
    },
  });
});

// List discovered skills
app.get('/api/skills', auth, (req, res) => {
  const list = [];
  for (const [name, s] of skillRegistry) {
    list.push({
      name,
      description: s.meta.description || s.snippet || '',
      source: s.source,
      invocable: s.meta['user-invokable'] !== 'false',
      usageCount: usageStats.skills[name] || 0,
    });
  }
  res.json({ skills: list });
});

// Reload skill registry
app.post('/api/skills/reload', auth, (req, res) => {
  skillRegistry = discoverSkills();
  console.log(`[Skills] Reloaded — ${skillRegistry.size} skills`);
  res.json({ count: skillRegistry.size });
});

// Read a specific skill's SKILL.md
app.get('/api/skills/:name', auth, (req, res) => {
  const skill = skillRegistry.get(req.params.name);
  if (!skill) return res.status(404).json({ error: 'Skill not found' });
  const content = fs.readFileSync(skill.file, 'utf-8');
  res.json({ name: req.params.name, ...skill.meta, content });
});

// Chat — main endpoint. Supports SSE streaming via Accept header.
app.post('/api/chat', auth, async (req, res) => {
  const { message, skill } = req.body;
  if (!message) return res.status(400).json({ error: 'message required' });

  const wantsStream = (req.headers.accept || '').includes('text/event-stream');

  // Session + usage tracking with strict scope guards
  const sess = touchSession(req.headers['x-session-id'], null);
  const seedResolved = resolveChatRequest(message, skill, []);
  if (seedResolved.error) {
    if (wantsStream) {
      res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        'Connection': 'keep-alive',
        'X-Accel-Buffering': 'no',
      });
      res.write(`data: ${JSON.stringify({ type: 'error', ...seedResolved.error })}\n\n`);
      return res.end();
    }
    return res.status(seedResolved.error.status).json(seedResolved.error);
  }

  const conversationScope = getConversationScope(seedResolved.skill);
  prepareSessionContext(sess, conversationScope);
  const scopedHistory = getScopedHistory(sess, conversationScope);
  const resolved = resolveChatRequest(message, skill, scopedHistory);
  if (resolved.skill) {
    if (!sess.skills.includes(resolved.skill)) sess.skills.push(resolved.skill);
    trackSkillUsage(resolved.skill);
    saveSessions();
  }

  if (resolved.error) {
    if (wantsStream) {
      res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        'Connection': 'keep-alive',
        'X-Accel-Buffering': 'no',
      });
      res.write(`data: ${JSON.stringify({ type: 'error', ...resolved.error })}\n\n`);
      return res.end();
    }
    return res.status(resolved.error.status).json(resolved.error);
  }

  const prompt = resolved.prompt;

  if (wantsStream) {
    // SSE streaming response
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      'Connection': 'keep-alive',
      'X-Accel-Buffering': 'no',
      'X-Session-ID': sess.id,
      'Access-Control-Expose-Headers': 'X-Session-ID',
    });
    res.flushHeaders();  // Force headers out immediately

    // Create a server-side job to buffer results for mobile reconnect
    const job = createJob();

    // Send initial event (includes session ID and jobId for client reconnects)
    res.write(`data: ${JSON.stringify({ type: 'start', skill: resolved.skill || null, mode: resolved.mode, sessionId: sess.id, jobId: job.id })}\n\n`);

    // Keepalive heartbeat — real data events so they flush through any
    // intermediate buffering and keep mobile Safari from killing the connection
    const heartbeat = setInterval(() => {
      try { res.write(`data: ${JSON.stringify({ type: 'heartbeat', ts: Date.now() })}\n\n`); } catch {}
    }, 10000);

    try {
      currentGoal = resolved.currentGoal;
      appendHistory(sess, 'user', message);
      sess.contextLastActivity = Date.now();
      saveSessions();
      const result = await enqueue(() => {
        return runClaudeStreaming(prompt, (evt) => {
          // Buffer to job for mobile reconnect
          if (evt.type === 'text') job.text += evt.text || '';
          if (evt.type === 'done') { job.status = 'done'; job.result = evt.result || null; }
          if (evt.type === 'error') { job.status = 'error'; job.error = evt.error || 'Unknown error'; }
          // Forward each streaming event to the client
          try { res.write(`data: ${JSON.stringify(evt)}\n\n`); } catch {}
        }, { skill: resolved.skill });
      });
      appendHistory(sess, 'assistant', result);
      sess.contextLastActivity = Date.now();
      saveSessions();
      // Final done event (runClaudeStreaming already sends done, but ensure connection closes)
      res.end();
    } catch (err) {
      const e = classifyError(err, 'chat_stream_failed');
      console.error('[Chat:stream] Error:', e.error);
      job.status = 'error';
      job.error = e.error || 'Unknown error';
      res.write(`data: ${JSON.stringify({ type: 'error', ...e })}\n\n`);
      res.end();
    } finally {
      clearInterval(heartbeat);
    }
  } else {
    // Non-streaming JSON response (backwards compatible)
    res.setHeader('X-Session-ID', sess.id);
    res.setHeader('Access-Control-Expose-Headers', 'X-Session-ID');
    try {
      currentGoal = resolved.currentGoal;
      appendHistory(sess, 'user', message);
      sess.contextLastActivity = Date.now();
      saveSessions();
      const result = await enqueue(() => runClaude(prompt, { skill: resolved.skill }));
      appendHistory(sess, 'assistant', result);
      sess.contextLastActivity = Date.now();
      saveSessions();
      res.json({ result, skill: resolved.skill || null, mode: resolved.mode, sessionId: sess.id });
    } catch (err) {
      const e = classifyError(err, 'chat_failed');
      console.error('[Chat] Error:', e.error);
      res.status(500).json(e);
    }
  }
});

// Job result polling — lets mobile clients reconnect after SSE drops
app.get('/api/jobs/:id', auth, (req, res) => {
  const job = jobs.get(req.params.id);
  if (!job) return res.status(404).json({ error: 'Job not found or expired' });
  res.json({ id: job.id, status: job.status, text: job.text, result: job.result, error: job.error });
});

// Chat with SSE streaming (GET — kept for direct URL/EventSource usage)
app.get('/api/chat/stream', auth, async (req, res) => {
  const message = String(req.query.q || '');
  const skill   = String(req.query.skill || '');
  if (!message) return res.status(400).json({ error: 'q param required' });

  const sess = touchSession(req.headers['x-session-id'] || req.query.sessionId, null);
  const seedResolved = resolveChatRequest(message, skill || null, []);
  if (!seedResolved.error) {
    const conversationScope = getConversationScope(seedResolved.skill);
    prepareSessionContext(sess, conversationScope);
  }
  const resolved = seedResolved.error
    ? seedResolved
    : resolveChatRequest(message, skill || null, getScopedHistory(sess, getConversationScope(seedResolved.skill)));
  if (resolved.error) {
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      'Connection': 'keep-alive',
      'X-Accel-Buffering': 'no',
    });
    res.write(`data: ${JSON.stringify({ type: 'error', ...resolved.error })}\n\n`);
    return res.end();
  }

  res.writeHead(200, {
    'Content-Type': 'text/event-stream',
    'Cache-Control': 'no-cache',
    'Connection': 'keep-alive',
    'X-Accel-Buffering': 'no',
  });
  res.flushHeaders();  // Force headers out immediately

  const prompt = resolved.prompt;

  res.write(`data: ${JSON.stringify({ type: 'start', skill: resolved.skill || null, mode: resolved.mode })}\n\n`);

  // Keepalive heartbeat — real data events so they flush through any
  // intermediate buffering and keep mobile Safari from killing the connection
  const heartbeat = setInterval(() => {
    try { res.write(`data: ${JSON.stringify({ type: 'heartbeat', ts: Date.now() })}\n\n`); } catch {}
  }, 10000);

  try {
    currentGoal = resolved.currentGoal;
    appendHistory(sess, 'user', message);
    sess.contextLastActivity = Date.now();
    saveSessions();
    const result = await enqueue(() => {
      return runClaudeStreaming(prompt, (evt) => {
        try { res.write(`data: ${JSON.stringify(evt)}\n\n`); } catch {}
      }, { skill: resolved.skill });
    });
    appendHistory(sess, 'assistant', result);
    sess.contextLastActivity = Date.now();
    saveSessions();
    res.end();
  } catch (err) {
    const e = classifyError(err, 'chat_stream_failed');
    res.write(`data: ${JSON.stringify({ type: 'error', ...e })}\n\n`);
    res.end();
  } finally {
    clearInterval(heartbeat);
  }
});

// Quick skill invocation (no chat context, just run it)
app.post('/api/invoke/:skill', auth, async (req, res) => {
  const name = req.params.skill;
  const skill = skillRegistry.get(name);
  if (!skill) {
    return res.status(404).json({
      code: 'skill_not_found',
      error: `Skill "${name}" not found`,
      hint: 'Use /api/skills to list invocable skills.',
    });
  }

  const { args } = req.body;
  const prompt = buildInvokePrompt(name, args);

  const sess = touchSession(req.headers['x-session-id'], name);
  prepareSessionContext(sess, getConversationScope(name));
  trackSkillUsage(name);
  res.setHeader('X-Session-ID', sess.id);
  res.setHeader('Access-Control-Expose-Headers', 'X-Session-ID');

  try {
    currentGoal = `/${name} ${(args || '').substring(0, 40)}`;
    appendHistory(sess, 'user', formatInvokeHistoryEntry(name, args));
    const result = await enqueue(() => runClaude(prompt, { skill: name }));
    appendHistory(sess, 'assistant', result);
    res.json({ skill: name, result, sessionId: sess.id });
  } catch (err) {
    const e = classifyError(err, 'invoke_failed');
    appendHistory(sess, 'assistant', `Error: ${e.error}${e.hint ? `\n\n${e.hint}` : ''}`);
    res.status(500).json(e);
  }
});

// Session info
app.get('/api/session', auth, (req, res) => {
  const sess = getOrCreateSession(req.headers['x-session-id']);
  const now  = Date.now();
  res.setHeader('X-Session-ID', sess.id);
  res.setHeader('Access-Control-Expose-Headers', 'X-Session-ID');
  res.json({
    id:             sess.id,
    createdAt:      sess.createdAt,
    lastActivity:   sess.lastActivity,
    messageCount:   sess.messageCount,
    skills:         sess.skills,
    history:        sess.history || [],
    expiresIn:      isFinite(SESSION_TTL_MS) ? Math.max(0, SESSION_TTL_MS - (now - sess.lastActivity)) : null,
    activeSessions: activeSessions.size,
  });
});

// Skill usage stats
app.get('/api/usage', auth, (req, res) => {
  const sorted = Object.entries(usageStats.skills)
    .sort(([, a], [, b]) => b - a)
    .map(([name, count]) => ({ name, count }));
  res.json({ skills: sorted, total: sorted.reduce((s, x) => s + x.count, 0) });
});

// Restart the API process so the launcher can relaunch it.
app.post('/api/admin/restart', auth, (req, res) => {
  const force = req.body?.force === true;
  const busy = isProcessing || requestQueue.length > 0 || activeProcess;

  if (busy && !force) {
    return res.status(409).json({
      restarting: false,
      error: 'Server is busy',
      hint: 'Retry when the queue is empty, or send {"force":true} to cancel the active Claude process and restart anyway.',
      active: isProcessing,
      queueLength: requestQueue.length,
    });
  }

  if (force) {
    requestQueue = [];
    if (activeProcess) {
      try { activeProcess.kill('SIGTERM'); } catch {}
      activeProcess = null;
    }
  }

  res.json({ restarting: true, exitCode: RESTART_EXIT_CODE, forced: force });
  setTimeout(() => scheduleRestart(`remote API request from ${req.ip}${force ? ' (forced)' : ''}`), 100);
});

// Cancel current request (kills the Claude process)
app.post('/api/cancel', auth, (req, res) => {
  if (activeProcess) {
    try { activeProcess.kill('SIGTERM'); } catch {}
    activeProcess = null;
    console.log('[Cancel] Killed active Claude process');
    res.json({ cancelled: true });
  } else {
    res.json({ cancelled: false, message: 'Nothing running' });
  }
});

// ---------------------------------------------------------------------------
// Latest Notes — scan Obsidian vault for recently modified notes
// ---------------------------------------------------------------------------
const VAULT_PATH = path.join('C:', 'Users', 'nuno_', 'Documents', 'Obsidian Vault');
const LIBRARY_REL = 'Research/Library';
const PODCASTS_REL = 'Podcasts';

// The vault name in a deep link is the vault name on the device that OPENS the
// link — the phone — which is not this machine's folder name. Here the folder is
// "Obsidian Vault" while the phone's vault is "Rabbidfly Vault", so the two are
// unrelated strings and reading one off the other sends you chasing ghosts.
// Override with OBSIDIAN_VAULT_NAME if the phone's vault is ever renamed.
const VAULT_LINK_NAME = process.env.OBSIDIAN_VAULT_NAME || 'Rabbidfly Vault';

// Scan the vault once and return every note, newest first. Shared by all three
// note endpoints — they differ only in how they group the result.
function scanVaultNotes() {
  const scanDirs = [
    path.join(VAULT_PATH, 'Research', 'Library'),
    path.join(VAULT_PATH, 'Podcasts'),
  ];

  const notes = [];

  function scanRecursive(dir) {
    let entries;
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); }
    catch { return; }

    for (const entry of entries) {
      const fullPath = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        const lowerName = entry.name.toLowerCase();
        if (lowerName === 'transcripts' || lowerName === 'attachments' || entry.name === '00 MOC') continue;
        scanRecursive(fullPath);
      } else if (entry.isFile() && entry.name.endsWith('.md')) {
        try {
          const stat = fs.statSync(fullPath);
          if (stat.size < 1024) continue;
          // Skip show index files (e.g., "Moonshots with Peter Diamandis/Moonshots with Peter Diamandis.md")
          const parentName = path.basename(path.dirname(fullPath));
          if (entry.name === parentName + '.md') continue;
          const relativePath = path.relative(VAULT_PATH, fullPath).replace(/\\/g, '/');
          const folder = path.basename(path.dirname(fullPath));
          const title = entry.name.replace(/\.md$/, '');
          const filePath = relativePath.replace(/\.md$/, '');
          // Deep link: / stays a separator so Obsidian resolves the path, every
          // segment is encoded, and so is the vault name — a raw space in the
          // query only worked because the browser silently encoded it for us.
          const encodedFile = filePath.split('/').map(s => encodeURIComponent(s)).join('/');
          const obsidianUrl = `obsidian://open?vault=${encodeURIComponent(VAULT_LINK_NAME)}&file=${encodedFile}`;

          // Topic = first folder below Research/Library (e.g. "01 Agent Harnesses
          // & Architecture"); for podcasts it's the show folder.
          let section = 'Other';
          let topic = folder;
          if (relativePath.startsWith(LIBRARY_REL + '/')) {
            section = 'Library';
            const rest = relativePath.slice(LIBRARY_REL.length + 1).split('/');
            topic = rest.length > 1 ? rest[0] : 'Library root';
          } else if (relativePath.startsWith(PODCASTS_REL + '/')) {
            section = 'Podcasts';
            const rest = relativePath.slice(PODCASTS_REL.length + 1).split('/');
            topic = rest.length > 1 ? rest[0] : 'Podcasts root';
          }
          const topicMatch = /^(\d{2})\s+(.*)$/.exec(topic);
          const topicKey = topicMatch ? topicMatch[1] : topic;
          const topicLabel = topicMatch ? topicMatch[2] : topic;

          notes.push({
            title, path: relativePath, modified: stat.mtime.toISOString(),
            folder, section, topic, topicKey, topicLabel, obsidianUrl,
          });
        } catch {}
      }
    }
  }

  for (const dir of scanDirs) scanRecursive(dir);
  notes.sort((a, b) => new Date(b.modified) - new Date(a.modified));
  return notes;
}

// `?days=N` trims to the last N days. days=0 (or `all`) disables the window.
function applyDaysWindow(notes, daysParam, fallback) {
  const raw = daysParam === undefined ? fallback : daysParam;
  if (raw === 'all') return notes;
  const days = parseInt(raw, 10);
  if (!Number.isFinite(days) || days <= 0) return notes;
  const cutoff = Date.now() - days * 24 * 60 * 60 * 1000;
  return notes.filter(n => new Date(n.modified).getTime() >= cutoff);
}

// ISO-8601 week number (weeks start Monday, week 1 contains the first Thursday)
function isoWeekOf(date) {
  const t = new Date(Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()));
  const dayNum = t.getUTCDay() || 7;          // Sunday = 7, not 0
  t.setUTCDate(t.getUTCDate() + 4 - dayNum);  // shift to the week's Thursday
  const yearStart = new Date(Date.UTC(t.getUTCFullYear(), 0, 1));
  const week = Math.ceil(((t - yearStart) / 86400000 + 1) / 7);
  return { year: t.getUTCFullYear(), week };
}

function weekBounds(date) {
  const dayNum = date.getDay() || 7;
  const start = new Date(date.getFullYear(), date.getMonth(), date.getDate() - (dayNum - 1));
  const end = new Date(start.getFullYear(), start.getMonth(), start.getDate() + 6, 23, 59, 59);
  return { start, end };
}

const MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const fmtDay = d => `${MONTHS[d.getMonth()]} ${d.getDate()}`;

app.get('/api/recent-notes', auth, (req, res) => {
  res.json(applyDaysWindow(scanVaultNotes(), req.query.days, 7));
});

// Notes grouped by Library subfolder / podcast show — the "By Topic" reader view
app.get('/api/notes-by-topic', auth, (req, res) => {
  const notes = applyDaysWindow(scanVaultNotes(), req.query.days, 'all');
  const byTopic = new Map();

  for (const note of notes) {
    let group = byTopic.get(note.topic);
    if (!group) {
      group = {
        topic: note.topic,
        topicKey: note.topicKey,
        topicLabel: note.topicLabel,
        section: note.section,
        count: 0,
        latest: note.modified,   // notes are newest-first, so the first wins
        notes: [],
      };
      byTopic.set(note.topic, group);
    }
    group.count++;
    group.notes.push(note);
  }

  const groups = [...byTopic.values()].sort((a, b) =>
    a.section === b.section ? b.count - a.count : (a.section === 'Library' ? -1 : 1));

  res.json({ total: notes.length, groups });
});

// Notes grouped by ISO week — the "By Date" reader view
app.get('/api/notes-by-week', auth, (req, res) => {
  const notes = applyDaysWindow(scanVaultNotes(), req.query.days, 'all');
  const byWeek = new Map();

  for (const note of notes) {
    const date = new Date(note.modified);
    const { year, week } = isoWeekOf(date);
    const id = `${year}-W${String(week).padStart(2, '0')}`;
    let group = byWeek.get(id);
    if (!group) {
      const { start, end } = weekBounds(date);
      group = {
        week: id,
        weekNumber: week,
        year,
        label: `W${week}`,
        range: `${fmtDay(start)} – ${fmtDay(end)}`,
        start: start.toISOString(),
        end: end.toISOString(),
        count: 0,
        notes: [],
      };
      byWeek.set(id, group);
    }
    group.count++;
    group.notes.push(note);
  }

  const groups = [...byWeek.values()].sort((a, b) => new Date(b.start) - new Date(a.start));
  res.json({ total: notes.length, groups });
});

// ─────────────────────────────────────────────────────────────
// Gym tracker — the 12-week cycling strength program, two profiles.
// All data logic lives in gym-store.js; these routes are transport only.
// ─────────────────────────────────────────────────────────────

const GYM_ERROR_STATUS = {
  gym_not_configured: 404,
  gym_profile_required: 400,
  gym_week_not_found: 404,
  gym_session_not_found: 404,
  gym_invalid_entry: 400,
  gym_session_complete: 409,
  gym_session_out_of_sequence: 409,
  gym_session_empty: 400,
  gym_data_corrupt: 500,
};

function gymHandler(fn) {
  return (req, res) => {
    try {
      fn(req, res);
    } catch (err) {
      const status = GYM_ERROR_STATUS[err.code] || 500;
      res.status(status).json({ code: err.code || 'gym_failed', error: err.message });
    }
  };
}

const gymProfileId = (req) => String(req.query.profile || '');

app.get('/api/gym/profiles', auth, gymHandler((req, res) => {
  if (!gymStore.isEnabled()) return res.json({ enabled: false, profiles: [] });
  res.json({ enabled: true, units: gymStore.getUnits(), profiles: gymStore.listProfiles() });
}));

app.get('/api/gym/week/:n', auth, gymHandler((req, res) => {
  res.json(gymStore.getWeek(gymProfileId(req), parseInt(req.params.n, 10)));
}));

app.get('/api/gym/session/:week/:day', auth, gymHandler((req, res) => {
  res.json(gymStore.getSession(gymProfileId(req),
    parseInt(req.params.week, 10), parseInt(req.params.day, 10)));
}));

// Sessions are done in program order. Writing and finishing are allowed on any
// session already done and on the next one; anything later is locked with 409.
// GET stays open for a locked session so the app can show it read-only, and
// reopen needs no check because it only applies to a session already finished.
app.put('/api/gym/session/:week/:day', auth, gymHandler((req, res) => {
  const profileId = gymProfileId(req);
  const week = parseInt(req.params.week, 10);
  const day = parseInt(req.params.day, 10);
  gymStore.assertInSequence(profileId, week, day);
  res.json(gymStore.saveSession(profileId, week, day, req.body || {}));
}));

app.post('/api/gym/session/:week/:day/finish', auth, gymHandler((req, res) => {
  const profileId = gymProfileId(req);
  const week = parseInt(req.params.week, 10);
  const day = parseInt(req.params.day, 10);
  gymStore.assertInSequence(profileId, week, day);

  // Save and recompute first, synchronously. The log must survive even if the
  // model run fails, times out, or the phone drops off the network.
  // The phone sends its own calendar date: it is where the workout happened, and
  // the UTC date is already tomorrow after 8pm in Toronto. The store validates
  // the hint and ignores it when the log already carries a date.
  const { performedOn } = req.body || {};
  const { log, maxes } = gymStore.finishSession(profileId, week, day, new Date(), performedOn);

  // buildInvokePrompt reads the skill file off the registry, so it throws when
  // gym-cyclist is not installed — which is every clone that lacks the private
  // skill. Degrade to a saved log with no assessment rather than a 500 over a
  // session that was already written.
  if (GYM_ASSESSMENT_DISABLED || !skillRegistry.has('gym-cyclist')) {
    return res.json({ log, maxes, jobId: null,
      assessmentSkipped: GYM_ASSESSMENT_DISABLED
        ? 'Assessments are turned off by GYM_ASSESSMENT_DISABLED, so the log was saved without one.'
        : 'The gym-cyclist skill is not installed, so the log was saved without an assessment.' });
  }

  const prompt = buildInvokePrompt('gym-cyclist',
    `Assess the session just completed: profile=${profileId} week=${week} day=${day}. `
    + 'Read the log, write the assessment file, apply the adjustment rules, and if all '
    + 'three days of this week are logged, generate the next week. '
    + 'The session may have been reopened and finished again, so the log and the maxes can '
    + 'differ from what any existing assessment or next-week file was built from. Rewrite and '
    + 'recompute from the current data; never skip a step because its output already exists. '
    + 'Reply with the short summary only.');
  trackSkillUsage('gym-cyclist');
  currentGoal = `/gym-cyclist W${week}D${day} ${profileId}`;
  const job = runJobDetached(prompt, { skill: 'gym-cyclist' });

  res.json({ log, maxes, jobId: job.id });
}));

app.post('/api/gym/session/:week/:day/reopen', auth, gymHandler((req, res) => {
  res.json(gymStore.reopenSession(gymProfileId(req),
    parseInt(req.params.week, 10), parseInt(req.params.day, 10)));
}));

app.get('/api/gym/exercises', auth, gymHandler((req, res) => {
  // The library itself is shared, but every gym route except /profiles states a
  // profile — the client always has one, and an unnamed or unknown profile is a
  // bug worth surfacing rather than quietly serving.
  gymStore._requireProfile(gymProfileId(req));
  res.json(gymStore.getExercises());
}));

app.get('/api/gym/stats', auth, gymHandler((req, res) => {
  res.json(gymStore.getStats(gymProfileId(req)));
}));

app.get('/api/gym/assessments', auth, gymHandler((req, res) => {
  res.json({ assessments: gymStore.listAssessments(gymProfileId(req)) });
}));

// ---------------------------------------------------------------------------
// Serve static reports (HTML files in project root)
// ---------------------------------------------------------------------------
app.get('/report/:filename', (req, res) => {
  const filename = path.basename(req.params.filename); // prevent path traversal
  const reportPath = path.join(__dirname, '..', '..', '..', filename);
  if (fs.existsSync(reportPath) && filename.endsWith('.html')) {
    res.sendFile(reportPath);
  } else {
    res.status(404).send('<h1>Report not found</h1>');
  }
});

// ---------------------------------------------------------------------------
// Serve the UI
// ---------------------------------------------------------------------------
// The page's markdown renderer, so it doesn't depend on the phone reaching a CDN.
const MARKED_PATH = path.join(path.dirname(require.resolve('marked')), '..', 'marked.min.js');
app.get('/vendor/marked.min.js', (req, res) => {
  res.sendFile(MARKED_PATH, { maxAge: '1d' });
});

app.get('/', (req, res) => {
  const uiPath = path.join(__dirname, 'ui.html');
  if (fs.existsSync(uiPath)) {
    res.sendFile(uiPath);
  } else {
    res.send('<h1>UI not found — create ui.html</h1>');
  }
});

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------
serverHandle = app.listen(PORT, HOST, () => {
  // Disable Node.js default request timeout (300s) — Claude handles its own timeout
  serverHandle.timeout = 0;
  serverHandle.requestTimeout = 0;
  serverHandle.headersTimeout = 0;
  serverHandle.keepAliveTimeout = 0;

  console.log('');
  console.log(`🚀  Remote Skills API running on port ${PORT}`);
  console.log(`📍  Local:     http://localhost:${PORT}`);
  console.log(`📱  Tailscale: ${TAILSCALE_HOST ? `https://${TAILSCALE_HOST}` : 'tailscale serve --bg ' + PORT}`);
  console.log(`🔌  Listening: ${HOST}`);
  console.log(`🔐  Auth:      API_SECRET ${API_SECRET ? '✅' : '❌ MISSING'}`);
  console.log(`👤  Tailscale sign-in: ${TAILSCALE_LOGINS.size && TAILSCALE_HOST ? [...TAILSCALE_LOGINS].join(', ') : 'OFF'}`);
  console.log(`🛡️  Query auth: ${ALLOW_QUERY_TOKEN ? 'ENABLED' : 'DISABLED (header-only)'}`);
  console.log(`🤖  Model:     ${CLAUDE_MODEL}`);
  console.log(`📦  Skills:    ${skillRegistry.size} discovered`);
  console.log(`💡  Claude:    ${CLAUDE_PATH}`);
  console.log(`🔁  Restart code: ${RESTART_EXIT_CODE}`);
  console.log(`⏱️  Session TTL: ${isFinite(SESSION_TTL_MS) ? `${SESSION_TTL_HOURS}h` : 'unlimited'}`);
  console.log(`💰  Budget cap: ${MAX_BUDGET_USD != null ? `$${MAX_BUDGET_USD}` : 'none'}`);
  console.log(`🔧  Tool cap:   ${MAX_TOOL_CALLS > 0 ? `${MAX_TOOL_CALLS} calls` : 'none'}`);
  console.log(`⏱️  Claude timeout: ${CLAUDE_TIMEOUT_MS > 0 ? `${CLAUDE_TIMEOUT_MS / 1000}s` : 'none'}`);
  console.log('');
});
