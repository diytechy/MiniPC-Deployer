# Configuration reference

This file holds one section so far: the AI-usage feeder's knobs. It exists so a
knob has one place that says what it is, what reads it and what happens when it
is wrong. The authoritative defaults and the long reasons are the comments in
`stack/.env.example`; the design is `stack/ai-usage/README.md`.

## AI-usage feeder (`stack/ai-usage/`, SR-021, SR-067, SR-068, SR-069)

All knobs live in the hub's `/opt/homehub/stack/.env` (the file
`homehub-ai-usage.service` loads with `EnvironmentFile=`). **No credential is
ever a knob**: the feeder reads the sign-ins a person made as
`AI_USAGE_USER_ACCOUNT` and never writes one.

### Choosing the rings: `AI_USAGE_SOURCES`

Comma-separated, whitespace ignored, an unknown name **refused** (the feeder
exits, it does not skip).

| Source | Posts | Credential the service reads | Opt-in? |
|---|---|---|---|
| `codex` | `ai-usage-codex` | none: the child `codex app-server` reads its own `CODEX_HOME` | in the default |
| `claude` | `ai-usage-claude-session`, `-weekly`, `-weekly-fable` | `AI_USAGE_CLAUDE_CREDENTIALS` | in the default |
| `claude2` | `ai-usage-claude2-session`, `-weekly`, `-weekly-fable` | `AI_USAGE_CLAUDE2_CREDENTIALS` | **yes** |
| `gemini` | `ai-usage-gemini-daily` | `AI_USAGE_GEMINI_CREDENTIALS` | **yes** |
| `opencode` | `ai-usage-opencode-weekly`, `-monthly` | `AI_USAGE_OPENCODE_AUTH` | in the default |
| `antigravity` | `ai-usage-antigravity-weekly`, `-session` (the Gemini pool); `ai-usage-antigravity3p-weekly`, `-session` (Claude and GPT). Argon's `ai-usage-antigravityargon-weekly` ended with its pool on 2026-11-23 | none: the feeder reads `/var/lib/homehub-ai-antigravity/usage.json`, written by `homehub-antigravity-usage.service`, which runs `agy` with the login agy keeps in `~/.gemini/antigravity-cli/` | **yes** |

The absent-knob default is `codex,claude,opencode`. The ring set the wall is
built for since 2026-11-22 (Owner rulings D1-D5, HomeHub
`docs/ANTIGRAVITY_RINGS_PLAN_2026-11-22.md`) is:

```
AI_USAGE_SOURCES=claude,codex,antigravity,opencode
```

The one source `antigravity` is two rings, one per Antigravity pool, in the
place Gemini's ring had: Claude, Codex / Antigravity Gemini, Antigravity
Claude+GPT / OpenCode. It was three until 2026-11-28: Google folded the Argon
pool into the Gemini pool on 2026-11-23, and its ring was retired. Before that the set was
`claude,claude2,codex,gemini,opencode`; `gemini` reads a quota Google stopped
serving to Google AI Pro and Ultra on 2026-06-18, and is switched off (D5) and
kept for a week before it is deleted.

`claude2`, `gemini` and `antigravity` never switch themselves on, because each
needs its own sign-in first (`ai-cli-status.sh`, run at the end of
`setup-ai-usage.sh`, prints what is owed; `gauge_login.py login <source>` does
it; the `refresh-gauge-logins` skill has the detail).

**Changing the set** (the panel draws whatever is served, so this is the whole
feeder-side edit):

1. Edit `AI_USAGE_SOURCES` in `/opt/homehub/stack/.env`.
2. `sudo bash /opt/homehub/stack/ai-usage/setup-ai-usage.sh`. This installs or
   removes the matching token keepers (`homehub-claude-refresh@claude2.timer`,
   `homehub-gemini-refresh.timer`) and the Antigravity collector
   (`homehub-antigravity-usage.timer`, which runs `agy`); skipping it leaves a new
   source with nothing keeping its token alive, or for Antigravity nothing to
   read at all.
3. `sudo systemctl restart homehub-ai-usage.timer`, or run one cycle now with
   `sudo systemctl start homehub-ai-usage.service`.

The panel's own ring list (`gaugeRings` in the hub-served panel config) is the
panel builder's and is not described here.

### Per-source knobs

| Knob | Default | Meaning |
|---|---|---|
| `AI_USAGE_CLAUDE_CREDENTIALS` | `/home/homehub-ai/.claude/.credentials.json` | Account 1's credential file. |
| `AI_USAGE_CLAUDE2_CREDENTIALS` | `/home/homehub-ai/.claude-2/.credentials.json` | Account 2's file, inside the directory it was signed in under with `CLAUDE_CONFIG_DIR`. **Never a copy of account 1's**: the refresh token is single-use and rotating. |
| `AI_USAGE_CLAUDE_VERSION` | `2.0.0` | The `claude-code/<version>` user agent both accounts send. |
| `AI_USAGE_GEMINI_CREDENTIALS` | `/home/homehub-ai/.gemini/oauth_creds.json` | The file Gemini CLI maintains. Read for `access_token` and `expiry_date` only; the feeder never refreshes or writes it. |
| `AI_USAGE_GEMINI_MODELS` | blank | Model ids, comma-separated, **exactly as the quota call names them**. The gauge is the lowest remaining fraction among them, and the label says so. Blank means every bucket returned (label: "all models"). A named model with no bucket **refuses the reading**. |
| `AI_USAGE_GEMINI_PROJECT` | blank | Only for an account whose `loadCodeAssist` answer names no project. |
| `AI_USAGE_GEMINI_URL` | `https://cloudcode-pa.googleapis.com/v1internal` | Base of the two Gemini calls. Must be `https`. Not in `.env.example`: there is no reason to move it except a test. |
| `AI_USAGE_CODEX_BIN` | `codex` | The binary the Codex reader launches. |
| `AI_USAGE_TIMEOUT_SECONDS` | `30` | Per-source timeout, whole seconds. |
| `AI_USAGE_STATE_FILE` | `/var/lib/homehub-ai/usage-state.json` | The one file the feeder writes. Must stay inside `/var/lib/homehub-ai`. |
| `AI_USAGE_CLAUDE_INTERVAL`, `AI_USAGE_CLAUDE2_INTERVAL`, `AI_USAGE_GEMINI_INTERVAL`, `AI_USAGE_OPENCODE_INTERVAL` | blank = `60` | Seconds between reads of that source (SR-095), a whole number from 60 to 600. The timer runs every minute; a source whose interval has not passed is skipped. Anything else is **refused** by name at the unit's `--check`. |
| `AI_USAGE_ANTIGRAVITY_INTERVAL` | blank = `60` | How often the feeder reads the Antigravity **collector's file** (a local read), same bounds. `agy` itself runs every five minutes on `homehub-antigravity-usage.timer` whatever this says, and the feeder calls the file stale (a plain failure) once it is more than 16 minutes old (`ANTIGRAVITY_MAX_AGE_SECONDS`: three collector periods and a minute). |
| `AI_USAGE_CODEX_INTERVAL` | blank = `120` | The same for Codex. Longer by default because each read spawns `codex app-server` (~1.5 s of CPU on the hub, measured 2026-10-22); `60` makes it every minute at that cost. |

### How often, and what happens when a vendor objects (SR-095)

The timer fires every minute. Each source keeps, in the state file, when it was
last read, when it is next due, how far it has backed off and its
authentication history, so the next cycle -- a new process -- carries on where
it left off.

* **429 or 5xx**: the source backs off. A `Retry-After` header (seconds or an
  HTTP date) is honoured to the second, even past ten minutes (up to 24 h);
  without one the source's interval doubles per throttled attempt up to 10
  minutes. The last reading stays on the wall at its true `observed_at`.
* **A dead login** greys the source's gauges only after failed authentication
  **attempts** numbering at least two and spanning at least 10 minutes. Skipped
  cycles do not count, a success resets, a network failure counts neither way.
* **Changing an interval**: edit the knob in `/opt/homehub/stack/.env`; the next
  cycle reads it (no restart needed). Run `sudo -u homehub-ai python3
  /opt/homehub/stack/ai-usage/ai_usage_feeder.py --check` to see a refusal.

### What a failure looks like in the journal

`journalctl -u homehub-ai-usage.service` prints one line per failure, prefixed by
the source name.

| Line | Meaning |
|---|---|
| `claude: credential … carries no usable key` followed by `claude: authentication failure, attempt 1 over 0s - last reading kept until confirmed (2 attempts over 600s)` | An authentication-class failure. The gauge keeps its last reading until the failure is confirmed. |
| `… authentication failure, attempt 11 over 600s - CONFIRMED, its gauges are posted unavailable` | Failed attempts have now spanned 10 minutes: the source's gauges go grey (posted with no `observed_at`) and **stay grey** until a real reading arrives. |
| `opencode: https://…: HTTP 429 (rate-limit headers: retry-after=120, …)` then `opencode: backing off 120s (level 1, Retry-After 120s honoured)` | The vendor throttled the source. Its gauges keep their last reading; the next lines for it are `INFO opencode: skipped - backing off, Ns left (level 1, Retry-After)` until it is due. |
| `INFO codex: skipped - not due for 45s (reads every 120s)` | Normal: that source's own interval has not passed. Not a failure. |
| `codex: JSON-RPC error -32603: … token_expired …` | Codex rejected the login server-side. The message is truncated to 200 characters and long opaque strings are replaced by `[redacted]`. |
| `gemini: the CLI's access token has expired and has not been renewed …` | The token keeper is not renewing it. Check `systemctl status homehub-gemini-refresh.service`. |
| `gemini-refresh: DEAD LOGIN - the CLI asked for an interactive sign-in …` (from `homehub-gemini-refresh.service`, exit 4) | Gemini CLI's stored login cannot be renewed. Sign in again; the ring is grey (or about to be) until then. |
| `antigravity: antigravity: agy reports the sign-in is not valid (agy answered ERROR: authentication failed or timed out)` | The collector ran `agy` and agy's own answer says its login is dead. Authentication class, but counted once per collector RUN (not per read) and confirmed only after 3 consecutive distinct `auth` runs spanning 900 s (about 15 minutes); any `ok` or `error` run in between resets the count, because agy's output during a network or OAuth outage is unmeasured and may read the same. Sign in again with `gauge_login.py login antigravity`. |
| `antigravity: antigravity: the sign-in at …/antigravity-oauth-token is gone …` | The login file was removed (the dead-login drill does this); the collector's gate then skips agy, so the feeder says it. Authentication class, the house rule: confirmed after two reads spanning 10 minutes. |
| `antigravity: antigravity: the collector's last reading is Ns old …` / `… the collector's last run failed (…)` | `homehub-antigravity-usage.timer` is not running, or agy failed for a reason that is not the login (a timeout, no JSON), or agy answered "not signed in" while Google's sign-in endpoint was unreachable or answered 5xx (`auth answer while Google's sign-in endpoint was unreachable` / `… answered 5xx`: the collector's probe). An ordinary failure, and it ends an authentication streak. `journalctl -u homehub-antigravity-usage.service` has the collector's one line. |
| `INFO antigravity: gauge(s) unavailable this cycle: antigravity gemini-weekly: absent from the answer` | agy answered, but one pool's bucket was missing or refused; that one gauge reads unavailable, the rest are live. Google has changed these pools before: the ids are not a documented API. |
| `<url>: HTTP 401` | The vendor refused the token. Authentication class. |
| anything else (`HTTP 500`, `…: URLError`, `body is not JSON`) | An ordinary failure. The last reading is re-posted at its original stamp and ages out on its own horizon. |

What counts as authentication, and nothing else: an HTTP 401; Codex's
`token_expired` (or a 401 stated as such in its error frame); Claude's
credential file carrying no usable key (Claude readers only, because the same
words once came from a renamed OpenCode schema); Gemini's access token being past
its own `expiry_date`; Antigravity's collector reporting agy's own
"authentication failed" (or its sign-in prompt), or its login file being gone.

The count of consecutive authentication-failed cycles is kept in the state file
under the reserved key `__auth_failures__` (counts only), so it survives the
feeder being a one-shot unit; it does not survive a reimage. Any cycle in which
the source succeeds, or fails some other way, resets it.
