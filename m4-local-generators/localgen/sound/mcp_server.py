"""stdio MCP server: local sound generation with Stable Audio 3 (ui / sfx / ambience, default), the MOSS models
(VoiceGenerator, TTS-v1.5; SoundEffect-v2 as the legacy sfx option) and the local director LLM.

Register globally:  claude mcp add -s user moss-audio -- /path/to/m4-local-generators/.venv/bin/localgen-sound-mcp
"""

from __future__ import annotations

from typing import Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import BaseModel, Field

from ..mcp_common import call, clean, dumps, project_of, register_common, wait_job

Kind = Literal["ui", "sfx", "ambience", "voice", "line", "effort"]
SfxModel = Literal["sa3-small", "sa3-medium", "moss"]

INSTRUCTIONS = """\
Local sound generation on this Mac, plus a local "director" LLM that writes prompts.
Kinds: ui / sfx / ambience -> Stable Audio 3 by default (model="sa3-small" for ui/sfx, "sa3-medium" for ambience;
8 steps, CFG 1, ~1-2 s per take; ambience is crossfaded into a loop). Captions are short concrete sound-design
phrases ("Tank cannon firing a single shot, sharp loud crack and deep boom, close, dry, one-shot"); the negative
prompt only acts when cfg > 1. Variations: init_ref="id@3" + variation_strength 0.4-0.6 re-renders an approved take
with SA3 Medium audio-to-audio. model="moss" opts into the legacy MOSS-SoundEffect-v2 (CFG 4 + negative prompt).
SA3 output licence: Stability AI Community License (outputs owned by the user; commercial use needs a free
registration, Enterprise licence over $1M revenue), recorded on every take.
voice -> MOSS-VoiceGenerator designs a voice from a voice_brief and reads an audition text; line / effort -> spoken
lines or wordless efforts, either cloned from a chosen voice take with MOSS-TTS-v1.5 (set voice_ref) or voiced by
VoiceGenerator from voice_brief + instruction. Every take is trimmed, faded, loudness-normalised and auto-checked
(silent / clipped / length; speech is transcribed and WER-checked).

Library: sounds are stored by (project, id) with numbered versions; each generate_sounds run adds count new takes
(default 4 for sfx kinds, 3 for voices). project defaults to the current repo's folder name. Refs: "id" (selected,
else latest), "id@3", "project:id@3", or an absolute path.

Voice workflow: generate_prompts kind=voice (brief) -> generate_sounds (auditions) -> play_sounds / analyze_sounds
mode=select -> update_sounds to set the winner as selected -> lines/efforts with voice_ref="voice.id@N" ->
generate_sounds -> export_sounds (ogg/opus) into the project. The director cannot hear: its selection is based on
measurements and transcripts, so listen before shipping (play_sounds plays takes on this Mac's speakers; open_gallery shows a
localhost page with players and download buttons; download_sounds saves to ~/Downloads).
"""

mcp = MCPServer("moss-audio", instructions=INSTRUCTIONS)
register_common(mcp, "sound")


class AddSoundItem(BaseModel):
    id: str
    path: str = Field(description="Absolute path of an audio file (wav/flac/ogg/mp3/m4a/aiff)")
    kind: Kind | None = Field(None, description="What it is (e.g. voice for a reference voice recording)")
    description: str | None = None
    voice_brief: str | None = Field(None, description="For voice references: a description of the voice")
    prompt: str | None = Field(None, description="Transcript (for voice/line) or caption")
    tags: list[str] | None = None
    select: bool | None = None


class SoundPromptItem(BaseModel):
    id: str
    kind: Kind | None = Field(None, description="Required for a new id")
    brief: str | None = Field(None, description="What the sound should be / what the voice or line is for")
    text: str | None = Field(None, description="Exact words to speak (line/voice), kept verbatim")
    seconds: float | None = None
    voice_brief: str | None = None
    voice_ref: str | None = Field(None, description="Chosen voice take that lines/efforts clone from")
    model: SfxModel | None = Field(None, description="ui/sfx/ambience: which model the caption is written for "
                                                     "(default SA3 style; moss = legacy MOSS-SoundEffect style)")
    feedback: str | None = Field(None, description="What to fix in the current prompt")


class SoundGenerateItem(BaseModel):
    id: str
    kind: Kind | None = None
    prompt: str | None = Field(None, description="Caption (ui/sfx/ambience) or words to speak (voice/line/effort)")
    negative_prompt: str | None = Field(None, description="ui/sfx/ambience only (a sensible default is used). SA3 "
                                                          "ignores it at cfg 1 (the default); it acts when cfg > 1")
    seconds: float | None = Field(None, description="Target length (variations default to the init_ref's length)")
    count: int | None = Field(None, description="Takes to generate (default 4 sfx kinds / 3 voices)")
    model: SfxModel | None = Field(None, description="ui/sfx/ambience model: sa3-small (default ui/sfx), sa3-medium "
                                                     "(default ambience and init_ref variations), moss (legacy "
                                                     "MOSS-SoundEffect-v2). Stored on the asset")
    init_ref: str | None = Field(None, description="SA3 audio-to-audio: a take to vary (\"id@3\", \"project:id@3\" or "
                                                   "a path). A new id inherits its kind/caption")
    variation_strength: float | None = Field(None, description="init_ref noise level 0.01-1.0 (default 0.5; 0.4-0.6 "
                                                               "stays close, 1.0 = ignore the reference)")
    inpaint_range: list[float] | None = Field(None, description="With init_ref: [start, end] seconds to regenerate, "
                                                                "keeping the rest (rated worse than variations)")
    seed: int | None = None
    voice_brief: str | None = None
    instruction: str | None = Field(None, description="Delivery direction for line/effort (VoiceGenerator engine)")
    voice_ref: str | None = None
    engine: Literal["tts", "voicegen"] | None = Field(None, description="line/effort: tts clones voice_ref (default "
                                                                        "when voice_ref is set), voicegen uses briefs")
    steps: int | None = Field(None, description="Diffusion steps (SA3 default 8, MOSS 50)")
    cfg: float | None = Field(None, description="Guidance (SA3 default 1.0, the blind-test winner; >1 enables the "
                                                "negative prompt. MOSS default 4.0)")
    select: bool | None = Field(None, description="Select the first take that passes the checks")


class SoundUpdateItem(BaseModel):
    id: str
    kind: Kind | None = None
    prompt: str | None = None
    negative_prompt: str | None = None
    brief: str | None = None
    seconds: float | None = None
    voice_brief: str | None = None
    instruction: str | None = None
    voice_ref: str | None = None
    engine: Literal["tts", "voicegen"] | None = None
    model: SfxModel | None = Field(None, description="ui/sfx/ambience model for future runs")
    tags: list[str] | None = None
    notes: str | None = None
    selected_version: int | None = Field(None, description="Version to mark as selected (0 clears)")


class SoundExportItem(BaseModel):
    ref: str
    dest: str = Field(description="Destination path (.ogg/.opus = Opus, .wav, .mp3, .m4a) or a directory ending in /")
    bitrate: str | None = Field(None, description="e.g. 96k (default by kind: voice 64k, ui/sfx 96k, ambience 128k)")
    sample_rate: int | None = None
    overwrite: bool | None = None


class SoundDefaults(BaseModel):
    count: int | None = None


@mcp.tool(structured_output=False)
async def add_sounds(items: list[AddSoundItem], project: str | None = None) -> str:
    """Manually add audio files to the library as new versions (e.g. a recorded voice to clone lines from, or
    reference sound effects)."""
    return dumps(await call("sound.add", clean({"project": project_of(project), "items": items})))


@mcp.tool(structured_output=False)
async def analyze_sounds(refs: list[str], mode: Literal["measure", "select"] = "measure", all_versions: bool = False,
                         transcribe: bool | None = None, apply_selection: bool = False, task: str | None = None,
                         project: str | None = None, wait_seconds: float = 600, ctx: Context = None) -> str:
    """Measure takes: duration vs target, loudness (LUFS), true peak, automatic reject reasons, and for speech a
    faster-whisper transcript + word error rate (transcribe defaults to on for voice/line). mode=select additionally
    has the director rank the takes from those measurements (it cannot hear audio) and name the best;
    apply_selection=true marks it selected. all_versions=true expands a bare id to all its takes."""
    job = await call("sound.analyze", clean({
        "project": project_of(project), "refs": refs, "mode": mode, "all_versions": all_versions,
        "transcribe": transcribe, "apply_selection": apply_selection, "task": task}))
    return dumps(await wait_job(ctx, job, wait_seconds))


@mcp.tool(structured_output=False)
async def generate_prompts(items: list[SoundPromptItem], context: str | None = None,
                           context_files: list[str] | None = None, instructions: str | None = None, save: bool = True,
                           reasoning: bool = False, project: str | None = None, wait_seconds: float = 900,
                           ctx: Context = None) -> str:
    """The director writes the model input per id from a brief: a Stable Audio 3 caption + negative prompt for
    ui/sfx/ambience (MOSS-SoundEffect style when the item or asset has model="moss"); a voice brief + audition text for voice; the words (if not given) + delivery instruction for
    line/effort. It follows the project style guide (configure_project) and any context / context_files (e.g. a
    SOUND_GUIDE.md). Saved to the asset by default."""
    job = await call("sound.prompts", clean({
        "project": project_of(project), "items": items, "context": context, "context_files": context_files,
        "instructions": instructions, "save": save, "reasoning": reasoning}))
    return dumps(await wait_job(ctx, job, wait_seconds))


@mcp.tool(structured_output=False)
async def generate_sounds(items: list[SoundGenerateItem], count: int | None = None, seed: int | None = None,
                          model: SfxModel | None = None, project: str | None = None, wait_seconds: float = 600,
                          ctx: Context = None) -> str:
    """Generate takes for a batch of ids. Each run appends count new versions per id. Uses each id's stored
    prompt/spec unless overridden. ui/sfx/ambience use Stable Audio 3 (sa3-small for ui/sfx, sa3-medium for ambience)
    unless model (per item or for the batch) says otherwise; model="moss" is the legacy MOSS-SoundEffect-v2.
    voice/line/effort always use MOSS. For a variation of an approved take set init_ref="id@N" (and optionally
    variation_strength 0.4-0.6) on the item. Each take records its model and licence. Returns per-take files with
    measurements and reject reasons (takes with reject reasons are kept but flagged). Returns a job_id if it
    outlasts wait_seconds."""
    job = await call("sound.generate", clean({"project": project_of(project), "items": items, "count": count,
                                              "seed": seed, "model": model}))
    return dumps(await wait_job(ctx, job, wait_seconds))


@mcp.tool(structured_output=False)
async def remove_sounds(refs: list[str], project: str | None = None) -> str:
    """Remove sounds: a bare id removes the asset and all versions; id@N removes one take. They go to the trash
    (manage_trash restores or purges); version numbers are never reused."""
    return dumps(await call("sound.remove", {"project": project_of(project), "refs": refs}))


@mcp.tool(structured_output=False)
async def list_sounds(prefix: str | None = None, tag: str | None = None, all_projects: bool = False,
                      limit: int = 200, project: str | None = None) -> str:
    """List sound assets in the project (or all projects)."""
    return dumps(await call("sound.list", clean({"project": project_of(project), "prefix": prefix, "tag": tag,
                                                 "all_projects": all_projects, "limit": limit})))


@mcp.tool(structured_output=False)
async def get_sounds(refs: list[str], history: bool = False, project: str | None = None) -> str:
    """Details of sounds: prompt, spec, every version with its gallery url (player) and measurements."""
    return dumps(await call("sound.get", {"project": project_of(project), "refs": refs, "history": history}))


@mcp.tool(structured_output=False)
async def play_sounds(refs: list[str], gap: float = 0.4, project: str | None = None) -> str:
    """Play takes through this Mac's speakers, one after another, so the user can listen and choose."""
    return dumps(await call("sound.play", {"project": project_of(project), "refs": refs, "gap": gap}))


@mcp.tool(structured_output=False)
async def update_sounds(items: list[SoundUpdateItem], project: str | None = None) -> str:
    """Create or edit sound assets without generating (prompt, kind, seconds, voice brief, instruction, voice_ref,
    engine, sfx model, tags, notes, selected version)."""
    return dumps(await call("sound.update", clean({"project": project_of(project), "items": items})))


@mcp.tool(structured_output=False)
async def export_sounds(items: list[SoundExportItem], overwrite: bool = False, project: str | None = None) -> str:
    """Copy chosen takes into a project, encoding by extension (.ogg = Opus 48 kHz, .wav, .mp3, .m4a). Refuses to
    overwrite unless overwrite=true."""
    return dumps(await call("sound.export", clean({"project": project_of(project), "items": items,
                                                   "overwrite": overwrite})))


@mcp.tool(structured_output=False)
async def download_sounds(refs: list[str], dest_dir: str = "~/Downloads",
                          format: Literal["wav", "ogg", "mp3", "m4a"] | None = None, reveal: bool = False,
                          project: str | None = None) -> str:
    """Download takes to a folder (default ~/Downloads) as <project>_<id>_v<N>.<ext>. Never overwrites (adds -1, -2
    ...). format converts (default: the library's wav); reveal=true shows the file in Finder."""
    return dumps(await call("sound.download", clean({"project": project_of(project), "refs": refs,
                                                     "dest_dir": dest_dir, "format": format, "reveal": reveal})))


@mcp.tool(structured_output=False)
async def configure_project(style_guide: str | None = None, style_guide_file: str | None = None,
                            defaults: SoundDefaults | None = None, replace_defaults: bool = False,
                            project: str | None = None) -> str:
    """Set a project's sound style guide (text, or a file such as assets/SOUND_GUIDE.md) that the director follows
    when writing prompts, and defaults. Call with no arguments to see the current settings."""
    return dumps(await call("sound.configure_project", clean({
        "project": project_of(project), "style_guide": style_guide, "style_guide_file": style_guide_file,
        "defaults": defaults, "replace_defaults": replace_defaults})))


@mcp.tool(structured_output=False)
async def list_models() -> str:
    """Sound models (Stable Audio 3 small / medium, legacy MOSS-SoundEffect, MOSS voice models): defaults, licences
    and whether their weights are present."""
    return dumps(await call("sound.models"))


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
