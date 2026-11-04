"""Measured word wrapping and cached monochrome native-resolution text."""
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONT = Path(__file__).resolve().parents[1] / "fonts" / "Ubuntu-R.ttf"


def text_width(font, text):
    left, _, right, _ = font.getbbox(text)
    return right - min(0, left)


def wrap_text(text, font, width, max_lines=2):
    """Wrap at word boundaries, splitting a word only if it cannot fit alone."""
    rows, current = [], ""
    for word in text.split():
        candidate = f"{current} {word}" if current else word
        if text_width(font, candidate) <= width:
            current = candidate
            continue
        if current:
            rows.append(current)
            current = ""
        while text_width(font, word) > width and len(word) > 1:
            count = 1
            while count < len(word) and text_width(font, word[:count + 1]) <= width:
                count += 1
            rows.append(word[:count])
            word = word[count:]
        current = word
    if current:
        rows.append(current)
    if len(rows) > max_lines:
        rows = rows[:max_lines]
        tail = rows[-1].rstrip()
        while tail and text_width(font, tail + "…") > width:
            tail = tail[:-1].rstrip()
        rows[-1] = tail + "…" if text_width(font, tail + "…") <= width else ""
    return rows


class LyricBlock:
    def __init__(self, size, font_size):
        self.w, self.h = size
        self.font_size = max(1, int(font_size))
        self.font = ImageFont.truetype(str(FONT), self.font_size)
        self.gap = 2
        # Reserve for ascenders/descenders in both rows, even when the
        # current entry happens to contain only short letters.
        while sum(self.font.getmetrics()) * 2 + self.gap > self.h and self.font_size > 1:
            self.font_size -= 1
            self.font = ImageFont.truetype(str(FONT), self.font_size)
        self.row_height = sum(self.font.getmetrics())
        self.h = min(self.h, self.row_height * 2 + self.gap)
        self.text = None
        self.top_text = None
        self.status_text = None
        self.frame = np.empty((self.h, self.w, 4), dtype=np.uint8)
        self.rows = []

    def render(self, text, top_text=None, status_text=None):
        if text == self.text and top_text == self.top_text and status_text == self.status_text:
            return self.frame
        self.rows = (wrap_text(status_text, self.font, self.w, max_lines=1) if status_text
                     else wrap_text(text, self.font, self.w))
        image = Image.new("1", (self.w, self.h), 0)
        draw = ImageDraw.Draw(image)
        height = len(self.rows) * self.row_height + max(0, len(self.rows) - 1) * self.gap
        # A single lyric occupies the lower row, leaving the upper row free
        # for the temporary delay label. Wrapped lyrics use both rows.
        y = self.h - height
        for row in self.rows:
            left, _, right, _ = self.font.getbbox(row)
            draw.text(((self.w - (right - left)) // 2 - left, y), row, font=self.font, fill=1)
            y += self.row_height + self.gap
        if top_text:
            draw.rectangle((0, 0, self.w, self.row_height - 1), fill=0)
            label = (wrap_text(top_text, self.font, self.w, max_lines=1) or [""])[0]
            left, _, right, _ = self.font.getbbox(label)
            draw.text(((self.w - (right - left)) // 2 - left, 0), label, font=self.font, fill=1)
        self.frame[:, :, :3] = np.asarray(image, dtype=np.uint8)[:, :, None] * 255
        self.frame[:, :, 3] = 255
        self.text = text
        self.top_text = top_text
        self.status_text = status_text
        return self.frame
