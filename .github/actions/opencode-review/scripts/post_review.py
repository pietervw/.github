#!/usr/bin/env python3
"""Turn an OpenCode review run into one updatable PR summary comment plus inline comments.

Never approves, requests changes, merges, or pushes. The summary is a single issue
comment found by a hidden marker and edited in place on every run. Inline comments are
posted as one COMMENT review containing only findings that are new (by fingerprint) and
that land on lines present in the PR diff; every finding is always in the summary.

Needs GH_TOKEN (pull-requests: write) and the `gh` CLI. Standard library only.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

SUMMARY_MARKER = "<!-- opencode-review:summary -->"
# Completed review rounds posted for this PR; the auto-review cap counts these.
ROUND_MARKER_FMT = "<!-- opencode-review:round={n} -->"
ROUND_RE = re.compile(r"<!-- opencode-review:round=(\d+) -->")
# Machine-readable verdict for the automerge gate: "sha" is the reviewed commit, "clean" is 1 or 0.
RESULT_MARKER_FMT = "<!-- opencode-review:result sha={sha} clean={clean} -->"
FINGERPRINT_RE = re.compile(r"<!-- opencode-review:fp=([0-9a-f]{12}) -->")
REVIEW_BLOCK_RE = re.compile(r"<<<REVIEW_JSON\s*(.*?)\s*REVIEW_JSON>>>", re.DOTALL)
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
SEVERITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
SEVERITY_LABEL = {"P0": "Blocker", "P1": "High", "P2": "Medium", "P3": "Low"}
MIN_CONFIDENCE = 0.6
MAX_FINDINGS = 10


def collect_text(events_path):
    """Concatenate the text parts of an `opencode run --format json` event stream."""
    parts = []
    try:
        with open(events_path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") == "text":
                    parts.append(event.get("part", {}).get("text", ""))
    except OSError:
        pass
    return "\n".join(parts)


def _parse_json_object(raw):
    """Parse a review-JSON candidate, or None if it is not a JSON object."""
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _scan_loose_review(text):
    """Return the last balanced JSON object that looks like a review, or None.

    Fallback for fallback-tier models that drop the REVIEW_JSON markers or
    mangle the fence style (e.g. '''json instead of ```json): scan string-aware
    for {...} spans and keep the last one carrying the required keys. Prose
    with stray braces parses to nothing or lacks the keys, so it is skipped.
    """
    best = None
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start >= 0:
                data = _parse_json_object(text[start:i + 1])
                if data is not None and "summary" in data and "verdict" in data:
                    best = data
                start = -1
    return best


def extract_review(text):
    """Return the review JSON object from the model output, or None.

    Prefers the last <<<REVIEW_JSON ... REVIEW_JSON>>> marker block; if that is
    missing or unparseable, falls back to a balanced-brace scan so weaker
    fallback-tier models still render (they must emit summary+verdict keys).
    """
    blocks = REVIEW_BLOCK_RE.findall(text)
    if blocks:
        data = _parse_json_object(blocks[-1])
        if data is not None:
            return data
    return _scan_loose_review(text)


def clean_findings(review):
    """Keep well-formed, confident findings, most severe first, capped."""
    kept = []
    for item in review.get("findings") or []:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity", "")).upper()
        path = item.get("path")
        line = item.get("line")
        try:
            confidence = float(item.get("confidence", 0))
        except (TypeError, ValueError):
            confidence = 0.0
        if severity not in SEVERITY_ORDER or confidence < MIN_CONFIDENCE:
            continue
        if not isinstance(path, str) or not path or not isinstance(line, int) or line < 1:
            continue
        kept.append({
            "severity": severity,
            "category": str(item.get("category", "general")),
            "title": str(item.get("title", "")).strip()[:120] or "Untitled finding",
            "body": str(item.get("body", "")).strip(),
            "path": re.sub(r"^(\./|/)+", "", path),
            "line": line,
            "confidence": confidence,
        })
    kept.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], -f["confidence"]))
    return kept[:MAX_FINDINGS]


def is_clean(status, review, findings):
    """True only for a completed, parsed review that found nothing at P0-P2.

    Deliberately strict: a skipped, failed, unparseable or blocking review is never clean,
    and neither is an `issues_found` verdict even if its findings were filtered out by the
    confidence bar. P3 findings alone do not stop a `no_issues` verdict from being clean.
    """
    if status != "ran" or review is None or review.get("verdict") != "no_issues":
        return False
    return not any(f["severity"] in ("P0", "P1", "P2") for f in findings)


def fingerprint(finding):
    """Stable across pushes: line numbers move, the issue identity does not."""
    key = "|".join([finding["path"], finding["severity"], finding["category"],
                    re.sub(r"\W+", " ", finding["title"].lower()).strip()])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def diff_lines(files):
    """Map path -> set of new-file line numbers that appear in the PR diff."""
    result = {}
    for entry in files:
        lines = set()
        current = None
        for row in (entry.get("patch") or "").splitlines():
            hunk = HUNK_RE.match(row)
            if hunk:
                current = int(hunk.group(1))
                continue
            if current is None or row.startswith("\\"):
                continue
            if row.startswith("-"):
                continue
            lines.add(current)
            current += 1
        result[entry["filename"]] = lines
    return result


def finding_markdown(finding, link=None, with_fingerprint=False):
    where = f"[`{finding['path']}:{finding['line']}`]({link})" if link else f"`{finding['path']}:{finding['line']}`"
    text = (f"**{finding['severity']} · {finding['category']}** — **{finding['title']}**\n\n"
            f"{finding['body']}\n\n{where}")
    if with_fingerprint:
        text += f"\n\n<!-- opencode-review:fp={fingerprint(finding)} -->"
    return text


def render_summary(args, status, reason, review, findings, raw_text, round_num=None, round_cap=None):
    short = args.sha[:7]
    result = RESULT_MARKER_FMT.format(sha=args.sha, clean=int(is_clean(status, review, findings)))
    head = [SUMMARY_MARKER, result, "## OpenCode review", ""]
    if round_num is not None:
        head.insert(1, ROUND_MARKER_FMT.format(n=round_num))
    meta = f"Commit `{short}`"
    if getattr(args, "model", ""):
        meta += f" · model `{args.model}`"
    if getattr(args, "note", ""):
        meta += f" · {args.note}"
    if round_num is not None and round_num >= 1:
        cap = f" of {round_cap}" if round_cap else ""
        meta += f" · review round {round_num}{cap}"
    if args.run_url:
        meta += f" · [workflow run]({args.run_url})"
    head += [meta, ""]
    foot = ["", "---",
            "_Automated, advisory review. It does not approve, block, or change this PR, and it is "
            "refreshed on every push._"]

    if status == "capped":
        cap = getattr(args, "max_rounds", 0) or "the configured"
        stopped = (f"after {round_num} completed review round{'s' if round_num != 1 else ''}"
                   if round_num and round_num >= 1 else "at the round cap")
        foot = ["", "---", "_Automated, advisory review. It does not approve, block, or change this PR._"]
        body = [f"**Auto-review stopped** {stopped} (cap {cap}).",
                "Later pushes are not auto-reviewed. To get another one, raise `max-rounds` in this "
                "repo's `opencode-review.yml` caller, or request a review manually (`@opencode review` "
                "in repos that have the mention workflow)."]
        return "\n".join(head + body + foot)
    if status == "busy":
        # Not the standard footer: where the review check is required, this red
        # check does block the merge — on purpose. Say so instead of implying
        # the review never blocks anything.
        foot = ["", "---",
                "_Automated, advisory review. It does not approve or change this PR. "
                "The red check is the skip itself and clears as soon as a review runs._"]
        body = [f"**Review skipped:** the review host was busy ({reason}).",
                "The check is marked failing on purpose: a PR without a review must not read green.",
                "Push a commit, mark the PR ready for review again, or re-run the workflow to retry."]
        return "\n".join(head + body + foot)
    if status == "failed":
        body = [f"**Review did not complete:** {reason or 'the review run failed'}.",
                "See the workflow run for details; this is not a clean review."]
        return "\n".join(head + body + foot)
    if review is None:
        body = ["**The reviewer produced no parseable result**, so there is nothing reliable to report. "
                "This is not a clean review, so the check is marked failing and no review round was used."]
        if raw_text.strip():
            body += ["", "<details><summary>Raw output (truncated)</summary>", "",
                     "```", raw_text.strip()[:3000].replace("```", "'''"), "```", "", "</details>"]
        return "\n".join(head + body + foot)

    verdict = {"no_issues": "No issues found",
               "issues_found": "Issues found",
               "blocking_issues": "Blocking issues found"}.get(review.get("verdict"), "Review complete")
    if findings and review.get("verdict") == "no_issues":
        verdict = "Issues found"
    body = [f"**{verdict}.** {str(review.get('summary', '')).strip()}", ""]
    if not findings:
        body.append("No findings above the confidence bar.")
    for severity in SEVERITY_ORDER:
        group = [f for f in findings if f["severity"] == severity]
        if not group:
            continue
        body += [f"### {severity} — {SEVERITY_LABEL[severity]} ({len(group)})", ""]
        for finding in group:
            link = f"https://github.com/{args.repo}/blob/{args.sha}/{finding['path']}#L{finding['line']}"
            body += [finding_markdown(finding, link), ""]
    unverified = [str(x) for x in (review.get("not_verified") or []) if str(x).strip()]
    if unverified:
        body += ["<details><summary>Not verified</summary>", ""] + [f"- {x}" for x in unverified] + ["", "</details>"]
    return "\n".join(head + body + foot)


def parse_pages(text):
    """Flatten the output of `gh api --paginate`: one JSON array per page, concatenated.

    Parsed here instead of using `--slurp`, which older gh releases (self-hosted runners) reject.
    """
    decoder = json.JSONDecoder()
    items, pos = [], 0
    while True:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text):
            return items
        page, pos = decoder.raw_decode(text, pos)
        if not isinstance(page, list):
            raise ValueError(f"expected a JSON array per page, got {type(page).__name__}")
        items.extend(page)


class GitHub:
    def __init__(self, repo):
        self.repo = repo

    def _run(self, method, path, payload=None, paginate=False):
        cmd = ["gh", "api", "--method", method, f"repos/{self.repo}/{path}"]
        if paginate:
            cmd += ["--paginate"]
        if payload is not None:
            cmd += ["--input", "-"]
        proc = subprocess.run(cmd, input=json.dumps(payload) if payload is not None else None,
                              capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"gh api {method} {path} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        if paginate:
            return parse_pages(proc.stdout)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def get(self, path, paginate=False):
        return self._run("GET", path, paginate=paginate)

    def write(self, method, path, payload):
        return self._run(method, path, payload)


def find_summary(gh, pr):
    """The bot's single summary comment for this PR, or None."""
    existing = [c for c in gh.get(f"issues/{pr}/comments", paginate=True)
                if SUMMARY_MARKER in (c.get("body") or "")
                and (c.get("user") or {}).get("login") == "github-actions[bot]"]
    return existing[0] if existing else None


def round_from(comment):
    """The round counter stored in a summary comment (0 when absent)."""
    if not comment:
        return 0
    match = ROUND_RE.search(comment.get("body") or "")
    return int(match.group(1)) if match else 0


def current_round(gh, pr):
    """Completed review rounds posted on this PR (0 when none yet)."""
    return round_from(find_summary(gh, pr))


def round_cap_verdict(gh, pr, max_rounds):
    """(completed rounds, capped?) for the pre-review cap check; 0 or negative max never caps."""
    rounds = current_round(gh, pr)
    return rounds, max_rounds > 0 and rounds >= max_rounds


def upsert_summary(gh, pr, body, existing=None):
    if existing is None:
        existing = find_summary(gh, pr)
    if existing:
        gh.write("PATCH", f"issues/comments/{existing['id']}", {"body": body})
    else:
        gh.write("POST", f"issues/{pr}/comments", {"body": body})


def post_inline(gh, args, findings, files):
    if not findings:
        return
    in_diff = diff_lines(files)
    seen = set()
    for comment in gh.get(f"pulls/{args.pr}/comments", paginate=True):
        seen.update(FINGERPRINT_RE.findall(comment.get("body") or ""))
    comments = []
    for finding in findings:
        if fingerprint(finding) in seen or finding["line"] not in in_diff.get(finding["path"], set()):
            continue
        comment = {"path": finding["path"], "line": finding["line"], "side": "RIGHT",
                   "body": finding_markdown(finding, with_fingerprint=True)}
        comments.append(comment)
    if not comments:
        return
    try:
        gh.write("POST", f"pulls/{args.pr}/reviews", {
            "commit_id": args.sha, "event": "COMMENT",
            "body": f"OpenCode review: {len(comments)} inline comment(s). The full summary is in the \"OpenCode review\" comment.",
            "comments": comments})
    except RuntimeError as error:
        # The findings are already in the summary comment; surface the inline failure instead of hiding it.
        print(f"::warning::Inline comments could not be posted: {error}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--sha", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--note", default="",
                        help="Short suffix for the summary meta line, e.g. which fallback reviewed")
    parser.add_argument("--status", choices=["ran", "busy", "failed", "capped"], required=False)
    parser.add_argument("--reason", default="")
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--max-rounds", type=int, default=0,
                        help="auto-review cap for this repo; 0 = unlimited (round display only)")
    parser.add_argument("--check-round-cap", type=int, default=None, metavar="MAX",
                        help="print 'round=N' and 'capped=true|false' for the pre-review cap check, then exit")
    args = parser.parse_args()

    gh = GitHub(args.repo)
    if args.check_round_cap is not None:
        round_num, capped = round_cap_verdict(gh, args.pr, args.check_round_cap)
        print(f"round={round_num}")
        print(f"capped={'true' if capped else 'false'}")
        return 0
    if not args.status:
        parser.error("--status is required unless --check-round-cap is given")

    review = raw_text = None
    findings = []
    if args.status == "ran":
        raw_text = collect_text(os.path.join(args.out_dir, "events.jsonl"))
        review = extract_review(raw_text)
        findings = clean_findings(review) if review else []

    pr = gh.get(f"pulls/{args.pr}")
    if pr.get("state") != "open" or pr["head"]["sha"] != args.sha:
        print(f"PR moved on (state={pr.get('state')}, head={pr['head']['sha'][:7]}); not posting a stale review.")
        return 0

    summary_comment = find_summary(gh, args.pr)
    prior_round = round_from(summary_comment)
    # Only a completed, parsed review consumes a round; busy/failed/capped posts and
    # unparseable output keep the count, so a garbled answer cannot use up the cap.
    parsed = args.status == "ran" and review is not None
    round_num = prior_round + 1 if parsed else prior_round

    summary = render_summary(args, args.status, args.reason, review, findings, raw_text or "",
                             round_num=round_num, round_cap=args.max_rounds or None)
    upsert_summary(gh, args.pr, summary, existing=summary_comment)
    if parsed:
        post_inline(gh, args, findings, gh.get(f"pulls/{args.pr}/files", paginate=True))
    elif args.status == "ran":
        # run-review.sh already fails on unparseable output; this keeps the check
        # red if a review slips past it, since nothing was reviewed.
        print("::error::the reviewer produced no parseable result", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
