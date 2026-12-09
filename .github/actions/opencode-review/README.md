# OpenCode PR review (reusable composite action)

Read-only, automatic review of ready-for-review pull requests, run by OpenCode
on a self-hosted runner. The primary model is the paid `zai-coding-plan/glm-5.4`;
when it hits its usage limit the review falls back to keyless OpenCode free-tier
models (see the `models` input), so a capped z.ai window no longer fails reviews.

## What it does

1. The caller workflow triggers on `opened`, `reopened`, `synchronize`,
   `ready_for_review` and cancels superseded runs per PR; the reusable workflow
   skips drafts, fork PRs and Dependabot.
2. `scripts/run-review.sh` waits for host capacity (memory, load, IO pressure,
   and a review lock of `max-concurrent` slots, default 1). If the host is still
   busy after `wait-seconds` (default 600) it skips, says so on the PR, **and
   fails the check** — a PR that was not reviewed must never read green
   (issue #8: two Tickaboard #15 runs skipped at 398/584 MB free and the check
   showed SUCCESS). The busy comment explains the deliberately red check and
   how to retry; busy runs do not consume a review round and never count as
   clean for the automerge gate.
3. OpenCode runs with read-only tools: no shell, no edits, no network, no paths
   outside the workspace. It reads the diff from `.opencode-review/diff.patch`
   (git-excluded). This step gets only the z.ai key, never `GITHUB_TOKEN`.
   `models` is a chain, primary first: a quota-class failure of one model
   (429 / usage-limit / billing text in the failure detail) advances to the
   next — the free entries are keyless from inside the CLI. Other quick
   failures keep the single same-model retry; a full run timeout is never
   retried or escalated (it already held the CI slot). When the primary
   reports a quota failure a host-local breaker file makes the window's later
   reviews skip the doomed primary (`REVIEW_BREAKER_TTL`); a primary success
   clears it. The model that actually reviewed is shown in the summary.
4. `scripts/post_review.py` posts the result with the PR-scoped token: one
   summary comment edited in place on every run, plus a single `COMMENT` review
   holding inline comments for new findings that land on diff lines. It never
   approves, requests changes, merges, or pushes.
5. The summary carries a hidden machine-readable result,
   `<!-- opencode-review:result sha=<head> clean=0|1 -->`. `clean=1` means the review
   ran, the verdict is `no_issues` and there are no P0-P2 findings. The automerge gate
   reads it; the "review / review" check itself still passes regardless of findings.

`review-prompt.md` is the reusable review prompt. Design credit: the "report
only what the author would fix" bar and the P0-P3 severity scale follow the
public review guidance in OpenAI Codex
(`codex-rs/prompts/templates/review/rubric.md`, Apache-2.0); validating every
candidate before reporting it, the false-positive list and the instruction-file
check follow Anthropic's Claude Code `code-review` plugin and
`claude-code-action`. The prompt paraphrases and adapts both; it copies
neither. The credit lives here rather than in the prompt so the model does not
spend tokens on it.

## Review round cap

Bots re-reviewing every push is the dominant PR-time cost (41 of 64 PRs in the
2026-10-28 retro needed ≥2 push rounds). The action therefore stops
auto-reviewing a PR after `max-rounds` completed rounds (default 3) and says so
in the summary comment, including how to get another review (`@opencode review`,
re-run, or raise `max-rounds`).

- A round is counted when a review run completes and posts (`status=ran`),
  whether or not the model output parsed. Busy, failed, and capped posts do not
  consume a round.
- The counter lives in the summary comment (`<!-- opencode-review:round=N -->`),
  so it is per-PR, survives runner/workflow changes, and needs no extra state.
  Deleting the summary comment resets the counter to 0 (auto-review resumes).
- The pre-review cap check fails open: if the comments API is unreachable the
  review runs anyway, with a warning carrying the failure.
- The cap requires the default `github.token` posting identity: with a custom
  `github-token` whose login is not `github-actions[bot]`, every run posts a
  new comment and the counter never advances (cap stays disengaged).
- `max-rounds: "0"` disables the cap. Callers override it via the reusable
  workflow's `max-rounds` input; an empty or non-numeric value falls back to 3.

## Using it

Repos call the reusable workflow `.github/workflows/opencode-review.yml` in this
repo; see the root README for the caller and the rollout requirements
(`RUNNER` variable, `ZHIPU_API_KEY` secret).

## Versioning: `v1` is a moving tag

Callers pin `pietervw/.github/.github/actions/opencode-review@v1` (or the
reusable workflow `@v1`). `v1` is a **moving tag that tracks `main`**: it is
re-cut to the merged `main` head after every change ("Releasing a change" in
the root README), so a caller gets the current behaviour without edits — and
can also change under a caller without edits. Pin a commit SHA instead if a
repo needs to freeze behaviour.

`v2` existed briefly and was **deleted on 2026-11-03**. Branches (and open PRs
created before the re-cut) that pin `@v2` fail immediately at the *Set up job*
step with "unable to resolve action `pietervw/.github@v2`" — the tag no longer
resolves. Fix by repinning the caller to `@v1` (or a SHA) and re-running; do
not recreate `v2`.

## Tuning

Inputs: `models` (chain; `model` is a deprecated single-model pin that disables
fallback), `cli-version` (`host`, or an exact version the host must provide —
the action verifies but never installs the CLI), `prompt-file`,
`max-concurrent`, `wait-seconds`, `max-rounds`. Host gate
thresholds are environment variables on `run-review.sh`: `REVIEW_MIN_MEM_MB`
(1536), `REVIEW_MAX_LOAD_PER_CPU` (2.5), `REVIEW_MAX_IO_FULL` (25, percent of
IO "full" pressure over 10 s), `REVIEW_POLL_SEC` (30), `REVIEW_RUN_TIMEOUT_SEC`
(1200; was 720 until 2026-11-25, when glm-5.4 reviews of 20+ file PRs kept hitting it), `REVIEW_ATTEMPTS` (2, per model), `REVIEW_RETRY_BACKOFF_SEC` (30),
`REVIEW_RETRY_IF_DIED_UNDER` (180, seconds; only attempts that fail faster
than this are retried — a full-timeout run is not, to free the CI slot),
`REVIEW_BREAKER_TTL` (1800, seconds the primary is skipped after a quota
failure; 0 disables — short because a re-probe of a still-capped primary
costs seconds and the review still completes on a fallback, while a stale
breaker costs weaker free-tier reviews for its whole TTL), `REVIEW_LOCK_DIR` (`/tmp`). The default breaker file
is scoped to the primary API key (short hash) so rotating keys does not
carry breaker state over; `REVIEW_BREAKER_FILE` overrides the whole path.
`REVIEW_MEMINFO_FILE` (`/proc/meminfo`) is the memory-probe source — a test
hook so the busy path can be exercised from a fixture file without creating
real memory pressure on the host; an unreadable or unparsable probe reads
busy (0 MB), never green.

Chain walking: a quota-class failure advances immediately (no retry); any
other sub-180 s failure gets one same-model retry and then advances too; a
full run timeout stops the run (it already held the CI slot long enough).
Only a quota-class failure of the primary opens the breaker.

Time is bounded per model by its attempts: either one slow non-timeout
death (just under `REVIEW_RUN_TIMEOUT_SEC`, 1200) or two quick deaths
(< 180 s each plus 30 s backoff); a death at the full timeout exits the run
instead of advancing. So the chain's worst case is the capacity wait
(`wait-seconds`, 600) plus ~3 × 1300 s ≈ 83 min — and the job's
`timeout-minutes` (20 in the inlined callers) is the practical ceiling: a
chain of slow failures presents as a job timeout, i.e. a failed run, not a
hang. The 2100 s runner watchdog and 90-minute job timeout (which includes
queueing for the runner's single CI slot — the 5700 s worst case in the
2026-10-28 retro was queue, not run) still stand. In practice only quota
errors walk the chain, and those die in seconds; the breaker keeps later
reviews in the window from even paying that.

## Tests

```
python3 -m unittest discover -s .github/actions/opencode-review/scripts
```

Besides the posting unit tests, `test_run_review.py` drives `run-review.sh`
end to end: fixture `/proc/meminfo` files (via `REVIEW_MEMINFO_FILE`) exercise
the busy skip without starving the host, and a scripted `opencode` stub pins
the exit-code contract (busy skip fails, healthy run exits 0) plus the
retry / quota-fallback / breaker behaviour.
