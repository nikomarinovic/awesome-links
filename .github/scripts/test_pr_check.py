import unittest

from pr_check import (
    PageTextParser,
    analyze,
    analyze_removal,
    confirm_broken,
    content_findings,
)


class ContentPolicyTests(unittest.TestCase):
    def test_detects_restricted_terms_with_unicode_obfuscation(self):
        self.assertIn("adult or sexually explicit content", content_findings("Free P\u200born videos"))

    def test_detects_encoded_restricted_text(self):
        self.assertIn("gambling", content_findings("&#99;asino.example"))

    def test_detects_each_restricted_category(self):
        samples = {
            "adult or sexually explicit content": "NSFW adult content",
            "gambling": "Online casino and sports betting",
            "graphic violence": "Graphic violence and torture footage",
            "illegal drug sales or promotion": "Buy cocaine from our drug marketplace",
            "hate or extremist content": "White supremacy and neo-Nazi propaganda",
        }
        for expected, text in samples.items():
            with self.subTest(category=expected):
                self.assertIn(expected, content_findings(text))

    def test_educational_mention_of_category_is_not_always_blocked(self):
        self.assertEqual(content_findings("A guide to preventing online scams"), [])

    def test_page_parser_ignores_scripts_and_reads_description_metadata(self):
        parser = PageTextParser()
        parser.feed(
            '<html><head><meta name="description" content="Useful software">'
            '<script>online casino</script></head><body>Developer tools</body></html>'
        )
        self.assertEqual(" ".join(parser.parts), "Useful software Developer tools")

    def test_analysis_rejects_restricted_page_content(self):
        diff = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1,2 +1,3 @@\n"
            " - [Existing](https://example.org) — Existing useful link.\n"
            "+- [Casino](https://casino.example) — Online casino and sports betting.\n"
            " \n"
        )
        ok, lines = analyze(
            diff,
            [("README.md", "modified")],
            "- [Existing](https://example.org) — Existing useful link.\n",
            reach_fn=lambda _url: (True, "HTTP 200", "Online casino and sports betting"),
            resolve_fn=lambda _host: None,
        )
        self.assertFalse(ok)
        self.assertTrue(any("gambling" in line for line in lines))

    def test_analysis_rejects_embedded_description_links(self):
        diff = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1,2 +1,3 @@\n"
            " - [Existing](https://example.org) — Existing useful link.\n"
            "+- [New](https://new.example) — Click [this](https://other.example) for details.\n"
            " \n"
        )
        ok, lines = analyze(
            diff,
            [("README.md", "modified")],
            "- [Existing](https://example.org) — Existing useful link.\n",
            reach_fn=lambda _url: (True, "HTTP 200", "Useful page text"),
            resolve_fn=lambda _host: None,
        )
        self.assertFalse(ok)
        self.assertTrue(any("do not embed extra links" in line for line in lines))

    def test_analysis_rejects_shortener_subdomains(self):
        diff = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1,2 +1,3 @@\n"
            " - [Existing](https://example.org) — Existing useful link.\n"
            "+- [New](https://go.bit.ly/abc) — A useful new resource.\n"
            " \n"
        )
        ok, lines = analyze(
            diff,
            [("README.md", "modified")],
            "- [Existing](https://example.org) — Existing useful link.\n",
            reach_fn=lambda _url: (True, "HTTP 200", "Useful page text"),
            resolve_fn=lambda _host: self.fail("shortener should be rejected before DNS lookup"),
        )
        self.assertFalse(ok)
        self.assertTrue(any("URL shorteners are not allowed" in line for line in lines))

    def test_analysis_requires_manual_review_when_page_cannot_be_scanned(self):
        diff = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1,2 +1,3 @@\n"
            " - [Existing](https://example.org) — Existing useful link.\n"
            "+- [New](https://new.example) — A useful new resource.\n"
            " \n"
        )
        ok, lines = analyze(
            diff,
            [("README.md", "modified")],
            "- [Existing](https://example.org) — Existing useful link.\n",
            reach_fn=lambda _url: (True, "HTTP 403; site blocks automated review", None),
            resolve_fn=lambda _host: None,
        )
        self.assertFalse(ok)
        self.assertTrue(any("maintainer review is required" in line for line in lines))


def _never(_url):
    raise AssertionError("the page must not be fetched")


class ConfirmBrokenTests(unittest.TestCase):
    def test_unresolvable_domain_is_confirmed_after_a_second_look(self):
        sleeps = []
        broken, detail = confirm_broken(
            "https://gone.example/x",
            reach_fn=_never,
            resolve_fn=lambda _host: "domain does not resolve",
            sleep=sleeps.append,
        )
        self.assertTrue(broken)
        self.assertEqual(detail, "domain does not resolve")
        self.assertEqual(sleeps, [3])

    def test_repeated_404_is_confirmed(self):
        broken, detail = confirm_broken(
            "https://example.org/gone",
            reach_fn=lambda _url: (False, "HTTP 404", None),
            resolve_fn=lambda _host: None,
            sleep=lambda _s: None,
        )
        self.assertEqual((broken, detail), (True, "HTTP 404"))

    def test_a_link_that_recovers_is_not_broken(self):
        answers = iter([(False, "HTTP 404", None), (True, "HTTP 200", "text")])
        broken, detail = confirm_broken(
            "https://example.org/flaky",
            reach_fn=lambda _url: next(answers),
            resolve_fn=lambda _host: None,
            sleep=lambda _s: None,
        )
        self.assertEqual((broken, detail), (False, "HTTP 200"))

    def test_timeouts_and_server_errors_prove_nothing(self):
        for detail in ("TimeoutError", "HTTP 503", "URLError"):
            with self.subTest(detail=detail):
                broken, why = confirm_broken(
                    "https://example.org/slow",
                    reach_fn=lambda _url, d=detail: (False, d, None),
                    resolve_fn=lambda _host: None,
                    sleep=lambda _s: None,
                )
                self.assertFalse(broken)
                self.assertIn("inconclusive", why)

    def test_a_site_that_blocks_bots_is_not_dead(self):
        broken, _ = confirm_broken(
            "https://example.org/",
            reach_fn=lambda _url: (True, "HTTP 403; site blocks automated review", None),
            resolve_fn=lambda _host: None,
            sleep=lambda _s: None,
        )
        self.assertFalse(broken)

    def test_private_addresses_are_never_treated_as_dead(self):
        broken, detail = confirm_broken(
            "https://intranet.example/",
            reach_fn=_never,
            resolve_fn=lambda _host: "domain points to a non-public address",
            sleep=lambda _s: None,
        )
        self.assertEqual((broken, detail), (False, "domain points to a non-public address"))


def _removal_diff(removed, added=()):
    body = "".join(f"-{line}\n" for line in removed) + "".join(f"+{line}\n" for line in added)
    return (
        "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n"
        f"@@ -1,4 +1,3 @@\n - [Keep](https://keep.example) — Stays.\n{body} \n"
    )


class RemovalAnalysisTests(unittest.TestCase):
    ENTRY = "- [Gone](https://gone.example) — Used to exist."

    def test_removing_a_confirmed_dead_link_is_approved(self):
        ok, lines = analyze_removal(
            _removal_diff([self.ENTRY]),
            [("README.md", "modified")],
            confirm_fn=lambda _url: (True, "HTTP 404"),
        )
        self.assertTrue(ok)
        self.assertTrue(any("confirmed dead" in line for line in lines))

    def test_removing_a_link_that_still_works_is_rejected(self):
        ok, lines = analyze_removal(
            _removal_diff([self.ENTRY]),
            [("README.md", "modified")],
            confirm_fn=lambda _url: (False, "HTTP 200"),
        )
        self.assertFalse(ok)
        self.assertTrue(any("could not confirm" in line for line in lines))

    def test_a_removal_may_not_add_lines(self):
        ok, _ = analyze_removal(
            _removal_diff([self.ENTRY], added=["- [New](https://new.example) — Sneaky."]),
            [("README.md", "modified")],
            confirm_fn=lambda _url: (True, "HTTP 404"),
        )
        self.assertFalse(ok)

    def test_other_files_are_rejected(self):
        ok, _ = analyze_removal(
            _removal_diff([self.ENTRY]),
            [("README.md", "modified"), (".github/workflows/x.yml", "added")],
            confirm_fn=lambda _url: (True, "HTTP 404"),
        )
        self.assertFalse(ok)

    def test_only_resource_lines_may_be_removed(self):
        ok, lines = analyze_removal(
            _removal_diff(["## A heading"]),
            [("README.md", "modified")],
            confirm_fn=lambda _url: (True, "HTTP 404"),
        )
        self.assertFalse(ok)
        self.assertTrue(any("Only resource lines" in line for line in lines))

    def test_a_removal_with_no_removed_lines_is_rejected(self):
        ok, _ = analyze_removal(
            _removal_diff([]), [("README.md", "modified")], confirm_fn=lambda _url: (True, "")
        )
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
