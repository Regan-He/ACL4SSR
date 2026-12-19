"""Protect repository boundaries and the lifetime of Git hook processes."""

import fcntl
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts.update import UpdateError, Updater

ROOT = Path(__file__).resolve().parents[1]
BASH: str = shutil.which("bash") or ""
if not BASH:
    raise RuntimeError("bash is required for update safety tests")


class SilentNotifier:
    def send(self, *_args, **_kwargs):
        return True


class ProcessGroupSafetyTests(unittest.TestCase):
    def test_permission_error_allows_only_empty_or_exited_process_groups(self):
        for output in ("", "123 Z\n123 Zs\n456 S\n", "123 X\n123 Z+\n"):
            with self.subTest(output=output):
                result = subprocess.CompletedProcess(["ps"], 0, output, "")
                with mock.patch("scripts.update.os.killpg", side_effect=PermissionError("denied")), \
                        mock.patch("scripts.update.subprocess.run", return_value=result):
                    Updater.signal_git_group(123, signal.SIGKILL)

    def test_permission_error_does_not_ignore_a_live_group_member(self):
        for output in ("123 S\n", "123 D\n123 Z\n", "123 R+\n456 Z\n"):
            with self.subTest(output=output):
                result = subprocess.CompletedProcess(["ps"], 0, output, "")
                with mock.patch("scripts.update.os.killpg", side_effect=PermissionError("denied")), \
                        mock.patch("scripts.update.subprocess.run", return_value=result), \
                        self.assertRaises(PermissionError):
                    Updater.signal_git_group(123, signal.SIGKILL)

    def test_permission_error_is_fatal_when_group_state_cannot_be_checked(self):
        failures = (
            OSError("ps is unavailable"),
            subprocess.CalledProcessError(1, ["ps"]),
            subprocess.TimeoutExpired(["ps"], 5),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), \
                    mock.patch("scripts.update.os.killpg", side_effect=PermissionError("denied")), \
                    mock.patch("scripts.update.subprocess.run", side_effect=failure), \
                    self.assertRaises(PermissionError):
                Updater.signal_git_group(123, signal.SIGKILL)


class UpdateSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.repo = self.root / "parent-repo"
        self.remote = self.root / "remote.git"
        self.git(self.root, "init", "--bare", "-b", "main", str(self.remote))
        self.git(self.root, "init", "-b", "main", str(self.repo))
        self.git(self.repo, "config", "user.name", "Update Safety Test")
        self.git(self.repo, "config", "user.email", "safety@example.test")
        self.git(self.repo, "config", "commit.gpgsign", "false")
        self.outside = self.repo / "outside-intended-repo.txt"
        self.outside.write_text("stable committed contents\n", encoding="utf-8")
        self.git(self.repo, "add", "outside-intended-repo.txt")
        self.git(self.repo, "commit", "-m", "baseline")
        self.git(self.repo, "remote", "add", "origin", str(self.remote))
        self.git(self.repo, "push", "-u", "origin", "main")

    @staticmethod
    def git(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args], check=True,
            capture_output=True,
        )

    def nested_bundle(self):
        nested = self.repo / "tools" / "ACL4SSR"
        nested.mkdir(parents=True)
        self.outside.write_text("unsaved developer work outside the bundle\n", encoding="utf-8")
        return nested

    def assert_parent_work_preserved(self):
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "unsaved developer work outside the bundle\n")
        self.assertFalse((self.repo / ".git/FETCH_HEAD").exists(), "Nested bundle must not fetch its parent repository")

    def test_synchronize_rejects_parent_git_repository_before_fetch_or_reset(self):
        nested = self.nested_bundle()
        updater = Updater(nested, SilentNotifier())
        with self.assertRaises(UpdateError):
            updater.synchronize()
        self.assert_parent_work_preserved()

    def test_nested_cli_bundle_does_not_clean_parent_work_or_create_update_state(self):
        nested = self.nested_bundle()
        shutil.copyfile(ROOT / "quick-update.sh", nested / "quick-update.sh")
        shutil.copytree(ROOT / "scripts", nested / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        environment = os.environ.copy()
        environment.pop("QX_UPDATE_LOCK_FD", None)
        environment.pop("QX_UPDATE_SYNCED_HEAD", None)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run(
            [BASH, str(nested / "quick-update.sh")],
            cwd=self.root, env=environment, capture_output=True, text=True,
            check=False, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_parent_work_preserved()
        self.assertTrue((nested / "quick-update.sh").exists(), "Nested bundle must not be removed by git clean")
        self.assertFalse((nested / ".qx-cache").exists(), "Reject the wrong Git root before acquiring update state")

    def test_successful_git_hook_cannot_write_after_the_next_updater_acquires_lock(self):
        release = self.root / "release-background-hook"
        pid_file = self.root / "background-hook.pid"
        late_write = self.repo / "late-hook-write"
        child = (
            "import os,time\nfrom pathlib import Path\n"
            f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "deadline=time.monotonic()+10\n"
            f"while not Path({str(release)!r}).exists() and time.monotonic()<deadline: time.sleep(.01)\n"
            f"if Path({str(release)!r}).exists(): Path({str(late_write)!r}).write_text('late write')\n"
        )
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(
            f"#!{sys.executable}\nimport subprocess,sys,time\nfrom pathlib import Path\n"
            f"child=subprocess.Popen([sys.executable,'-c',{child!r}], stdin=subprocess.DEVNULL, "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)\n"
            "deadline=time.monotonic()+3\n"
            f"while not Path({str(pid_file)!r}).exists() and child.poll() is None and time.monotonic()<deadline: time.sleep(.01)\n"
            f"assert Path({str(pid_file)!r}).exists(), 'background hook failed to start'\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        updater = Updater(self.repo, SilentNotifier())
        try:
            with updater.locked():
                result = updater.git("commit", "--allow-empty", "-m", "background hook")
                self.assertEqual(result.returncode, 0)
            with (self.repo / ".qx-cache/update.lock").open("a") as next_owner:
                fcntl.flock(next_owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release.write_text("the next updater now owns the lock", encoding="utf-8")
                deadline = time.monotonic() + 0.5
                while not late_write.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(late_write.exists(), "A completed Git command left a hook writing under another updater's lock")
        finally:
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    unittest.main()
