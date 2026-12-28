"""Which on-screen text does a ``click_text`` query mean? Stdlib only.

Ranks, best first: exact label > whole word(s) > prefix > substring > (OCR lines only) the same words in
another order > OCR typo. Callers get every candidate of the best rank and must not guess between them.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import NamedTuple

EXACT, WORD, PREFIX, SUBSTRING, REORDERED, TYPO = range(6)
MIN_PARTIAL_CHARS = 4  # shorter queries ('Ir') only match whole words, never inside one
MIN_TYPO_CHARS = 5
_LOOKALIKES = str.maketrans("oilszb", "011528")  # letters OCR takes for digits, and back


class Hit(NamedTuple):
    rank: int
    line: int
    first: int  # indices of the matched words within that line, inclusive
    last: int
    cost: int = 0  # typo edits; lower is better


def normalize_text(text: str) -> str:
    """Casefold, strip accents and punctuation; a label made only of symbols ('×', '=') is kept."""
    decomposed = unicodedata.normalize("NFKD", (text or "").casefold())
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    words = " ".join(re.sub(r"[^\w]+", " ", stripped).split())
    if words:
        return words
    symbols = unicodedata.normalize("NFC", text or "").replace("\u2212", "-").replace("\u2026", "...")
    return " ".join(symbols.split())


def is_symbolic(normalized: str) -> bool:
    return bool(normalized) and not re.search(r"\w", normalized)


def _tokens(words: list[str], symbolic: bool) -> list[tuple[str, int]]:
    """``(token, word index)``. Symbol-only words are punctuation unless the query is symbols."""
    out = []
    for i, word in enumerate(words):
        norm = normalize_text(word)
        if symbolic or not is_symbolic(norm):
            out += [(token, i) for token in norm.split()]
    return out


def _find(words: list[str], wanted: str) -> list[tuple[int, int, int]]:
    """``(rank, first word, last word)`` of every literal occurrence in one label or line."""
    tokens = _tokens(words, is_symbolic(wanted))
    if not tokens:
        return []
    texts, query = [t for t, _ in tokens], wanted.split()
    k = len(query)
    if texts == query:
        return [(EXACT, tokens[0][1], tokens[-1][1])]
    whole = [(WORD, tokens[i][1], tokens[i + k - 1][1]) for i in range(len(texts) - k + 1) if texts[i:i + k] == query]
    if whole or len(wanted) < MIN_PARTIAL_CHARS:
        return whole
    joined = " ".join(texts)
    owner = [w for t, w in tokens for _ in range(len(t) + 1)]  # character position -> word index
    out, at = [], joined.find(wanted)
    while at >= 0:
        out.append((PREFIX if at == 0 else SUBSTRING, owner[at], owner[at + len(wanted) - 1]))
        at = joined.find(wanted, at + len(wanted))
    return list(dict.fromkeys(out))  # twice inside one word is still one target


def rank_label(label: str, query: str) -> int | None:
    """Rank of one control label (``EXACT``..``SUBSTRING``), or None."""
    wanted = normalize_text(query)
    return min((r for r, _, _ in _find((label or "").split(), wanted)), default=None) if wanted else None


def _reordered(words: list[str], wanted: str) -> list[tuple[int, int, int]]:
    """Every query word present, packed together (at most one extra word): 'usuario nombre'."""
    tokens, query = _tokens(words, False), Counter(wanted.split())  # '0 x 0' needs both zeros
    if len(query) < 2:
        return []
    out, used = [], -1
    for size in (query.total(), query.total() + 1):
        for i in range(len(tokens) - size + 1):
            window = tokens[i:i + size]
            have = Counter(t for t, _ in window)
            if (window[0][1] > used and window[0][0] in query and window[-1][0] in query and query <= have
                    and not any(c.isdigit() for t in have - query for c in t)):  # the extra word: never a number
                out.append((REORDERED, window[0][1], window[-1][1]))
                used = window[-1][1]
        if out:
            break
    return out


def _edits(a: str, b: str) -> int:
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
    return row[-1]


def _same_number(a: str, b: str) -> bool:
    """'foto 18' and 'foto 28' are two files, not one misread; 'l8' or 'O8' for '18' or '08' may be."""
    def digits(text: str) -> str:
        return "".join(c for c in text if c.isdigit())

    return digits(a) == digits(b) or digits(a.translate(_LOOKALIKES)) == digits(b.translate(_LOOKALIKES))


def _typos(words: list[str], wanted: str) -> list[tuple[int, int, int, int]]:
    """``(rank, first, last, edits)``: every word within a character or so of the query's word, or the
    same letters split/merged differently ('Askanything')."""
    tokens, query = _tokens(words, False), wanted.split()
    k, solid, out = len(query), "".join(query), []
    for size in (k, k - 1, k + 1):
        for i in range(len(tokens) - size + 1 if size > 0 else 0):
            window = tokens[i:i + size]
            texts = [t for t, _ in window]
            cost = _edits("".join(texts), solid)
            close = size == k and all(
                t == q or (len(q) >= 3 and _edits(t, q) <= max(1, len(q) // 6)) for t, q in zip(texts, query))
            split = size != k and cost <= (1 if len(solid) >= MIN_TYPO_CHARS else 0)  # '0x0': no letter to spare
            if (close or split) and _same_number("".join(texts), solid):
                out.append((TYPO, window[0][1], window[-1][1], cost))
    kept: list[tuple[int, int, int, int]] = []
    for hit in sorted(out, key=lambda h: h[3]):  # overlapping windows are the same target: keep the closest
        if all(hit[2] < k_[1] or hit[1] > k_[2] for k_ in kept):
            kept.append(hit)
    return sorted(kept, key=lambda h: h[1])


def best_hits(lines: list[list[str]], query: str) -> list[Hit]:
    """All candidates sharing the best rank, over OCR lines given as lists of words (reading order)."""
    wanted = normalize_text(query)
    if not wanted:
        return []
    hits = [Hit(r, n, a, b) for n, words in enumerate(lines) for r, a, b in _find(words, wanted)]
    if not hits:
        hits = [Hit(r, n, a, b) for n, words in enumerate(lines) for r, a, b in _reordered(words, wanted)]
    if not hits and len(wanted) >= MIN_TYPO_CHARS and not is_symbolic(wanted):
        hits = [Hit(r, n, a, b, c) for n, words in enumerate(lines) for r, a, b, c in _typos(words, wanted)]
    if not hits:
        return []
    best = min((h.rank, h.cost) for h in hits)
    return [h for h in hits if (h.rank, h.cost) == best]


def span_box(line_text: str, line_box: tuple[float, float, float, float] | None,
             word_boxes: list[tuple[float, float, float, float]] | None,
             first: int, last: int) -> tuple[float, float, float, float] | None:
    """``x, y, w, h`` of words ``first..last``: from the OCR word boxes, else estimated by character
    position along the line (engines that only report line boxes)."""
    if word_boxes and last < len(word_boxes):
        boxes = word_boxes[first:last + 1]
        x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
        return x0, y0, max(b[0] + b[2] for b in boxes) - x0, max(b[1] + b[3] for b in boxes) - y0
    words = line_text.split()
    if line_box is None or (first == 0 and last == len(words) - 1):
        return line_box
    x, y, w, h = line_box
    total = len(" ".join(words)) or 1
    start = len(" ".join(words[:first])) + (1 if first else 0)
    end = len(" ".join(words[:last + 1]))
    return x + w * start / total, y, w * (end - start) / total, h
