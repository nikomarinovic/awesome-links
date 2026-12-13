#!/usr/bin/env python3
"""Validate link-suggestion issues and add accepted resources to the README."""

import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlparse

from pr_check import (
    README_ENTRY,
    analyze,
    check_host,
    confirm_broken,
    final_host,
    norm,
    norm_host,
    reach,
)


MARKER = "<!-- awesome-links-issue-bot -->"
STATE_MARK = re.compile(r"<!-- state:([a-z-]+) hash:([0-9a-f]+) -->")
# States after which an unchanged issue is never processed again by the sweep.
FINISHED_STATES = {"pr", "blocked", "ignored", "done"}
RESOURCE_LABEL = "new resource"
BROKEN_LINK_LABEL = "broken link"
ISSUE_PR_MARKER = "<!-- awesome-links-issue-pr:{number} -->"
REMOVAL_MARKER = "<!-- awesome-links-removal -->"
MAX_LINKS = 10
CATEGORY_SECTIONS = {
    "ai": "ai",
    "developer": "developer-utilities",
    "developer utilities": "developer-utilities",
    "apis & backend": "apis--backend",
    "maps": "maps",
    "testing & prototyping": "testing--prototyping",
    "ui & design": "design-tools",
    "ui components": "ui-components",
    "design inspiration": "design-inspiration",
    "colors": "colors",
    "animation & motion": "animation--motion",
    "fonts & typography": "fonts--typography",
    "design tools": "design-tools",
    "learning & documentation": "learning--documentation",
    "certificates": "certificates",
    "repositories": "repositories",
    "apps": "apps",
    "miscellaneous": "miscellaneous",
}
CATEGORY_RULES = (
    ("AI", re.compile(r"\b(?:ai|artificial intelligence|machine learning|llm|mcp|chatbot|generative)\b", re.I)),
    ("Maps", re.compile(r"\b(?:maps?|mapping|geospatial|geojson)\b", re.I)),
    ("Testing & Prototyping", re.compile(r"\b(?:testing|test framework|prototype|simulator|simulation)\b", re.I)),
    ("APIs & Backend", re.compile(r"\b(?:api|backend|database|hosting|server|authentication)\b", re.I)),
    ("UI Components", re.compile(r"\b(?:ui component|component library|design system)\b", re.I)),
    ("Design Inspiration", re.compile(r"\b(?:inspiration|showcase|portfolio|gallery)\b", re.I)),
    ("Fonts & Typography", re.compile(r"\b(?:font|typography|typeface)\b", re.I)),
    ("Colors", re.compile(r"\b(?:color palette|colour palette|colors?|colours?)\b", re.I)),
    ("Animation & Motion", re.compile(r"\b(?:animation|motion design)\b", re.I)),
    ("Learning & Documentation", re.compile(r"\b(?:learning|tutorial|course|documentation|docs)\b", re.I)),
    ("Repositories", re.compile(r"\b(?:repository|repositories|open.source|github repo)\b", re.I)),
    ("Developer Utilities", re.compile(r"\b(?:developer|programming|coding|cli|debugging|formatter|converter|utility|utilities)\b", re.I)),
    ("Design Tools", re.compile(r"\b(?:design|designer|visual editor|wireframe)\b", re.I)),
    ("Apps", re.compile(r"\b(?:app|application|mobile app)\b", re.I)),
)


class ApiError(RuntimeError):
    """A failed `gh` call. `status` is the HTTP status when GitHub answered."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def dry_run():
    """With DRY_RUN=1 nothing is written to GitHub or git; reads still work."""
    return os.environ.get("DRY_RUN", "").strip().lower() in {"1", "true", "yes"}


def gh(*args, input_text=None, token=None):
    env = os.environ.copy()
    if token:
        env["GH_TOKEN"] = token
    result = subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        status = re.search(r"HTTP (\d{3})", detail)
        raise ApiError(
            f"gh {' '.join(args[:3])} failed: {detail}",
            int(status.group(1)) if status else None,
        )
    return result.stdout


def gh_api(path, method="GET", payload=None, token=None):
    if method != "GET" and dry_run():
        extra = f" {json.dumps(payload)}" if payload is not None else ""
        print(f"[dry run] {method} {path}{extra}")
        return {}
    args = ["api", path]
    if method != "GET":
        args.extend(["--method", method])
    if payload is not None:
        args.extend(["--input", "-"])
        return json.loads(gh(*args, input_text=json.dumps(payload), token=token))
    output = gh(*args, token=token)
    return json.loads(output) if output.strip() else None


def gh_pages(path):
    """Return every item of a paginated list endpoint."""
    output = gh("api", path, "--paginate", "--jq", ".[] | tojson")
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def trusted_logins():
    """Accounts whose bot comments are believed; anyone can paste a marker."""
    return {
        "github-actions[bot]",
        os.environ.get("BOT_LOGIN", "").strip(),
        os.environ.get("OWNER_LOGIN", "").strip(),
    } - {""}


def issue_fields(body):
    fields = {}
    current = None
    for line in body.splitlines():
        heading = re.fullmatch(r"\s*###\s+(.+?)\s*", line)
        if heading:
            current = heading.group(1).strip().casefold().rstrip(":?")
            fields.setdefault(current, []).append([])
        elif current is not None:
            fields[current][-1].append(line)
    return {
        key: ["\n".join(value).strip() for value in values]
        for key, values in fields.items()
    }


def field_values(fields, *names):
    return [
        value
        for name in names
        for value in fields.get(name.casefold().rstrip(":?"), [])
        if value.strip()
    ]


def clean_lines(value):
    return [
        re.sub(r"^\s*(?:[-*]\s+|\d+[.)]\s+)", "", line).strip()
        for line in value.splitlines()
        if line.strip()
    ]


def urls_in(value):
    return [
        match.rstrip(".,;!?)']}")
        for match in re.findall(r"https?://[^\s<>]+", value)
    ]


def infer_category(name, url, rationale):
    evidence = f"{name} {url} {rationale}"
    for category, pattern in CATEGORY_RULES:
        if pattern.search(evidence):
            return category
    return "Miscellaneous"


def category_section(category):
    key = re.sub(r"\s+", " ", category.strip().casefold())
    return CATEGORY_SECTIONS.get(key)


def short_description(text, name):
    text = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", text)
    text = re.sub(r"<[^>]*>", " ", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip(" -*\t\r\n")
    text = re.sub(
        rf"^(?:I\s+(?:built|created|made|developed)\s+)?{re.escape(name)}\s*[,:\-–—]\s*",
        "",
        text,
        flags=re.I,
    )
    first_sentence = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0].strip()
    first_sentence = first_sentence.strip(" .")
    if len(first_sentence) > 220:
        first_sentence = first_sentence[:217].rsplit(" ", 1)[0].rstrip(" ,;:")
    if first_sentence:
        first_sentence = first_sentence[0].upper() + first_sentence[1:]
    return f"{first_sentence}." if len(first_sentence) >= 5 else ""


def page_description(url, name):
    host = urlparse(url).hostname or ""
    host_error = check_host(host)
    if host_error:
        raise ValueError(f"{name}: {host_error}")
    reachable, detail, page_text = reach(url)
    if not reachable or not page_text:
        raise ValueError(
            f"{name}: the page could not be read to write a description ({detail})"
        )
    description = short_description(page_text, name)
    if not description:
        raise ValueError(f"{name}: no usable description was found on the page")
    return description


def parse_resources(issue):
    fields = issue_fields(issue.get("body") or "")
    names = [
        line
        for field in field_values(fields, "resource name", "resource names")
        for line in clean_lines(field)
    ]
    urls = [
        url
        for field in field_values(fields, "resource url", "resource urls", "url")
        for url in urls_in(field)
    ]
    if not urls:
        raise ValueError("No resource URL was found in the issue form.")
    if len(urls) > MAX_LINKS:
        raise ValueError(f"Please submit no more than {MAX_LINKS} links at a time.")
    if not names:
        names = [urlparse(url).hostname or "" for url in urls]
    elif len(names) == 1 and len(urls) > 1:
        names = [
            names[0] if index == 0 else (urlparse(url).hostname or names[0])
            for index, url in enumerate(urls)
        ]
    if len(names) != len(urls):
        raise ValueError(
            "The number of resource names and URLs does not match. Put one name and one URL on each line."
        )

    categories = [
        line
        for field in field_values(fields, "category", "categories")
        for line in clean_lines(field)
    ]
    descriptions = field_values(
        fields,
        "why should it be included?",
        "why should they be included?",
        "description",
    )
    rationale_lines = [
        line
        for field in descriptions
        for line in clean_lines(field)
    ]
    if len(rationale_lines) == 1:
        rationale_lines *= len(urls)
    elif len(rationale_lines) != len(urls):
        rationale_lines = [" ".join(rationale_lines)] * len(urls)

    resources = []
    for index, (name, url) in enumerate(zip(names, urls)):
        name = name.strip()
        if not name or len(name) > 60 or any(char in name for char in "[]\n\r"):
            raise ValueError(f"Resource name {index + 1} is empty or not suitable for a README link.")
        if not url.startswith("https://"):
            raise ValueError(f"{name}: only direct HTTPS URLs can be added.")
        rationale = rationale_lines[index].strip() if rationale_lines else ""
        description = short_description(rationale, name) if rationale else ""
        if not description:
            description = page_description(url, name)
        if categories:
            category = categories[index] if len(categories) == len(urls) else categories[0]
            if len(categories) not in (1, len(urls)):
                raise ValueError("Provide one category or one category per resource.")
            if not category_section(category):
                category = infer_category(name, url, f"{rationale} {description}")
        else:
            category = infer_category(name, url, f"{rationale} {description}")
        if category == "Miscellaneous" and not categories:
            category_note = "Category was not specified or could not be inferred; used Miscellaneous."
        else:
            category_note = ""
        resources.append(
            {
                "name": name,
                "url": url,
                "category": category,
                "section": category_section(category),
                "description": description,
                "category_note": category_note,
            }
        )
    return resources


def add_resources(readme, resources):
    existing_urls = {
        norm(url)
        for url in re.findall(r"\]\((https://[^)\s]+)\)", readme)
    }
    additions = []
    for resource in resources:
        key = norm(resource["url"])
        if key in existing_urls:
            continue
        existing_urls.add(key)
        additions.append(resource)

    updated = readme
    for resource in additions:
        lines = updated.splitlines()
        start = None
        for index, line in enumerate(lines):
            if re.search(
                rf"<(?:div|h[1-6])\s+id=[\"']{re.escape(resource['section'])}[\"']",
                line,
                flags=re.I,
            ):
                start = index + 1
                break
        if start is None:
            raise ValueError(
                f"README section for category {resource['category']} was not found."
            )
        end = len(lines)
        for index in range(start, len(lines)):
            if re.search(r"<(?:div|h[1-6])\s+id=[\"'][^\"']+[\"']", lines[index], re.I):
                end = index
                break
        list_items = [
            index
            for index in range(start, end)
            if re.match(r"^\s*-\s+\[", lines[index])
        ]
        if not list_items:
            raise ValueError(
                f"README category {resource['category']} has no existing resource list."
            )
        entry = (
            f"- [{resource['name']}]({resource['url']}) — "
            f"{resource['description']}"
        )
        lines.insert(list_items[-1] + 1, entry)
        updated = "\n".join(lines) + ("\n" if readme.endswith("\n") else "")
    return updated, additions


def gh_label_name(labels, name, color="2da44e", description="Automated link suggestion"):
    if any(label["name"].casefold() == name.casefold() for label in labels):
        return
    gh_api(
        f"repos/{os.environ['REPO']}/labels",
        "POST",
        {"name": name, "color": color, "description": description},
    )


def ensure_issue_assigned(issue, owner):
    assignees = [assignee["login"] for assignee in issue.get("assignees", [])]
    if owner not in assignees:
        gh_api(
            f"repos/{os.environ['REPO']}/issues/{issue['number']}/assignees",
            "POST",
            {"assignees": [owner]},
        )


def add_issue_label(issue_number, label):
    gh_api(
        f"repos/{os.environ['REPO']}/issues/{issue_number}/labels",
        "POST",
        {"labels": [label]},
    )


def content_digest(issue):
    """Fingerprint of what the submitter wrote, so an edit is processed again."""
    text = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def bot_state(previous):
    """Return (state, digest) recorded in the bot's last comment, or (None, None)."""
    match = STATE_MARK.search(previous.get("body", "")) if previous else None
    return (match.group(1), match.group(2)) if match else (None, None)


def comment(issue_number, text, state=None, digest=None):
    marks = f"\n<!-- state:{state} hash:{digest} -->" if state else ""
    body = f"{MARKER}{marks}\n{text}"
    previous = last_bot_comment(issue_number)
    if previous:
        gh_api(
            f"repos/{os.environ['REPO']}/issues/comments/{previous['id']}",
            "PATCH",
            {"body": body},
        )
    else:
        gh_api(
            f"repos/{os.environ['REPO']}/issues/{issue_number}/comments",
            "POST",
            {"body": body},
        )


def last_bot_comment(issue_number):
    comments = gh_pages(
        f"repos/{os.environ['REPO']}/issues/{issue_number}/comments?per_page=100"
    )
    trusted = trusted_logins()
    return next(
        (
            item
            for item in reversed(comments)
            if MARKER in item.get("body", "")
            and (item.get("user") or {}).get("login") in trusted
        ),
        None,
    )


def validate_resources(readme, updated_readme, reach_fn=reach, resolve_fn=check_host):
    diff = "diff --git a/README.md b/README.md\n" + "".join(
        difflib.unified_diff(
            readme.splitlines(keepends=True),
            updated_readme.splitlines(keepends=True),
            fromfile="a/README.md",
            tofile="b/README.md",
        )
    )
    return analyze(
        diff,
        [("README.md", "modified")],
        readme,
        reach_fn=reach_fn,
        resolve_fn=resolve_fn,
    )


def existing_issue_pull_request(issue_number):
    """URL of the open bot pull request for this issue. Only the maintainer's
    account counts: anyone else could paste the marker to block an issue."""
    owner = os.environ.get("OWNER_LOGIN", "").casefold()
    marker = ISSUE_PR_MARKER.format(number=issue_number)
    for pull in gh_pages(f"repos/{os.environ['REPO']}/pulls?state=open&per_page=100"):
        if (
            marker in (pull.get("body") or "")
            and (pull.get("user") or {}).get("login", "").casefold() == owner
        ):
            return pull["html_url"]
    return None


def run_command(args, env=None):
    if dry_run():
        print(f"[dry run] {' '.join(args)}")
        if args[:3] == ["gh", "pr", "create"]:
            return f"https://github.com/{os.environ['REPO']}/pull/0"
        return ""
    result = subprocess.run(args, capture_output=True, text=True, check=False, env=env)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"{' '.join(args[:3])} failed: {detail}")
    return result.stdout.strip()


def sync_base():
    """Point the working tree at the newest main, discarding earlier bot work."""
    run_command(["git", "fetch", "--no-tags", "origin", "main"])
    run_command(["git", "checkout", "--detach", "origin/main"])
    run_command(["git", "reset", "--hard", "origin/main"])


def create_issue_pull_request(issue_number, updated_readme, removal=False):
    repo = os.environ["REPO"]
    run_id = os.environ.get("GITHUB_RUN_ID", "manual")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    branch = f"issue-bot/{issue_number}-{run_id}-{attempt}"
    if not dry_run():
        with open("README.md", "w", encoding="utf-8") as file:
            file.write(updated_readme)

    run_command(["git", "checkout", "-b", branch])
    run_command(["git", "config", "user.name", "github-actions[bot]"])
    run_command(
        [
            "git",
            "config",
            "user.email",
            "41898282+github-actions[bot]@users.noreply.github.com",
        ]
    )
    run_command(["git", "add", "--", "README.md"])
    if removal:
        title = f"Remove broken link from issue #{issue_number}"
        commit_message = f"docs: remove broken links from issue #{issue_number}"
        body = (
            f"{ISSUE_PR_MARKER.format(number=issue_number)}\n{REMOVAL_MARKER}\n"
            f"Closes #{issue_number}\n\n"
            "Automated removal of a link that was reported broken and confirmed "
            "dead. This pull request will be validated before merging."
        )
    else:
        title = f"Add resources from issue #{issue_number}"
        commit_message = f"docs: add resources from issue #{issue_number}"
        body = (
            f"{ISSUE_PR_MARKER.format(number=issue_number)}\n"
            f"Closes #{issue_number}\n\n"
            "Automated link suggestion. This pull request will be validated before merging."
        )
    run_command(["git", "commit", "-m", commit_message])
    run_command(["git", "push", "origin", branch])

    env = os.environ.copy()
    env["GH_TOKEN"] = os.environ["PULL_REQUEST_TOKEN"]
    return run_command(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            repo,
            "--base",
            "main",
            "--head",
            branch,
            "--title",
            title,
            "--body",
            body,
        ],
        env=env,
    )


def pull_number(url):
    """Pull request number from the URL printed by `gh pr create`."""
    match = re.search(r"/pull/(\d+)\s*$", url or "")
    return int(match.group(1)) if match else None


def close_issue(issue_number, reason="completed"):
    gh_api(
        f"repos/{os.environ['REPO']}/issues/{issue_number}",
        "PATCH",
        {"state": "closed", "state_reason": reason},
    )


def remove_links(readme, urls):
    """Return (updated README, removed lines) without the entries pointing at `urls`."""
    keys = {norm(url) for url in urls}
    kept, removed = [], []
    for line in readme.splitlines():
        match = README_ENTRY.match(line)
        if match and norm(match["url"]) in keys:
            removed.append(line)
        else:
            kept.append(line)
    updated = "\n".join(kept) + ("\n" if readme.endswith("\n") else "")
    return updated, removed


def readme_urls_matching(readme, url):
    """README link URLs that are the reported URL (scheme, www and trailing slash ignored)."""
    return [
        match["url"]
        for line in readme.splitlines()
        if (match := README_ENTRY.match(line)) and norm(match["url"]) == norm(url)
    ]


def process_broken_link(issue, owner, digest, confirm_fn=None, redirect_fn=None):
    """Verify a broken-link report; remove the link only when it is provably dead."""
    confirm_fn = confirm_fn or confirm_broken
    redirect_fn = redirect_fn or final_host
    number = issue["number"]
    prefix = f"Assigned to @{owner} and labeled **{BROKEN_LINK_LABEL}**. "
    gh_label_name(
        gh_api(f"repos/{os.environ['REPO']}/labels?per_page=100"),
        BROKEN_LINK_LABEL,
        color="d73a4a",
        description="Reported broken link",
    )
    add_issue_label(number, BROKEN_LINK_LABEL)

    def leave_open(reason):
        comment(
            number,
            f"{prefix}{reason} The issue is still open for maintainer review.",
            state="blocked",
            digest=digest,
        )
        return None

    fields = issue_fields(issue.get("body") or "")
    urls = [
        url
        for field in field_values(fields, "broken url", "resource url", "url")
        for url in urls_in(field)
    ]
    if len(urls) != 1:
        return leave_open("Please report exactly one broken URL per issue.")
    with open("README.md", encoding="utf-8") as file:
        readme = file.read()
    listed = readme_urls_matching(readme, urls[0])
    if not listed:
        return leave_open(
            "That URL is not listed in the README (it may already have been "
            "changed or removed), so there is nothing for me to edit."
        )

    broken, detail = confirm_fn(listed[0])
    if broken:
        existing_pr = existing_issue_pull_request(number)
        if existing_pr:
            comment(
                number,
                f"{prefix}The link is dead ({detail}). A pull request that "
                f"removes it is already open: {existing_pr}",
                state="pr",
                digest=digest,
            )
            return None
        updated, removed = remove_links(readme, listed)
        if not removed:
            return leave_open("I could not find the README line to remove.")
        pull_request = create_issue_pull_request(str(number), updated, removal=True)
        comment(
            number,
            f"{prefix}I confirmed that the link is dead ({detail}) and opened a "
            f"pull request that removes it: {pull_request}. It is validated "
            "again before it is squash-merged, which closes this issue.",
            state="pr",
            digest=digest,
        )
        print(f"Opened {pull_request} removing a dead link for issue #{number}.")
        return pull_number(pull_request)

    if re.match(r"HTTP 2\d\d(?!.*(?:blocks|not readable))", detail):
        landed_on = redirect_fn(listed[0])
        original = norm_host(urlparse(listed[0]).hostname or "")
        if landed_on and landed_on != original:
            return leave_open(
                f"The link redirects to a different site (`{landed_on}`), so "
                "the maintainer has to decide whether to update it."
            )
        comment(
            number,
            f"{prefix}I checked the link just now and it works ({detail}), so "
            "I did not change the README. If it is still broken for you (for "
            "example only in your region), please reopen this issue and "
            "describe what you see.",
            state="done",
            digest=digest,
        )
        close_issue(number, "not_planned")
        return None
    return leave_open(
        f"I could not confirm that the link is dead ({detail}), and I only "
        "remove links that are provably gone."
    )


def process_issue(issue_number, force=False):
    """Handle one open issue. Return the number of a pull request the bot opened."""
    repo = os.environ["REPO"]
    owner = os.environ["OWNER_LOGIN"]
    issue = gh_api(f"repos/{repo}/issues/{issue_number}")
    if issue.get("state") != "open" or "pull_request" in issue:
        print(f"Issue #{issue_number} is not an open issue; nothing to do.")
        return None

    digest = content_digest(issue)
    if not force:
        state, handled_digest = bot_state(last_bot_comment(issue["number"]))
        if state in FINISHED_STATES and handled_digest == digest:
            print(f"Issue #{issue_number} is unchanged since the bot handled it ({state}).")
            return None

    ensure_issue_assigned(issue, owner)
    title = issue.get("title", "")
    fields = issue_fields(issue.get("body") or "")
    is_suggestion = (
        title.casefold().startswith("link suggestion:")
        or (
            field_values(fields, "resource name", "resource names")
            and field_values(fields, "resource url", "resource urls")
        )
    )
    is_broken_report = not is_suggestion and (
        title.casefold().startswith("broken link:")
        or field_values(fields, "broken url")
    )
    if is_broken_report:
        return process_broken_link(issue, owner, digest)
    if not is_suggestion:
        if title.casefold().startswith("category suggestion:"):
            text = (
                f"Assigned to @{owner}. I cannot create categories myself, so "
                "the maintainer will review this request and add the category "
                "by hand. Once it exists, links can be added to it."
            )
        else:
            text = (
                f"Assigned to @{owner}. I only process link suggestions and "
                "broken-link reports, so I have not changed this issue. The "
                "maintainer will review it."
            )
        comment(
            issue["number"],
            text,
            state="ignored",
            digest=digest,
        )
        return None

    gh_label_name(
        gh_api(f"repos/{repo}/labels?per_page=100"),
        RESOURCE_LABEL,
    )
    add_issue_label(issue["number"], RESOURCE_LABEL)
    prefix = f"Assigned to @{owner} and labeled **{RESOURCE_LABEL}**. "

    try:
        resources = parse_resources(issue)
        with open("README.md", encoding="utf-8") as file:
            readme = file.read()
        updated_readme, additions = add_resources(readme, resources)
        if not additions:
            previous = last_bot_comment(issue["number"])
            if bot_state(previous)[0] == "pr" or (
                previous and "README was updated by this issue" in previous["body"]
            ):
                comment(
                    issue["number"],
                    f"{prefix}The resource was added to the README by the "
                    "automated pull request; closing as completed.",
                    state="done",
                    digest=digest,
                )
                close_issue(issue_number)
                return None
            comment(
                issue["number"],
                f"{prefix}All suggested URLs are already in the README, so "
                "there is nothing to add. Closing as a duplicate.",
                state="done",
                digest=digest,
            )
            close_issue(issue_number, "not_planned")
            return None
        existing_pr = existing_issue_pull_request(issue_number)
        if existing_pr:
            comment(
                issue["number"],
                f"{prefix}An automated pull request is already open for this "
                f"suggestion: {existing_pr}",
                state="pr",
                digest=digest,
            )
            return None
        valid, findings = validate_resources(readme, updated_readme)
        if not valid:
            details = "\n".join(findings)
            comment(
                issue["number"],
                f"{prefix}I could not safely add this suggestion automatically, "
                f"so I left the issue open for your review:\n\n{details}",
                state="blocked",
                digest=digest,
            )
            return None
        pull_request = create_issue_pull_request(issue_number, updated_readme)
        comment(
            issue["number"],
            f"{prefix}I opened an automated pull request for this suggestion: "
            f"{pull_request}. It is validated again before it is squash-merged, "
            "which closes this issue automatically.",
            state="pr",
            digest=digest,
        )
        print(f"Opened {pull_request} for issue #{issue_number}.")
        return pull_number(pull_request)
    except ApiError:
        raise  # GitHub itself failed: retry on the next run instead of giving up
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        comment(
            issue["number"],
            f"{prefix}I could not safely prepare this link suggestion "
            f"automatically: {error} The issue is still open for maintainer review.",
            state="blocked",
            digest=digest,
        )
        print(f"Could not process issue #{issue_number}: {error}", file=sys.stderr)
        return None


def main():
    process_issue(os.environ["ISSUE_NUMBER"], force=True)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, json.JSONDecodeError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Issue automation failed: {error}", file=sys.stderr)
        raise
