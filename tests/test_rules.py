import tempfile
import unittest
from pathlib import Path

from scripts.qx_rules import RuleSource, load_sources, post_process


class LoadSourcesTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config = self.root / "ClashRule.conf"

    def load(self, content):
        self.config.write_text(content, encoding="utf-8")
        return load_sources(self.config)

    def test_preserves_unicode_tags_filename_case_order_and_percent_in_urls(self):
        sources = self.load(
            "[🆎 AdBlock]\nlevel=100\n"
            "AdBlock/Case.list=https://example.com/a%20b\n"
            "AdBlock/lower.list=https://example.com/lower\n"
            "[第二组]\nLEVEL=60\nTikTok/TikTok=https://example.com/tiktok\n"
        )
        self.assertEqual(
            sources,
            [
                RuleSource("AdBlock/Case.list", "https://example.com/a%20b", "🆎 AdBlock", 100),
                RuleSource("AdBlock/lower.list", "https://example.com/lower", "🆎 AdBlock", 100),
                RuleSource("TikTok/TikTok", "https://example.com/tiktok", "第二组", 60),
            ],
        )

    def test_rejects_invalid_or_ambiguous_levels(self):
        for level in ("", "level=wrong\n", "level=1.5\n", "level=1\nLEVEL=2\n"):
            with self.subTest(level=level), self.assertRaises(ValueError):
                self.load(f"[tag]\n{level}rules.list=https://example.com/rules\n")

    def test_rejects_traversal_reserved_paths_and_duplicate_targets(self):
        for name in ("../outside.list", "/tmp/outside.list", "a/../b.list", "a//b.list",
                     "a\\b.list", "a/./b.list", "C:/outside.list", "ClashRule.conf",
                     "ClashRule-lock.json", "filter_remote.conf", "post_process.sh"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.load(f"[tag]\nlevel=1\n{name}=https://example.com/rules\n")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.load("[one]\nlevel=1\nrules.list=https://example.com/one\n"
                      "[two]\nlevel=2\nrules.list=https://example.com/two\n")

    def test_rejects_symlink_escape_and_aliased_output(self):
        with tempfile.TemporaryDirectory() as outside:
            (self.root / "outside").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "escapes"):
                self.load("[tag]\nlevel=1\noutside/rules.list=https://example.com/rules\n")
        (self.root / "real").mkdir()
        (self.root / "alias").symlink_to(self.root / "real", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.load("[tag]\nlevel=1\nreal/rules.list=https://example.com/one\n"
                      "alias/rules.list=https://example.com/two\n")
        (self.root / "config.list").symlink_to(self.config)
        with self.assertRaisesRegex(ValueError, "reserved"):
            self.load("[tag]\nlevel=1\nconfig.list=https://example.com/rules\n")

    def test_missing_or_empty_configuration_is_an_error(self):
        with self.assertRaises(FileNotFoundError):
            load_sources(self.config)
        with self.assertRaises(ValueError):
            self.load("")
        with self.assertRaises(ValueError):
            self.load("[DEFAULT]\nlevel=10\n[tag]\nrules.list=https://example.com/rules\n")


class PostProcessTests(unittest.TestCase):
    def source(self, path, level, tag="tag"):
        return RuleSource(path, "https://example.com/rules", tag, level)

    def test_keeps_all_highest_level_records_and_uses_source_ownership(self):
        sources = [self.source("low-a.list", 60, "same"),
                   self.source("high-a.list", 100, "same"),
                   self.source("low-b.list", 60, "other"),
                   self.source("high-b.list", 100, "other")]
        rules = {"low-a.list": "HOST,first.example,same\nIP-CIDR,1.2.3.0/24,DIRECT\n",
                 "high-a.list": "IP-CIDR,1.2.3.0/24,REJECT,no-resolve\n",
                 "low-b.list": "IP-CIDR,1.2.3.0/24,other\nHOST,last.example,other\n",
                 "high-b.list": "IP-CIDR,1.2.3.0/24,other\n"}
        original = rules.copy()
        result = post_process(sources, rules)
        self.assertEqual(result["low-a.list"], "HOST,first.example,same\n")
        self.assertEqual(result["low-b.list"], "HOST,last.example,other\n")
        self.assertEqual(result["high-a.list"], rules["high-a.list"])
        self.assertEqual(result["high-b.list"], rules["high-b.list"])
        self.assertEqual(rules, original)

    def test_exact_network_strings_ipv6_and_line_endings_remain_unchanged(self):
        sources = [self.source("one.list", 1), self.source("two.list", 2)]
        original = ("IP-CIDR,1.2.3.0/24,tag\r\n"
                    "IP-CIDR,1.2.3.1/24,tag\r\n"
                    "IP-CIDR,1.2.0.0/16,tag\r\n"
                    "IP6-CIDR,2001:db8::/32,tag\r\n"
                    "IP-CIDR6,2001:db8::/32,tag\r\n"
                    "HOST,tail.example,tag")
        higher = "IP-CIDR,1.2.3.0/24,tag\nIP6-CIDR,2001:db8::/32,tag\n"
        result = post_process(sources, {"one.list": original, "two.list": higher})
        self.assertEqual(result["one.list"], original.split("\r\n", 1)[1])
        self.assertEqual(result["two.list"], higher)

    def test_same_level_duplicates_are_retained(self):
        sources = [self.source("one.list", 60), self.source("two.list", 60)]
        body = "IP-CIDR,1.2.3.0/24,tag\n"
        self.assertEqual(post_process(sources, {source.path: body for source in sources}),
                         {source.path: body for source in sources})

    def test_unchanged_lower_source_is_restored_when_higher_source_removes_cidr(self):
        sources = [self.source("low.list", 1), self.source("high.list", 100)]
        body = "IP-CIDR,1.2.3.0/24,tag\n"
        self.assertEqual(post_process(sources, {"low.list": body, "high.list": body})["low.list"], "")
        self.assertEqual(post_process(sources, {"low.list": body, "high.list": ""})["low.list"], body)

    def test_apple_filter_preserves_case_and_directory_scope(self):
        paths = ["ProxySelect/rules.list", "AdBlock/rules.list", "Other/rules.list"]
        sources = [self.source(path, 1) for path in paths]
        body = ("HOST-SUFFIX,apple.com,tag\nHOST-SUFFIX,ads.apple.com,tag\n"
                "HOST-SUFFIX,Apple.com,tag\nHOST-SUFFIX,pineapple.example,tag\n")
        result = post_process(sources, {path: body for path in paths})
        self.assertEqual(result[paths[0]], "HOST-SUFFIX,Apple.com,tag\n")
        self.assertEqual(result[paths[1]], body.replace("HOST-SUFFIX,ads.apple.com,tag\n", ""))
        self.assertEqual(result[paths[2]], body)

    def test_bilibili_filter_is_per_line_case_insensitive_and_adblock_only(self):
        sources = [self.source("AdBlock/rules.list", 100), self.source("Other/rules.list", 100)]
        removed = ("HOST-SUFFIX,bilivideo.com,REJECT\n"
                   "HOST-SUFFIX,BILIVIDEO.cn,🆎 AdBlock\n")
        retained = ("HOST-SUFFIX,bilivideo.com,DIRECT\n"
                    "HOST-KEYWORD,bilivideo,REJECT\n"
                    "HOST-SUFFIX,other.example,REJECT\n")
        result = post_process(sources, {source.path: removed + retained for source in sources})
        self.assertEqual(result["AdBlock/rules.list"], retained)
        self.assertEqual(result["Other/rules.list"], removed + retained)
        single = [sources[0]]
        self.assertEqual(post_process(single, {single[0].path: retained})[single[0].path], retained)

    def test_requires_complete_unambiguous_source_bodies(self):
        sources = [self.source("one.list", 1)]
        for rules in ({}, {"one.list": "", "extra.list": ""}):
            with self.subTest(rules=rules), self.assertRaises(ValueError):
                post_process(sources, rules)
        with self.assertRaises(ValueError):
            post_process(sources * 2, {"one.list": ""})


if __name__ == "__main__":
    unittest.main()
