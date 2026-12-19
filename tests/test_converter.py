import contextlib
import fcntl
import hashlib
import json
import os
import signal
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from requests import HTTPError

from scripts.Convert2QX import Convert2QX, convert_rule_text


@contextlib.contextmanager
def rule_server():
    """Exercise real requests, validators and workers without external services."""
    replies = {}
    records = []
    guard = threading.Lock()
    concurrency = {"active": 0, "peak": 0}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            with guard:
                reply = dict(replies[self.path])
                statuses = reply.get("statuses")
                if statuses:
                    reply["status"] = statuses.pop(0)
                concurrency["active"] += 1
                concurrency["peak"] = max(concurrency["peak"], concurrency["active"])
            try:
                time.sleep(reply.get("delay", 0))
                status = reply.get("status", 200)
                etag_matches = (
                    self.headers.get("If-None-Match") == reply.get("etag")
                    and reply.get("etag") is not None
                )
                modified_matches = not reply.get("etag") and (
                    self.headers.get("If-Modified-Since") == reply.get("last_modified")
                    and reply.get("last_modified") is not None
                )
                if status == 200 and (etag_matches or modified_matches):
                    status = 304
                with guard:
                    records.append((self.path, dict(self.headers), status))
                body = b"" if status == 304 else reply["text"].encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                if reply.get("etag"):
                    self.send_header("ETag", reply["etag"])
                if reply.get("last_modified"):
                    self.send_header("Last-Modified", reply["last_modified"])
                self.end_headers()
                self.wfile.write(body)
            finally:
                with guard:
                    concurrency["active"] -= 1

        def log_message(self, format: str, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}):
            yield f"http://127.0.0.1:{server.server_port}", replies, records, concurrency
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class ConverterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.qx = self.root / "QuantumultX"
        self.qx.mkdir()
        self.cache = self.root / ".qx-cache"
        self.conf = self.qx / "ClashRule.conf"
        self.lock = self.qx / "ClashRule-lock.json"
        self.manifest = self.qx / "filter_remote.conf"

    def configure(self, base, sections):
        lines = []
        for tag, level, sources in sections:
            lines.extend([f"[{tag}]", f"level = {level}"])
            lines.extend(f"{path} = {base}{remote}" for path, remote in sources)
        self.conf.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_converter(self, workers=4):
        converter = Convert2QX(
            rule_file=self.conf,
            rule_checksum_file=self.lock,
            qx_conf=self.manifest,
            tmp_dir=self.qx / "tmp",
            cache_dir=self.cache,
            workers=workers,
        )
        try:
            converter.init()
            self.assertTrue(converter.check())
            converter.run()
        finally:
            converter.clean()

    def snapshot(self):
        files = [p for p in self.qx.rglob("*") if p.is_file() and p != self.conf]
        index = self.cache / "index.json"
        if index.exists():
            files.append(index)
        return {str(p.relative_to(self.root)): p.read_bytes() for p in files}

    def test_cold_update_keeps_paths_manifest_policies_and_legacy_lock(self):
        with rule_server() as (base, replies, _records, _concurrency):
            text = "DOMAIN-SUFFIX,example.com\nIP-CIDR,10.0.0.0/8,DIRECT,no-resolve\n"
            replies["/disney"] = {"text": text, "etag": '"v1"'}
            replies["/tiktok"] = {"text": "DOMAIN,tiktok.example\n", "etag": '"t1"'}
            self.configure(base, [
                ("🌍 国外媒体", 50, [("ExStreaming/Disney+.list", "/disney")]),
                ("🎹 TikTok", 50, [("TikTok/TikTok", "/tiktok")]),
            ])
            self.run_converter()
            self.assertEqual(
                (self.qx / "ExStreaming/Disney+.list").read_text(),
                "HOST-SUFFIX,example.com,🌍 国外媒体\nIP-CIDR,10.0.0.0/8,DIRECT,no-resolve\n",
            )
            self.assertTrue((self.qx / "TikTok/TikTok").is_file())
            manifest = self.manifest.read_text()
            self.assertFalse(manifest.endswith("\n"))
            self.assertEqual(manifest.splitlines(), [
                (f"{Convert2QX.MY_REPO_PREFIX}/QuantumultX/ExStreaming/Disney+.list, "
                 "tag=🌍 国外媒体, force-policy=🌍 国外媒体, update-interval=86400, opt-parser=true, enabled=true"),
                (f"{Convert2QX.MY_REPO_PREFIX}/QuantumultX/TikTok/TikTok, "
                 "tag=🎹 TikTok, force-policy=🎹 TikTok, update-interval=86400, opt-parser=true, enabled=true"),
            ])
            self.assertEqual(
                json.loads(self.lock.read_text())["QuantumultX/ExStreaming/Disney+.list"],
                hashlib.sha256(text.encode()).hexdigest(),
            )

    def test_warm_update_revalidates_and_preserves_unchanged_files(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a")])])
            self.run_converter()
            output = self.qx / "Group/a.list"
            before = output.stat().st_mtime_ns
            records.clear()
            with mock.patch("scripts.Convert2QX.convert_rule_text", side_effect=AssertionError("warm cache must skip conversion")):
                self.run_converter()
            self.assertEqual(records[0][2], 304)
            self.assertEqual(records[0][1]["If-None-Match"], '"a1"')
            self.assertEqual(before, output.stat().st_mtime_ns)

    def test_last_modified_and_checksum_fallback(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/modified"] = {
                "text": "DOMAIN,modified.example\n",
                "last_modified": "Mon, 14 Dec 2026 00:00:00 GMT",
            }
            replies["/plain"] = {"text": "DOMAIN,plain.example\n"}
            self.configure(base, [("Group", 1, [("Group/a.list", "/modified"), ("Group/b.list", "/plain")])])
            self.run_converter()
            records.clear()
            with mock.patch("scripts.Convert2QX.convert_rule_text", side_effect=AssertionError("unchanged digest must skip conversion")):
                self.run_converter()
            self.assertEqual({p: status for p, _h, status in records}, {"/modified": 304, "/plain": 200})

    def test_missing_output_and_changed_tag_rebuild_from_validated_sources(self):
        with rule_server() as (base, replies, _records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            self.configure(base, [("Old", 1, [("Group/a.list", "/a")])])
            self.run_converter()
            (self.qx / "Group/a.list").unlink()
            self.configure(base, [("New", 1, [("Group/a.list", "/a")])])
            self.run_converter()
            self.assertEqual((self.qx / "Group/a.list").read_text(), "HOST,a.example,New\n")
            self.assertIn("tag=New", self.manifest.read_text())

    def test_missing_output_with_unchanged_source_is_repaired(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a")])])
            self.run_converter()
            (self.qx / "Group/a.list").unlink()
            records.clear()
            self.run_converter()
            self.assertEqual(records[-1][2], 304)
            self.assertEqual((self.qx / "Group/a.list").read_text(), "HOST,a.example,Group\n")

    def test_source_url_change_invalidates_validators_and_collects_old_snapshots(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"same-etag"'}
            replies["/b"] = {"text": "DOMAIN,b.example\n", "etag": '"same-etag"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a")])])
            self.run_converter()
            old_raw = set((self.cache / "raw").glob("*.txt"))
            old_normalized = set((self.cache / "normalized").glob("*.txt"))
            self.configure(base, [("Group", 1, [("Group/a.list", "/b")])])
            records.clear()
            self.run_converter()
            self.assertNotIn("If-None-Match", records[-1][1])
            self.assertEqual((self.qx / "Group/a.list").read_text(), "HOST,b.example,Group\n")
            self.assertTrue(all(not p.exists() for p in old_raw | old_normalized))

    def test_converter_version_and_corrupt_metadata_rebuild_safely(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a")])])
            self.run_converter()
            with mock.patch("scripts.Convert2QX.CONVERTER_VERSION", 999), mock.patch(
                "scripts.Convert2QX.convert_rule_text", wraps=convert_rule_text
            ) as convert:
                self.run_converter()
                convert.assert_called_once()
            index_path = self.cache / "index.json"
            for bad_etag in (["broken header"], "中文"):
                with self.subTest(etag=bad_etag):
                    index = json.loads(index_path.read_text())
                    index["entries"]["Group/a.list"]["etag"] = bad_etag
                    index_path.write_text(json.dumps(index))
                    records.clear()
                    self.run_converter()
                    self.assertNotIn("If-None-Match", records[-1][1])
            index_path.write_text("unfinished JSON {")
            self.run_converter()
            self.assertEqual((self.qx / "Group/a.list").read_text(), "HOST,a.example,Group\n")

    def test_crosslinked_normalized_snapshot_is_rebuilt_from_its_own_source(self):
        with rule_server() as (base, replies, _records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            replies["/b"] = {"text": "DOMAIN,b.example\n", "etag": '"b1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a"), ("Group/b.list", "/b")])])
            self.run_converter()
            index_path = self.cache / "index.json"
            index = json.loads(index_path.read_text())
            index["entries"]["Group/a.list"]["normalized_sha256"] = index["entries"]["Group/b.list"]["normalized_sha256"]
            index_path.write_text(json.dumps(index))
            self.run_converter()
            self.assertEqual((self.qx / "Group/a.list").read_text(), "HOST,a.example,Group\n")
            self.assertEqual((self.qx / "Group/b.list").read_text(), "HOST,b.example,Group\n")

    def test_upstream_and_level_changes_restore_lower_priority_rule(self):
        with rule_server() as (base, replies, _records, _concurrency):
            cidr = "IP-CIDR,10.1.0.0/16,no-resolve\n"
            replies["/low"] = {"text": cidr, "etag": '"l1"'}
            replies["/high"] = {"text": cidr, "etag": '"h1"'}
            sections = [("Low", 1, [("Low/low.list", "/low")]), ("High", 90, [("High/high.list", "/high")])]
            self.configure(base, sections)
            self.run_converter()
            self.assertEqual((self.qx / "Low/low.list").read_text(), "")
            replies["/high"] = {"text": "DOMAIN,high.example\n", "etag": '"h2"'}
            self.run_converter()
            self.assertEqual((self.qx / "Low/low.list").read_text(), "IP-CIDR,10.1.0.0/16,Low,no-resolve\n")
            replies["/high"] = {"text": cidr, "etag": '"h3"'}
            self.configure(base, [("Low", 100, sections[0][2]), sections[1]])
            self.run_converter()
            self.assertEqual((self.qx / "High/high.list").read_text(), "")
            self.assertIn(",Low,no-resolve", (self.qx / "Low/low.list").read_text())

    def test_corrupt_raw_cache_fetches_again_and_corrupt_normalized_cache_rebuilds(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a")])])
            self.run_converter()
            raw_files = list((self.cache / "raw").glob("*.txt"))
            self.assertTrue(raw_files)
            for path in raw_files:
                path.write_text("corrupt")
            records.clear()
            self.run_converter()
            self.assertEqual(records[-1][2], 200)
            for path in (self.cache / "normalized").glob("*.txt"):
                path.write_text("corrupt")
            self.run_converter()
            self.assertEqual((self.qx / "Group/a.list").read_text(), "HOST,a.example,Group\n")

    def test_download_or_parse_failure_preserves_published_files_and_index(self):
        with rule_server() as (base, replies, _records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            replies["/b"] = {"text": "DOMAIN,b.example\n", "etag": '"b1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a"), ("Group/b.list", "/b")])])
            self.run_converter()
            before = self.snapshot()
            replies["/a"] = {"text": "DOMAIN,changed.example\n", "etag": '"a2"'}
            for error, failure in (
                (HTTPError, {"text": "not found", "status": 404}),
                (ValueError, {"text": "<html>broken upstream</html>", "etag": '"invalid"'}),
                (ValueError, {"text": "IP-CIDR,not-a-network\n", "etag": '"bad-cidr"'}),
            ):
                with self.subTest(failure=failure):
                    replies["/b"] = failure
                    with self.assertRaises(error):
                        self.run_converter()
                    self.assertEqual(before, self.snapshot())

    def test_publication_failure_rolls_back_all_files_and_index(self):
        with rule_server() as (base, replies, _records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            replies["/b"] = {"text": "DOMAIN,b.example\n", "etag": '"b1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a"), ("Group/b.list", "/b")])])
            self.run_converter()
            before = self.snapshot()
            replies["/a"] = {"text": "DOMAIN,changed-a.example\n", "etag": '"a2"'}
            replies["/b"] = {"text": "DOMAIN,changed-b.example\n", "etag": '"b2"'}
            real_replace = os.replace
            injected = []

            def replace(src, dst, *args, **kwargs):
                if Path(dst) == self.qx / "Group/b.list" and not injected:
                    injected.append(True)
                    raise OSError("simulated publication failure")
                return real_replace(src, dst, *args, **kwargs)

            with mock.patch("scripts.Convert2QX.os.replace", side_effect=replace), self.assertRaises(OSError):
                self.run_converter()
            self.assertTrue(injected)
            self.assertEqual(before, self.snapshot())

    def test_sigterm_during_publication_rolls_back_before_exit(self):
        with rule_server() as (base, replies, _records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            replies["/b"] = {"text": "DOMAIN,b.example\n", "etag": '"b1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a"), ("Group/b.list", "/b")])])
            self.run_converter()
            before = self.snapshot()
            replies["/a"] = {"text": "DOMAIN,new-a.example\n", "etag": '"a2"'}
            replies["/b"] = {"text": "DOMAIN,new-b.example\n", "etag": '"b2"'}
            real_replace = os.replace
            injected = []

            def replace(src, dst, *args, **kwargs):
                result = real_replace(src, dst, *args, **kwargs)
                if Path(dst) == self.qx / "Group/a.list" and not injected:
                    injected.append(True)
                    os.kill(os.getpid(), signal.SIGTERM)
                return result

            def interrupt(signum, _frame):
                raise InterruptedError(f"signal {signum}")

            old_handler = signal.signal(signal.SIGTERM, interrupt)
            try:
                with mock.patch("scripts.Convert2QX.os.replace", side_effect=replace), self.assertRaises(InterruptedError):
                    self.run_converter()
            finally:
                signal.signal(signal.SIGTERM, old_handler)
            self.assertTrue(injected)
            self.assertEqual(before, self.snapshot())

    def test_transient_http_failure_is_retried_and_persistent_failure_is_not_published(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"', "statuses": [503, 200]}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a")])])
            self.run_converter()
            self.assertEqual([status for _p, _h, status in records], [503, 200])
            before = self.snapshot()
            replies["/a"] = {"text": "unavailable", "status": 503}
            records.clear()
            with self.assertRaises(HTTPError):
                self.run_converter()
            self.assertEqual([status for _p, _h, status in records], [503, 503, 503])
            self.assertEqual(before, self.snapshot())

    def test_unexpected_304_without_raw_cache_retries_unconditionally_and_fails(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/a"] = {"text": "", "status": 304}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a")])])
            with self.assertRaisesRegex(ValueError, "304"):
                self.run_converter()
            self.assertEqual(len(records), 2)
            self.assertFalse(self.manifest.exists())
            self.assertFalse(self.lock.exists())
            self.assertFalse((self.cache / "index.json").exists())

    def test_failed_rollback_with_pending_termination_retains_recovery_backup(self):
        with rule_server() as (base, replies, _records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            replies["/b"] = {"text": "DOMAIN,b.example\n", "etag": '"b1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a"), ("Group/b.list", "/b")])])
            self.run_converter()
            original_a = (self.qx / "Group/a.list").read_bytes()
            replies["/a"] = {"text": "DOMAIN,new-a.example\n", "etag": '"a2"'}
            replies["/b"] = {"text": "DOMAIN,new-b.example\n", "etag": '"b2"'}
            real_replace = os.replace

            def replace(src, dst, *args, **kwargs):
                if Path(dst) == self.qx / "Group/b.list" and ".qx-backup-" not in Path(src).name:
                    raise OSError("publication failed")
                if Path(dst) == self.qx / "Group/a.list" and ".qx-backup-" in Path(src).name:
                    os.kill(os.getpid(), signal.SIGTERM)
                    raise OSError("rollback failed")
                return real_replace(src, dst, *args, **kwargs)

            def interrupt(signum, _frame):
                raise InterruptedError(f"signal {signum}")

            old_handler = signal.signal(signal.SIGTERM, interrupt)
            try:
                with mock.patch("scripts.Convert2QX.os.replace", side_effect=replace), self.assertRaises((InterruptedError, RuntimeError)):
                    self.run_converter()
            finally:
                signal.signal(signal.SIGTERM, old_handler)
            backups = list((self.qx / "Group").glob(".a.list.qx-backup-*"))
            self.assertTrue(backups, "failed rollback must retain its last stable backup")
            self.assertEqual(backups[0].read_bytes(), original_a)

    def test_custom_cache_cannot_bypass_repository_publication_lock(self):
        with rule_server() as (base, replies, records, _concurrency):
            replies["/a"] = {"text": "DOMAIN,a.example\n", "etag": '"a1"'}
            self.configure(base, [("Group", 1, [("Group/a.list", "/a")])])
            self.cache.mkdir()
            with (self.cache / "update.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.cache = self.root / "alternate-cache"
                with self.assertRaises(BlockingIOError):
                    self.run_converter()
            self.assertEqual(records, [])

    def test_refreshed_configuration_cannot_turn_temporary_cleanup_into_output_deletion(self):
        self.configure("https://example.test", [("Group", 1, [("Safe/a.list", "/a")])])
        output = self.qx / "Group/a.list"
        output.parent.mkdir()
        output.write_text("last stable rules\n")
        converter = Convert2QX(rule_file=self.conf, tmp_dir=output.parent)
        converter.init()
        self.configure("https://example.test", [("Group", 1, [("Group/a.list", "/a")])])
        try:
            with self.assertRaisesRegex(ValueError, "Temporary directories"):
                converter.run()
        finally:
            converter.clean()
        self.assertEqual(output.read_text(), "last stable rules\n")

    def test_stale_temporary_state_is_discarded_and_downloads_are_bounded(self):
        with rule_server() as (base, replies, _records, concurrency):
            sources = []
            for i in range(8):
                replies[f"/{i}"] = {"text": f"DOMAIN,{i}.example\n", "etag": f'"{i}"', "delay": 0.04}
                sources.append((f"Group/{i}.list", f"/{i}"))
            self.configure(base, [("Group", 1, sources)])
            stale = self.cache / "tmp" / "abandoned" / "bad.list"
            stale.parent.mkdir(parents=True)
            stale.write_text("must not be published")
            abandoned_index = self.cache / ".index.json.qx-abandoned"
            abandoned_index.write_text("unfinished index")
            self.run_converter(workers=3)
            self.assertFalse(stale.exists())
            self.assertFalse(abandoned_index.exists())
            self.assertGreaterEqual(concurrency["peak"], 2)
            self.assertLessEqual(concurrency["peak"], 3)
            for i in range(8):
                self.assertEqual((self.qx / f"Group/{i}.list").read_text(), f"HOST,{i}.example,Group\n")


class ConversionTests(unittest.TestCase):
    def test_unknown_policy_reporting_preserves_known_policy_names(self):
        unknown = set()
        text = (
            "DOMAIN,a.example,AppleProxy\nDOMAIN,b.example,NETFLIX\n"
            "DOMAIN,c.example,GROUP\nDOMAIN,d.example,DIRECT\n"
            "IP-CIDR,10.0.0.0/8,no-resolve\nDOMAIN,e.example,unlisted\n"
        )
        convert_rule_text(text, "Group", unknown_policies=unknown)
        self.assertEqual(unknown, {"UNLISTED"})

    def test_mapping_forced_policies_no_resolve_and_numeric_order(self):
        text = (
            "# comment\nDOMAIN-SUFFIX,z.example,Advertising\nDOMAIN,a.example,DIRECT\n"
            "DOMAIN-KEYWORD,word,REJECT\nIP-CIDR,10.0.0.0/8,no-resolve\n"
            "IP-CIDR,2.0.0.0/8,REJECT,no-resolve\nDOMAIN,a.example,DIRECT\n"
        )
        self.assertEqual(convert_rule_text(text, "Group"), (
            "HOST,a.example,DIRECT\nHOST-KEYWORD,word,REJECT\nHOST-SUFFIX,z.example,Group\n"
            "IP-CIDR,2.0.0.0/8,REJECT,no-resolve\nIP-CIDR,10.0.0.0/8,Group,no-resolve\n"
        ))

    def test_sort_is_deterministic_for_same_type_and_target(self):
        first = "DOMAIN,a.example,REJECT\nDOMAIN,a.example,DIRECT\n"
        self.assertEqual(convert_rule_text(first, "Group"), convert_rule_text("\n".join(reversed(first.splitlines())), "Group"))


if __name__ == "__main__":
    unittest.main()
