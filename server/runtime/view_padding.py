"""Lossless framing for matched RGBA views, shared by geometry and texture inputs."""

from PIL import ImageChops, ImageOps


def black_border(image):
    """Allow small JPEG fluctuations and a small amount of foreground at the rim."""
    width, height = image.size
    n = min(8, max(1, min(width, height) // 128))
    bands = [(0, 0, width, n), (0, height - n, width, height),
             (0, n, n, height - n), (width - n, n, width, height - n)]
    dark = total = 0
    for box in bands:
        with image.crop(box) as band:
            total += band.width * band.height
            r, g, b, _ = band.split()
            brightest = ImageChops.lighter(ImageChops.lighter(r, g), b)
            dark += sum(brightest.histogram()[:13])
    return dark * 100 >= total * 95


def pad_view(image, engine, view, padding):
    """Apply after TRELLIS matting, or before Pixal's premultiplication."""
    width, height = image.size
    if width == height:
        return image
    fill = "transparent"
    if engine == "pixal3d" and image.getchannel("A").getextrema()[0] >= 250:
        if not black_border(image):
            raise ValueError(
                f"Pixal3D multiview: {view} ({width}x{height}) is opaque and its border "
                "is not black. Pixal3D does not remove multiview backgrounds. Supply "
                "a transparent PNG or a black background, or use --engine trellis."
            )
        fill = "black"
    side = max(width, height)
    left, top = (side - width) // 2, (side - height) // 2
    margins = [left, top, side - width - left, side - height - top]
    padding[view] = dict(original_size=[width, height], padded_size=[side, side],
                         padding=margins, fill=fill)
    return ImageOps.expand(image, tuple(margins), (0, 0, 0, 255 if fill == "black" else 0))
