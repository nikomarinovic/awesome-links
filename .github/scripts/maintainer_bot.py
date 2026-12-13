#!/usr/bin/env python3
"""Autonomous maintainer for Awesome Links.

One run does everything that needs doing:

* every open pull request is validated and, when all checks pass, squash-merged;
* every open link suggestion becomes a pull request that is validated and merged;
* every broken-link report is verified, and a link that is provably dead is removed.

Why this polls instead of reacting to pull_request_target: since 2026-12-02 GitHub
blocks that event by default on public repositories, so such runs end in
"startup_failure" before a single step runs. Scheduled, push, issue and manual
runs are not restricted. Pull requests are read through the API only; their code is
never checked out or executed, so untrusted PRs cannot run anything here.

Environment: REPO, OWNER_LOGIN, GH_TOKEN (comments, labels, reads), PULL_REQUEST_TOKEN
(merge, branches and pull requests; must be able to bypass the branch ruleset or at
least have "Pull requests: write"), optional BOT_LOGIN, ISSUE_NUMBER, PULL_NUMBER, DRY_RUN.
"""

import os
import re
import sys
import time
import traceback
from urllib.parse import quote

from issue_bot import (
    ISSUE_PR_MARKER,
    REMOVAL_MARKER,
    ApiError,
    gh,
    gh_api,
    gh_pages,
    process_issue,
    sync_base,
    trusted_logins,
)
from pr_check import analyze, analyze_removal

REPORT_PREFIX = "<!-- awesome-links-pr-check"
REPORT_MARK = re.compile(
    r"<!-- awesome-links-pr-check sha=([0-9a-f]{7,40}) result=([a-z-]+) checked=(\d+) -->"
)
RESOURCE_LABEL = "new resource"
RECHECK_AFTER = 3 * 60 * 60  # rejected pull requests are re-checked; sites have outages
BOT_BRANCH_PREFIX = "issue-bot/"


def repo():
    return os.environ["REPO"]


def owner_login():
    return os.environ["OWNER_LOGIN"]


def privileged_token():
    return os.environ.get("PULL_REQUEST_TOKEN") or None


def reason(error):
    """One readable line out of a failed `gh` call."""
    return re.sub(r"\s+", " ", str(error)).strip()[:300]


def latest_report(number):
    """The bot's newest review comment as (comment_id, sha, result, checked_at).

    Only the bot's own account is believed: anyone can paste the marker into a
    comment, and an "approved" marker must never skip the checks.
    """
    for item in reversed(
        gh_pages(f"repos/{repo()}/issues/{number}/comments?per_page=100")
    ):
        if (item.get("user") or {}).get("login") not in trusted_logins():
            continue
        match = REPORT_MARK.search(item.get("body") or "")
        if match:
            return item["id"], match[1], match[2], int(match[3])
    return None


def post_report(number, sha, result, lines, previous, note=""):
    owner = owner_login()
    needs_owner = result == "merge-blocked" or any(
        "maintainer review is required" in line for line in lines
    )
    if result == "approved":
        foot = (
            "**Result: approved.** All checks passed, so this pull request is "
            "squash-merged automatically. Content screening is best-effort and "
            "does not guarantee that a page is safe."
        )
    elif result == "merge-blocked":
        foot = (
            f"**Merge blocked.** The checks passed, but the merge did not go "
            f"through: {note}\n\n@{owner}, please merge this pull request manually."
        )
    else:
        foot = (
            "**Action needed:** this pull request was not merged automatically. "
            "Please fix the items above and push an update; the bot looks again "
            "every few minutes."
        )
        if needs_owner:
            foot += f"\n\n@{owner}, automated screening could not finish, so this needs a manual review."
    body = (
        f"{REPORT_PREFIX} sha={sha} result={result} checked={int(time.time())} -->\n"
        "### 🔎 Awesome Links · automated PR review\n\n"
        "The check reviews link format, duplicates, availability, and restricted-content signals.\n\n"
        + "\n".join(lines)
        + "\n\n"
        + foot
        + "\n"
    )
    if previous:
        gh_api(f"repos/{repo()}/issues/comments/{previous[0]}", "PATCH", {"body": body})
    else:
        gh_api(f"repos/{repo()}/issues/{number}/comments", "POST", {"body": body})


def label_and_assign(pr):
    labels = {label["name"].casefold() for label in pr.get("labels", [])}
    assignees = {a["login"].casefold() for a in pr.get("assignees", [])}
    number = pr["number"]
    try:
        if RESOURCE_LABEL not in labels:
            gh_api(
                f"repos/{repo()}/issues/{number}/labels",
                "POST",
                {"labels": [RESOURCE_LABEL]},
            )
        if owner_login().casefold() not in assignees:
            gh_api(
                f"repos/{repo()}/issues/{number}/assignees",
                "POST",
                {"assignees": [owner_login()]},
            )
    except ApiError as error:
        # Labels are cosmetic; they must never stop a review.
        print(f"PR #{number}: could not label or assign: {reason(error)}", file=sys.stderr)


def read_changes(pr):
    """Changed files, diff and base README of a pull request, read through the API."""
    number = pr["number"]
    changed = [
        (item["filename"], item["status"])
        for item in gh_pages(f"repos/{repo()}/pulls/{number}/files?per_page=100")
    ]
    diff = gh(
        "api", "-H", "Accept: application/vnd.github.v3.diff",
        f"repos/{repo()}/pulls/{number}",
    )
    base_readme = gh(
        "api", "-H", "Accept: application/vnd.github.raw+json",
        f"repos/{repo()}/contents/README.md?ref={quote(pr['base']['ref'], safe='')}",
    )
    return changed, diff, base_readme


def delete_bot_branch(pr):
    head = pr.get("head", {})
    if (
        (head.get("repo") or {}).get("full_name", "").casefold() == repo().casefold()
        and head.get("ref", "").startswith(BOT_BRANCH_PREFIX)
    ):
        try:
            gh_api(
                f"repos/{repo()}/git/refs/heads/{quote(head['ref'], safe='/')}",
                "DELETE",
                token=privileged_token(),
            )
        except ApiError:
            pass  # already removed by the "delete head branches" setting


def block(pr, sha, previous, why):
    post_report(pr["number"], sha, "merge-blocked", ["- ✅ All checks passed"], previous, why)
    print(f"PR #{pr['number']}: merge blocked ({why})")
    return "blocked"


def merge_pull_request(pr, previous):
    """Squash-merge exactly the commit that was validated."""
    number, sha = pr["number"], pr["head"]["sha"]
    try:
        gh_api(
            f"repos/{repo()}/pulls/{number}/merge",
            "PUT",
            {
                "merge_method": "squash",
                "sha": sha,
                "commit_title": f"{pr['title']} (#{number})",
                "commit_message": "",
            },
            token=privileged_token(),
        )
    except ApiError as error:
        if error.status == 409:
            print(f"PR #{number}: the branch changed during review; it will be reviewed again.")
            return "changed"
        if error.status not in (405, 422):
            raise
        try:
            gh_api(
                f"repos/{repo()}/pulls/{number}/update-branch",
                "PUT",
                {"expected_head_sha": sha},
                token=privileged_token(),
            )
        except ApiError as update_error:
            return block(
                pr, sha, previous,
                f"GitHub refused the merge ({reason(error)}) and the branch could "
                f"not be updated automatically ({reason(update_error)}).",
            )
        print(f"PR #{number}: branch brought up to date; it will be reviewed again.")
        return "updated"
    delete_bot_branch(pr)
    print(f"PR #{number}: squash-merged.")
    return "merged"


def review_pull_request(number):
    """Validate one pull request and merge it when every check passes."""
    pr = gh_api(f"repos/{repo()}/pulls/{number}")
    if pr.get("state") != "open":
        return "closed"
    if pr.get("draft"):
        return "draft"

    author = (pr.get("user") or {}).get("login", "")
    body = pr.get("body") or ""
    by_owner = author.casefold() == owner_login().casefold()
    marker = ISSUE_PR_MARKER.format(number=r"\d+")
    bot_pr = by_owner and re.search(marker, body) is not None
    if by_owner and not bot_pr:
        return "owner"  # the maintainer's own pull requests are the maintainer's to merge
    removal = bot_pr and REMOVAL_MARKER in body

    sha = pr["head"]["sha"]
    label_and_assign(pr)
    previous = latest_report(number)
    if previous and previous[1] == sha:
        result, checked = previous[2], previous[3]
        stale = result == "rejected" and time.time() - checked > RECHECK_AFTER
        if result == "merge-blocked" or (result == "rejected" and not stale):
            return result
        # "approved" is never trusted from a comment: validate again before merging.

    changed, diff, base_readme = read_changes(pr)
    if removal:
        ok, lines = analyze_removal(diff, changed)
    else:
        ok, lines = analyze(diff, changed, base_readme)
    post_report(number, sha, "approved" if ok else "rejected", lines, previous)
    if not ok:
        print(f"PR #{number}: not approved.")
        return "rejected"
    return merge_pull_request(pr, latest_report(number) or previous)


def open_pulls():
    return sorted(
        gh_pages(f"repos/{repo()}/pulls?state=open&per_page=100"),
        key=lambda pull: pull["number"],
    )


def open_issues():
    items = gh_pages(f"repos/{repo()}/issues?state=open&per_page=100")
    return sorted(
        (item for item in items if "pull_request" not in item),
        key=lambda item: item["number"],
    )


def attempt(label, action, errors):
    """Run one unit of work; a failure is recorded and never stops the others."""
    try:
        return action()
    except Exception:  # noqa: BLE001 - one bad item must not block the rest
        traceback.print_exc()
        errors.append(label)
        return None


def handle_issue(number, errors, force=False):
    """Process an issue, then review the pull request it produced right away."""
    opened = attempt(
        f"issue #{number}", lambda: process_issue(str(number), force=force), errors
    )
    if opened:
        attempt(f"PR #{opened}", lambda: review_pull_request(opened), errors)
    return bool(opened)


def sweep(errors):
    merged = False
    for pull in open_pulls():
        result = attempt(
            f"PR #{pull['number']}", lambda: review_pull_request(pull["number"]), errors
        )
        merged = merged or result == "merged"

    stale = merged  # merging moved main, so the working tree must catch up first
    for issue in open_issues():
        if stale:
            sync_base()
            stale = False
        stale = handle_issue(issue["number"], errors) or stale


def main():
    pull = os.environ.get("PULL_NUMBER", "").strip()
    issue = os.environ.get("ISSUE_NUMBER", "").strip()
    for name, value in (("PULL_NUMBER", pull), ("ISSUE_NUMBER", issue)):
        if value and not value.isdigit():
            sys.exit(f"{name} must be a number, got {value!r}")

    errors = []
    if pull:
        attempt(f"PR #{pull}", lambda: review_pull_request(int(pull)), errors)
    elif issue:
        handle_issue(int(issue), errors, force=True)
    else:
        sweep(errors)

    if errors:
        print(f"Failed: {', '.join(errors)}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
