"""Cut a reply into pieces that can be spoken one after another.

The first piece is short so speech starts quickly. Later pieces grow, which
keeps the number of requests down. The growth rate depends on the model: a
piece must be ready before the previous ones finish playing, and Chatterbox
generates speech only a little faster than it plays.
"""

from __future__ import annotations

import re

FIRST_SEGMENT_CHARS = 40
SEGMENT_GROWTH = {"kokoro": 3.0, "chatterbox": 1.4}

# The end of a sentence: closing punctuation before a space, CJK full stops,
# or a line break. A few titles are not sentence ends.
_SENTENCE_END = re.compile(
    r"(?<!\bDr)(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bSt)"
    r"[.!?…]+[\"'”’)\]]*(?=\s)|[。！？]+[”」』）]*|\n+"
)


def _speakable(text: str) -> bool:
    return any(char.isalnum() for char in text)


class SpeechSegmenter:
    """Collect text as it arrives and release whole sentences to speak."""

    def __init__(self, model: str) -> None:
        self._growth = SEGMENT_GROWTH[model]
        self._target = float(FIRST_SEGMENT_CHARS)
        self._text = ""
        self._released = False

    def feed(self, text: str) -> list[str]:
        """Add text; return the pieces that are ready, in order."""
        self._text += text
        # SSML is one document, so it is only released whole by flush().
        if self._text.lstrip().startswith("<"):
            return []
        ready = []
        while end := self._next_end():
            piece, self._text = self._text[:end].strip(), self._text[end:]
            if piece:
                ready.append(piece)
                self._released = True
                self._target *= self._growth
        return ready

    def flush(self) -> str:
        """Return the remaining text; empty when there is nothing left to speak."""
        rest, self._text = self._text.strip(), ""
        # A lone emoji or quote mark makes no sound, and a model may refuse it.
        return rest if not self._released or _speakable(rest) else ""

    def _next_end(self) -> int | None:
        for match in _SENTENCE_END.finditer(self._text):
            end = match.end()
            if end == len(self._text) and not match[0].endswith("\n"):
                return None  # a closing quote may still follow
            if end >= self._target and _speakable(self._text[:end]):
                return end
        return None
