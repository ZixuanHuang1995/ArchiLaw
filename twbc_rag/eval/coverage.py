"""Decide whether a 營建法規 stem names a statute this corpus ingested.

The dataset has no finer category than 營建法規. Titles are derived from the
stem only. Option text is ignored, because distractors name other statutes.
"""

from __future__ import annotations

import re

# Longer suffixes first so 施行細則 is not cut down to 細則 or 法.
_SUFFIXES = (
    "施行細則",
    "施行規則",
    "設置標準",
    "管理辦法",
    "處理辦法",
    "管制規則",
    "獎勵辦法",
    "實施辦法",
    "條例",
    "規則",
    "標準",
    "辦法",
    "準則",
    "細則",
    "法",
)

_PREFIXES = (
    "依據",
    "依照",
    "根據",
    "按照",
    "有關",
    "關於",
    "對於",
    "針對",
    "以及",
    "及其",
    "依",
    "按",
    "及",
)

# Narrative characters that show up in false spans ("…之…", "應由…依法") and
# not in the statute titles this paper cites. 「及」 is allowed: 簽證及申報辦法.
_REJECT = set("應由不為何之得為於在但如若其所後前已未經並而因的謂稱依或")

_BAD_TOKENS = ("授權", "自行", "訂定", "平均", "坡度", "計算", "專用道", "步行", "設計人", "開業")

# Cores that are only a broken fragment, e.g. 「（區域）計畫法」.
_BAD_CORES = {"計畫", "規定", "相關", "部分", "登記", "設計", "施工", "訂定", "使用", "管理"}

_IN_EXACT = {
    "建築法",
    "建築技術規則",
    "建築技術規則總則編",
    "建築技術規則建築設計施工編",
    "建築技術規則建築構造編",
    "建築技術規則建築設備編",
    "建築設計施工編",
    "設計施工編",
    "建築構造編",
    "構造編",
    "建築設備編",
    "設備編",
    "總則編",
    "各類場所消防安全設備設置標準",
    "消防安全設備設置標準",
}

_BOOKS = (
    "建築技術規則建築設計施工編",
    "建築技術規則建築構造編",
    "建築技術規則建築設備編",
    "建築技術規則總則編",
    "建築設計施工編",
    "建築構造編",
    "建築設備編",
    "設計施工編",
    "構造編",
    "設備編",
    "總則編",
)

_SHORT_BOOKS = {"構造編", "設備編", "總則編"}


def is_in_corpus(title: str) -> bool:
    if title in _IN_EXACT:
        return True
    if title.startswith("建築技術規則"):
        rest = title.removeprefix("建築技術規則")
        books = {
            "",
            "總則編",
            "建築設計施工編",
            "建築構造編",
            "建築設備編",
            "設計施工編",
            "構造編",
            "設備編",
        }
        return rest in books
    return False


def canonical_statute(title: str) -> str:
    if title.startswith("建築技術規則") or title in {"設計施工編", "構造編", "設備編", "總則編"}:
        return "建築技術規則"
    if "消防安全設備設置標準" in title:
        return "各類場所消防安全設備設置標準"
    return title


def _strip_prefix(core: str) -> str:
    changed = True
    while changed and core:
        changed = False
        for prefix in _PREFIXES:
            if core.startswith(prefix) and len(core) > len(prefix):
                core = core[len(prefix) :]
                changed = True
                break
    return core


def _valid_core(core: str, suffix: str = "") -> bool:
    if not (2 <= len(core) <= 18):
        return False
    if core in _BAD_CORES:
        return False
    if any(char in _REJECT for char in core):
        return False
    if any(token in core for token in ("下列", "規定", "相關", "部分", *_BAD_TOKENS)):
        return False
    if suffix == "法" and core.endswith(("合", "無", "違", "依", "本")):
        return False
    return True


def _shrink(core: str, suffix: str) -> str | None:
    stripped = _strip_prefix(core)
    if _valid_core(stripped, suffix):
        return stripped
    for cut in range(1, len(core)):
        piece = _strip_prefix(core[cut:])
        crossed = core[:cut]
        crossed_reject = any(char in _REJECT for char in crossed)
        long_enough = len(piece) >= 4 or not crossed_reject
        if _valid_core(piece, suffix) and long_enough:
            return piece
    return None


def _split_conjunction(core: str, suffix: str) -> list[str] | None:
    """Split 「建築法及都市計畫」+法 into two titles. Leave 「危險及老舊…條例」 whole."""
    for sep in ("及", "與", "或"):
        if sep not in core:
            continue
        left, right = core.split(sep, 1)
        left = _strip_prefix(left)
        right = _strip_prefix(right)
        if any(left.endswith(item) for item in _SUFFIXES) and _valid_core(right, suffix):
            return [left, right + suffix]
    return None


def extract_statutes(text: str) -> list[str]:
    """Statute titles named in a stem. A longer overlapping span wins."""
    spans: list[tuple[int, int, str]] = []
    for suffix in _SUFFIXES:
        start = 0
        while True:
            index = text.find(suffix, start)
            if index < 0:
                break
            start = index + len(suffix)
            window_start = max(0, index - 24)
            window = text[window_start:index]
            matched = re.search(r"[一-龥]{2,24}$", window)
            if not matched:
                continue
            core = matched.group()
            title_end = index + len(suffix)
            split_core = _strip_prefix(core)
            parts = _split_conjunction(split_core, suffix)
            if parts:
                title_start = window_start + matched.start()
                spans.extend((title_start, title_end, part) for part in parts)
                continue
            shrunk = _shrink(core, suffix)
            if shrunk is None or not core.endswith(shrunk):
                continue
            title_start = window_start + matched.start() + (len(core) - len(shrunk))
            spans.append((title_start, title_end, shrunk + suffix))

    for book in _BOOKS:
        if book in _SHORT_BOOKS and "建築" not in text:
            continue
        start = 0
        while True:
            index = text.find(book, start)
            if index < 0:
                break
            start = index + len(book)
            spans.append((index, index + len(book), book))

    if not spans:
        return []
    spans.sort(key=lambda item: (item[1] - item[0]), reverse=True)
    kept: list[tuple[int, int, str]] = []
    for start, end, title in spans:
        dominated = False
        for other_start, other_end, other_title in kept:
            if start == other_start and end == other_end:
                if title == other_title:
                    dominated = True
                continue
            if end <= other_start or start >= other_end:
                continue
            if (other_end - other_start) >= (end - start):
                dominated = True
                break
        if not dominated:
            kept.append((start, end, title))
    kept.sort(key=lambda item: item[0])
    titles: list[str] = []
    for _start, _end, title in kept:
        if title not in titles:
            titles.append(title)
    return titles


def classify_stem(text: str) -> dict:
    titles = extract_statutes(text)
    flags = [is_in_corpus(title) for title in titles]
    outside = [title for title, flag in zip(titles, flags, strict=True) if not flag]
    inside = [canonical_statute(title) for title, flag in zip(titles, flags, strict=True) if flag]
    if not titles:
        coverage = "unspecified"
        subtopic = "未指名法規"
    elif all(flags):
        coverage = "in_corpus"
        subtopic = "＋".join(dict.fromkeys(inside))
    elif not any(flags):
        coverage = "outside"
        subtopic = canonical_statute(titles[0])
    else:
        coverage = "mixed"
        subtopic = "跨收錄與未收錄"
    return {
        "statutes": titles,
        "coverage": coverage,
        "subtopic": subtopic,
        "in_statutes": list(dict.fromkeys(inside)),
        "outside_statutes": outside,
    }
