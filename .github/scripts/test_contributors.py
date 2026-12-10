import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("REPO", "nikomarinovic/awesome-links")

import contributors


class ContributorsTests(unittest.TestCase):
    def test_issue_submitters_are_shown_even_when_commit_contributors_are_capped(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "README.md"), "w", encoding="utf-8") as file:
                file.write("<!-- CONTRIBUTORS:START -->\n<!-- CONTRIBUTORS:END -->\n")
            previous_directory = os.getcwd()
            try:
                os.chdir(directory)
                with (
                    patch("contributors.contributors", return_value=["first", "second"]),
                    patch("contributors.issue_contributors", return_value=["issue-author"]),
                    patch(
                        "contributors.pull_request_contributors",
                        return_value=["merged-pr-author"],
                    ),
                    patch("contributors.avatar_data_uri", return_value="data:image/png;base64,"),
                    patch.object(contributors, "MAX", 1),
                ):
                    contributors.main()
            finally:
                os.chdir(previous_directory)

            with open(os.path.join(directory, "README.md"), encoding="utf-8") as file:
                readme = file.read()

        self.assertIn('href="https://github.com/issue-author"', readme)
        self.assertIn('href="https://github.com/merged-pr-author"', readme)
        self.assertNotIn('href="https://github.com/second"', readme)

    def test_running_twice_with_unchanged_inputs_produces_identical_files(self):
        with tempfile.TemporaryDirectory() as directory:
            readme_path = os.path.join(directory, "README.md")
            with open(readme_path, "w", encoding="utf-8") as file:
                file.write("<!-- CONTRIBUTORS:START -->\n<!-- CONTRIBUTORS:END -->\n")
            previous_directory = os.getcwd()
            try:
                os.chdir(directory)
                with (
                    patch("contributors.contributors", return_value=["first"]),
                    patch("contributors.issue_contributors", return_value=[]),
                    patch(
                        "contributors.pull_request_contributors",
                        return_value=["merged-author"],
                    ),
                    patch(
                        "contributors.avatar_data_uri",
                        return_value="data:image/png;base64,stable",
                    ),
                ):
                    def snapshot():
                        paths = [
                            "README.md",
                            *(
                                os.path.join(".github", "avatars", name)
                                for name in os.listdir(os.path.join(".github", "avatars"))
                            ),
                        ]
                        return {
                            path: Path(path).read_text(encoding="utf-8")
                            for path in paths
                        }

                    contributors.main()
                    first_run = snapshot()
                    contributors.main()
                    second_run = snapshot()
            finally:
                os.chdir(previous_directory)

        self.assertEqual(second_run, first_run)
        self.assertIn('href="https://github.com/merged-author"', first_run["README.md"])


if __name__ == "__main__":
    unittest.main()
