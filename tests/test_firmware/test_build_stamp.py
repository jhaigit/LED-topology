"""The commit id a firmware build carries says "+" when the build is not of
that commit alone.

Every sketch's Makefile stamps the build with the repository's commit id
(`Git: fa9abed` in the device's `info`). The owner, 2026-12-03, on a board
whose sketch was in no commit at all and still said `fa9abed`: "Should a
non-clean build not report a "+" at the end of the GIT id?" It should. The id
is followed by "+" whenever the working tree differs from the commit: a
tracked file changed, a change staged, or a file git has not been told about.
Files the repository ignores, the build's own output among them, do not count.

Each Makefile's own stamp is asked for here, in a small repository made for
the purpose, so the rule is checked as the build applies it.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAKEFILES = sorted((ROOT / "arduino").glob("*/Makefile"))

# What a sketch's directory is called in the repository made for a test.
SKETCH_DIR = Path("arduino") / "sketch"
TRACKED = SKETCH_DIR / "sketch.ino"

CLEAN_STAMP = re.compile(r"[0-9a-f]{7}")

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("make") is None,
    reason="git and make are needed",
)


def git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True, env=environment(repo),
    )


def environment(repo):
    """Git as the test set it up: no settings of the user's, and no
    repository further up the tree taken for this one."""
    return dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                GIT_CEILING_DIRECTORIES=str(Path(repo).parent))


def stamp(makefile, repo):
    """The commit id this Makefile would put in a build made in the repository's sketch."""
    result = subprocess.run(
        ["make", "--no-print-directory", "-f", str(makefile),
         "--eval", "print-stamp:\n\t@echo '$(GIT_COMMIT)'", "print-stamp"],
        cwd=Path(repo) / SKETCH_DIR, capture_output=True, text=True, env=environment(repo),
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A repository with one commit, ignoring what the real one ignores."""
    root = tmp_path / "repo"
    (root / SKETCH_DIR).mkdir(parents=True)
    shutil.copy(ROOT / ".gitignore", root / ".gitignore")
    (root / TRACKED).write_text("void setup() {}\nvoid loop() {}\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")
    return root


def sketch_name(makefile):
    return makefile.parent.name


def test_every_sketch_is_checked():
    """A sketch whose Makefile stamps no commit id would pass by not being asked."""
    assert MAKEFILES, "no sketch Makefiles found"
    for makefile in MAKEFILES:
        assert "GIT_COMMIT" in makefile.read_text(), f"{sketch_name(makefile)} stamps no commit id"


@pytest.mark.parametrize("makefile", MAKEFILES, ids=sketch_name)
class TestBuildStamp:
    def test_a_build_of_the_commit_alone(self, makefile, repo):
        assert CLEAN_STAMP.fullmatch(stamp(makefile, repo))

    def test_a_tracked_file_changed(self, makefile, repo):
        (repo / TRACKED).write_text("// changed\n")
        assert stamp(makefile, repo).endswith("+")

    def test_a_change_staged(self, makefile, repo):
        """Staged, the change is no longer a difference between the files and
        the index, which is all `git diff` looks at."""
        (repo / TRACKED).write_text("// changed\n")
        git(repo, "add", "-A")
        assert stamp(makefile, repo).endswith("+")

    def test_a_file_git_has_not_been_told_about(self, makefile, repo):
        """A new header in the sketch, or the whole sketch before its first commit."""
        (repo / SKETCH_DIR / "new.h").write_text("// new\n")
        assert stamp(makefile, repo).endswith("+")

    def test_a_new_file_elsewhere_in_the_repository(self, makefile, repo):
        """The id is the repository's, so is the "+": a sketch is built from
        more than its own directory (arduino/libraries), and a "+" too many
        misleads less than one too few."""
        (repo / "arduino" / "libraries").mkdir()
        (repo / "arduino" / "libraries" / "new.h").write_text("// new\n")
        assert stamp(makefile, repo).endswith("+")

    def test_new_files_count_whatever_the_users_git_shows(self, makefile, repo):
        git(repo, "config", "status.showUntrackedFiles", "no")
        (repo / SKETCH_DIR / "new.h").write_text("// new\n")
        assert stamp(makefile, repo).endswith("+")

    def test_what_a_build_leaves_behind_does_not_count(self, makefile, repo):
        """build_info.cpp and build/ are written by the build itself: the
        second build of a clean commit is still a build of that commit."""
        (repo / SKETCH_DIR / "build_info.cpp").write_text("// generated\n")
        (repo / SKETCH_DIR / "build").mkdir()
        (repo / SKETCH_DIR / "build" / "sketch.ino.bin").write_bytes(b"\x00")
        assert CLEAN_STAMP.fullmatch(stamp(makefile, repo))

    def test_outside_a_repository(self, makefile, tmp_path):
        """A copy of the sources without their history: no id, and nothing to compare with."""
        (tmp_path / "plain" / SKETCH_DIR).mkdir(parents=True)
        assert stamp(makefile, tmp_path / "plain") == "unknown"
