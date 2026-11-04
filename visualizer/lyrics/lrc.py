"""Line-level LRC parsing without a dependency on the display or network."""
from bisect import bisect_right
from dataclasses import dataclass
import re

STAMP = re.compile(r"\[(\d+):([0-5]\d)(?:[.:](\d{1,3}))?\]")
WORD_STAMP = re.compile(r"<\d+:[0-5]\d(?:[.:]\d{1,3})?>")
OFFSET = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.IGNORECASE)


@dataclass(frozen=True)
class Lyrics:
    times: tuple = ()
    texts: tuple = ()

    def at(self, position_ms):
        index = bisect_right(self.times, position_ms) - 1
        return self.texts[index] if index >= 0 else ""


def parse_lrc(text):
    if not isinstance(text, str):
        return Lyrics()
    offsets = OFFSET.findall(text)
    offset = int(offsets[-1]) if offsets else 0
    entries = {}
    for raw in text.splitlines():
        raw = raw.strip().lstrip("\ufeff")
        stamps = []
        while True:
            match = STAMP.match(raw)
            if match is None:
                break
            minutes, seconds, fraction = match.groups()
            stamps.append(int(minutes) * 60000 + int(seconds) * 1000
                          + int((fraction or "0").ljust(3, "0")) - offset)
            raw = raw[match.end():].lstrip()
        content = WORD_STAMP.sub("", raw).strip()
        for stamp in stamps:
            group = entries.setdefault(stamp, [])
            if content and content not in group:
                group.append(content)
    times = tuple(sorted(entries))
    return Lyrics(times, tuple(" ".join(entries[t]) for t in times))
