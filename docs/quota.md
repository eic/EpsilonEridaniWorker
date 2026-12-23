# Quota and pacing

The README covers the pacing rule and the controls. This page covers where the
usage numbers come from and how the pacer behaves at the edges.

## Credential sources

The pacer reads the credential files the official CLIs already maintain,
`~/.claude/.credentials.json` and `~/.codex/auth.json`, and queries each
provider's usage endpoint. It honors `$CLAUDE_CONFIG_DIR`, so switching between
a personal and a work Claude account is paced correctly.

Reading quota never spends anything, with the one exception described under
"window bootstrap" below. `epsiloneridani status`, the dashboard, and an auto selection
that lands on Codex make no model request at all.

## Keeping the Claude token alive: `--auto-refresh`

By default the worker never rotates a refresh token. When the Claude access token
expires it reports Claude unavailable, and your next `claude` run renews it. That
is fine at a keyboard and fatal unattended: `work --loop` will sit at
`claude usage HTTP 401 (access token expired or rejected; log in again)` until
someone intervenes.

`epsiloneridani work --loop --auto-refresh` (or `$EPSILONERIDANI_AUTO_REFRESH=1`) lets the
worker renew the token itself once it is within one round timeout plus 30
minutes of expiry: 2 hours by default, and `$CLAUDE_REFRESH_SKEW_S` overrides
it. The margin has to cover a whole round, because the round's agent holds no
refresh token and cannot renew mid-round. For the same reason the worker does
not launch a Claude round on a token that cannot outlast `ROUND_TIMEOUT`. It
waits for the next renewal attempt instead of starting a round that would end in
a 401.

**Only turn it on when nothing else uses that credential file.** Claude and Codex
issue single-use refresh tokens: exchanging one retires it and returns a
replacement. EpsilonEridani serializes its own processes on the host, but it cannot
serialize an interactive `claude` sharing `~/.claude/.credentials.json`, a second
refresher, or a copy of the credential on another machine — a rotation here logs
any of those out. The shape this is meant for is a worker running as its own
user, with its own Claude account nobody signs into interactively;
`$CLAUDE_CONFIG_DIR` gives the same separation on a shared login. With several
Claude workers, give each its own login (`claude_config_dir`, see
[one Claude login per worker](workers.md#one-claude-login-per-worker)).
Otherwise a renewal by one revokes the token every other worker's in-flight
round holds. On macOS the
flag does nothing: the Keychain is the store, and the section below applies
instead.

When it is on: it renews the file the operator owns, never a worker's stripped
mirror, and it never touches a credential carrying no refresh token, so the
Docker deployment's dedicated refresher stays the single writer there. Rotations
are rate-limited by markers beside the credential, shared across every worker on
the host. Only the paths about to run something renew — the loop pacing towards a
round, a round resolving the model it will launch, and the launch stage. Reading
commands stay reads: `epsiloneridani status` and the dashboard report an expired token
rather than rotating it behind you.

## Keeping the Gemini token alive

Gemini rounds run the Antigravity CLI, `agy`, whose access token in
`~/.gemini/antigravity-cli/antigravity-oauth-token` (`$GEMINI_CONFIG_DIR`
honored) lasts an hour. Only `agy` renews it, and only when it runs. A Gemini
worker that is paced for longer than that therefore finds the token expired, and
the usage read returns 401. Without renewal it would wait forever, because the
rounds that would have renewed the token never start.

So the pacer renews it: when the stored expiry is within two minutes, or the
usage endpoint rejects the token, it runs `agy models` once, re-reads the token
and retries the read. `agy models` only lists models; it spends no quota. It runs
with the quota cache as its working directory, never your home. Attempts are
rate-limited to one per 10 minutes, so a login `agy` can no longer renew costs
one `agy` run per interval and reads `gemini token expired and could not be
renewed; log in to agy again`.

Unlike `--auto-refresh` for Claude, this is on by default. Google's refresh
token is reusable rather than single-use, so a renewal here cannot log out an
interactive `agy` or another worker sharing the file. Set
`$EPSILONERIDANI_GEMINI_NO_RENEW=1` to turn it off. As with Claude, only the
paths about to run something renew; `epsiloneridani status` and the dashboard
report an expired token without running `agy`.

## macOS and the login Keychain

On macOS, Claude Code keeps its credentials in the login Keychain rather than in
a file. The pacer reads them from the Keychain, read-only. It never refreshes
the Keychain, because that would log out your interactive `claude`. So on token
expiry it simply reports Claude unavailable for the cycle, and your next `claude`
run refreshes the Keychain so the pacer can read it again. `--auto-refresh` does
nothing here, so that run is the only way back.

A locked Keychain, which is what you get headless or over SSH, reports
unavailable with a hint to `security unlock-keychain` first.

Bubble uses the credential file directly where Claude stores credentials in a
file; on macOS it receives the Keychain credential through the private handoff
described in [the sandbox notes](sandbox.md).

## Reading Claude's two windows

Claude's session and weekly windows reset on separate clocks, so they are read
independently and neither is inferred from the other. Each window's raw state is
kept before any pacing is applied.

The structured `limits` array is authoritative for each window. Legacy flat keys
are used only when `limits` omits that window; they cannot override a structured
entry.

A missing window or invalid data, such as an unreadable reset timestamp or
non-numeric usage, stops the provider and reports the specific problem:

```
weekly limit missing from usage response
session reset timestamp invalid
```

rather than a generic "usage unknown". An unreadable constraint is not the same
as no constraint.

## Waking after a reset

A worker held by quota sleeps until the moment its blocking window frees, and
every worker on the same account works out the same moment. On 2026-11-11 five
workers on one Claude account woke within two minutes of a 07:00 reset. They
launched two reviews and three fix rounds together, all on a fresh reading of 0%
used, and the 5-hour window was gone by 07:21.

Each worker now adds its own fixed offset to that wake-up, somewhere in
`[0, $EPSILONERIDANI_RESET_STAGGER_S)` (default 900 seconds; `0` turns it off).
That way the first workers to wake have visibly spent before the later ones read
usage. For an id that ends in a number (`worker05`), the offset is
`frac(n × 0.618…) × spread`, which keeps any handful of consecutive numbers well
apart. Other ids use a hash. To place workers by hand, set
`EPSILONERIDANI_RESET_OFFSET_S` in a worker's `[workers.env]`. The offset only
applies when a worker sleeps toward a named moment: a `Retry-After` is honoured as
the server asked, and a short wait still sleeps at least the normal poll interval.

## The window bootstrap

There is one gap where the endpoint reports a window with no usage and no reset
clock: right after that window rolls. Only a Claude request can open the new
window, so `epsiloneridani` makes one small `claude -p` turn to do it, drops the cached
usage, and re-reads. The fresh telemetry, not the request, then decides whether a
round runs.

The bootstrap runs only under these conditions:

- It happens at the launch stage of a round that has already found work, so a
  poll that finds nothing to run costs nothing.
- Every other window must be active with real headroom. A window that is at
  budget, over pace, exhausted, missing, or unreadable forbids the bootstrap.
- It respects your pace curve. Under a curve whose budget stays at 0 for the
  first stretch of a window, say `--pace 0:0,90:0,100:95`, a fresh window may not
  be opened at all, and the status says so (`pace budget stays 0% through 90% of
  the window`) rather than quietly opening one to manufacture a clock.
- It is claimed under a lock in a shared ledger beside your credentials *before*
  the request goes out, so every worker on that account, whatever its worker id,
  checkout, or isolated `$HOME`, makes at most one request per window period,
  even if one of them crashes mid-flight.

If the window still is not reporting afterwards, the status reads
`session bootstrap attempted; awaiting fresh usage` and the worker stays parked.

## Sharing one usage reading

Workers that read the same Claude credential source also share their usage
readings. These are files in `.epsiloneridani-quota/` beside that source, next to
the bootstrap reservation. Claude's usage endpoint rate-limits hard: a `429` can
ask for up to an hour's wait. Each worker polling it separately multiplied the
fleet's requests for the same answer, and then every worker found out about the
429 separately.

- **One request at a time.** A lock serializes the reads, so when several workers
  poll together one asks and the rest reuse its answer.
- **A sibling's fresh reading is reused** instead of fetched while it is at most
  `$EPSILONERIDANI_CLAUDE_USAGE_SHARE_S` seconds old (default 300). It is paced as
  of the moment it was fetched, never the present, so reusing it cannot make a
  launch look more permitted than it was. It is checked exactly like a worker's
  own cache.
- **A sibling's 429 holds every worker back** until its `Retry-After` has passed.
  Meanwhile each worker answers from its own valid cache, as it would after a 429
  of its own.
- **A cached reading stops authorizing launches after
  `$EPSILONERIDANI_CLAUDE_STALE_GATE_S` seconds** (default 600). It can still
  block for as long as the cache keeps it, but once it is that old a permissive
  reading counts as unknown, and the worker waits as if the window were unreadable.
  Usage only rises inside a window, and other workers on the account keep spending
  while the endpoint refuses to answer. On 2026-11-11 two workers launched reviews
  for an hour on a 0% reading from 07:01, though the window was used up by 07:21.

A different access token (an account switch) is never served another token's
reading. A bootstrap request clears the shared reading along with the worker's
own. If the shared directory cannot be used, each worker reads on its own, as
before.

**Separate logins for one account share too.** A login records its account in
Claude Code's `.claude.json` (`oauthAccount.accountUuid`): inside the login's
directory with `claude_config_dir`, or as `~/.claude.json` beside the default
`~/.claude`. When it does, the shared reading, its lock and the bootstrap
reservation live in a per-account directory,
`$EPSILONERIDANI_CLAUDE_ACCOUNTS_DIR/<hash of the account>/`. The default is the
install's `state/claude-accounts/`, which every worker of the install can see. So
five workers logged in separately to one account make one usage request between
them, wait out one 429, and spend at most one bootstrap request, as if they shared
one login. A reading is served by account rather than by token there, because each
login holds its own token. A login that names no account keeps its state beside
its credential source and matches by token, as before. Workers of a different
install on the same account do not share with this one.

## The spend journal

Each Claude agent run (a fix, progress, roadmap or rebase round), and each Claude
call of a host review round, appends one JSON line to `spend.jsonl` in the same directory as the shared usage reading: the
account's directory when the login names its account, otherwise
`.epsiloneridani-quota/` beside the credential source. It is written whatever the
outcome, including a round cut off by a limit. The line holds:

- `worker`, `label`, `rc`, and `started` and `ts`, the run's start and end in epoch seconds;
- `spend`: Claude Code's cost estimate (`cost_usd`), tokens by kind (`input`,
  `output`, `cache_read`, `cache_write`), and the same per model (`models`). It is
  `null` when the run reported nothing, for example one that died before its first
  `result`;
- `rate_limits`: the last rate-limit headers the run saw for each window
  (`five_hour`, `seven_day`, ...), with `status`, `resetsAt`, `utilization` (0–1, when
  sent) and `seen`.

The worker's log shows the same spend at the end of the run (`agent-claude: spent
$2.50, 12,000 output / 520,030 input tokens ...`), and the transcript's `[result]`
and `[rate limit]` lines show the cost, tokens and utilization.

The review engine writes its lines itself (label `review-claude:<model>`), when
the worker names the journal in `$EPSILONERIDANI_CLAUDE_SPEND_JOURNAL`. It dates
their readings to the call's start, the cautious side. Bubble review rounds are
not journaled. Like the shared reading, the journal belongs to the account, so
workers on separate logins for one account write to one journal.

**A fresh journal reading stands in for the usage endpoint.** The rate-limit
headers carry the same utilization the endpoint reports, and the endpoint answers
most polls with 429. So when the endpoint cannot vouch for anything (a 429, or a
cached reading past the stale gate), the worker paces on the journal's newest
reading instead, if:

- every window the worker gates on (`five_hour`, and `seven_day` unless
  `$EPSILONERIDANI_CLAUDE_NO_WEEKLY_CAP` is set) has one, the pair is no older than
  `$EPSILONERIDANI_CLAUDE_STALE_GATE_S`, and neither reset has passed;
- the account has a real usage payload on record, of any age. The journal's
  figures replace its windows, and its other fields (whether credits are enabled)
  still drive the credit guard. Without one the worker keeps waiting. The last
  payload the endpoint returned is kept in `usage-template.json` in the account's
  directory, which a bootstrap request does not clear, so the journal still
  works right after a window reset.

The pair is dated to the older of its two `seen` stamps and paced as of that
moment, like a cached reading. A model-scoped weekly
(`$EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE`) has no counterpart in the headers, so such
a worker never reads the journal. A verdict the endpoint actually gave (a refused
credential, an over-pace reading) is never overridden. The log says when it
happens: `claude quota: usage endpoint unreadable; pacing on the spend journal's
reading from 3 min ago (five_hour 41%, seven_day 22%)`.

**A newer journal reading outranks a permissive endpoint reading.** A usage reading
can be served from the cache for up to an hour (within the stale gate), while the
account's rounds keep spending. When the endpoint's verdict would let a round launch
but the journal holds a reading taken after it, the worker paces on the journal's
figure for that window instead, window by window (paced as of the endpoint
reading's moment, the oldest of the figures): `claude quota: the spend journal is
newer than the usage reading from 26 min ago; pacing on its five_hour 100%`. Usage
only rises inside a window, so the newer reading is the better one, and the credit
guard below sees it.

## Usage credits

When an account has usage credits (extra usage) enabled, a session that reaches a
plan limit does not stop. It keeps working, billed to the credits. Claude Code has
no per-client switch to refuse that: the only one is the account's Settings >
Usage page on claude.ai, or `/usage-credits` in Claude Code. So the worker guards
twice: before a round launches, and while it runs.

**Before a launch.** While the usage endpoint
reports `extra_usage.is_enabled`, any window at or above
`$EPSILONERIDANI_CLAUDE_CREDIT_GUARD_PCT` percent (default 75) blocks new rounds,
and the window bootstrap that would lead to one, until that window resets, and the
wait line says so. Set
`EPSILONERIDANI_CLAUDE_ALLOW_CREDITS=1` to let workers spend credits; the guard is
then off, and so is the stop below. With credits disabled or used up, nothing
changes.

**While a round runs (the credit stop).** The guard alone has to leave room for
whatever the rounds already running spend after it closes; on 2026-12-23 three
workers took one account from 80% to 100% in about twenty minutes. So a Claude
agent or host review round is also stopped once its session or weekly window
reaches `$EPSILONERIDANI_CLAUDE_CREDIT_STOP_PCT` percent (default 97), by whichever
says so first: the run's own rate-limit events (live, with every response) or the
account's [spend journal](#the-spend-journal), re-read every
`$EPSILONERIDANI_CLAUDE_CREDIT_STOP_POLL_S` seconds (default 15), which sees what
the account's other workers and review rounds spend. The round's process tree is
sent SIGTERM (whatever is still running after 30 s gets SIGKILL), the stop is logged (`… five_hour at 97% is at or
above 97% …; stopping the round so it does not run on into credits`), the attempt
is not charged to the PR, and an interrupted PR round's unpushed work is kept for
the PR's next round (see [README: interrupted rounds](../README.md#interrupted-rounds)).
A reading whose window has already reset is ignored, and so is the overall weekly
for a worker with a model-scoped weekly cap or `--claude-no-weekly-cap`. A stopped
round never counts as finished, even if its process exited 0 on SIGTERM. The stop
acts only when the account's last real usage payload says credits are enabled.

With the stop in place the guard can sit much closer to the limit (say 90%) and the
account's windows are spent nearly to the end. A response already in flight when
the stop fires still completes, so a little credit spending remains possible; to
rule it out entirely, disable credits on the account.

## Accounts with no weekly cap: `--claude-no-weekly-cap`

Some Claude seats only ever meter the 5-hour session window. Their usage
endpoint's weekly fields (`seven_day` and friends, and any `weekly` entry in
the structured `limits` array) stay `null` permanently, not just through the post-reset gap
the bootstrap above is for. A single reading cannot tell "idle, about to open"
apart from "this account has no weekly window at all", so `epsiloneridani`
does not try to infer it: left alone, the weekly window reads `idle` forever,
the bootstrap retries once an hour without ever resolving it, and `claude`
never goes available even though the session window it actually reports is
healthy.

If your account's usage page shows only a 5-hour limit and no weekly one, tell
the worker with `epsiloneridani work --loop --claude-no-weekly-cap` (or
`$EPSILONERIDANI_CLAUDE_NO_WEEKLY_CAP=1`, inherited by loop children). This
drops the weekly window from every reading entirely — it is not read, not
gated on, and never bootstrapped — and availability is decided from the
session window alone.

Check before you set it: most plans meter both windows. The
[Team Plan for Scientists](https://claude.com/programs/team-plan-for-scientists),
for example, has a 5-hour window and a weekly one, and its `seven_day` field
is a live reading. If `epsiloneridani workers status` (or the usage endpoint)
shows a non-null weekly percentage, leave the flag off. With the flag set on
such an account, the worker paces only against the 5-hour window and can use
up the week's allowance days before it resets.

## A model with its own weekly budget: `$EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE`

Some accounts give one model a weekly budget of its own on top of the overall
weekly one. The usage endpoint reports it as a `weekly_scoped` entry in the
`limits` array, whose `scope.model` names the model (for example
`"display_name": "Fable"`). By default the worker skips these scoped caps and
paces every Claude worker on the overall weekly. A worker authoring on the
scoped model would then sit held behind spend on the other models while its
own budget goes unused.

To run one worker on that model and its budget, set both in its environment
(for a managed worker, its `[workers.env]` table):

```toml
EPSILONERIDANI_AUTHORING_CLAUDE_MODEL = "claude-fable-5-1"
EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE = "Fable"
```

The scope is matched against `scope.model.display_name` or `scope.model.id`,
case-insensitively. That worker's weekly window is then the scoped cap, paced
on the same curve; the session window still gates as before, and other
workers keep the overall weekly. If the usage response carries no entry for
the named scope, the weekly reads `absent` and the worker holds: it never
falls back to the flat `seven_day`, which is the overall figure. The
post-reset bootstrap runs on `EPSILONERIDANI_AUTHORING_CLAUDE_MODEL` when it is
set, so it opens the window the worker will spend. `--claude-no-weekly-cap`
still drops the weekly window entirely, scoped or not.

Whether the scoped model's spend also counts against the overall weekly is up
to the plan. If it does, the scoped worker still draws down the budget the
other workers pace on.

## Why "strictly under"

A provider is available while `used%` is strictly under the budget for the
elapsed fraction of the window. Strictly, because the request being decided
costs something: sitting exactly on the budget
(`session at budget (20% elapsed: used 50% = 50% pace budget)`) is a pause, not a green light.

If usage cannot be read at all, the provider is treated as unavailable rather
than assumed free.
