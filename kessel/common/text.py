"""Text read-back helpers shared by every driver (pure stdlib)."""

from __future__ import annotations

INVISIBLE = dict.fromkeys(map(ord, "\u200b\ufeff\ufffc"))  # rich web editors keep these around the text


def norm_text(text: str) -> str:
    return " ".join(str(text).split())


def shows_written(got: str, text: str, before: str) -> bool:
    """Does the field show ``text`` in place of ``before``? A web field may reflow spaces or add to the text, but
    what it held must be gone: lost keys, or a lost clear, leave it there."""
    seen, want, old = (norm_text(str(t).translate(INVISIBLE)) for t in (got, text, before))
    if not want:
        return not seen
    return seen == want or (want in seen and (not old or old not in seen))
