"""Run the real shell and Python coordinator together against local services."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.test_converter import rule_server

ROOT = Path(__file__).resolve().parents[1]
BASH: str = shutil.which("bash") or ""
if not BASH:
    raise RuntimeError("bash is required for pipeline tests")


class PipelineTests(unittest.TestCase):
    def test_real_pipeline_publishes_revalidates_and_restores_suppressed_rules(self):
        with tempfile.TemporaryDirectory() as directory, rule_server() as (base, replies, records, _concurrency):
            root = Path(directory)
            remote, seed, client = root / "remote.git", root / "seed", root / "client"

            def git(cwd, *args):
                return subprocess.run(
                    ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
                ).stdout.strip()

            git(root, "init", "--bare", "-b", "main", str(remote))
            git(root, "init", "-b", "main", str(seed))
            (seed / "QuantumultX").mkdir()
            for name in ("quick-update.sh", ".gitignore", "QuantumultX/post_process.sh"):
                shutil.copyfile(ROOT / name, seed / name)
            shutil.copytree(ROOT / "scripts", seed / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
            (seed / "QuantumultX/ClashRule.conf").write_text(
                f"[Low]\nlevel=1\nGlobalDirect/low.list={base}/low\n"
                f"[High]\nlevel=100\nAdBlock/high.list={base}/high\n"
            )
            (seed / "QuantumultX/ClashRule-lock.json").write_text("{}")
            for repo in (seed,):
                git(repo, "config", "user.name", "Pipeline Test")
                git(repo, "config", "user.email", "pipeline@example.test")
                git(repo, "config", "commit.gpgsign", "false")
            git(seed, "add", "-A")
            git(seed, "commit", "-m", "initial")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "-u", "origin", "main")
            git(root, "clone", str(remote), str(client))
            git(client, "config", "user.name", "Pipeline Test")
            git(client, "config", "user.email", "pipeline@example.test")
            git(client, "config", "commit.gpgsign", "false")
            replies["/low"] = {"text": "IP-CIDR,10.0.0.0/8,no-resolve\n", "etag": '"low1"'}
            replies["/high"] = {"text": "IP-CIDR,10.0.0.0/8,no-resolve\n", "etag": '"high1"'}

            def update():
                result = subprocess.run(
                    [BASH, str(client / "quick-update.sh")], cwd=root,
                    check=False, capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            update()
            stable = git(remote, "rev-parse", "main")
            self.assertEqual(git(remote, "show", "main:QuantumultX/GlobalDirect/low.list"), "")
            self.assertEqual(git(remote, "show", "main:QuantumultX/AdBlock/high.list"), "IP-CIDR,10.0.0.0/8,High,no-resolve")
            self.assertNotIn(".qx-cache", git(remote, "ls-tree", "--name-only", "-r", "main"))
            records.clear()
            update()
            self.assertEqual(stable, git(remote, "rev-parse", "main"))
            self.assertEqual([status for _path, _headers, status in records], [304, 304])
            replies["/high"] = {"text": "DOMAIN,high.example\n", "etag": '"high2"'}
            update()
            self.assertEqual(
                git(remote, "show", "main:QuantumultX/GlobalDirect/low.list"),
                "IP-CIDR,10.0.0.0/8,Low,no-resolve",
            )
            # The historic standalone entry also works when called outside the checkout.
            result = subprocess.run(
                [BASH, str(client / "QuantumultX/post_process.sh")], cwd=root,
                check=False, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
