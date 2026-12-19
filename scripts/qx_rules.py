"""Read rule sources and apply the shared Quantumult X output policies."""

from __future__ import annotations

import re
from configparser import ConfigParser
from configparser import Error as ConfigError
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class _CaseSensitiveConfigParser(ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


@dataclass(frozen=True)
class RuleSource:
    path: str
    url: str
    tag: str
    level: int


def load_sources(rule_file: str | Path) -> list[RuleSource]:
    """Keep configured paths and order, rejecting ambiguous or unsafe targets."""
    rule_file = Path(rule_file)
    parser = _CaseSensitiveConfigParser(interpolation=None, delimiters=("=",))
    try:
        with rule_file.open(encoding="utf-8") as stream:
            parser.read_file(stream)
    except ConfigError as error:
        raise ValueError(f"Invalid rule configuration {rule_file}: {error}") from error
    if parser.defaults():
        raise ValueError("Rule configuration must not contain DEFAULT values")

    root = rule_file.parent.resolve()
    reserved = {rule_file.name, "ClashRule-lock.json", "filter_remote.conf", "post_process.sh"}
    reserved_targets = {(root / name).resolve() for name in reserved}
    sources = []
    targets = set()
    for tag in parser.sections():
        entries = parser[tag]
        level_names = [name for name in entries if name.lower() == "level"]
        if len(level_names) != 1:
            raise ValueError(f"Section {tag!r} must contain exactly one level")
        try:
            level = int(entries[level_names[0]])
        except ValueError as error:
            raise ValueError(f"Invalid level in section {tag!r}") from error

        for name, url in entries.items():
            if name == level_names[0]:
                continue
            path = PurePosixPath(name)
            if (
                path.is_absolute()
                or any(part in ("", ".", "..") for part in name.split("/"))
                or "\\" in name
                or ":" in name
                or any(ord(character) < 32 or ord(character) == 127 for character in name)
                or name in reserved
            ):
                raise ValueError(f"Unsafe rule path {name!r} in section {tag!r}")
            target = (root / name).resolve()
            try:
                target.relative_to(root)
            except ValueError as error:
                raise ValueError(f"Rule path escapes output directory: {name!r}") from error
            if target in reserved_targets:
                raise ValueError(f"Rule target aliases a reserved file: {name!r}")
            if target in targets:
                raise ValueError(f"Duplicate rule target: {name!r}")
            if target.is_dir():
                raise ValueError(f"Rule target is a directory: {name!r}")
            if not url:
                raise ValueError(f"Missing source URL for {name!r}")
            targets.add(target)
            sources.append(RuleSource(name, url, tag, level))
    if not sources:
        raise ValueError(f"No rule sources configured in {rule_file}")
    return sources


# Match the former Bilibili selection predicate on each individual line. Previously
# one matching line enabled a broader, case-sensitive deletion pass for its file.
_BILIBILI_REJECT = re.compile(r"bilivide.*\..*,(?:REJECT|.*ADBLOCK)", re.IGNORECASE)


def post_process(sources: list[RuleSource], rules: dict[str, str]) -> dict[str, str]:
    """Remove lower-level exact IPv4 CIDR duplicates, then apply domain filters.

    Ownership comes from the source, including for DIRECT/REJECT rules. All records
    at the highest level survive; IPv6 rules and overlapping networks are unchanged.
    Input text must be the converted output before any previous post-processing, so
    callers can restore lower-level rules when a higher-level source removes them.
    """
    paths = [source.path for source in sources]
    if len(set(paths)) != len(paths) or set(rules) != set(paths):
        raise ValueError("Post-processing requires exactly one rule body per source")

    lines_by_path: dict[str, list[str | None]] = {}
    # CIDR -> (highest level, references to retained lines at that level).
    winners: dict[str, tuple[int, list[tuple[list[str | None], int]]]] = {}
    for source in sources:
        lines: list[str | None] = []
        lines_by_path[source.path] = lines
        for line in rules[source.path].splitlines(keepends=True):
            if line.startswith("IP-CIDR,"):
                parts = line.split(",", 2)
                if len(parts) != 3 or not parts[1]:
                    raise ValueError(f"Malformed IP-CIDR rule in {source.path}: {line!r}")
                cidr = parts[1]
                # Keep accidental IPv6 under IP-CIDR unchanged as well: this pass
                # has always concerned exact IPv4 CIDR strings, not normalization.
                if ":" not in cidr:
                    previous = winners.get(cidr)
                    if previous is not None and previous[0] > source.level:
                        continue
                    reference = (lines, len(lines))
                    if previous is None or previous[0] < source.level:
                        if previous is not None:
                            for old_lines, index in previous[1]:
                                old_lines[index] = None
                        winners[cidr] = (source.level, [reference])
                    else:
                        previous[1].append(reference)
            lines.append(line)

    result = {}
    for source in sources:
        is_proxy = source.path.startswith("ProxySelect/")
        is_adblock = source.path.startswith("AdBlock/")
        kept = []
        for line in lines_by_path[source.path]:
            if line is None:
                continue
            if is_proxy and "apple" in line:
                continue
            if is_adblock and (".apple.com" in line or _BILIBILI_REJECT.search(line)):
                continue
            kept.append(line)
        result[source.path] = "".join(kept)
    return result
