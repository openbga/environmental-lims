"""Select PR tests from the merge result. Unknown paths require the complete suite."""

import os
import subprocess
import sys
from pathlib import Path

# Keep this list narrow. A new app, migration, dependency or shared contract goes through
# the full suite until it has an explicit, tested selection rule.
APPS = {"analytical", "catalog", "commercial", "dataimport", "laboratory", "receipt"}
DOCS = {"README.md", "AGENTS.md", "CONTRIBUTING.md", "CHANGELOG.md"}
BASE_TESTS = {"tests/test_ci_selection.py", "tests/test_changelog.py"}
PAGE_TESTS = {"tests/test_page_docs.py"}
UI_TESTS = {"tests/test_css_tokens.py", "tests/test_controls.py", "tests/test_form_dialog.py"}
SENSITIVE = ("audit", "auth", "permission", "release", "signat", "custody", "approval", "review")


def select(paths):
    """Return focused pytest targets, or None when broader evidence is needed."""
    if not paths or len(paths) > 100:
        return None
    targets = BASE_TESTS.copy()
    changed_apps = set()
    tested_apps = set()
    for name in paths:
        path = Path(name)
        root = path.parts[0]
        if name.startswith("docs/pages/"):
            targets.update(PAGE_TESTS)
        elif name.startswith("website/"):
            targets.add("tests/test_presentation.py")
        elif name in DOCS or name.startswith((".agents/", "changelog.d/", "docs/")):
            continue
        elif name.startswith("static/css/") and path.suffix == ".css":
            targets.update(UI_TESTS)
        elif (
            (root == "tests" or (root in APPS and path.parts[1:2] == ("tests",)))
            and path.match("test_*.py")
            and path.is_file()
            and not path.is_symlink()
        ):
            targets.add(name)
            tested_apps.add(root)
        elif (
            root in APPS
            and len(path.parts) == 2
            and path.stem.split("_")[-1] in {"forms", "views", "queries", "lists"}
            and path.suffix == ".py"
            and not any(word in name for word in SENSITIVE)
        ):
            changed_apps.add(root)
        elif (
            root in APPS
            and path.parts[1:2] == ("templates",)
            and path.suffix == ".html"
            and not any(word in name for word in SENSITIVE)
        ):
            targets.update(UI_TESTS | PAGE_TESTS)
            changed_apps.add(root)
        else:
            return None
    if len(targets) > 10 or not changed_apps <= tested_apps:
        return None
    return sorted(targets)


def main():
    # Checkout uses the pull request merge commit with both parents. Include both
    # sides of renames and keep whitespace and unusual filenames intact.
    diff = subprocess.check_output(
        ["git", "diff", "--name-only", "-z", "--no-renames", "HEAD^1", "HEAD"]
    )
    paths = [os.fsdecode(item) for item in diff.split(b"\0") if item]
    targets = select(paths)
    if os.environ.get("DRAFT") == "true":
        targets = sorted(BASE_TESTS)
        print("Draft. Re-evaluate the complete change when ready for review.")
    if targets is not None:
        subprocess.run([sys.executable, "-m", "pytest", "-q", "--", *targets], check=True)
    mode = "full" if targets is None else "focused"
    print(f"PR test scope: {mode}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print(f"scope={mode}", file=output)


if __name__ == "__main__":
    main()
