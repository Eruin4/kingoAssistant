"""Offline, stdlib reply detector; no sampling or model dependencies."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import re


DATA_DIR = Path(__file__).with_name("antislop_data")


@dataclass(frozen=True)
class Pattern:
    pattern: str
    kind: str
    weight: float


@dataclass(frozen=True)
class Hit:
    pattern: str
    kind: str
    start: int
    end: int
    text: str
    weight: float


@dataclass(frozen=True)
class Detection:
    matches: tuple[Hit, ...]
    word_count: int
    slop_index: float

    def annotation(self) -> dict:
        return asdict(self)


def _word(char: str) -> bool:
    return char.isalnum() or char == "_"


def _weight(value) -> float:
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Antislop weights must be finite and positive")
    return value


class Detector:
    """Aho-Corasick literal scan with regex dispatch at literal prefixes.

    Load once at startup. Every */patterns.json pack is discovered, so another
    language needs only a data directory, manifest and attribution. Regexes must
    have a nonempty literal prefix and should use bounded expressions. Trusted
    local packs only: stdlib re cannot time-limit an arbitrary regex.
    """

    def __init__(self, data_dir: Path = DATA_DIR):
        self._next: list[dict[str, int]] = [{}]
        self._fail = [0]
        self._out: list[list[Pattern]] = [[]]
        self._regex: dict[str, list[tuple[Pattern, re.Pattern]]] = {}
        seen = set()
        manifests = sorted(data_dir.glob("*/patterns.json"))
        if not manifests:
            raise ValueError("No Antislop data packs found")
        for manifest in manifests:
            pack = json.loads(manifest.read_text(encoding="utf-8"))
            for source in pack.get("sources", []):
                kind, weight = source["kind"], _weight(source["weight"])
                if kind not in {"word", "phrase"}:
                    raise ValueError("Invalid Antislop pattern kind")
                for item in json.loads((manifest.parent / source["file"]).read_text(encoding="utf-8")):
                    literal = item if isinstance(item, str) else item[0]
                    folded = literal.casefold()
                    if not folded or folded in seen:
                        continue
                    seen.add(folded)
                    state = 0
                    for char in folded:
                        if char not in self._next[state]:
                            self._next[state][char] = len(self._next)
                            self._next.append({})
                            self._fail.append(0)
                            self._out.append([])
                        state = self._next[state][char]
                    self._out[state].append(Pattern(literal, kind, weight))
            for entry in pack.get("regexes", []):
                prefix = entry["prefix"].casefold()
                if not prefix:
                    raise ValueError("Antislop regex requires a literal prefix")
                pattern = Pattern(entry["pattern"], "regex", _weight(entry["weight"]))
                compiled = re.compile(r"(?:" + pattern.pattern + r")(?!\w)", re.IGNORECASE)
                # The prefix is itself scanned by the automaton: no regex pass
                # over the reply, and no per-pattern searches at every word.
                self._regex.setdefault(prefix, []).append((pattern, compiled))
                state = 0
                for char in prefix:
                    if char not in self._next[state]:
                        self._next[state][char] = len(self._next)
                        self._next.append({})
                        self._fail.append(0)
                        self._out.append([])
                    state = self._next[state][char]
                trigger = Pattern(prefix, "trigger", 0)
                if trigger not in self._out[state]:
                    self._out[state].append(trigger)
        queue = deque(self._next[0].values())
        while queue:
            state = queue.popleft()
            for char, child in self._next[state].items():
                queue.append(child)
                failure = self._fail[state]
                while failure and char not in self._next[failure]:
                    failure = self._fail[failure]
                self._fail[child] = self._next[failure].get(char, 0)
                self._out[child].extend(self._out[self._fail[child]])

    def detect(self, text: str) -> Detection:
        folded = text.casefold()
        # Case folding can expand characters (e.g. ß). Keep original Python
        # character offsets, even when a prefix elsewhere in the reply expands.
        offsets = None
        if len(folded) != len(text):
            offsets = [i for i, char in enumerate(text) for _ in char.casefold()]
        state = words = 0
        in_word = False
        hits = []
        for index, char in enumerate(folded):
            if char.isspace():
                in_word = False
            elif not in_word:
                words += 1
                in_word = True
            while state and char not in self._next[state]:
                state = self._fail[state]
            state = self._next[state].get(char, 0)
            for pattern in self._out[state]:
                begin = index + 1 - len(pattern.pattern.casefold())
                if offsets is not None and (
                    (begin > 0 and offsets[begin] == offsets[begin - 1])
                    or (index + 1 < len(offsets) and offsets[index] == offsets[index + 1])
                ):
                    continue  # Never match half of an expanded Unicode character.
                start = offsets[begin] if offsets is not None else begin
                end = offsets[index] + 1 if offsets is not None else index + 1
                if start and _word(text[start - 1]):
                    continue
                if pattern.kind == "trigger":
                    for regex_pattern, compiled in self._regex[pattern.pattern]:
                        match = compiled.match(text, start)
                        if match:
                            hits.append(Hit(regex_pattern.pattern, "regex", start, match.end(),
                                            match.group(), regex_pattern.weight))
                elif end == len(text) or not _word(text[end]):
                    hits.append(Hit(pattern.pattern, pattern.kind, start, end,
                                    text[start:end], pattern.weight))
        weighted_hits = sum(hit.weight for hit in hits)
        return Detection(tuple(hits), words, weighted_hits * 1000 / words if words else 0.0)
