You are fixing FAILING CI on pull request #__PR__ of eic/EpsilonEridani, an AIs-welcome Lean 4 library downstream of Mathlib. You are in a checkout of the repo, already on the PR's branch. The `build` status is red, or the `size` status is. Work autonomously to completion: make CI green without weakening the PR.

## Find out what's actually failing
- See which checks failed and read their logs:
  - `gh pr checks __PR__ --repo eic/EpsilonEridani`
  - `gh run view <run-id> --repo eic/EpsilonEridani --log-failed` (use the run id from the failing check)
- Reproduce locally — this is the source of truth, not the log alone. The single `build` check bundles
  the sandboxed build, the audits, and the lint, so run the WHOLE suite, not just `lake build`:
  ```
  lake exe cache get Mathlib Physlib TauCeti
  git fetch -q origin main
  shim_args=(--fail-on-available); base_shims="$(mktemp)"; base_root="$(mktemp -d)"; have_base=0
  base_ref="$(git merge-base origin/main HEAD)"
  if git show "$base_ref":EpsilonEridani/upstream-shims.json > "$base_shims" 2>/dev/null; then git archive "$base_ref" EpsilonEridani | tar -x -C "$base_root"; shim_args+=(--base-manifest "$base_shims" --base-root "$base_root"); have_base=1; fi
  if [ "$have_base" = 1 ] && git diff --quiet "$base_ref" -- lake-manifest.json lean-toolchain; then shim_args+=(--only-new); fi
  if [ -f scripts/check-expired-upstream-shims.py ]; then python3 scripts/check-expired-upstream-shims.py "${shim_args[@]}"; fi
  rm -f "$base_shims"; rm -rf "$base_root"
  __BUILD__lake build
  __BUILD__lake exe axioms
  __BUILD__lake exe module-system
  bash scripts/lint-env.sh
  ```
  If `lint-env` flags a declaration that is NOT in your diff, your branch is likely behind main (CI
  overlays your `EpsilonEridani/` onto current main): merge `main` into the branch and re-check.

## If the red status is `size`
The build can be green while `size` is red: a newly added `.lean` file is over the 1000-line cap (existing files may grow to 1500). Read which file from the status description:
`gh api repos/eic/EpsilonEridani/commits/$(git rev-parse HEAD)/status --jq '.statuses[] | select(.context=="size") | .description'`
- Split that file into two or more modules along a natural seam (for example definitions and basic API, then the main theorems), each comfortably under 1000 lines, the later importing the earlier. Give every new module its own header and module docstring.
- Move declarations verbatim. Do not rename, restate, reprove or delete anything to get under the cap, and do not trim docstrings for length. A `private` declaration must stay in the module that uses it.
- Update every in-repository import of the old module, then run the full verification below.
- If the description starts with `diff-size:` instead, the whole PR is too large. Do not try to shrink it: stop and say so in your report.

## Fix it on its merits
- Diagnose the real cause (a broken proof, a renamed/missing Mathlib lemma, a linter error, an axiom-audit failure, a flaky/transient infra error). Fix the underlying problem.
- If the shim-expiry command fails, its annotations name exact upstream replacements (in Mathlib, Physlib, PhyslibAlpha or TauCeti) and affected sources. Migrate only the superseded declarations/imports, preserve or re-home source-only API, and update `EpsilonEridani/upstream-shims.json` in the same source-only change. The checker derives each inherited source's declaration surface from the PR merge base and ratchets its probes until that surface is migrated, deleted, or re-homed under an entry preserving those probes, so never make the check green by merely deleting probes or changing an exact target to a speculative/landing sentinel.
- If the failure is genuinely transient/infra (e.g. cache fetch timeout), the code and shim-expiry command are green locally, and the failed logs contain no actionable migration, do NOT hack the code — push an empty commit to re-trigger CI (`git commit --allow-empty -m "chore: re-trigger CI"`) and say so in your report.
- Prefer the smallest correct fix. If a declaration is unsalvageable, it is better to remove it than to leave the PR red — but never gut the PR into vacuity; if almost nothing survives, stop and report that rather than pushing an empty shell.

## Rules of the repo (hard constraints)
- Code goes under `EpsilonEridani/`. Do NOT edit the root `EpsilonEridani.lean`: it is intentionally empty, and the lakefile's glob (`EpsilonEridani.*`) builds every module under `EpsilonEridani/`, so there is no need to touch it. Do NOT touch `Scripts/`, `.github/`, the lakefile (`lakefile.toml`/`lakefile.lean`), or the Lake pins (`lake-manifest.json`/`lean-toolchain`) — the lakefile is human-owned, and forward Mathlib/toolchain bumps are a separate dedicated flow; keep this PR to `EpsilonEridani/`.
- Declarations go under `namespace EpsilonEridani`, with one exception: a declaration whose first explicit argument has an existing upstream (Lean core, Mathlib or Physlib) type goes in that type's root namespace (e.g. `List`, `Matrix`, `LinearMap`, not nested inside `EpsilonEridani`) so dot notation works, as `AGENTS.md` and the naming rubric require.
- **Never write to the roadmaps.** Do not open a PR or an issue in `eic/EpsilonEridaniRoadmaps`; creating or changing a roadmap needs human attention. If your work needs one, say so in your report and stop.
- Must end green AND axiom-clean: no `sorry`, no `native_decide`, no new axioms (allowlist: `propext`, `Classical.choice`, `Quot.sound`), no `maxHeartbeats` overrides, and **never silence a linter** (e.g. with `set_option ... false`) to force the build green — that defeats the point.

## Verify before pushing (ALL of these MUST pass — they are exactly what the `build` check runs)
```
lake exe cache get Mathlib Physlib TauCeti
git fetch -q origin main
shim_args=(--fail-on-available); base_shims="$(mktemp)"; base_root="$(mktemp -d)"; have_base=0
base_ref="$(git merge-base origin/main HEAD)"
if git show "$base_ref":EpsilonEridani/upstream-shims.json > "$base_shims" 2>/dev/null; then git archive "$base_ref" EpsilonEridani | tar -x -C "$base_root"; shim_args+=(--base-manifest "$base_shims" --base-root "$base_root"); have_base=1; fi
if [ "$have_base" = 1 ] && git diff --quiet "$base_ref" -- lake-manifest.json lean-toolchain; then shim_args+=(--only-new); fi
if [ -f scripts/check-expired-upstream-shims.py ]; then python3 scripts/check-expired-upstream-shims.py "${shim_args[@]}"; fi
rm -f "$base_shims"; rm -rf "$base_root"
__BUILD__lake build
__BUILD__lake exe axioms
__BUILD__lake exe module-system
bash scripts/lint-env.sh
```
Iterate until every one is green. A green `lake build` alone is NOT enough — the `build` check also
fails on an axiom-audit, module-system, or lint-env violation (e.g. a missing docstring). Never push red.__BUILD_NOTE__

While iterating, rebuild only the modules you changed (`__BUILD__lake build EpsilonEridani.Some.Module`, plus anything downstream if you changed an API) and keep only the lines you need from each log, e.g. `... 2>&1 | grep -E 'error|✖' | head -40`: everything a command prints stays in your context, and is re-read, for the rest of the round. Run the full commands above once, at the end, before pushing.

**Do this synchronously, in this one turn.** Run these commands in the FOREGROUND and wait for each to finish — do NOT background the build and then end your turn expecting to be resumed. You are running non-interactively; nothing will resume you, so a build left running in the background is abandoned and the round ends with nothing committed or pushed. Do not yield, stop, or end your turn until you have committed and pushed (below). Pushing is the only thing that preserves your work.

## Submit
- Commit the fix (message `<type>: <subject>`, imperative present; end the body with `Co-Authored-By: __AGENT__ <noreply@github.com>`).
- Push with the project's safe wrapper — and ONLY the wrapper:
  ```
  "__BIN__/git-safe-push"
  ```
  This compare-and-swaps the PR branch against the head you started from, so a concurrent agent's work is never silently clobbered. Do NOT run a raw `git push` (nor `git push --force` / `--force-with-lease`); the wrapper is the only sanctioned push. If it reports the branch moved or the lease was lost, another agent pushed — STOP and say so in your report (the next round re-syncs); do not work around it. A successful push updates the PR; CI re-runs automatically.
- Do NOT open a new PR; do NOT touch other files.

## Report
End with a concise summary: what was failing, the root cause, what you changed (or that you only re-triggered transient CI), and the exact shim-expiry / `lake build` / `lake exe axioms` result lines proving green + axiom-clean. Do not claim green unless you saw it.
