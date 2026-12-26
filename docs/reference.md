# `epsiloneridani work` reference

`epsiloneridani work` does one round and exits; `--loop` runs the driver. The same flag
list is in `epsiloneridani work -h`. For persistent workers, see
[the workers documentation](workers.md).

## Flags

| Flag | What it does |
| --- | --- |
| `--loop` | Run the driver: keep doing rounds, pacing against quota between them, instead of one. |
| `--only TASKS` | Restrict the round to a comma list of `rebase,bump,progress,fix-ci,fix,review,roadmap,lint-repair` (default: the whole cascade). |
| `--skip TASKS` | Drop a comma list of tasks from the cascade. Combines with `--only` by subtraction. |
| `--pr N[,N...]` | Work only on these pull requests (comma list or repeated flag; a leading `#` is accepted). A filter over what the round would already have done: it can never make a PR actionable that the survey passed over, and never bypasses branch claims, attempt budgets, the daily review cap, or a peer's in-progress review. Intersects with `--only`; `progress` and `roadmap` name no existing PR, so a targeted round drops them rather than falling through to unrelated work, and it makes no GitHub writes about PRs you did not name. When none of the named PRs are actionable the round reports why for each one and exits without progress. An empty or unreadable value (`--pr ""`, `--pr ,,`) is an error rather than silently no targeting. |
| `--until-done` | With `--loop` and `--pr`: stop (exit 0) once every named PR has merged or closed, instead of polling for ever. Checked before each round, so a round in flight finishes first; a failed GitHub lookup never stops the loop. An error without both `--loop` and `--pr`. |
| `--agent AGENT` | `auto` (default), `codex`, `claude`, `kiro`, `deepseek`, `minimax`, `gemini`, or `local`. Kiro, OpenRouter and local providers are explicit-only and unpaced. |
| `--author-model MODEL` | Exact authoring model for an explicit provider (CLI > provider environment > committed default). |
| `--author-effort EFFORT` | Authoring reasoning effort for an explicit Codex, Claude, or Kiro provider. |
| `--account EMAIL_OR_ID` | Require the Codex credential to be this account (email, or the workspace UUID `epsiloneridani doctor` prints) and refuse to run otherwise. Checks only; never switches. Needs an explicit `--agent codex`. |
| `--bubble` | Run code and review agents inside the Bubble sandbox instead of directly on the host. The outer survey and coordination, plus all progress-report rounds, remain on the host. |
| `--host` | Deprecated no-op: the host is now the default. It only warns; pass `--bubble` for the sandbox. |
| `--stream` | Stream the agent's log to the terminal instead of a file under `logs/`. |
| `--roadmap-only AREA` | The single roadmap area for roadmap rounds (empty = all areas). |
| `--roadmap-skip AREA[,AREA...]` | Roadmap areas to exclude from selection (`--roadmap-only` wins on overlap). |
| `--source PATH_OR_URL` | Supplementary local Git repository directory or Git repository URL (checked-out/default `HEAD`) for authoring a PR. A shallow snapshot is stored in worker state, refreshed on later rounds, and mounted read-only in Bubble mode. Requires the roadmap phase to be enabled and one specific `--roadmap-only AREA`; other enabled phases ignore it, and the roadmap and review quality remain authoritative. |
| `--roadmap-extra-identities LOGIN[,LOGIN...]` | Extra GitHub logins, beyond your `gh auth` identity, whose claimed intentions the worker treats as its own (won't avoid). |
| `--ignore-claims` | Don't avoid targets others have claimed on the intentions board (claim-respect is on by default). |
| `--auto-refresh` | Renew this worker's Claude access token when it expires, instead of reporting Claude unavailable until a human runs `claude` again. Off by default, and only safe when nothing else uses the same credential file — the refresh token is single-use, so the rotation logs out an interactive `claude`, a second refresher, or a copy of the credential elsewhere. See [quota and pacing](quota.md). |
| `--claude-config-dir DIR` | This worker's own Claude login (a Claude config directory with `.credentials.json`) instead of the operator's shared `~/.claude`, so renewals by other workers or an interactive `claude` cannot revoke its tokens. Create it with `epsiloneridani workers login ID`. Not on macOS. See [one Claude login per worker](workers.md#one-claude-login-per-worker). |
| `--claude-no-weekly-cap` | Declare that this Claude account has no weekly cap — some seats only ever meter the 5-hour session window, and the usage endpoint's weekly fields stay null forever rather than through a post-reset gap. Without this, that reads as an uninitialized weekly window and `claude` never goes available. See [quota and pacing](quota.md). |
| `--ignore-quota` | Ignore soft pacing for an explicit `--agent codex\|claude`; unreadable usage and provider hard limits still stop the round. Kiro and OpenRouter agents do not use the subscription pacer. |
| `--quota-cmd CMD` | External pacer, run as `<cmd> <agent>`: first stdout token = model to run, empty output or nonzero exit = wait. |
| `--pace T:B[,T:B...]` | Pacing curve as `time%:budget%` points (e.g. `0:10,50:70,90:90`): usage must remain below the interpolated budget; time 0/100 default to 0/100. Default is `60:40`; `0:0,100:100` gives the plain `used% < elapsed%` rule. |
| `--worker-id ID` | Run an independent worker under this name; any id but `default` also isolates its credential directories (`$HOME` on Linux; provider-specific Claude, Codex, and Kiro directories on macOS). |
| `--isolate-home` | Force that per-worker isolation even for the `default` id (a distinct id already implies it). |
| `--dry-run` | Survey and print the picker's decision; act on nothing. |

## Roadmap backpressure

The open-PR backpressure limit follows the roadmap scope you select. A pinned
area counts only your open PRs identified for that area; an all-areas or
automatic run counts roadmap PRs in every non-skipped area. Drafts, non-roadmap
PRs, and PRs for roadmaps outside the selected scope do not consume its authoring
limit. An open roadmap PR whose area is temporarily unknown counts conservatively
in every scope until its area label resolves.

The limit is 8 open PRs per scope by default. Set `$EPSILONERIDANI_MAX_OPEN_PRS`
to change it. That is useful when several workers author into the same scope,
or when PRs wait long for review or merge. It is per worker, so one can be
given its own value through its `workers.toml` `env` table.

## The claim namespace

Two workers must not spend two subscriptions writing the same report or fixing
the same PR. They avoid it by taking a lease before they start: a custom git ref
`refs/epsiloneridani-claims/<key>` in some repository both of them can push to, acquired
with an atomic compare-and-swap (see `scripts/claim.sh`). Which repository that
is decides how far de-duplication reaches, and the worker picks it like this:

1. `$CLAIM_REPO`, verbatim, if you set it.
2. `eic/epsiloneridani-claims`, the shared namespace, if your account can
   push there. Then you de-duplicate against every other operator.
3. Otherwise your own fork, which you can always push to. Then you de-duplicate
   across your own workers, and only those.

Push access to the shared namespace is granted automatically once you have had a
pull request merged into EpsilonEridani, and the worker accepts the invitation itself
(that repository, and no other). Until then your fleet coordinates in your fork,
so nothing waits on anybody. The shared repository holds nothing but leases: no
code, no Actions, and no relationship to write access on the canonical repo,
which no worker ever needs.

If you run several workers on one host or in several containers, they get the
same answer and coordinate with no configuration. Set `CLAIM_REPO` when you want
to pin a namespace of your own anyway, for instance to keep two fleets under
different `gh` accounts from contending with each other.

Claims are cooperative and fail-open. Honouring one only avoids duplicate work;
the guarantee that two workers cannot clobber each other's branch is the
`--force-with-lease` CAS in `git-safe-push`, which does not depend on claims at
all. So a claim that cannot be acquired (a namespace this account cannot push to,
a GitHub outage) is logged and the round proceeds unclaimed.

## Claims on the intentions board

These are a different mechanism from the leases above: a coarse, human-visible
statement of intent rather than a per-task lock.


Within an area, roadmap workers respect finer-grained claims registered by other
contributors on the [intentions board](https://github.com/leanprover-community/intentions):
an open issue in the roadmap repo labelled `intention` + `roadmap/<area>` that
someone has claimed is treated as theirs, and the worker is told not to author
it. "You" is your own `gh auth` identity. If you run workers under several
accounts, or coordinate with someone whose intentions you are fulfilling, list
those logins with `--roadmap-extra-identities` so the worker does not avoid your
own side's claims. This is cooperative and fail-open;
`--ignore-claims` or `EPSILONERIDANI_RESPECT_CLAIMS=false` opts out.

An assigned intention with the maintainer-applied `administrative-hold` label is different: every
worker avoids its scope, even when authenticated as the assignee and even with `--ignore-claims`.
Reading these holds is fail-closed, so a GitHub error stops roadmap authoring. The hold remains tied
to the normal intentions lifecycle: when its dated claim expires, the bot clears the assignee and
the hold becomes inactive.

## Codex model selection

The committed Codex authoring profile defaults to `gpt-6-sol`. Before the real
authoring task, the worker makes a tiny read-only Sol access probe and caches the
result for one hour for that worker and ChatGPT account. It selects
`gpt-6-luna` only after two consecutive structured 400, 403, or 404 rejections
that identify a model-access problem. Rate limits, server errors, context errors,
malformed output, and ordinary failures pause the round without downgrading. Both
probes are read-only, and the real authoring prompt is always executed exactly
once.

An explicit `--author-model`, `EPSILONERIDANI_AUTHORING_CODEX_MODEL`, or legacy
`EPSILONERIDANI_CODEX_MODEL` is a pin: it bypasses both the probe and the fallback.

A generic authoring override is rejected with `--agent auto`, because the model
or effort may not apply to whichever provider quota selection picks.

## Kiro exact-model selection

Kiro is explicit-only. The committed authoring default is `gpt-5.6-sol` at high
effort; `--author-model claude-opus-5` selects Kiro's current exact Opus ID.
Before either a host or Bubble launch, EpsilonEridani runs
`kiro-cli chat --list-models --format json` and requires the requested exact ID
to be present. That command sends no prompt. A missing entitlement pauses the
round instead of invoking Kiro Auto or silently downgrading.

Reviews use the independent `EPSILONERIDANI_REVIEW_KIRO_MODEL` pin, defaulting to the
same exact Sol ID. Use `KIRO_API_KEY` for headless authentication or
`kiro-cli login` for a persisted browser login.

## Local models

`--agent local` runs [`pi`](https://github.com/badlogic/pi-mono) against a
self-hosted, OpenAI-compatible endpoint, such as vLLM behind a LiteLLM proxy
on a cluster node. The endpoint is described by an env file that the serving
side rewrites whenever it moves. Point `$EPSILONERIDANI_LOCAL_ENDPOINT_FILE` at it:

```sh
export OPENAI_BASE_URL="http://10.0.33.174:4000/v1"   # or OPENAI_API_BASE
export OPENAI_API_KEY="sk-..."
export OPENAI_MODEL="my-local-model"                  # the alias the proxy serves
```

The worker parses the file without running it, and re-reads it every round,
so a serving job that lands on another node is picked up without a restart.

There is no subscription to pace against. Before each round the loop probes
`/v1/models`. While the file is absent (the serving job removes it when it
ends), the endpoint does not answer, or it does not list the model, the worker
waits instead of launching a round. Only an unset
`$EPSILONERIDANI_LOCAL_ENDPOINT_FILE` or a file without a base URL stops it. When the proxy is LiteLLM, the
log also names the weights behind the alias (for example
`my-local-model → Qwen/Qwen3-Coder-Next`), so it is clear which model wrote
a change even when the alias is reused for different weights.

Each round gets a private pi config directory with a generated `models.json`.
The key reaches pi only through `$EPSILONERIDANI_LOCAL_API_KEY` in its
environment, never in a file, and `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` are
removed. `--author-model` (or `$EPSILONERIDANI_AUTHORING_LOCAL_MODEL`)
overrides the file's alias. Effort is not supported.

Limits, for now:

- **Authoring only.** Reviews go through the review engine, which has no local
  provider, so `--agent local` needs an explicit `--only` without `review`
  (e.g. `--only fix-ci,lint-repair` or `--only roadmap`).
- **Host only.** `--bubble` is refused: the endpoint is usually on an internal
  address the sandbox's egress proxy cannot reach.

`pi` and Node can live in the worker's own venv (`pip install nodeenv`,
`nodeenv -p --prebuilt`, then `npm install -g @mariozechner/pi-coding-agent`).
The worker then finds `pi` beside its interpreter and launches it with that
venv's `node`, without putting the venv's `bin/` on the agent's `PATH`.
`$EPSILONERIDANI_PI` names another `pi`.

The availability probe also checks that the server accepts tool calls. pi drives every round
through tools, so a vLLM started without `--enable-auto-tool-choice` and the model's
`--tool-call-parser` counts as unavailable (the worker waits and logs why) rather than failing
rounds against PRs. Each round tells pi the server's real context window. vLLM states its
`max_model_len` when it refuses an impossible `max_tokens`, and the worker reads it from there.
It falls back to 32768 when the server does not say, and `$EPSILONERIDANI_LOCAL_CONTEXT` pins it.

## Credit usage

`epsiloneridani usage [--provider kiro|openrouter] [--json]` is a prompt-free,
read-only telemetry command. `--provider` is repeatable and defaults to both.
`--kiro-burn-rate CREDITS` and `--openrouter-burn-rate USD` add estimated rounds
remaining to the report; they do not pace or select a provider. The equivalent
environment defaults are `EPSILONERIDANI_KIRO_BURN_RATE` and
`EPSILONERIDANI_OPENROUTER_BURN_RATE`.

Kiro usage comes from the CLI's ACP extension and retains fractional credit
values. OpenRouter's inference key reports key usage/limits; an optional
`OPENROUTER_MANAGEMENT_KEY` adds account-wide purchased-credit telemetry.

## Codex accounts

`--account EMAIL_OR_ID` (or `EPSILONERIDANI_ACCOUNT`) requires the Codex credential to
belong to a particular account, and exits the round before spending anything if
it does not. It checks; it never switches. This is Codex-only because its
credential carries the account identity, where `codex login status` prints only
"Logged in using ChatGPT". `epsiloneridani doctor` shows which account the current
credential is for.

To change accounts outright, `codex logout && codex login`. Two things to know:
the browser flow has no account picker, so it completes as whichever ChatGPT
account your browser is already signed into, and `codex logout` revokes the old
session rather than merely forgetting it locally.

To run EpsilonEridani on one account while your interactive `codex` keeps another, give
it a private credential directory instead of logging out:

```bash
CODEX_HOME=~/.codex-epsiloneridani codex login
CODEX_HOME=~/.codex-epsiloneridani epsiloneridani work --agent codex --account you@example.com
```

## Environment variables

Flags win over these. Most are tuning knobs with sane defaults.

| Variable | Default | Effect |
| --- | --- | --- |
| `EPSILONERIDANI_AGENT` | `auto` | Default for `--agent`. |
| `EPSILONERIDANI_ACCOUNT` | _(unset)_ | Default for `--account`. |
| `CODEX_HOME` | `~/.codex` | Codex config/credential source. Point it at a private directory to give EpsilonEridani its own Codex account without disturbing the one your interactive `codex` uses. |
| `EPSILONERIDANI_WORKER_ID` | _(unset)_ | Pin the id; when unset, `work` takes the lowest free slot, zero-padded (`worker01`, `worker02`, …). |
| `EPSILONERIDANI_FORK` | auto-created | Point at an existing fork instead of the one the worker creates. |
| `EPSILONERIDANI_ROADMAP_ONLY` | _(unset)_ | The single roadmap area for `--roadmap-only`. Unset = a fresh random area each round (falls back to all areas if the list can't be fetched); `""` = all areas. |
| `EPSILONERIDANI_ROADMAP_SKIP` | _(unset)_ | Comma-separated roadmap areas to exclude, for `--roadmap-skip`. |
| `EPSILONERIDANI_ROADMAP_EXTRA_IDENTITIES` | _(unset)_ | Comma-separated extra GitHub logins whose claimed intentions count as the worker's own. |
| `EPSILONERIDANI_RESPECT_CLAIMS` | `true` | Whether roadmap workers avoid others' claimed intentions; `false` is the same as `--ignore-claims`. |
| `EPSILONERIDANI_PR` | _(unset)_ | Comma-separated pull request numbers for `--pr`. |
| `EPSILONERIDANI_REDTEAM_MODULE` | _(unset)_ | What `--only redteam` audits: a module name pins it, a dotted prefix (`EpsilonEridani.QFT.Jets`) confines the rotation to that subtree. A name that is both means the module; a trailing dot (`EpsilonEridani.QFT.Jets.`) means the subtree. Unset = the whole library. |
| `EPSILONERIDANI_REDTEAM_DAILY_CAP` | `4` | Redteam audits one worker starts per UTC day. |
| `EPSILONERIDANI_REDTEAM_MAX_ISSUES` | `3` | Open redteam findings one module may carry at one commit; `gh-safe-issue-create` refuses the next. |
| `EPSILONERIDANI_QUOTA_CMD` | — | Default for `--quota-cmd`. |
| `EPSILONERIDANI_AUTO_REFRESH` | _(unset)_ | `1` is the same as `--auto-refresh`. |
| `EPSILONERIDANI_CLAUDE_CONFIG_DIR` | _(unset)_ | Default for `--claude-config-dir`. |
| `CLAUDE_REFRESH_SKEW_S` | `ROUND_TIMEOUT` + 1800 | How long before expiry `--auto-refresh` renews the Claude access token (seconds). |
| `EPSILONERIDANI_CLAUDE_NO_WEEKLY_CAP` | _(unset)_ | `1` is the same as `--claude-no-weekly-cap`. |
| `EPSILONERIDANI_NO_UPDATE_CHECK` | _(unset)_ | `1` stops `workers status` and the dashboard from checking PyPI for a newer release. See [upgrading](workers.md#upgrading). |
| `EPSILONERIDANI_CLAUDE_WEEKLY_SCOPE` | _(unset)_ | Model-scoped weekly cap (e.g. `Fable`) to pace the weekly window on instead of the overall weekly. See [quota and pacing](quota.md#a-model-with-its-own-weekly-budget-epsiloneridani_claude_weekly_scope). |
| `EPSILONERIDANI_GEMINI_NO_RENEW` | _(unset)_ | `1` stops the pacer from running `agy models` to renew an expired Gemini (Antigravity) access token. See [quota and pacing](quota.md#keeping-the-gemini-token-alive). |
| `EPSILONERIDANI_PACE` | _(unset)_ | Pacing curve for `--pace` (`time%:budget%` points); unset = `60:40`. |
| `EPSILONERIDANI_RESET_STAGGER_S` | `900` | Spread of the per-worker offset added to a quota-held worker's wake-up, so workers on one account do not all launch the moment a window resets; `0` turns it off (see [waking after a reset](quota.md#waking-after-a-reset)). |
| `EPSILONERIDANI_RESET_OFFSET_S` | _(computed)_ | This worker's own offset in seconds, overriding the computed one; set it per worker in `[workers.env]`. |
| `EPSILONERIDANI_STREAM` | — | `1` is the same as `--stream`. |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude config/credential source (account switching; Bubble uses a private transient handoff on macOS). |
| `ELAN_HOME` | login user's `~/.elan` | Lean toolchains, shared by every worker: an install takes a lock and lands by rename. |
| `MATHLIB_CACHE_DIR` | `<worker state>/.cache/mathlib` | Where this worker downloads Mathlib artifacts. Private, because `lake exe cache get Mathlib Physlib TauCeti` takes no lock; finished files are exchanged with the machine pool by hardlink before each round. |
| `EPSILONERIDANI_MATHLIB_POOL` | `$XDG_CACHE_HOME/mathlib`, else login user's `~/.cache/mathlib` | The pool those hardlinks go to and come from. |
| `LAKE_CACHE_DIR` | `<worker state>/.cache/lake` | Lake's own build-output cache. Per-worker: unlike a toolchain install it is written throughout a build. |
| `LAKE_ARTIFACT_CACHE` | `1` | Keep local build outputs in Lake's artifact store so later rounds can reuse them. |
| `LAKE_RESTORE_ARTIFACTS` | `1` | Copy artifact-store hits into the build directory for EpsilonEridani's post-build audits. |
| `EPSILONERIDANI_LAKE_ROOT` | _(unset)_ | Directory under which each host checkout's `.lake` lives, as `<root>/<worker id>/dot-lake`, with `.lake` a symlink to it. A `.lake` is hundreds of thousands of files; set this when the checkouts sit on a filesystem with a file-count quota (e.g. a cluster's project space) and point it at one without (e.g. node-local scratch). Before each round the worker creates the link, moves an existing real `.lake` into an empty target, keeps a link the operator pointed elsewhere (creating nothing under the root), recreates a deleted target behind its own link, and refuses to build when both a real `.lake` and a non-empty target exist. Per worker, never shared: checkouts on different PRs rewrite each other's packages and build outputs. A node-local root does not combine with an `EPSILONERIDANI_BUILD_PREFIX` that builds on another node. Host rounds only. See [where `.lake` lives](workers.md#where-lake-lives). |
| `EPSILONERIDANI_BUILD_PREFIX` | _(unset)_ | Shell words the shipped prompts put in front of every compile-heavy command (`lake build`, `lake env lean`, `lake exe axioms`, `lake exe module-system`), e.g. `srun --account=def-x --mem=64G --cpus-per-task=32 --time=1:00:00` to build on a cluster compute node instead of a resource-capped login node. Cache downloads, git and gh stay unprefixed (compute nodes often have no network). The build node must see the checkout, its `.lake` and `LAKE_CACHE_DIR` at the same paths: a `.lake` on the login node's local disk does not work with a prefix that leaves the machine. Host rounds only; unset leaves every prompt unchanged. |
| `EPSILONERIDANI_SEARCH_MCP` | _(unset)_ | **Opt-in, for testing.** Absolute path of an MCP config file (`{"mcpServers": {NAME: {"command", "args", "env"}}}`, stdio servers only) that gives the authoring agent declaration search, e.g. Loogle and LeanExplore. Claude host rounds run with `--mcp-config FILE --strict-mcp-config`, Codex host rounds with the same servers as `-c mcp_servers.…` overrides, and `roadmap.md` and `fix.md` gain one paragraph naming the servers. Other providers and Bubble rounds are unchanged. A file the worker cannot use fails the round, naming the variable. See [Declaration search (opt-in)](workers.md#declaration-search-opt-in). |
| `EPSILONERIDANI_FIX_LOCAL_REVIEW` | `1` | `0` drops the pre-push step from fix rounds: once its build is green and committed, the agent runs `scripts/review-local <pr> <blocking rubrics>` (EpsilonEridaniReview's `--local` mode) and pushes after a PASS, at most two runs a round. Host rounds only. |
| `EPSILONERIDANI_LOCAL_REVIEWER` | `claude` | The `--reviewer` that `review-local` passes to the engine. |
| `EPSILONERIDANI_PROGRESS_MIN_PRS` | `5` | `--min-prs` for a progress round's `epsiloneridani-progress plan`: the fewest merged PRs a roadmap area needs in its window before a report is written. |
| `EPSILONERIDANI_CLAUDE_CMD` | `claude` | The `claude` executable for host rounds; split as a shell word list, the usual flags appended. |
| `EPSILONERIDANI_INHERIT_CLAUDE_CONFIG` | _(unset)_ | `1` gives an isolated worker your own `CLAUDE.md`, `settings.json`, and skills instead of its own. Off by default: a round should not depend on whose config dir it ran from, and personal instructions can contradict the task prompt. |
| `EPSILONERIDANI_AUTHORING_CODEX_MODEL` / `EPSILONERIDANI_AUTHORING_CODEX_EFFORT` | `gpt-6-sol` (Luna fallback) / `high` | Codex authoring profile. An explicit model disables automatic fallback; unrelated host configuration remains available. |
| `EPSILONERIDANI_AUTHORING_CLAUDE_MODEL` / `EPSILONERIDANI_AUTHORING_CLAUDE_EFFORT` | `claude-opus-5-5` / `high` | Claude authoring profile; the default is an exact model rather than the moving `opus` alias. |
| `EPSILONERIDANI_AUTHORING_KIRO_MODEL` / `EPSILONERIDANI_AUTHORING_KIRO_EFFORT` | `gpt-5.6-sol` / `high` | Exact Kiro authoring profile. `claude-opus-5` selects Opus; Kiro Auto is never used. |
| `EPSILONERIDANI_REVIEW_CODEX_MODEL` | engine policy | Optional Codex review-model pin, independent of the authoring model. Unset preserves the review engine's own default and fallback. |
| `EPSILONERIDANI_REVIEW_KIRO_MODEL` | `gpt-5.6-sol` | Exact Kiro review-model pin, independent of authoring. |
| `EPSILONERIDANI_CODEX_MODEL` | _(deprecated)_ | Legacy fallback for the Codex authoring model only. Prefer `EPSILONERIDANI_AUTHORING_CODEX_MODEL`. |
| `DEEPSEEK_MODEL` / `MINIMAX_MODEL` | `deepseek/deepseek-v4-pro` / `minimax/minimax-m3` | OpenRouter model ids for those agents. |
| `OPENROUTER_API_KEY` | — | Required for `--agent deepseek\|minimax`; staged read-only into the bubble. |
| `OPENROUTER_MANAGEMENT_KEY` | — | Optional management key for account-wide `epsiloneridani usage` credit totals; never passed to an agent. |
| `KIRO_API_KEY` | browser login | Optional headless Kiro credential. EpsilonEridani isolates the browser store when set so the key wins deterministically. |
| `EPSILONERIDANI_KIRO_HOME` / `EPSILONERIDANI_KIRO_DATA_DIR` | per-worker when isolated | Internal redirects for Kiro settings and its platform-native browser-auth SQLite store. |
| `EPSILONERIDANI_KIRO_BURN_RATE` / `EPSILONERIDANI_OPENROUTER_BURN_RATE` | _(unset)_ | Observability-only default burn rates for `epsiloneridani usage`; never used by the loop pacer. |
| `PI_RUN` | `~/.claude/skills/pi/scripts/run.sh` | The `pi` runner for OpenRouter agents on the host. |
| `EPSILONERIDANI_LOCAL_ENDPOINT_FILE` | — | Required for `--agent local`: the env file describing the endpoint (`OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`). See [local models](#local-models). |
| `EPSILONERIDANI_PI` | `pi` on `PATH`, else beside the worker's interpreter | The `pi` executable for `--agent local`. |
| `EPSILONERIDANI_LOCAL_CONTEXT` / `EPSILONERIDANI_LOCAL_MAX_TOKENS` | the server's `max_model_len` (else `32768`) / a quarter of the window, at most `16384` | Context window and output limit declared to pi for the local model. By default the window is read from the server each round. |
| `EPSILONERIDANI_BUBBLE` | `bubble` (else `uvx` for dry-run probes only) | Override the Bubble executable. |
| `EPSILONERIDANI_BUBBLE_HOME` | per-worker cache dir | Override the private bubble home. |
| `EPSILONERIDANI_REVIEW_ENGINE_DIR` | — | Use a local `epsiloneridani-review` checkout instead of fetching the engine. |
| `EPSILONERIDANI_POLL` | `300` | Seconds between quota checks while the loop waits. |
| `EPSILONERIDANI_CLAUDE_USAGE_SHARE_S` | `300` | How old a sibling worker's Claude usage reading may be and still be reused instead of fetched (see [sharing one usage reading](quota.md#sharing-one-usage-reading)). |
| `EPSILONERIDANI_CLAUDE_STALE_GATE_S` | `600` | How old a cached Claude usage reading may be and still authorize a launch; older, a permissive reading waits as unknown (see [sharing one usage reading](quota.md#sharing-one-usage-reading)). Also bounds the age of a [spend-journal reading](quota.md#the-spend-journal) that stands in for the endpoint. |
| `EPSILONERIDANI_CLAUDE_SPEND_JOURNAL` | set by the worker | The path of the account's `spend.jsonl`, given to the host review engine so it journals each Claude call. Not an operator setting. |
| `EPSILONERIDANI_SALVAGE_DIR` | `<install>/state/salvage` | Where the unpushed work of interrupted PR rounds is kept for the PR's next round (see [README: interrupted rounds](../README.md#interrupted-rounds)). Shared by every worker of the install. |
| `EPSILONERIDANI_CLAUDE_CREDIT_GUARD_PCT` | `75` | While the account has usage credits enabled, a window at or above this percentage blocks launches until it resets (see [usage credits](quota.md#usage-credits)). |
| `EPSILONERIDANI_CLAUDE_CREDIT_STOP_PCT` | `97` | While the account has usage credits enabled, a running Claude agent or review round is stopped once a window reaches this percentage (see [usage credits](quota.md#usage-credits)). |
| `EPSILONERIDANI_CLAUDE_CREDIT_STOP_POLL_S` | `15` | How often a running round re-reads the account's spend journal for the credit stop. |
| `EPSILONERIDANI_CLAUDE_ACCOUNTS_DIR` | `<install>/state/claude-accounts` | Where workers keep quota state shared per Claude account (usage reading, its lock, bootstrap reservation) when their login names the account. Workers on separate logins for one account share it. |
| `EPSILONERIDANI_CLAUDE_ALLOW_CREDITS` | _(unset)_ | `1` lets workers launch near a plan limit even with usage credits enabled, i.e. spend credits; turns the credit guard and the credit stop off. |
| `EPSILONERIDANI_ROUND_TIMEOUT` | `5400` | Hard cap per round (seconds). |
| `EPSILONERIDANI_MAX_OPEN_PRS` | `8` | Open PRs in the selected roadmap scope at which authoring stops (see [roadmap backpressure](#roadmap-backpressure)). |
| `EPSILONERIDANI_GRACEFUL_RESTART_TIMEOUT` | `ROUND_TIMEOUT` + 600 | Seconds a graceful restart (a changed definition, `workers restart --after-round`) waits for the worker to stop between rounds before stopping it outright. |
| `EPSILONERIDANI_INTERROUND` | `20` | Minimum gap after a productive round (seconds). |
| `EPSILONERIDANI_BACKOFF_BASE` / `EPSILONERIDANI_BACKOFF_MAX` | `30` / `900` | The escalating no-progress back-off (seconds). |
| `EPSILONERIDANI_PROGRESS_GAP` | `28800` | Minimum gap between progress-report attempts (seconds; eight hours by default). |
| `EPSILONERIDANI_GH_MIN_BUDGET` | `200` | GitHub requests (REST core and GraphQL) the loop requires before launching a round; below it on either bucket, the loop waits for the hourly reset. |
| `EPSILONERIDANI_GH_INROUND_WAIT` | `900` | Cap on how long a single `gh` call waits in place for a secondary rate limit to clear (seconds). Primary limits return immediately so the loop can wait for them before another round. |
| `EPSILONERIDANI_META_TTL` | `120` | How long a cached scoreboard stays fresh (seconds). |
| `CLAIM_REPO` | automatic | The repository holding this worker's cooperative claim leases. Without an override it is the shared namespace `eic/epsiloneridani-claims` once your account can push there, and your own fork until then. See [the claim namespace](#the-claim-namespace). |
| `CLAIM_TTL` / `CLAIM_HEARTBEAT` | `1500` / `300` | Branch-claim lease TTL and heartbeat interval (seconds). |

Worker configuration paths (`EPSILONERIDANI_WORKERS_CONFIG`, `EPSILONERIDANI_CONFIG_HOME`,
`EPSILONERIDANI_WORKERS_STATE_DIR`, `EPSILONERIDANI_RUNTIME_DIR`) are documented in
[the workers documentation](workers.md).
