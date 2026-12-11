"""Neutral placeholder stage so the renderer runs without the author's private photograph.

Three plain shapes stand in for the three agents. They are original and carry no brand likeness.
The firmware's photo-motion atlas (atelje_atlas.py and friends) does not work with this stage;
it needs your own 1024x312 photograph whose figures match the hard-coded motion geometry.
"""
from functools import lru_cache

from PIL import Image, ImageDraw

SIZE = (1024, 312)


@lru_cache(maxsize=1)
def placeholder_stage():
    im = Image.new('RGB', SIZE, '#26231f')
    d = ImageDraw.Draw(im)
    d.rectangle((0, 236, SIZE[0], SIZE[1]), fill='#322e29')
    d.line((0, 236, SIZE[0], 236), fill='#46413a', width=2)
    for cx, (body, accent) in zip((192, 512, 832), (('#a8664a', '#e8c2ad'), ('#5d6aa6', '#c9cdf2'), ('#8b8579', '#ece8dc')), strict=False):
        d.ellipse((cx - 90, 226, cx + 90, 254), fill='#1d1b18')
        d.rounded_rectangle((cx - 62, 96, cx + 62, 232), 26, fill=body)
        for dx in (-24, 24):
            d.ellipse((cx + dx - 9, 140, cx + dx + 9, 158), fill=accent)
    return im
