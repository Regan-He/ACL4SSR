"""Exercise the updater only against disposable repositories and local remotes."""
import fcntl
import json
import os
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from scripts.notify import Notifier

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "quick-update.sh"
BASH: str = shutil.which("bash") or ""
GIT: str = shutil.which("git") or ""
if not BASH or not GIT:
    raise RuntimeError("bash and git are required for update tests")


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.remote = self.root / "remote.git"
        self.seed = self.root / "seed"
        self.client = self.root / "client"
        self.git(self.root, "init", "--bare", "-b", "main", str(self.remote))
        self.git(self.root, "init", "-b", "main", str(self.seed))
        self.configure(self.seed)
        (self.seed / "quick-update.sh").write_text(SCRIPT.read_text())
        shutil.copytree(ROOT / "scripts", self.seed / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        (self.seed / ".gitignore").write_text("tmp\n/.qx-cache/\n__pycache__\n")
        rules = self.seed / "QuantumultX"
        (rules / "Rules").mkdir(parents=True)
        (rules / "ClashRule.conf").write_text(
            "[TAG]\nlevel=1\nRules/a.list=https://example.test/a\n"
            "Rules/b.list=https://example.test/b\nRules/new name.list=https://example.test/new\n"
        )
        (rules / "ClashRule-lock.json").write_text(json.dumps({
            "QuantumultX/Rules/a.list": "a", "QuantumultX/Rules/b.list": "b"
        }))
        (rules / "filter_remote.conf").write_text("subscriptions\n")
        (rules / "Rules/a.list").write_text("original a\n")
        (rules / "Rules/b.list").write_text("original b\n")
        (self.seed / "baseline.txt").write_text("initial\n")
        self.write_converter("from pathlib import Path\nPath('.git/processed').write_text(Path('baseline.txt').read_text())\n")
        self.commit(self.seed, "initial")
        self.git(self.seed, "remote", "add", "origin", str(self.remote))
        self.git(self.seed, "push", "-u", "origin", "main")
        self.git(self.root, "clone", str(self.remote), str(self.client))
        self.configure(self.client)

    def git(self, cwd, *args, check=True):
        return subprocess.run([GIT, "-C", str(cwd), *args], check=check, capture_output=True, text=True)

    def configure(self, path):
        self.git(path, "config", "user.email", "updater@example.test")
        self.git(path, "config", "user.name", "Updater Test")
        self.git(path, "config", "commit.gpgsign", "false")

    def commit(self, path, message):
        self.git(path, "add", "-A")
        self.git(path, "commit", "-m", message)
        return self.git(path, "rev-parse", "HEAD").stdout.strip()

    def write_converter(self, source):
        (self.seed / "scripts/Convert2QX.py").write_text(
            "class Convert2QX:\n"
            "    def __init__(self, workers=4):\n        self.workers = workers\n"
            "    def init(self):\n        pass\n"
            "    def clean(self):\n        pass\n"
            "    def run(self):\n" + textwrap.indent(source, "        ")
        )

    def publish_seed(self, message="remote update"):
        head = self.commit(self.seed, message)
        self.git(self.seed, "push", "origin", "main")
        return head

    def run_update(self, *args, env=None, bash=BASH):
        return subprocess.run([bash, str(self.client / "quick-update.sh"), *args], cwd=self.root,
                              env=env, capture_output=True, check=False, text=True, timeout=15)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_remote_wins_over_diverged_local_state_and_only_cache_survives(self):
        (self.client / "baseline.txt").write_text("local commit\n")
        local_head = self.commit(self.client, "unpublished local commit")
        (self.seed / "baseline.txt").write_text("remote latest\n")
        remote_head = self.publish_seed()
        (self.client / "baseline.txt").write_text("unfinished modification\n")
        (self.client / "staged.tmp").write_text("unfinished staged file")
        self.git(self.client, "add", "staged.tmp")
        (self.client / "untracked.tmp").write_text("unfinished")
        (self.client / "tmp").mkdir()
        (self.client / "tmp/ignored").write_text("unfinished")
        (self.client / ".qx-cache").mkdir()
        (self.client / ".qx-cache/source").write_text("complete source snapshot")
        result = self.run_update()
        self.assert_success(result)
        self.assertEqual((self.client / ".git/processed").read_text(), "remote latest\n")
        self.assertEqual(self.git(self.client, "rev-parse", "HEAD").stdout.strip(), remote_head)
        self.assertNotEqual(remote_head, local_head)
        for name in ("staged.tmp", "untracked.tmp", "tmp"):
            self.assertFalse((self.client / name).exists(), name)
        self.assertEqual((self.client / ".qx-cache/source").read_text(), "complete source snapshot")
        self.assertEqual(self.git(self.client, "status", "--porcelain").stdout, "")

    def test_unpublished_local_commit_is_discarded_even_when_remote_is_unchanged(self):
        remote_head = self.git(self.seed, "rev-parse", "HEAD").stdout.strip()
        (self.client / "baseline.txt").write_text("unpublished\n")
        self.commit(self.client, "local ahead")
        self.assert_success(self.run_update())
        self.assertEqual(self.git(self.client, "rev-parse", "HEAD").stdout.strip(), remote_head)
        self.assertEqual((self.client / ".git/processed").read_text(), "initial\n")

    def test_fetch_failure_does_not_clean_or_process(self):
        self.git(self.client, "remote", "set-url", "origin", str(self.root / "missing.git"))
        (self.client / "baseline.txt").write_text("keep on fetch failure")
        (self.client / "unfinished").write_text("keep on fetch failure")
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.client / ".git/processed").exists())
        self.assertEqual((self.client / "baseline.txt").read_text(), "keep on fetch failure")
        self.assertTrue((self.client / "unfinished").exists())

    def test_clean_failure_stops_before_processing(self):
        binaries = self.root / "bin"
        binaries.mkdir()
        wrapper = binaries / "git"
        wrapper.write_text('#!/bin/sh\nif [ "$1" = clean ]; then exit 55; fi\nexec "' + GIT + '" "$@"\n')
        wrapper.chmod(0o755)
        env = dict(os.environ, PATH=str(binaries) + os.pathsep + os.environ["PATH"])
        result = self.run_update(env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.client / ".git/processed").exists())

    def test_converter_failure_does_not_publish(self):
        self.write_converter("raise SystemExit(19)\n")
        remote_head = self.publish_seed()
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git(self.remote, "rev-parse", "main").stdout.strip(), remote_head)

    def test_added_deleted_modified_targets_are_published_without_unrelated_staged_files(self):
        self.write_converter("""from pathlib import Path
import subprocess
Path('QuantumultX/Rules/a.list').write_text('updated a\\n')
Path('QuantumultX/Rules/b.list').unlink()
Path('QuantumultX/Rules/new name.list').write_text('new rule\\n')
Path('unrelated.txt').write_text('do not publish')
Path('QuantumultX/rogue.list').write_text('do not publish')
subprocess.run(['git', 'add', 'unrelated.txt', 'QuantumultX/rogue.list'], check=True)
""")
        self.publish_seed()
        result = self.run_update()
        self.assert_success(result)
        changed = self.git(self.remote, "diff-tree", "--no-commit-id", "--name-status", "-r", "main").stdout
        self.assertEqual(set(changed.splitlines()), {
            "M\tQuantumultX/Rules/a.list", "D\tQuantumultX/Rules/b.list", "A\tQuantumultX/Rules/new name.list"
        })
        self.assertNotEqual(self.git(self.client, "diff", "--cached", "--name-only").stdout, "")

    def test_remote_script_is_reloaded_after_sync(self):
        script = (self.seed / "quick-update.sh").read_text()
        script = script.replace('exec python3', 'export QX_REMOTE_SCRIPT_VERSION=latest\nexec python3', 1)
        (self.seed / "quick-update.sh").write_text(script)
        self.write_converter("import os\nfrom pathlib import Path\nPath('.git/processed').write_text(os.environ['QX_REMOTE_SCRIPT_VERSION'])\n")
        self.publish_seed()
        self.assert_success(self.run_update())
        self.assertEqual((self.client / ".git/processed").read_text(), "latest")

    def test_push_rejects_remote_changes_without_force(self):
        self.write_converter("from pathlib import Path\nimport subprocess\n"
                             + "seed = " + repr(str(self.seed)) + "\n"
                             + "Path(seed, 'baseline.txt').write_text('another machine\\n')\n"
                             + "subprocess.run(['git', '-C', seed, 'commit', '-am', 'another machine'], check=True)\n"
                             + "subprocess.run(['git', '-C', seed, 'push', 'origin', 'main'], check=True)\n"
                             + "Path('QuantumultX/Rules/a.list').write_text('our update\\n')\n")
        self.publish_seed()
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git(self.remote, "show", "main:baseline.txt").stdout, "another machine\n")
        self.assertEqual(self.git(self.remote, "show", "main:QuantumultX/Rules/a.list").stdout, "original a\n")

    def test_existing_update_lock_prevents_cleaning(self):
        (self.client / ".qx-cache").mkdir()
        lock = (self.client / ".qx-cache/update.lock").open("w")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (self.client / "unfinished").write_text("still here")
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.client / "unfinished").exists())
        self.assertFalse((self.client / ".git/processed").exists())

    def test_lock_remains_held_during_converter_and_publish(self):
        ready, release = self.root / "ready", self.root / "release"
        push_ready, push_release = self.root / "push-ready", self.root / "push-release"
        self.write_converter("from pathlib import Path\nimport fcntl, os, time\n"
                             + "fd = int(os.environ['QX_UPDATE_LOCK_FD'])\n"
                             + "actual, expected = os.fstat(fd), os.stat('.qx-cache/update.lock')\n"
                             + "assert (actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino)\n"
                             + "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                             + f"Path({str(ready)!r}).write_text('ready')\n"
                             + f"while not Path({str(release)!r}).exists():\n    time.sleep(0.02)\n"
                             + "Path('QuantumultX/Rules/a.list').write_text('updated during locked conversion\\n')\n")
        self.publish_seed()
        hook = self.client / ".git/hooks/pre-push"
        hook.write_text("#!/usr/bin/env python3\nfrom pathlib import Path\nimport time\n"
                        + f"Path({str(push_ready)!r}).write_text('ready')\n"
                        + f"while not Path({str(push_release)!r}).exists():\n    time.sleep(0.02)\n")
        hook.chmod(0o755)
        first = subprocess.Popen([BASH, str(self.client / "quick-update.sh")], cwd=self.root,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: first.poll() is None and first.kill())
        deadline = time.monotonic() + 5
        while not ready.exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists())
        second = self.run_update()
        self.assertNotEqual(second.returncode, 0)
        release.write_text("continue")
        deadline = time.monotonic() + 5
        while not push_ready.exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(push_ready.exists())
        third = self.run_update()
        self.assertNotEqual(third.returncode, 0)
        push_release.write_text("continue")
        stdout, stderr = first.communicate(timeout=10)
        self.assertEqual(first.returncode, 0, stdout + stderr)

    def test_notification_json_is_valid_and_http_failure_is_nonfatal(self):
        message = 'quote " and \\ and newline\nnext'
        files = ['QuantumultX/with space.list', 'QuantumultX/quote".list']
        with mock.patch("scripts.notify.requests.Session") as session_factory:
            session = session_factory.return_value
            response = session.post.return_value
            response.status_code = 200
            response.json.return_value = {"errcode": 0}
            with Notifier('https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=ab-12') as notifier:
                self.assertTrue(notifier.send(message, "#123456", files=files))
                payload = session.post.call_args.kwargs["json"]
                prepared = requests.Request("POST", "https://example.test", json=payload).prepare()
                body = prepared.body
                if not isinstance(body, bytes):
                    self.fail("Prepared request body must be bytes")
                self.assertEqual(json.loads(body), payload)
                self.assertIn(message, payload["markdown"]["content"])
                self.assertIn('2. QuantumultX/quote".list', payload["markdown"]["content"])
                self.assertEqual(session.post.call_args.kwargs["timeout"], (10, 20))
                session.post.side_effect = requests.Timeout("do not block the updater")
                self.assertFalse(notifier.send(message, "#123456"))
        # Invalid webhook and transport failure are both best effort. Exercise the
        # complete pipeline too so failure cannot mask successful rule publication.
        result = self.run_update("invalid-webhook")
        self.assert_success(result)
        self.assertTrue((self.client / ".git/processed").exists())

    def test_workers_are_forwarded_to_converter_in_the_runner_process(self):
        self.write_converter("import __main__\nfrom pathlib import Path\n"
                             "assert __main__.__file__.endswith('/scripts/update.py')\n"
                             "Path('.git/processed').write_text(str(self.workers))\n")
        self.publish_seed()
        self.assert_success(self.run_update("--workers", "6"))
        self.assertEqual((self.client / ".git/processed").read_text(), "6")

    def test_invalid_workers_stop_before_sync_or_processing(self):
        result = self.run_update("--workers", "0")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.client / ".qx-cache").exists())
        self.assertFalse((self.client / ".git/processed").exists())

    def test_missing_legacy_lock_is_compatible_with_first_publication(self):
        (self.seed / "QuantumultX/ClashRule-lock.json").unlink()
        self.write_converter("from pathlib import Path\n"
                             "Path('QuantumultX/ClashRule-lock.json').write_text('{}')\n"
                             "Path('QuantumultX/Rules/a.list').write_text('new a\\n')\n")
        self.publish_seed()
        self.assert_success(self.run_update())
        self.assertEqual(self.git(self.remote, "show", "main:QuantumultX/Rules/a.list").stdout, "new a\n")

    def test_empty_legacy_lock_is_compatible_with_publication(self):
        (self.seed / "QuantumultX/ClashRule-lock.json").write_text("")
        self.write_converter("from pathlib import Path\n"
                             "Path('QuantumultX/Rules/a.list').write_text('new a\\n')\n")
        self.publish_seed()
        self.assert_success(self.run_update())
        self.assertEqual(self.git(self.remote, "show", "main:QuantumultX/Rules/a.list").stdout, "new a\n")

    def test_malformed_legacy_lock_is_not_mistaken_for_missing_lock(self):
        (self.seed / "QuantumultX/ClashRule-lock.json").write_text("{broken")
        self.write_converter("from pathlib import Path\n"
                             "Path('QuantumultX/Rules/a.list').write_text('do not publish\\n')\n")
        remote_head = self.publish_seed()
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git(self.remote, "rev-parse", "main").stdout.strip(), remote_head)

    def test_sigterm_stops_git_hook_descendants_before_releasing_lock(self):
        ready, release = self.root / "hook-ready", self.root / "release-orphan"
        orphan_write = self.root / "orphan-wrote"
        descriptor_state = self.root / "hook-descriptor-state"
        self.write_converter("from pathlib import Path\n"
                             "Path('QuantumultX/Rules/a.list').write_text('new a\\n')\n")
        self.publish_seed()
        child_code = (
            "from pathlib import Path\nimport signal,time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"Path({str(ready)!r}).write_text('ready')\n"
            f"while not Path({str(release)!r}).exists():\n    time.sleep(0.02)\n"
            f"Path({str(orphan_write)!r}).write_text('orphan continued after unlock')\n"
        )
        hook = self.client / ".git/hooks/pre-push"
        hook.write_text(
            "#!/usr/bin/env python3\nimport os,subprocess,sys\nfrom pathlib import Path\n"
            "try:\n    os.fstat(int(os.environ['QX_UPDATE_LOCK_FD']))\n"
            "except OSError:\n"
            f"    Path({str(descriptor_state)!r}).write_text('closed')\n"
            "else:\n"
            f"    Path({str(descriptor_state)!r}).write_text('inherited')\n"
            f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
            "child.wait()\n"
        )
        hook.chmod(0o755)
        process = subprocess.Popen([BASH, str(self.client / "quick-update.sh")], cwd=self.root,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        deadline = time.monotonic() + 5
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists())
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=8)
        self.assertEqual(process.returncode, 17, stdout + stderr)
        self.assertEqual(descriptor_state.read_text(), "closed")
        release.write_text("orphan must already have stopped")
        time.sleep(0.1)
        self.assertFalse(orphan_write.exists())
        hook.unlink()
        self.assert_success(self.run_update())

    def test_git_communication_error_stops_and_reaps_its_process_group(self):
        from scripts.update import Updater

        updater = Updater(self.client, mock.Mock())
        with mock.patch("scripts.update.subprocess.Popen") as popen, mock.patch("scripts.update.os.killpg") as killpg:
            process = popen.return_value
            process.pid = 43210
            process.communicate.side_effect = OSError("pipe read failed")
            process.wait.side_effect = [subprocess.TimeoutExpired("git", 5), 0]
            with self.assertRaisesRegex(OSError, "pipe read failed"):
                updater.git("status")
        self.assertEqual(process.wait.call_args_list, [mock.call(timeout=5), mock.call()])
        killpg.assert_any_call(process.pid, signal.SIGTERM)
        killpg.assert_any_call(process.pid, signal.SIGKILL)
        process.stdout.close.assert_called_once_with()
        process.stderr.close.assert_called_once_with()
        self.assertIsNone(updater.process)

    def test_notifier_close_interruption_still_restores_signal_handlers(self):
        from scripts import update

        previous = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}
        with mock.patch.object(update, "Notifier") as notifier, mock.patch.object(update, "Updater") as updater, \
                mock.patch.object(update.os, "chdir"):
            updater.return_value.run.return_value = 0
            notifier.return_value.close.side_effect = InterruptedError("shutdown interrupted")
            with self.assertRaisesRegex(InterruptedError, "shutdown interrupted"):
                update.main([])
        self.assertEqual({signum: signal.getsignal(signum) for signum in previous}, previous)

    @unittest.skipUnless(Path("/bin/bash").exists(), "system bash is unavailable")
    def test_system_bash_runs_the_pipeline(self):
        self.assert_success(self.run_update(bash="/bin/bash"))


if __name__ == "__main__":
    unittest.main()
