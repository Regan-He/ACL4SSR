#!/usr/bin/python3
# ruff: noqa: N999
# The legacy filename is retained because existing invocations depend on it.
"""Fetch, normalize and publish Quantumult X rules without partial updates."""

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from scripts.qx_rules import load_sources, post_process

CONVERTER_VERSION = 2
RULE_MAPPING = {"DOMAIN": "HOST", "DOMAIN-SUFFIX": "HOST-SUFFIX", "DOMAIN-KEYWORD": "HOST-KEYWORD"}
FORCE_POLICIES = frozenset({"DIRECT", "REJECT"})
THIRD_PARTY_POLICIES = frozenset({
    "TIKTOK", "YOUTUBE", "APPLEPROXY", "OPENAI", "TEAMS", "CHROMECAST",
    "GOOGLEDRIVE", "GOOGLESEARCH", "GOOGLEVOICE", "DISNEY", "INSTAGRAM",
    "NETFLIX", "TWITCH", "ADVERTISING", "ADVERTISINGLITE", "ADVERTISINGMITV",
    "HIJACKING", "PRIVATETRACKER",
})
RULE_TYPES = frozenset({
    "HOST", "HOST-SUFFIX", "HOST-KEYWORD", "HOST-WILDCARD", "IP-CIDR",
    "IP-CIDR6", "IP6-CIDR", "IP-ASN", "GEOIP", "USER-AGENT", "PROCESS-NAME",
})


def _sort_key(rule):
    rule_type, value, *_ = rule.split(",")
    if rule_type == "IP-CIDR":
        network = ipaddress.ip_network(value, strict=False)
        return rule_type, int(network.network_address), network.prefixlen, rule
    return rule_type, value, rule


def convert_rule_text(text, tag, unknown_policies=None):
    """Normalize one complete source, preserving forced policies and DNS flags."""
    rules = set()
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2 or len(parts) > 4 or not parts[1]:
            raise ValueError(f"Invalid rule on line {number}: {line!r}")
        rule_type = RULE_MAPPING.get(parts[0].upper(), parts[0].upper())
        if rule_type not in RULE_TYPES:
            raise ValueError(f"Unsupported rule type on line {number}: {parts[0]!r}")
        value = parts[1]
        if rule_type in {"IP-CIDR", "IP-CIDR6", "IP6-CIDR"}:
            network = ipaddress.ip_network(value, strict=False)
            expected_version = 4 if rule_type == "IP-CIDR" else 6
            if network.version != expected_version:
                raise ValueError(f"Wrong IP version on line {number}: {line!r}")
        policy = parts[2].upper() if len(parts) > 2 else tag
        if not policy:
            raise ValueError(f"Empty policy on line {number}: {line!r}")
        no_resolve = policy == "NO-RESOLVE"
        if len(parts) == 4:
            if parts[3].upper() != "NO-RESOLVE":
                raise ValueError(f"Unknown rule flag on line {number}: {parts[3]!r}")
            no_resolve = True
        if (unknown_policies is not None and policy.upper() != tag.upper()
                and policy not in FORCE_POLICIES and policy not in THIRD_PARTY_POLICIES
                and policy != "NO-RESOLVE"):
            unknown_policies.add(policy)
        # Third-party policy names are mapped to the configured section tag.
        policy = policy if policy in FORCE_POLICIES else tag
        suffix = ",no-resolve" if no_resolve else ""
        rules.add(f"{rule_type},{value},{policy}{suffix}")
    return "\n".join(sorted(rules, key=_sort_key) + [""])


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, indent=4, sort_keys=True).encode("utf-8")


def _normalization_digest(entry):
    association = {field: entry.get(field) for field in (
        "raw_sha256", "tag", "converter_version", "normalized_sha256",
    )}
    canonical = json.dumps(association, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _digest(canonical.encode("utf-8"))


@dataclass
class FetchResult:
    text: str
    entry: dict
    not_modified: bool
    reused: bool
    download_seconds: float
    convert_seconds: float


@contextmanager
def _block_update_signals():
    """Rollback must finish even when another termination signal arrives."""
    if threading.current_thread() is threading.main_thread():
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    else:
        yield


class Convert2QX:
    MY_REPO_PREFIX = "https://ghfast.top/https://raw.githubusercontent.com/Regan-He/ACL4SSR/main"
    QX_DIR_PREFIX = "QuantumultX"
    NO_RESOLVE = "NO-RESOLVE"
    RULE_MAPPING = RULE_MAPPING
    KNOWN_FORCE_POLICY = FORCE_POLICIES
    KNOWN_THIRD_PARTY_POLICY_NAME = THIRD_PARTY_POLICIES

    def __init__(self, rule_file=None, rule_checksum_file=None, qx_conf=None,
                 tmp_dir=None, cache_dir=None, workers=4, session_factory=None):
        self._rule_file = Path(rule_file or ROOT / "QuantumultX/ClashRule.conf")
        self._rule_root = self._rule_file.parent
        self._rule_checksum_file = Path(rule_checksum_file or self._rule_root / "ClashRule-lock.json")
        self._qx_conf = Path(qx_conf or self._rule_root / "filter_remote.conf")
        self._cache_dir = Path(cache_dir or self._rule_root.parent / ".qx-cache")
        self._lock_path = self._rule_root.parent / ".qx-cache" / "update.lock"
        self._cache_tmp_dir = self._cache_dir / "tmp"
        self._qx_tmp_dir = Path(tmp_dir or self._cache_tmp_dir)
        temporary_root = self._qx_tmp_dir.resolve()
        for protected in (self._rule_root.resolve(), self._cache_dir.resolve(), self._lock_path.parent.resolve()):
            if temporary_root == protected or temporary_root in protected.parents:
                raise ValueError("tmp_dir must not contain the rules or cache directory")
        if workers < 1:
            raise ValueError("workers must be positive")
        self._workers = workers
        self._session_factory = session_factory or requests.Session
        self._thread_local = threading.local()
        self._sessions = []
        self._sessions_lock = threading.Lock()
        self._sources = None
        self._checksum_dict = None
        self._changed_count = 0
        self._active = False

    def init(self):
        self._sources = load_sources(self._rule_file)
        protected = [self._rule_file, self._rule_checksum_file, self._qx_conf, self._lock_path]
        protected.extend(self._rule_root / source.path for source in self._sources)
        for directory in {self._qx_tmp_dir.resolve(), self._cache_tmp_dir.resolve()}:
            if any(directory == target.resolve() or directory in target.resolve().parents for target in protected):
                raise ValueError("Temporary directories must not contain published files")
        try:
            with self._rule_checksum_file.open(encoding="utf-8") as file:
                self._checksum_dict = json.load(file)
        except FileNotFoundError:
            self._checksum_dict = {}
        if not isinstance(self._checksum_dict, dict):
            # The file can be valid JSON while still having the wrong data shape.
            raise ValueError(f"Invalid checksum file: {self._rule_checksum_file}")  # noqa: TRY004

    def check(self):
        return self._sources is not None and self._checksum_dict is not None

    def _get_increase(self):
        return self._changed_count

    def _session(self):
        if not hasattr(self._thread_local, "session"):
            session = self._session_factory()
            retry = Retry(total=2, connect=2, read=2, status=2, backoff_factor=0.5,
                          status_forcelist=(429, 500, 502, 503, 504),
                          allowed_methods=frozenset({"GET"}), respect_retry_after_header=False,
                          raise_on_status=False)
            adapter = HTTPAdapter(max_retries=retry, pool_connections=1, pool_maxsize=1)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            self._thread_local.session = session
            with self._sessions_lock:
                self._sessions.append(session)
        return self._thread_local.session

    @contextmanager
    def _locked(self):
        # Publication belongs to the output repository, independent of cache placement.
        lock_path = self._lock_path
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        inherited = os.environ.get("QX_UPDATE_LOCK_FD")
        owned_lock = None
        if inherited is not None:
            try:
                descriptor = int(inherited)
                inherited_stat = os.fstat(descriptor)
                lock_stat = lock_path.stat()
            except (ValueError, OSError) as error:
                raise ValueError("Invalid inherited QX_UPDATE_LOCK_FD") from error
            if (inherited_stat.st_dev, inherited_stat.st_ino) != (lock_stat.st_dev, lock_stat.st_ino):
                raise ValueError("QX_UPDATE_LOCK_FD does not refer to this repository's update.lock")
        else:
            owned_lock = lock_path.open("a")
            descriptor = owned_lock.fileno()
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise BlockingIOError("Another rule update already holds update.lock") from error
            # Re-read the synchronized configuration and validate paths before cleanup.
            self.init()
            self._active = True
            try:
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                # Staging from an interrupted run is never a cache hit.
                if self._cache_tmp_dir.exists():
                    shutil.rmtree(self._cache_tmp_dir)
                for abandoned in self._cache_dir.glob(".index.json.qx-*"):
                    abandoned.unlink()
                self._cache_tmp_dir.mkdir(parents=True)
                self._qx_tmp_dir.mkdir(parents=True, exist_ok=True)
                yield
            finally:
                try:
                    self.clean()
                finally:
                    self._active = False
        finally:
            if owned_lock is not None:
                # A borrowed descriptor belongs to the shell for its entire pipeline.
                owned_lock.close()

    def _load_index(self):
        try:
            with (self._cache_dir / "index.json").open(encoding="utf-8") as file:
                index = json.load(file)
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        if not isinstance(index, dict) or index.get("version") != 1:
            return {}
        entries = index.get("entries", {})
        return entries if isinstance(entries, dict) else {}

    def _snapshot(self, kind, digest):
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        try:
            data = (self._cache_dir / kind / f"{digest}.txt").read_bytes()
        except FileNotFoundError:
            return None
        if _digest(data) != digest:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def _store_snapshot(self, kind, text):
        data = text.encode("utf-8")
        digest = _digest(data)
        target = self._cache_dir / kind / f"{digest}.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and _digest(target.read_bytes()) == digest:
            return digest
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self._cache_tmp_dir, delete=False) as file:
                temporary = Path(file.name)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return digest

    def _fetch_source(self, source, previous):
        previous = previous if isinstance(previous, dict) and previous.get("url") == source.url else {}
        for field in ("etag", "last_modified"):
            value = previous.get(field)
            if value is not None and (
                not isinstance(value, str)
                or value != value.strip()
                or any(ord(character) < 32 or ord(character) == 127 or ord(character) > 255
                       for character in value)
            ):
                previous = {}
                break
        raw = self._snapshot("raw", previous.get("raw_sha256"))
        verified_raw_digest = previous.get("raw_sha256") if raw is not None else None
        headers = {}
        if raw is not None:
            if previous.get("etag"):
                headers["If-None-Match"] = previous["etag"]
            if previous.get("last_modified"):
                headers["If-Modified-Since"] = previous["last_modified"]
        started = time.perf_counter()
        session = self._session()
        not_modified = False
        for attempt in range(2):
            response = session.get(source.url, headers=headers, timeout=(10, 60))
            try:
                if response.status_code == 304:
                    if raw is None:
                        if attempt == 0:
                            headers = {}
                            continue
                        raise ValueError(f"304 without valid raw cache: {source.path}")
                    not_modified = True
                    etag = response.headers.get("ETag", previous.get("etag"))
                    modified = response.headers.get("Last-Modified", previous.get("last_modified"))
                else:
                    response.raise_for_status()
                    if response.status_code != 200:
                        raise ValueError(f"Unexpected HTTP {response.status_code}: {source.path}")
                    # Match the old response.text -> UTF-8 file digest, with no shared disk round-trip.
                    raw = response.text
                    etag = response.headers.get("ETag")
                    modified = response.headers.get("Last-Modified")
                break
            finally:
                response.close()
        download_seconds = time.perf_counter() - started
        raw_digest = _digest(raw.encode("utf-8"))
        can_reuse = (previous.get("raw_sha256") == raw_digest
                     and previous.get("tag") == source.tag
                     and previous.get("converter_version") == CONVERTER_VERSION
                     and previous.get("normalization_sha256") == _normalization_digest(previous)
                     and (self._rule_root / source.path).is_file())
        normalized = self._snapshot("normalized", previous.get("normalized_sha256")) if can_reuse else None
        reused = normalized is not None
        started = time.perf_counter()
        if not reused:
            unknown_policies = set()
            try:
                normalized = convert_rule_text(raw, source.tag, unknown_policies)
            except ValueError as error:
                raise ValueError(f"{source.path}: {error}") from error
            if unknown_policies:
                print(f"Found unknown policy names {sorted(unknown_policies)} "
                      f"from {source.tag}: {source.url}")
        convert_seconds = time.perf_counter() - started
        entry = {
            "url": source.url, "tag": source.tag, "converter_version": CONVERTER_VERSION,
            "raw_sha256": raw_digest if verified_raw_digest == raw_digest else self._store_snapshot("raw", raw),
            "normalized_sha256": previous["normalized_sha256"] if reused else self._store_snapshot("normalized", normalized),
            "etag": etag, "last_modified": modified,
        }
        entry["normalization_sha256"] = _normalization_digest(entry)
        return FetchResult(normalized, entry, not_modified, reused, download_seconds, convert_seconds)

    def _manifest(self, sources):
        return "\n".join(
            f"{self.MY_REPO_PREFIX}/{self.QX_DIR_PREFIX}/{source.path}, "
            f"tag={source.tag}, force-policy={source.tag}, update-interval=86400, opt-parser=true, enabled=true"
            for source in sources
        )

    def _publish(self, updates):
        """Prepare every file before replacing any, then roll back ordinary failures."""
        prepared = []
        applied = []
        rollback_failed = False
        try:
            for target, data in updates:
                target = Path(target)
                previous = target.read_bytes() if target.exists() else None
                if previous == data:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                # Sibling staging also supports callers placing tmp_dir on another filesystem.
                with tempfile.NamedTemporaryFile(prefix=f".{target.name}.qx-", dir=target.parent, delete=False) as file:
                    staged = Path(file.name)
                    prepared.append((target, staged, None))
                    file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
                staged.chmod((target.stat().st_mode & 0o777) if previous is not None else 0o644)
                if previous is not None:
                    with tempfile.NamedTemporaryFile(prefix=f".{target.name}.qx-backup-", dir=target.parent, delete=False) as file:
                        backup = Path(file.name)
                        prepared[-1] = (target, staged, backup)
                        file.write(previous)
                    backup.chmod(target.stat().st_mode & 0o777)
            try:
                for target, staged, backup in prepared:
                    applied.append((target, backup))
                    os.replace(staged, target)
            except BaseException as error:
                failures = []
                # Unmasking can deliver a pending signal and interrupt this handler.
                # Retain rescue backups until rollback is known to be complete.
                rollback_failed = True
                with _block_update_signals():
                    for target, backup in reversed(applied):
                        try:
                            if backup is None:
                                target.unlink(missing_ok=True)
                            else:
                                os.replace(backup, target)
                        except OSError as rollback_error:
                            failures.append(f"{target}: {rollback_error}")
                    rollback_failed = bool(failures)
                if failures:
                    raise RuntimeError("Update rollback failed; backups retained: " + "; ".join(failures)) from error
                raise
            return [target for target, _, _ in prepared]
        finally:
            for _, staged, backup in prepared:
                staged.unlink(missing_ok=True)
                if backup is not None and not rollback_failed:
                    backup.unlink(missing_ok=True)

    def _prune_snapshots(self, entries):
        for kind, field in (("raw", "raw_sha256"), ("normalized", "normalized_sha256")):
            retained = {f"{entry[field]}.txt" for entry in entries.values()}
            for path in (self._cache_dir / kind).glob("*.txt"):
                if path.name not in retained and re.fullmatch(r"[0-9a-f]{64}\.txt", path.name):
                    try:
                        path.unlink()
                    except OSError as error:
                        # Cache maintenance is optional after a completed publication.
                        print(f"Cache cleanup deferred for {path}: {error}", file=sys.stderr)

    def run(self):
        if not self.check():
            raise RuntimeError("Call init() before run()")
        with self._locked():
            sources = self._sources
            checksum_dict = self._checksum_dict
            if sources is None or checksum_dict is None:
                raise RuntimeError("Call init() before run()")
            started = time.perf_counter()
            entries = self._load_index()
            with ThreadPoolExecutor(max_workers=self._workers) as executor:
                futures = {executor.submit(self._fetch_source, source, entries.get(source.path)): index
                           for index, source in enumerate(sources)}
                results: list[FetchResult | None] = [None] * len(sources)
                try:
                    for future in as_completed(futures):
                        results[futures[future]] = future.result()
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise
            if any(result is None for result in results):
                raise RuntimeError("A rule fetch worker did not produce a result")
            fetched = [result for result in results if result is not None]
            fetch_wall = time.perf_counter() - started
            rules = {source.path: result.text for source, result in zip(sources, fetched)}
            started = time.perf_counter()
            processed = post_process(sources, rules)
            post_seconds = time.perf_counter() - started
            checksums = {f"{self.QX_DIR_PREFIX}/{source.path}": result.entry["raw_sha256"]
                         for source, result in zip(sources, fetched)}
            new_entries = {source.path: result.entry for source, result in zip(sources, fetched)}
            self._changed_count = sum(checksum_dict.get(key) != value for key, value in checksums.items())
            updates = [(self._rule_root / source.path, processed[source.path].encode("utf-8"))
                       for source in sources]
            updates.extend([
                (self._qx_conf, self._manifest(sources).encode("utf-8")),
                (self._cache_dir / "index.json", _json_bytes({"version": 1, "entries": new_entries})),
                (self._rule_checksum_file, _json_bytes(checksums)),
            ])
            started = time.perf_counter()
            changed = self._publish(updates)
            publish_seconds = time.perf_counter() - started
            self._checksum_dict = checksums
            self._prune_snapshots(new_entries)
            print(f"Fetch/convert wall={fetch_wall:.3f}s, download worker total="
                  f"{sum(r.download_seconds for r in fetched):.3f}s, convert worker total="
                  f"{sum(r.convert_seconds for r in fetched):.3f}s, post-process={post_seconds:.3f}s, "
                  f"publish={publish_seconds:.3f}s; HTTP 304={sum(r.not_modified for r in fetched)}/"
                  f"{len(fetched)}, normalized cache={sum(r.reused for r in fetched)}/{len(fetched)}, "
                  f"changed files={len(changed)}")

    def post_process_existing(self):
        if not self.check():
            raise RuntimeError("Call init() before post_process_existing()")
        with self._locked():
            sources = self._sources
            if sources is None:
                raise RuntimeError("Call init() before post_process_existing()")
            rules = {source.path: (self._rule_root / source.path).read_text(encoding="utf-8")
                     for source in sources}
            processed = post_process(sources, rules)
            changed = self._publish([(self._rule_root / source.path, processed[source.path].encode("utf-8"))
                                     for source in sources])
            print(f"Post-process complete: {len(changed)} changed files")

    def clean(self):
        # Only the lock owner may remove shared staging. Repeated clean() is harmless.
        if self._active:
            for directory in {self._qx_tmp_dir, self._cache_tmp_dir}:
                if directory.exists():
                    shutil.rmtree(directory)
        with self._sessions_lock:
            for session in self._sessions:
                session.close()
            self._sessions.clear()

    def exit_clean(self, signum, frame):
        raise InterruptedError(f"Update interrupted by signal {signum}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post-process", action="store_true", help="Process existing rule files without downloading")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--cache-dir", type=Path)
    args = parser.parse_args(argv)
    converter = Convert2QX(workers=args.workers, cache_dir=args.cache_dir)
    signal.signal(signal.SIGINT, converter.exit_clean)
    signal.signal(signal.SIGTERM, converter.exit_clean)
    try:
        converter.init()
        if args.post_process:
            converter.post_process_existing()
        else:
            converter.run()
    except (OSError, ValueError, requests.RequestException) as error:
        print(f"Rule update failed: {error}", file=sys.stderr)
        return 1
    finally:
        converter.clean()
    return 0


if __name__ == "__main__":
    sys.exit(main())
