"""Check the historic Bash entry without contacting Git or notification services."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASH: str = shutil.which("bash") or ""
if not BASH:
    raise RuntimeError("bash is required for entrypoint tests")


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.checkout = self.root / "checkout with spaces"
        self.checkout.mkdir()
        self.caller = self.root / "arbitrary caller"
        self.caller.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.command_log = self.root / "forbidden-commands.log"
        shutil.copyfile(ROOT / "quick-update.sh", self.checkout / "quick-update.sh")
        self.environment = os.environ.copy()
        self.environment["PATH"] = str(self.bin) + os.pathsep + self.environment.get("PATH", "")
        self.environment["PYTHONDONTWRITEBYTECODE"] = "1"
        self.environment["QX_TEST_COMMAND_LOG"] = str(self.command_log)
        for name in ("git", "curl"):
            self.executable(name, f"""
import os
from pathlib import Path
Path(os.environ["QX_TEST_COMMAND_LOG"]).write_text({name!r}, encoding="utf-8")
raise SystemExit(91)
""")

    def executable(self, name, body):
        path = self.bin / name
        # An absolute interpreter avoids recursively invoking the python3 test stub.
        path.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} - "$@" <<\'PY\'\n{body}\nPY\n',
            encoding="utf-8",
        )
        path.chmod(0o755)

    def invoke(self, arguments):
        return subprocess.run(
            [BASH, str(self.checkout / "quick-update.sh"), *arguments],
            cwd=self.caller,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def fake_python(self, environment_keys=()):
        self.executable("python3", f"""
import json
import os
import sys
print(json.dumps({{
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "environment": {{key: os.environ.get(key) for key in {tuple(environment_keys)!r}}},
}}, ensure_ascii=False))
raise SystemExit(int(os.environ.get("QX_TEST_EXIT", "0")))
""")

    def test_forwards_webhook_and_every_argument_without_shell_expansion(self):
        self.fake_python()
        arguments = [
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=1234-abcd",
            "", "with spaces", "中文", "line one\nline two", 'quote"and\\slash',
            "$(touch should-never-exist)", "*", "--workers", "3",
        ]
        result = self.invoke(arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["argv"], ["-u", str(self.checkout / "scripts/update.py"), *arguments])
        self.assertEqual(Path(record["cwd"]), self.caller)
        self.assertFalse((self.caller / "should-never-exist").exists())
        self.assertFalse(self.command_log.exists())

    def test_preserves_proxy_environment_and_runner_exit_status(self):
        proxies = {
            "HTTP_PROXY": "http://http-proxy.example.test:8080",
            "HTTPS_PROXY": "http://https-proxy.example.test:8080",
            "ALL_PROXY": "socks5h://all-proxy.example.test:1080",
            "NO_PROXY": "localhost,127.0.0.1",
            "http_proxy": "http://lowercase-proxy.example.test:8080",
            "https_proxy": "http://lowercase-https.example.test:8080",
            "all_proxy": "socks5h://lowercase-socks.example.test:1080",
            "no_proxy": "localhost,127.0.0.1",
            "PROXYCHAINS_CONF_FILE": "/tmp/proxy config.conf",
            "PROXYCHAINS_QUIET_MODE": "1",
            "SKIP_SET_HYPER_PROXY": "true",
        }
        self.environment.update(proxies)
        self.environment["QX_TEST_EXIT"] = "23"
        self.fake_python(proxies)
        result = self.invoke([])
        self.assertEqual(result.returncode, 23, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["environment"], proxies)
        self.assertEqual(record["argv"], ["-u", str(self.checkout / "scripts/update.py")])
        self.assertFalse(self.command_log.exists())

    def test_help_uses_real_runner_without_git_or_notification_side_effects(self):
        shutil.copytree(ROOT / "scripts", self.checkout / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        rules = self.checkout / "QuantumultX"
        rules.mkdir()
        canary = rules / "ClashRule.conf"
        canary.write_bytes(b"help must not read or replace this invalid config\n")
        self.environment.pop("QX_UPDATE_LOCK_FD", None)
        self.environment.pop("QX_UPDATE_SYNCED_HEAD", None)
        commands = (
            ("update shim", [BASH, str(self.checkout / "quick-update.sh"), "--help"], self.caller),
            ("converter script", [sys.executable, str(self.checkout / "scripts/Convert2QX.py"), "--help"], self.caller),
            ("converter module", [sys.executable, "-m", "scripts.Convert2QX", "--help"], self.checkout),
        )
        for entrypoint, command, directory in commands:
            with self.subTest(entrypoint=entrypoint):
                result = subprocess.run(
                    command, cwd=directory, env=self.environment, capture_output=True,
                    text=True, check=False, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("usage:", result.stdout.lower())
                self.assertFalse(self.command_log.exists())
                self.assertFalse((self.checkout / ".qx-cache").exists())
                self.assertEqual(canary.read_bytes(), b"help must not read or replace this invalid config\n")


if __name__ == "__main__":
    unittest.main()
