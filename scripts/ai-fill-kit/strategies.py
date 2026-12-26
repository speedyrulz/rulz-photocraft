"""What is sent to the model for each strategy. The words here are the thing under test."""

import base64
import hashlib
import io
import json
from types import SimpleNamespace

import numpy as np
from PIL import Image

import imaging
from common import KitError, files_by_id, lora_names

# The outpaint LoRA's trained instruction; do not reword.
BORDER_PROMPT = ("Outpaint the image: replace the solid gray areas with a seamless continuation of the scene, "
                 "keeping the existing picture unchanged.")
HOLE_PROMPT = ("Fill the solid gray area with a seamless continuation of the surrounding scene. "
               "Keep everything else unchanged.")
OUTLINE_REMOVE_PROMPT = "Remove the object inside the red outline and restore what is behind it."

# The 8-step schedule Turbo was trained with; the engine's own default is wrong for it.
SIGMAS = [1.0, 0.978453, 0.95418, 0.926626, 0.89508, 0.845148, 0.704534, 0.414568, 0.0]

STRATEGIES = {
    "remove": ["hole", "hole-lora", "outline", "latent-mask", "outline-lora"],
    "add": ["outline", "two-refs", "latent-mask"],
    "replace": ["outline", "two-refs", "latent-mask"],
    "expand-side": ["border", "border-plain"],
    "expand-all": ["border", "border-plain"],
}
LORA = {"hole-lora": ("lora-outpaint", 1.0), "border": ("lora-outpaint", 1.0), "outline-lora": ("lora-remove", 0.7)}


def is_expand(group):
    return group.startswith("expand")


def check_strategy(group, name):
    if name not in STRATEGIES[group]:
        raise KitError(f"Strategy {name!r} is not for group {group!r}. Choose from: {', '.join(STRATEGIES[group])}.")


def _sentence(text):
    text = text.strip()
    return text if not text or text[-1] in ".!?" else text + "."


def prompt_for(group, strategy, case):
    ask = (case.get("prompt") or "").strip().rstrip(".")
    scene = (case.get("scene") or "").strip()
    if group in ("add", "replace") and not ask:
        raise KitError(f"Case {case['id']}: {group} needs a prompt.")
    if strategy in ("border", "border-plain"):
        return BORDER_PROMPT + (f" Scene: {_sentence(scene)}" if scene else "")
    if strategy == "hole-lora":
        return BORDER_PROMPT
    if strategy == "hole":
        return HOLE_PROMPT
    if strategy == "outline-lora":
        return OUTLINE_REMOVE_PROMPT
    if strategy == "outline":
        if group == "remove":
            return OUTLINE_REMOVE_PROMPT
        verb = "add this" if group == "add" else "replace the content with"
        return (f"Inside the red outline, {verb}: {ask}. The area to edit is outlined in red. "
                "Remove the red outline as well.")
    if strategy == "two-refs":
        verb = "add this" if group == "add" else "replace what is there with"
        return (f"Edit the first image. In the area shown in white in the second image, {verb}: {ask}. "
                "The white area of the second image marks where to change the first image. "
                "Keep everything else in the first image unchanged.")
    if strategy == "latent-mask":
        if group == "remove":
            return "A photograph of the surrounding scene, continuing seamlessly, with nothing in the middle."
        return f"A photograph with {ask}."
    raise KitError(f"Unknown strategy {strategy!r}.")


def build(case, picture, strategy, megapixels):
    """Everything about one request: window, sent images, prompt, masks. `picture` is an array."""
    group = case["group"]
    check_strategy(group, strategy)
    height, width = picture.shape[:2]
    target = int(megapixels * imaging.MEGAPIXEL)
    canvas = mask = None
    try:
        if is_expand(group):
            canvas = imaging.expand_canvas(width, height, case["extend"])
            window = imaging.expand_frame(canvas, target)
            clean, out_mask = imaging.expand_window_image(picture, canvas, window)
        else:
            mask = imaging.selection_mask(case["selection"], width, height)
            window = imaging.frame(width, height, imaging.bounding_box(mask), target)
            clean, out_mask = imaging.window_image(picture, window), imaging.window_mask(mask, window)
    except ValueError as error:
        raise KitError(f"Case {case['id']}: {error}") from error

    ring = None
    images = {}
    if strategy in ("border", "border-plain"):
        images["ref_images"] = [clean]
    elif strategy in ("hole", "hole-lora"):
        images["ref_images"] = [imaging.mark_hole(clean, out_mask)]
    elif strategy in ("outline", "outline-lora"):
        ring = imaging.outline_ring(out_mask)
        images["ref_images"] = [imaging.mark_outline(clean, out_mask)]
    elif strategy == "two-refs":
        white = np.repeat((out_mask * 255).astype(np.uint8)[..., None], 3, axis=2)
        images["ref_images"] = [clean, white]
    elif strategy == "latent-mask":
        images["init_image"] = clean
        images["mask_image"] = (out_mask * 255).astype(np.uint8)  # 8-bit grey
    return SimpleNamespace(case=case, group=group, strategy=strategy, window=window, canvas=canvas, mask=mask,
                           clean=clean, out_mask=out_mask, ring=ring, images=images,
                           prompt=prompt_for(group, strategy, case), lora=LORA.get(strategy), picture=picture)


def png_base64(array):
    buffer = io.BytesIO()
    Image.fromarray(array).save(buffer, "PNG", compress_level=1)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def request_body(job, seed):
    """The img_gen request without image data."""
    body = {
        "prompt": job.prompt,
        "width": job.window.out_w,
        "height": job.window.out_h,
        "seed": seed,
        "batch_count": 1,
        "embed_image_metadata": False,
        "output_format": "png",
        "sample_params": {"sample_method": "euler", "sample_steps": 8, "custom_sigmas": SIGMAS,
                          "guidance": {"txt_cfg": 1.0}},
        "lora": [{"path": lora_names()[job.lora[0]], "multiplier": job.lora[1]}] if job.lora else [],
    }
    if job.strategy == "latent-mask":
        body["strength"] = 1.0
    return body


def used_files(job, vae):
    """{files.json id: sha256} of the model files a request uses."""
    files = files_by_id()
    names = ["model", "text-encoder", "vision", vae] + ([job.lora[0]] if job.lora else [])
    return {name: files[name]["sha256"] for name in names}


def fingerprint(job, vae):
    """Hash of everything that decides the result except the seed and the run settings: the sent images,
    the request, the engine revision and the model files."""
    body = request_body(job, 0)
    del body["seed"]
    digest = hashlib.sha256(json.dumps([body, used_files(job, vae), files_by_id()["engine"]["revision"]],
                                       sort_keys=True).encode())
    for key, value in sorted(job.images.items()):
        for array in value if key == "ref_images" else [value]:
            digest.update(f"{key} {array.shape}".encode())
            digest.update(array.tobytes())
    return digest.hexdigest()


def with_images(body, job):
    full = dict(body)
    for key, value in job.images.items():
        full[key] = [png_base64(v) for v in value] if key == "ref_images" else png_base64(value)
    return full


def paste_back(job, result):
    if job.canvas:
        return imaging.paste_expand(job.picture, job.canvas, job.window, result)
    return imaging.paste_fill(job.picture, job.mask, job.window, result)
