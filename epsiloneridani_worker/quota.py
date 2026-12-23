"""epsiloneridani_worker.quota — the subscription pacer: read Codex/Claude usage and credentials and decide
which model may run now, plus the isolated-home credential mirroring."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
import tomllib
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import oauth as credential_refresh
from .config import Config, log
from .constants import AUTHORING_DEFAULTS, CLAUDE_CMD, GEMINI_USAGE_URL, ROUND_TIMEOUT
from .github import GitHubError, _parse_retry_after
from .paths import HERE

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

CLAUDE_BETA = "oauth-2025-04-20"

SESSION_WINDOW_S = 5 * 3600

WEEK_WINDOW_S = 7 * 24 * 3600

QUOTA_TTL = {"codex": 600, "claude": 3600, "gemini": 600}

# Tolerance on a Claude reset clock that reads as already elapsed. Inside it we still treat the window
# as live (it is about to roll); beyond it the endpoint is describing a window that has already ended,
# so its usage figure no longer paces the current one (see _claude_record_state).
CLAUDE_RESET_SKEW_S = 60

# How long ONE recorded bootstrap attempt suppresses further attempts for the same window. A window
# that comes back `active` clears its record immediately, so in the healthy case this never expires;
# it exists only so a permanently idle-reporting endpoint is retried at a bounded rate (once an hour)
# instead of either hammering the provider or wedging forever.
CLAUDE_BOOTSTRAP_RETRY_S = 3600

CLAUDE_BOOTSTRAP_TIMEOUT_S = 120

# How early the pacer rotates its own Claude access token, and how often it may contact the token
# endpoint about one credential. An unattended `work --loop` otherwise stalls indefinitely once the
# token expires: every poll reads HTTP 401 and waits for a human who is not there. The retry bound
# matters because `claude()` is also called by the dashboard, which polls far faster than the loop —
# a credential that cannot be rotated at all must not turn into a request flood.
#
# The skew must outlast a whole round. A round's agent holds the access token it was launched with and
# no refresh token, so a token that lapses mid-round ends the round with a 401. Renewing only within one
# ROUND_TIMEOUT of expiry (the old fixed 5400 s, equal to the default timeout) left no room for the
# survey and setup before the agent starts. oauth._effective_skew still caps it at half a fresh token's
# lifetime, so a short-lived token is not renewed on every poll.
CLAUDE_REFRESH_MARGIN_S = 1800
CLAUDE_REFRESH_SKEW_S = int(os.environ.get("CLAUDE_REFRESH_SKEW_S") or ROUND_TIMEOUT + CLAUDE_REFRESH_MARGIN_S)
CLAUDE_REFRESH_RETRY_S = 600

# How long past its timeout an in-progress reservation is still believed. Covers a request that is
# slower than the timeout we gave it plus clock skew between workers, so a crashed worker's claim
# expires but a live one's is never stolen.
CLAUDE_BOOTSTRAP_STALE_MARGIN_S = 300

# The bootstrap request itself: the smallest useful `claude -p` turn. Its only job is to make ONE real
# request so the provider opens the window its usage endpoint says has reset.
CLAUDE_BOOTSTRAP_PROMPT = "Reply with the single word: ok"

CLAUDE_BOOTSTRAP_FILE = "bootstrap.json"

# Where the shared bootstrap reservation lives, relative to the credential source: every worker
# measuring this account contends for the same file, whatever its worker id or checkout.
CLAUDE_QUOTA_DIRNAME = ".epsiloneridani-quota"

# The usage reading shared by every worker measuring the same credential source, beside the bootstrap
# reservation. Each worker used to poll the usage endpoint itself on every loop cycle, so a fleet made
# N times the calls of one worker for the same answer. The endpoint rate-limits hard (a 429 asking for
# up to an hour), and then every worker found that out for itself. A sibling's reading at most this many
# seconds old is reused instead of fetched, and a sibling's 429 makes every worker wait out the same
# Retry-After.
CLAUDE_USAGE_SHARED_FILE = "usage.json"
# The account's last usage payload the endpoint actually returned, kept apart from the shared reading:
# a bootstrap request deletes that reading (_forget_raw), and a 429 right after it leaves the shared
# file holding nothing but a back-off. The spend journal needs a payload to fill in (see
# Quota._claude_payload_template), and the hour after a window reset is when it is needed most.
CLAUDE_USAGE_TEMPLATE_FILE = "usage-template.json"

# Workers on separate logins (each its own claude_config_dir) for ONE account used to share nothing:
# each polled the usage endpoint on its own, multiplying the 429s, and each could spend its own
# bootstrap request. When a login names its account (Claude Code's .claude.json `oauthAccount`), the
# shared reading, its lock and the bootstrap reservation live in a per-account directory under here
# instead, so every worker of this install on that account shares them, whatever login it uses.
CLAUDE_ACCOUNTS_DIRNAME = "claude-accounts"


def claude_accounts_root() -> Path:
    """Where per-account quota state lives: $EPSILONERIDANI_CLAUDE_ACCOUNTS_DIR, else the install's
    state/ directory (shared by all its workers, unlike their isolated homes). A leading ~ in the
    override is expanded: left literal, it would name a directory relative to each worker's cwd."""
    override = os.environ.get("EPSILONERIDANI_CLAUDE_ACCOUNTS_DIR", "").strip()
    return Path(override).expanduser() if override else HERE / "state" / CLAUDE_ACCOUNTS_DIRNAME


# One JSON line per Claude run on this account (see claude_quota_dir): agent runs (journal_claude_run) and,
# through CLAUDE_SPEND_JOURNAL_ENV, each Claude call of a host review round. A line holds what the run
# spent (Claude Code's cost estimate and tokens per model) and the last rate-limit headers it saw. Those
# headers carry the same utilization the usage endpoint reports, so a fresh one stands in for the
# endpoint when it will not answer (see Quota._claude_journal_pass).
CLAUDE_SPEND_JOURNAL_FILE = "spend.jsonl"
# Names the journal to the review engine (EpsilonEridaniReview runner/reviewers.py, SPEND_JOURNAL_ENV).
CLAUDE_SPEND_JOURNAL_ENV = "EPSILONERIDANI_CLAUDE_SPEND_JOURNAL"
# How much of the journal's tail a read looks at. Lines are ~500 bytes, so this holds the last few
# hundred runs, far more than the stale gate's window can contain.
CLAUDE_JOURNAL_TAIL_BYTES = 256 * 1024
# The journal's rate-limit window names, per usage-payload window (_FLAT_KEY's keys).
_JOURNAL_WINDOW = {"session": "five_hour", "weekly": "seven_day"}

CLAUDE_USAGE_SHARE_S = int(os.environ.get("EPSILONERIDANI_CLAUDE_USAGE_SHARE_S", "300"))

# How old a cached usage reading may be and still AUTHORIZE a launch. A cached reading keeps blocking
# for as long as the cache holds it (QUOTA_TTL, or the next reset it describes), but permission is
# bounded more tightly: usage only rises inside a window, and siblings on the same account keep
# spending while the endpoint will not answer. On 2026-11-11 five workers on one account opened a
# fresh window at once; the endpoint then answered their polls with 429s, and two of them launched
# review after review for an hour on a 07:01 reading of 0% while the window was already exhausted.
# Past this age a permissive reading is treated as unknown, which waits like any unreadable window.
CLAUDE_STALE_GATE_S = int(os.environ.get("EPSILONERIDANI_CLAUDE_STALE_GATE_S", "600"))

# Extra-usage ("usage credits") guard. With credits enabled on the account, a session that reaches a
# plan limit does not stop: it keeps working, billed to the credits. Claude Code has no per-client
# switch to refuse that (only the account's Settings > Usage page does), so the worker cannot stop a
# round that is already running from spilling over. What it can do is not launch close to a limit:
# while the usage endpoint reports credits enabled, a window at or above this percentage blocks new
# rounds until it resets. EPSILONERIDANI_CLAUDE_ALLOW_CREDITS=1 opts in to spending credits and turns
# the guard off.
CLAUDE_CREDIT_GUARD_PCT = float(os.environ.get("EPSILONERIDANI_CLAUDE_CREDIT_GUARD_PCT", "75"))

# The guard above acts only at launch, so its margin has to cover whatever the rounds already running
# spend after it closes: on 2026-12-23 three workers took one account's session from 80% to 100% in
# about twenty minutes, and on into credits. The credit STOP acts during a round instead: while the
# account spends credits past its limits, a round is stopped (its unpushed work is salvaged for the
# PR's next round) once a window it spends from reaches this percentage, as reported live by the run's
# own rate-limit events or by the account's spend journal (see CreditStop). With it in place the
# guard can sit much closer to the limit. EPSILONERIDANI_CLAUDE_ALLOW_CREDITS=1 turns it off too.
CLAUDE_CREDIT_STOP_PCT = float(os.environ.get("EPSILONERIDANI_CLAUDE_CREDIT_STOP_PCT", "97"))
# How often a running round re-reads the account's spend journal for the credit stop.
CLAUDE_CREDIT_STOP_POLL_S = float(os.environ.get("EPSILONERIDANI_CLAUDE_CREDIT_STOP_POLL_S", "15"))


def _credits_allowed() -> bool:
    return os.environ.get("EPSILONERIDANI_CLAUDE_ALLOW_CREDITS", "").strip().lower() in ("1", "true", "yes")


def _extra_usage_enabled(payload: dict) -> bool:
    """Whether the usage endpoint says this account currently spends credits past its plan limits.
    Anything but an explicit `is_enabled: true` reads as disabled: the field is optional, and the
    guard it drives only ever withholds launches."""
    extra = payload.get("extra_usage") if isinstance(payload, dict) else None
    return isinstance(extra, dict) and extra.get("is_enabled") is True


# Environment the bootstrap request must NOT inherit. Every one of these can route a `claude -p` turn
# to different credentials or a different backend than the one whose quota we just measured — an API
# key, a second OAuth token, a proxy, or Bedrock/Vertex/Foundry — which would make the request bill
# something other than the window we are trying to open. CLAUDECODE/CLAUDE_CODE_ENTRYPOINT are dropped
# so the turn does not present as a nested session of whatever launched the worker.
CLAUDE_BOOTSTRAP_DROP_ENV = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
    }
)


def _claude_no_weekly_cap() -> bool:
    """Whether the operator has declared this Claude account carries no weekly cap at all.

    Some seats (seen on at least one org-managed account) only ever meter the 5-hour session
    window: the usage endpoint's weekly/`seven_day*` fields stay null forever, not just through a
    post-reset gap. Nothing in a single reading can tell that apart from a window that is merely
    idle-and-about-to-open, so we do not try to infer it — without this, `idle` never resolves and
    the bounded bootstrap (see CLAUDE_BOOTSTRAP_RETRY_S) retries once an hour, forever, while
    `claude` stays permanently unavailable even though the session window it actually reports is
    healthy. Read live from the env, like the other operator dials (e.g. roadmap_only), so a loop
    child inherits it. Off by default: the weekly window is read and gates normally."""
    return os.environ.get("EPSILONERIDANI_CLAUDE_NO_WEEKLY_CAP") == "1"


# --- Gemini / Antigravity credential renewal ---------------------------------------------------
# The Antigravity access token lasts an hour, and only `agy` renews it — as a side effect of running.
# A worker that sits paced for longer than that finds the token expired, the usage read returns 401,
# and without renewal the pacer then refuses the very rounds that would have renewed it. So a caller
# about to run something (renew=True: the loop, never `status`) asks `agy` to renew it: `agy models`
# is the cheapest call that does (it lists models, generates nothing). The token's refresh token is
# Google's, which is reusable rather than single-use, so unlike the Claude rotation this cannot log
# out another holder of the same file and is on by default; $EPSILONERIDANI_GEMINI_NO_RENEW=1 turns
# it off. Attempts are rate-limited by a marker in the quota
# cache so a login that can no longer be renewed costs one `agy` run per interval, not one per poll.
GEMINI_RENEW_RETRY_S = 600
GEMINI_RENEW_SKEW_S = 120  # renew this close to the stored expiry rather than waiting for the 401
GEMINI_RENEW_TIMEOUT_S = 90


def _gemini_no_renew() -> bool:
    """Whether the operator has turned Antigravity token renewal off (read live, like the other dials)."""
    return os.environ.get("EPSILONERIDANI_GEMINI_NO_RENEW") == "1"


def _parse_rfc3339(value: object) -> float | None:
    """An RFC 3339 timestamp as epoch seconds, or None. Go writes up to nine fractional digits
    (`2026-10-02T10:00:53.766296895-05:00`), which datetime.fromisoformat rejects before 3.11's
    widened parser and truncates inconsistently after, so the fraction is cut to microseconds first."""
    if not isinstance(value, str) or not value:
        return None
    s = value.strip().replace("Z", "+00:00")
    head, dot, rest = s.partition(".")
    if dot:
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        s = f"{head}.{rest[:i][:6].ljust(6, '0')}{rest[i:]}"
    try:
        from datetime import datetime

        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.timestamp() if dt.tzinfo is not None else None


# --- pacing curve --------------------------------------------------------------------------------
# The pacer decides a window is "under pace" while used% stays under a BUDGET that grows with elapsed
# time. The operator supplies that budget as piecewise-linear "time%:budget%" control points via
# $EPSILONERIDANI_PACE / --pace, e.g. "0:10,50:70,90:90": allow 10% immediately, ramp to 70% by the halfway
# mark and 90% by 90% of the window, then (unspecified time 100 defaults to budget 100) ramp to the full
# quota by the deadline. Budget is a % of quota and MAY exceed 100 (a value >=100 means "no cap" — used%
# can't exceed 100 anyway). This shapes only the soft PACE; a window at 100% used is still 'exhausted',
# and missing/limit-reached data still fail-closed, both independent of the curve.
#
# The default (nothing set) is "60:40": spend at two thirds of clock rate through the first 60% of a
# window, then ramp to the full quota by the reset. It holds usage below the identity line at every
# point, so a window that would otherwise burn out early keeps a reserve for the work that arrives late
# in the window, while still permitting the whole quota before the window rolls.
# The older default, the identity line used% < elapsed%, is still one spec away: `--pace 0:0,100:100`.
_DEFAULT_PACE = [(0.0, 0.0), (60.0, 40.0), (100.0, 100.0)]

_PACE_CACHE: dict[str, list[tuple[float, float]]] = {}


def parse_pace_curve(spec: str | None) -> list[tuple[float, float]]:
    """Parse "t:b,t:b,..." into sorted (time%, budget%) control points, filling the endpoints the
    operator omits: time 0 -> budget 0, time 100 -> budget 100 (full quota by the deadline). An empty /
    None spec is _DEFAULT_PACE. Raises ValueError on a malformed spec so the CLI can reject it up
    front."""
    pts: dict[float, float] = {}
    for tok in (t.strip() for t in (spec or "").split(",")):
        if not tok:
            continue
        if ":" not in tok:
            raise ValueError(f"pace point {tok!r} is not in 'time:budget' form (e.g. 50:70)")
        ts, bs = tok.split(":", 1)
        try:
            t, b = float(ts), float(bs)
        except ValueError as e:
            raise ValueError(f"pace point {tok!r} has a non-numeric value") from e
        if not math.isfinite(t) or not math.isfinite(b):  # float() accepts nan/inf/1e999 — reject them
            raise ValueError(f"pace point {tok!r} has a non-finite value")
        if not 0 <= t <= 100:
            raise ValueError(f"pace time {t} is outside 0..100 in {tok!r}")
        if b < 0:
            raise ValueError(f"pace budget {b} must be >= 0 in {tok!r}")
        if t in pts and pts[t] != b:
            raise ValueError(f"pace time {t} given twice with different budgets ({pts[t]} and {b})")
        pts[t] = b
    if not pts:
        # No usable points: a blank/whitespace spec means "unset" (the default curve); a spec with real
        # structure that parsed to nothing (e.g. "," or ",,") is a typo, not a request for the default —
        # reject it loudly.
        if (spec or "").strip():
            raise ValueError(f"no pace points in {spec!r} (want time:budget, e.g. 0:10,50:70)")
        return list(_DEFAULT_PACE)
    pts.setdefault(0.0, 0.0)
    pts.setdefault(100.0, 100.0)
    return sorted(pts.items())


def pace_curve() -> list[tuple[float, float]]:
    """The active pacing curve from $EPSILONERIDANI_PACE (read live so --pace / the TUI and loop children all
    see it; parse cached per raw spec).

    A malformed spec cannot reach here through a sanctioned path: the CLI rejects $EPSILONERIDANI_PACE for every
    subcommand and --pace in cmd_work, and a worker's `pace` from workers.toml arrives as --pace. This
    fallback is the last-resort guard for a path that outlives or bypasses that validation, and it
    substitutes the DEFAULT curve — stricter than the identity line the pacer used to fall back on, but
    not provably stricter than whatever the operator was reaching for. That is the trade: pace on a known
    curve rather than crash the pacer, and let validation stay the thing that catches typos."""
    raw = os.environ.get("EPSILONERIDANI_PACE", "") or ""
    if raw not in _PACE_CACHE:
        try:
            _PACE_CACHE[raw] = parse_pace_curve(raw)
        except ValueError:
            _PACE_CACHE[raw] = list(_DEFAULT_PACE)
    return _PACE_CACHE[raw]


def pace_budget(curve: list[tuple[float, float]], elapsed: float) -> float:
    """The max allowed used% at this elapsed%, linearly interpolated over `curve` (sorted, spanning
    time 0..100)."""
    e = max(0.0, min(100.0, elapsed))
    prev_t, prev_b = curve[0]
    for t, b in curve:
        if e <= t:
            return b if t == prev_t else prev_b + (e - prev_t) / (t - prev_t) * (b - prev_b)
        prev_t, prev_b = t, b
    return curve[-1][1]


def pace_recovery(curve: list[tuple[float, float]], used: float, elapsed: float) -> tuple[float, float] | None:
    """The first stretch at or after `elapsed` where the budget stands above `used` — the window in which
    a window stuck at/over the pace line is free again, given that nothing else spends. Returned as
    (start, end) in elapsed%, or None when the budget never gets there at all, which is the honest answer
    for a flat or falling curve: only the reset frees that window.

        60:40, used 30, elapsed 20 → (45, 100)   (the budget passes 30% at 45% elapsed, and stays past it)
        60:40, used 30, elapsed 50 → (50, 100)   (already above: from the current instant)
        0:50,100:50, used 60, ...  → None        (a flat 50% budget never reaches 60% used)
        0:0,50:50,51:0, used 40    → (40, 50.2)  (a curve that gives budget back, briefly)

    `start` is the EQUALITY point, and equality is still a block (`under-pace` means strictly under), so a
    caller must wait until strictly inside (start, end) — a fixed delay past `start` would step over a
    short stretch entirely. See _pace_free_at."""
    e0 = max(0.0, min(100.0, elapsed))
    start = e0 if pace_budget(curve, e0) > used else None
    if start is None:
        prev_t, prev_b = curve[0]
        for t, b in curve:
            if t > e0 and b > used:
                # The first segment ending above `used`. The budget at e0 is at or below it, so this
                # segment rises through it; interpolate the crossing and never report a moment already
                # past. A segment that somehow does not rise cannot be solved, so take its end, where the
                # budget is above `used` by inspection.
                span, rise = t - prev_t, b - prev_b
                start = t if span <= 0 or rise <= 0 else max(prev_t + (used - prev_b) / rise * span, e0)
                break
            prev_t, prev_b = t, b
    if start is None:
        return None
    # Where it drops back: the first segment after `start` ENDING at or below `used`. That segment must
    # fall (it began above `used`, or `start` would be inside it), so the crossing solves the same way.
    prev_t, prev_b = curve[0]
    for t, b in curve:
        if t > start and b <= used:
            span, fall = t - prev_t, prev_b - b
            end = t if span <= 0 or fall <= 0 else prev_t + (prev_b - used) / fall * span
            return start, max(end, start)
        prev_t, prev_b = t, b
    return start, 100.0


def pace_zero_plateau(curve: list[tuple[float, float]]) -> float:
    """τ₀ = sup{t : the budget is 0 across the whole of [0, t]} — how long a fresh window stays
    completely unspendable under this curve. 0 means the budget is positive at (or immediately after)
    the start of a window.

        0:0,100:100     → 0    (budget rises the instant the window opens)
        0:10,100:100    → 0    (10% allowed immediately)
        0:0,90:0,100:95 → 90   (nothing may be spent until 90% of the window has elapsed)

    This is what decides whether a just-reset window may be INITIALIZED: a bootstrap request spends,
    and the operator's curve may say that a window this fresh has no budget at all. See
    _idle_init_block — with τ₀ > 0 we cannot even wait it out, because an uninitialized window has no
    reset clock to measure elapsed time against."""
    plateau = 0.0
    for t, b in curve:
        if b != 0:
            break
        plateau = t
    return plateau


# How far past the crossing a pace-blocked window is worth waking for. pace_recovery reports the moment
# the budget REACHES current usage, and equality is still a block (`under-pace` is strict), so waking
# exactly there would find the window still held; the reset clock the elapsed% is derived from can also
# be a few seconds stale. This is the allowance for both. It delays the wake by up to three minutes,
# which is nothing against the multi-hour wait it replaces — but it is a clock-skew allowance, NOT a
# quota margin: the headroom it buys depends on the curve's local slope (on a weekly window it is a
# fraction of a budget point). What makes the wake worth taking is the forced re-read that follows it.
# _pace_free_at shortens it rather than overshooting a brief stretch of budget.
PACE_EASE_S = 180


def _idle_init_block(curve: list[tuple[float, float]] | None = None) -> str | None:
    """None when the pace curve permits initializing an idle window right now; otherwise the reason it
    does not, phrased for the status line.

    An idle window is interpreted for PACING as the synthetic reading used=0 at elapsed=0. If the budget
    there is positive (or becomes positive immediately after 0) a bootstrap request is within the
    operator's policy. If the curve holds the budget at 0 for a stretch (τ₀ > 0), spending anything on
    this window is against that policy, and EpsilonEridani cannot wait the plateau out either: the window has
    not opened, so there is no clock saying when τ₀% of it will have elapsed. It stays blocked until
    something else initializes the window, the operator changes the curve, or real telemetry appears.
    We do NOT quietly initialize the window to manufacture a clock."""
    tau0 = pace_zero_plateau(pace_curve() if curve is None else curve)
    if tau0 <= 0:
        return None
    return f"pace budget stays 0% through {tau0:g}% of the window"


# --- the raw epistemic state of one quota window -------------------------------------------------
# Read what the endpoint actually said about a window BEFORE any pacing, and keep WHY it is unusable.
# The four states are exhaustive and deliberately not collapsible into each other:
#
#   active     a finite usage% AND a valid, not-yet-elapsed reset clock. The ONLY state that paces.
#   idle       a RECOGNIZED post-reset representation: the window rolled and nothing has opened the
#              next cycle yet (Anthropic reports the window as null, or with an explicit null usage /
#              null reset, in the gap). Never grants availability — it authorizes at most ONE bounded
#              bootstrap request (see _claude_bootstrap_request).
#   absent     the payload carries no record for this window at all (schema drift, a truncated body).
#   malformed  a record exists but is contradictory, non-finite, invalid, or unrecognized.
#
# `absent` and `malformed` FAIL CLOSED: an unreadable hard quota constraint is not the same thing as
# no constraint, so a window we cannot read must never be dropped from the gating set. Only `active`
# reaches the pacing curve.
STATE_ACTIVE = "active"

STATE_IDLE = "idle"

STATE_ABSENT = "absent"

STATE_MALFORMED = "malformed"

# --- pacing statuses ------------------------------------------------------------------------------
# `under-pace` means POSITIVE HEADROOM — strictly under the budget — and nothing else. It is the only
# status that may start a new request. Sitting exactly ON the budget is its own status: a request costs
# something, so used == budget has no room for it, and collapsing the two let a 0% budget authorize
# spending at 0% used (every window at elapsed 0 under the default curve).
STATUS_UNDER_PACE = "under-pace"

STATUS_AT_BUDGET = "at-budget"

STATUS_OVER_PACE = "over-pace"

STATUS_EXHAUSTED = "exhausted"

# Soft = real quota remains and only the burn-pace throttle is holding us; this is what --ignore-quota
# may override. Hard = fail-closed: exhausted, or a window we cannot read / cannot legitimately spend
# against. `unknown` is the generic fail-closed status the codex reader still emits.
SOFT_STATUSES = (STATUS_AT_BUDGET, STATUS_OVER_PACE)

HARD_STATUSES = (STATUS_EXHAUSTED, STATE_IDLE, STATE_ABSENT, STATE_MALFORMED, "unknown")

# How a single JSON field read: omitted, explicitly null, a usable value, or garbage. Collapsing these
# is what let an invalid reset timestamp read the same as an explicit null (⇒ "fresh window").
_F_MISSING, _F_NULL, _F_VALUE, _F_BAD = "missing", "null", "value", "bad"

_ABSENT_REC = object()  # sentinel: this representation has no record for the window at all

_FLAT_KEY = {"session": "five_hour", "weekly": "seven_day"}

_WINDOW_S = {"session": SESSION_WINDOW_S, "weekly": WEEK_WINDOW_S}


@dataclass
class Reading:
    """One Claude quota window as the endpoint reported it, before pacing. `used`/`resets_at` are only
    meaningful when state is `active`; `detail` names the offending condition for the other states and
    `source` says which representation it came from (`limits` or the flat key)."""

    window: str  # session | weekly
    state: str  # active | idle | absent | malformed
    used: float | None = None  # percent 0..100
    resets_at: float | None = None  # epoch seconds
    detail: str | None = None
    source: str | None = None


@dataclass
class Window:
    name: str
    used: float | None  # percent 0..100 (None = unknown)
    elapsed: float | None  # percent 0..100 (None = unknown)
    resets_at: float | None  # epoch seconds
    status: str  # under-pace | over-pace | exhausted | idle | absent | malformed | unknown
    budget: float | None = None  # pace budget (max allowed used%) at this window's elapsed%, if computed
    detail: str | None = None  # why a non-pacing status happened, phrased to follow the window name


@dataclass
class Provider:
    name: str  # codex | claude
    available: bool  # all windows under pace (and a usable model)
    model: str | None  # gpt-5 | opus | None
    windows: list[Window] = field(default_factory=list)
    error: str | None = None
    next_eligible: float | None = None  # epoch when a blocking window should free (a pace-blocked one
    # against the curve, an exhausted one at its reset); see Quota._next_eligible
    retry_after: float | None = None  # seconds the endpoint asked us to back off (HTTP 429); NOT a
    # quota reset — must not be classified as exhausted/next_eligible
    # The launch-stage bootstrap decision, computed PURELY (see Quota._claude_provider). True only when
    # the sole thing between this provider and a launch is one or more recognized idle windows that the
    # operator's pace curve permits initializing, with every other window active and holding headroom.
    # Nothing acts on it except the explicit launch-stage call; reads never spend.
    bootstrap_eligible: bool = False
    pending_bootstrap: list[str] = field(default_factory=list)  # the idle windows a bootstrap would open


def _finite_num(x: object) -> bool:
    """A usable numeric percentage: a real int/float that isn't a bool and isn't NaN/inf. The usage
    endpoints are reverse-engineered JSON (whose decoder even accepts NaN/Infinity), so anything else is
    treated as missing telemetry — fail-closed — rather than clamped into a spurious value."""
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:  # an int too large for a float (JSON integers are unbounded)
        return False


def _classify_window(
    name: str, used: float | None, elapsed: float | None, resets_at: float | None, limit_reached: bool
) -> Window:
    # Fail CLOSED on missing OR garbage data. These endpoints are reverse-engineered: a schema drift that
    # drops `used`/the reset clock, or hands us a non-number / NaN / inf, must read as 'unknown' (⇒
    # provider unavailable), NEVER as fresh / under-pace, so it can't silently unlock spending. A hard
    # limit_reached still exhausts regardless of the elapsed value. Clamp valid percentages to [0,100].
    e = max(0.0, min(100.0, elapsed)) if _finite_num(elapsed) else None
    if limit_reached:
        return Window(name, used, e, resets_at, STATUS_EXHAUSTED)
    if not _finite_num(used) or e is None:
        return Window(name, used, e, resets_at, "unknown")
    u = max(0.0, min(100.0, used))
    thr = pace_budget(pace_curve(), e)  # max allowed used% at this elapsed%, per the operator's curve
    # Strictly under the budget = headroom for another request. Exactly AT it is not: the next request
    # costs something, so starting one would put us over. (Equality is not an edge case — the default
    # curve's budget is 0 at elapsed 0, so a fresh window sits exactly on its budget.)
    if u >= 100:
        st = STATUS_EXHAUSTED
    elif u < thr:
        st = STATUS_UNDER_PACE
    elif u == thr:
        st = STATUS_AT_BUDGET
    else:
        st = STATUS_OVER_PACE
    return Window(name, used, e, resets_at, st, thr)


def _pace_free_at(window: Window, now: float) -> float | None:
    """When a window held by the PACE line should have budget again, as an epoch — or None when nothing
    but the reset will free it (a flat or falling curve, or a window we cannot measure).

    Elapsed% converts back to wall clock at the rate the window's own reset clock implies, so a codex
    window of whatever length its payload reports reads the same way as a Claude one."""
    if window.used is None or window.elapsed is None or window.resets_at is None:
        return None
    left, remaining = window.resets_at - now, 100.0 - window.elapsed
    if left <= 0 or remaining <= 0:  # rolling over right now; the reset is the answer
        return None
    free = pace_recovery(pace_curve(), window.used, window.elapsed)
    if free is None:
        return None
    start, end = free
    per_pct = left / remaining  # seconds of wall clock per elapsed%
    # Ease past the equality, but stay INSIDE the stretch that has budget: a curve may hand back only a
    # brief one, and a fixed three minutes would step over it and wait for the reset instead.
    ease = min(PACE_EASE_S, (end - start) * per_pct / 2)
    # That bound also keeps the answer inside the window: the stretch ends at 100% elapsed at the latest,
    # so easing to its midpoint cannot reach the reset. The min() is belt and braces.
    return min(now + (start - window.elapsed) * per_pct + ease, window.resets_at)


def _parse_iso(s: object) -> float | None:
    """An ISO-8601 timestamp as epoch seconds, or None when it is not one. Callers must NOT read None
    as "no timestamp" — see _reset_kind, which keeps 'absent', 'explicitly null' and 'unparseable'
    apart, because a null reset clock is a reset window and garbage is telemetry we cannot read."""
    if not isinstance(s, str) or not s:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


# --- Claude usage records: parse ONE window, from ONE representation ------------------------------
def _field(rec: dict, *names: str) -> tuple[bool, object]:
    """(present, raw) for the first of `names` the record actually carries. An OMITTED field and one
    explicitly set to null are different statements and must stay distinguishable."""
    for n in names:
        if n in rec:
            return True, rec[n]
    return False, None


def _usage_kind(rec: dict) -> tuple[str, float | None]:
    """Classify a record's usage percentage: missing / explicitly null / a usable value / garbage.
    Non-numeric, boolean, NaN/inf and negative values are `bad` — never silently a zero, which is the
    single most permissive reading there is."""
    present, raw = _field(rec, "percent", "utilization")
    if not present:
        return _F_MISSING, None
    if raw is None:
        return _F_NULL, None
    if not _finite_num(raw) or raw < 0:
        return _F_BAD, None
    return _F_VALUE, float(raw)


def _reset_kind(rec: dict) -> tuple[str, float | None]:
    """Classify a record's reset clock: missing / explicitly null / a parsed epoch / invalid. An
    unparseable or wrongly-typed timestamp must not collapse into the same value as an explicit null:
    null is the endpoint saying "no window open" (idle), garbage is a clock we cannot read (malformed
    ⇒ fail closed). Both used to parse to None and read as a fresh window."""
    present, raw = _field(rec, "resets_at")
    if not present:
        return _F_MISSING, None
    if raw is None:
        return _F_NULL, None
    ts = _parse_iso(raw)
    return (_F_VALUE, ts) if ts is not None else (_F_BAD, None)


def _claude_record_state(rec: dict, now: float, window_s: float) -> tuple[str, str | None, float | None, float | None]:
    """(state, detail, used, resets_at) for one PRESENT window record, over the two 4-valued fields:

        usage \\ reset | value              | null    | missing   | invalid
        --------------+--------------------+---------+-----------+----------
        value         | active (or idle if | 0: idle | 0: idle   | malformed
                      | the clock elapsed) | >0: mal | >0: mal   |
        null          | malformed          | idle    | idle      | malformed
        missing       | malformed          | idle    | malformed | malformed
        invalid       | malformed          | malform | malformed | malformed

    The shape of the table is one rule: `idle` needs an EXPLICIT statement that the window is not open
    (a null field, or a zero usage with no clock) and nothing contradicting it. A record that simply
    says nothing at all (both fields omitted) is unrecognized, not idle — schema drift must not be able
    to delete a hard quota constraint by dropping fields. A usage figure with no clock (>0%) and a live
    clock with no usage figure are both contradictions: real spend we cannot pace against."""
    uk, used = _usage_kind(rec)
    rk, resets = _reset_kind(rec)
    if uk == _F_BAD:
        return STATE_MALFORMED, "usage figure is not a usable percentage", None, resets
    if rk == _F_BAD:
        return STATE_MALFORMED, "reset timestamp invalid", used, None
    if rk == _F_VALUE:
        if uk != _F_VALUE:
            why = "usage figure missing" if uk == _F_MISSING else "usage figure reported as null"
            return STATE_MALFORMED, f"{why} with a live reset clock", None, resets
        if resets < now - CLAUDE_RESET_SKEW_S:
            # The clock itself says this window already ended; its usage% describes the PREVIOUS cycle,
            # so pacing on it would be wrong in both directions. Treat it as the post-reset gap.
            return STATE_IDLE, "reset clock already elapsed", used, resets
        if resets - now > window_s + CLAUDE_RESET_SKEW_S:
            # A clock further out than the window is long cannot describe this window. Parsing is not
            # validation: a sentinel far-future timestamp would otherwise clamp elapsed to 0 and pace as
            # if the window had just opened, on a number we know is wrong. Fail closed instead.
            return STATE_MALFORMED, f"reset timestamp implausible ({_hours(resets - now)} away)", None, None
        return STATE_ACTIVE, None, used, resets
    # No reset clock stated at all (explicitly null, or omitted).
    if uk == _F_VALUE:
        if used > 0:
            return STATE_MALFORMED, f"usage {used:g}% reported with no reset clock", used, None
        return STATE_IDLE, None, used, None
    if _F_NULL in (uk, rk):
        return STATE_IDLE, None, None, None
    return STATE_MALFORMED, "record carries neither a usage figure nor a reset clock", None, None


def _hours(seconds: float) -> str:
    """A reset distance, phrased for an operator: hours under a day, else days."""
    return f"{seconds / 3600:.0f}h" if abs(seconds) < 48 * 3600 else f"{seconds / 86400:.0f}d"


def _claude_reading(window: str, source: str, rec: object, now: float) -> Reading:
    """One window, read out of ONE representation. The record itself has three shapes before its
    fields matter: missing entirely (absent — fail closed), an explicit JSON null (a positive "this
    window is not open" ⇒ idle), or a value that had better be an object."""
    if rec is _ABSENT_REC:
        return Reading(window, STATE_ABSENT, detail="limit missing from usage response", source=source)
    if rec is None:
        return Reading(window, STATE_IDLE, source=source)
    if not isinstance(rec, dict):
        return Reading(window, STATE_MALFORMED, detail=f"record is not an object ({source})", source=source)
    state, detail, used, resets = _claude_record_state(rec, now, _WINDOW_S[window])
    if detail and state == STATE_MALFORMED:
        detail = f"{detail} ({source})"
    return Reading(window, state, used, resets, detail, source)


def _claude_weekly_scope() -> str | None:
    """The model-scoped weekly cap this worker paces against instead of the overall weekly, or None.

    $EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE names it by the `limits` entry's `scope.model.display_name` or
    `scope.model.id`, case-insensitively (e.g. "Fable"). For a worker whose authoring model carries its
    own weekly budget on top of the overall one (set EPSILONERIDANI_AUTHORING_CLAUDE_MODEL to match):
    paced on the overall weekly, it would be held by spend on the other models. Read live from the env,
    like the other operator dials. Unset (the default): the overall weekly, as always."""
    v = (os.environ.get("EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE") or "").strip()
    return v.lower() or None


def _claude_scope_matches(lim: dict, want: str) -> bool:
    """Whether one `limits` entry is the model-scoped cap named `want` (already lower-cased)."""
    scope = lim.get("scope")
    model = scope.get("model") if isinstance(scope, dict) else None
    if not isinstance(model, dict):
        return False
    return any(str(model.get(k) or "").strip().lower() == want for k in ("display_name", "id"))


def _claude_limits_record(payload: dict, window: str) -> object:
    """This window's entry in the structured `limits` array, or _ABSENT_REC. Each entry carries a
    `group`/`kind` (session | weekly_all | weekly_scoped), a `percent`, a `resets_at` and a `scope`
    that is non-null for the per-model weekly caps. Those are skipped, unless
    $EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE names one: then that cap IS the weekly window, and the unscoped
    overall weekly is skipped instead (see _claude_weekly_scope). Looked up PER WINDOW: an array that carries only the weekly must not cost us the weekly
    just because the session entry is missing."""
    limits = payload.get("limits")
    if not isinstance(limits, list):
        return _ABSENT_REC
    for lim in limits:
        if not isinstance(lim, dict):
            continue
        group = str(lim.get("group") or lim.get("kind") or "")
        if window == "session" and group == "session":
            return lim
        if window == "weekly" and group.startswith("weekly"):
            want = _claude_weekly_scope()
            if want is None and not lim.get("scope"):
                return lim  # the unscoped overall weekly (weekly_all); model-scoped caps are skipped
            if want is not None and _claude_scope_matches(lim, want):
                return lim  # the operator-named model-scoped weekly (weekly_scoped)
    return _ABSENT_REC


def _claude_flat_record(payload: dict, window: str) -> object:
    """This window's legacy flat record (`five_hour` / `seven_day`), or _ABSENT_REC when the key is not
    in the payload at all. A key present with a null value is NOT absent — it is a record."""
    key = _FLAT_KEY[window]
    return payload[key] if key in payload else _ABSENT_REC


def _claude_window_reading(payload: dict, window: str, now: float | None = None) -> Reading:
    """The reading for ONE window, judged independently of the other.

    SOURCE PRECEDENCE — the structured `limits` array is AUTHORITATIVE per window: if it carries a
    record for this window, that record decides the state, including idle and malformed, and the legacy
    flat key is not consulted. Only when `limits` has no record for this window (or is absent / not a
    list) do we fall back to the flat key.

    Letting a healthy-looking flat record outvote a present-but-broken `limits` record would be exactly
    the failure this whole model exists to prevent: the newer representation is what the provider is
    actually reporting, and "the legacy field still looks fine" is not evidence that a malformed current
    record is safe to ignore. The two windows resolve their source separately: the session's record
    being absent from `limits` says nothing about the weekly's."""
    now = time.time() if now is None else now
    rec = _claude_limits_record(payload, window)
    if rec is not _ABSENT_REC:
        return _claude_reading(window, "limits", rec, now)
    if window == "weekly" and _claude_weekly_scope() is not None:
        # The flat seven_day is the OVERALL weekly, not the named scope: falling back to it would pace
        # the scoped worker on the wrong budget. No record for the scope is a missing limit — fail closed.
        return _claude_reading(window, "limits", _ABSENT_REC, now)
    return _claude_reading(window, _FLAT_KEY[window], _claude_flat_record(payload, window), now)


def _claude_payload_problem(payload: object) -> str | None:
    """None when this is a usage response we can even begin to read — a JSON object — else why not.
    A truthy list/string/number is not an object: reading it would raise, and an exception in the pacer
    is not a quota verdict. Applied to fresh responses AND to anything we load from cache."""
    if isinstance(payload, dict):
        return None
    return f"claude usage response is not a JSON object (got {type(payload).__name__})"


def _claude_unauthorized(prov: Provider) -> bool:
    """Whether this verdict is the usage endpoint refusing our credential, as opposed to any of the
    other ways a read fails. Only this one is worth answering with a credential rotation."""
    return bool(prov.error and prov.error.startswith("claude usage HTTP 401"))


def _endpoint_unreadable(prov: Provider) -> bool:
    """Whether this verdict says only that the usage endpoint could not vouch for anything right now:
    rate-limited (429), or a cached reading too old to authorize a launch (CLAUDE_STALE_GATE_S). These
    are the cases a fresh spend-journal reading may answer instead. Anything else (a credential the
    endpoint refused, a malformed or over-pace reading) stands."""
    err = prov.error or ""
    return err.startswith("claude usage HTTP 429") or (
        err.startswith("claude usage reading is ") and "could not be refreshed" in err
    )


def _claude_readings(payload: dict, now: float | None = None) -> list[Reading]:
    """The session and the overall (unscoped) weekly, each read on its own. These two gate the
    worker's opus; the per-model weekly caps do not, unless $EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE names
    one to stand in for the overall weekly. $EPSILONERIDANI_CLAUDE_NO_WEEKLY_CAP drops the
    weekly window entirely rather than reading it — see _claude_no_weekly_cap."""
    now = time.time() if now is None else now
    if not isinstance(payload, dict):  # never .get() on a non-object; callers treat both as hard blocks
        payload = {}
    windows = ("session",) if _claude_no_weekly_cap() else ("session", "weekly")
    return [_claude_window_reading(payload, w, now) for w in windows]


def _claude_valid_until(readings: list[Reading]) -> float | None:
    """The instant a payload stops describing reality — the EARLIEST reset clock among its windows —
    or None when the payload is not fully resolved (any window not `active`).

    This is the whole cache rule: a response may be reused only while it is both fully and safely
    interpretable AND the wall clock has not yet passed a reset it represents. A fixed TTL alone let a
    complete response survive across its own 5-hour reset, after which the worker paced the NEW window
    against the OLD window's usage; and an idle/absent/malformed payload must never be pinned at all,
    because re-reading it is the only thing that can resolve it."""
    if any(r.state != STATE_ACTIVE or r.resets_at is None for r in readings):
        return None
    return min(r.resets_at for r in readings)


def _codex_clocks(w: object) -> tuple[float, float] | None:
    """(window_length, seconds_remaining) for one codex window, or None when what it reports cannot be a
    clock we may pace against.

    Both numbers must be real and finite (`isinstance(x, int)` alone would accept `true`, which JSON
    allows and which would sail through the arithmetic below as 1), and the remainder must lie in
    (0, limit]. `ra == limit` is a window that just opened, which the endpoint does report. `ra == 0` is
    NOT a live window: it says this one is rolling over as we read it, and it computes to 100% elapsed,
    where the budget is the whole quota — so every usage figure short of 100 would read as `under-pace`
    on a window a request would no longer land in. A window failing this reads as `unknown`, which is
    fail-closed, rather than as an elapsed fraction computed from a clock we cannot place."""
    if not isinstance(w, dict):
        return None
    lim, ra = w.get("limit_window_seconds"), w.get("reset_after_seconds")
    if not _finite_num(lim) or not _finite_num(ra) or lim <= 0 or not 0 < ra <= lim:
        return None
    return float(lim), float(ra)


def _codex_valid_until(payload: dict, observed_at: float) -> float | None:
    """The same rule for codex, read off the raw payload: the earliest reset among the windows it
    reports, or None when any present window does not say when it rolls.

    Codex states a window as `reset_after_seconds` REMAINING rather than an absolute clock, which is
    exactly why the entry needs an expiry: nothing in the payload itself goes stale, so without this a
    cached response would keep describing a live window long after that window had rolled, pacing the new
    one against the old one's usage."""
    rl = payload.get("rate_limit")
    if not isinstance(rl, dict):
        return None
    resets = []
    for key in ("primary_window", "secondary_window"):
        w = rl.get(key)
        if w is None:  # not applicable to this account — see _codex_from_payload
            continue
        clocks = _codex_clocks(w)
        if clocks is None:
            return None  # a window we cannot place in time; do not pin the payload at all
        resets.append(observed_at + clocks[1])
    return min(resets) if resets else None


def _idle_phrase(r: Reading) -> str:
    """The default account of an idle window: it reset, and nothing has opened the next cycle yet —
    plus, when the operator's pace curve is what forbids initializing it, that reason instead of the
    raw telemetry note. An operator seeing this needs to know whether EpsilonEridani is waiting on the
    provider or on their own curve."""
    blocked = _idle_init_block()
    why = blocked or r.detail
    return "window reset; awaiting initialization" + (f" ({why})" if why else "")


def _window_from_reading(r: Reading, note: str | None = None, now: float | None = None) -> Window:
    """Apply pacing to an `active` reading; carry every other state through verbatim so the caller can
    say what actually happened instead of a generic "usage unknown". Elapsed is derived from the fixed
    window length, since the endpoint gives a reset clock rather than an elapsed fraction.

    `now` is the instant the usage figure describes, which for a CACHED payload is when it was fetched,
    not the present — see _claude_pass."""
    if r.state == STATE_ACTIVE:
        window_s = _WINDOW_S[r.window]
        elapsed = (window_s - (r.resets_at - (time.time() if now is None else now))) / window_s * 100
        return _classify_window(r.window, r.used, elapsed, r.resets_at, False)
    detail = note or (_idle_phrase(r) if r.state == STATE_IDLE else r.detail)
    # An idle window is interpreted for PACING as the synthetic reading used=0 at elapsed=0 — recorded
    # on the Window so the status output and the bootstrap policy agree about what budget applies. The
    # STATE stays `idle`: this is a policy interpretation, not telemetry we were given.
    budget = pace_budget(pace_curve(), 0.0) if r.state == STATE_IDLE else None
    return Window(r.window, r.used, 0.0 if r.state == STATE_IDLE else None, r.resets_at, r.state, budget, detail)


def _tail_detail(out: str | None, limit: int = 120) -> str:
    """The last non-empty line of a subprocess's output, trimmed to one short single-line clause — the
    status line is one line, and an agent CLI's failure output is not."""
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    tail = lines[-1]
    return ": " + (tail if len(tail) <= limit else tail[: limit - 1] + "…")


def _http_get_json(url: str, headers: dict, timeout: int = 15) -> tuple[int, dict, float | None]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode()), None
    except urllib.error.HTTPError as e:
        return e.code, {}, _parse_retry_after(e.headers.get("Retry-After"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
        raise GitHubError(f"usage fetch failed: {e}") from e


def _http_post_json(url: str, headers: dict, data: bytes = b"{}", timeout: int = 15) -> tuple[int, dict, float | None]:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode()), None
    except urllib.error.HTTPError as e:
        return e.code, {}, _parse_retry_after(e.headers.get("Retry-After"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
        raise GitHubError(f"usage fetch failed: {e}") from e


def _read_json_file(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _safe_exists(path: Path) -> bool:
    """Path.exists() that never raises. A permission-denied probe (EPERM/EACCES — e.g. a sandbox or
    macOS data protection that walls off ~/.codex or ~/.claude) degrades to False instead of crashing,
    matching how _read_json_file swallows OSError. Use it to probe credential/config paths under the
    operator's home, whose permissions we don't control."""
    try:
        return path.exists()
    except OSError:
        return False


def _claude_keychain_attempts() -> list[list[str]]:
    """The `security` reads that locate Claude Code's Keychain item: service "Claude Code-credentials"
    keyed by the login user, then a service-only fallback for older CLI builds that stored it without an
    account (https://github.com/anthropics/claude-code/issues/9403)."""
    service = "Claude Code-credentials"
    user = os.environ.get("USER") or ""
    attempts = []
    if user:
        attempts.append(["security", "find-generic-password", "-s", service, "-a", user, "-w"])
    attempts.append(["security", "find-generic-password", "-s", service, "-w"])
    return attempts


def _claude_keychain_creds() -> dict | None:
    """macOS only: read Claude Code's OAuth blob from the login Keychain, where the CLI keeps creds
    instead of <config>/.credentials.json. Returns the same {"claudeAiOauth": {…}} dict as the file,
    or None when absent / locked / malformed.

    READ-ONLY on purpose — never writes the Keychain. The Keychain is one per-login-user store shared
    with the operator's interactive claude, and its single-use OAuth refresh token rotates on refresh.
    If the pacer refreshed and wrote it back, it would rotate the token out from under the operator's
    claude and log it out. So on token expiry the pacer just reports Claude unavailable for the cycle;
    the spawned claude refreshes the Keychain on its own runs.

    The item's service name is "Claude Code-credentials" with the login user as the account; older CLI
    builds stored it without an account, so fall back to a service-only search
    (https://github.com/anthropics/claude-code/issues/9403)."""
    for cmd in _claude_keychain_attempts():
        try:
            # Bound the read: an unattended GUI ACL prompt would otherwise block the pacer indefinitely
            # (headless/SSH returns 36 right away instead). On timeout, treat Claude as unavailable.
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        except OSError:
            return None
        except subprocess.TimeoutExpired:
            log(
                "claude creds: reading the login Keychain timed out (a Keychain access prompt may be "
                "waiting unanswered); grant access once, or run `security unlock-keychain`. Treating "
                "Claude as unavailable."
            )
            return None
        if p.returncode == 0:
            try:
                return json.loads(p.stdout.strip())
            except json.JSONDecodeError:
                return None
        if p.returncode == 36:  # errSecInteractionNotAllowed — Keychain locked (typical under SSH/headless)
            log(
                "claude creds: the login Keychain is locked (errSecInteractionNotAllowed); run "
                "`security unlock-keychain` to let the pacer read them. Treating Claude as unavailable."
            )
            return None
        # else (e.g. 44 = errSecItemNotFound for this service/account) → try the next attempt
    return None


def _claude_keychain_creds_interactive() -> dict | None:
    """macOS only: read the Claude OAuth blob from the login Keychain, INTERACTIVELY. Unlike the pacer's
    read this allows the GUI access prompt (long timeout, not 15s) and, if the Keychain is locked
    (errSecInteractionNotAllowed), runs `security unlock-keychain` once (it prompts for the login
    password on the terminal) and retries. Used to seed the bubble, where the in-container claude can't
    reach the host Keychain and needs a .credentials.json to be staged for it. Returns the
    {"claudeAiOauth": {…}} dict or None."""
    for unlocked in (False, True):
        locked = False
        for cmd in _claude_keychain_attempts():
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                return None
            if p.returncode == 0:
                try:
                    return json.loads(p.stdout.strip())
                except json.JSONDecodeError:
                    return None
            if p.returncode == 36:  # errSecInteractionNotAllowed (Keychain locked)
                locked = True
        if locked and not unlocked:
            log("claude creds: the login Keychain is locked; unlocking it (enter your login password if prompted)…")
            try:
                subprocess.run(["security", "unlock-keychain"], timeout=120)  # interactive (inherits tty)
            except (OSError, subprocess.TimeoutExpired):
                return None
            continue
        return None
    return None


def codex_dir(home: Path) -> Path:
    """Where Codex keeps its config + credentials. $CODEX_HOME wins (the same var codex itself honors);
    else the conventional <home>/.codex. Isolation repoints $CODEX_HOME at the per-worker copy, and on
    macOS that redirect IS the isolation: $HOME stays at the operator's so the login Keychain remains
    reachable, so <home>/.codex would otherwise resolve to the operator's own credential."""
    d = os.environ.get("CODEX_HOME")
    return Path(d) if d else home / ".codex"


def claude_dir(home: Path) -> Path:
    """Where Claude Code keeps its config + credentials. $CLAUDE_CONFIG_DIR wins (the same var Claude
    Code itself honors for a non-default config location, e.g. switching personal/work accounts); else
    the conventional <home>/.claude. Isolation repoints $CLAUDE_CONFIG_DIR at the per-worker copy."""
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(d) if d else home / ".claude"


def claude_creds_source(home: Path) -> Path:
    """The canonical Claude credential location for this home: the operator's real claude dir even
    under an isolated $HOME (isolate_home leaves a .epsiloneridani-creds-source marker)."""
    d = claude_dir(home)
    src = _read_marker(d / ".epsiloneridani-creds-source")
    return Path(src) if src else d


def claude_login_account(home: Path) -> str | None:
    """The account UUID the Claude login for this home belongs to, from Claude Code's .claude.json
    (`oauthAccount.accountUuid`), or None. With $CLAUDE_CONFIG_DIR the file sits inside that dir;
    for the default ~/.claude it sits beside it, as ~/.claude.json."""
    src = claude_creds_source(home)
    candidates = [src / ".claude.json"]
    if src.name == ".claude":
        candidates.append(src.parent / ".claude.json")
    for path in candidates:
        data = _read_json_file(path)
        account = (data or {}).get("oauthAccount")
        uuid = account.get("accountUuid") if isinstance(account, dict) else None
        if isinstance(uuid, str) and uuid.strip():
            return uuid.strip()
    return None


def claude_quota_dir(home: Path) -> Path:
    """Where the workers on one Claude account share their quota state (the usage reading and its lock,
    the bootstrap reservation, the spend journal): the account's directory when the login names its
    account, so separate logins for one account share it; otherwise beside the credential source,
    which only workers mirroring that one login share."""
    account = claude_login_account(home)
    if account:
        return claude_accounts_root() / hashlib.sha256(account.encode()).hexdigest()[:16]
    return claude_creds_source(home) / CLAUDE_QUOTA_DIRNAME


def record_claude_spend(home: Path, entry: dict) -> Path | None:
    """Append one run's spend to its credential source's journal; the path written, or None if it
    could not be. Never raises: the journal is telemetry and must not fail a round."""
    path = claude_spend_journal(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode()
        # One write(2) of a short line to an O_APPEND descriptor, so concurrent workers' lines don't
        # interleave (a text-mode file object may split it into several writes).
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        return None
    return path


def claude_spend_journal(home: Path) -> Path:
    """The spend journal of the Claude account this home's login belongs to."""
    return claude_quota_dir(home) / CLAUDE_SPEND_JOURNAL_FILE


def _journal_wanted() -> tuple[str, ...]:
    """The windows the pacer gates on that the journal's rate-limit headers can describe."""
    return ("session",) if _claude_no_weekly_cap() else ("session", "weekly")


def _journal_newest(path: Path, now: float, wanted: tuple[str, ...]) -> dict[str, tuple[float, float, float]]:
    """The journal's newest well-formed reading per window in `wanted` ("session", "weekly"), as
    {window: (seen, used %, resets_at)}, of any age; a window with none is absent.

    Lines may arrive out of order (concurrent workers append when their runs END), so the newest reading
    per window is chosen by its own `seen`, not by its position."""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - CLAUDE_JOURNAL_TAIL_BYTES))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return {}
    best: dict[str, tuple[float, float, float]] = {}
    for line in tail:
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # includes the partial first line of the tail
        limits = entry.get("rate_limits") if isinstance(entry, dict) else None
        if not isinstance(limits, dict):
            continue
        for window in wanted:
            rec = limits.get(_JOURNAL_WINDOW[window])
            if not isinstance(rec, dict):
                continue
            seen, used, resets = rec.get("seen"), rec.get("utilization"), rec.get("resetsAt")
            if not (_finite_num(seen) and _finite_num(used) and _finite_num(resets)):
                continue
            if not 0 <= used <= 1.5 or seen > now:
                continue  # utilization is a fraction; a reading from the future describes nothing
            if window not in best or seen > best[window][0]:
                best[window] = (float(seen), float(used) * 100, float(resets))
    return best


def _journal_windows(path: Path, now: float, max_age: float) -> tuple[dict[str, tuple[float, float]], float] | None:
    """The journal's newest reading for each window the pacer gates on, as {payload key: (used %,
    resets_at)}, with the instant they describe: the OLDEST of their `seen` stamps, so the pair is never
    dated later than either half. None unless every gated window has a well-formed reading no older
    than `max_age` whose reset is still ahead.

    A model-scoped weekly cap (EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE) has no counterpart in the headers,
    so it never reads from here."""
    if _claude_weekly_scope() is not None:
        return None
    wanted = _journal_wanted()
    best = _journal_newest(path, now, wanted)
    if set(best) != set(wanted):
        return None
    at = min(seen for seen, _u, _r in best.values())
    if now - at > max_age or any(resets <= now for _s, _u, resets in best.values()):
        return None
    return {_FLAT_KEY[w]: (used, resets) for w, (_s, used, resets) in best.items()}, at


def _journal_payload(template: dict, windows: dict[str, tuple[float, float]]) -> dict:
    """A usage payload that says what the journal says: `template` (the account's last real payload,
    which carries everything the headers do not, such as whether credits are enabled) with each gated
    window replaced. The structured `limits` array is dropped: it would outrank the replaced windows
    (see _claude_window_reading) with figures from the template's older moment."""
    payload = {k: v for k, v in template.items() if k != "limits"}
    for key, (used, resets) in windows.items():
        payload[key] = {
            "utilization": used,
            "resets_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(resets)),
        }
    return payload


def account_spends_credits(home: Path) -> bool:
    """Whether the Claude account behind `home` spends usage credits past its plan limits, by its last
    real usage payload (the account's template or shared reading, whichever is newer). False when no
    payload says so: the credit stop that asks this ends work in progress, so unlike the launch guard
    it acts only on a positive answer."""
    try:
        d = claude_quota_dir(home)
    except Exception:  # an unreadable login must leave the stop inert, never fail the round
        return False
    best: tuple[float, dict] | None = None
    for name in (CLAUDE_USAGE_TEMPLATE_FILE, CLAUDE_USAGE_SHARED_FILE):
        entry = _read_json_file(d / name)
        if not isinstance(entry, dict):
            continue  # missing, or not the object a usage entry is
        if isinstance(entry.get("payload"), dict) and _finite_num(entry.get("fetched_at")):
            if best is None or entry["fetched_at"] > best[0]:
                best = (entry["fetched_at"], entry["payload"])
    return best is not None and _extra_usage_enabled(best[1])


class CreditStop:
    """Decides when a Claude round already running must stop so it does not run on into usage credits.

    Inert (`reason` always None) unless the account spends credits past its limits and the operator has
    not allowed that (EPSILONERIDANI_CLAUDE_ALLOW_CREDITS). Otherwise a round stops once its session or
    weekly window reaches CLAUDE_CREDIT_STOP_PCT, by whichever says so first:

      - the run's own rate-limit events (`live`: an AgentTranscriptRenderer.rate_limits mapping), which
        arrive with every response, so they see this round's own spend at once;
      - the account's spend journal, re-read at most every CLAUDE_CREDIT_STOP_POLL_S, which sees what
        sibling workers on the account (and review rounds, which journal each call) have spent.

    A reading whose window has already reset says nothing about the current window and is ignored. The
    weekly window counts only where the pacer gates on the overall weekly: not for a worker with a
    model-scoped weekly cap (EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE), whose budget the overall figure does
    not describe, nor with EPSILONERIDANI_CLAUDE_NO_WEEKLY_CAP."""

    def __init__(self, home: Path | None):
        self.enabled = home is not None and not _credits_allowed() and account_spends_credits(home)
        self._journal = claude_spend_journal(home) if self.enabled else None
        scoped = _claude_weekly_scope() is not None or _claude_no_weekly_cap()
        self.windows: tuple[str, ...] = ("session",) if scoped else ("session", "weekly")
        self._next_poll = 0.0
        self._journal_hit: str | None = None

    @staticmethod
    def _over(window: str, used_pct: float, resets: float, now: float) -> str | None:
        if resets <= now or used_pct < CLAUDE_CREDIT_STOP_PCT:
            return None
        return f"{window} at {used_pct:.0f}%"

    def reason(self, live: dict | None = None, now: float | None = None) -> str | None:
        """Why the round must stop now, or None to let it run."""
        if not self.enabled:
            return None
        now = time.time() if now is None else now
        hits: list[str] = []
        for window in (_JOURNAL_WINDOW[w] for w in self.windows):
            rec = (live or {}).get(window)
            if not isinstance(rec, dict):
                continue
            used, resets = rec.get("utilization"), rec.get("resetsAt")
            if _finite_num(used) and _finite_num(resets) and 0 <= used <= 1.5:
                hit = self._over(window, used * 100, float(resets), now)
                if hit:
                    hits.append(hit)
        if not hits and now >= self._next_poll:
            self._next_poll = now + CLAUDE_CREDIT_STOP_POLL_S
            self._journal_hit = self._journal_reason(now)
        if not hits and self._journal_hit:
            hits.append(self._journal_hit)
        if not hits:
            return None
        return (
            f"usage credits are enabled on this account and {', '.join(hits)} is at or above "
            f"{CLAUDE_CREDIT_STOP_PCT:.0f}% (EPSILONERIDANI_CLAUDE_CREDIT_STOP_PCT); stopping the round "
            f"so it does not run on into credits"
        )

    def _journal_reason(self, now: float) -> str | None:
        """The journal's newest reading per window (any age: usage only rises inside a window, so an old
        reading over the line is still over it until the window resets)."""
        if self._journal is None:
            return None
        newest = _journal_newest(self._journal, now, self.windows)
        hits = [
            h for w, (_s, used, resets) in newest.items() if (h := self._over(_JOURNAL_WINDOW[w], used, resets, now))
        ]
        return ", ".join(hits) or None


def gemini_dir(home: Path) -> Path:
    """Where Gemini / Antigravity CLI keeps its config + credentials. $GEMINI_CONFIG_DIR wins;
    else the conventional <home>/.gemini."""
    d = os.environ.get("GEMINI_CONFIG_DIR")
    return Path(d) if d else home / ".gemini"


def _host_home() -> Path:
    """The login user's real home, unaffected by per-worker $HOME isolation."""
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, OSError):
        return Path(os.path.expanduser("~"))


def _write_json_atomic(path: Path, data: dict) -> None:
    """Non-corrupting credential-file write: a UNIQUE temp file in the same dir (a concurrent writer
    can't consume ours), preserve the existing mode (else 0600), fsync, then atomic rename. Raises on
    failure so the caller treats it as 'unavailable' rather than crashing. (Cross-process serialization
    vs the official CLIs is handled by --isolate-home giving each worker its own credential copy.)"""
    import tempfile

    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    fd, tmpname = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmpname, mode)
        os.replace(tmpname, path)
    except OSError:
        try:
            os.unlink(tmpname)
        except OSError:
            pass
        raise


def _read_marker(p: Path) -> str | None:
    try:
        return p.read_text().strip() or None
    except OSError:
        return None


# Written in place of the operator's real codex refresh token in mirrored worker auth.json. codex-cli
# >=0.139 won't parse an auth.json missing `refresh_token`; with a valid access token it never uses it,
# so this constant satisfies the parser while the worker still holds no token that could rotate the
# operator's single-use credential. See _mirror_creds_file.
CODEX_RT_PLACEHOLDER = "rt.0.epsiloneridani-worker-placeholder-never-a-real-refresh-token"


def _mirror_creds_file(
    src: Path,
    dst: Path,
    *,
    block_key: str,
    tok_key: str,
    rt_key: str,
    rt_placeholder: str | None = None,
) -> None:
    """Copy src -> dst WITHOUT the operator's real refresh token, whenever src's access token differs from
    the copy we hold (or that copy still carries a real refresh token to strip). src is the operator's
    single-writer live credential file and is authoritative — including across an account switch, where the
    operator rotates to a *different* account whose token carries an unrelated (often earlier) expiry. We do
    NOT compare expiry: a torn read of src surfaces as invalid JSON, which `_read_json_file` turns into None
    and we skip on below (dst left untouched), so a partial read can never present as a valid-but-stale
    credential for an expiry check to catch. Within one account the operator only refreshes forward, so the
    only thing an expiry comparison ever actually rejected was a legitimate account switch to a token with an
    earlier expiry — wedging the worker on the prior account until the two accounts' expiries happened to
    cross. A missing/unreadable src leaves dst untouched — never blank a good copy. The real refresh token is
    never copied through, so nothing in the worker (pacer or spawned agent) can rotate the operator's
    single-use token and invalidate their copy.

    rt_placeholder: when None, the refresh-token field is omitted entirely (Claude). When set, the field is
    written with this constant value instead — codex-cli >=0.139 refuses to parse an auth.json that lacks
    `refresh_token`, but with a valid (frequently re-mirrored) access token it never reads or rotates it,
    so a placeholder satisfies the parser while keeping the guarantee that the worker holds no real refresh
    token. (Verified: codex runs read-only `exec` with a bogus refresh_token and leaves it untouched.)"""
    sd = _read_json_file(src)
    if not sd:
        return  # source unreadable this cycle — keep what we have
    sblk = sd.get(block_key) or {}
    stok = sblk.get(tok_key)
    if not stok:
        return  # no usable source access token — nothing to mirror
    dd = _read_json_file(dst) or {}
    dblk = dd.get(block_key) or {}
    if dblk.get(tok_key) == stok and dblk.get(rt_key) == rt_placeholder:
        return  # access token current AND refresh field already normalized
    # else: a changed access token (a same-account refresh OR a switch to a different account), or a real
    # refresh token still present (e.g. the once-only isolate_home seed copied the full creds) — re-write,
    # replacing the refresh token with the placeholder (or omitting). src is authoritative; we do not second-
    # guess it by comparing expiry (see the docstring — that only ever wedged the worker across switches).
    out = dict(sd)
    blk = dict(sblk)
    if rt_placeholder is None:
        blk.pop(rt_key, None)
    else:
        blk[rt_key] = rt_placeholder
    out[block_key] = blk
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        _write_json_atomic(dst, out)
    except OSError:
        pass  # best-effort; a failed mirror just keeps the prior copy


def mirror_creds(cfg: Config) -> None:
    """Keep an isolated worker's credential copies in step with the operator's real, externally-refreshed
    files — without ever using a refresh token. The operator runs their own processes that rotate
    ~/.claude/.credentials.json and ~/.codex/auth.json (they own the single-use refresh token); the worker
    only READS those and mirrors any changed access token into its isolated home, refresh token stripped
    (including across an operator account switch, whose new token may carry an earlier expiry).
    No-op when not isolated (no seed marker ⇒ the worker reads the live file directly). Safe to call every
    pacer cycle and before every bubble launch: in steady state it is two small reads + a string compare
    and no write.

    macOS skips the CLAUDE half only. There the login Keychain is the store, so there is no source file
    to mirror and the keychain-first pacer and _stage_claude_creds_for_bubble handle it instead. Codex
    keeps a FILE on every platform, including macOS, and isolate_home writes its source marker there too
    — so returning early for the whole function left an isolated macOS worker pinned to whatever account
    was seeded, forever: never re-synced after an operator account switch, and still holding the real
    refresh token the once-only seed copied verbatim, which is exactly what this function exists to
    strip."""
    if sys.platform != "darwin":
        iso_claude = claude_dir(cfg.home)
        src_claude = _read_marker(iso_claude / ".epsiloneridani-creds-source")
        if src_claude:
            _mirror_creds_file(
                Path(src_claude) / ".credentials.json",
                iso_claude / ".credentials.json",
                block_key="claudeAiOauth",
                tok_key="accessToken",
                rt_key="refreshToken",
            )
    src_codex = _read_marker(codex_dir(cfg.home) / ".epsiloneridani-creds-source")
    if src_codex:  # absent on homes seeded before this marker existed
        _mirror_creds_file(
            Path(src_codex) / "auth.json",
            codex_dir(cfg.home) / "auth.json",
            block_key="tokens",
            tok_key="access_token",
            rt_key="refresh_token",
            rt_placeholder=CODEX_RT_PLACEHOLDER,
        )


def _jwt_claims(token: str | None) -> dict:
    """Best-effort decode of a JWT's payload. These tokens are read for IDENTITY ONLY — never to make
    an authorization decision — so an unparseable one degrades to "unknown account" rather than raising:
    the signature is not checked, and a forged token would only mislabel a credential the forger already
    holds. Returns {} for anything that is not a decodable JWT payload object."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}
    return claims if isinstance(claims, dict) else {}


def _as_dict(value) -> dict:
    """A dict, or {} for anything else. Every level of a credential file is attacker-adjacent in the
    weak sense that we do not control who wrote it — a partially-written file, a hand-edited one, or a
    future codex schema change all arrive here as valid JSON of the wrong SHAPE. Reading it must degrade
    to "unknown account" (which fails closed) rather than raising an AttributeError out of a doctor row
    or a preflight check."""
    return value if isinstance(value, dict) else {}


def _str_or_none(value) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


@dataclass(frozen=True)
class _TokenIdentity:
    """The identity ONE token asserts. Kept per-token, and never merged field-by-field across tokens:
    an account id from one token beside an email from another describes an account that may not exist.
    Correlation is the whole point — see CodexAccount.of()."""

    account_id: str | None
    email: str | None
    plan: str | None

    @classmethod
    def of(cls, claims: dict) -> _TokenIdentity:
        auth = _as_dict(claims.get("https://api.openai.com/auth"))
        profile = _as_dict(claims.get("https://api.openai.com/profile"))
        return cls(
            account_id=_str_or_none(auth.get("chatgpt_account_id")) or _str_or_none(claims.get("chatgpt_account_id")),
            # codex's own decoder accepts the email from either the namespaced profile claim or the top
            # level, so we read both rather than assuming one shape.
            email=_str_or_none(profile.get("email")) or _str_or_none(claims.get("email")),
            plan=_str_or_none(auth.get("chatgpt_plan_type")) or _str_or_none(claims.get("chatgpt_plan_type")),
        )

    @property
    def empty(self) -> bool:
        return not (self.account_id or self.email or self.plan)


# Why each non-file credential store makes --account unverifiable. Phrased as the reason codex will not
# be reading auth.json, since that is the fact the operator has to act on.
_STORE_WHY = {
    "keyring": "it keeps the credential in the platform keyring instead",
    "ephemeral": "it holds the credential only in memory, and persists nothing",
    "auto": "it prefers the platform keyring whenever one is available, so which store is authoritative "
    "depends on the machine the agent runs on",
}


def _store_reason(store: str, cfg_path: Path, checkout: Path) -> str:
    """One sentence naming what makes auth.json non-authoritative, phrased as the thing to act on."""
    if store == "project-layer":
        return (
            f"{checkout}/.codex/config.toml exists, and a trusted project config layer overrides the "
            f"user one — so EpsilonEridani cannot tell which store codex will use for a round that runs in "
            f"that checkout"
        )
    if store.startswith("unreadable:"):
        return f"{cfg_path} could not be read ({store.split(':', 1)[1]}), so its credential store is unknown"
    why = _STORE_WHY.get(store, "EpsilonEridani does not recognise that store and will not assume it is the file")
    return f'{cfg_path} sets cli_auth_credentials_store = "{store}", so {why}'


def _para(text: str) -> str:
    """Wrap one paragraph for a terminal. These messages interpolate email addresses of wildly varying
    length, so hand-wrapped source lines go ragged for the operators who most need to read them.

    Never split a long word: the long words here are paths and email addresses, and both must survive
    intact to be copied, pasted, or compared. Default textwrap would break them at their hyphens
    (`kevin-other@…`, `/home/kim/.codex-epsiloneridani`), so an over-width line is the lesser evil."""
    return textwrap.fill(" ".join(text.split()), width=88, break_long_words=False, break_on_hyphens=False)


@dataclass(frozen=True)
class CodexAccount:
    """Which ChatGPT account a Codex credential will spend under.

    `conflict` means the credential's own identity claims disagree with each other, which is what a
    half-written auth.json looks like (an external swapper interrupted between fields, say). We report
    it rather than picking a winner: a mismatch we describe wrongly is worse than one we decline to
    resolve, since the whole point of --account is to be believed."""

    auth_mode: str | None
    account_id: str | None
    email: str | None
    plan: str | None
    conflict: bool = False

    @property
    def describes_an_account(self) -> bool:
        """False for an API-key credential, which carries no ChatGPT account identity at all."""
        return bool(self.account_id or self.email)

    def matches(self, requested: str) -> bool:
        """--account accepts either the email or the workspace UUID; both are what the operator can
        actually see (the email in ChatGPT's UI, the UUID in `epsiloneridani doctor`)."""
        want = requested.strip().lower()
        return bool(want) and want in {v.lower() for v in (self.email, self.account_id) if v}

    def describe(self) -> str:
        who = self.email or self.account_id or f"an unidentified {self.auth_mode or 'unknown'} credential"
        return f"{who} (plan: {self.plan})" if self.plan else who


def _gemini_quota_info(payload: dict) -> dict | None:
    """Extract the quotaInfo dictionary for Gemini from a fetchAvailableModels payload."""
    if not isinstance(payload, dict):
        return None
    models = payload.get("models")
    if not isinstance(models, dict):
        return None
    default_model = AUTHORING_DEFAULTS.get("gemini", ("gemini-3.1-pro-high", "high"))[0]
    model_data = models.get(default_model)
    info = model_data.get("quotaInfo") if isinstance(model_data, dict) else None
    if isinstance(info, dict) and "remainingFraction" in info:
        return info
    for m, v in models.items():
        if isinstance(v, dict) and "gemini" in m.lower():
            qi = v.get("quotaInfo")
            if isinstance(qi, dict) and "remainingFraction" in qi:
                return qi
    return None


def _gemini_valid_until(payload: dict, now: float) -> float | None:
    qi = _gemini_quota_info(payload)
    if not qi:
        return None
    reset_time = qi.get("resetTime")
    resets_at = _parse_iso(reset_time) if isinstance(reset_time, str) else None
    if resets_at is None:
        return None
    ttl = QUOTA_TTL.get("gemini", 600)
    return min(now + ttl, resets_at)


class Quota:
    """The pacer. Every read here is pure: it may fetch usage and cache it, but it never spends quota.
    Breaking a post-reset deadlock costs a real request, so it lives behind one explicit method —
    authorize_claude_launch — that a caller invokes only once it has actual work to run. A dashboard
    refresh, `epsiloneridani status`, or an `auto` selection that lands on codex must never spend."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.cache_dir = cfg.quota_cache

    @staticmethod
    def _fingerprint(*parts: str | None) -> str | None:
        """A short, stable id for the credentials a cache entry was fetched under. Returns None when there
        is nothing to fingerprint (no creds), which never matches a stored fp, so the cache reads as a miss."""
        raw = "|".join(p for p in parts if p)
        return hashlib.sha256(raw.encode()).hexdigest()[:16] if raw else None

    def _cached_entry(self, provider: str, fp: str | None) -> dict | None:
        """The whole validated cache entry — {payload, fetched_at, ...} — for a caller that needs to know
        WHEN the payload was true, not just what it says. See _cached_raw for the payload alone."""
        p = self.cache_dir / f"quota-{provider}.json"
        d = _read_json_file(p)
        if not d:
            return None
        # A cache entry is only valid for the SAME account it was fetched under. When the operator rotates
        # to a different account (or an external refresh swaps the token), fp changes ⇒ the stale entry is
        # for the wrong account and must be re-fetched immediately, not served until the TTL lapses.
        if d.get("fp") != fp:
            return None
        # The fetch time is what a cached payload is judged against (see _cached_claude), so it has to be
        # a real past instant — CHECKED BEFORE it is used in arithmetic, since a corrupt entry can hold a
        # string or a list where a number belongs and subtracting that raises inside the pacer. An age
        # beyond the TTL is stale; a negative one places the reading in the future, where the budget line
        # is higher, and would hand back a verdict nothing supports. Every one of those is a cache miss:
        # re-fetching is cheap and always correct, and this is the guarantee that time alone never buys
        # permission, so it holds with no margin.
        at = d.get("fetched_at")
        if not _finite_num(at) or not 0 <= time.time() - at <= QUOTA_TTL[provider]:
            return None
        # A payload may also carry its own expiry: the point at which it stops describing the windows
        # it was fetched for (the earliest reset clock in it). The TTL is a staleness bound, NOT a
        # correctness one — a one-hour claude TTL happily spans a 5-hour window's reset, and serving
        # the entry past that reset paces the new window against the old one's usage.
        vu = d.get("valid_until")
        if isinstance(vu, (int, float)) and time.time() >= vu:
            return None
        return d

    def _cached_raw(self, provider: str, fp: str | None) -> dict | None:
        entry = self._cached_entry(provider, fp)
        return None if entry is None else entry.get("payload")

    def _store_raw(
        self,
        provider: str,
        payload: dict,
        fp: str | None,
        valid_until: float | None = None,
        fetched_at: float | None = None,
    ) -> None:
        # `fetched_at` is the instant the caller OBSERVED this payload, kept whole (not truncated to the
        # second) so that re-reading the entry reproduces the verdict the caller already acted on.
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            entry = {"fetched_at": time.time() if fetched_at is None else fetched_at, "fp": fp, "payload": payload}
            if valid_until is not None:
                entry["valid_until"] = valid_until
            (self.cache_dir / f"quota-{provider}.json").write_text(json.dumps(entry))
        except OSError:
            pass

    def _forget_raw(self, provider: str) -> None:
        """Drop a provider's cached payload so the next read must go to the network. Used after a
        bootstrap request: whatever we hold predates the request that was meant to change it."""
        try:
            (self.cache_dir / f"quota-{provider}.json").unlink()
        except OSError:
            pass
        paths = self._shared_usage_paths() if provider == "claude" else None
        if paths is not None:
            # The siblings' shared reading predates the request too; reusing it would hide the change.
            try:
                paths[0].unlink()
            except OSError:
                pass

    # --- Claude usage shared across workers ----------------------------------
    def _shared_usage_paths(self) -> tuple[Path, Path] | None:
        """(reading, lock) shared by the workers on this account (see _claude_shared_dir: per account
        when the login names it, else per credential source), or None when this pacer has no
        configuration and so nothing to share through."""
        if getattr(self, "cfg", None) is None:
            return None
        d = self._claude_shared_dir()
        return d / CLAUDE_USAGE_SHARED_FILE, d / "usage.lock"

    @contextmanager
    def _shared_usage_lock(self):
        """Serialize usage fetches among the workers sharing a credential source, so one fetches and the
        rest reuse its answer. Yields False when the lock cannot be taken, and the caller then fetches on
        its own, as before. Unlike the bootstrap reservation this fails open: reading usage spends
        nothing, so the worst case without the lock is one extra request."""
        paths = self._shared_usage_paths()
        if paths is None:
            yield False
            return
        lockpath = paths[1]
        try:
            lockpath.parent.mkdir(parents=True, exist_ok=True)
            handle = lockpath.open("a+")
        except OSError:
            yield False
            return
        with handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX)
            except OSError:
                yield False
                return
            yield True

    def _shared_usage_reuse(self, fp: str | None) -> tuple[Provider, list[Reading] | None] | None:
        """A sibling's answer this worker may use instead of asking, or None to fetch.

        First a reading younger than CLAUDE_USAGE_SHARE_S that passes the same checks as this worker's
        own cache. A reused reading is paced as of its fetch, never the present (see
        _from_cached_claude), so sharing it cannot make a launch look more permitted than it was when
        the sibling fetched it. It is also kept as this worker's own cache entry, under its original
        fetch time, so a worker that only ever reuses its siblings' readings still has one.

        Failing that, a 429 whose Retry-After has not passed: every worker waits it out, answering
        meanwhile from the best valid reading it can, exactly as after a 429 of its own. That is its own
        cache if valid, else the shared reading if it is still within the private cache's own bounds
        (QUOTA_TTL, and no reset it describes has passed).

        The entry must be for this worker's account (see _shared_entry_matches): an account switch in
        the shared file invalidates what the siblings learned."""
        paths = self._shared_usage_paths()
        entry = _read_json_file(paths[0]) if paths is not None else None
        if not entry or not self._shared_entry_matches(entry, fp):
            return None
        now = time.time()
        fresh = self._shared_reading(entry, now, CLAUDE_USAGE_SHARE_S)
        if fresh is not None:
            payload, at, valid_until = fresh
            self._store_raw("claude", payload, fp, valid_until, at)
            return self._from_cached_claude((payload, at))
        blocked = entry.get("blocked_until")
        if not (_finite_num(blocked) and now < blocked):
            return None
        own = self._cached_claude(fp)
        if own is not None:
            return self._from_cached_claude(own)
        usable = self._shared_reading(entry, now, QUOTA_TTL["claude"])
        if usable is not None:
            payload, at, valid_until = usable
            self._store_raw("claude", payload, fp, valid_until, at)
            return self._from_cached_claude((payload, at))
        return (
            Provider(
                "claude",
                False,
                None,
                error="claude usage HTTP 429 (usage endpoint rate-limited; waiting out a sibling worker's Retry-After)",
                retry_after=blocked - now,
            ),
            None,
        )

    def _shared_owner(self) -> str | None:
        """Whose usage the shared entry describes, when the login names its account: "account:<uuid>".
        None when it does not, and the token fingerprint is the only identity there is."""
        account = self._claude_login_account()
        return f"account:{account}" if account else None

    def _shared_entry_matches(self, entry: dict, fp: str | None) -> bool:
        """Whether a shared entry describes this worker's account. Workers on separate logins for one
        account hold different tokens, so when the login names its account, that account must match
        (an entry from before accounts were recorded has none, and is not trusted). Otherwise the token
        fingerprint must, as for the private cache."""
        owner = self._shared_owner()
        if owner is not None:
            return entry.get("account") == owner
        return entry.get("fp") == fp

    @staticmethod
    def _shared_reading(entry: dict, now: float, max_age: float) -> tuple[dict, float, float] | None:
        """(payload, fetched_at, valid_until) of the shared entry's reading if at most `max_age` old,
        well-formed, and still describing the windows it was fetched for; else None."""
        at, payload = entry.get("fetched_at"), entry.get("payload")
        if not (_finite_num(at) and 0 <= now - at <= max_age):
            return None
        if _claude_payload_problem(payload) is not None:
            return None
        valid_until = _claude_valid_until(_claude_readings(payload))
        if valid_until is None or now >= valid_until:
            return None
        return payload, float(at), valid_until

    def _shared_usage_record(self, fp: str | None, **fields) -> None:
        """Publish a usage outcome to the siblings: a reading, or a Retry-After deadline. Best effort.

        Merged into what is there for the same account (or token), so a 429 does not erase a reading the
        siblings can still use, and a new reading does not erase a back-off that has not yet passed.
        Callers hold the shared lock (see _claude_pass), so the read-modify-write is not raced by a
        sibling."""
        paths = self._shared_usage_paths()
        if paths is None:
            return
        path = paths[0]
        previous = _read_json_file(path) or {}
        keep = previous if self._shared_entry_matches(previous, fp) else {}
        entry = {**keep, "fp": fp, "account": self._shared_owner(), **fields}
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(entry))
            os.replace(tmp, path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    # --- Codex -------------------------------------------------------------
    def _codex_creds(self) -> dict | None:
        return _read_json_file(codex_dir(self.cfg.home) / "auth.json")

    def _codex_account_id(self, auth: dict) -> str | None:
        tok = _as_dict(auth.get("tokens"))
        if _str_or_none(tok.get("account_id")):
            return tok["account_id"]
        claims = _jwt_claims(tok.get("id_token"))
        return _str_or_none(claims.get("chatgpt_account_id")) or _str_or_none(claims.get("account_id"))

    def codex_account(self) -> CodexAccount | None:
        """Identity of the Codex account this worker's credential spends under, or None with no
        credential file at all.

        Read from $CODEX_HOME/auth.json, because that is the file `codex` itself reads — `codex login
        status` prints only "Logged in using ChatGPT" and no email, and the model cannot introspect its
        own account, so the credential is the single honest source.

        The ACCESS token is authoritative: it is what the request goes out under, and a refresh rotates
        it, so where the tokens could ever drift it is the one that describes the spend. Other tokens
        contribute a field only when their own account id agrees with it — an account id from one token
        beside an email from another would name an account that need not exist, and --account would then
        accept an address the credential does not actually spend under."""
        auth = self._codex_creds()
        if auth is None:
            return None
        auth = _as_dict(auth)
        tok = _as_dict(auth.get("tokens"))
        access = _TokenIdentity.of(_jwt_claims(tok.get("access_token")))
        ident = _TokenIdentity.of(_jwt_claims(tok.get("id_token")))
        bare_id = _str_or_none(tok.get("account_id"))

        # Authoritative account id: the access token's, else the id token's, else the bare field.
        account_id = access.account_id or ident.account_id or bare_id
        seen_ids = {v.lower() for v in (access.account_id, ident.account_id, bare_id) if v}
        conflict = len(seen_ids) > 1  # two tokens naming different accounts ⇒ we refuse to pick

        def _corroborated(field: str) -> tuple[str | None, bool]:
            """The field's value from every token that is talking about `account_id`, and whether those
            tokens disagree. A token with no account id of its own cannot be correlated, so it is not
            consulted: silence is safer than an uncheckable claim."""
            vals = [
                getattr(t, field)
                for t in (access, ident)
                if getattr(t, field) and t.account_id and account_id and t.account_id.lower() == account_id.lower()
            ]
            # With no account id anywhere there is nothing to correlate against, and exactly one token
            # speaking is unambiguous — the id-token-only credential.
            if not account_id:
                vals = [getattr(t, field) for t in (access, ident) if getattr(t, field)]
            return (vals[0] if vals else None, len({v.lower() for v in vals}) > 1)

        email, email_conflict = _corroborated("email")
        plan, _ = _corroborated("plan")
        return CodexAccount(
            auth_mode=_str_or_none(auth.get("auth_mode")),
            account_id=account_id,
            email=email,
            plan=plan,
            conflict=conflict or email_conflict,
        )

    def _codex_credentials_store(self) -> str | None:
        """Why auth.json may NOT be the credential codex uses, or None when it provably is.

        The invariant is deliberately one-sided: None means VERIFIED file-backed, so every path that
        cannot establish that must return a reason, not None. Anything else turns "we could not tell"
        into "we checked and it is fine", which is the fail-open this whole guard exists to prevent.

        codex 0.146.0 takes `cli_auth_credentials_store`, one of file/keyring/auto/ephemeral. Unset
        resolves to `file` — `codex doctor --json` reports `auth storage mode = File` for an empty
        CODEX_HOME — so a MISSING config file is the one non-file-valued case that is still verified.

        `auto` is refused with keyring and ephemeral: it prefers a platform keyring whenever one is
        available, so which store wins depends on the machine the agent lands on, and keyring
        availability can change between here and launch. Only the exact string `file` passes; codex
        itself rejects `" FILE "` and friends, so normalising them would be inventing an agreement it
        does not have."""
        cfg_path = codex_dir(self.cfg.home) / "config.toml"
        try:
            with open(cfg_path, "rb") as fh:
                data = tomllib.load(fh)
        except FileNotFoundError:
            pass  # no user config ⇒ codex's default, which is file
        except (OSError, tomllib.TOMLDecodeError) as e:
            # NOT "codex would fail to start anyway": a permission or transient I/O error can clear
            # before launch, and EpsilonEridani's entitlement probe passes --ignore-user-config, so some codex
            # invocations start happily on a config we could not read. We simply do not know.
            return f"unreadable:{type(e).__name__}"
        else:
            if not isinstance(data, dict):
                return "unreadable:not-a-table"
            if "cli_auth_credentials_store" in data:
                value = data["cli_auth_credentials_store"]
                if not isinstance(value, str):
                    return "unreadable:non-string-value"
                if value != "file":
                    return value
        # A trusted project-level config layer overrides the user one — verified against 0.146.0: a
        # trusted <project>/.codex/config.toml setting `ephemeral` makes doctor report Ephemeral even
        # when the user config says `file`. Host rounds launch codex with cwd set to the checkout, so
        # that layer applies to them. Resolving codex's trust rules here would mean reimplementing them,
        # so the presence of such a file is itself disqualifying: it is absent in every ordinary
        # checkout, so this costs nothing until someone actually has one.
        checkout = getattr(self.cfg, "checkout", None)  # tolerate the lightweight cfg stubs tests build
        if checkout is not None and _safe_exists(Path(checkout) / ".codex" / "config.toml"):
            return "project-layer"
        return None

    def _codex_creds_source(self) -> Path:
        """The credential location the OPERATOR must edit to change this worker's Codex account. Under an
        isolated home that is NOT the file we read: we read a mirror, and isolate_home leaves a marker
        naming the real one. Telling an isolated worker's operator to re-login into the mirror would send
        them to a file mirror_creds() overwrites from the original on the next round."""
        d = codex_dir(self.cfg.home)
        src = _read_marker(d / ".epsiloneridani-creds-source")
        return Path(src) if src else d

    def codex_account_problem(self, requested: str) -> str | None:
        """None if this worker's Codex credential is the account the operator asked for; otherwise the
        message to fail with. Actionable by construction: every branch ends in a command to run, because
        the operator hitting this cannot see which account they are on by any other means."""
        # Sync from the operator's real credential FIRST. Under an isolated home we otherwise read a
        # mirror that run_round only refreshes later, so an operator who has just switched accounts
        # would be told to switch to the account they are already on — the worst possible false alarm
        # for a check whose entire value is being believed.
        mirror_creds(self.cfg)
        acct = self.codex_account()
        src = self._codex_creds_source()

        # codex consults CODEX_API_KEY / CODEX_ACCESS_TOKEN BEFORE its persisted credential store, and
        # EpsilonEridani's agent launcher clears only OPENAI_API_KEY. Either variable would therefore let the
        # round spend an account we never inspected, while --account reported a clean pass. There is no
        # honest way to check them (an opaque key names no account), so refuse to certify anything.
        for var in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
            if os.environ.get(var, "").strip():
                return _para(
                    f"--account {requested}, but ${var} is set in this environment. codex reads that "
                    f"ahead of {src}/auth.json, so the round could spend a credential EpsilonEridani cannot "
                    f"identify and did not check. Unset ${var} and re-run, so the account named by the "
                    f"credential file is the account that actually pays."
                )
        # auth.json is only the credential codex uses while its store mode is `file`. Under `keyring` or
        # `ephemeral` codex ignores the file completely — but a file left over from before the switch
        # stays on disk, so reading it would confidently certify an account codex is not using. That
        # fails OPEN, which is the one direction this check must never fail.
        store = self._codex_credentials_store()
        if store is not None:
            return (
                _para(
                    f"--account {requested} cannot be verified: "
                    f"{_store_reason(store, codex_dir(self.cfg.home) / 'config.toml', self.cfg.checkout)}. "
                    f"Any account EpsilonEridani read from {src}/auth.json could be one codex is not using."
                )
                + "\n\n"
                + _para(
                    "Make codex's credential store provably `file` — its default, so unset or "
                    'cli_auth_credentials_store = "file", with no project-level override — if you want '
                    "--account to be verifiable, or drop --account and accept that the paying account "
                    "is unchecked."
                )
            )
        # Every command we print names the credential store it acts on, ALWAYS — even when that is the
        # default ~/.codex. A bare `codex logout` targets whatever store the reader's shell resolves to,
        # so an operator running under a custom or per-worker $CODEX_HOME who copy-pastes it would revoke
        # an unrelated account's session: the exact harm this message is warning them about. We cannot
        # reliably tell whether src IS their default either — under an isolated home $HOME has already
        # been repointed, so Path.home() is the worker's, not the operator's. Being explicit is never
        # wrong; guessing sometimes is.
        pfx = f"CODEX_HOME={shlex.quote(str(src))} "

        def switch_with(lead: str, *, logout: bool = True) -> str:
            """The switch instructions under a branch-appropriate lead-in — "switch" is the wrong verb
            when there is no credential yet, and `logout` has nothing to revoke then either."""
            return (
                _para(lead)
                + "\n\n"
                + (f"    {pfx}codex logout\n" if logout else "")
                + f"    {pfx}codex login       # sign in as {requested}\n\n"
                + _para(
                    f"Codex has no account picker — it completes as whichever ChatGPT account your "
                    f"browser is already signed into. If that is not {requested}, sign out of "
                    f"chatgpt.com first, or paste the URL codex prints into a private window."
                )
                + "\n\n"
                + _para("Then re-run EpsilonEridani; this check will confirm it took.")
            )

        isolated = (
            _para("To keep both accounts on this machine you can use an isolated $CODEX_HOME, like this:")
            + "\n\n"
            + f"    CODEX_HOME=~/.codex-epsiloneridani codex login       # sign in as {requested}\n"
            + f"    CODEX_HOME=~/.codex-epsiloneridani epsiloneridani work --agent codex --account {requested}"
        )
        if acct is None:
            # _read_json_file conflates "absent" with "unreadable or not JSON". Distinguish them here:
            # telling someone to log in when the file is right there but corrupt sends them to the
            # wrong remedy, and quietly logging in over a corrupt file could destroy a live session.
            if _safe_exists(codex_dir(self.cfg.home) / "auth.json"):
                return _para(
                    f"--account {requested}, but the Codex credential at {src}/auth.json could not be "
                    f"read — it is unreadable or not valid JSON, so EpsilonEridani cannot tell which account "
                    f"it would spend under. Check its permissions and contents before re-running; if it "
                    f"is genuinely corrupt, `{pfx}codex login` will rewrite it."
                )
            return (
                _para(f"--account {requested}, but there is no Codex credential at {src}.")
                + "\n\n"
                + switch_with("To authenticate this machine's Codex:", logout=False)
            )
        if not acct.describes_an_account:
            # An API-key credential is a valid way to run codex, but it carries no ChatGPT account
            # identity, so --account cannot be honoured either way. Say that, rather than reporting a
            # mismatch against an account that does not exist.
            kind = "an API key" if acct.auth_mode == "apikey" else f"a {acct.auth_mode or 'unrecognised'} credential"
            return (
                _para(
                    f"--account {requested}, but {src}/auth.json holds {kind}, which carries no ChatGPT "
                    f"account identity — --account cannot be verified against it."
                )
                + "\n\n"
                + switch_with("To run under a named ChatGPT account instead:")
            )
        if acct.conflict:
            return (
                _para(
                    f"--account {requested}, but the identity claims in {src}/auth.json disagree with "
                    f"each other, so EpsilonEridani cannot say which account it would spend under. That is what "
                    f"a half-written credential looks like — if something was rotating it, let that "
                    f"finish before re-running."
                )
                + "\n\n"
                + switch_with("Otherwise, re-authenticate:")
            )
        if acct.matches(requested):
            return None
        return (
            _para(
                f"--account {requested}, but {src}/auth.json is authenticated as {acct.describe()}. "
                f"EpsilonEridani will not switch accounts for you."
            )
            + "\n\n"
            + switch_with("To switch this machine's Codex account:")
            + "\n\n"
            + _para(
                f"Note `codex logout` revokes {acct.email or acct.account_id}'s session, so you will "
                f"have to sign in again to use it."
            )
            + f"\n\n{isolated}"
        )

    def codex_account_fingerprint(self) -> str | None:
        """Stable, non-secret cache identity for the Codex account currently used by this worker."""
        auth = self._codex_creds() or {}
        tok = auth.get("tokens") or {}
        return self._fingerprint(self._codex_account_id(auth) or tok.get("access_token"))

    def codex(self, *, refresh: bool = False) -> Provider:
        mirror_creds(self.cfg)  # re-sync the isolated copy from the operator's fresh file
        # The pacer reads auth.json for the token it measures usage with, so it inherits the same
        # assumption --account does: that auth.json is the credential codex uses. Under a non-file
        # store it is not, and a leftover file would have us fetch and CACHE one account's usage while
        # the agent spends another — pacing against the wrong budget in whichever direction happens to
        # be wrong. This costs no request; it turns a silent mispace into a stated reason.
        store = self._codex_credentials_store()
        if store is not None:
            return Provider(
                "codex",
                False,
                None,
                error=f"codex credential store is not verifiably the file EpsilonEridani paces against ({store})",
            )
        auth = self._codex_creds()
        if not auth:
            return Provider("codex", False, None, error="no ~/.codex/auth.json")
        # Prefer the stable account id so a same-account token refresh keeps the cache; fall back to the
        # token itself when no id is available.
        fp = self._codex_account_id(auth) or self._fingerprint((auth.get("tokens") or {}).get("access_token"))
        cached = self._cached_codex(fp)
        if cached is not None and not refresh:
            return self._codex_from_payload(*cached)
        tok = (auth.get("tokens") or {}).get("access_token")
        if not tok:
            return Provider("codex", False, None, error="no codex access_token")
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": "codex-cli"}
        acct = self._codex_account_id(auth)
        if acct:
            headers["ChatGPT-Account-Id"] = acct
        # ONE instant for this response, taken BEFORE the request rather than after it. Every codex clock
        # is a duration REMAINING, measured when the server built the snapshot; anchoring it to the moment
        # the bytes finished arriving would push the deadline out by however long the fetch took, which is
        # the same expiry bug in miniature. Anchoring early can only expire the entry sooner than it must.
        observed_at = time.time()
        try:
            code, payload, retry_after = _http_get_json(CODEX_USAGE_URL, headers)
        except GitHubError as e:
            # Re-read the entry rather than reusing the tuple from before the request: a usage fetch can
            # block for its whole timeout, and an entry that was live when we set out may have passed its
            # window's reset while we waited.
            still = self._cached_codex(fp)
            if still is not None:
                return self._codex_from_payload(*still)
            return Provider("codex", False, None, error=str(e))
        # The worker never refreshes (the operator owns the single-use refresh token). On expiry the
        # access token simply reads as unavailable until the operator's external refresher rotates it
        # and mirror_creds picks it up next cycle.
        if code != 200 or not payload:
            still = self._cached_codex(fp) if code != 401 else None
            if still is not None:
                return self._codex_from_payload(*still)
            err = "codex token expired; refresh left to the operator" if code == 401 else f"codex usage HTTP {code}"
            return Provider("codex", False, None, error=err, retry_after=retry_after)
        # Cache ONLY a payload whose windows say when they roll, and only until the first of those. The
        # endpoint reports time REMAINING, so re-reading an entry later would otherwise re-anchor every
        # window to the new present: the reset slides away, and past its real reset the entry describes a
        # window that has already rolled. An unresolvable payload is not pinned at all — re-reading it is
        # the only thing that can resolve it.
        valid_until = _codex_valid_until(payload, observed_at)
        if valid_until is not None:
            self._store_raw("codex", payload, fp, valid_until, observed_at)
        return self._codex_from_payload(payload, observed_at)

    def _cached_codex(self, fp: str | None) -> tuple[dict, float] | None:
        """A cached codex payload WITH the instant it describes, or None when it must not be served. As
        for Claude (see _cached_claude), the fetch time is what the payload is judged against: codex
        reports every clock as seconds REMAINING, so reading those numbers at a later instant silently
        restates them about the present.

        The expiry is RE-DERIVED here rather than trusted from the entry. `_cached_entry` enforces
        whatever was stored, but an entry written before this rule existed carries no expiry at all, and
        that is exactly the population whose reset can already have passed."""
        entry = self._cached_entry("codex", fp)
        payload = None if entry is None else entry.get("payload")
        at = None if entry is None else entry.get("fetched_at")
        if not isinstance(payload, dict) or not _finite_num(at):
            return None
        valid_until = _codex_valid_until(payload, float(at))
        if valid_until is None or time.time() >= valid_until:
            return None
        return payload, float(at)

    def _codex_from_payload(self, payload: dict, now: float | None = None) -> Provider:
        """`now` is the instant the payload describes — its fetch time for a cached one, not the present.
        Every clock here is a REMAINING duration, so anchoring it to a later instant would quietly move
        the window's reset out to meet it."""
        now = time.time() if now is None else now
        rl = payload.get("rate_limit") or {}
        limit_reached = bool(rl.get("limit_reached"))
        wins = []
        for key in ("primary_window", "secondary_window"):
            w = rl.get(key)
            # An explicitly null / absent window does not apply to this account, so SKIP it — do not emit
            # an 'unknown' window that would fail-closed on a window that simply isn't there. The codex
            # usage endpoint dropped the short `secondary_window` for pro accounts, now reporting a single
            # weekly window in `primary_window` with the other null; the old positional parse read that
            # null as 'usage unknown' and pinned codex out.
            if w is None:
                continue
            # A window that IS present but is not an object is malformed, NOT 'not applicable' — coerce it to
            # an empty dict so it falls through as an 'unknown' window (fail-closed) rather than being silently
            # dropped, which would let a garbage value read as confirmed-under-pace. A present-but-well-formed
            # window that merely drops `used_percent` also classifies as 'unknown' below (the schema-drift guard).
            if not isinstance(w, dict):
                w = {}
            # The same clock check the cache expiry uses, so a window can never be paced against numbers
            # that were too broken to pin an entry on: a negative or boolean `reset_after_seconds` used to
            # compute an elapsed fraction of its own, and at 100% elapsed the budget is the whole quota,
            # so a low usage figure beside a nonsense clock read as `under-pace`.
            clocks = _codex_clocks(w)
            elapsed = None
            resets = None
            if clocks is not None:
                lim, ra = clocks
                elapsed = (lim - ra) / lim * 100
                resets = now + ra
            # Name by the window's own length, not its position: the endpoint has reordered which slot
            # carries the ~5h vs the ~7d window, and a positional label would call a weekly window 'session'.
            raw_lim = w.get("limit_window_seconds")
            name = "session" if _finite_num(raw_lim) and raw_lim <= 24 * 3600 else "weekly"
            wins.append(_classify_window(name, w.get("used_percent"), elapsed, resets, limit_reached))
        # No usable window at all ⇒ fail-closed (unavailable), never fail-OPEN on an empty all(...) that
        # is vacuously True.
        avail = bool(wins) and all(x.status == "under-pace" for x in wins) and not limit_reached
        nxt = self._next_eligible(wins, now)
        return Provider("codex", avail, "gpt-5" if avail else None, wins, None, nxt)

    # --- Claude ------------------------------------------------------------
    def _claude_creds(self) -> tuple[dict | None, bool]:
        """Returns (oauth_block, from_keychain). The block is Claude Code's {accessToken, refreshToken,
        expiresAt, ...}. On macOS the login Keychain is authoritative (the CLI stores creds there, not in
        a file), so we read it FIRST and only fall back to a file; from_keychain marks creds we must NOT
        refresh/persist, since rotating the shared token would log out the operator's claude. Reading the
        Keychain first also means a credentials file we materialize for the bubble never shadows the live
        Keychain here. On Linux the file is the store."""
        if sys.platform == "darwin":
            kc = _claude_keychain_creds()
            if kc and kc.get("claudeAiOauth"):
                return kc.get("claudeAiOauth"), True
        d = _read_json_file(claude_dir(self.cfg.home) / ".credentials.json")
        block = d.get("claudeAiOauth") if d else None
        if block:
            # On macOS a file is only a Keychain mirror sharing the one refresh token, so it must never be
            # refreshed even when the Keychain read failed; on Linux the file is the store and refreshable.
            return block, sys.platform == "darwin"
        return None, False

    def _refresh_claude_credential(self, *, force: bool = False) -> bool:
        """Rotate this worker's Claude access token when it has expired or is about to, and report
        whether the credential on disk actually changed.

        An unattended `epsiloneridani work --loop` has nobody to re-run `claude` for it, so without this a token
        expiry ends the run: every poll reads HTTP 401 and sleeps.

        OFF unless the operator sets --auto-refresh / $EPSILONERIDANI_AUTO_REFRESH=1, and that is a deliberate
        default. Both providers issue single-use refresh tokens: exchanging one retires it. EpsilonEridani can
        serialize its OWN processes on this host (the flock below), but it cannot serialize an
        interactive `claude` sharing the file, a second refresher, or a copy of the credential on another
        machine — for any of those, a rotation here logs the other one out, and only the operator knows
        whether the file is exclusively this worker's. So the default is to leave the token alone and
        report Claude unavailable, which is recoverable; the opt-in says "nothing else uses this file".

        Even when opted in it is skipped where the token still is not ours to spend:

          * macOS, where the login Keychain is the store and any file beside it shares the operator's one
            refresh token — rotating it would log out their interactive claude;
          * a credential with no real refresh token, which is exactly what a worker MIRROR is. The Docker
            deployment strips it on purpose and runs one dedicated refresher; the worker must not race it.

        `force` is for the case where the stored expiry said the token was fine and the endpoint said
        otherwise. Both paths are rate-limited by markers beside the credential, shared across every
        worker on the host, so a credential that can no longer be rotated is retried at a bounded rate
        rather than once per poll, and a rotation another process just performed is not immediately
        spent again. A failure is reported and swallowed: an unrefreshable credential still reads as an
        unavailable provider, which is the honest answer."""
        if sys.platform == "darwin" or os.environ.get("EPSILONERIDANI_AUTO_REFRESH") != "1":
            return False
        # The ORIGINAL, never the mirror the pacer reads: mirror_creds overwrites the mirror from the
        # original every cycle, so rotating the mirror would be undone and leave the real credential
        # expired. _claude_creds_source resolves the isolate_home marker for exactly this.
        prov = credential_refresh.provider("claude", credentials=self._claude_creds_source() / ".credentials.json")
        if not credential_refresh.renewable(prov):
            return False
        if not force:
            # Pre-check before taking the lock: renewal is offered on every loop poll, and the common
            # answer is "nothing to do". Reading the expiry costs one small read and no writes at all.
            expiry = credential_refresh.expires_at(prov)
            if expiry is None or expiry > time.time() + CLAUDE_REFRESH_SKEW_S:
                return False
        try:
            result = credential_refresh.refresh_if_due(
                prov,
                CLAUDE_REFRESH_SKEW_S,
                force=force,
                attempt_interval_seconds=CLAUDE_REFRESH_RETRY_S,
            )
        except (OSError, RuntimeError, ValueError) as e:
            log(f"claude credential: refresh failed ({e}) — claude stays unavailable until it is renewed")
            return False
        if result == "refreshed":
            log(f"claude credential: access token renewed ({prov.credentials})")
            return True
        return False

    def claude(self, *, refresh: bool = False, renew: bool = False) -> Provider:
        """Read the Claude usage endpoint and report whether opus may run. PURE: it reads, it never
        spends. A dashboard refresh, `epsiloneridani status`, and an `auto` selection that ends up picking
        codex must all be able to call this without making a Claude request.

        `renew` is the one exception, and it is opt-in per caller rather than a property of the read.
        Rotating an access token spends no quota, but it consumes a single-use refresh token and
        rewrites the operator's credential file, which is not something an inspection command may do
        behind their back. Only callers that are about to act on the verdict pass it: the loop driver
        pacing towards a round, the round resolving the model it will launch, and the launch stage.

        The state machine, per window and independent of the sibling window (they reset on separate
        clocks, so neither may be inferred from the other):

          active                 → paced normally, and both windows gate. Only STRICTLY under the pace
                                   budget counts as launchable; sitting on the budget is a soft block.
          absent / malformed     → HARD block naming the window and the offending condition. An
                                   unreadable quota constraint is not the same as no constraint.
          idle (recognized       → HARD block, and possibly `bootstrap_eligible`: the one condition a
          post-reset gap)          controlled side effect can clear. Acting on it is the caller's
                                   explicit decision (authorize_claude_launch), never a read's.
        """
        # Renew before reading, then mirror, so a rotation reaches an isolated worker's copy in the same
        # call that performed it.
        if renew:
            self._refresh_claude_credential()
        mirror_creds(self.cfg)  # re-sync the isolated copy from the operator's fresh file
        oauth, _from_keychain = self._claude_creds()
        if not oauth:
            err = f"no {claude_dir(self.cfg.home) / '.credentials.json'}"
            if sys.platform == "darwin":
                err += ' (and no "Claude Code-credentials" Keychain entry)'
            return Provider("claude", False, None, error=err)
        # The cache is keyed by the access token: a rotation to a different account changes it (forcing a
        # re-fetch); an external same-account refresh also changes it, costing one harmless extra fetch.
        # The bootstrap RESERVATION deliberately does not use this — see _claude_account_key.
        fp = self._fingerprint(oauth.get("accessToken"))
        prov, _readings = self._claude_pass(fp, oauth.get("accessToken"), refresh=refresh)
        if renew and _claude_unauthorized(prov):
            # The stored expiry said the token was live and the endpoint disagreed — a clock skew, a
            # server-side revocation, or a credential rotated behind our back. Believe the endpoint over
            # the file: rotate once (rate-limited), and re-read rather than reporting a 401 we can fix.
            if self._refresh_claude_credential(force=True):
                mirror_creds(self.cfg)
                oauth, _from_keychain = self._claude_creds()
                if oauth:
                    fp = self._fingerprint(oauth.get("accessToken"))
                    prov, _readings = self._claude_pass(fp, oauth.get("accessToken"), refresh=True)
        if renew and prov.available and oauth:
            short = self._claude_token_too_short(oauth)
            if short:
                return Provider("claude", False, None, error=short, next_eligible=time.time() + CLAUDE_REFRESH_RETRY_S)
        return prov

    def _claude_token_too_short(self, oauth: dict) -> str | None:
        """Why a launch on this token would die mid-round, or None when it would not.

        Only for a worker that renews its own login (--auto-refresh on a source that holds a refresh
        token): renewal runs CLAUDE_REFRESH_SKEW_S ahead of expiry, so a token this close to lapsing means
        the renewal just failed. Launching anyway spends a round that ends in a 401 once the token
        lapses, because the agent holds no refresh token of its own. A worker whose source is renewed by
        something else (an interactive `claude`, the Docker refresher) keeps launching as before; the
        pacer cannot know when that renewal will come."""
        if sys.platform == "darwin" or os.environ.get("EPSILONERIDANI_AUTO_REFRESH") != "1":
            return None
        source = credential_refresh.provider("claude", credentials=self._claude_creds_source() / ".credentials.json")
        if not credential_refresh.renewable(source):
            return None
        expires = oauth.get("expiresAt")
        if not isinstance(expires, (int, float)) or isinstance(expires, bool):
            return None
        left = (expires / 1000 if expires >= 100_000_000_000 else expires) - time.time()  # ms, as oauth reads it
        if left >= ROUND_TIMEOUT:
            return None
        return (
            f"claude access token expires in {max(0, int(left // 60))}m, shorter than a round "
            f"({ROUND_TIMEOUT // 60}m), and renewing it failed — not launching a round that would end in a 401"
        )

    def authorize_claude_launch(self) -> Provider:
        """The launch stage: the ONLY place a Claude request may be spent on initializing a window.

        Callers must have established, before calling, that there is concrete work to do, that the
        non-model preflight passes, and that Claude is the provider selected for that work. This
        method enforces what remains — that the sole unresolved condition is one or more recognized
        idle windows, that every other window is active WITH headroom, and that the operator's pace
        curve permits initializing a fresh window at all.

        The request is taken under a durable, cross-worker reservation, so a crash between the request
        and its outcome cannot license a second one. Afterwards the cache is dropped and a FRESH usage
        response decides: a bootstrap never grants availability by itself."""
        prov = self.claude(renew=True)  # about to spend a request: the token must be live
        if prov.available or not prov.bootstrap_eligible:
            return prov  # nothing to do, or something other than an initializable idle window blocks
        windows = list(prov.pending_bootstrap)
        # Freeze the identity across reserve/request/settle. A request can cross a wall-clock period
        # boundary (or credential lookup can transiently fail); recomputing would orphan the original
        # in-progress claim and record its outcome against a different episode.
        episode_keys = [self._episode_key(w) for w in windows]
        held, why = self._reserve_bootstrap(episode_keys)
        if not held:
            return self._reannotate(prov, windows, why)
        log(
            f"claude quota: {'/'.join(windows)} window reset and not yet initialized — sending one small "
            f"bootstrap request to open it"
        )
        ok, detail = self._claude_bootstrap_request()
        self._settle_bootstrap(episode_keys, ok, detail)
        self._forget_raw("claude")  # whatever we cached predates the request meant to change it
        if not ok:
            log(f"claude quota: bootstrap request failed ({detail}) — claude stays unavailable")
        return self.claude(renew=True)  # the fresh telemetry decides, including whether there is headroom to spend

    def _claude_pass(
        self, fp: str | None, tok: str | None, *, refresh: bool = False
    ) -> tuple[Provider, list[Reading] | None]:
        """One read of the account's usage: the usage endpoint (see _claude_endpoint_pass), or, when that
        cannot vouch for anything right now, a fresh reading from the spend journal."""
        self._claude_reading = None
        prov, readings = self._claude_endpoint_pass(fp, tok, refresh=refresh)
        if prov.available or prov.bootstrap_eligible:
            # A permissive verdict stands only if nothing newer contradicts it. The endpoint's reading may
            # be served from the cache for up to QUOTA_TTL, while every run journals what its rate-limit
            # headers said as it ends; on 2026-12-23 a worker launched on a 26-minute-old cached 80%
            # while the journal had read 100% for six minutes, and the round ran on into credits. Usage
            # only rises inside a window, so the newer reading is the better one.
            newer = self._claude_newer_journal_pass()
            if newer is not None:
                return newer
            return prov, readings
        if not _endpoint_unreadable(prov):
            return prov, readings
        journal = self._claude_journal_pass(fp)
        return (prov, readings) if journal is None else journal

    def _claude_newer_journal_pass(self) -> tuple[Provider, list[Reading]] | None:
        """The endpoint reading the last pass was paced on, with every window the journal has read
        SINCE replaced by the journal's figure; None when the journal knows nothing newer.

        Compared per window: one window's journal reading may postdate the endpoint while the other's
        does not. The merged payload is paced as of the endpoint reading's instant, the oldest of the
        figures it holds, so it is never paced later than any of them. Same scope as the journal's
        stand-in for the endpoint: not for a model-scoped weekly cap."""
        cfg = getattr(self, "cfg", None)
        reading = getattr(self, "_claude_reading", None)
        if cfg is None or reading is None or _claude_weekly_scope() is not None:
            return None
        payload, at = reading
        now = time.time()
        newest = _journal_newest(claude_spend_journal(cfg.home), now, _journal_wanted())
        newer = {
            _FLAT_KEY[w]: (used, resets)
            for w, (seen, used, resets) in newest.items()
            if seen > at and now - seen <= CLAUDE_STALE_GATE_S and resets > now
        }
        if not newer:
            return None
        prov, readings = self._from_cached_claude((_journal_payload(payload, newer), at))
        log(
            f"claude quota: the spend journal is newer than the usage reading from {int((now - at) // 60)} "
            f"min ago; pacing on its " + ", ".join(f"{key} {used:.0f}%" for key, (used, _r) in newer.items())
        )
        return prov, readings

    def _claude_journal_pass(self, fp: str | None) -> tuple[Provider, list[Reading]] | None:
        """The verdict on the spend journal's newest reading (see _journal_windows), or None when there
        is none fresh enough to stand in for the endpoint.

        Claude Code reports the account's utilization per window in the rate-limit headers of every
        response, and each run journals the last it saw, so a run that just ended knows the usage as
        well as the endpoint would, while the endpoint answers most polls with 429. The reading is held
        to the endpoint's own rules: paced as of the moment it was seen, never the present, and only
        while younger than CLAUDE_STALE_GATE_S (see _from_cached_claude). It also needs the account's
        last real payload as a template, for what the headers do not carry (credits), and fails closed
        without one."""
        cfg = getattr(self, "cfg", None)
        if cfg is None:
            return None  # no configuration, so no account and no journal (as for _shared_usage_paths)
        found = _journal_windows(claude_spend_journal(cfg.home), time.time(), CLAUDE_STALE_GATE_S)
        if found is None:
            return None
        template = self._claude_payload_template(fp)
        if template is None:
            return None
        windows, at = found
        prov, readings = self._from_cached_claude((_journal_payload(template, windows), at))
        log(
            f"claude quota: usage endpoint unreadable; pacing on the spend journal's reading from "
            f"{int((time.time() - at) // 60)} min ago ("
            + ", ".join(f"{key} {used:.0f}%" for key, (used, _r) in windows.items())
            + ")"
        )
        return prov, readings

    def _claude_payload_template(self, fp: str | None) -> dict | None:
        """The account's most recent real usage payload, of any age: this worker's own cache entry or
        the account's shared one, whichever was fetched later. Only its shape and the fields the
        rate-limit headers lack are used (see _journal_payload)."""
        candidates: list[tuple[float, dict]] = []
        own = _read_json_file(self.cache_dir / "quota-claude.json")
        if own and own.get("fp") == fp and isinstance(own.get("payload"), dict) and _finite_num(own.get("fetched_at")):
            candidates.append((own["fetched_at"], own["payload"]))
        paths = self._shared_usage_paths()
        shared = _read_json_file(paths[0]) if paths is not None else None
        if (
            shared
            and self._shared_entry_matches(shared, fp)
            and isinstance(shared.get("payload"), dict)
            and _finite_num(shared.get("fetched_at"))
        ):
            candidates.append((shared["fetched_at"], shared["payload"]))
        kept = _read_json_file(paths[0].with_name(CLAUDE_USAGE_TEMPLATE_FILE)) if paths is not None else None
        if (
            kept
            and self._shared_entry_matches(kept, fp)
            and isinstance(kept.get("payload"), dict)
            and _finite_num(kept.get("fetched_at"))
        ):
            candidates.append((kept["fetched_at"], kept["payload"]))
        return max(candidates, key=lambda c: c[0])[1] if candidates else None

    def _record_payload_template(self, fp: str | None, payload: dict, fetched_at: float) -> None:
        """Keep this payload as the account's template (CLAUDE_USAGE_TEMPLATE_FILE). Best effort, and
        replaced whole (write, then rename), so a reader never sees half of one."""
        paths = self._shared_usage_paths()
        if paths is None:
            return
        path = paths[0].with_name(CLAUDE_USAGE_TEMPLATE_FILE)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        entry = {"fp": fp, "account": self._shared_owner(), "fetched_at": fetched_at, "payload": payload}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(entry))
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError):
            try:
                tmp.unlink()
            except OSError:
                pass

    def _claude_endpoint_pass(
        self, fp: str | None, tok: str | None, *, refresh: bool = False
    ) -> tuple[Provider, list[Reading] | None]:
        """One read of the usage endpoint (cache-aware) turned into a Provider. Returns readings=None
        when no payload was obtained at all, so the caller can tell "the endpoint would not answer"
        from "the endpoint answered something we could not use".

        A payload that came from the cache is paced against the moment it was FETCHED, never the present.
        Usage only rises inside a window, so a stale figure is a lower bound; pacing it against a budget
        that has meanwhile climbed would let a reading that was over pace when taken authorize a launch
        purely because time passed, with nothing fresh to say the quota is still there."""
        cached = self._cached_claude(fp)
        if cached is not None and not refresh:
            return self._from_cached_claude(cached)
        if not tok:
            return Provider("claude", False, None, error="no claude accessToken"), None
        # Siblings on the same credential source ask one at a time; the first answer serves the rest.
        with self._shared_usage_lock() as shared:
            if shared:
                reused = self._shared_usage_reuse(fp)
                if reused is not None:
                    return reused
            return self._claude_fetch(fp, tok, share=shared)

    def _claude_fetch(self, fp: str | None, tok: str, *, share: bool) -> tuple[Provider, list[Reading] | None]:
        """The network half of _claude_pass: one request to the usage endpoint. With `share`, the
        outcome is published to sibling workers (see _shared_usage_reuse)."""
        headers = {"Authorization": f"Bearer {tok}", "anthropic-beta": CLAUDE_BETA, "User-Agent": "claude-code/2.1"}
        try:
            code, payload, retry_after = _http_get_json(CLAUDE_USAGE_URL, headers)
            observed_at = time.time()  # ONE instant for this response: parsed, paced and stored against it
        except GitHubError as e:
            # Re-read rather than reusing the tuple from before the request: a usage fetch can block for
            # its whole timeout, and an entry that was live when we set out may have passed a reset it
            # describes while we waited.
            still = self._cached_claude(fp)
            if still is not None:
                return self._from_cached_claude(still)
            return Provider("claude", False, None, error=str(e)), None
        # A 401 here is the endpoint refusing the access token. `claude()` answers it by rotating the
        # credential once and re-reading, where the token is this worker's to rotate — see
        # _refresh_claude_credential for the cases where it is not, which are the cases this error
        # survives into. Always name the status code: an auth failure, a rate-limited endpoint and a
        # server error are different problems with different fixes, and none of them is "usage unknown".
        if code != 200 or not payload:
            # Tell the siblings first, even when this worker can answer from its own cache: the
            # back-off is about the endpoint, and any worker asking before it passes only prolongs it.
            if code == 429 and share and retry_after:
                self._shared_usage_record(fp, blocked_until=observed_at + retry_after)
            still = self._cached_claude(fp) if code != 401 else None
            if still is not None:
                return self._from_cached_claude(still)
            err = f"claude usage HTTP {code}"
            if code == 401:
                err += " (access token expired or rejected; log in again)"
            elif code == 429:
                err += " (usage endpoint rate-limited)"
            elif code == 200:
                err = "claude usage response empty"
            return Provider("claude", False, None, error=err, retry_after=retry_after), None
        # A response that is not a JSON object is not a quota verdict — and .get() on it would raise
        # inside the pacer. Name it and fail closed.
        problem = _claude_payload_problem(payload)
        if problem:
            return Provider("claude", False, None, error=problem, retry_after=retry_after), None
        self._record_payload_template(fp, payload, observed_at)
        readings = _claude_readings(payload, observed_at)
        # Cache ONLY a payload that is fully resolved, and only until the first reset it describes.
        # An idle/absent/malformed payload is never pinned: re-reading it is the only thing that can
        # resolve it, and one extra fetch per poll is the cheapest part of this system.
        valid_until = _claude_valid_until(readings)
        if valid_until is not None:
            self._store_raw("claude", payload, fp, valid_until, observed_at)
            if share:
                self._shared_usage_record(fp, fetched_at=observed_at, payload=payload, valid_until=valid_until)
        notes, bootstrap_recorded = self._idle_notes(readings)
        prov = self._claude_provider(readings, notes, bootstrap_recorded=bootstrap_recorded, now=observed_at)
        self._claude_reading = (payload, observed_at)  # what the verdict was paced on (see _claude_newer_journal_pass)
        return self._credit_guard(prov, payload), readings

    @staticmethod
    def _credit_guard(prov: Provider, payload: dict) -> Provider:
        """Withhold a launch near a plan limit while the account spends credits past it (see
        CLAUDE_CREDIT_GUARD_PCT), and the window bootstrap that would open the way to one. Only ever
        narrows: a provider that authorizes neither is returned as is, and so is every provider when
        credits are off or the operator allowed them. The guarded provider authorizes neither: a
        bootstrap would only open a window whose next launch this same guard refuses."""
        if not (prov.available or prov.bootstrap_eligible) or _credits_allowed() or not _extra_usage_enabled(payload):
            return prov
        near = [w for w in prov.windows if w.used is not None and w.used >= CLAUDE_CREDIT_GUARD_PCT]
        if not near:
            return prov
        resets = [w.resets_at for w in near if w.resets_at]
        names = ", ".join(f"{w.name} {w.used:.0f}%" for w in near)
        return Provider(
            "claude",
            False,
            None,
            prov.windows,
            f"usage credits are enabled on this account and {names} is at or above "
            f"{CLAUDE_CREDIT_GUARD_PCT:.0f}%; not launching, so a round cannot run on into credits "
            f"(EPSILONERIDANI_CLAUDE_ALLOW_CREDITS=1 allows it)",
            max(resets) if resets else None,
        )

    def _from_cached_claude(self, cached: tuple[dict, float]) -> tuple[Provider, list[Reading]]:
        """A cached payload turned into a Provider AS OF ITS FETCH TIME. Both the readings and the pacing
        are taken at that instant, so serving this entry again later can only repeat the verdict it
        already supported — never improve on it because the budget line has moved on.

        A permissive verdict older than CLAUDE_STALE_GATE_S is withdrawn: it waits as unknown. What this
        does NOT do is re-examine a younger verdict that was already permissive: an entry that was under
        pace when fetched still reads that way, even though its usage figure is only a lower bound and a
        sibling worker may have spent since. That is the deliberate availability trade behind the cache —
        an endpoint blip should not stop a fleet — and it is bounded by the TTL and by the loop forcing a
        read every cycle. The rule here is narrower and absolute: time alone never buys permission."""
        payload, at = cached
        self._claude_reading = (payload, at)  # what the verdict was paced on (see _claude_newer_journal_pass)
        readings = _claude_readings(payload, at)
        notes, bootstrap_recorded = self._idle_notes(readings)
        prov = self._credit_guard(
            self._claude_provider(readings, notes, bootstrap_recorded=bootstrap_recorded, now=at), payload
        )
        age = time.time() - at
        if (prov.available or prov.bootstrap_eligible) and age > CLAUDE_STALE_GATE_S:
            # Too old to authorize anything (see CLAUDE_STALE_GATE_S). Keep the windows for display, but
            # wait like an unreadable window: no model, no bootstrap, and no next_eligible, so the loop
            # polls again at its normal interval rather than sleeping toward a reset it cannot vouch for.
            prov = Provider(
                "claude",
                False,
                None,
                prov.windows,
                f"claude usage reading is {int(age // 60)} min old and could not be refreshed; "
                f"not launching on it (limit {CLAUDE_STALE_GATE_S // 60} min)",
            )
        return prov, readings

    def _cached_claude(self, fp: str | None) -> tuple[dict, float] | None:
        """A cached usage payload WITH the instant it describes, or None when it must not be served.
        Validity is BOTH conditions: the payload is fully and safely interpretable, and the wall clock has
        not yet reached any reset it represents. `_cached_raw` enforces the stored expiry; re-deriving it
        here also covers an entry written before this rule existed (and any payload whose windows no
        longer parse). A cached body that is not a JSON object is discarded outright, exactly like a
        fresh one.

        The fetch time comes back with it because a usage figure is a statement about a MOMENT. Read at a
        later one it is only a lower bound — usage never falls inside a window — so pacing it against the
        present would let a payload that was over pace when taken drift into `under-pace` on nothing but
        the clock. Callers classify it at this instant instead; see _claude_pass."""
        entry = self._cached_entry("claude", fp)
        payload = None if entry is None else entry.get("payload")
        fetched_at = None if entry is None else entry.get("fetched_at")
        if payload is None or not _finite_num(fetched_at):
            return None
        if _claude_payload_problem(payload) is not None:
            return None
        # Derive the deadline and check it has not PASSED, not merely that it exists. `_cached_entry`
        # enforces whatever expiry was stored, but an entry written before that rule carries none — and a
        # reading stays `active` for CLAUDE_RESET_SKEW_S past its reset, so "still parses" is not "still
        # describes this window".
        valid_until = _claude_valid_until(_claude_readings(payload))
        if valid_until is None or time.time() >= valid_until:
            return None
        return payload, float(fetched_at)

    def _claude_provider(
        self,
        readings: list[Reading],
        notes: dict[str, str] | None = None,
        *,
        bootstrap_recorded: bool = False,
        now: float | None = None,
    ) -> Provider:
        """Both windows always gate: a window we cannot read blocks exactly as hard as one that is
        exhausted. `notes` supplies the bootstrap phase for idle windows, and `now` the instant the
        readings describe (a cached payload's fetch time, not the present — see _claude_pass).

        `bootstrap_eligible` is decided here, purely, so that every caller sees the same verdict and
        none of them has to act on it. It requires ALL of: at least one idle window; every non-idle
        window active with positive headroom (a sibling at budget, over pace, exhausted, absent or
        malformed forbids it — we would be spending against a constraint we cannot honour or cannot
        read); and a pace curve under which a fresh window has budget at all."""
        notes = notes or {}
        wins = [_window_from_reading(r, notes.get(r.window), now) for r in readings]
        err = None
        if wins and all(w.status == STATE_ABSENT for w in wins):
            # Not one recognizable record in the whole body: this is not a quota reading at all — the
            # schema moved, or we were handed something that isn't the usage response.
            err = "claude usage response schema unsupported (no session or weekly record)"
        avail = bool(wins) and all(w.status == STATUS_UNDER_PACE for w in wins)
        idle = [w.name for w in wins if w.status == STATE_IDLE]
        others_ok = all(w.status == STATUS_UNDER_PACE for w in wins if w.status != STATE_IDLE)
        # A live ledger record means this episode already has a request in flight or completed. Keep
        # the parent loop asleep as well as refusing the launch-stage reservation: otherwise it would
        # repeatedly pay for a deep GitHub survey only to discover the same reservation again.
        eligible = bool(idle) and others_ok and not bootstrap_recorded and _idle_init_block() is None
        return Provider(
            "claude",
            avail,
            "opus" if avail else None,
            wins,
            err,
            self._next_eligible(wins, now),
            None,
            eligible,
            idle if eligible else [],
        )

    def _claude_from_payload(self, payload: dict) -> Provider:
        """Provider straight from a payload, with no cache, reservation or bootstrap — the pure parse.
        One instant for the parse and the pacing, as everywhere else: two readings of the clock would let
        the windows and the schedule disagree about when 'now' was."""
        now = time.time()
        return self._claude_provider(_claude_readings(payload, now), now=now)

    def _reannotate(self, prov: Provider, windows: list[str], note: str) -> Provider:
        """Re-render `prov` with a different account of its idle windows (e.g. why a reservation was
        refused), leaving every other window untouched."""
        wins = [
            Window(w.name, w.used, w.elapsed, w.resets_at, w.status, w.budget, note)
            if (w.name in windows and w.status == STATE_IDLE)
            else w
            for w in prov.windows
        ]
        return Provider("claude", False, None, wins, prov.error, prov.next_eligible, prov.retry_after, False, [])

    # --- the bounded post-reset bootstrap -----------------------------------
    def _idle_notes(self, readings: list[Reading]) -> tuple[dict[str, str], bool]:
        """What to say about each idle window, given what the shared ledger remembers about this idle
        episode. These are the states an operator needs to tell apart: nothing tried yet (and whether
        their own pace curve is what forbids trying), a request that went through but whose window
        still isn't reporting, and a request that failed outright."""
        notes = {}
        recorded = False
        ledger = self._read_bootstrap_ledger()
        for r in readings:
            if r.state != STATE_IDLE:
                continue
            rec = ledger.get(self._episode_key(r.window))
            if not isinstance(rec, dict):
                notes[r.window] = _idle_phrase(r)
                continue
            recorded = True
            if rec.get("state") == "in-progress":
                notes[r.window] = "bootstrap in progress (another worker holds the reservation)"
            elif rec.get("ok"):
                notes[r.window] = "bootstrap attempted; awaiting fresh usage"
            else:
                notes[r.window] = f"bootstrap failed: {rec.get('detail') or 'unknown error'}"
        return notes, recorded

    # The reservation lives beside the CREDENTIALS, not under state/<worker-id>/: every worker measuring
    # the same Claude account must contend for the same record, including workers with isolated $HOMEs
    # (which record where their credentials were seeded from) and workers from other checkouts.
    def _claude_creds_source(self) -> Path:
        """The canonical credential location this worker is measuring — the operator's real claude dir
        even when running under an isolated $HOME (isolate_home leaves a .epsiloneridani-creds-source marker)."""
        return claude_creds_source(self.cfg.home)

    def _claude_login_account(self) -> str | None:
        """The account UUID this worker's Claude login belongs to (see claude_login_account)."""
        return claude_login_account(self.cfg.home)

    def _claude_shared_dir(self) -> Path:
        """The directory whose quota state (shared reading, bootstrap reservation) this worker shares:
        its account's, when the login names the account, so separate logins for one account share it;
        otherwise beside the credential source, which only workers mirroring that one login share."""
        return claude_quota_dir(self.cfg.home)

    def _claude_account_key(self) -> str:
        """A stable identity for the Claude ACCOUNT, used to scope the shared bootstrap reservation.

        Deliberately NOT the access-token fingerprint the cache uses: an ordinary token refresh rotates
        that without changing either the account or the reset episode, which would silently hand every
        worker a fresh bootstrap allowance. We prefer a real account identifier when the credential
        exposes one; Claude Code's oauth blob usually does not, in which case we fall back to the
        canonical credential-source PATH. LIMITATION of that fallback: it serializes workers that share
        a credential file (the fleet case this exists for), but two hosts with separate copies of the
        same account cannot see each other's reservations and may each spend one bootstrap request."""
        oauth, _kc = self._claude_creds()
        for key in ("accountUuid", "account_uuid", "accountId", "organizationUuid", "emailAddress"):
            val = (oauth or {}).get(key)
            if isinstance(val, str) and val:
                return f"account:{val}"
        for key in ("account", "organization"):
            blk = (oauth or {}).get(key)
            if isinstance(blk, dict):
                for sub in ("uuid", "id", "email_address"):
                    if isinstance(blk.get(sub), str) and blk[sub]:
                        return f"account:{blk[sub]}"
        login_account = self._claude_login_account()
        if login_account:
            return f"account:{login_account}"
        return f"creds:{self._claude_creds_source()}"

    def _episode_key(self, window: str) -> str:
        """Identify the idle EPISODE a reservation covers: the account, the window kind, and which
        window-length period of the clock we are in.

        An idle window reports no reset clock, so it cannot name its own episode; the period index is
        derived from the window's own fixed length, which is the same figure every worker computes.
        What this buys, honestly stated: at most one bootstrap request per account per window-length
        period, across workers and across crashes. An idle window straddling a period boundary can cost
        a second request — bounded, and far from the unbounded per-poll spend a request-then-record
        sequence allows."""
        period = int(time.time() // _WINDOW_S[window])
        return f"{self._claude_account_key()}|{window}|{period}"

    def _bootstrap_paths(self) -> tuple[Path, Path]:
        """(ledger, lock) for the shared reservation."""
        d = self._claude_shared_dir()
        return d / CLAUDE_BOOTSTRAP_FILE, d / "bootstrap.lock"

    @contextmanager
    def _bootstrap_lock(self):
        """Exclusive, cross-process hold on the shared reservation, or None when it cannot be taken.
        A lock we cannot take or a directory we cannot create yields None and the caller FAILS CLOSED:
        an unenforceable reservation must not license a request."""
        ledger, lockpath = self._bootstrap_paths()
        fd = None
        try:
            ledger.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lockpath, os.O_CREAT | os.O_WRONLY, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            yield None
            return
        try:
            yield ledger
        finally:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                except OSError:
                    pass

    def _read_bootstrap_ledger(self) -> dict:
        """The shared ledger's live records (stale in-progress reservations dropped). Read without the
        lock: a torn read degrades to 'no record', and every decision that MATTERS re-reads under it."""
        ledger, _lock = self._bootstrap_paths()
        d = _read_json_file(ledger)
        if not isinstance(d, dict):
            return {}
        now = time.time()
        live = {}
        for key, rec in d.items():
            if not isinstance(rec, dict):
                continue
            age = now - (rec.get("at") or 0)
            if rec.get("state") == "in-progress":
                # A worker that died mid-request leaves this behind; let it expire, generously, so the
                # window is retried eventually but never while a real request may still be in flight.
                if age < CLAUDE_BOOTSTRAP_TIMEOUT_S + CLAUDE_BOOTSTRAP_STALE_MARGIN_S:
                    live[key] = rec
            elif age < CLAUDE_BOOTSTRAP_RETRY_S:
                live[key] = rec
        return live

    def _reserve_bootstrap(self, episode_keys: list[str]) -> tuple[bool, str]:
        """Claim the right to make ONE bootstrap request for these windows, BEFORE making it.

        The reservation is written and fsynced under an exclusive lock, so a crash between the claim and
        the request cannot be mistaken for 'nobody has tried' — the opposite ordering (request first,
        record after) cannot bound anything, because the request is the part that survives the crash.
        Returns (held, why-not)."""
        with self._bootstrap_lock() as ledger:
            if ledger is None:
                return False, "bootstrap reservation unavailable (cannot lock the shared ledger)"
            live = self._read_bootstrap_ledger()
            for key in episode_keys:
                rec = live.get(key)
                if isinstance(rec, dict):
                    if rec.get("state") == "in-progress":
                        return False, "bootstrap in progress (another worker holds the reservation)"
                    if rec.get("ok"):
                        return False, "bootstrap attempted; awaiting fresh usage"
                    return False, f"bootstrap failed: {rec.get('detail') or 'unknown error'}"
            claimed = dict(live)
            for key in episode_keys:
                claimed[key] = {"state": "in-progress", "at": int(time.time())}
            try:
                _write_json_atomic(ledger, claimed)  # temp file + fsync + atomic rename
            except OSError as e:
                return False, f"bootstrap reservation unavailable (cannot record it: {e})"
        return True, ""

    def _settle_bootstrap(self, episode_keys: list[str], ok: bool, detail: str) -> None:
        """Replace the in-progress reservation with its outcome."""
        with self._bootstrap_lock() as ledger:
            if ledger is None:
                return  # the reservation expires on its own; we never re-request while it is live
            records = self._read_bootstrap_ledger()
            for key in episode_keys:
                records[key] = {
                    "state": "done",
                    "at": int(time.time()),
                    "ok": bool(ok),
                    "detail": detail,
                }
            try:
                _write_json_atomic(ledger, records)
            except OSError:
                pass

    def _bootstrap_spec(self) -> tuple[list[str], dict, str]:
        """(argv, env, cwd) for the bootstrap request — built separately from running it so the
        isolation it depends on is directly testable.

        cwd is a genuine throwaway temp directory OUTSIDE any checkout: the working directory is what
        decides which CLAUDE.md, settings, hooks and MCP config a `claude` turn loads, and the point of
        this request is to be one minimal subscription-authenticated turn and nothing else.

        The environment keeps exactly what identifies the account being measured — $HOME and
        $CLAUDE_CONFIG_DIR, so the request bills the same credentials the pacer just read — and drops
        every alternative authentication or provider route. Measuring one account while spending
        another (or an API key, or Bedrock/Vertex/Foundry) would make the whole reading meaningless."""
        import shlex
        import tempfile

        argv = [*(shlex.split(CLAUDE_CMD) or ["claude"]), "-p", CLAUDE_BOOTSTRAP_PROMPT]
        # Open the window this worker will actually spend: a worker paced on a model-scoped weekly
        # (EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE) needs a turn on THAT model, or the scoped cap stays
        # idle and the bootstrap retries forever while the default model's window opens instead.
        model = (os.environ.get("EPSILONERIDANI_AUTHORING_CLAUDE_MODEL") or "").strip()
        if model:
            argv += ["--model", model]
        env = {k: v for k, v in os.environ.items() if k not in CLAUDE_BOOTSTRAP_DROP_ENV}
        return argv, env, tempfile.mkdtemp(prefix="epsiloneridani-quota-bootstrap-")

    def _claude_bootstrap_request(self) -> tuple[bool, str]:
        """ONE small `claude -p` turn, purely to open a window the endpoint reports as reset but not
        yet initialized. Deliberately the smallest real request we can make, not a round: a round is
        unbounded spend against a quota window we currently cannot read.

        It doubles as a safety check — if the window has NOT actually reset, this request is refused by
        the provider, we record the failure and stay blocked. So the bootstrap can never unlock
        spending by itself; it can only produce telemetry, and the fresh telemetry decides."""
        argv, env, cwd = self._bootstrap_spec()
        try:
            p = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=CLAUDE_BOOTSTRAP_TIMEOUT_S,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return False, f"{argv[0]} timed out after {CLAUDE_BOOTSTRAP_TIMEOUT_S}s"
        except FileNotFoundError:
            return False, f"{argv[0]} not found on PATH"
        except OSError as e:
            return False, f"could not run {argv[0]}: {e}"
        finally:
            shutil.rmtree(cwd, ignore_errors=True)
        if p.returncode != 0:
            return False, f"{argv[0]} exited {p.returncode}{_tail_detail(p.stderr or p.stdout)}"
        return True, "ok"

    @staticmethod
    def _next_eligible(windows: list[Window], now: float | None = None) -> float | None:
        # Earliest moment a wait actually fixes something, over the windows currently blocking on TIME.
        # An exhausted window needs its reset. A window held by the PACE line does not: its usage is
        # fixed while we wait and the budget climbs, so it frees itself partway through the window (see
        # _pace_free_at). Waiting for the reset there parks a worker with quota in hand.
        #
        # `now` must be the instant the windows were OBSERVED, not the present, or the elapsed% and the
        # seconds-to-reset it is paired with describe different moments and the answer is neither
        # correct nor stable: re-reading one cached snapshot would move the wake-up every time.
        soon: list[float | None] = []
        now = time.time() if now is None else now
        for w in windows:
            if w.status in (STATUS_AT_BUDGET, STATUS_OVER_PACE):
                paced = _pace_free_at(w, now)
                soon.append(w.resets_at if paced is None else paced)
            elif w.status == STATUS_EXHAUSTED:
                soon.append(w.resets_at)
        blocked = [t for t in soon if t]
        return min(blocked) if blocked else None

    # --- selection ---------------------------------------------------------
    def _gemini_token_record(self) -> dict | None:
        """The `token` block of the first antigravity-oauth-token that has an access token."""
        candidates = [
            gemini_dir(self.cfg.home) / "antigravity-cli" / "antigravity-oauth-token",
            _host_home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
            Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
        ]
        for p in candidates:
            d = _read_json_file(p)
            if d and isinstance(d, dict):
                tok = d.get("token")
                if isinstance(tok, dict) and tok.get("access_token"):
                    return tok
        return None

    def _gemini_token(self) -> str | None:
        """Read access token from antigravity-oauth-token if present."""
        tok = self._gemini_token_record()
        return str(tok["access_token"]) if tok else None

    def _gemini_token_due(self) -> bool:
        """Whether the stored Antigravity token has expired or is about to. An unknown expiry is not
        due: the usage read is then the judge, and a 401 from it renews."""
        tok = self._gemini_token_record()
        expiry = _parse_rfc3339(tok.get("expiry")) if tok else None
        return expiry is not None and expiry <= time.time() + GEMINI_RENEW_SKEW_S

    def _renew_gemini_credential(self) -> bool:
        """Have `agy` renew the Antigravity access token, and report whether the token on disk changed.
        See GEMINI_RENEW_RETRY_S for why this exists and why it is on by default. A failure is logged
        and swallowed: gemini then stays unavailable, which is the honest answer."""
        if _gemini_no_renew():
            return False
        agy = shutil.which("agy")
        if not agy:
            return False
        marker = Path(self.cache_dir) / "gemini-renew-attempt"
        try:
            if time.time() - marker.stat().st_mtime < GEMINI_RENEW_RETRY_S:
                return False
        except OSError:
            pass
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        except OSError as e:
            log(f"gemini credential: cannot record the renewal attempt ({e}) — not renewing")
            return False
        before = self._gemini_token()
        try:
            # The quota cache as cwd: `agy` registers its working directory, and the operator's home
            # is not a directory it should be handed.
            r = subprocess.run(
                [agy, "models"],
                cwd=marker.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=GEMINI_RENEW_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            log(f"gemini credential: `agy models` failed ({e}) — gemini stays unavailable until it is renewed")
            return False
        after = self._gemini_token()
        if after and after != before:
            log("gemini credential: access token renewed (via `agy models`)")
            return True
        log(
            f"gemini credential: `agy models` exited {r.returncode} without renewing the token — "
            "gemini stays unavailable until someone logs in to agy again"
        )
        return False

    def _cached_gemini(self, fp: str | None) -> tuple[dict, float] | None:
        entry = self._cached_entry("gemini", fp)
        payload = None if entry is None else entry.get("payload")
        at = None if entry is None else entry.get("fetched_at")
        if not isinstance(payload, dict) or not _finite_num(at):
            return None
        valid_until = _gemini_valid_until(payload, float(at))
        if valid_until is None or time.time() >= valid_until:
            return None
        return payload, float(at)

    def _gemini_from_payload(self, payload: dict, now: float | None = None) -> Provider:
        now = time.time() if now is None else now
        if not isinstance(payload, dict):
            return Provider("gemini", False, None, error="gemini usage response malformed")
        qi = _gemini_quota_info(payload)
        model = AUTHORING_DEFAULTS.get("gemini", ("gemini-3.1-pro-high", "high"))[0]
        if not qi:
            return Provider("gemini", False, None, error="gemini usage response schema unsupported (no quotaInfo)")

        rem = qi.get("remainingFraction")
        reset_time = qi.get("resetTime")
        resets_at = _parse_iso(reset_time) if isinstance(reset_time, str) else None

        if not _finite_num(rem) or resets_at is None:
            w = Window("session", None, None, resets_at, "unknown", detail="unparseable quotaInfo")
            return Provider("gemini", False, None, [w])

        rem_f = float(rem)
        used = round(max(0.0, min(100.0, (1.0 - rem_f) * 100.0)), 4)
        limit_reached = rem_f <= 0.0 or used >= 100.0

        left = resets_at - now
        window_s = max(SESSION_WINDOW_S, left)
        elapsed = round(max(0.0, min(100.0, (window_s - max(0.0, left)) / window_s * 100.0)), 4)

        w = _classify_window("session", used, elapsed, resets_at, limit_reached)
        wins = [w]
        avail = (w.status == STATUS_UNDER_PACE) and not limit_reached
        nxt = self._next_eligible(wins, now)
        return Provider("gemini", avail, model if avail else None, wins, None, nxt)

    def gemini(self, *, refresh: bool = False, renew: bool = False) -> Provider:
        """Read Gemini usage via Antigravity backend and report whether gemini may run under pace.

        `renew`, as for Quota.claude, is for a caller about to act on the answer: it may have `agy`
        renew an expired access token (see GEMINI_RENEW_RETRY_S). An inspection command reports the
        expired token instead."""
        has_cli = bool(shutil.which("agy") or shutil.which("gemini-cli"))
        if not has_cli:
            return Provider("gemini", False, None, error="no agy or gemini-cli on PATH")

        has_key = bool(os.environ.get("GEMINI_API_KEY"))
        renewed = False
        if renew and self._gemini_token() and self._gemini_token_due():
            renewed = self._renew_gemini_credential()
        tok = self._gemini_token()
        model = AUTHORING_DEFAULTS.get("gemini", ("gemini-3.1-pro-high", "high"))[0]

        if not tok:
            if not has_key:
                return Provider("gemini", False, None, error="no GEMINI_API_KEY or ~/.gemini/antigravity-cli")
            return Provider("gemini", True, model)

        fp = self._fingerprint(tok)
        cached = self._cached_gemini(fp)
        if cached is not None and not refresh:
            return self._gemini_from_payload(*cached)

        headers = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "User-Agent": "antigravity",
        }
        url = os.environ.get("EPSILONERIDANI_GEMINI_USAGE_URL", GEMINI_USAGE_URL)
        observed_at = time.time()
        try:
            code, payload, retry_after = _http_post_json(url, headers, data=b"{}")
            if code == 401 and renew and not renewed and self._renew_gemini_credential():
                # The stored expiry said the token was fine and the endpoint said otherwise; one
                # renewal, one retry with the new token.
                tok = self._gemini_token() or tok
                fp = self._fingerprint(tok)
                headers["Authorization"] = f"Bearer {tok}"
                observed_at = time.time()
                code, payload, retry_after = _http_post_json(url, headers, data=b"{}")
        except GitHubError as e:
            still = self._cached_gemini(fp)
            if still is not None:
                return self._gemini_from_payload(*still)
            return Provider("gemini", False, None, error=str(e))

        if code != 200 or not payload:
            still = self._cached_gemini(fp) if code != 401 else None
            if still is not None:
                return self._gemini_from_payload(*still)
            err = (
                (
                    "gemini token expired and could not be renewed; log in to agy again"
                    if renew and not _gemini_no_renew()
                    else "gemini token expired; refresh left to the operator"
                )
                if code == 401
                else f"gemini usage HTTP {code}"
            )
            return Provider("gemini", False, None, error=err, retry_after=retry_after)

        valid_until = _gemini_valid_until(payload, observed_at)
        if valid_until is not None:
            self._store_raw("gemini", payload, fp, valid_until, observed_at)
        return self._gemini_from_payload(payload, observed_at)

    def choose(self, forced: str | None, *, refresh: bool = False, renew: bool = False) -> tuple[str | None, dict]:
        """Return (agent_to_run_now or None, {codex: Provider, claude: Provider}).

        forced in {codex, claude}: only that provider counts. None/'auto': codex preferred, opus
        fallback. Kiro and OpenRouter agents bypass this entirely (handled by the caller).

        `renew` is passed through to Quota.claude and Quota.gemini: a caller that is about to act on
        the answer may renew an expiring access token, an inspection command may not.
        """
        snap = {}
        if forced in (None, "auto", "codex"):
            snap["codex"] = self.codex(refresh=refresh)
        if forced in (None, "auto", "claude"):
            snap["claude"] = self.claude(refresh=refresh, renew=renew)
        if forced in (None, "auto", "gemini"):
            snap["gemini"] = self.gemini(refresh=refresh, renew=renew)
        codex_ok = snap.get("codex") and snap["codex"].available
        opus_ok = snap.get("claude") and snap["claude"].available
        gemini_ok = snap.get("gemini") and snap["gemini"].available
        if forced == "codex":
            return ("codex" if codex_ok else None), snap
        if forced == "claude":
            return ("claude" if opus_ok else None), snap
        if forced == "gemini":
            return ("gemini" if gemini_ok else None), snap
        if codex_ok:
            return "codex", snap
        if opus_ok:
            return "claude", snap
        if gemini_ok:
            return "gemini", snap
        return None, snap


def _pace_pcts(used: float, budget: float) -> tuple[str, str]:
    """`used` and `budget` at the fewest decimals (0..3) that keeps them apart, for the strict
    inequality of an over-pace window.

    Rounding both to whole percents printed a true `used > budget` as `used 8% > 8% budget`, which
    reads as a bug in the pacer rather than as what it was: 8.000 against a budget of 7.998, over by
    a few seconds of clock. Show enough precision that the relation the sentence states is visible in
    the numbers beside it."""
    for places in (0, 1, 2):
        u, b = f"{used:.{places}f}", f"{budget:.{places}f}"
        if u != b:
            return u, b
    return f"{used:.3f}", f"{budget:.3f}"


def _pace_reason(w: Window) -> str:
    """A soft pacing block: which window is holding us, how far into that window we are, the budget
    the curve allows THERE (so a custom --pace is observable), and the quota still in hand.

    The elapsed fraction is what makes the budget legible — `used 44% > 42% pace budget` is arbitrary
    until you know it is 62% of the way through the session window, and an operator comparing this
    against their own usage readout otherwise has no way to tell that the second number is a pace line
    and not a quota one. `at budget` and `ahead of pace` are different situations: the first is waiting
    for the budget line to rise, the second for usage to fall behind it again."""
    at_budget = w.status == STATUS_AT_BUDGET
    if w.used is None or w.budget is None:
        detail = ""
    else:
        # at-budget is exact equality by construction (see _classify_window), so it needs no widening.
        u, b = (f"{w.used:.0f}", f"{w.budget:.0f}") if at_budget else _pace_pcts(w.used, w.budget)
        where = "" if w.elapsed is None else f"{round(w.elapsed)}% elapsed: "
        detail = f" ({where}used {u}% {'=' if at_budget else '>'} {b}% pace budget)"
    left = "" if w.used is None else f", {max(0, round(100 - w.used))}% left"
    return f"{w.name} {'at budget' if at_budget else 'ahead of pace'}{detail}{left}"


def _window_reason(w: Window) -> str:
    """One window's blocking condition, phrased to follow its name. Prefers the specific diagnosis the
    reader recorded ("weekly limit missing from usage response", "session reset timestamp invalid",
    "session window reset; awaiting initialization") over the generic fallback — an operator cannot act
    on "usage unknown", and the failures it used to cover need completely different responses."""
    if w.status == "exhausted":
        return f"{w.name} exhausted"
    return f"{w.name} {w.detail}" if w.detail else f"{w.name} usage unknown"


def _unavail_reason(prov: Provider) -> tuple[bool, str]:
    """Why an unavailable provider can't be used, and whether the block is *soft*.

    A soft block means there is real quota left and we're only pausing to pace the burn (over-pace) —
    distinct from a hard block where a window is exhausted, reset-but-uninitialized, missing or
    unreadable (all fail-closed). Returns (soft, reason)."""
    gating = prov.windows or []
    # Every hard condition is reported, and hard dominates a co-occurring over-pace window: we cannot
    # tell an unreadable window is not exhausted, so a partial payload (one window known and merely
    # ahead of pace, another unreadable) must NOT read as a soft pacing pause — under --ignore-quota
    # that would fire blind into a provider we can't confirm is up.
    hard = [w for w in gating if w.status in HARD_STATUSES]
    if hard:
        return False, "; ".join(_window_reason(w) for w in hard)
    paced = [w for w in gating if w.status in SOFT_STATUSES]
    if paced:
        return True, "; ".join(_pace_reason(w) for w in paced)
    return False, "unavailable"


def _glyph(mark: str, style: str, markup: bool) -> str:
    """A status mark, styled for a Rich console or bare for a plain stream. The same line is written
    once and shown twice — the dashboard renders it, the loop driver logs it — and `print()` has no idea
    what `[yellow]` means, so an unrendered line reads `claude [yellow]?[/] (...)` on every poll."""
    return f"[{style}]{mark}[/]" if markup else mark


def quota_line(snap: dict, *, markup: bool = True) -> str:
    """One-line quota summary from a {provider: Provider} snapshot. `markup=False` for any destination
    that is not a Rich console: log(), an on-disk log, a runtime-status detail."""
    parts = []
    for name in ("codex", "claude", "gemini"):
        prov = snap.get(name)
        if prov is None:
            continue
        if prov.error:
            parts.append(f"{name} {_glyph('?', 'yellow', markup)} ({prov.error})")
        elif prov.available:
            parts.append(f"{name} {_glyph('✓', 'green', markup)} {prov.model}")
        else:
            soft, why = _unavail_reason(prov)
            glyph = _glyph("~", "yellow", markup) if soft else _glyph("✗", "red", markup)
            parts.append(f"{name} {glyph} ({why})")
    return "   ".join(parts) if parts else "quota: (not checked)"
