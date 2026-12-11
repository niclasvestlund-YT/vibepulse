from functools import lru_cache

from PIL import Image, ImageDraw


@lru_cache(maxsize=4)
def overview_surface(light, directory=False):
    """The same neutral ground is baked into the static page and portrait tiles."""
    image = Image.new("RGB", (1024, 600), "#f8f5ee" if light else "#191919")
    draw = ImageDraw.Draw(image)
    draw.line((24, 69, 1000, 69), fill="#d6d1c7" if light else "#3a3937")
    if directory:
        draw.line((24, 390, 1000, 390), fill="#b8b2a8" if light else "#4b4945")
    else:
        draw.line((24, 344, 1000, 344), fill="#aaa69c" if light else "#686661")
    return image
