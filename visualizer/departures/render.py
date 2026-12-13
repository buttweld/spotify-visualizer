"""Cached, single-color terminal boards, rendered at their configured resolution."""
from datetime import datetime
import math

from PIL import Image, ImageDraw, ImageFont

from .. import config as defaults
from ..photos.render import bgra
from .api import TIMEZONE


class DepartureScreen:
    def __init__(self, settings=defaults):
        self.c = settings
        self.size = settings.DEPARTURES_SIZE
        self.w, self.h = self.size
        self.margin = min(settings.DEPARTURES_MARGIN, self.w // 10)
        self.font = ImageFont.truetype(settings.DEPARTURES_FONT, settings.DEPARTURES_FONT_SIZE)
        self.title = ImageFont.truetype(settings.DEPARTURES_FONT, settings.DEPARTURES_TITLE_SIZE)
        self.clock = ImageFont.truetype(settings.DEPARTURES_FONT, settings.DEPARTURES_CLOCK_SIZE)
        self.small = ImageFont.truetype(settings.DEPARTURES_FONT, settings.DEPARTURES_FILTER_SIZE)
        self.row_h = settings.DEPARTURES_FONT_SIZE + settings.DEPARTURES_ROW_GAP
        self.title_h = settings.DEPARTURES_TITLE_SIZE + 8
        self.header_h = settings.DEPARTURES_FONT_SIZE + 8 + settings.DEPARTURES_HEADER_GAP
        self.top = max(self.clock.size, self.title.size) + 88
        self.bottom = self.h - self.small.size - 25
        available = self.bottom - self.top
        self.max_rows = int((available - self.title_h - self.header_h - 2 * settings.DEPARTURES_STOP_GAP) // self.row_h)
        if self.max_rows < 1:
            raise ValueError('Departure resolution is too small for configured fonts/margins')
        self.page = 0
        self.page_count = 1
        self.next_page = 0
        self._key = None
        self._frame = None
        self._layout = None

    def enter(self, now):
        self.next_page = now + self.c.DEPARTURES_PAGE_SECONDS

    def button(self, button, now):
        if button in ('left', 'right'):
            self.page = (self.page + (1 if button == 'right' else -1)) % self.page_count
            self.enter(now)

    def _pages(self, boards):
        pages, page, height = [], [], 0
        for board in boards:
            for offset in range(0, board.stop.entries, self.max_rows):
                count = min(self.max_rows, board.stop.entries - offset)
                needed = self.title_h + self.header_h + count * self.row_h + 2 * self.c.DEPARTURES_STOP_GAP
                if page and height + needed > self.bottom - self.top:
                    pages.append(page)
                    page, height = [], 0
                page.append((board, offset, count))
                height += needed
        if page:
            pages.append(page)
        return pages or [[]]

    def frame(self, boards, error='', now=None, monotonic=0, updated_at=None):
        now = now or datetime.now(TIMEZONE)
        pages = self._pages(boards)
        self.page_count = len(pages)
        layout = tuple(board.stop for board in boards)
        if layout != self._layout:
            self.page = 0
            self.enter(monotonic)
            self._layout = layout
        self.page %= self.page_count
        if self.page_count > 1 and self.c.DEPARTURES_PAGE_SECONDS > 0 and monotonic >= self.next_page:
            self.page = (self.page + 1) % self.page_count
            self.enter(monotonic)
        content = []
        for board, offset, count in pages[self.page]:
            rows = [d for d in board.departures if d['when'] >= now]
            shown = []
            for row in rows[offset:offset+count]:
                minutes = max(0, math.ceil((row['when'] - now).total_seconds() / 60))
                shown.append((row['line'], row['direction'], row['when'].astimezone(TIMEZONE).strftime('%H:%M'),
                              'now' if minutes == 0 else f'{minutes} min'))
            content.append((board.stop, offset, count, tuple(shown), board.status))
        updated_text = updated_at.astimezone(TIMEZONE).strftime('%H:%M:%S') if updated_at else '--:--:--'
        key = (tuple(content), error, now.strftime('%H:%M'), self.page, self.page_count, updated_text)
        if key == self._key:
            return self._frame
        self._frame = self._render(content, error, now, updated_text)
        self._key = key
        return self._frame

    def _render(self, content, error, now, updated_text):
        c = self.c
        image = Image.new('RGB', self.size, c.DEPARTURES_BACKGROUND)
        draw = ImageDraw.Draw(image)
        left, right = self.margin, self.w - self.margin
        width = right - left

        def label(x, y, value, font, max_width=None, align='left'):
            if max_width is not None:
                while value and font.getlength(value) > max_width:
                    value = value[:-2] + '…' if len(value) > 1 else ''
            if align == 'right':
                x -= font.getlength(value)
            draw.text((int(x), int(y)), value, font=font, fill=c.DEPARTURES_COLOR, anchor='lt')

        label(left, 48, 'AVV / DEPARTURES', self.title, width * .65)
        label(right, 42, now.strftime('%H:%M'), self.clock, width * .3, 'right')
        draw.line((left, self.top-c.DEPARTURES_STOP_GAP, right, self.top-c.DEPARTURES_STOP_GAP), fill=c.DEPARTURES_COLOR)
        y = self.top
        for stop, offset, count, rows, status in content:
            filters = []
            if stop.transport:
                filters.append(' + '.join(t.replace('_', ' ').upper() for t in stop.transport))
            if stop.lines:
                filters.append('LINES ' + ', '.join(stop.lines))
            filters = ' | '.join(filters)
            if status and rows:
                filters = status
            label(left, y, '> ' + stop.name.upper() + (' (CONT.)' if offset else ''), self.title, width * (.63 if filters else 1))
            label(right, y+5, filters, self.small, width * .35, 'right')
            y += self.title_h
            columns = (left+16, left+width*.123, left+width*.816, right-16)
            for x, name, align in zip(columns, ('Line', 'Destination', 'Departs', 'In'), ('left', 'left', 'right', 'right')):
                label(x, y, name, self.font, align=align)
            draw.line((left, y+self.header_h-c.DEPARTURES_HEADER_GAP, right, y+self.header_h-c.DEPARTURES_HEADER_GAP), fill=c.DEPARTURES_COLOR)
            y += self.header_h
            for row in rows:
                label(columns[0], y, row[0], self.font, columns[1]-columns[0]-20)
                label(columns[1], y, row[1], self.font, width*.54)
                label(columns[2], y, row[2], self.font, align='right')
                label(columns[3], y, row[3], self.font, width*.16, 'right')
                y += self.row_h
            if not rows:
                label(columns[0], y, status or 'No matching departures', self.font, width-32)
            y += (count-len(rows))*self.row_h + c.DEPARTURES_STOP_GAP
            draw.line((left, y, right, y), fill=c.DEPARTURES_COLOR)
            y += c.DEPARTURES_STOP_GAP
        footer_y = self.h-self.small.size-18
        label(left, footer_y, f'Last Updated: {updated_text}', self.small, width*.35)
        if error:
            label(left+width*.37 if content else left, footer_y if content else y+20,
                  error, self.small, width*(.4 if content else .8))
        if self.page_count > 1:
            label(right, self.h-self.small.size-18, f'{self.page+1}/{self.page_count}  < >', self.small, width*.2, 'right')
        return bgra(image)
