import os
import tempfile
import unittest
from unittest.mock import patch

from issue_bot import (
    add_resources,
    bot_state,
    content_digest,
    create_issue_pull_request,
    infer_category,
    main,
    parse_resources,
    process_issue,
    readme_urls_matching,
    remove_links,
    short_description,
    validate_resources,
)


class IssueBotTests(unittest.TestCase):
    def test_parses_existing_link_suggestion_issue(self):
        issue = {
            "body": (
                "### Resource Name\n\nArtiGram\n\n"
                "### Resource URL\n\nhttps://artigram.cafeboon.com\n\n"
                "### Category\n\nAI\n\n"
                "### Why should it be included?\n\n"
                "I built ArtiGram, a free gallery where people and AI assistants "
                "post interactive HTML artifacts such as calculators, data "
                "visualisations, games and lessons, each as a live page. "
                "It also has a remote MCP server."
            )
        }

        with patch(
            "issue_bot.page_description",
            side_effect=AssertionError("provided description should be used"),
        ):
            resources = parse_resources(issue)

        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["name"], "ArtiGram")
        self.assertEqual(resources[0]["url"], "https://artigram.cafeboon.com")
        self.assertEqual(resources[0]["category"], "AI")
        self.assertEqual(resources[0]["section"], "ai")
        self.assertTrue(resources[0]["description"].startswith("A free gallery"))

    def test_parses_multiple_names_and_urls_without_optional_fields(self):
        issue = {
            "body": (
                "### Resource Name\n\nColor Studio\nFont Finder\n\n"
                "### Resource URL\n\nhttps://colors.example\nhttps://fonts.example\n\n"
                "### Category\n\n\n"
                "### Why should it be included?\n\n"
            )
        }

        with patch(
            "issue_bot.page_description",
            side_effect=["Create custom color palettes.", "Browse typefaces."],
        ):
            resources = parse_resources(issue)

        self.assertEqual(
            [(item["category"], item["section"]) for item in resources],
            [("Colors", "colors"), ("Fonts & Typography", "fonts--typography")],
        )
        self.assertEqual(
            [item["description"] for item in resources],
            ["Create custom color palettes.", "Browse typefaces."],
        )

    def test_infers_category_when_missing_or_invalid(self):
        self.assertEqual(
            infer_category("ArtiGram", "https://example.com", "AI assistant MCP gallery"),
            "AI",
        )
        self.assertEqual(
            infer_category("Unknown", "https://example.com", ""),
            "Miscellaneous",
        )

    def test_generates_a_concise_plain_description(self):
        self.assertEqual(
            short_description(
                "I built ArtiGram, a free gallery where people post interactive "
                "HTML artifacts. It also has a server.",
                "ArtiGram",
            ),
            "A free gallery where people post interactive HTML artifacts.",
        )

    def test_adds_multiple_resources_to_the_matching_sections(self):
        readme = (
            '<div id="ai">\n\n'
            "- [Existing](https://existing.example) — Existing useful tool.\n\n"
            '<h3 id="colors">Colors</h3>\n\n'
            "- [Palette](https://palette.example) — Existing color tool.\n"
        )
        resources = [
            {
                "name": "New AI",
                "url": "https://new-ai.example",
                "category": "AI",
                "section": "ai",
                "description": "A useful AI resource.",
            },
            {
                "name": "New Colors",
                "url": "https://new-colors.example",
                "category": "Colors",
                "section": "colors",
                "description": "A useful color palette.",
            },
        ]

        updated, additions = add_resources(readme, resources)

        self.assertEqual(len(additions), 2)
        self.assertIn(
            "- [New AI](https://new-ai.example) — A useful AI resource.",
            updated,
        )
        self.assertIn(
            "- [New Colors](https://new-colors.example) — A useful color palette.",
            updated,
        )
        self.assertLess(updated.index("New AI"), updated.index("Colors"))

    def test_duplicate_urls_are_not_added_twice(self):
        readme = (
            '<div id="ai">\n\n'
            "- [Existing](https://example.com/) — Existing useful tool.\n"
        )
        resource = {
            "name": "Duplicate",
            "url": "https://example.com",
            "category": "AI",
            "section": "ai",
            "description": "A useful AI resource.",
        }

        updated, additions = add_resources(readme, [resource])

        self.assertEqual(updated, readme)
        self.assertEqual(additions, [])

    def test_uses_existing_link_policy_before_adding_resources(self):
        readme = (
            '<div id="ai">\n\n'
            "- [Existing](https://existing.example) — Existing useful tool.\n"
        )
        updated, _ = add_resources(
            readme,
            [
                {
                    "name": "New AI",
                    "url": "https://new-ai.example",
                    "category": "AI",
                    "section": "ai",
                    "description": "A useful AI resource.",
                }
            ],
        )

        valid, findings = validate_resources(
            readme,
            updated,
            reach_fn=lambda _url: (True, "HTTP 200", "Useful AI resource"),
            resolve_fn=lambda _host: None,
        )

        self.assertTrue(valid, findings)

    def test_rejects_restricted_content_before_readme_changes(self):
        readme = (
            '<div id="ai">\n\n'
            "- [Existing](https://existing.example) — Existing useful tool.\n"
        )
        updated, _ = add_resources(
            readme,
            [
                {
                    "name": "Casino AI",
                    "url": "https://new-ai.example",
                    "category": "AI",
                    "section": "ai",
                    "description": "An AI casino and sports betting platform.",
                }
            ],
        )

        valid, findings = validate_resources(
            readme,
            updated,
            reach_fn=lambda _url: (True, "HTTP 200", "AI casino and betting"),
            resolve_fn=lambda _host: None,
        )

        self.assertFalse(valid)
        self.assertTrue(any("gambling" in finding for finding in findings))

    def test_rejects_non_https_urls(self):
        issue = {
            "body": (
                "### Resource Name\n\nExample\n\n"
                "### Resource URL\n\nhttp://example.com\n\n"
                "### Category\n\nAI\n"
            )
        }
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            parse_resources(issue)

    def test_issue_pull_request_uses_unique_branch_and_issue_closing_reference(self):
        commands = []
        with tempfile.TemporaryDirectory() as temp_dir:
            previous_cwd = os.getcwd()
            try:
                os.chdir(temp_dir)
                with open("README.md", "w", encoding="utf-8") as file:
                    file.write("base README")
                with (
                    patch.dict(
                        os.environ,
                        {
                            "REPO": "owner/repo",
                            "PULL_REQUEST_TOKEN": "test-token",
                            "GITHUB_RUN_ID": "123",
                            "GITHUB_RUN_ATTEMPT": "2",
                        },
                    ),
                    patch(
                        "issue_bot.run_command",
                        side_effect=lambda args, env=None: (
                            commands.append((args, env))
                            or "https://github.com/owner/repo/pull/42"
                        ),
                    ),
                ):
                    url = create_issue_pull_request(23, "updated README")
            finally:
                os.chdir(previous_cwd)

        self.assertEqual(url, "https://github.com/owner/repo/pull/42")
        self.assertEqual(commands[0][0], ["git", "checkout", "-b", "issue-bot/23-123-2"])
        self.assertEqual(commands[1][0], ["git", "config", "user.name", "github-actions[bot]"])
        self.assertEqual(commands[3][0], ["git", "add", "--", "README.md"])
        self.assertEqual(commands[5][0], ["git", "push", "origin", "issue-bot/23-123-2"])
        create_pr_args, create_pr_env = commands[6]
        self.assertEqual(create_pr_args[:3], ["gh", "pr", "create"])
        self.assertEqual(create_pr_env["GH_TOKEN"], "test-token")
        self.assertIn("Closes #23", create_pr_args[create_pr_args.index("--body") + 1])

    def test_non_link_issues_are_assigned_and_left_open(self):
        issue = {
            "number": 22,
            "title": "Report a broken link",
            "body": "The apps page is unavailable.",
            "state": "open",
        }
        with (
            patch.dict(
                os.environ,
                {"REPO": "owner/repo", "ISSUE_NUMBER": "22", "OWNER_LOGIN": "owner"},
            ),
            patch("issue_bot.gh_api", return_value=issue),
            patch("issue_bot.ensure_issue_assigned") as assign,
            patch("issue_bot.comment") as add_comment,
            patch("issue_bot.gh_label_name") as add_label,
            patch("issue_bot.close_issue") as close,
        ):
            main()

        assign.assert_called_once_with(issue, "owner")
        add_comment.assert_called_once()
        self.assertIn("only process link suggestions", add_comment.call_args.args[1])
        add_label.assert_not_called()
        close.assert_not_called()

    def test_valid_link_issue_opens_pull_request_without_closing_issue(self):
        issue = {
            "number": 23,
            "title": "Please add this useful resource",
            "body": (
                "### Resource Name\n\nExample\n\n"
                "### Resource URL\n\nhttps://example.com\n"
            ),
            "state": "open",
            "user": {"login": "SebastiaanBoon"},
        }
        resource = {
            "name": "Example",
            "url": "https://example.com",
            "category": "AI",
            "section": "ai",
            "description": "A useful example resource.",
        }
        with (
            patch.dict(
                os.environ,
                {"REPO": "owner/repo", "ISSUE_NUMBER": "23", "OWNER_LOGIN": "owner"},
            ),
            patch("issue_bot.gh_api", return_value=issue),
            patch("issue_bot.ensure_issue_assigned"),
            patch("issue_bot.gh_label_name"),
            patch("issue_bot.add_issue_label") as label,
            patch("issue_bot.parse_resources", return_value=[resource]),
            patch(
                "issue_bot.add_resources",
                return_value=("updated README", [resource]),
            ),
            patch("issue_bot.existing_issue_pull_request", return_value=None),
            patch("issue_bot.validate_resources", return_value=(True, [])),
            patch(
                "issue_bot.create_issue_pull_request",
                return_value="https://github.com/owner/repo/pull/42",
            ) as create_pr,
            patch("issue_bot.comment") as add_comment,
            patch("issue_bot.close_issue") as close,
        ):
            main()

        label.assert_called_once_with(23, "new resource")
        create_pr.assert_called_once_with("23", "updated README")
        add_comment.assert_called_once()
        self.assertIn("pull request", add_comment.call_args.args[1])
        close.assert_not_called()


ENV = {"REPO": "owner/repo", "OWNER_LOGIN": "owner", "PULL_REQUEST_TOKEN": "pat"}
README = (
    "- [Keep](https://keep.example) — Stays.\n"
    "- [Gone](https://www.gone.example/tool/) — Used to exist.\n"
)


def broken_issue(url="https://gone.example/tool"):
    return {
        "number": 7,
        "title": "Broken link: Gone",
        "state": "open",
        "body": (
            "### Resource Name\n\nGone\n\n### Broken URL\n\n"
            f"{url}\n\n### Location in the README\n\nApps\n"
        ),
    }


class IssueStateTests(unittest.TestCase):
    def test_bot_state_reads_the_recorded_state_and_hash(self):
        previous = {"body": "<!-- awesome-links-issue-bot -->\n<!-- state:blocked hash:abc123 -->\ntext"}
        self.assertEqual(bot_state(previous), ("blocked", "abc123"))
        self.assertEqual(bot_state(None), (None, None))
        self.assertEqual(bot_state({"body": "no markers"}), (None, None))

    def test_digest_changes_when_the_issue_is_edited(self):
        first = content_digest({"title": "t", "body": "one"})
        self.assertEqual(first, content_digest({"title": "t", "body": "one"}))
        self.assertNotEqual(first, content_digest({"title": "t", "body": "two"}))

    def _run(self, issue, previous, force=False):
        with (
            patch.dict(os.environ, ENV),
            patch("issue_bot.gh_api", return_value=issue),
            patch("issue_bot.last_bot_comment", return_value=previous),
            patch("issue_bot.ensure_issue_assigned") as assign,
            patch("issue_bot.comment") as add_comment,
        ):
            result = process_issue("7", force=force)
        return result, assign, add_comment

    def test_an_unchanged_handled_issue_is_skipped(self):
        issue = {"number": 7, "title": "Other", "body": "hello", "state": "open"}
        previous = {"body": f"<!-- state:ignored hash:{content_digest(issue)} -->"}
        _, assign, add_comment = self._run(issue, previous)
        assign.assert_not_called()
        add_comment.assert_not_called()

    def test_category_suggestions_get_their_own_comment_and_are_left_open(self):
        issue = {
            "number": 8,
            "title": "Category suggestion: Video tools",
            "body": "### Suggested category name\n\nVideo tools\n",
            "state": "open",
        }
        with (
            patch.dict(os.environ, ENV),
            patch("issue_bot.gh_api", return_value=issue),
            patch("issue_bot.ensure_issue_assigned"),
            patch("issue_bot.comment") as add_comment,
            patch("issue_bot.close_issue") as close,
        ):
            process_issue("8", force=True)
        self.assertIn("cannot create categories", add_comment.call_args.args[1])
        self.assertEqual(add_comment.call_args.kwargs["state"], "ignored")
        close.assert_not_called()

    def test_an_edited_issue_is_handled_again(self):
        issue = {"number": 7, "title": "Other", "body": "hello", "state": "open"}
        previous = {"body": "<!-- state:ignored hash:000000000000 -->"}
        _, assign, add_comment = self._run(issue, previous)
        assign.assert_called_once()
        self.assertEqual(add_comment.call_args.kwargs["state"], "ignored")

    def test_reopening_forces_a_fresh_look(self):
        issue = {"number": 7, "title": "Other", "body": "hello", "state": "open"}
        previous = {"body": f"<!-- state:ignored hash:{content_digest(issue)} -->"}
        _, assign, _ = self._run(issue, previous, force=True)
        assign.assert_called_once()

    def test_a_suggestion_whose_links_are_all_listed_is_closed_as_duplicate(self):
        issue = {
            "number": 7,
            "title": "Link suggestion: Keep",
            "state": "open",
            "body": "### Resource Name\n\nKeep\n\n### Resource URL\n\nhttps://keep.example\n",
        }
        resource = {"name": "Keep", "url": "https://keep.example", "category": "AI", "section": "ai"}
        with tempfile.TemporaryDirectory() as temp_dir:
            previous_cwd = os.getcwd()
            try:
                os.chdir(temp_dir)
                with open("README.md", "w", encoding="utf-8") as file:
                    file.write(README)
                with (
                    patch.dict(os.environ, ENV),
                    patch("issue_bot.gh_api", return_value=issue),
                    patch("issue_bot.last_bot_comment", return_value=None),
                    patch("issue_bot.ensure_issue_assigned"),
                    patch("issue_bot.gh_label_name"),
                    patch("issue_bot.add_issue_label"),
                    patch("issue_bot.parse_resources", return_value=[resource]),
                    patch("issue_bot.comment") as add_comment,
                    patch("issue_bot.close_issue") as close,
                    patch("issue_bot.create_issue_pull_request") as create_pr,
                ):
                    process_issue("7", force=True)
            finally:
                os.chdir(previous_cwd)
        close.assert_called_once_with("7", "not_planned")
        create_pr.assert_not_called()
        self.assertIn("duplicate", add_comment.call_args.args[1])


class BrokenLinkReportTests(unittest.TestCase):
    def test_remove_links_only_drops_the_matching_entry(self):
        updated, removed = remove_links(README, ["https://gone.example/tool"])
        self.assertEqual(updated, "- [Keep](https://keep.example) — Stays.\n")
        self.assertEqual(removed, ["- [Gone](https://www.gone.example/tool/) — Used to exist."])

    def test_matching_ignores_scheme_www_and_trailing_slash(self):
        self.assertEqual(
            readme_urls_matching(README, "https://gone.example/tool"),
            ["https://www.gone.example/tool/"],
        )
        self.assertEqual(readme_urls_matching(README, "https://other.example"), [])

    def _run(self, issue, confirm=(False, "HTTP 200"), final=None, readme=README, existing_pr=None):
        with tempfile.TemporaryDirectory() as temp_dir:
            previous_cwd = os.getcwd()
            try:
                os.chdir(temp_dir)
                with open("README.md", "w", encoding="utf-8") as file:
                    file.write(readme)
                with (
                    patch.dict(os.environ, ENV),
                    patch("issue_bot.gh_api", side_effect=lambda path, *a, **k: issue if path.endswith("/7") else []),
                    patch("issue_bot.last_bot_comment", return_value=None),
                    patch("issue_bot.ensure_issue_assigned"),
                    patch("issue_bot.gh_label_name"),
                    patch("issue_bot.add_issue_label"),
                    patch("issue_bot.confirm_broken", return_value=confirm),
                    patch("issue_bot.final_host", return_value=final),
                    patch("issue_bot.existing_issue_pull_request", return_value=existing_pr),
                    patch(
                        "issue_bot.create_issue_pull_request",
                        return_value="https://github.com/owner/repo/pull/9",
                    ) as create_pr,
                    patch("issue_bot.comment") as add_comment,
                    patch("issue_bot.close_issue") as close,
                ):
                    result = process_issue("7", force=True)
            finally:
                os.chdir(previous_cwd)
        return result, create_pr, add_comment, close

    def test_a_dead_link_is_removed_through_a_pull_request(self):
        result, create_pr, add_comment, close = self._run(broken_issue(), confirm=(True, "HTTP 404"))
        self.assertEqual(result, 9)
        updated_readme = create_pr.call_args.args[1]
        self.assertNotIn("gone.example", updated_readme)
        self.assertIn("keep.example", updated_readme)
        self.assertTrue(create_pr.call_args.kwargs["removal"])
        self.assertEqual(add_comment.call_args.kwargs["state"], "pr")
        close.assert_not_called()

    def test_a_working_link_closes_the_report_as_not_reproducible(self):
        result, create_pr, add_comment, close = self._run(broken_issue(), final="gone.example")
        self.assertIsNone(result)
        create_pr.assert_not_called()
        close.assert_called_once_with(7, "not_planned")
        self.assertIn("works", add_comment.call_args.args[1])

    def test_a_link_that_moved_to_another_site_is_left_to_the_maintainer(self):
        _, create_pr, add_comment, close = self._run(broken_issue(), final="new-home.example")
        create_pr.assert_not_called()
        close.assert_not_called()
        self.assertIn("redirects", add_comment.call_args.args[1])
        self.assertEqual(add_comment.call_args.kwargs["state"], "blocked")

    def test_an_unconfirmed_link_is_never_removed(self):
        for detail in ("inconclusive (TimeoutError)", "HTTP 403; site blocks automated review"):
            with self.subTest(detail=detail):
                _, create_pr, add_comment, close = self._run(broken_issue(), confirm=(False, detail))
                create_pr.assert_not_called()
                close.assert_not_called()
                self.assertEqual(add_comment.call_args.kwargs["state"], "blocked")

    def test_a_url_that_is_not_in_the_readme_is_left_open(self):
        _, create_pr, add_comment, close = self._run(broken_issue("https://unknown.example"))
        create_pr.assert_not_called()
        close.assert_not_called()
        self.assertIn("not listed", add_comment.call_args.args[1])

    def test_an_existing_removal_pull_request_is_not_duplicated(self):
        _, create_pr, add_comment, _ = self._run(
            broken_issue(), confirm=(True, "HTTP 404"), existing_pr="https://github.com/owner/repo/pull/5"
        )
        create_pr.assert_not_called()
        self.assertIn("already open", add_comment.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
