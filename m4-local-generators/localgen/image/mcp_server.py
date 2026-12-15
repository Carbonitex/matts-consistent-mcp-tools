"""stdio MCP server: local image generation (Qwen-Image 2.1 base / turbo) with a local director LLM.

Register globally:  claude mcp add -s user image-gen -- /path/to/m4-local-generators/.venv/bin/localgen-image-mcp
"""

from __future__ import annotations

from typing import Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import BaseModel, Field

from .. import config
from ..mcp_common import call, clean, dumps, project_of, register_common, thumbnails, wait_job

INSTRUCTIONS = """\
Local image generation on this Mac: Qwen-Image 2.1 (models: base = best quality ~3-4 min/image, turbo = 8-step
drafts ~45 s/image) plus a local vision "director" LLM that writes prompts and
analyzes images. Everything runs locally; a shared background daemon owns the models, so jobs survive the session.

Library: images are stored by (project, id) with numbered versions. Re-running generate_images on an id adds v2, v3,
... (count=N adds N candidates at once). project defaults to the current repo's folder name.
References are strings: "hero.rampart" (selected version, else latest), "hero.rampart@3", "otherproject:id@2", or an
absolute file path.

Typical loop: (add_images for any reference art) -> generate_prompts (director writes the Qwen prompt from a brief,
seeing reference images) -> generate_images (count=3, model="turbo" for drafts) -> view_images / analyze_images
mode="select" with all_versions=true (director ranks candidates; apply_selection marks the winner) ->
generate_prompts with feedback to refine -> generate_images model="base" for the final -> export_images to copy the
chosen version into a project (resize / webp).
Alpha: set alpha=true (true RGBA output; the RGBA phrasing is added to the prompt automatically). tileable=true makes
seamless textures. width/height are the delivered size; rendering happens at <= ~1 MP (short side >= 768) and is resized to fit.
Browse everything visually with open_gallery (localhost page); download_images saves picks to
~/Downloads.
Long jobs return a job_id if they outlast wait_seconds: use get_job(job_id, wait_seconds=...) to keep waiting.
"""

# base, turbo, plus any extra_image_models from config.json.
ImageModel = Literal[tuple(config.IMAGE_MODELS)]

mcp = MCPServer("image-gen", instructions=INSTRUCTIONS)
register_common(mcp, "image")


class AddImageItem(BaseModel):
    id: str = Field(description="Asset id to add the file under (new id, or a new version of an existing one)")
    path: str = Field(description="Absolute path of the image file to copy into the library")
    description: str | None = Field(None, description="Optional description stored with this version")
    brief: str | None = Field(None, description="Optional brief / what this image is for")
    tags: list[str] | None = None
    select: bool | None = Field(None, description="Mark this version as the selected one")


class PromptItem(BaseModel):
    id: str = Field(description="Asset id the prompt is for (created if new)")
    brief: str | None = Field(None, description="What the image should be. Required for a new id; for an existing "
                                                "id it replaces the stored brief")
    references: list[str] | None = Field(None, description="Reference images the image model will receive as "
                                                           "image 1, image 2 ... (refs or absolute paths, max 10). "
                                                           "Stored on the asset for generate_images")
    alpha: bool | None = Field(None, description="Transparent background (RGBA)")
    tileable: bool | None = Field(None, description="Seamless tileable texture")
    width: int | None = Field(None, description="Delivered width in px")
    height: int | None = Field(None, description="Delivered height in px")
    feedback: str | None = Field(None, description="What to fix in the current prompt/output (revises the stored "
                                                   "prompt; the director also sees the latest version)")
    show_latest: bool | None = Field(None, description="Show the director the latest generated version for critique")


class GenerateItem(BaseModel):
    id: str = Field(description="Asset id (uses its stored prompt/spec unless overridden here)")
    prompt: str | None = Field(None, description="Prompt override (saved as the asset's prompt)")
    references: list[str] | None = Field(None, description="Condition/reference images (edit or compose), refs or "
                                                           "paths, max 10; named image 1, image 2 ... in the prompt")
    count: int | None = Field(None, description="Number of candidate versions to generate (default 1)")
    model: ImageModel | None = None
    seed: int | None = Field(None, description="Base seed (candidate k uses seed+k); random if omitted")
    alpha: bool | None = None
    tileable: bool | None = None
    width: int | None = Field(None, description="Delivered width (render is resized/cropped to fit)")
    height: int | None = None
    render_width: int | None = Field(None, description="Exact render width (overrides the automatic <= 1 MP size)")
    render_height: int | None = None
    max_megapixels: float | None = Field(None, description="Render size cap in megapixels (default 1.0; 1.5-2.0 is sharper but ~2-3x slower per step)")
    negative_prompt: str | None = Field(None, description="Only used when cfg > 1")
    steps: int | None = Field(None, description="Denoising steps (base default 40; turbo is fixed at 8)")
    cfg: float | None = Field(None, description="true_cfg_scale (default 1.0 = no guidance, recommended)")
    select: bool | None = Field(None, description="Mark the new version as selected")


class UpdateItem(BaseModel):
    id: str
    prompt: str | None = Field(None, description="Set the prompt manually")
    negative_prompt: str | None = None
    brief: str | None = None
    references: list[str] | None = None
    alpha: bool | None = None
    tileable: bool | None = None
    width: int | None = None
    height: int | None = None
    model: ImageModel | None = None
    tags: list[str] | None = None
    notes: str | None = None
    selected_version: int | None = Field(None, description="Version to mark as selected (0 clears)")


class ExportItem(BaseModel):
    ref: str = Field(description="Image ref to export, e.g. hero.rampart or hero.rampart@3")
    dest: str = Field(description="Destination file path (.png/.webp/.jpg) or a directory ending in /")
    width: int | None = Field(None, description="Resize (cover + centre crop) to this width")
    height: int | None = None
    quality: int | None = Field(None, description="JPEG/WebP quality (default 90)")
    lossless: bool | None = Field(None, description="Lossless WebP")
    overwrite: bool | None = None


class ImageDefaults(BaseModel):
    model: ImageModel | None = None
    width: int | None = None
    height: int | None = None
    alpha: bool | None = None
    count: int | None = None
    max_megapixels: float | None = None


@mcp.tool(structured_output=False)
async def add_images(items: list[AddImageItem], project: str | None = None, analyze: bool = False,
                     ctx: Context = None) -> str:
    """Manually add image files to the library (copied in as a new version of each id) so they can be referenced in
    prompt writing or as reference/condition images in generation. analyze=true also has the director describe each
    one (stored with the version)."""
    p = project_of(project)
    res = await call("image.add", clean({"project": p, "items": items}))
    if analyze and res.get("added"):
        job = await call("image.analyze", {"project": p, "refs": [a["ref"] for a in res["added"]], "mode": "describe"})
        res["analysis"] = await wait_job(ctx, job, 600)
    return dumps(res)


@mcp.tool(structured_output=False)
async def analyze_images(refs: list[str], mode: Literal["describe", "compare", "select"] = "describe",
                         task: str | None = None, all_versions: bool = False, apply_selection: bool = False,
                         save: bool | None = None, reasoning: bool = False, project: str | None = None,
                         wait_seconds: float = 900, ctx: Context = None) -> str:
    """Have the local director (vision LLM) look at images by ref (id, id@version, project:id@v, or a path).
    mode=describe: a separate detailed description/critique of each image (saved on the version by default).
    mode=compare: one free-text comparison of all images. mode=select: ranks the images (score, strengths, problems)
    and names the best; apply_selection=true marks it as the selected version. all_versions=true expands a bare id to
    every version (pick the best of a candidate batch). task: custom instruction/question, e.g. "which one reads best
    as a small icon?". The director is told each image's recorded prompt so it can judge prompt adherence.
    reasoning=true enables the model's thinking (slower, more careful)."""
    job = await call("image.analyze", clean({
        "project": project_of(project), "refs": refs, "mode": mode, "task": task, "all_versions": all_versions,
        "apply_selection": apply_selection, "save": save, "reasoning": reasoning}))
    return dumps(await wait_job(ctx, job, wait_seconds))


@mcp.tool(structured_output=False)
async def generate_prompts(items: list[PromptItem], context: str | None = None, context_files: list[str] | None = None,
                           instructions: str | None = None, save: bool = True, reasoning: bool = False,
                           project: str | None = None, wait_seconds: float = 900, ctx: Context = None) -> str:
    """The director writes a Qwen-Image 2.1 prompt per id from a brief, looking at any reference images (which the
    image model will also receive as image 1, image 2 ...) and honouring alpha / tileable / size requirements. It knows
    Qwen-Image's quirks (no negative prompt at cfg 1, literal-word traps, RGBA phrasing). The project style guide
    (configure_project) is always included; context / context_files add more (e.g. a style guide or character bible
    path). feedback revises an existing prompt, with the director seeing the latest output. Saved to the asset by
    default (generate_images then uses it)."""
    job = await call("image.prompts", clean({
        "project": project_of(project), "items": items, "context": context, "context_files": context_files,
        "instructions": instructions, "save": save, "reasoning": reasoning}))
    return dumps(await wait_job(ctx, job, wait_seconds))


@mcp.tool(structured_output=False)
async def generate_images(items: list[GenerateItem], model: ImageModel | None = None,
                          count: int | None = None, seed: int | None = None, max_megapixels: float | None = None,
                          project: str | None = None, wait_seconds: float = 600, show_results: bool = True,
                          ctx: Context = None) -> list:
    """Generate images for a batch of ids with Qwen-Image 2.1. Each run appends new versions (v2, v3, ...); count=N
    makes N candidates per id with seeds seed, seed+1, .... Uses each id's stored prompt/spec (from generate_prompts or
    update_images) unless overridden per item. references = condition images for editing / composition (a ref to an
    earlier version edits it). model: base (default, 40 steps), turbo (8 steps, fast drafts). Returns when
    done or after wait_seconds with a job_id (keep waiting with get_job). show_results attaches thumbnails."""
    job = await call("image.generate", clean({
        "project": project_of(project), "items": items, "model": model, "count": count, "seed": seed,
        "max_megapixels": max_megapixels}))
    job = await wait_job(ctx, job, wait_seconds)
    out: list = [dumps(job)]
    if show_results and job.get("status") == "done":
        refs = [r["ref"] for r in (job.get("result") or {}).get("images", []) if "error" not in r][:12]
        out += await thumbnails(refs, project_of(project), 512)
    return out


@mcp.tool(structured_output=False)
async def remove_images(refs: list[str], project: str | None = None) -> str:
    """Remove images: a bare id removes the asset and all its versions; id@N removes just that version. They go to
    the trash (manage_trash restores or purges), and version numbers are never reused."""
    return dumps(await call("image.remove", {"project": project_of(project), "refs": refs}))


@mcp.tool(structured_output=False)
async def list_images(prefix: str | None = None, tag: str | None = None, all_projects: bool = False,
                      limit: int = 200, project: str | None = None) -> str:
    """List image assets in the project (or all projects): versions, selected version, prompt snippet, spec."""
    return dumps(await call("image.list", clean({"project": project_of(project), "prefix": prefix, "tag": tag,
                                                 "all_projects": all_projects, "limit": limit})))


@mcp.tool(structured_output=False)
async def view_images(refs: list[str], show_images: bool = True, max_side: int = 768, history: bool = False,
                      project: str | None = None) -> list:
    """Show images inline plus their metadata (prompt, spec, versions, analysis, generation params). A bare id shows
    its selected/latest version; use id@N for others. history=true includes the prompt history."""
    res = await call("image.get", {"project": project_of(project), "refs": refs, "history": history})
    out: list = [dumps(res)]
    if show_images:
        out += await thumbnails(refs[:16], project_of(project), max_side)
    return out


@mcp.tool(structured_output=False)
async def update_images(items: list[UpdateItem], project: str | None = None) -> str:
    """Create or edit assets without generating: set a prompt by hand, brief, references, size, alpha, tileable,
    preferred model, tags, notes, or the selected version."""
    return dumps(await call("image.update", clean({"project": project_of(project), "items": items})))


@mcp.tool(structured_output=False)
async def export_images(items: list[ExportItem], overwrite: bool = False, project: str | None = None) -> str:
    """Copy chosen versions out of the library into a project (format from the extension: png / webp / jpg),
    optionally resized with cover + centre-crop. Refuses to overwrite existing files unless overwrite=true."""
    return dumps(await call("image.export", clean({"project": project_of(project), "items": items,
                                                   "overwrite": overwrite})))


@mcp.tool(structured_output=False)
async def download_images(refs: list[str], dest_dir: str = "~/Downloads",
                          format: Literal["png", "webp", "jpg"] | None = None, reveal: bool = False,
                          project: str | None = None) -> str:
    """Download images to a folder (default ~/Downloads) as <project>_<id>_v<N>.<ext>. Never overwrites (adds -1, -2
    ...). format converts; reveal=true shows the file in Finder. For copying into a repo at an exact path with
    resizing, use export_images instead."""
    return dumps(await call("image.download", clean({"project": project_of(project), "refs": refs,
                                                     "dest_dir": dest_dir, "format": format, "reveal": reveal})))


@mcp.tool(structured_output=False)
async def configure_project(style_guide: str | None = None, style_guide_file: str | None = None,
                            defaults: ImageDefaults | None = None, replace_defaults: bool = False,
                            project: str | None = None) -> str:
    """Set a project's style guide (text, or a file such as assets/STYLE_GUIDE.md) that the director always follows
    when writing prompts, and default generation settings (model, width, height, alpha, count, max_megapixels).
    Call with no arguments to see the current settings."""
    return dumps(await call("image.configure_project", clean({
        "project": project_of(project), "style_guide": style_guide, "style_guide_file": style_guide_file,
        "defaults": defaults, "replace_defaults": replace_defaults})))


@mcp.tool(structured_output=False)
async def list_models() -> str:
    """Image models (base / turbo) and whether their weights are downloaded."""
    return dumps(await call("image.models"))


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
