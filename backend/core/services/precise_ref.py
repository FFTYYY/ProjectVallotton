"""
NovelAI Diffusion V5 Precise Reference orchestration.

The user never chooses low-level reference modes (character, character_mainoutfit,
costume, style) or 0..5.0 strength sliders. They attach at most one reference
picture to a library entry (a character sheet, a costume variant, or a style /
scene setting) and flip a single per-conversation toggle.

This module turns the turn's exposed entries and assembled character prompts
into the exact `director_reference_*` payload NovelAI V5 expects, applying the
empirical rules verified against the live V5 API:

  * Single character with sheet + no costume ref -> `character_mainoutfit` @ 1.0
  * Single character with sheet + costume variant ref -> `character` @ 1.0
    and `costume` @ 1.5
  * OC with sheet + unreferenced character (e.g. anime IP) -> `character` @ 0.8
    (Prefer same outfit OFF so the OC's outfit does not bleed onto the IP)
  * Two OCs with sheets -> auto-stitched side-by-side into one 1216x832 white
    composite sheet (same separation quality, half the Anlas surcharge: 5 vs 10)
    with balanced horizontal coordinates if the drawing model left coords unset
  * Style setting ref -> `style` @ 2.0
  * Scene setting ref -> `style` @ 1.3 (and fresh seed so an old silhouette
    does not ghost into the new pose/character)
  * Low quality tier (V4.5) -> skipped cleanly with a note (V4.5 does not
    support `costume` or V5's 1MP bucketed precise reference format)
"""

from __future__ import annotations

import base64
import io
import logging
import uuid

from PIL import Image, ImageOps

from core import ui_text
from core.models import ReferenceImage

log = logging.getLogger(__name__)

MAX_PRECISE_REFS = 3
ANLAS_PER_REF = 5

VALID_MODES = frozenset({
    "character_mainoutfit",
    "character",
    "costume",
    "style",
    "character&style",
    "character&style_anyoutfit",
})

STYLE_CATEGORIES = frozenset({"画风", "style"})
SCENE_CATEGORIES = frozenset({"场景", "scene", "背景", "background"})


def clean_mode(raw: object, default: str = "character_mainoutfit") -> str:
    mode = str(raw or "").strip()
    return mode if mode in VALID_MODES else default


def default_strength_for(mode: str) -> float:
    if mode == "style":
        return 2.0
    if mode == "costume":
        return 1.5
    return 1.0


def clean_strength(raw: object, mode: str) -> float:
    if raw is None or raw == "":
        return default_strength_for(mode)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default_strength_for(mode)
    return max(min(val, 5.0), -5.0)


def direct_ref_descriptor(
    ref: ReferenceImage,
    *,
    mode: object = None,
    strength: object = None,
    label: str = "",
) -> dict:
    """Build a stored `precise_refs` entry from an explicit ReferenceImage."""
    m = clean_mode(mode)
    s = clean_strength(strength, m)
    kind = "costume" if m == "costume" else "style" if m == "style" else "character"
    rid = str(ref.id)
    return {
        "ref_image_id": rid,
        "composite": False,
        "mode": m,
        "strength": s,
        "kind": kind,
        "label": label or f"ref-{rid[:6]}",
        "thumb_url": _thumb_url(rid),
    }

#: NovelAI V5 1MP reference buckets (all multiples of 64, ~1M pixels, no black bars).
V5_BUCKETS: tuple[tuple[int, int], ...] = (
    (1024, 1024),
    (832, 1216),
    (1216, 832),
    (896, 1152),
    (1152, 896),
    (768, 1344),
    (1344, 768),
)


def bucket_for(width: int, height: int) -> tuple[int, int]:
    """Closest V5 1MP aspect-ratio bucket for an image of (width, height)."""
    if width <= 0 or height <= 0:
        return (1024, 1024)
    ratio = width / height
    return min(V5_BUCKETS, key=lambda b: abs((b[0] / b[1]) - ratio))


def _open_rgb_on_white(raw: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(raw))
    img.load()
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return img.convert("RGB")


def prepare_reference_png(raw: bytes) -> bytes:
    """Resize/crop an uploaded reference image into the nearest V5 1MP bucket PNG."""
    img = _open_rgb_on_white(raw)
    target = bucket_for(img.width, img.height)
    fitted = ImageOps.fit(img, target, method=Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    fitted.save(buf, format="PNG")
    return buf.getvalue()


def stitch_two_characters_png(raw_a: bytes, raw_b: bytes) -> bytes:
    """
    Place two character sheets side-by-side on a single 1216x832 white canvas.

    Measured on NovelAI V5: pairing two clean sheets horizontally into one
    landscape reference gives separation comparable to sending two separate
    character references while halving the surcharge (5 Anlas instead of 10).
    """
    canvas = Image.new("RGB", (1216, 832), (255, 255, 255))
    half_w, full_h = 608, 832
    pad = 12
    box = (half_w - pad * 2, full_h - pad * 2)
    for idx, raw in enumerate((raw_a, raw_b)):
        img = _open_rgb_on_white(raw)
        contained = ImageOps.contain(img, box, method=Image.Resampling.LANCZOS)
        ox = idx * half_w + (half_w - contained.width) // 2
        oy = (full_h - contained.height) // 2
        canvas.paste(contained, (ox, oy))
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def _thumb_url(ref_id: str) -> str:
    return f"/api/ref-images/{ref_id}/thumb"


def plan_references(
    exposed: list[dict],
    assembly: list[dict],
    character_prompts: list[dict],
    *,
    tier: str,
    enabled: bool,
) -> tuple[list[dict], list[str], bool]:
    """
    Decide which library reference images NovelAI V5 should receive for this picture.

    Returns `(refs, notes, reset_seed)`:
      * `refs` is persisted inside `nai_prompts["precise_refs"]` for redraws and
        the inspector (no raw image bytes, only ids + mode + strength + labels).
      * `notes` lists human-readable notices for the inspector (e.g. skipped on V4.5).
      * `reset_seed` is True when a scene reference asks for a fresh seed so a
        previous turn's silhouette does not blend into the new composition.
    """
    if not enabled:
        return [], [], False

    used_keys = {str(r.get("key") or "") for r in (assembly or []) if r.get("used")}

    char_entries: dict[str, dict] = {}
    variants_by_char: dict[str, list[dict]] = {}
    used_settings: list[dict] = []
    for e in exposed or []:
        kind = e.get("kind")
        key = str(e.get("key") or "")
        if kind == "character":
            char_entries[key] = e
        elif kind == "variant":
            if key in used_keys and e.get("ref_image_id"):
                owner = str(e.get("character") or "")
                variants_by_char.setdefault(owner, []).append(e)
        elif kind == "setting":
            if key in used_keys and e.get("ref_image_id"):
                used_settings.append(e)

    # Characters actually drawn in this picture, in prompt order.
    in_frame_keys = [str(c.get("key") or "") for c in (character_prompts or []) if c.get("key")]
    reft_chars = [
        char_entries[k]
        for k in in_frame_keys
        if k in char_entries and char_entries[k].get("ref_image_id")
    ]
    unreft_count = sum(
        1 for k in in_frame_keys
        if k not in char_entries or not char_entries[k].get("ref_image_id")
    )

    has_any_candidate = bool(
        reft_chars
        or any(variants_by_char.get(k) for k in in_frame_keys)
        or used_settings
    )
    if not has_any_candidate:
        return [], [], False

    if tier == "low":
        return [], [ui_text.PRECISE_REF_SKIPPED_LOW_QUALITY], False

    planned: list[dict] = []
    reset_seed = False

    # ---- 1. Characters and costumes ----------------------------------------
    if len(reft_chars) == 1 and unreft_count == 0:
        ch = reft_chars[0]
        costume_variants = variants_by_char.get(ch["key"]) or []
        if costume_variants:
            planned.append({
                "ref_image_id": ch["ref_image_id"],
                "composite": False,
                "mode": "character",
                "strength": 1.0,
                "kind": "character",
                "label": ch["key"],
                "thumb_url": _thumb_url(ch["ref_image_id"]),
            })
            v = costume_variants[0]
            planned.append({
                "ref_image_id": v["ref_image_id"],
                "composite": False,
                "mode": "costume",
                "strength": 1.5,
                "kind": "costume",
                "label": v["key"],
                "thumb_url": _thumb_url(v["ref_image_id"]),
            })
        else:
            planned.append({
                "ref_image_id": ch["ref_image_id"],
                "composite": False,
                "mode": "character_mainoutfit",
                "strength": 1.0,
                "kind": "character",
                "label": ch["key"],
                "thumb_url": _thumb_url(ch["ref_image_id"]),
            })
    elif len(reft_chars) == 1 and unreft_count > 0:
        # OC + IP / unreferenced character: Prefer same outfit OFF at 0.8 so the
        # OC's uniform does not bleed onto the other character.
        ch = reft_chars[0]
        planned.append({
            "ref_image_id": ch["ref_image_id"],
            "composite": False,
            "mode": "character",
            "strength": 0.8,
            "kind": "character",
            "label": ch["key"],
            "thumb_url": _thumb_url(ch["ref_image_id"]),
        })
    elif len(reft_chars) == 2:
        # Two OCs: horizontal composite sheet (1 ref slot = 5 Anlas).
        a, b = reft_chars[0], reft_chars[1]
        mode = "character_mainoutfit" if unreft_count == 0 else "character"
        strength = 1.0 if unreft_count == 0 else 0.85
        planned.append({
            "ref_image_ids": [a["ref_image_id"], b["ref_image_id"]],
            "composite": True,
            "mode": mode,
            "strength": strength,
            "kind": "character",
            "label": f"{a['key']} + {b['key']}",
            "thumb_urls": [_thumb_url(a["ref_image_id"]), _thumb_url(b["ref_image_id"])],
        })
    elif len(reft_chars) >= 3:
        for ch in reft_chars[:2]:
            planned.append({
                "ref_image_id": ch["ref_image_id"],
                "composite": False,
                "mode": "character",
                "strength": 0.85,
                "kind": "character",
                "label": ch["key"],
                "thumb_url": _thumb_url(ch["ref_image_id"]),
            })
    elif len(reft_chars) == 0 and len(in_frame_keys) == 1:
        # Single character without a face sheet, but their outfit variant has a ref.
        costume_variants = variants_by_char.get(in_frame_keys[0]) or []
        if costume_variants:
            v = costume_variants[0]
            planned.append({
                "ref_image_id": v["ref_image_id"],
                "composite": False,
                "mode": "costume",
                "strength": 1.5,
                "kind": "costume",
                "label": v["key"],
                "thumb_url": _thumb_url(v["ref_image_id"]),
            })

    # ---- 2. Style & scene settings -----------------------------------------
    style_settings = [
        s for s in used_settings
        if str(s.get("category") or "").strip().lower() in STYLE_CATEGORIES
    ]
    scene_settings = [
        s for s in used_settings
        if str(s.get("category") or "").strip().lower() in SCENE_CATEGORIES
    ]
    other_settings = [
        s for s in used_settings
        if s not in style_settings and s not in scene_settings
    ]

    if style_settings and len(planned) < MAX_PRECISE_REFS:
        s = style_settings[0]
        planned.append({
            "ref_image_id": s["ref_image_id"],
            "composite": False,
            "mode": "style",
            "strength": 2.0,
            "kind": "style",
            "label": s["key"],
            "thumb_url": _thumb_url(s["ref_image_id"]),
        })

    if scene_settings and len(planned) < MAX_PRECISE_REFS:
        s = scene_settings[0]
        planned.append({
            "ref_image_id": s["ref_image_id"],
            "composite": False,
            "mode": "style",
            "strength": 1.3,
            "kind": "scene",
            "label": s["key"],
            "thumb_url": _thumb_url(s["ref_image_id"]),
        })
        reset_seed = True

    if not style_settings and not scene_settings and other_settings and len(planned) < MAX_PRECISE_REFS:
        s = other_settings[0]
        planned.append({
            "ref_image_id": s["ref_image_id"],
            "composite": False,
            "mode": "style",
            "strength": 1.5,
            "kind": "style",
            "label": s["key"],
            "thumb_url": _thumb_url(s["ref_image_id"]),
        })

    return planned[:MAX_PRECISE_REFS], [], reset_seed


def ensure_multi_char_coords(character_prompts: list[dict], refs: list[dict]) -> list[dict]:
    """
    When 2+ characters share the frame alongside character references and the
    drawing model left every character's coordinates blank, assign balanced
    horizontal centres so NovelAI turns `use_coords=True` on and keeps them
    separated.
    """
    if len(character_prompts) < 2 or not any(r.get("kind") == "character" for r in refs):
        return character_prompts
    if any(c.get("center_x") is not None and c.get("center_y") is not None for c in character_prompts):
        return character_prompts
    n = len(character_prompts)
    if n == 2:
        xs = [0.28, 0.72]
    else:
        xs = [round(0.2 + 0.6 * i / (n - 1), 2) for i in range(n)]
    return [{**c, "center_x": x, "center_y": 0.5} for c, x in zip(character_prompts, xs)]


def _read_ref_bytes(ref_id: str) -> bytes | None:
    try:
        rid = uuid.UUID(str(ref_id))
    except ValueError:
        return None
    row = ReferenceImage.objects.filter(id=rid).first()
    if not row or not row.file:
        return None
    try:
        with row.file.open("rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def resolve_for_novelai(refs: list[dict] | None) -> tuple[list[dict], bool]:
    """
    Turn stored `nai_prompts["precise_refs"]` descriptors into base64 PNG items
    ready for `novelai._build_payload`. Returns `(resolved, had_missing)`.
    """
    if not refs:
        return [], False
    resolved: list[dict] = []
    had_missing = False
    for item in refs:
        if not isinstance(item, dict):
            continue
        mode = str(item.get("mode") or "character")
        try:
            strength = float(item.get("strength", 1.0))
        except (TypeError, ValueError):
            strength = 1.0
        try:
            if item.get("composite"):
                ids = item.get("ref_image_ids") or []
                if len(ids) != 2:
                    had_missing = True
                    continue
                raw_a = _read_ref_bytes(ids[0])
                raw_b = _read_ref_bytes(ids[1])
                if raw_a is None or raw_b is None:
                    had_missing = True
                    continue
                png = stitch_two_characters_png(raw_a, raw_b)
            else:
                raw = _read_ref_bytes(str(item.get("ref_image_id") or ""))
                if raw is None:
                    had_missing = True
                    continue
                png = prepare_reference_png(raw)
        except Exception as exc:  # noqa: BLE001 — bad ref image must not crash the turn
            log.warning("could not prepare precise reference %s: %s", item.get("label"), exc)
            had_missing = True
            continue
        resolved.append({
            "image_b64": base64.b64encode(png).decode("ascii"),
            "mode": mode,
            "strength": strength,
        })
    return resolved, had_missing
