# The weight feeder (SR-022, SN-040, IF-014)

One body-weight reading, posted to NagLight as the `weight` gauge, against the
goal the person declared **in their own definitions**. A plain hub service on a
15-minute timer. Ships **OFF** (`WEIGHT_ENABLED=false`).

It **replaces** NagLight's `feeders/weight-manual.ps1` by posting the same gauge
id: NagLight upserts by id, so a different id would stand a second weight bar
beside the first and the two would disagree the moment one source went quiet.
The manual script remains the degraded path.

---

## Status: the gate is CLEARED — the parser is written against a real body

**`stack/weight/weight_feeder.py` now carries `parse_weight_datapoint`, and it
was written against a response body a human actually saw.** On **2026-09-09**
the Owner ran `weight_oauth.py capture` against the live API and got **HTTP 200,
712 bytes**, with one data point. B7's standard — "one real call, verified,
*before* the parser is written" — was met, not waived: from the block's start
until that capture this file said *no parser exists*, and the tests asserted the
absence by name. Those absence assertions have been **replaced by correctness
assertions**, not quietly dropped; `docs/status.md` carries the record.

The reason the gate mattered, restated because it is the reason the parser looks
the way it does: a usage parser that is one field off posts an obviously silly
percentage, while **a weight parser that reads grams as kilograms posts a
confident, plausible, wrong body weight, and nothing on the wall could tell
anyone**.

### What the captured body settled

**The body itself is not in this repo and never will be** — it carries the
Owner's Google user id and their real body weight. Its *shape* is recorded, in
`weight_feeder.py`'s module docstring and in the test fixtures, with a
placeholder id and a made-up weight.

| what was in doubt | what the body said |
|---|---|
| the top-level key | **`dataPoints`, plural.** Earlier prose in this repo (and the troubleshooting table below, now corrected) guessed `dataPoint`. The observation wins. |
| the unit of `weightGrams` | **grams.** The captured value, divided by 453.59237, is a weight the Owner recognises. |
| which stamp is `observed_at` | `weight.sampleTime.physicalTime` — the instant the reading was *true*, which is what NagLight's staleness rule keys off. Never "now". |
| whether `civilTime` matters | **Yes, and it is a real trap.** See below. |
| pagination | the response carried **no `nextPageToken`**. What the feeder does with one is an *assumption*, marked as one in `list_weight_data_points`. |

### The `civilTime` trap, in one line

The captured `physicalTime` is `2026-09-09T01:24Z`; the captured `civilTime` is
**2026-09-08 20:24 local** (`utcOffset: -18000s`). The weigh-in was a **Monday
evening**; in UTC it is **Tuesday**.

* The **gauge** uses `physicalTime`. That is correct: it is when the reading was
  true, and staleness is measured in elapsed time, not in calendar days.
* Anything that ever needs the reading's **calendar day** — the auto-check-off of
  the `weigh-in` habit that SN-040 gestures at next — **must** use `civilTime`
  (or `physicalTime` shifted by `utcOffset`), *never* `physicalTime`. Otherwise
  it ticks off Tuesday for a Monday-evening weigh-in, every time anyone in this
  timezone stands on a scale after 7pm.

The check-off **is** built now — see *[The automated check-off](#the-automated-check-off-the-second-post)*
below — and it uses `civil_date`, never `observed_at`. What that section also
records is the *other* half of the day problem: the lane the tick is posted on
carries no back-dating at all, so the tick is stamped with the **tracker's**
today. Since **2026-09-10** the tracker runs in the household's zone
(`TZ: ${TIMEZONE}`) rather than UTC, so for a reading taken here those two now
agree — which also moved the day boundary for every other item in the tracker.

### What it does when it cannot read a weight

Every failure is a `SourceFailure`, every `SourceFailure` becomes the ordinary
**unavailable** gauge, and none of them can produce a number.

| what happened | what the feeder does |
|---|---|
| 200, and the account has **never logged a weight** | `NoWeightYet` — a `SourceFailure` **subclass**, so the outcome is the unavailable gauge, and a distinct *type* and sentence so a human is not sent hunting a fault that is not there. **Not** a reading of 0. |
| the body carries **no `dataPoints` key at all** | refused, and *not* read as an empty history: it is a shape nobody has seen, so it is not interpreted. |
| a point with no `weight`, no `weightGrams`, no `sampleTime`, or a number that is not a body weight | that point is skipped; the reading comes from the others. Only if **nothing** on the page is usable does the page fail, and the message then carries every reason. |
| `physicalTime` missing, unparseable, zoneless, before 2025, or **in the future** | refused. A future stamp is what keeps a dead source rendering green, so it is refused rather than clamped to `now`. |
| several readings | the **latest by `physicalTime`** wins. Array order is not trusted. Two points sharing the newest instant with *different* weights are refused rather than ranked. |
| a `nextPageToken` | followed, up to 20 pages; a history still not exhausted after that is refused, because "the latest" would be a claim the code cannot support. **Assumption, not observation.** |
| a converted weight outside **40–1000 lb** | refused. The same band a *goal* is held to, for the same reason — a units error, not a judgement about anyone's body. |

Nothing on any of those paths puts the token, the response body, the Google user
id or the weight itself into a message: `run_cycle` prints a `SourceFailure`'s
message and systemd writes it to the journal, so the rule is that a message names
a **field** and a **type** and never a **value**.

### What was verified, by calling Google, on 2026-09-09

The build plan named "Google Health API v4". **It exists, under exactly that
name, and it is reachable.** It is *not* Google Fit (`fitness:v1`, closed to new
sign-ups) and *not* Health Connect (Android-device-local, no server REST path).
It is the successor to the **Fitbit Web API**, fed from Fitbit, Pixel Watch and
partner apps.

| Check | Call | Result |
|---|---|---|
| does the API exist under that name | `GET https://www.googleapis.com/discovery/v1/apis?preferred=false` | **200**, 531 APIs, including `health:v4` and `health:v4beta` with `discoveryRestUrl https://health.googleapis.com/$discovery/rest?version=v4` |
| is there a Weight type, and what shape | `GET https://health.googleapis.com/$discovery/rest?version=v4` | **200**, 292 545 bytes, `revision 20260907`. `DataPoint.weight` → `Weight {sampleTime: ObservationSampleTime (required), weightGrams: double (required), notes: string}` |
| does the read route resolve | `GET https://health.googleapis.com/v4/users/me/dataTypes/weight/dataPoints` (no auth) | **401 UNAUTHENTICATED**, `details[0].metadata = {service: health.googleapis.com, method: google.devicesandservices.health.v4.DataPointsService.ListDataPoints}` |
| …and with a junk bearer | same URL, `Authorization: Bearer not-a-real-token` | **401**, "Request had invalid authentication credentials" |

Routing happens **before** authentication, so a 401 that names the backend RPC
method is proof that the route resolves to a real service and that authentication
is the only gate left.

**The prose docs are wrong about the path.** `developers.google.com/health/
migration/api-specifications` renders the read as `/v4/users/me/dataPoints/
weight`. The discovery document — the machine-readable contract a client is
actually routed by — says `v4/users/{usersId}/dataTypes/{dataTypesId}/dataPoints`,
and its own `parent` parameter documentation gives `users/me/dataTypes/weight` as
a worked example. This is exactly the class of error the "verify first" gate
exists to catch.

### The scope is NOT what the plan assumed

The plan said Weight has "its own OAuth scope". **It does not.** The discovery
document lists 21 scopes and there is no weight-specific one. The only scope that
admits the Weight data type is

```
https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly
```

which also grants **blood glucose, body fat, oxygen saturation, core body
temperature and heart-rate metrics**. Consenting to it hands this box all of
them. That is a real widening of what the household gives up for a weight bar,
and it is the Owner's call, not this feeder's.

### The five steps, and where each one stands

1. **Enable `health.googleapis.com`** on the Google Cloud project that owns the
   household's one existing OAuth client — **oauth2-proxy's**, in
   `OAUTH2_PROXY_CLIENT_ID` / `OAUTH2_PROXY_CLIENT_SECRET`. (Reuse that client,
   do not mint a second: a second copy of the secret is a second thing to
   rotate, and the two drift silently.) **DONE by the Owner, 2026-09-09.**

   > **Corrected 2026-09-09, against the live hub.** An earlier version of this
   > line said the client was "the one `oauth2-proxy` and `TRACKER_DRIVE_CLIENT_ID`
   > share". **There is no `TRACKER_DRIVE_CLIENT_ID`.** The deployed
   > `/opt/homehub/stack/.env` was listed by key name and holds
   > `OAUTH2_PROXY_CLIENT_ID`, `OAUTH2_PROXY_CLIENT_SECRET`,
   > `TRACKER_DRIVE_USER`, `TRACKER_DRIVE_SHEET_ID` and an empty
   > `TRACKER_DRIVE_FOLDER_ID` — and no `TRACKER_DRIVE_CLIENT_*` and no
   > `GOOGLE_CLIENT_*` of any kind. The tracker's Drive sync reaches straight
   > for the `OAUTH2_PROXY_*` pair rather than keeping its own copy. So the
   > household has **exactly one** Google OAuth client, which is the good
   > outcome — one secret to rotate — and it is oauth2-proxy's.
2. **Add the scope above** to that client's consent screen, and add the Owner's
   account to the project's **Test users** list. Projects start capped at 100
   test users; going beyond that needs a third-party security review, which a
   household never will. **DONE by the Owner, 2026-09-09.**
3. **Consent in a browser** and mint a refresh token into `WEIGHT_TOKEN_FILE`.
   **BUILT, never yet run against Google:** `weight_oauth.py mint`, below.
4. **Make ONE real `dataPoints.list` call** and keep the body.
   **BUILT, never yet run against Google:** `weight_oauth.py capture`, below.
5. **Write `parse_weight_datapoint` against that captured body.**
   **DONE, 2026-09-09**, against the HTTP 200 the Owner captured — its *shape*
   is in `weight_feeder.py`'s module docstring, with a placeholder id and a
   made-up weight, because the real body carries the Owner's Google user id and
   their real weight. It was written from the body and not from the schema, and
   the schema turned out to be right about `weightGrams` being *grams* and this
   repo's prose turned out to be wrong about the key being `dataPoint`.

Steps 3 and 4 are two subcommands of one Owner-run tool, `weight_oauth.py`, and
**neither of them parses a weight** — a test still asserts that of that file,
because a capture tool that interpreted a body would make the capture pointless. It is a separate file from the feeder on purpose: the
feeder's central guarantee is that it **never writes a credential** — an
allow-list, a systemd mount option and three tests stand behind that sentence —
and one of these commands writes exactly the credential the feeder may not. A
credential-writing door does not belong inside the module whose guarantee is
that it has none.

---

## Steps 3 and 4: the exact commands, and what each one prints

### First, ONE line to add in the Google console

Add this to the OAuth client's **Authorized redirect URIs**:

```
http://localhost:8117/
```

**ALONGSIDE the two already there** —
`https://<TRACKER_SUBDOMAIN>.<DOMAIN>/oauth2/callback` and
`https://<TRACKER_SUBDOMAIN>.<DOMAIN>/api/drive/callback`. Adding must not
replace: removing the first breaks Google sign-in for the whole household, and
removing the second breaks the tracker's Drive sync. The trailing slash is part
of the value — Google matches a web client's redirect URI byte for byte, and a
missing slash is the `redirect_uri_mismatch` below.

Google permits `http://` **only** for `localhost`/`127.0.0.1`, which is why this
one is not https. If the console refuses the value, try `http://127.0.0.1:8117/`
and pass it to `mint` as `--redirect-uri`; if it refuses both, **stop and report
it** rather than creating a Desktop-type client — that would be a second
credential to rotate, and that is the Owner's call.

### Why THIS flow, when the hub has no browser

The consent screen has to open on a machine with a browser — the Owner's PC —
while the process waiting for the code runs on the hub over SSH. Three flows
were possible and the choice is deliberate:

| flow | why not / why yes |
|---|---|
| `urn:ietf:wg:oauth:2.0:oob` (the old copy-the-code page) | **Not available.** Google shut it down in October 2022; new use answers `invalid_request`. |
| a loopback **listener** on the hub | Needs `ssh -L 8117:127.0.0.1:8117` up **before** consent, because the browser resolves `localhost` on the *PC*. Forget the tunnel and the code is spent and lost. It also puts a live authorization code on a hub socket any other local account may connect to. |
| a registered loopback redirect with **nothing listening** | **Chosen.** The browser lands on an error page, the code sits in the address bar, and it travels from the clipboard to the SSH session's stdin without touching a socket. No tunnel, no port, no race. |

The one cost is that **the browser shows a failure page**, which looks like the
flow broke. It has not: that page *is* the success case, and the step below says
so where you will be looking. PKCE (S256) is sent as well, so a code seen in an
address bar, a clipboard or a scrollback is useless to anyone without the
verifier, which never leaves the minting process.

### Step 3 — mint the refresh token

```bash
ssh hub
sudo /usr/bin/python3 /opt/homehub/stack/weight/weight_oauth.py mint
```

**Why `sudo`:** `stack/.env` is mode 0600 root:root and holds
`OAUTH2_PROXY_CLIENT_ID`/`_SECRET`. The tool reads that file **key by key** —
it never `source`s it, because the same file carries
`TECHNITIUM_ADMIN_PASSWORD`, `CLOUDFLARE_API_TOKEN` and the finance
credentials — and hands the finished token to the `homehub-weight` account so
the feeder can read it.

**Which variables it looks for, in order.** `OAUTH2_PROXY_CLIENT_ID` +
`OAUTH2_PROXY_CLIENT_SECRET` first — this is the pair the hub actually has —
then `TRACKER_DRIVE_CLIENT_ID` + `TRACKER_DRIVE_CLIENT_SECRET` as a fallback
for a differently-provisioned box. **A pair counts only when both halves are
set**; half a pair is refused rather than mixed with the other pair's half,
because a mismatched id and secret fails at Google as `invalid_client` and
reads as Google's problem. If nothing is found, the refusal **names all four
variables and says which of them are set**, so the fix is one look at the
file.

It should print a long `https://accounts.google.com/o/oauth2/v2/auth?...` URL,
then wait at `Paste the address-bar URL here:`.

1. Open that URL in a browser **on your PC** and sign in as the household
   account.
2. Leave **every** permission ticked. Since 2026-10-25 `mint` asks for three
   scopes on one token (the Owner ruled that the hub may read the watch's
   sleep and steps, HomeHub plan decision 6.6):
   - `googlehealth.health_metrics_and_measurements.readonly`: weight, height,
     heart rate. It also includes blood glucose, body fat, oxygen saturation
     and core body temperature, because there is no weight-only scope.
     **Required:** without it nothing is written and the existing token is left
     as it was, because the weight and heart gauges need it.
   - `googlehealth.sleep.readonly` and
     `googlehealth.activity_and_fitness.readonly` (steps, calories burned):
     optional. Untick one and the token is still written, with a
     `NOT GRANTED:` line naming what is missing.
3. The browser lands on **"This site can't be reached" /
   `ERR_CONNECTION_REFUSED` at `localhost:8117`. THAT IS THE SUCCESS CASE.**
4. Copy the **whole address bar** of that failed page, paste it into the SSH
   session, and press Enter. **The whole URL, not just the code** — the tool
   refuses a bare code (2026-09-09, see below), because the `state=` it must
   check against this run is in the part you would have left behind.

On success it prints exactly three lines:

```
weight: refresh token written to /var/lib/homehub-weight/tokens/google-health-token.json (mode 0600, owner homehub-weight).
weight: the token itself was not printed, and the client secret was not copied into it.
weight: next, capture ONE response body - see stack/weight/README.md.
```

A `weight: NOT GRANTED: <scope>` line after them means that optional scope was
unticked on the consent screen. The token file's `scope` field records what
Google granted, not what was asked for.

**Nothing secret is ever printed** — not the token, not the client secret, not
the authorization code — on success, in an error, or in a traceback (there are
no tracebacks: every failure prints one refusal line and exits 2).

When it prints something else:

| what it says | what it means, what to do |
|---|---|
| `could not read /opt/homehub/stack/.env (PermissionError)` | it was not run under `sudo`. |
| `... already exists and --force was not given` | a token is already there. Pass `--force` only if you mean to replace a working one. |
| `the token exchange failed: HTTP 400, redirect_uri_mismatch` | the console value and `--redirect-uri` differ — usually the trailing slash. |
| `the token exchange failed: HTTP 400, invalid_grant` | the code expired (they last minutes) or was already used. Run `mint` again. |
| `Google returned an error instead of a code: access_denied` | consent was declined, **or the account is not on the project's Test users list**. |
| `the token exchange failed: HTTP 401, invalid_client` | the id/secret pair in `.env` is not the client the redirect URI is registered on. |
| `Google's reply carried no refresh token` | Google treated this as an already-granted consent. Remove the app under `https://myaccount.google.com/permissions` and run `mint` again. |
| `the state in that URL is not the one this run generated` | a stale browser tab from an earlier attempt. Start `mint` again. |
| `that paste is not a URL ... A bare code is no longer accepted` | paste the whole address bar. There is no state in a bare code, so there is nothing to check. |
| `that URL carries no state= parameter` | not the page this run opened. Start `mint` again. |
| `that URL carries the code parameter 2 times` | the paste carries two codes; which one Google issued is not guessable, so none is exchanged. Start `mint` again. |
| `NOTE - --token-file overrides WEIGHT_TOKEN_FILE` | not an error: you passed `--token-file` naming something other than the configured token. It is allowed and it is printed. The feeder reads `WEIGHT_TOKEN_FILE`, so a token written elsewhere is a copy the service will not use. |
| `the health-metrics permission was not granted` | it was unticked on the consent screen. Nothing was written and the old token is untouched. Run `mint --force` again and leave every permission ticked. |
| `Google's reply did not say which permissions were granted` | the token reply had no `scope` field, so it cannot be shown to carry the metrics scope. Nothing was written. Run `mint` again. |
| `REFUSED: ... outside the service's own state directory` | `WEIGHT_TOKEN_FILE` points somewhere that is not under `/var/lib/homehub-weight`. The guard refuses; fix the knob. |

### The 7-day cliff: a refresh token minted for an app in Testing dies after a week (found 2026-10-11)

The weight bar was dead from 2026-09-19 until it was noticed on 2026-10-11. The
cause is not a bug in the feeder: **while the Google OAuth app's consent screen
is in "Testing", Google expires every refresh token it issues after 7 days.**
Minting a new one buys another week and nothing more.

* **What Google answers.** The refresh grant is refused with **HTTP 400** and the
  OAuth error `invalid_grant` (an older guess in this repo said "401"; a 401 is
  classified the same way, but 400 `invalid_grant` is what Google sent).
* **The permanent fix is the Owner's, outside this repo:** open the Google Cloud
  console for the project that owns the household's OAuth client, go to the
  consent screen, and publish the app to **"In production"**. Then run
  `mint --force` once more. A published app's refresh tokens do not carry the
  7-day limit. Until that is done, **re-run `mint --force` at least weekly.**
* **What the feeder does about it.** It does not retry a dead token, and it no
  longer keeps showing the last weight in colour. See "A dead login greys the
  gauge" below.

### What the paste is checked against (changed 2026-09-09)

A cross-review found that `mint` **claimed** a PKCE + `state` check it did not
always make: a bare pasted code was returned before the parser ran, and a URL
carrying `code=` with no `state=` was accepted. Both are now refused.

* **`state` is mandatory.** PKCE binds the code to *this process's* verifier;
  `state` is the half that binds the *response* to the request this run made.
  There is no weaker fallback — there is "checked" and "not checked".
* **A bare code is refused.** It carries no `state`, and it is the paste a
  person is most likely to produce by selecting part of a string.
* **A duplicated `code=` or `state=` is refused, not ranked.** `?code=A&code=B`
  is a shape nobody can see the danger in, and first-wins means the tool can
  exchange a code the Owner is not looking at.
* **The check is before the exchange.** A state check that runs after the
  exchange is not a check: the code is single-use, so by the time it fails the
  thing it guarded has happened. A test asserts the fake token endpoint records
  *no request at all* on a state mismatch.

### `--token-file` is an override, and it says so (changed 2026-09-09)

The one-path allow-list is `WEIGHT_TOKEN_FILE`. `mint` used to hand the
*effective* path to the guard as both the path and the allow-list, so passing
`--token-file` compared it to itself and the allow-list was vacuous exactly when
it had something to decide. The flag stays — it and `--state-root` are
documented operator flags on a tool run under `sudo`, and a root operator can
write anywhere regardless — but it now **prints** that it is overriding, names
the configured path, and says which guards still bind the write: containment in
the service's own `StateDirectory=`, the refusal to be the feeder's state file,
and the no-symlink open below.

### Step 4 — capture ONE response body

```bash
sudo /usr/bin/python3 /opt/homehub/stack/weight/weight_oauth.py capture --out /home/hub/weight-datapoints.json
```

`--out` must **not already exist** — it is created `O_EXCL`, mode 0600, and
handed back to the account that typed `sudo`. On success:

```
weight: HTTP 200 from https://health.googleapis.com/v4/users/me/dataTypes/weight/dataPoints
weight: 1234 bytes saved to /home/hub/weight-datapoints.json (mode 0600; the body is NOT printed - it is health data).
weight: sha256 <64 hex characters>
weight: hand that file back. The parser is written against it, not before it.
```

**The body is never printed**, on purpose: it is a real body weight with a
timestamp. The byte count and the sha256 are there so the file handed back can
be shown to be the file that was captured.

Exactly **one** call is made to the health API. (The token refresh that precedes
it is a separate call to Google's *token* endpoint, not to the health API.)

| what it says | what it means, what to do |
|---|---|
| `the list call failed: HTTP 403, PERMISSION_DENIED` | either `health.googleapis.com` is not enabled on the project that owns **this** client, or the scope is not on its consent screen. A scope added *after* consent is not in an already-minted token: fix the console, then `mint --force` again. |
| `the list call failed: HTTP 401` | the token is not valid for this API. `mint --force`. |
| `the list call failed: HTTP 404` | the route is wrong. It is `/v4/users/me/dataTypes/weight/dataPoints` — the prose docs' `/v4/users/me/dataPoints/weight` is the error this whole gate exists to catch. |
| `HTTP 200` but only a handful of bytes (`{}` or an empty `dataPoints` list) | the call worked and the account simply has no weight data in Google Health. The feeder handles this as `NoWeightYet` and the panel reads "unavailable"; weigh in on a scale that feeds Fitbit/Pixel. (The key is `dataPoints`, **plural** — an earlier version of this table said `dataPoint`, and the captured body corrected it.) |
| `the list call was refused: refused an HTTP 302 redirect` | something answered for `health.googleapis.com` that is not Google. Do **not** retry with redirects allowed: urllib carries `Authorization` across a cross-host redirect, and that header is this whole scope. |
| `could not read the token file ... Run mint first.` | step 3 has not been done on this box, or `WEIGHT_TOKEN_FILE` disagrees with where it was written. |

### When the FEEDER's journal says the login died

These lines come from the running service (`journalctl -u homehub-weight`), not
from `mint` or `capture`:

| what it says | what it means, what to do |
|---|---|
| `the token refresh failed: HTTP 400 invalid_grant` | **The refresh token is no longer valid** (expired or revoked). Run `weight_oauth.py mint --force`. If this recurs about every 7 days, the OAuth app is still in "Testing": publish it to "In production" (see "The 7-day cliff" above). |
| `the token refresh failed: HTTP 401` | Treated the same way: the refresh token is no longer valid. `mint --force`. |
| `sign-in failure 1 of 2 - not yet confirmed, the last reading is kept` | The first failed cycle. Nothing is greyed yet, because a read made while a credential is being rewritten can look like a dead login. Wait one more cycle (15 minutes). |
| `sign-in failure 2 of 2 - confirmed, the gauge is grey until the login is renewed` | Two cycles in a row. The weight bar is now posted as unavailable and the old reading is forgotten. `mint --force`; the next cycle that reads a weight restores the bar. |
| `the token refresh failed: HTTP 403` | Not a dead login: the scope is no longer on the consent screen. Fix the console, then `mint --force`. This is **not** counted as a sign-in failure. |
| `HTTP 400 invalid_client`, or any other 400 | The OAuth **client** id/secret is wrong. Re-signing in does not cure it, so it is **not** counted as a sign-in failure and does not grey the bar. |

### Step 5, now done

The captured file was handed back on 2026-09-09 and `parse_weight_datapoint` was
written against it — see **Status** at the top of this file for what the body
settled and what it left as an assumption. The captured body itself was **not**
committed: what is in the repo is its shape, with a placeholder user id and a
weight that is not the Owner's.

`weight_oauth.py` still may not grow a parser; a test asserts that by name, and
also fails if that file so much as mentions `weightGrams` or `sampleTime`. It
captures a body; it does not interpret one.

### What has still NEVER run against Google

Every test in this repo runs against a **loopback HTTP server it starts**. What
HAS happened against Google, once, on 2026-09-09: a consent screen, an
authorization code, a token exchange, a refresh, and **one** `dataPoints.list`
call that returned 200 with one point. What remains **unexercised**: the real
401/403 bodies, a multi-point history, a `nextPageToken`, and the refresh grant
as the *feeder* performs it (as opposed to as `capture` performs it). Every one
of those fails towards the same place — a named `SourceFailure`, the unavailable
gauge, and the last real reading at its original stamp — so none of them can
invent a number. What *is* exercised against real behaviour: the egress
guards (a real 302 and a real proxy variable, on real sockets), the write guard
(a real symlink on a real filesystem), the refusal to overwrite, and the
no-secret-printed property (sentinel values carried through the whole flow).
## The goal lives in the user's definitions (SN-040), and here is exactly how

`WEIGHT_DEFINITIONS_DIR` names the **directory**, never the number. In
multi-user mode that is `<tracker data root>/<the Google sub>/definitions` - the
same directory NagLight's `internal/defs.Load` reads and the Drive sync keeps in
step.

**The goal is the `target` of ONE ITEM**, with its `unit` beside it:

```yaml
---
category: Health
color_weight: 1.5
items:
  - id: weigh-in
    title: Step on the scale
    type: automated
    check: weight
    recur: weekly
    horizon: long
    target: 170
    unit: lb
---
```

(`type: automated` with `check: weight` is the current declaration - see "The
automated check-off" below. Before the Owner changed it this row was
`type: habit`. The goal read uses only `id`, `target` and `unit`, so it works
with either, but the check-off does not: `check_id_from_definitions` reads
`type` and `check`, so with `type: habit` the goal still works and the check-off
**silently stops**.)

**Which item is configuration, not code.** `WEIGHT_ITEM_CATEGORY` (default
`Health`) and `WEIGHT_ITEM_ID` (default `weigh-in`) name the item's **location**.
Neither can hold a number, so the household's intent still lives only in the
person's own definitions; renaming or moving the item is an `.env` edit rather
than a code change. Both halves match case-insensitively and trimmed, because
both are typed by hand into a spreadsheet cell.

**No NagLight change is needed.** `target` and `unit` are already item columns
that round-trip through both sync modes today.

### The frontmatter reader is depth-aware (changed 2026-09-09)

A cross-review found four ways to make the reader source a **wrong goal**, all
one defect: it ignored indentation *depth*, so anything shaped like `id:` /
`target:` / `unit:` was read as a direct item field wherever it sat.

```yaml
items:                          items:
  - id: weigh-in                  - id: take-vitamins
    metadata:                       alternatives:
      target: 170                     - id: weigh-in
      unit: lb                          target: 170
                                        unit: lb
```

Neither declares a 170 lb goal to any YAML parser alive — the first target
belongs to `metadata`, the second to a nested list under a *different* item —
and both used to yield 170 lb on the wall. So did a second `items:` block, and
so did a tab-indented block that `yaml.v3` refuses to parse at all.

The rule now is one rule, not four patches: **a field belongs to an item only at
that item's own field column.** The sequence's indent is fixed by its first
`- ` entry, the field column by the first field on that entry; anything deeper
is a nested container's content and is not the item's. **Ambiguity is refused**
— a second `items:` key, an inline `items: [...]`, or a tab in the indentation
all raise rather than resolve, the same way two files declaring the goal already
did.

It is still a hand reader and not PyYAML, on purpose: the service is
**stdlib-only** (a plain unit under `ProtectSystem=strict`, no venv), so a real
parser means a new apt package name and the offline apt export re-run that goes
with it — and a full parser is the wrong *shape* anyway, because anchors,
aliases and merge keys let a goal arrive from a line the person cannot see
beside the number. Where PyYAML happens to be installed, the test suite uses it
as an **oracle** on every one of these fixtures, so "narrow" cannot quietly
become "different".

**Definitions symlinks.** The definitions directory is the tracker's own docker
volume and is inside the trust boundary, so `WEIGHT_DEFINITIONS_DIR` may itself
be a symlink and still be read. An individual `*.md` that resolves *outside*
that directory is refused rather than read: "the goal came from a file that is
not in the household's definitions" is a sentence this feeder should not be able
to say, and one `realpath` is what it costs.

### The service sees ONE definitions file, not the directory (changed 2026-09-09)

`WEIGHT_DEFINITIONS_DIR` in `.env` names the **host** path. The service does not
see that path at all. `setup-weight.sh` binds the **single category file the
goal lives in**, read-only, to
`/var/lib/homehub-weight/definitions/<that file's name>`, and points the
service's `WEIGHT_DEFINITIONS_DIR` at that directory instead.

**Scope is the reason, and it comes first.** The definitions directory is one
household member's subtree of a volume holding **every** member's tracker data.
A gauge about one person's body must not hand a service account read access to
all of it, so what is exposed is the one file that carries the goal and nothing
else. If the modes were wide open this would still be the shape.

**It is also the only shape that works**, and that was measured on the hub with
`systemd-run` as the real service account rather than reasoned about:

| what was bound | result |
|---|---|
| the definitions directory, at the same path | **NOT-READABLE** |
| the definitions directory, at a target the account owns | **NOT-READABLE** |
| the one category **file** (0644), into the account's `StateDirectory` | **READABLE**, and `touch` denied |

The directory is `drwx------ hub hub`, and its ancestors are root-only
(`/var/lib/docker` is `drwx--x---`, nothing for "other"), so no mount target
rescues a directory bind: the account cannot enter the directory, and cannot
traverse to its own path either. An ACL is not the escape hatch — `setfacl` is
not installed (a new apt package name, and the §5 apt export re-run with it),
and it would be **destroyed on the next sync** regardless: NagLight's
`internal/store/definitions.go` applies definitions by `os.MkdirTemp` +
populate + **rename into place**, so the `definitions` inode is replaced
wholesale.

**Which file is OBSERVED, never derived from the category.** `setup-weight.sh`
runs as root, can read the directory, and finds the `.md` whose **top-level**
`category:` matches `WEIGHT_ITEM_CATEGORY` — trimmed and case-folded, the same
rule `find_goal_item` applies, with the same `clean_scalar` handling of quotes
and a trailing `# comment`. It does **not** lowercase `Health` into `health.md`:
the filename is NagLight's slug rule, it lives in another repo, and it can
change without telling us. The test tree is booby-trapped both ways round — the
file carrying category `Health` is called `tracker-2b.md`, and there *is* a
`health.md` declaring something else — so a script that guessed the name binds
another member's tracker and reports success.

Only the frontmatter counts, and only column zero: a `category:` indented under
`items:` is a **field of an item**, and one in the prose body is a person
thinking out loud. Both are the lines `internal/defs` draws, and both are
asserted.

**Two files declaring the category is REFUSED, not resolved.** Picking one would
silently follow directory order, which is the same refusal the feeder already
makes when two files hold the item. So is one file declaring `category:` twice.

**A missing source must not wedge the unit**, so the bind carries systemd's `-`
prefix:

```
BindReadOnlyPaths=-/var/lib/docker/volumes/.../definitions/tracker-2b.md:/var/lib/homehub-weight/definitions/tracker-2b.md
```

Measured on systemd 255: **without** the `-`, a source that has been renamed
away fails the unit at `226/NAMESPACE` *before the feeder runs*, and the timer
repeats that every fifteen minutes with nothing in the journal about why.
**With** it, the mount is skipped, the feeder runs, and the person gets the
feeder's own named refusal naming the item and the category. Note honestly what
that path still is: `GoalMissing` exits **2**, so the unit is still recorded as
failed — but it is a *diagnosed* failure from the feeder's own mouth, on its
existing tested "no goal ⇒ nothing posted" path, not an undiagnosed namespace
error. If no file declares the category at provisioning time, no bind line is
written at all, `setup-weight.sh` says so loudly and exits **4** ("not yet"): a
tracker that has not synced yet is a normal state at firstboot and must not stop
it. The same exit **4** covers a definitions directory that does not exist yet
(a fresh install, before the tracker has ever run); both are retried, see below.

**The retry (LLR-1139).** `setup-weight.sh` exits **0 only when complete**: units
installed, timer enabled, and the drop-in binding the one category file. Exit
**4** = installed but the data is not there yet; exit **2** = a broken
configuration, which waiting cannot fix. `homehub-weight-setup.timer` (15 min,
armed by `setup-weight.sh` itself whenever a run ends 4) runs
`setup-weight.sh --retry`. Every full run (firstboot's, the retry's, a hand run)
holds one flock(1) lock (`/run/homehub-weight-setup.lock`; a run that cannot get it in 120 s exits 75 and changes nothing) and settles the timer from its own result: 0 or a refusal
disarms it, 4 arms it, so they cannot race. The retry logs one line per attempt
(`journalctl -u homehub-weight-setup`); a refusal prints the reason and leaves
the unit failed. After 12 consecutive waits a warning naming
`WEIGHT_DEFINITIONS_DIR` is logged, at most once a day, never a cutoff. Tests:
`tests/test_fresh_install_feature_starts.py`.

**`EnvironmentFile=`, not `Environment=` — and that ordering was measured, not
assumed.** The obvious construction does not work. On systemd 255,
`EnvironmentFile=` assignments are applied **after every `Environment=`
assignment, regardless of order**: an `Environment=WEIGHT_DEFINITIONS_DIR=…` in
the drop-in *loses* to the unit's `EnvironmentFile=` (then the whole stack .env; since WI-188 `/etc/homehub-env/homehub-weight.env`, rendered from it),
even though drop-ins are parsed later, and even with both lines in one file and
the `Environment=` second. All four orders were run. Two `EnvironmentFile=`
lines, though, **are** applied in parse order with the last one winning, and
drop-ins are parsed after the unit. So the override is a file —
`homehub-weight.service.d/20-definitions.env`, holding one line — and
`10-account.conf` points `EnvironmentFile=` at it. (systemd reads only `*.conf`
as drop-ins, so the `.env` sitting beside it is inert.)

**A stale inode is not a concern here, and the oneshot shape is why.** The
tracker replaces the whole `definitions` directory on every sync, so a
long-lived process would be holding a retired inode. This unit's namespace is
torn down and rebuilt on **every timer tick**, so each run resolves the bind
against whatever is there now.

**The mount target is root-owned.** `/var/lib/homehub-weight/definitions` is
`root:root 0755` inside the account's own `StateDirectory` — the account must
**read** what is mounted there and must never be able to drop a file of its own
beside it and have the feeder read that as the household's goal. systemd creates
a missing bind destination and leaves it behind as an empty file, so
`setup-weight.sh` sweeps stale `*.md` stubs out of that directory before it
writes the drop-in.

### It used to be a top-level `weight_goal_lb` key. That was changed on 2026-09-09.

The first version put the goal in a top-level frontmatter key and *deliberately
refused* an item-level goal. Two facts killed that design, and they are recorded
here so nobody restores it:

* **Sheet mode erases top-level keys, and this household runs sheet mode**
  (`TRACKER_DRIVE_SHEET_ID` set, `TRACKER_DRIVE_FOLDER_ID` deliberately blanked
  2026-09-08). Definitions reach the hub two ways: folder mode
  (`drive.applyFolder`) stages the `.md` bytes verbatim, but **sheet mode
  regenerates** each `.md` from CSV through `internal/defsheet`, whose `columns`
  list is the *item* field set - an unrecognised column is collected into
  `unknown` and **dropped**. So `weight_goal_lb` would be deleted by the first
  sync after anyone edited the sheet, silently, leaving the panel dark.
* **There is no vendor fallback.** Google Health v4 has no goal or target
  concept anywhere: `DataPoint` has 43 members and none is a goal, `Profile` and
  `Settings` carry none, and the only two occurrences of "goal" in the 292 KB
  discovery document (revision 20260908) are a UI settings enum.

`target` and `unit` already round-trip, so the goal now lives where the sync
will actually carry it.

**A file still carrying the old key is REFUSED, not ignored** - the message
names the key, says it is no longer read, and says where the number goes. And if
**both** the legacy key and an item `target` are present, the feeder **refuses
rather than ranking them**: silent precedence would leave a person looking at a
bar drawn around one number while a different number sat in their file looking
equally authoritative, and in sheet mode the top-level one is about to be deleted
underneath them, so "the newest edit wins" is not even stable. It is the same
rule this module already applies to two files declaring a goal.

**There is deliberately no `WEIGHT_GOAL` knob.** A goal on the hub would need an
SSH session and a redeploy to change, would not travel with the rest of the
person's tracker, and would be a second home for the household's intent - which
is how this repo's `/opt/homehub` drift started. A test asserts the negative
twice: a cycle with every plausible goal knob set (including the two *location*
knobs set to `170`) and an empty definitions tree refuses, and no goal-shaped
name may be **declared** in `.env.example` or `FieldSchema.psd1` at all.

### The unit is CHECKED, never assumed

If `unit` is missing, or is anything but `lb`, the feeder **refuses**. It does
**not** convert. This is the sharpest edge in the block: `target: 77` with
`unit: kg` is 170 lb, and **77 sits inside the 40..1000 lb sanity band**, so the
band cannot catch it - the panel would show "77 lb" against a real 191 lb
reading and paint it full red. A wrong unit here is the same failure class as a
vendor parser written from a schema: confident, plausible, and wrong about
someone's body, with nothing on the wall able to tell anyone.

**A `target` that is blank, absent, non-numeric, non-finite or outside
40..1000 lb is no goal**, and nothing is posted.

**No goal => nothing is posted at all**, and that is a *different* refusal from
"no source":

| | what the panel shows | why |
|---|---|---|
| no **source** | an unavailable gauge | the panel must say "we do not know what you weigh" rather than leave a hole where a bar belongs |
| no **goal** | nothing | the target line **is** the goal; NagLight refuses a gauge without a target, and the only way to satisfy it would be to invent one - drawing a 50 lb bar around a number nobody chose and colouring a real body weight green or red against it |

### Owed to HomeHub

`WEIGHT_ITEM_CATEGORY` / `WEIGHT_ITEM_ID` are **not** yet in
`scripts/deploy/FieldSchema.psd1`, which lives in the HomeHub repo. That is safe
rather than broken - an undeclared knob is simply absent from the emitted `.env`,
a blank knob takes the default, and the default is the shape the Owner's sheet
already syncs - but until it is added, *moving* the item needs an `.env` edit on
the hub rather than a deploy-config change.

---

## The wire shape, and how it differs from the usage feeder's

Three differences, each a 400 or a silent lie if wrong:

* **`unit: lb`, and no `min`/`max`.** `lb` is the **one** unit NagLight infers a
  range for (`internal/gauge.unitRangeSpan`: a 50 lb bar, goal ±25). Omitting
  both ends asks the tracker for the agreed bar. Computing `goal±25` here would
  put a second range authority on the producer side, so a later change to the
  household's agreed width would apply to the manual feeder and not to this one.
  The usage feeder must send `min`/`max` for the opposite reason: `%` is not in
  that table.
* **No `window`, therefore no `direction`.** A goal is a standing line you are
  measured against on any day, not a pace across a period — and NagLight
  **refuses** a direction without a window. B5's manual feeder posts neither for
  the same reason.
* **`observed_at` is an RFC3339 string**, not the integer stamp the usage feeder
  sends. Getting this wrong does not fail loudly; it renders as a permanently
  stale gauge.

`value` and `target` are **always present**. This is the case the 2026-09
contract change was made for: an omitted value used to be stored as a fabricated
`0`, and *0 lb against a 180 lb goal* is the most alarming-looking lie the panel
could tell.

The feeder sends **numbers only** — never a colour, a band or a severity.
NagLight owns those, and a test greps a built body for `css`/`severity`/`colour`.

## The automated check-off: the second post

The Owner changed the tracker item from `type: habit` to **`type: automated`**
with **`check: weight`**, which is what makes this possible at all. Each cycle
the feeder now posts **two** bodies to the same `/api/feed`, in this order:

```
1.  {"kind": "gauge", "id": "weight", "unit": "lb", "value": …, "target": …, "observed_at": …}
2.  {"check": "weight", "ok": true}
```

The second is on NagLight's **legacy lane**, which is a different lane from the
gauge — `kind` selects the gauge, and `case "":` (no `kind` at all) routes a
body to the boolean/colour/rgb struct. The handler counts "signals" among
`ok != nil`, `color != ""`, `rgb != ""` and refuses anything but **exactly
one**, so `ok` travels alone. It locates the item by
`it.Type == model.TypeAutomated && it.Check == body.Check`, first match.

### When the tick is sent, and when it is deliberately not

`should_check_off` has four gates, and **all four** must pass:

1. **A genuinely fresh read this cycle.** Not "the cycle worked" — a source
   that fails makes the feeder re-post the last real weight *at its original
   stamp*, and that path must never tick. A tick is a claim that a person stood
   on a scale, and a source that is down is precisely the circumstance in which
   this feeder knows nothing about whether they did.
2. **A sample time strictly newer than the one already ticked.** The scale
   syncs one weigh-in a week; the timer fires every 15 minutes. Without this,
   the item would be re-ticked 96 times a day.
3. **A day we can name** — the reading carries both a `civilTime.date` (or a
   `utcOffset` to derive one) *and* an offset. "We cannot say what day this was"
   is an answer, and the answer is silence.
4. **That day is today, in the reading's own local frame.** `now + utcOffset`,
   not UTC, and not the hub's `$TZ` — the offset comes from the reading, so this
   needs no timezone database and no guess about where the household lives.

Two more things it never does: it never posts `ok: false` (nothing here can
know somebody did *not* weigh in, and the tracker treats `ok: false` as a failed
attempt - `RecordFailure` clears any colour override and leaves `LastSuccess`
where it was - so it would add nothing true), and it never posts a
`note`. The gauge already carries the number; a note would be the obvious way a
body weight leaks into the tracker's **log lines**, which the traceability
mirror pushes to a private repo hourly — and it would be dead weight anyway,
because `handleAPIFeed` decodes `Note` and then never reads it.

### What a tick does in the tracker, and when the item comes due again

*(Rewritten 2026-11-09. The earlier text described pre-G3 internals -
`engine.Uncheck`, `logfile.Report`, `todayString` - that no longer exist. Source
for everything below: NagLight `internal/web/handlers.go`, `handleAPIFeed`
(about lines 1713-1741) and `internal/feeder/feeder.go`, read on branch `dev`,
2026-11-09.)*

* **A feeder post never writes the event record.** It writes the tracker's
  feeder state (`state/feeder.json`), because an append-only record cannot say
  "`ok: false` supersedes an earlier `ok: true`".
* **`{"check":"weight","ok":true}` is `RecordSuccess`:** `LastSuccess` becomes
  the tracker's *current time* (not the sample's time - the lane cannot
  back-date, so this feeder sends no `at`; one would be silently dropped) and any
  colour override is cleared.
* **`ok: false` is `RecordFailure`:** the override is cleared and `LastSuccess`
  is left unchanged, so the item keeps aging from its last real success. This
  feeder never sends it.
* **A `color` or `rgb` report also counts as a success** (`RecordReport`): it
  stamps `LastSuccess` and sets a day-scoped override. This feeder sends neither.

**The tracker's date is the household's.** `stack/docker-compose.yml`'s
`tracker:` service sets `TZ: ${TIMEZONE}` (`TIMEZONE=America/Chicago` in the
hub's `.env`), so "now" for a tick is household-local. This was changed on
2026-09-10; until then the container ran on UTC and evening ticks landed on the
next day. A test asserts the `tracker:` block carries a `TZ` spelled
`${TIMEZONE}` rather than a hard-coded zone, so the tracker cannot drift onto a
different clock from the services that share that value. Whoever changes it is
sent back to this section.

**When the weigh-in comes due again (NagLight Phase 2, 2026-11-09 - built on
NagLight branch `tracker-entry-semantics`/N1, NOT deployed when this was
written, and NOT verified against `handlers.go`, which does not contain it):**

* An automated item ages from its **last success**: calendar grace for the day
  of the success, then no reset at 02:00.
* A weekly weigh-in with no fixed date is **rolling**: it is absent from the
  list until seven days after the last success (same local time), Sunday weeks
  until it has first succeeded, and a missed week stays overdue until the scale
  reports again.
* The old 00:00-02:00 hazard (a tick landing just before the 02:00 reset and
  being counted against the wrong day) is gone, because nothing resets at 02:00.
* **A silent scale keeps getting redder until it reports again.** There is no
  02:00 reset to clear it.

### The two posts fail independently, and the gauge goes first

Each post has its own `try`/`except` and its own failure line. A 400 on the tick
cannot stop the wall being told what the person weighs; a 500 on the gauge
cannot swallow the tick. **Gauge first**, because the gauge is what SN-040
promises and the tick is the extra — putting the extra first would put its
latency and its failure modes in front of the thing that must always happen.
`check_id_from_definitions` is not even consulted until the gauge has been
posted, and not at all on a cycle that could not read the source.

The sample time is recorded as ticked **only after a 200**. A tick that failed
to post is retried next cycle rather than remembered as done.

### There is no `WEIGHT_CHECK_ENABLED`, on purpose

`type:` and `check:` **are** the declaration. They belong to the person, they
round-trip through Drive sheet mode as item columns, and they are what NagLight
itself reads to decide an item is feeder-driven. A hub knob beside them would be
a second place the same intent lives, and the two would disagree the first time
the Owner changed their mind from a phone: a knob saying *yes* over a
`type: habit` item earns a 400 per weigh-in, and a knob saying *no* over
`type: automated` leaves an item nothing can ever tick and no hint why.

So **nothing** is added to `stack/.env.example`, and **nothing** is owed to
HomeHub's `FieldSchema.psd1`. Reverting the item to `type: habit` from a phone
turns the tick off by itself on the next sync. Note that a revert changes the
*type* column and leaves `check: weight` sitting beside it — sheet mode
round-trips both — which is why `type:` is read as well as `check:`, and why the
test for it uses that exact shape. (A first mutation round missed this: the
plain `HEALTH_MD` fixture has no `check:` at all, so it was being refused for
the wrong reason and a mutant that deleted the `type:` gate survived.)

### The mark lives in the existing state file

`{"checked": {"weight": <epoch sample time>}}` sits alongside the gauge's own
entry in `weight-state.json`, written by the same `save_state` through the same
`open_for_write` guard — one allow-listed path plus its `.tmp`, `realpath`
-resolved, contained in the `StateDirectory`, opened `O_NOFOLLOW`. **A second
state file would be a second blessed path**, and the allow-list is the guard.

`load_state` validates the marks the way it validates readings — the state file
is *input*, not memory. A mark in the future is dropped (it would suppress every
real tick until the clock caught up). A dropped mark is safe only because gate 4
is independent of it: with no mark at all, the worst that can happen is a
re-tick of a reading from *today*, onto *today*, on an item already done.

## "Stale, never green" is one invariant, not a scatter of checks

`build_post` says: **the body carries a stamp from this cycle if and only if this
cycle actually read the source.** Everything else falls out of NagLight's own
rule that `observed_at` is when the value was TRUE:

* source read → the real weight at the time it was **measured**;
* source failed, history exists → that weight, at its **original** stamp. It goes
  stale on the `static` 7-day horizon rather than sitting green on last month's
  number. A failed cycle does **not** write state, so the stamp cannot decay;
* source failed, no history → value `0` with **no `observed_at` at all**, stale on
  arrival. The gauge exists so the panel can say "unavailable"; the `0` is
  unreachable as a *displayed* reading by construction.

* **the Google login is confirmed dead** (see below) → the same never-measured
  body as "no history": value `0`, no `observed_at`. This is the one case where
  a stored reading is *deliberately not re-posted*.

Note that **a real but old reading is still stale**, and must be. Someone who
last weighed themselves a fortnight ago has an honest reading that the panel must
render stale. Re-stamping it to `now` to "fix" an unavailable gauge is the single
easiest mistake to make here, and there is a test for it.

**The cadence follows from the horizon.** No window means the `static` horizon:
**seven days**. Left to that alone, a feeder that died on Monday would keep the
panel green on Monday's number until the following Monday. The timer is
therefore 15 minutes — 1/672nd of the horizon — and a test reads the shipped
timer file and fails if it is ever loosened past a quarter of it.

## A dead login greys the gauge (G2, 2026-10-11)

Re-posting the last reading at its original stamp is right for a network blip
and wrong for a dead login: a refresh token that has expired will not answer
again until a person renews it, yet the old number stays **in colour** until the
7-day static horizon passes. The weight bar sat coloured for a week that way.

* **Classified, not guessed.** `AuthFailure` (a `SourceFailure` subclass) is
  raised by the *token refresh only*, for HTTP 401 or for HTTP 400 whose OAuth
  `error` is exactly `invalid_grant`. A network error, a 5xx, a 403, any other
  400 and a 401 from the *list* call are ordinary failures and behave as before.
* **Confirmed over two cycles.** The count of consecutive sign-in failures is
  kept in the state file under the reserved key `auth-failed-cycles`
  (`{"google-health": N}`), because the service is a one-shot timer and has no
  memory between runs. It has its own validator in `load_state` and is carried
  by `save_state`. **Any cycle that is not a sign-in failure resets it** - a
  success, but also a network failure, which says nothing about the credential.
  Two cycles is a refinement of "grey at once": a read made while a credential
  is being rewritten can look dead, and it costs at most one more 15-minute
  interval (so up to about 30 minutes after the login actually dies).
* **On the confirming cycle** the stored reading is **cleared** from the state
  file and `build_post(..., auth_failed=True)` posts the never-measured body
  (value `0`, no `observed_at`). Clearing is what makes it stick: a later
  network failure finds nothing to re-post and stays grey. The weight gauge is
  not optional, so clearing (rather than marking) is correct here. A real reading
  rewrites the entry when the login is renewed.
* **Side effect.** The stale-on-arrival post overwrites the tracker's stored
  weight with `0` and no stamp. A read-only search found nothing else that reads
  the stored weight gauge except the panel and the trend baseline.
* **The logging rule, amended narrowly.** Nothing the remote wrote reaches a
  message - with one exception. For the token refresh only, the `error` member of
  the JSON body is compared to an allow-list (`invalid_grant`), and only the
  matched **constant** is logged. `error_description`, anything quoted back, and
  any non-allow-listed `error` value are never read into a message.

**Known limit: the waist-to-height sister gauge (`weight-waist`) is not greyed.**
It has no unavailable body (see "When nothing is posted at all"), so when the
weight login is confirmed dead it keeps its cached halves at their original
stamps and stays coloured until NagLight's 7-day static horizon passes. This is
a documented limit, not an oversight; a future change could stop the ratio's post
once the weight login is confirmed dead.

## "Never writes a credential" is an allow-list, not a deny-list

`open_for_write` is the only writing door in the module and admits exactly one
path plus its `.tmp` sibling. A list of known credential filenames cannot survive
the next tool putting its token somewhere new. Backed by three lines:

1. the allow-list itself;
2. the unit mounts the home `ProtectHome=read-only` — deliberately not `yes`, the
   feeder must still **read** the token — and binds ONE definitions file
   `BindReadOnlyPaths=` read-only, never the directory (see "The service sees
   ONE definitions file");
3. a test runs a whole cycle inside a throwaway HOME holding a real-shaped
   refresh-token file and fails if **any byte under it changed**, if more than
   one file was written, or if the written file contains the token.

**The allow-list resolves symlinks, and it is bounded twice.** `os.path.abspath`
is string arithmetic — it does not resolve symlinks — so pre-creating
`<state>.tmp` as a link pointing at a token passed the allow-list unchanged (the
*string* matched) and the write truncated the token. The guard now uses
`os.path.realpath`, **and** requires the resolved path to sit inside the
service's own `StateDirectory=` — a bound the `.env` cannot move, because a knob
naming a token still names something outside `/var/lib/homehub-weight`. The open
itself does not trust the check that preceded it: the file is unlinked first
(which destroys a planted *link*, never the file it points at), then created
`O_CREAT|O_EXCL|O_NOFOLLOW`, so anything that appears in the gap is refused by
the kernel rather than by our confidence.

**Every component, not just the last one (changed 2026-09-09).** `O_NOFOLLOW`
protects the *final* component only, so replacing an intermediate directory
after the verdict resolved — swapping `.../tokens` for a link — sent the write
outside the state directory with every guard above it already passed. The open
now walks from the state root **one component at a time**: each intermediate
directory is opened relative to the previous one with `O_DIRECTORY|O_NOFOLLOW`
(`dir_fd=`, stdlib, Linux), so a component that has become a link is refused by
the kernel *at the hop*, and the final create happens against a directory handle
rather than a name that can be re-pointed underneath it. Windows has no `dir_fd`
opens, so the dev PC checks each component with `lstat` instead; that fallback
is check-then-use and does not close the race, and is not claimed to — the hub
is Linux.

**A refused write costs the history, never the gauge.** The cycle has already
posted by then; the refusal is a named failure in the journal.


## The POST and the vendor GETs may not leave by a route nobody chose

The feed URL is validated to loopback or an address a local docker bridge is
really carrying (below), and for a while that was mistaken for the whole
property. It is not, because `urllib.request.urlopen` uses urllib's **default
opener**, which does two things nobody asked it to:

* **it follows redirects**, copying the request's headers onto the new request —
  `Authorization` included. So the validated loopback endpoint could answer
  `302 Location: http://attacker.example/feed` and urllib would obediently
  re-send the POST, carrying the feed bearer token, the `X-Forwarded-User`
  identity and a body whose one number is the Owner's body weight, to a host the *response* named;
* **it honours `http_proxy` / `https_proxy`**, so an exported proxy variable
  routes the same POST through a LAN proxy that then sees all of it — without
  the feed URL changing at all.

Both are closed, and the two directions are decided **separately** because they
are not the same problem:

| | feed POST (`feed_opener`) | vendor GET (`vendor_opener`) |
|---|---|---|
| redirects | refused | refused |
| proxies | none installed | none installed, and no knob to opt back in |
| peer address | re-checked on the socket before the request is written | not checked — these calls go to the internet by design |

The vendor half is the deliberate one. Those calls are *supposed* to leave the
box, so a peer check would be nonsense — but urllib does not strip
`Authorization` across a cross-host redirect, so a 302 from an impersonated
vendor endpoint would hand out the household's Google Health token — which grants blood glucose, body fat,
oxygen saturation, core temperature and heart-rate metrics as well as weight,
because there is no weight-only scope. `vendor_opener` exists before the reader that will use it, because
the egress defect happened by each call site reaching for the convenient
function, and the Google Health reader is the one call site still unwritten.
The price if a vendor starts redirecting is an "unavailable"
gauge — which is the outcome this feeder exists to produce when it cannot read
a source honestly. 
The peer check runs inside `connect()`, after the TCP handshake and **before**
`http.client` writes the request line, so a connection that lands somewhere it
should not is dropped with the token and the body still unsent.

**Nothing a remote sends is written to the journal.** `post_gauge` reports the
status code and never the response body: `main` prints failures to stderr and
systemd persists them, so an error body a responding server or an interposed
proxy chose to reflect — a token echoed back included — used to end up on disk.

## The token's home — the `tracker_drive_tokens` shape, for a service

The plan asked for "tokens in a separate volume like `tracker_drive_tokens`".
That volume exists because the tracker is a **container** and its `/data` is
swept up hourly by the traceability mirror's `git add -A`, so a refresh token
under `/data` would be committed and pushed off the box.

This feeder is not a container, so the equivalent is a **separate directory with
the same property**: `WEIGHT_TOKEN_FILE` defaults to
`/var/lib/homehub-weight/tokens/`, which is *not* the state file's directory and
is not inside anything that commits, syncs or backs up by directory sweep. No
docker volume is declared, because nothing would mount it — declaring one would
be carriage for a container that does not exist.

## The posted weight is rounded to 0.1 lb (NI_A1)

**Nothing removed rounding — this path never had any.** `git log -p` on
`weight_feeder.py` shows no `round(` in any revision. The gauge's earlier
integers came from B5's manual `feeders/weight-manual.ps1`, where a person typed
them; the first automated reading landed on 2026-09-09 and `grams_to_pounds`
divides by the exact international-pound definition, so 81 700 g posted as
`180.11766820504496`.

The panel's `formatValue` keeps one decimal for a non-integer, the string grew
from `186 lb` to `180.1 lb`, and the fixed-width gauge cell ellipsised it into
the **"180...."** the Owner saw (the trailing dots are the browser's U+2026).
The panel's own truncation is fixed panel-side; this is the other half.

`round_display_lb` is the one function, and **both** the wire and the state file
go through it, so the file and every bar drawn from it agree. The **target is
never rounded** — it is a number the person typed into their own definitions.
Rounding happens *after* the plausibility band, so `0.04` still rounds to `0.0`
and is still refused.

---

## The waist-to-height sister gauge (NI_A2)

A second gauge, `weight-waist`, standing in the **same panel cell** as the
weight bar. **Ships OFF** (`WEIGHT_WAIST_ENABLED=false`) — see below for why.

```
{"kind":"gauge","id":"weight-waist","label":"Waist/Ht","icon":"scale",
 "unit":"ratio","value":0.5,"min":0.236,"max":0.736,"target":0.486,
 "favourable":"low","observed_at":"2026-09-09T01:24:33Z"}
```

### Three traps, each silent if wrong

| trap | what happens if you get it wrong |
|---|---|
| **the id must sort after `weight`** | NagLight's `Views()` orders by id and the panel draws `drawn[0]` as the headline. `waist-height` would make the *ratio* the big number and demote the body weight to the sub-column — silently, with nothing failing anywhere. `weight-waist` is that string plus a suffix, and a test pins the comparison. |
| **`min`/`max` are REQUIRED here** | `internal/gauge.unitRangeSpan` holds exactly one entry, `lb: 50`. `ratio` is not in it, so omitting the ends is a 400 (`gauge min and max are required for unit "ratio"`) — **the exact opposite of the weight gauge's rule**, and the single easiest thing to get wrong by copying the neighbour. |
| **the icon is the grouping key** | the panel's `groupGauges` keys standing gauges on `icon`, so `scale` is what lands this beside the weight bar rather than in a fourth cell. It is written as the weight gauge's own constant so the two cannot drift. |

No `window`, therefore no `direction` (NagLight refuses a direction without a
window). `favourable: "low"` — British spelling; there is no `favorable` alias
and an American-spelled key is silently dropped by Go's `encoding/json`.

### The height: the SAME route, the SAME scope, NO consent change

`dataTypes/{dataTypesId}/dataPoints` is **one route with the data type as a path
segment**, and there is **no height-specific OAuth scope** any more than there is
a weight-specific one. The single scope this feeder already holds —

```
https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly
```

— is the one that admits **both** data types. So reading height asks the
household for **nothing new**: no second consent screen, no re-mint, no
widening. The Owner already handed this box blood glucose, body fat, oxygen
saturation, core body temperature and heart-rate metrics when they consented for
a weight bar, and height is inside that same grant. A test asserts the two URLs
differ in exactly the `weight`/`height` segment and that height reads under
that one scope, so the claim is checkable rather than remembered. (Since
2026-10-25 the feeder also defines the sleep and activity scopes for the
watch's data; the scope-set test pins all three by name.)

**The gate is CLEARED for height too — the parser is written against a real
body.** On **2026-09-14** the Owner ran `weight_oauth.py capture --data-type
height` against the live API and got **HTTP 200, 1493 bytes**, with two data
points. The standard is B7's and it was met, not waived. The body itself is not
in this repo and never will be; it was read on the hub, never copied off it, and
deleted afterwards. Its *shape* is recorded in `weight_feeder.py`'s height
banner and in the test fixtures, with a placeholder id and a made-up height.

### What the captured height body settled — and what it overturned

| what was in doubt | what the body said |
|---|---|
| the field name | **`heightMillimeters`**, not `heightMeters` |
| its JSON type | a **decimal string** — `"1778"`, not `1778` (proto3's int64 encoding) |
| the nesting | `height.sampleTime.physicalTime` / `utcOffset` / `civilTime` — **exactly** where `weight.sampleTime.*` sit |
| `dataSource` | carries an extra `application.webClientId` the weight body did not. Not read, like the rest of it |

**The first row is the whole reason this repo has the rule.** The previous draft
of this parser took `heightMeters` from the *discovery document* and said so in
its own comments. **It was wrong.** A parser that shipped on the schema's word
would have divided a real `1778` by 0.0254 and produced a seventy-thousand-inch
person — caught by the band at that scale, but the identical error one order of
magnitude smaller is exactly the confident, plausible, wrong number this gate
exists to stop. *A parser is written against a body, never against a schema.*

**The third row means the weight parser needed no change** — and that was
*checked* against the captured body rather than assumed. The two members sit at
the same depth, which is what makes `walk_data_points`, `parse_rfc3339_utc` and
`check_observed_at` correctly shared between the data types rather than
coincidentally alike; a test now asserts the two `sampleTime` key sets are
identical, so a future body that moved one would fail loudly instead of breaking
one parser and not the other.

**What is still refused rather than guessed.** The key is required by exact
name, so a body carrying `heightMeters`, `heightCm` or a bare number is refused,
not converted — a millimetre reader fed metres is 1000× low and fed centimetres
10× low, and all of those land far outside the 24..96 in band. The *value* must
be **digits and nothing else** (`^\d+$`): a bare number, a sign, an exponent or
a fractional part are all shapes nobody has seen, and `float()` alone would also
accept `nan`, `inf`, `"  12  "` and `"1e4"` — precisely the latitude this file
does not take with a vendor's bytes. The first draft of this line allowed an
optional tenth *in case* some platform reported one; that is the same bet that
produced `heightMeters`, and adversarial review caught it. A refusal costs the ratio gauge and nothing else.

**To re-capture a body** (the command the 2026-09-14 capture was made with):

```bash
sudo /opt/homehub/stack/weight/weight_oauth.py capture \
     --data-type height --out /root/height-body.json
```

Delete it when you are done with it: it is one person's health data.

`--data-type` is a fixed allow-list of routes (`weight`, `height`, `heart`,
and since 2026-10-25 `sleep` and `steps` for the watch), all taken from the
feeder's own constants — not a free `--url`, because the request carries an
access token for every scope the token holds, and a knob on its destination is
a way to send that token somewhere else. `sleep` and `steps` have no parser:
capture one body of each and read it before writing one.

### The waist: NagLight's own `/api/today`, and nothing new mounted

The value the person enters is read back over the door this feeder **already
has**. The alternatives, and why each was rejected:

| source | why not |
|---|---|
| `events/<year>.md` | holds the real answer (`eventlog.LastFor` is the exact query), but the rows are **deltas, not absolute values**, so reading them means re-implementing NagLight's fold in another language. Worse, it needs the tracker's data volume mounted — and that volume holds **every household member's entire tracker history**. `setup-weight.sh` binds ONE category file read-only precisely so a gauge about one person's body cannot see all of it. |
| the definitions directory | already bound, but it carries the item's **declaration**, not what anybody entered. It is where the *target* comes from and cannot answer this question. |
| **`GET /api/today`** ✅ | the same local-only opener, the same verified destination, the same bearer token and identity header as the POST. **No mount, no file permission, no second destination**, and the number it serves is NagLight's own folded answer, so there is no second implementation to keep in step. |

There is **deliberately no `WEIGHT_TODAY_URL` knob**: the URL is derived from the
`WEIGHT_FEED_URL` that `resolve_feed_url` already refused to let off this box. A
second URL knob would be a second destination to police, and the obvious way to
get it wrong — the public https route — would send the tracker token out through
oauth2-proxy with nothing refusing it.

**`count` is the value, and it is there only because the item carries a
target.** NagLight emits `count` for *quantified* items only, and quantified
means "has a non-zero target" — so the same `target` that gives this gauge its
goal line is what makes the measurement readable at all.

**Three arrays are searched, not one.** With `input: measure` (below) any entry
completes the period: the row sits in `undoable` for the rest of that tracking
day, is then **absent** from `/api/today` until the next occurrence opens, and
an undo puts it back in `items`. A measure row is never in `catchups`; that
array is searched for the older `input: hybrid` declaration and older trackers,
which sent a row to `items` while the fold was short of its target and to
`undoable` once it was met. *(The measure-row shape and `periodStart` are
**specified for tracker N2** (NagLight branch `tracker-entry-semantics`), **NOT
YET BUILT**; the tests use only synthetic bodies.)*

**What it costs, stated plainly:** `count` is the fold of the **current
occurrence**, so at each new period there is nothing to read until something is
entered. With a `measure` item `count` is **absent, not 0** (an older tracker
served `count: 0` with no `lastEventAt`, and the feeder still reads that as
"nothing entered"). That is why both halves are **cached in the state file** and
re-posted at their **original** stamp — the gauge stands at the last real
measurement and goes stale on NagLight's own 7-day static horizon, rather than
flickering out every time a new week begins.

**The authoritative read: `measurements`** *(specified for tracker N2, NagLight
branch `tracker-entry-semantics`, **NOT YET BUILT**; tested only with synthetic
bodies)*. A tracker that serves a top-level
`measurements` array lists one `{id, value, at, periodStart}` per `measure` item
**whether or not its row is on the board**; `value`/`at` are the latest
measurement still in the record and are omitted when there is none. When the
body carries it and lists the waist item, the feeder uses it and ignores the
row: `value` + `at` are the waist (stamp = `at`; the unit is still checked,
the entry's own `unit` is preferred; an older N2 build omits it, and then the
row's if the row is on the board, otherwise the definitions'; none confirmed is
refused; the
plausibility band and the no-value-in-a-message rules are unchanged), and no
`value`/`at` means **no waist** (never measured, or undone), so the cache is
dropped and no ratio is posted. An undo makes the previous measurement
authoritative at once, and an entry made while the feeder was down is still read
after the row has left the board.

**Older tracker: `periodStart` on the row tells a retraction from a new
period.** With no `measurements` array, a `measure` row always carries
`periodStart` (RFC3339, the instant the current occurrence began). When the row
comes back with no `count`: a cached waist stamped **at or after** `periodStart`
was entered in this occurrence and has since been undone, so the feeder **drops
the cache** and posts no ratio (one journal line, no value, exit status
unaffected); a cached waist stamped **before** `periodStart` belongs to an
earlier period and is kept and re-posted at its original stamp. A tracker that
serves no `periodStart` keeps the old behaviour; a malformed one is a named
failure (the field, never the value) and the cache is kept.

**Correcting a waist.** Press Undo on the panel the same day. While the feeder is
running it notices on its next cycle (15 minutes) and stops re-posting; if the
feeder is down, it notices on its first cycle after it is back. **A ratio it
already posted stays on the wall until it goes stale** (up to 7 days): the ratio
gauge has no "unavailable" body, so there is nothing to post in its place. That
is a known, accepted residual. With a tracker that serves `measurements`, a
missed poll or an undo between polls loses nothing. **With an older tracker**
(row logic only) the row is on the board only until 02:00 of the tracking day, so
any entry not polled before it leaves is never seen - the feeder down, an entry
at 01:50, or an undo of a same-day correction landing between two polls. After
the day ends there is no Undo; enter the right value next period.

### The target: one number, in the unit it is measured in

The Owner declares the waist they are aiming at **in inches**, on the item, and
the gauge's target line is that goal expressed as a ratio (`goal_in / height_in`).
The obvious alternative — putting `0.5` straight in the target column — does not
survive contact with either half of the system:

* the item declares `unit: in`, so a `0.5` under it reads as a **half-inch
  waist** to every other reader of that sheet, including the person who typed it;
* With `input: measure` the tracker completes the period on **any** entry, so
  the target is only the goal line. Under the earlier `input: hybrid` a waist
  below its target could never complete the row (progress had to reach the
  target), which is why the declaration changed on 2026-11-09. Putting `0.5` in
  the column would still read as a half-inch waist.

`unit: in` is **checked, never assumed**, and a wrong one falls back to the
default rather than converting — `goal_from_item`'s rule: `target: 85` with
`unit: cm` is 33.5 in, and 85 is plausible-looking enough that no band would
catch it.

**With no usable target, the documented default is `0.5`** — the conventional
"keep your waist under half your height" threshold. That is a *default* here and
a *refusal* for the weigh-in goal, and the difference is the point: there, the
target line **is** the goal and inventing one would colour a real body weight
against a number nobody chose; here the gauge is the optional extra, and refusing
would delete a bar for somebody who had entered every measurement asked of them.

### When nothing is posted at all

**If either half is missing, the ratio gauge is not posted** — the rule
`ai_usage_feeder` applies to its optional Fable gauge. A gauge standing at
"unavailable" is a claim that a number exists and could not be read; nobody has
promised this household a waist bar, so until they enter a waist there is no
measurement that *failed*. Posting an unavailable one would put a permanently
grey sister column in the weight cell of every hub that never uses the feature.

Three bands guard the two numbers, and the third catches what neither of the
others can: **each input can be plausible while the pair is nonsense.** 85 is a
believable waist in cm and 70 a believable height in inches, and 1.21 is not a
ratio any body has.

| band | range | catches |
|---|---|---|
| height | 24..96 in | metres or centimetres read as inches |
| waist | 15..80 in | `335` typed for `33.5` |
| ratio | 0.2..1.0 | a mixed-unit pair both other bands passed |

**The ratio is stamped by its OLDER half.** It was true only from the moment
*both* measurements were; taking the newer would let a height entered today keep
a ratio green that rests on a waist from two months ago.

**Nothing in this feature can take the weight gauge down with it.** `ratio_cycle`
runs last, after the gauge and the check-off are already on the wire, and it
cannot raise: every failure class becomes a named journal line and the worst
outcome is no ratio this cycle. That is the same ordering rule the check-off
follows — the promise goes first and the extra must never be able to delay or
lose it. It also does its **own** token refresh rather than sharing the weight
read's: two grants a cycle is what that independence costs, and a refresh grant
is cheap next to the list call it precedes.

### The sheet row the Owner must add

One row in the tracker sheet, under the `Health` category. Every column
NagLight's `internal/defsheet` knows, in its canonical order — blank means leave
the cell empty:

| column | value | why |
|---|---|---|
| `category` | `Health` | the same category file the weigh-in goal lives in, so it is readable through the bind that already exists |
| `color_weight` | *(blank)* | a category-level column, already set on the category's other rows |
| `id` | `waist-in` | what `WEIGHT_WAIST_ITEM_ID` defaults to |
| `title` | `Measure the waist` | free text |
| `type` | `meta` | `measure` input is valid **only** on a `meta` item with a target |
| `recur` | `weekly` | required for every type but `project`. Undated weekly is rolling: due again seven days after the last entry, at the same time of day; Sunday weeks until it is first entered; a missed week stays overdue until entered. (`daily` would leave `count` absent every day until re-entered; the cache covers the gap either way) |
| `horizon` | `long` | matches the weigh-in beside it |
| `target` | `34` | **the waist you are aiming at, in inches — not the ratio.** It is also what makes the item *quantified*, which is what makes `count` appear on `/api/today` at all |
| `unit` | `in` | checked and never converted; anything else falls back to the 0.5 default |
| `weight` | *(blank)* | |
| `rollover` | *(blank)* | |
| `due` | *(blank)* | |
| `completed_at` | *(blank)* | written back by the tracker |
| `progress` | *(blank)* | written back by the tracker |
| `depends_on` | *(blank)* | a `depends_on` this feeder cannot satisfy would hide the row from `/api/today` |
| `input` | `measure` | a number pad on the panel; any entry completes the week; the target is the goal line. **Requires the NagLight image that knows `measure`**; an older one skips the row. (A `picker` cannot do it: 30–45 in at 0.5 in is 31 steps and the picker caps at 21) |
| `picker_min` | *(blank)* | a measure item **may not** carry picker metadata — NagLight refuses the row |
| `picker_max` | *(blank)* | |
| `picker_step` | *(blank)* | |
| `check` | *(blank)* | this item is entered by a person, not ticked by a feeder |
| `pause_exempt` | *(blank)* | |
| `delinquency_hours` | *(blank)* | |
| `carry_over` | *(blank)* | it affects debt and catch-up offers only, never `count` |
| `notes` | *(blank)* | |

**This row said `input: hybrid` until 2026-11-09** (the Owner's ruling, Q6: free
entry). Under `hybrid` the item completed only when the entry reached the target,
so a waist below its goal could never complete the week. The Owner ruled
"Yes, input: measure": entering any value completes the period and is stored as
"this period's value is X". Change the Sheet row only once the NagLight image
that knows `measure` is deployed, and check there is no `waist-in` entry history
from the `hybrid` days that `measure` would read differently.

Then, on the hub, in `/opt/homehub/stack/.env`:

```
WEIGHT_WAIST_ENABLED=true
```

and restart the timer. The gauge appears on the first cycle after a waist has
been entered.

---

## Heart (resting heart rate)

*(H1, 2026-10-11. SR-073, LLR-1091..LLR-1096. Built ahead of a data source: it
posts "unavailable" until a device feeds it.)*

> **Since 2026-10-25 the gauge has a second source, `HEART_SOURCE=samples`**
> (LLR-1314..LLR-1319, TC-1486..TC-1492; ruled in HomeHub
> `docs/HEART_GAUGE_PLAN_2026-10-25.md`). Google derives no daily resting rate
> for the Owner's watch, so the daily reader below stays empty. In samples mode
> the feeder reads the watch's 5-minute `heart-rate` samples and its `sleep`
> sessions (both filtered to the last 60 h, one token refresh) and computes
> each night itself:
>
> - **Window:** the watch's sleep session start to start + 9 h (the watch ends
>   the night early); with no session, 22:00 to 10:00 local, and then the
>   3-hour coverage gate (36 samples) counts only 00:00-08:00.
> - **Cleaning:** the selected device only (`HEART_SAMPLE_DEVICE`, `FFit`),
>   35..150 bpm, disagreeing samples at one instant dropped, and **blips**
>   dropped: a reading at least 10 bpm below both neighbours (each within 10
>   minutes). Measured on 2026-10-23..25: 33 of 360 readings went, 28 of them
>   daytime swings that no night window uses. Of the 5 inside night windows, two
>   were real blips (54 and 65 bpm) and one a probably real 69. It moved one
>   night's figure, 76 to 78, by removing the 54.
> - **The figure:** the lowest mean of 6 consecutive samples spanning at most
>   30 minutes, rounded half up. The 25th percentile, the mean, the sample count,
>   the window kind and the device are stored with it and never posted.
> - **Colour:** `target` is the median of up to 28 earlier valid nights from the
>   same device, rounded half up, once 7 exist; until then `HEART_TARGET_BPM`
>   (75). `min`/`max` are target -/+ 12 (`HEART_COLOUR_SPAN_BPM` 24), so
>   NagLight paints yellow from +4 and red from +12. A new device starts its own
>   baseline.
> - **Stamp:** the sleep gauge's nightly contract. The night key is the local
>   date the night ends; it is first published no earlier than 06:00, stamped
>   min(12:00, now), and the stamp is frozen (a later sync changes the value,
>   never the stamp). Before 14:00 the previous published night stays; from 14:00
>   with no valid night, unavailable.
> - **State:** `heart-nights` in the weight state file, 60 nights, each night
>   validated on load. A confirmed sign-in failure greys the gauge but KEEPS the
>   record (it is the baseline); the daily mode clears its one reading instead,
>   so here the grey is held by the count: only a successful read clears it.
> - **Guards added by review (2026-10-25):** the clock is re-read after the
>   fetch; samples and session ends after now (+5 min skew) are ignored; a
>   night's stamp is frozen only after a successful POST; an oversized number in
>   the state file is refused rather than crashing the loader both gauges share.
>
> Observed on the hub 2026-10-25 against live data (read only, nothing posted):
> the night to 25 Oct gave 72 bpm from the session window, posted against the
> fixed 75 with bar 63..87. **Not proven:** how the watch forms each 5-minute
> value, how late a night lands in Google with background reading on, and
> whether the watch's sleep onset is reliable across nights. Seven nights must
> pass before the baseline colours anything.
>
> **The long-term goal (2026-10-25, LLR-1320, TC-1493).** A PROJECT row in the
> Sheet, category Health, id `heart-goal` (`HEART_GOAL_CATEGORY` /
> `HEART_GOAL_ITEM_ID`), carries `target` (bpm, 30..150), `unit: bpm` and `due`
> (YYYY-MM-DD). Once the usual exists, the target glides in a straight line
> from the usual on the day the goal is set to the goal on the due date, and
> the colour compares tonight with the LOWER of the usual and the path, so an
> illness rise still shows when you are ahead of schedule. Changing the row's
> target or due date restarts the path from the current usual (the reset);
> deleting the row or its target drops it. A row with a wrong unit, a bad
> target or no due date is reported each cycle and the last good path is kept.
> The path lives in the state file as `heart-goal`.
>
> `weight_oauth.py capture --data-type heart-rate` saves one raw samples body.

A third gauge, `heart`: **one number per day, the daily resting heart rate in
beats per minute, lower is better.** It rides this feeder because the feeder
already holds the Google Health connection. It ships **OFF**.

```
{"kind":"gauge","id":"heart","label":"Heart","icon":"heart","unit":"bpm",
 "value":58,"min":40,"max":100,"target":60,"favourable":"low",
 "window":{"kind":"daily"},"observed_at":"2026-10-11T17:00:00Z"}
```

No `start`, `end` or `direction` (a kind-only window is valid and earns the 36 h
`daily` staleness horizon), no `previous_value` (NagLight derives the baseline),
no colour.

### What lights it up

A **Fitbit-family device writing into Google Health** - the data-types table
(developers.google.com/health/data-types, last updated 2026-10-06) lists Fitbit
Air, Charge 2-6, Inspire, Luxe, Sense, Versa, Pixel Watch and Pixel Watch 2-4
as able to record `daily-resting-heart-rate`. The point must be a
`dailyRestingHeartRate` data point: `beatsPerMinute` (an int64 sent as a decimal
**string**) and a civil `date`. Today the Owner's watch cannot reach Google
Health, so the data type is empty and the gauge posts the **stale-on-arrival
body** (value 0, no `observed_at`: a dash on the wall). That is the normal state,
not a fault: it writes no failure line and the unit does not fail.

### Needs no new consent

The scope this feeder already holds,
`googlehealth.health_metrics_and_measurements.readonly`, is the one the
data-types table lists for `daily-resting-heart-rate`; `weight` and `height`
are listed under the same one. So when a device appears there is **no new
consent, no re-mint and no change to the OAuth consent screen** - provided the
refresh token is alive (the app must be "In production", see "The 7-day cliff").
*How that was checked:* the scope claim rests on the **public data-types table**
- the discovery document (revision **20261007**, read 2026-10-11) maps no data
type to a scope itself; its `dataPoints.list` simply accepts every Health scope.
If that table is ever wrong, the symptom is HTTP 403 on the heart list call (not
counted as a sign-in failure) and the answer is the Owner's, because it would be
a different consent.

### The knobs (`stack/.env`)

| Knob | Default | Meaning |
|---|---|---|
| `HEART_ENABLED` | `0` | Only a literal `1` or `true` turns it on. Off = nothing fetched, nothing posted, the state file untouched. It acts only while `WEIGHT_ENABLED=true` (same identity, destination and token). |
| `HEART_MIN_BPM` | `40` | The bottom of the bar. |
| `HEART_MAX_BPM` | `100` | The top of the bar. |
| `HEART_TARGET_BPM` | `60` | The standing line. At or below it is flat green; above it climbs to red. |

Each must be a plain whole number from 1 to 300 (the API's own heart-rate range)
with `MIN < MAX` and `MIN <= TARGET <= MAX`. A bad value is **refused** with the
knob named (`heart: REFUSED`), the heart gauge is skipped, **the weight gauge
runs normally**, and the unit exits non-zero so it is not silent. It also needs
`TIMEZONE` in the same `.env` (see below); `--check` validates both.

**Exit status.** With `HEART_ENABLED=1`, any heart failure - a refused knob or
zone, a network error, a sign-in failure, a failed post - makes the unit exit
**1**, exactly as a weight failure does, so `systemctl` shows it failed. *No data
from Google is not a failure* and exits 0. Weight's own result is never changed
by it, but the unit's single exit code is the OR of both halves.

### Choices worth knowing

* **`observed_at` is the data point's own day, never the fetch time.** A daily
  point carries only a civil `date` (no instant, no offset), so the stamp is that
  date at a fixed **12:00 local** in the hub's `TIMEZONE` (the example above is
  noon CDT) - a pure function of the date, so a later correction of the same day
  never moves it. Noon, not a UTC hour, because NagLight's tracking day starts at
  02:00 *local*: a 06:00 UTC stamp is 01:00 CDT or 00:00 CST, the previous
  tracking day, and filed every reading under the wrong day. Noon is inside the
  right day in CDT, CST and on both DST-change dates, and stays fresh for 36 h
  (to 00:00 two days on). **`TIMEZONE` must be set to a zone this box knows**
  (Python 3.9+ `zoneinfo`, as the sleep feeder reads it); if it is unset or
  unknown the heart gauge is **refused** - `heart: REFUSED - TIMEZONE ...`,
  nothing posted, weight unaffected - and a guessed UTC is never used. A day
  stamped ahead of the clock (not yet noon here) is *held back*, not failed, and
  the previous day carries the gauge; it is never clamped to the fetch time. A
  date more than 48 h ahead is corruption and fails.
* **Out of range is refused, never clamped.** A resting rate outside 25-200 bpm
  is a units error or corruption; it fails like any bad reading (the last good
  day stays, or the gauge goes unavailable) and the journal names the band and
  **never the value**. A plausible rate outside the *bar* (an athlete at 38, a
  fever at 104) is posted as measured: NagLight does not require `value` inside
  `min..max`, the bar pins to its end, and clamping would print a number nobody
  measured.
* **Malformed values are refused.** `beatsPerMinute` must be the plain decimal
  string; a bare number, a float, whitespace or a sign is a shape nobody has seen
  and is refused, as `heightMillimeters` is.
* **Two disagreeing points for the newest day are refused.** `dataPoints.list`
  "might contain overlapping" data from several sources. A household with two
  writers could hit this: it shows a dash with a journal line, not a guess. The
  remedy (`dataPoints:reconcile`, or a `dataSourceFamily`) is unexercised, so it
  is not used blind.
* **No `filter`, no `pageSize`.** The plain call is the request shape the weight
  route was observed to answer; the cost is a longer response (up to 1440 days)
  every 15 minutes. Add `daily_resting_heart_rate.date >= "YYYY-MM-DD"` once a
  real call has proved it.

### One token, two gauges - how a dead login is counted

Weight and heart share the one refresh token but **each makes its own refresh and
keeps its own count** in the state file's `auth-failed-cycles` dict
(`google-health` for weight, `google-health:heart` for heart). The same dead
token therefore greys **both** on the **same second cycle**, which is right: it
is one credential. A *shared* counter would be bumped twice per cycle and confirm
a dead login after one, defeating the two-cycle rule, so they are not shared. The
other rules are weight's (any non-sign-in outcome resets; the confirming cycle
clears the stored reading so the grey sticks). **No data is not a failure and
resets the count.** The heart gauge is greyed by a dead login exactly as the
weight bar is; the weight-waist limit above does not apply to it.

### Isolation from weight

`run_heart_cycle` is its own cycle, run after the weight cycle on every path
(including a refused one: a missing weight goal does not stop it). It never reads
the goal, never posts the weight gauge or the check-off, and touches only the
`heart` reading and its own count in the state file. `run_cycle` is unchanged.
Neither half can change the other's posted body or state; the tests assert it in
both directions.

### The raw watch record (the Owner, 2026-10-26; LLR-1330)

In samples mode every cycle already fetches the last 60 h of the watch's
heart-rate samples and sleep sessions. Since 2026-10-26 it also **records them**,
before anything is filtered or cleaned, once each, in UTC-day JSONL files:

| File | One row per | "Once" means |
|---|---|---|
| `/var/lib/homehub-health-raw/hr-YYYYMMDD.jsonl` | heart-rate sample (by its UTC day) | the same time, device and value |
| `/var/lib/homehub-health-raw/sleep-YYYYMMDD.jsonl` | sleep session (by its end's UTC day) | every recorded field the same; a session Google revises is appended again |

A row is the served reading, normalised (epoch beside the RFC3339 string, the
device, platform and recording method; for sleep the stages, summary and
metadata) - never the data point's `name`, which carries the account's resource
path. It rides the same pages, so it costs **no extra API call**. Kept for ever;
about 300 rows a day. **Nothing analyses it** (the ruling: record the raw
sources; sleep from heart rate is not built).

- **Where:** the unit's SECOND `StateDirectory=homehub-health-raw`, owned by
  this account, separate from `homehub-weight` so the metrics chart page can be
  given it read-only without the state file. The writes keep the state file's
  discipline: the directory comes from `$STATE_DIRECTORY` (never a knob), file
  names must match `^(hr|sleep)-[0-9]{8}\.jsonl$`, every open is relative to the
  directory with `O_NOFOLLOW`, and a file stops at 32 MiB.
- **Off switch:** `HEART_RAW_RECORD=false`. Anything but `true`/`false` (or
  unset) is one failure line and nothing recorded.
- **Failure isolation:** the gauge's page parser runs first and the raw
  extraction after it, guarded; a record that cannot be written or a page that
  cannot be read into raw rows is one failure line (the unit goes red); the gauge
  is posted exactly as before. A unit not yet re-installed with the second
  `StateDirectory=` (re-run `setup-weight.sh`) is a WARNING line only, so the
  unit stays green: red there would read as a sign-in failure.
- **Not backed up on the hub** (not in the config backups); copied weekly into
  the Owner's Docs folder on the library by `homehub-metrics-copy`
  (`stack/monitoring/README.md`), which the library backup covers.
- **Steps are not recorded**, and that was the ruling's own condition ("only if
  the feeder can get them without a materially larger API load"). The steps type
  can only be filtered on its interval start, so catching a late phone sync needs
  a lookback window like heart rate's; its points are about 1 KB each, per
  minute, from three sources, so even a 6 h window is more bytes per cycle than
  the whole 60 h heart-rate read, and whether the 10 000 page size is honoured
  for steps is unmeasured (the 2026-10-25 capture came in pages of 50).

### Not proven

**No resting-heart-rate body has ever been captured.** The parser is written from
the discovery document alone (revision 20261007) - the opposite of the weight and
height parsers, which were written against real bodies. It has **not been
observed** against Google, and neither has the stamp rule, the dual-source case
or the unfiltered call. The first real body must be compared with it.

### Operator path

1. Leave `HEART_ENABLED=0` today; nothing changes.
2. When a Fitbit-family device is syncing to Google Health, confirm the token is
   alive (`journalctl -u homehub-weight`; if it says `invalid_grant`, run
   `weight_oauth.py mint --force`).
3. Capture ONE real body and compare it with the parser, exactly as Step 4
   above does for weight, with the data type swapped:
   `sudo /usr/bin/python3 /opt/homehub/stack/weight/weight_oauth.py capture
   --data-type heart --out /home/hub/heart-datapoints.json` (the file is
   created new; it prints a status line, a byte count and a hash, never the
   body). On the empty-account case it is HTTP 200 and a few bytes.
4. Set `HEART_ENABLED=1` (and the three knobs if the defaults are wrong) in
   `/opt/homehub/stack/.env`, then `sudo systemctl start homehub-weight` and read
   `journalctl -u homehub-weight`: `heart: heart live posted` means it works;
   `UNAVAILABLE` with no failure line means Google still has no data.
5. The panel half (an empty Heart slot and glyph) is a separate item and waits
   for the Owner's layout decision.

---

## Files

| File | What it is |
|---|---|
| `weight_feeder.py` | the feeder: pure core above the SHELL banner, thin I/O below |
| `weight_oauth.py` | the two Owner-run tools: `mint` (browser consent -> refresh token) and `capture` (ONE dataPoints.list call -> a body on disk; `--data-type height` for NI_A2, `--data-type heart` for H1, `sleep`/`steps` for the watch). No parser, and no writing door the feeder shares |
| `homehub-weight.service` | oneshot unit, hardened, `ProtectHome=read-only` |
| `homehub-weight.timer` | 15 min, justified against the `static` horizon |
| `setup-weight.sh` | idempotent install; resolves the ONE category file by frontmatter and generates the drop-in; refuses rather than guessing |
| `../../tests/test_weight_feeder.py` | TC-006 |
| `../../tests/test_weight_oauth.py` | TC-006 - the no-leak and credential-guard properties of the two tools above |

Adds **no apt package** — python3 stdlib only, and `python3` is already in
`packages.list`. No apt export is owed.
