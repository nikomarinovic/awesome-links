import os
import time
import unittest
from unittest.mock import patch

import maintainer_bot
from issue_bot import ApiError
from maintainer_bot import latest_report, main, review_pull_request, sweep

ENV = {
    "REPO": "owner/repo",
    "OWNER_LOGIN": "owner",
    "PULL_REQUEST_TOKEN": "pat",
}
SHA = "a" * 40
BOT = {"login": "github-actions[bot]"}


def pull(number=5, author="contributor", body="", sha=SHA, draft=False,
         head_repo="contributor/repo", ref="add-link", labels=(), assignees=()):
    return {
        "number": number,
        "state": "open",
        "draft": draft,
        "title": "Add a link",
        "body": body,
        "user": {"login": author},
        "head": {"sha": sha, "ref": ref, "repo": {"full_name": head_repo}},
        "base": {"ref": "main"},
        "labels": [{"name": name} for name in labels],
        "assignees": [{"login": name} for name in assignees],
    }


def report(sha=SHA, result="rejected", checked=None, author=BOT, comment_id=11):
    checked = int(time.time()) if checked is None else checked
    return {
        "id": comment_id,
        "user": author,
        "body": f"<!-- awesome-links-pr-check sha={sha} result={result} checked={checked} -->\nreport",
    }


class FakeGitHub:
    """Stands in for the GitHub API and records every write."""

    def __init__(self, pr, comments=(), errors=None):
        self.pr = pr
        self.comments = list(comments)
        self.errors = errors or {}
        self.writes = []

    def api(self, path, method="GET", payload=None, token=None):
        if method == "GET":
            return self.pr
        self.writes.append((method, path, payload, token))
        for suffix, error in self.errors.items():
            if path.endswith(suffix):
                raise error
        return {}

    def pages(self, path):
        if "/comments" in path:
            return self.comments
        if "/files" in path:
            return [{"filename": "README.md", "status": "modified"}]
        raise AssertionError(path)

    def text(self, *args):
        return "diff" if "v3.diff" in " ".join(args) else "base README"

    def writes_to(self, suffix):
        return [w for w in self.writes if w[1].endswith(suffix)]


def run_review(fake, analysis=(True, ["- ✅ ok"]), removal=(True, ["- ✅ removed"])):
    with (
        patch.dict(os.environ, ENV),
        patch.object(maintainer_bot, "gh_api", fake.api),
        patch.object(maintainer_bot, "gh_pages", fake.pages),
        patch.object(maintainer_bot, "gh", fake.text),
        patch.object(maintainer_bot, "analyze", return_value=analysis) as analyze,
        patch.object(maintainer_bot, "analyze_removal", return_value=removal) as analyze_removal,
    ):
        result = review_pull_request(fake.pr["number"])
    return result, analyze, analyze_removal


class ReviewTests(unittest.TestCase):
    def test_a_passing_pull_request_is_squash_merged_at_the_reviewed_commit(self):
        fake = FakeGitHub(pull())
        result, analyze, _ = run_review(fake)
        self.assertEqual(result, "merged")
        analyze.assert_called_once()
        (method, _path, payload, token), = fake.writes_to("/pulls/5/merge")
        self.assertEqual(method, "PUT")
        self.assertEqual(payload["merge_method"], "squash")
        self.assertEqual(payload["sha"], SHA)
        self.assertEqual(token, "pat")
        comment = fake.writes_to("/issues/5/comments")[0][2]["body"]
        self.assertIn("result=approved", comment)
        self.assertIn(f"sha={SHA}", comment)

    def test_the_pull_request_is_labelled_and_assigned_once(self):
        fake = FakeGitHub(pull())
        run_review(fake)
        self.assertEqual(fake.writes_to("/labels")[0][2], {"labels": ["new resource"]})
        self.assertEqual(fake.writes_to("/assignees")[0][2], {"assignees": ["owner"]})
        tagged = FakeGitHub(pull(labels=["New Resource"], assignees=["owner"]))
        run_review(tagged)
        self.assertEqual(tagged.writes_to("/labels"), [])
        self.assertEqual(tagged.writes_to("/assignees"), [])

    def test_a_failing_pull_request_is_commented_but_never_merged(self):
        fake = FakeGitHub(pull())
        result, _, _ = run_review(fake, analysis=(False, ["- ❌ bad format"]))
        self.assertEqual(result, "rejected")
        self.assertEqual(fake.writes_to("/merge"), [])
        comment = fake.writes_to("/issues/5/comments")[0][2]["body"]
        self.assertIn("result=rejected", comment)
        self.assertIn("Action needed", comment)

    def test_screening_that_could_not_finish_pings_the_maintainer(self):
        fake = FakeGitHub(pull())
        run_review(fake, analysis=(False, ["- ❌ page could not be screened; maintainer review is required"]))
        self.assertIn("@owner", fake.writes_to("/issues/5/comments")[0][2]["body"])

    def test_the_report_comment_is_updated_instead_of_duplicated(self):
        fake = FakeGitHub(pull(sha="b" * 40), comments=[report(sha=SHA, comment_id=77)])
        run_review(fake, analysis=(False, ["- ❌ x"]))
        self.assertEqual(fake.writes_to("/issues/5/comments"), [])
        self.assertEqual(fake.writes_to("/issues/comments/77")[0][0], "PATCH")

    def test_a_recent_rejection_of_the_same_commit_is_not_checked_again(self):
        fake = FakeGitHub(
            pull(labels=["new resource"], assignees=["owner"]),
            comments=[report(result="rejected")],
        )
        result, analyze, _ = run_review(fake)
        self.assertEqual(result, "rejected")
        analyze.assert_not_called()
        self.assertEqual(fake.writes, [])

    def test_an_old_rejection_is_rechecked_because_sites_have_outages(self):
        old = int(time.time()) - maintainer_bot.RECHECK_AFTER - 60
        fake = FakeGitHub(pull(), comments=[report(result="rejected", checked=old)])
        result, analyze, _ = run_review(fake)
        self.assertEqual(result, "merged")
        analyze.assert_called_once()

    def test_a_new_commit_is_always_reviewed_again(self):
        fake = FakeGitHub(pull(sha="c" * 40), comments=[report(sha=SHA, result="rejected")])
        _, analyze, _ = run_review(fake)
        analyze.assert_called_once()

    def test_an_approved_comment_never_skips_the_checks(self):
        fake = FakeGitHub(pull(), comments=[report(result="approved")])
        _, analyze, _ = run_review(fake, analysis=(False, ["- ❌ now broken"]))
        analyze.assert_called_once()
        self.assertEqual(fake.writes_to("/merge"), [])

    def test_a_forged_marker_from_a_stranger_is_ignored(self):
        forged = report(result="approved", author={"login": "mallory"})
        fake = FakeGitHub(pull(), comments=[forged])
        self.assertIsNone(self._latest(fake))
        _, analyze, _ = run_review(fake, analysis=(False, ["- ❌ bad"]))
        analyze.assert_called_once()
        self.assertEqual(fake.writes_to("/merge"), [])

    def _latest(self, fake):
        with patch.dict(os.environ, ENV), patch.object(maintainer_bot, "gh_pages", fake.pages):
            return latest_report(5)

    def test_the_maintainers_own_pull_requests_are_left_alone(self):
        fake = FakeGitHub(pull(author="owner"))
        result, analyze, _ = run_review(fake)
        self.assertEqual(result, "owner")
        analyze.assert_not_called()
        self.assertEqual(fake.writes, [])

    def test_a_bot_opened_pull_request_by_the_owner_is_reviewed_like_any_other(self):
        body = "<!-- awesome-links-issue-pr:23 -->\nCloses #23"
        fake = FakeGitHub(pull(author="owner", body=body))
        result, analyze, analyze_removal = run_review(fake)
        self.assertEqual(result, "merged")
        analyze.assert_called_once()
        analyze_removal.assert_not_called()

    def test_removal_pull_requests_use_the_dead_link_check(self):
        body = "<!-- awesome-links-issue-pr:7 -->\n<!-- awesome-links-removal -->\nCloses #7"
        fake = FakeGitHub(pull(author="owner", body=body))
        result, analyze, analyze_removal = run_review(fake)
        self.assertEqual(result, "merged")
        analyze_removal.assert_called_once()
        analyze.assert_not_called()

    def test_a_stranger_cannot_use_the_removal_marker_to_skip_the_normal_rules(self):
        body = "<!-- awesome-links-issue-pr:7 -->\n<!-- awesome-links-removal -->"
        fake = FakeGitHub(pull(author="mallory", body=body))
        _, analyze, analyze_removal = run_review(fake)
        analyze.assert_called_once()
        analyze_removal.assert_not_called()

    def test_drafts_and_closed_pull_requests_are_skipped(self):
        draft = FakeGitHub(pull(draft=True))
        self.assertEqual(run_review(draft)[0], "draft")
        self.assertEqual(draft.writes, [])
        closed = FakeGitHub({**pull(), "state": "closed"})
        self.assertEqual(run_review(closed)[0], "closed")

    def test_the_bots_own_branch_is_deleted_after_the_merge(self):
        fake = FakeGitHub(
            pull(author="owner", body="<!-- awesome-links-issue-pr:3 -->",
                 head_repo="owner/repo", ref="issue-bot/3-1-1")
        )
        run_review(fake)
        deleted = fake.writes_to("/git/refs/heads/issue-bot/3-1-1")
        self.assertEqual(deleted[0][0], "DELETE")
        self.assertEqual(deleted[0][3], "pat")

    def test_a_contributors_branch_is_never_deleted(self):
        fake = FakeGitHub(pull(head_repo="contributor/repo", ref="issue-bot/hijack"))
        run_review(fake)
        self.assertEqual([w for w in fake.writes if w[0] == "DELETE"], [])


class MergeFailureTests(unittest.TestCase):
    def test_a_branch_that_moved_is_simply_reviewed_again_next_time(self):
        fake = FakeGitHub(pull(), errors={"/merge": ApiError("changed", 409)})
        self.assertEqual(run_review(fake)[0], "changed")
        self.assertEqual(fake.writes_to("/update-branch"), [])
        self.assertNotIn("Merge blocked", fake.writes_to("/issues/5/comments")[0][2]["body"])

    def test_a_branch_that_is_behind_is_updated(self):
        fake = FakeGitHub(pull(), errors={"/merge": ApiError("not mergeable", 405)})
        self.assertEqual(run_review(fake)[0], "updated")
        self.assertEqual(fake.writes_to("/update-branch")[0][2], {"expected_head_sha": SHA})

    def test_an_unmergeable_branch_is_handed_to_the_maintainer(self):
        fake = FakeGitHub(
            pull(),
            errors={"/merge": ApiError("not mergeable", 405), "/update-branch": ApiError("conflict", 422)},
        )
        self.assertEqual(run_review(fake)[0], "blocked")
        comments = [w for w in fake.writes if "comments" in w[1]]
        body = comments[-1][2]["body"]
        self.assertIn("result=merge-blocked", body)
        self.assertIn("@owner", body)

    def test_a_blocked_merge_is_not_retried_on_every_run(self):
        fake = FakeGitHub(
            pull(labels=["new resource"], assignees=["owner"]),
            comments=[report(result="merge-blocked")],
        )
        result, analyze, _ = run_review(fake)
        self.assertEqual(result, "merge-blocked")
        analyze.assert_not_called()
        self.assertEqual(fake.writes, [])

    def test_a_github_outage_is_not_mistaken_for_a_verdict(self):
        fake = FakeGitHub(pull(), errors={"/merge": ApiError("bad gateway", 502)})
        with self.assertRaises(ApiError):
            run_review(fake)


class SweepTests(unittest.TestCase):
    def run_sweep(self, pulls, issues, review, process):
        errors = []
        with (
            patch.dict(os.environ, ENV),
            patch.object(maintainer_bot, "open_pulls", return_value=pulls),
            patch.object(maintainer_bot, "open_issues", return_value=issues),
            patch.object(maintainer_bot, "review_pull_request", side_effect=review) as reviewer,
            patch.object(maintainer_bot, "process_issue", side_effect=process) as processor,
            patch.object(maintainer_bot, "sync_base") as sync,
        ):
            sweep(errors)
        return errors, reviewer, processor, sync

    def test_pull_requests_come_first_and_the_tree_syncs_after_a_merge(self):
        order = []
        errors, reviewer, processor, sync = self.run_sweep(
            [{"number": 1}, {"number": 2}],
            [{"number": 8}, {"number": 9}],
            review=lambda n: order.append(("pr", n)) or ("merged" if n == 1 else "rejected"),
            process=lambda n, force=False: order.append(("issue", n)) or None,
        )
        self.assertEqual(errors, [])
        self.assertEqual(order, [("pr", 1), ("pr", 2), ("issue", "8"), ("issue", "9")])
        sync.assert_called_once()

    def test_without_a_merge_the_tree_is_left_alone(self):
        _, _, _, sync = self.run_sweep(
            [{"number": 1}], [{"number": 8}],
            review=lambda n: "rejected", process=lambda n, force=False: None,
        )
        sync.assert_not_called()

    def test_a_pull_request_opened_for_an_issue_is_reviewed_at_once(self):
        reviewed = []
        errors, _, _, sync = self.run_sweep(
            [], [{"number": 8}, {"number": 9}],
            review=lambda n: reviewed.append(n) or "merged",
            process=lambda n, force=False: 40 if n == "8" else None,
        )
        self.assertEqual(reviewed, [40])
        self.assertEqual(sync.call_count, 1)  # before issue 9, after the first one's branch
        self.assertEqual(errors, [])

    def test_one_failing_item_does_not_stop_the_others(self):
        def process(number, force=False):
            if number == "8":
                raise RuntimeError("boom")

        errors, reviewer, processor, _ = self.run_sweep(
            [{"number": 1}, {"number": 2}],
            [{"number": 8}, {"number": 9}],
            review=lambda n: "merged",
            process=process,
        )
        self.assertEqual(errors, ["issue #8"])
        self.assertEqual(reviewer.call_count, 2)
        self.assertEqual(processor.call_count, 2)


class MainTests(unittest.TestCase):
    def test_a_failure_makes_the_run_fail_so_it_is_noticed(self):
        with (
            patch.dict(os.environ, {**ENV, "PULL_NUMBER": "5", "ISSUE_NUMBER": ""}),
            patch.object(maintainer_bot, "review_pull_request", side_effect=RuntimeError("boom")),
            self.assertRaises(SystemExit) as raised,
        ):
            main()
        self.assertEqual(raised.exception.code, 1)

    def test_non_numeric_input_is_refused(self):
        with (
            patch.dict(os.environ, {**ENV, "ISSUE_NUMBER": "5; rm -rf /", "PULL_NUMBER": ""}),
            self.assertRaises(SystemExit) as raised,
        ):
            main()
        self.assertIn("ISSUE_NUMBER", str(raised.exception.code))

    def test_an_issue_event_processes_only_that_issue_and_forces_it(self):
        with (
            patch.dict(os.environ, {**ENV, "ISSUE_NUMBER": "12", "PULL_NUMBER": ""}),
            patch.object(maintainer_bot, "process_issue", return_value=None) as processor,
            patch.object(maintainer_bot, "sweep") as full_sweep,
        ):
            main()
        processor.assert_called_once_with("12", force=True)
        full_sweep.assert_not_called()

    def test_without_a_number_everything_is_checked(self):
        with (
            patch.dict(os.environ, {**ENV, "ISSUE_NUMBER": "", "PULL_NUMBER": ""}),
            patch.object(maintainer_bot, "sweep") as full_sweep,
        ):
            main()
        full_sweep.assert_called_once()


if __name__ == "__main__":
    unittest.main()
