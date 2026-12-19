#!/usr/bin/env python3
"""Synchronize the remote baseline, build rule outputs, and publish their changes."""
from __future__ import annotations

import argparse
import fcntl
import importlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Protocol

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.notify import Notifier


class UpdateError(Exception):
    """An update failed without permission to publish further changes."""


class UpdateInterrupted(InterruptedError):
    """A termination request must bypass best-effort notification handlers."""


class NotifierProtocol(Protocol):
    def send(self, message: str, color: str, files: Sequence[str] = ()) -> bool: ...


class Updater:
    def __init__(self, repo: Path, notifier: NotifierProtocol, workers: int = 4):
        self.repo = Path(repo)
        self.notifier = notifier
        self.workers = workers
        self.process: subprocess.Popen | None = None
        self.starting_git = False
        self.pending_signal = None

    def interrupted(self, signum, _frame):
        # A Git child (including its hooks) must finish before the shared lock is
        # released. The exception also allows the converter to roll back writes.
        if self.starting_git:
            self.pending_signal = signum
            return
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        process = self.process
        if process is not None:
            self.stop_git(process, signum)
            self.process = None
        raise UpdateInterrupted(f"更新被信号 {signum} 中断。")

    @staticmethod
    def signal_git_group(group, signum):
        try:
            os.killpg(group, signum)
        except ProcessLookupError:
            return
        except PermissionError:
            # macOS can report EPERM for a group containing only orphan zombies.
            # Confirm there are no running members before accepting that result.
            try:
                result = subprocess.run(
                    ["ps", "-axo", "pgid=,stat="], check=True, capture_output=True,
                    text=True, timeout=5, close_fds=True,
                )
            except (OSError, subprocess.SubprocessError):
                raise PermissionError(f"Unable to stop Git process group {group}") from None
            states = [fields[1] for line in result.stdout.splitlines()
                      if len(fields := line.split()) == 2 and fields[0] == str(group)]
            if any(not state.startswith(("Z", "X")) for state in states):
                raise

    @staticmethod
    def stop_git(process, signum=signal.SIGTERM):
        Updater.signal_git_group(process.pid, signum)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            Updater.signal_git_group(process.pid, signal.SIGKILL)
            process.wait()
        finally:
            # Git may exit before one of its hooks. Stop remaining group members.
            Updater.signal_git_group(process.pid, signal.SIGKILL)

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        command = ["git", *args]
        # Do not pass the lock descriptor to credential helpers or long-lived hooks.
        process = None
        try:
            # Record signals while Popen registers its child instead of blocking
            # them: a blocked signal mask would also be inherited by Git/hooks.
            self.starting_git = True
            try:
                process = subprocess.Popen(command, cwd=self.repo, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, close_fds=True, start_new_session=True)
                self.process = process
            finally:
                self.starting_git = False
                if self.pending_signal is not None:
                    pending, self.pending_signal = self.pending_signal, None
                    self.interrupted(pending, None)
            stdout, stderr = process.communicate()
        finally:
            try:
                # Successful hooks can also leave background writers in this group.
                if process is not None and self.process is process:
                    self.stop_git(process)
            finally:
                self.process = None
                if process is not None:
                    if process.stdout is not None:
                        process.stdout.close()
                    if process.stderr is not None:
                        process.stderr.close()
        result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        if check and result.returncode:
            if stderr:
                print(stderr.decode("utf-8", errors="replace").rstrip(), file=sys.stderr)
            raise UpdateError(f"Git {args[0]} 失败。")
        return result

    def git_text(self, *args: str) -> str:
        return self.git(*args).stdout.decode("utf-8").strip()

    @contextmanager
    def locked(self):
        lock_path = self.repo / ".qx-cache/update.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        inherited = os.environ.get("QX_UPDATE_LOCK_FD")
        descriptor = None
        try:
            if inherited is not None:
                inherited_descriptor = int(inherited)
                actual, expected = os.fstat(inherited_descriptor), lock_path.stat()
                if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                    raise UpdateError("继承的更新锁与当前仓库不匹配。")
                descriptor = inherited_descriptor
            else:
                descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise UpdateError("已有规则更新持有更新锁，本轮停止。") from error
            os.set_inheritable(descriptor, True)
            os.environ["QX_UPDATE_LOCK_FD"] = str(descriptor)
            yield
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if inherited is None:
                os.environ.pop("QX_UPDATE_LOCK_FD", None)

    def upstream(self) -> tuple[str, str, str]:
        branch = self.git_text("symbolic-ref", "--quiet", "--short", "HEAD")
        remote = self.git_text("config", "--get", f"branch.{branch}.remote")
        merge = self.git_text("config", "--get", f"branch.{branch}.merge")
        reference = self.git_text("rev-parse", "--symbolic-full-name", "@{upstream}")
        if remote == "." or not merge.startswith("refs/heads/") or not reference.startswith("refs/remotes/"):
            raise UpdateError("当前分支必须跟踪远端分支。")
        return remote, merge, reference

    def validate_repository(self):
        top = Path(self.git_text("rev-parse", "--show-toplevel")).resolve()
        if top != self.repo.resolve():
            raise UpdateError("更新入口必须位于 Git 仓库根目录，停止处理以保留父仓库。")

    def synchronize(self):
        self.validate_repository()
        remote, merge, reference = self.upstream()
        print("Fetch the latest code and rules from upstream.")
        try:
            self.git("fetch", "--no-tags", remote, f"+{merge}:{reference}")
        except UpdateError as error:
            raise UpdateError("获取远端最新版本失败，未开始规则处理。") from error
        # The remote owns the baseline, including when local commits are ahead.
        self.git("reset", "--hard", reference)
        self.git("clean", "-fdx", "-e", "/.qx-cache/")
        print("Preparation is complete.")

    def convert(self):
        if Path.cwd().resolve() != self.repo.resolve():
            raise UpdateError("转换必须在已同步的仓库目录内运行。")
        converter_class = importlib.import_module("scripts.Convert2QX").Convert2QX
        converter = converter_class(workers=self.workers)
        try:
            converter.init()
            converter.run()
        finally:
            converter.clean()

    def changed_files(self) -> list[str]:
        load_sources = importlib.import_module("scripts.qx_rules").load_sources
        targets = {"QuantumultX/filter_remote.conf", "QuantumultX/ClashRule-lock.json"}
        targets.update(f"QuantumultX/{source.path}" for source in load_sources(self.repo / "QuantumultX/ClashRule.conf"))
        # Older checkouts may not yet have a lock file. Check the tree separately
        # so an actual Git error cannot be mistaken for an absent legacy file.
        previous_path = "QuantumultX/ClashRule-lock.json"
        if self.git("ls-tree", "--name-only", "HEAD", "--", previous_path).stdout:
            previous_text = self.git("show", f"HEAD:{previous_path}").stdout.decode("utf-8")
            previous = json.loads(previous_text) if previous_text.strip() else {}
            if not isinstance(previous, dict):
                raise UpdateError("上轮规则锁文件必须是 JSON 对象。")
            for name in previous:
                path = PurePosixPath(name)
                if path.parts[:1] == ("QuantumultX",) and ".." not in path.parts:
                    targets.add(name)
        changes = self.git("-c", "status.renames=false", "status", "--porcelain=v1", "-z",
                           "--untracked-files=all", "--", "QuantumultX").stdout
        return [os.fsdecode(record[3:]) for record in changes.split(b"\0")
                if record and os.fsdecode(record[3:]) in targets]

    def publish(self, paths: list[str]):
        self.git("add", "-A", "--", *paths)
        self.git("commit", "--only", "-s", "-m", datetime.now().astimezone().strftime("%a, %d %b %Y %H:%M:%S %z"),
                 "--", *paths)
        remote, merge, _reference = self.upstream()
        try:
            # A concurrent machine must win through the next fetch, never force.
            self.git("push", remote, f"HEAD:{merge}")
        except UpdateError as error:
            raise UpdateError("未能推送到远端；若远端已更新，下轮将基于其最新版本重新处理。") from error

    def report_error(self, error):
        message = str(error) or type(error).__name__
        print(message, file=sys.stderr)
        self.notifier.send(f"操作异常，请检查本地仓库； 错误消息：{message}", "#DC143C")

    def run(self, argv: list[str]) -> int:
        self.validate_repository()
        with self.locked():
            try:
                return self.run_locked(argv)
            except (Exception, SystemExit) as error:  # noqa: BLE001
                self.report_error(error)
                return 17

    def run_locked(self, argv: list[str]) -> int:
        synced = os.environ.get("QX_UPDATE_SYNCED_HEAD")
        if synced is None:
            self.synchronize()
            os.environ["QX_UPDATE_SYNCED_HEAD"] = self.git_text("rev-parse", "HEAD")
            # Reload the synchronized Bash entry too; it may contain changes
            # needed by the latest Python implementation. Proxy env is kept.
            os.execvp("bash", ["bash", str(self.repo / "quick-update.sh"), *argv])
        if synced != self.git_text("rev-parse", "HEAD"):
            raise UpdateError("同步后本地版本发生变化，停止本轮处理。")
        os.environ.pop("QX_UPDATE_SYNCED_HEAD", None)
        self.notifier.send("开始执行更新远程规则 ...", "#FF00FF")
        self.convert()
        paths = self.changed_files()
        if not paths:
            print("No changes in QuantumultX")
            self.notifier.send("远端没有更新任何规则文件。", "#FFA500")
            return 0
        self.publish(paths)
        self.notifier.send(f"共有 {len(paths)} 个文件发生变化，修改已提交到 GitHub：", "#228B22", files=paths)
        return 0


def positive_workers(value: str) -> int:
    workers = int(value)
    if workers < 1:
        raise argparse.ArgumentTypeError("workers must be at least 1")
    return workers


def main(argv=None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("webhook_url", nargs="?", default="")
    parser.add_argument("--workers", type=positive_workers, default=4)
    args = parser.parse_args(arguments)
    notifier = Notifier(args.webhook_url)
    updater = Updater(ROOT, notifier, args.workers)
    previous_handlers = {signum: signal.signal(signum, updater.interrupted)
                         for signum in (signal.SIGINT, signal.SIGTERM)}
    try:
        os.chdir(ROOT)
        return updater.run(arguments)
    except (Exception, SystemExit) as error:  # noqa: BLE001
        updater.report_error(error)
        return 17
    finally:
        try:
            notifier.close()
        finally:
            for signum, previous in previous_handlers.items():
                signal.signal(signum, previous)


if __name__ == "__main__":
    sys.exit(main())
