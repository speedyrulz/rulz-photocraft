"""Framing, marking, paste-back and measures. Pure functions, written to be ported to Rust.

Coordinates are continuous "pixel edge" coordinates: pixel i covers [i, i + 1). A Window maps a
picture position p to the working image position (p - (x, y)) * scale. The window origin and size
may be fractional; images are resampled with that fractional box, so nothing is rounded and the
mapping there and back is exact. Only two things are rounded to whole pixels: the sharp edge of
the grey area for expand (at most half a working pixel) and the picture rectangle that paste-back
touches (rounded outwards).

All images are 8-bit sRGB, as numpy arrays of shape (height, width, 3) or PIL images.
"""

import io
import math
from collections import namedtuple

import numpy as np
from PIL import Image, ImageCms, ImageDraw, ImageFilter, ImageOps

GREY = (128, 128, 128)
RED = (255, 0, 0)
MEGAPIXEL = 1024 * 1024
MAX_PIXELS = 2 * MEGAPIXEL
MAX_ASPECT = 4.0

# x, y, w, h: picture pixels (floats); out_w, out_h: working size; scale: working / picture.
Window = namedtuple("Window", "x y w h out_w out_h scale")
# The grown canvas: size, where the old picture sits, and how much was added on each side.
Canvas = namedtuple("Canvas", "width height left top right bottom pic_w pic_h")


def load_image(path):
    """Opaque sRGB picture with EXIF orientation applied and any embedded ICC profile converted."""
    image = Image.open(path)
    profile = image.info.get("icc_profile")
    image = ImageOps.exif_transpose(image)
    alpha = None
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        image = image.convert("RGBA")
        alpha = image.getchannel("A")
    if image.mode not in ("RGB", "L", "CMYK"):
        image = image.convert("RGB")
    if profile:
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(profile))
            image = ImageCms.profileToProfile(image, source, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass  # A broken profile: treat the numbers as sRGB.
    image = image.convert("RGB")
    if alpha is not None:
        white = Image.new("RGB", image.size, (255, 255, 255))
        image = Image.composite(image, white, alpha)
    return image


def selection_mask(shapes, width, height):
    """Boolean mask of the union of shapes; all numbers are fractions of the picture's size."""
    image = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(image)
    for shape in shapes:
        (kind, value), = shape.items()
        if kind in ("rect", "ellipse"):
            x0, y0, x1, y1 = value
            x0, x1 = sorted((round(x0 * width), round(x1 * width)))
            y0, y1 = sorted((round(y0 * height), round(y1 * height)))
            box = [x0, y0, max(x0, x1 - 1), max(y0, y1 - 1)]
            (draw.rectangle if kind == "rect" else draw.ellipse)(box, fill=255)
        elif kind == "polygon":
            draw.polygon([(x * width, y * height) for x, y in value], fill=255)
        else:
            raise ValueError(f"unknown selection shape {kind!r}")
    mask = np.array(image) > 127
    if not mask.any():
        raise ValueError("the selection is empty")
    return mask


def bounding_box(mask):
    rows = np.flatnonzero(mask.any(axis=1))
    columns = np.flatnonzero(mask.any(axis=0))
    return int(columns[0]), int(rows[0]), int(columns[-1]) + 1, int(rows[-1]) + 1


def working_size(want_w, want_h, target_pixels):
    """Sides that are multiples of 32, close to the wanted shape and the target pixel count."""
    target = min(float(target_pixels), MAX_PIXELS)
    aspect = min(MAX_ASPECT, max(1 / MAX_ASPECT, want_w / want_h))
    out_w = max(64, int(round(math.sqrt(target * aspect) / 32)) * 32)
    out_h = max(64, int(round(math.sqrt(target / aspect) / 32)) * 32)
    return out_w, out_h


def exact_window(want_w, want_h, target_pixels):
    """(w, h, out_w, out_h, scale): the smallest size of exactly the working aspect that holds
    want_w x want_h. The window grows; it is never stretched."""
    out_w, out_h = working_size(want_w, want_h, target_pixels)
    scale = min(out_w / want_w, out_h / want_h)
    return out_w / scale, out_h / scale, out_w, out_h, scale


def _place(size, picture, centre):
    """Window start on one axis: inside the picture when it fits, else centred over the picture."""
    if size <= picture:
        return min(max(centre - size / 2, 0.0), picture - size)
    return (picture - size) / 2


def frame(pic_w, pic_h, bbox, target_pixels=MEGAPIXEL):
    """Window around the selection box: at least 128 px and 75% of the box side of context on each
    side, and at least 512 px where the picture allows."""
    x0, y0, x1, y1 = bbox
    box_w, box_h = x1 - x0, y1 - y0
    want_w = max(box_w + 2 * max(128, 0.75 * box_w), min(512, pic_w))
    want_h = max(box_h + 2 * max(128, 0.75 * box_h), min(512, pic_h))
    # Context beyond the picture is only padding, so ask for no more than the picture has.
    want_w = min(want_w, max(pic_w, box_w))
    want_h = min(want_h, max(pic_h, box_h))
    # A tall or wide selection gets more context across it: at most 2 to 1 where the picture allows.
    want_w = max(want_w, min(want_h / 2, pic_w))
    want_h = max(want_h, min(want_w / 2, pic_h))
    w, h, out_w, out_h, scale = exact_window(want_w, want_h, target_pixels)
    return Window(_place(w, pic_w, (x0 + x1) / 2), _place(h, pic_h, (y0 + y1) / 2), w, h, out_w, out_h, scale)


def expand_canvas(pic_w, pic_h, extend):
    left = int(round(extend.get("left", 0) * pic_w))
    right = int(round(extend.get("right", 0) * pic_w))
    top = int(round(extend.get("top", 0) * pic_h))
    bottom = int(round(extend.get("bottom", 0) * pic_h))
    if min(left, right, top, bottom) < 0 or left + right + top + bottom == 0:
        raise ValueError("expand needs at least one side larger than zero and none below zero")
    return Canvas(pic_w + left + right, pic_h + top + bottom, left, top, right, bottom, pic_w, pic_h)


def _existing_share(canvas, window):
    w = min(window.x + window.w, canvas.left + canvas.pic_w) - max(window.x, canvas.left)
    h = min(window.y + window.h, canvas.top + canvas.pic_h) - max(window.y, canvas.top)
    return max(0.0, w) * max(0.0, h) / (window.w * window.h)


def expand_frame(canvas, target_pixels=MEGAPIXEL):
    """Window in canvas coordinates. Existing picture is 1/6 to 9/10 of its area; anything outside
    the canvas counts as new (grey) area. Raises ValueError when the extension is too large."""
    sides = [s for s in ("left", "top", "right", "bottom") if getattr(canvas, s)]
    if len(sides) == 1:
        side = sides[0]
        horizontal = side in ("left", "right")
        new = getattr(canvas, side)
        along = canvas.pic_w if horizontal else canvas.pic_h
        across = canvas.pic_h if horizontal else canvas.pic_w
        # Existing picture inside the window: about a square window, never more than 9 parts to 1.
        keep = min(max(across - new, new), 9 * new, along)
        want = (keep + new, across) if horizontal else (across, keep + new)
        w, h, out_w, out_h, scale = exact_window(*want, target_pixels)
        length = w if horizontal else h
        keep = min(length - new, along, 0.9 * length)
        if side == "right":
            x, y = canvas.left + canvas.pic_w - keep, (canvas.height - h) / 2
        elif side == "left":
            x, y = canvas.left + keep - w, (canvas.height - h) / 2
        elif side == "bottom":
            x, y = (canvas.width - w) / 2, canvas.top + canvas.pic_h - keep
        else:
            x, y = (canvas.width - w) / 2, canvas.top + keep - h
    else:
        w, h, out_w, out_h, scale = exact_window(canvas.width, canvas.height, target_pixels)
        x, y = (canvas.width - w) / 2, (canvas.height - h) / 2
    window = Window(x, y, w, h, out_w, out_h, scale)
    covers = (window.x <= 1e-6 or not canvas.left) and (window.y <= 1e-6 or not canvas.top) and \
             (window.x + window.w >= canvas.width - 1e-6 or not canvas.right) and \
             (window.y + window.h >= canvas.height - 1e-6 or not canvas.bottom)
    share = _existing_share(canvas, window)
    if share < 1 / 6 - 1e-6 or not covers:
        limit = "about 5 times the picture's side on one side" if len(sides) == 1 else \
            "a canvas of about 6 times the picture's area in the same shape"
        raise ValueError(f"The extension is too large: only {share:.0%} of the window would be existing picture "
                         f"(at least 17% is needed). The largest that works is {limit}.")
    return window


def resample(array, box, size, method=Image.LANCZOS):
    """Resample the box (x0, y0, x1, y1, fractional) of an image to size, replicating edge pixels
    wherever the box or the filter reaches outside."""
    x0, y0, x1, y1 = box
    height, width = array.shape[:2]
    margin = int(math.ceil(3 * max(1.0, (x1 - x0) / size[0], (y1 - y0) / size[1]))) + 1
    left, top = math.floor(x0) - margin, math.floor(y0) - margin
    columns = np.clip(np.arange(left, math.ceil(x1) + margin), 0, width - 1)
    rows = np.clip(np.arange(top, math.ceil(y1) + margin), 0, height - 1)
    region = Image.fromarray(array[rows[:, None], columns])
    return np.array(region.resize(size, method, box=(x0 - left, y0 - top, x1 - left, y1 - top)))


def window_box(window):
    return window.x, window.y, window.x + window.w, window.y + window.h


def window_image(picture, window):
    return resample(picture, window_box(window), (window.out_w, window.out_h))


def window_mask(mask, window):
    """The selection in working pixels; padding repeats the edge, so an edge selection goes on."""
    grey = mask.astype(np.uint8) * 255
    return resample(grey, window_box(window), (window.out_w, window.out_h), Image.BILINEAR) > 127


def _old_rect_out(canvas, window):
    """The old picture's rectangle in working pixels, rounded to whole pixels, clipped."""
    def to_out(value, origin, limit):
        return min(limit, max(0, int(round((value - origin) * window.scale))))
    return (to_out(canvas.left, window.x, window.out_w), to_out(canvas.top, window.y, window.out_h),
            to_out(canvas.left + canvas.pic_w, window.x, window.out_w),
            to_out(canvas.top + canvas.pic_h, window.y, window.out_h))


def expand_window_image(picture, canvas, window):
    """(image, new_area_mask): flat grey with a sharp edge, the old picture inside."""
    image = np.empty((window.out_h, window.out_w, 3), np.uint8)
    image[:] = GREY
    new = np.ones((window.out_h, window.out_w), bool)
    u0, v0, u1, v1 = _old_rect_out(canvas, window)
    s = window.scale
    box = (window.x + u0 / s - canvas.left, window.y + v0 / s - canvas.top,
           window.x + u1 / s - canvas.left, window.y + v1 / s - canvas.top)
    image[v0:v1, u0:u1] = resample(picture, box, (u1 - u0, v1 - v0))
    new[v0:v1, u0:u1] = False
    return image, new


def dilate(mask, radius):
    """Square dilation by radius pixels (any radius costs the same, using a summed-area table)."""
    if radius <= 0:
        return mask.copy()
    height, width = mask.shape
    table = np.zeros((height + 1, width + 1), np.int64)
    table[1:, 1:] = mask.cumsum(axis=0, dtype=np.int64).cumsum(axis=1)
    y0 = np.clip(np.arange(height) - radius, 0, height)[:, None]
    y1 = np.clip(np.arange(height) + radius + 1, 0, height)[:, None]
    x0 = np.clip(np.arange(width) - radius, 0, width)
    x1 = np.clip(np.arange(width) + radius + 1, 0, width)
    return (table[y1, x1] - table[y0, x1] - table[y1, x0] + table[y0, x0]) > 0


def outline_width(out_w, out_h):
    return 3 if min(out_w, out_h) <= 900 else 4


def outline_ring(mask):
    """Ring from 2 px to 2 + w px outside the selection, in working pixels."""
    width = outline_width(mask.shape[1], mask.shape[0])
    return dilate(mask, 2 + width) & ~dilate(mask, 2)


def mark_outline(image, mask):
    marked = image.copy()
    marked[outline_ring(mask)] = RED
    return marked


def mark_hole(image, mask):
    marked = image.copy()
    marked[mask] = GREY
    return marked


def colour_offset(original, generated, ring, limit=16, minimum=200):
    """Per-channel mean of original - generated over the ring, clipped to +-limit. Pixels that
    differ by more than 40 are content changes and are left out. Zero when too few pixels remain."""
    difference = original[ring].astype(np.float64) - generated[ring]
    if len(difference):
        difference = difference[(np.abs(difference) <= 40).all(axis=1)]
    if len(difference) < minimum:
        return np.zeros(3)
    return np.clip(difference.mean(axis=0), -limit, limit)


def _blend(base, generated, alpha):
    """Composite generated over base; pixels with alpha 0 are copied bit for bit."""
    mixed = base * (1 - alpha[..., None]) + generated * alpha[..., None]
    mixed = np.clip(np.rint(mixed), 0, 255).astype(np.uint8)
    return np.where(alpha[..., None] > 0, mixed, base)


def paste_fill(picture, mask, window, result):
    """The result put back into the picture: solid inside the selection, with a ramp of about 2
    working pixels outward. Returns (image, info)."""
    height, width = mask.shape
    result = fit_result(result, window)
    x0, y0 = max(0, math.floor(window.x)), max(0, math.floor(window.y))
    x1, y1 = min(width, math.ceil(window.x + window.w)), min(height, math.ceil(window.y + window.h))
    s = window.scale
    box = ((x0 - window.x) * s, (y0 - window.y) * s, (x1 - window.x) * s, (y1 - window.y) * s)
    generated = resample(result, box, (x1 - x0, y1 - y0))
    local = mask[y0:y1, x0:x1]
    original = picture[y0:y1, x0:x1]

    feather = min(32, max(1, round(2 / s)))
    alpha = local.astype(np.float64)
    for k in range(1, feather + 1):
        alpha += dilate(local, k)
    alpha /= feather + 1

    inner = max(feather + 1, round(8 / s))
    ring = dilate(local, inner + max(1, round(16 / s))) & ~dilate(local, inner)
    offset = colour_offset(original, generated, ring)

    out = picture.copy()
    out[y0:y1, x0:x1] = _blend(original, np.clip(generated + offset, 0, 255), alpha)
    return out, {"feather_px": feather, "colour_offset": [round(float(v), 2) for v in offset]}


def canvas_image(picture, canvas):
    image = np.empty((canvas.height, canvas.width, 3), np.uint8)
    image[:] = GREY
    image[canvas.top:canvas.top + canvas.pic_h, canvas.left:canvas.left + canvas.pic_w] = picture
    return image


def expand_alpha(canvas, band):
    """1 over all new area; fades from 1 to 0 over `band` pixels inward from each extended edge."""
    def axis(length, start, size, low, high):
        ramp = np.zeros(length)
        position = np.arange(length)
        if low:
            ramp = np.maximum(ramp, np.clip(1 - (position - start + 0.5) / band, 0, 1))
        if high:
            ramp = np.maximum(ramp, np.clip(1 - (start + size - position - 0.5) / band, 0, 1))
        return ramp
    across = axis(canvas.width, canvas.left, canvas.pic_w, canvas.left, canvas.right)
    down = axis(canvas.height, canvas.top, canvas.pic_h, canvas.top, canvas.bottom)
    return np.maximum(across[None, :], down[:, None])


def paste_expand(picture, canvas, window, result):
    """The grown canvas with all new area from the result. The mask comes from geometry. Returns
    (image, info)."""
    result = fit_result(result, window)
    s = window.scale
    band = max(4, min(round(16 / s), min(canvas.pic_w, canvas.pic_h) // 8))
    base = canvas_image(picture, canvas)
    x0, y0 = max(0, math.floor(window.x)), max(0, math.floor(window.y))
    x1 = min(canvas.width, math.ceil(window.x + window.w))
    y1 = min(canvas.height, math.ceil(window.y + window.h))
    box = ((x0 - window.x) * s, (y0 - window.y) * s, (x1 - window.x) * s, (y1 - window.y) * s)
    generated = resample(result, box, (x1 - x0, y1 - y0))
    alpha = expand_alpha(canvas, band)[y0:y1, x0:x1]

    new = np.ones((canvas.height, canvas.width), bool)
    new[canvas.top:canvas.top + canvas.pic_h, canvas.left:canvas.left + canvas.pic_w] = False
    new = new[y0:y1, x0:x1]
    ring = dilate(new, band + max(1, round(24 / s))) & ~dilate(new, band)
    original = base[y0:y1, x0:x1]
    offset = colour_offset(original, generated, ring)

    out = base.copy()
    out[y0:y1, x0:x1] = _blend(original, np.clip(generated + offset, 0, 255), alpha)
    return out, {"band_px": band, "colour_offset": [round(float(v), 2) for v in offset]}


def fit_result(result, window):
    """The generated image as RGB (alpha discarded) at the working size."""
    image = Image.fromarray(result) if isinstance(result, np.ndarray) else result
    image = image.convert("RGB")
    if image.size != (window.out_w, window.out_h):
        image = image.resize((window.out_w, window.out_h), Image.LANCZOS)
    return np.array(image)


def phase_shift(reference, moved, keep):
    """Estimated (dx, dy) of `moved` against `reference` over the kept area, by phase correlation of
    gradient strength. None when too little is kept or there is no texture."""
    def prepare(image):
        grey = image.astype(np.float64).mean(axis=2)
        gy, gx = np.gradient(grey)
        strength = np.hypot(gx, gy) * keep
        return strength * np.outer(np.hanning(grey.shape[0]), np.hanning(grey.shape[1]))
    if keep.mean() < 0.1:
        return None
    a, b = prepare(reference), prepare(moved)
    if a.std() < 1e-3 or b.std() < 1e-3:
        return None
    spectrum = np.fft.rfft2(b) * np.conj(np.fft.rfft2(a))
    spectrum /= np.abs(spectrum) + 1e-9
    surface = np.fft.irfft2(spectrum, s=a.shape)
    peak = np.unravel_index(int(np.argmax(surface)), surface.shape)
    shift = [p - n if p > n // 2 else p for p, n in zip(peak, a.shape)]
    return [int(shift[1]), int(shift[0])]


def measures(clean, result, mask, ring=None):
    """Automatic numbers on the raw result at working size; a help, not a verdict.
    clean: the sent window without marks; mask: the selection or new area; ring: the red outline."""
    near = dilate(mask, 8)
    keep = ~near
    out = {"kept_mean_abs_diff": None, "shift_px": None, "grey_share": None, "red_share": None}
    if keep.any():
        out["kept_mean_abs_diff"] = round(float(np.abs(result[keep].astype(int) - clean[keep]).mean()), 3)
    out["shift_px"] = phase_shift(clean, result, keep)
    grey = (np.abs(result[mask].astype(int) - 128) <= 6).all(axis=1)
    out["grey_share"] = round(float(grey.mean()), 4)
    if ring is not None and ring.any():
        def red(image):
            pixels = image[ring].astype(int)
            return (pixels[:, 0] > 170) & (pixels[:, 1] < 90) & (pixels[:, 2] < 90)
        out["red_share"] = round(float((red(result) & ~red(clean)).mean()), 4)
    return out


def seam_crops(image_size, mask=None, canvas=None, size=480):
    """Named 100% crop boxes on the seam: the outer points of the selection, or the middle of each
    extended edge. Sides on the picture edge have no seam and are skipped."""
    width, height = image_size
    points = []
    if canvas is None:
        x0, y0, x1, y1 = bounding_box(mask)
        column_rows = lambda column: int(np.median(np.flatnonzero(mask[:, column])))
        row_columns = lambda row: int(np.median(np.flatnonzero(mask[row])))
        if x0 > 0:
            points.append(("left", x0, column_rows(x0)))
        if x1 < width:
            points.append(("right", x1, column_rows(x1 - 1)))
        if y0 > 0:
            points.append(("top", row_columns(y0), y0))
        if y1 < height:
            points.append(("bottom", row_columns(y1 - 1), y1))
    else:
        middle_x, middle_y = canvas.left + canvas.pic_w // 2, canvas.top + canvas.pic_h // 2
        if canvas.left:
            points.append(("left", canvas.left, middle_y))
        if canvas.right:
            points.append(("right", canvas.left + canvas.pic_w, middle_y))
        if canvas.top:
            points.append(("top", middle_x, canvas.top))
        if canvas.bottom:
            points.append(("bottom", middle_x, canvas.top + canvas.pic_h))
    crops = []
    for name, x, y in points or [("centre", width // 2, height // 2)]:
        left = max(0, min(x - size // 2, width - size))
        top = max(0, min(y - size // 2, height - size))
        crops.append((name, (left, top, min(width, left + size), min(height, top + size))))
    return crops
