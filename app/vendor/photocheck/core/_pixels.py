"""Bound temporary image buffers without subsampling export or verification pixels."""

from collections.abc import Iterator

from PIL import Image

Box = tuple[int, int, int, int]


def tiles(box: Box) -> Iterator[Box]:
    """Cover an exclusive-end rectangle, including narrow or extra-wide images."""
    left, top, right, bottom = box
    for y in range(top, bottom, 256):
        for x in range(left, right, 1024):
            yield x, y, min(x + 1024, right), min(y + 256, bottom)


def clean_copy(image: Image.Image, mode: str) -> Image.Image:
    """Rebuild pixels on an independent canvas without copying source info."""
    rebuilt = Image.new(mode, image.size)
    if image.mode == mode:
        rebuilt.paste(image)
    else:
        with image.convert(mode) as converted:
            rebuilt.paste(converted)
    rebuilt.info.clear()
    return rebuilt
