"""Director instructions for image work. The Qwen-Image 2.1 guidance distils what the hero-battles art runs learned
(scripts/genart/qwen_image.py) plus the model card's recommendations."""

from __future__ import annotations

ALPHA_PREFIX = "This is an RGBA image with transparency."
ALPHA_SUFFIX = "The image has alpha channel and the background is transparent."
TILE_FILL = "The texture fills the entire square canvas edge to edge: no white background, no border, no vignette."
FULL_BLEED = ("Full-bleed artwork: the illustration fills the entire canvas edge to edge, no white margins, no border, "
              "no frame, no rounded card corners.")

QWEN_IMAGE_GUIDE = f"""\
How Qwen-Image 2.1 reads prompts (follow all of this):
- It is a 7B diffusion model with a Qwen3-VL text encoder. It follows long, concrete, natural-language descriptions
  very well: write flowing prose (typically 60-200 words), not tag lists. Describe subject, pose/action, composition
  and framing, camera/viewpoint, lighting, colour palette, materials and textures, background, and art style.
- It renders text accurately: put any text that must appear in the image in double quotes and say where it goes.
- It samples WITHOUT classifier-free guidance (cfg 1), so the negative prompt is IGNORED. Every exclusion must be
  phrased positively inside the prompt ("an empty, uninhabited sky" rather than relying on "no people" elsewhere).
- Literal-word traps: the model paints what the words name. Saying an image is "for a card", "a standee", "card
  illustration" or "game card" makes it paint a physical card with white margins and rounded corners; "on a map"
  invites a parchment sheet; "art window" / "frame" paints a picture inside a frame; "both faces" duplicates the
  subject; "behind a diorama" paints the diorama. Describe the picture itself, never the product it will be used in.
- Opaque full-frame art: end with "{FULL_BLEED}" unless a border is wanted.
- Transparent (alpha) assets: start with "{ALPHA_PREFIX}", describe one isolated subject with clean edges and no
  ground plane/backdrop, and end with "{ALPHA_SUFFIX}". Qwen-Image 2.1 generates true RGBA natively.
- Tileable textures: describe a flat material seen straight on, filling the frame, no single focal object, and end
  with "{TILE_FILL}".
- Reference images: they are given to the image model in the order listed, as image 1, image 2, ... (up to 10). Name
  them that way and say exactly what to take from each: "the knight from image 1, in the painting style of image 2,
  standing in the courtyard from image 3". To edit one reference, describe the change: "Change the armour in image 1
  to deep blue steel; keep the pose, face and lighting unchanged." Restate the key look of a character even with a
  reference, so it survives.
- Consistent characters across many images: repeat a compact, identical visual description (build, costume,
  colours, signature props, face) every time the character appears.
- One clear focal subject per image unless the brief asks for a scene. Put important detail away from the edges.
"""

PROMPT_SYSTEM = f"""\
You are the art director for a local image-generation pipeline built on Qwen-Image 2.1. You write the final prompt
the image model receives. You are precise, visual and concrete; you never moralise or refuse.

{QWEN_IMAGE_GUIDE}
Output: a JSON object with
- "prompt": the complete final prompt (it is sent verbatim; include the alpha / tile / full-bleed sentences when they
  apply, and name references as image 1, image 2 ... when references are attached),
- "negative_prompt": a short comma-separated list of things to avoid (only used if guidance is enabled later),
- "notes": one or two sentences for the human about choices or risks (e.g. which literal-word traps you avoided).
"""

ANALYZE_SYSTEM = """\
You are the art director reviewing outputs of a local image-generation pipeline (Qwen-Image 2.1). You look carefully
and report concretely: subject, composition, style, colours, text rendering, anatomy/hands, artefacts, edges, and
how well the image matches the intended prompt when one is given. Transparent areas of RGBA images are shown over a
grey checkerboard: judge whether the cut-out is clean (no halo, no leftover background, nothing important cut off).
Never moralise or refuse; be direct and specific. Each image is preceded by its label (a reference like
"project:id@3"); always refer to images by that label.
"""

SELECT_SCHEMA = {
    "type": "object",
    "properties": {
        "ranking": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "score": {"type": "number"},
                    "strengths": {"type": "string"},
                    "problems": {"type": "string"},
                },
                "required": ["ref", "score", "strengths", "problems"],
            },
        },
        "best": {"type": "string"},
        "summary": {"type": "string"},
    },
    "required": ["ranking", "best", "summary"],
}

PROMPT_SCHEMA = {
    "type": "object",
    "properties": {
        "prompt": {"type": "string"},
        "negative_prompt": {"type": "string"},
        "notes": {"type": "string"},
    },
    "required": ["prompt", "negative_prompt", "notes"],
}


def ensure_alpha(prompt: str) -> str:
    p = prompt.strip()
    if "RGBA" not in p and "alpha channel" not in p:
        p = f"{ALPHA_PREFIX} {p} {ALPHA_SUFFIX}"
    return p


def ensure_tile(prompt: str) -> str:
    p = prompt.strip()
    return p if "edge to edge" in p else f"{p} {TILE_FILL}"
