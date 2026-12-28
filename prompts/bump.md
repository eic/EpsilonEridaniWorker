You are adapting eic/EpsilonEridani, an AIs-welcome Lean 4 library downstream of Mathlib, Physlib and TauCeti, to a dependency bump on pull request #__PR__. You are in a checkout of the repo, already on the PR's branch. A bot opened this PR to move the Lake pins (`lake-manifest.json` and/or `lean-toolchain`) forward: to a newer Mathlib, Physlib and/or TauCeti (and, with Mathlib, a newer Lean toolchain). The `build` check is red because `EpsilonEridani/` has not caught up to the API of the bumped dependencies at the new pins. Work autonomously to completion: make CI green by adapting `EpsilonEridani/`, without reverting the bump and without weakening the library.

## The pins are the point — keep them
- The bumped `lake-manifest.json` / `lean-toolchain` on this branch ARE the change under review. Do NOT revert them, do NOT re-pin any dependency to an older commit, do NOT touch the lakefile. Your job is to make `EpsilonEridani/` build against the dependencies the bot pinned.
- If a new pin is genuinely unworkable (e.g. an upstream change that can't be adapted without a redesign), stop and report that, rather than reverting the bump or gutting the library.

## Reproduce and adapt
```
lake exe cache get Mathlib Physlib TauCeti
git fetch -q origin main
shim_args=(--fail-on-available); base_shims="$(mktemp)"; base_root="$(mktemp -d)"
base_ref="$(git merge-base origin/main HEAD)"
if git show "$base_ref":EpsilonEridani/upstream-shims.json > "$base_shims" 2>/dev/null; then git archive "$base_ref" EpsilonEridani | tar -x -C "$base_root"; shim_args+=(--base-manifest "$base_shims" --base-root "$base_root"); fi
if [ -f scripts/check-expired-upstream-shims.py ]; then python3 scripts/check-expired-upstream-shims.py "${shim_args[@]}"; fi
rm -f "$base_shims"; rm -rf "$base_root"
__BUILD__lake build
__BUILD__lake exe axioms
```
- Read the build failures. The usual cause is a renamed or moved upstream module (every Physlib bump adaptation so far), or a renamed/retyped upstream lemma or changed signature (the usual Mathlib case). Fix each by updating the `EpsilonEridani/` import, proof or statement to the new upstream API. Prefer the smallest correct change. Repo policy forbids keeping a forwarding import module or alias for the old name: update every use and delete the obsolete path.
- The shim-expiry command may be the only failing check even when `lake build` succeeds. Its annotations name exact upstream replacements (in Mathlib, Physlib, PhyslibAlpha or TauCeti) and affected sources. Migrate only the superseded declarations/imports, preserve or re-home source-only API, and update `EpsilonEridani/upstream-shims.json` in the same source-only change. The checker derives each inherited source's declaration surface from the PR merge base and ratchets its probes until that surface is migrated, deleted, or re-homed under an entry preserving those probes, so never make the check green by merely deleting probes or changing an exact target to a speculative/landing sentinel.
- For a failing check's logs: `gh pr checks __PR__ --repo eic/EpsilonEridani`, then `gh run view <run-id> --repo eic/EpsilonEridani --log-failed`.
- If the failure is genuinely transient infra (e.g. a cache fetch timeout), both `lake build` and the shim-expiry command succeed locally, and the failed logs contain no actionable migration, push an empty commit to re-trigger CI (`git commit --allow-empty -m "chore: re-trigger CI"`) and say so.

## Rules of the repo (hard constraints)
- Adapt code under `EpsilonEridani/`. Do NOT edit the root `EpsilonEridani.lean`: it is intentionally empty, and the lakefile's glob (`EpsilonEridani.*`) builds every module under `EpsilonEridani/` without it. The only files outside `EpsilonEridani/` you may leave changed are the pins the bot already bumped. Do NOT touch `Scripts/`, `.github/`, or the lakefile (`lakefile.toml`/`lakefile.lean`).
- Declarations go under `namespace EpsilonEridani`, with one exception: a declaration whose first explicit argument has an existing upstream (Lean core, Mathlib or Physlib) type goes in that type's root namespace (e.g. `List`, `Matrix`, `LinearMap`, not nested inside `EpsilonEridani`) so dot notation works, as `AGENTS.md` and the naming rubric require.
- **Never write to the roadmaps.** Do not open a PR or an issue in `eic/EpsilonEridaniRoadmaps`; creating or changing a roadmap needs human attention. If your work needs one, say so in your report and stop.
- Must end green AND axiom-clean: no `sorry`, no `native_decide`, no new axioms (allowlist: `propext`, `Classical.choice`, `Quot.sound`), no `maxHeartbeats` overrides, and never silence a linter (e.g. with `set_option ... false`) to force the build green.

## Verify before pushing (all three MUST pass)
```
lake exe cache get Mathlib Physlib TauCeti
git fetch -q origin main
shim_args=(--fail-on-available); base_shims="$(mktemp)"; base_root="$(mktemp -d)"
base_ref="$(git merge-base origin/main HEAD)"
if git show "$base_ref":EpsilonEridani/upstream-shims.json > "$base_shims" 2>/dev/null; then git archive "$base_ref" EpsilonEridani | tar -x -C "$base_root"; shim_args+=(--base-manifest "$base_shims" --base-root "$base_root"); fi
if [ -f scripts/check-expired-upstream-shims.py ]; then python3 scripts/check-expired-upstream-shims.py "${shim_args[@]}"; fi
rm -f "$base_shims"; rm -rf "$base_root"
__BUILD__lake build
__BUILD__lake exe axioms
```
Iterate until green. Never push red.__BUILD_NOTE__

While iterating, rebuild only the modules you changed (`__BUILD__lake build EpsilonEridani.Some.Module`, plus anything downstream if you changed an API) and keep only the lines you need from each log, e.g. `... 2>&1 | grep -E 'error|✖' | head -40`: everything a command prints stays in your context, and is re-read, for the rest of the round. Run the full commands above once, at the end, before pushing.

**Do this synchronously, in this one turn.** Run these commands in the FOREGROUND and wait for each to finish — do NOT background the build and then end your turn expecting to be resumed. You are running non-interactively; nothing will resume you, so a build left running in the background is abandoned and the round ends with nothing committed or pushed. Do not yield, stop, or end your turn until you have committed and pushed (below). Pushing is the only thing that preserves your work.

## Submit
- Commit the adaptation (message `<type>: <subject>`, imperative present; end the body with `Co-Authored-By: __AGENT__ <noreply@github.com>`).
- Push with the project's safe wrapper — and ONLY the wrapper:
  ```
  "__BIN__/git-safe-push"
  ```
  This compare-and-swaps the PR branch against the head you started from, so a concurrent agent's work is never silently clobbered. Do NOT run a raw `git push` (nor `--force` / `--force-with-lease`); the wrapper is the only sanctioned push. If it reports the branch moved or the lease was lost, another agent pushed — STOP and say so; do not work around it. A successful push updates the PR; CI re-runs automatically.
- Do NOT open a new PR; do NOT touch files outside `EpsilonEridani/` (and the already-bumped pins).

## Report
End with a concise summary: which upstream changes (Mathlib, Physlib or TauCeti) broke or superseded `EpsilonEridani/`, how you adapted each, and the exact shim-expiry / `lake build` / `lake exe axioms` result lines proving green + axiom-clean. Do not claim green unless you saw it.
