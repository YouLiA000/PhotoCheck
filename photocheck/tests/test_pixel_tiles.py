"""Compare bounded pixel checks with the former whole-image rules."""

import numpy as np
import pytest
from PIL import Image, ImageChops, ImageStat

from photocheck.core._pixels import clean_copy, tiles
from photocheck.core.export import ExportError, _verify_pixels
from photocheck.core.verification import _percentile, _solid_interior


def test_tiles_cover_each_pixel_once_and_bound_both_axes():
    seen = np.zeros((521, 2301), np.uint8)
    for left, top, right, bottom in tiles((2, 4, 2300, 518)):
        assert 0 < (right - left) * (bottom - top) <= 256 * 1024
        seen[top:bottom, left:right] += 1
    assert np.all(seen[4:518, 2:2300] == 1)
    assert seen.sum() == (518 - 4) * (2300 - 2)


def test_linear_percentiles_match_numpy_at_split_ranks():
    rng = np.random.default_rng(7)
    for n in (1, 2, 99, 100, 101, 103, 257, 4099):
        values = rng.integers(0, 256, n)
        counts = np.bincount(values, minlength=256)
        for q in (1, 99):
            assert _percentile(counts, q / 100) == pytest.approx(np.percentile(values, q))


@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_solid_interior_matches_full_crop_across_tile_edges(mode):
    image = Image.new(mode, (1041, 270), "white")
    box = (5, 4, 1030, 260)
    for color in ((8, 8, 8, 250), (8, 9, 8, 255), (0, 0, 0, 249), (0, 0, 0, 255)):
        image.paste(color[:len(mode)], (6, 5, 1034, 263))
        # Move the proportion of bright/transparent pixels across the 1% boundary.
        for width in (0, 10, 11):
            if width:
                image.paste((255, 255, 255, 0)[:len(mode)], (1034 - width, 5, 1034, 263))
            pixels = np.asarray(image.crop((6, 5, 1034, 263)).convert("RGBA"), dtype=np.int16)
            rgb = pixels[:, :, :3]
            expected = (rgb.mean() <= 8 and np.percentile(rgb, 99) <= 24
                        and np.percentile(pixels[:, :, 3], 1) >= 250)
            assert _solid_interior(image, box) == expected
    assert not _solid_interior(image, (0, 0, 2, 4))
    assert not _solid_interior(image, (0, 0, 5, 2))


@pytest.mark.parametrize("band", range(4))
def test_png_rejects_one_changed_sample_in_last_tile(tmp_path, band):
    original = Image.new("RGBA", (1025, 257), (4, 8, 12, 0))
    original.info["comment"] = "test"
    saved = clean_copy(original, original.mode)
    assert saved.info == {}
    pixel = list(saved.getpixel((1024, 256)))
    pixel[band] += 1
    saved.putpixel((1024, 256), tuple(pixel))
    path = tmp_path / "test.png"
    saved.save(path)
    with pytest.raises(ExportError, match="pixel values"):
        _verify_pixels(original, path, "PNG")


def test_jpeg_weighted_difference_matches_full_frame(tmp_path):
    source = Image.new("RGB", (1027, 258), "black")
    path = tmp_path / "test.jpg"
    source.save(path, quality=80)
    source.paste("white", (1024, 256, 1027, 258))
    with Image.open(path) as decoded:
        mean = sum(ImageStat.Stat(ImageChops.difference(source, decoded)).mean) / 3
    assert mean > 0
    assert _verify_pixels(source, path, "JPEG") == mean
