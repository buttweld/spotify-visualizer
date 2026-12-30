"""Cache static album frames; show the album name briefly on selection."""
from PIL import Image, ImageDraw

from ..photos.render import bgra, font, instruction_frame


class AlbumScreen:
    def __init__(self, size):
        self.size = size
        self.key = None
        self.canvas = None

    def frame(self, snapshot):
        photo, title, message, label = snapshot
        key = (id(photo), title, message, label)
        if key == self.key:
            return self.canvas
        if photo is None:
            self.canvas = instruction_frame(title, [message or 'Loading photos…'], size=self.size,
                subtitle='GOOGLE PHOTOS  /  SHARED ALBUMS',
                footer='Up / Down: choose album   •   Left / Right: change photo   •   OK: next screen')
        else:
            self.canvas = photo
            if label:
                self.canvas = photo.copy()
                width, height = self.size
                text_font = font(max(12, round(26 * height / 1080)))
                padding = max(4, round(24 * height / 1080))
                while len(label) > 1 and text_font.getlength(label) > width - 4 * padding:
                    label = label[:-2] + '…'
                patch = Image.new('RGB', (min(width, round(text_font.getlength(label)) + 2 * padding),
                                         min(height, text_font.size + 2 * padding)), 'black')
                ImageDraw.Draw(patch).text((padding, padding), label, font=text_font, fill='white')
                self.canvas[:patch.height, :patch.width] = bgra(patch)
        self.key = key
        return self.canvas
