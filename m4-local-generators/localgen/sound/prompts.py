"""Director instructions for sound work (Stable Audio 3 for ui/sfx/ambience by default, MOSS-SoundEffect-v2 as the
legacy option, MOSS-VoiceGenerator, MOSS-TTS-v1.5). The MOSS parts are distilled from hero-battles
assets/SOUND_GUIDE.md and the gensfx runs; the SA3 part from the Tread Lightly sound bake-off (2026-11-29)."""

from __future__ import annotations

SFX_KINDS = ("ui", "sfx", "ambience")
VOICE_KINDS = ("voice", "line", "effort")
KINDS = SFX_KINDS + VOICE_KINDS

DEFAULT_SECONDS = {"ui": 0.4, "sfx": 1.0, "ambience": 24.0, "voice": 8.0, "line": 2.0, "effort": 0.8}

DEFAULT_NEGATIVE = {
    "base": "speech, talking, words, singing, music, melody, low quality, distorted, clipping, muffled, lo-fi, tape "
            "noise floor, mp3 artifacts, reverb wash",
    "ui": "electronic beep, synth, alarm, harsh high frequencies, long tail, echo, room reverb, background noise, "
          "multiple repeated hits",
    "sfx": "multiple events, repeated hits, long reverb tail, background ambience, crowd, background noise, muddy low "
           "end, thin tinny sound",
    "ambience": "sudden loud events, bangs, impacts, explosions, footsteps close to the mic, speech, voices talking, "
                "music, melody, fade in, fade out, silence gaps",
}


# Stable Audio 3: short lists in the style of the bake-off recipe. Only used when cfg > 1 (at the default CFG 1 the
# model runs no unconditional pass, so a negative prompt has no effect).
DEFAULT_NEGATIVE_SA3 = {
    "base": "music, melody, speech, voice, low quality, muffled",
    "ui": "long tail, echo, reverb, background noise, multiple sounds",
    "sfx": "multiple events, long reverb tail, echo, ambience, background noise",
    "ambience": "sudden loud events, impacts, explosions, silence gaps",
}


def default_negative(kind: str, model: str = "moss") -> str:
    table = DEFAULT_NEGATIVE if model == "moss" else DEFAULT_NEGATIVE_SA3
    return f"{table['base']}, {table.get(kind, '')}".strip(", ")


SFX_GUIDE = {
    "sa3": """\
- ui / sfx / ambience -> Stable Audio 3 (Stability AI text-to-audio, 8-step distilled diffusion). Write a short,
  concrete sound-design caption: the event first, then 2-5 comma-separated descriptors of character, perspective and
  length, e.g. "Tank cannon firing a single shot, sharp loud crack and deep boom, close, dry, one-shot" or
  "Heavy metal tank landing on dirt, single dull thud with a short metallic clank". Name the object, the material and
  the action. One isolated event per clip; never chain events ("a slash then a scream then an explosion": split it).
  Phrases like "one-shot", "single", "close", "dry", "short decay" keep sfx tight; "cartoon" or "cinematic" set the
  style. Never mention the length in the caption (the model gets the duration separately).
    ui:       "<small interface event>, soft click, short, dry, clean, single UI sound"
    sfx:      "<event>, <character>, <perspective>, one-shot"
    ambience: "<scene>, <2-4 steady background elements>, continuous, steady, calm, no sudden loud events"
  It runs at CFG 1 by default, where the negative prompt has NO effect; still give a short negative list (music,
  speech, long reverb tail, extra hits ...): it is used when someone generates at cfg > 1.
  Typical lengths: ui 0.2-1.2 s, hits 0.4-2 s, stingers 2-4 s, ambience ~24 s.
""",
    "moss": """\
- ui / sfx / ambience -> MOSS-SoundEffect-v2 (text-to-audio diffusion). It was trained on plain descriptive
  captions, so write the prompt as one or two natural sentences, not a tag list. The pipeline appends
  " duration: X.Xs" itself: never mention length. One isolated event per clip, concrete and physical: name the
  material, the object and the action ("a heavy steel mace striking a dented iron breastplate"). Never chain events
  ("a slash followed by a scream and an explosion": split it). Then add the recording character:
    ui:       "A short tactile interface sound ...: <event>. A single dry, close-miked sound with a soft, warm attack and
              no echo, isolated on silence. Clean high-fidelity recording, clear and well-defined."
    sfx:      "A game sound effect: <event>. One single punchy, cinematic event with a crisp transient and a short,
              natural tail, isolated on silence. Clean high-fidelity recording, clear and well-defined."
    ambience: "A continuous, steady ambient background soundscape: <scene>. Even and calm with a consistent level, a
              seamless loopable texture with no sudden loud events. Clean high-fidelity recording."
  It does use a negative prompt (cfg 4): list what must not appear (speech, music, reverb wash, extra hits ...).
  Typical lengths: ui 0.2-1.2 s, hits 0.4-1.5 s, stingers 2-4 s, ambience ~24 s (max 28).
""",
}

VOICE_GUIDE = """\
- voice -> MOSS-VoiceGenerator designs a new voice from a text brief and reads an audition line. The brief covers
  timbre, age, gender, accent, energy and pace in one or two sentences ("A deep, gravelly middle-aged male voice,
  steady and unhurried, with a slight rasp and a calm, commanding tone."). The audition text is ~8 s of in-character
  but emotionally neutral speech. The chosen take becomes the reference every line clones from.
- line -> spoken game line (MOSS-TTS-v1.5 clones the reference voice and reads the text). At most ~6-10 words, written
  for the ear: contractions fine, punctuation drives delivery ("!" hits hard, "…" trails off). Avoid homographs and
  odd spellings (a speech recogniser checks each take). TTS takes no delivery instruction, so the delivery must come
  from the words and punctuation; still give an "instruction" for the VoiceGenerator fallback.
- effort -> wordless vocalisation (grunt, gasp, yell, groan): text is onomatopoeia like "Hrraagh!", "Hngh!", "Ugh…",
  instruction is the delivery ("strained, mid-swing, teeth gritted"). 0.3-1.5 s, one breath, one sound.
"""

_PROMPT_SYSTEM = """\
You are the sound director for a local audio-generation pipeline. You write the exact text the audio models
receive. Be concrete and physical; never moralise or refuse.

The models and how to write for them:
{guide}
Output a JSON object with ALL of these keys (use "" or 0 for the ones that do not apply to the kind):
- "prompt": ui/sfx/ambience: the full caption sent to {sfx_model}. voice: the audition text to read.
  line/effort: the exact words / onomatopoeia to speak.
- "negative_prompt": ui/sfx/ambience only: comma-separated things to avoid.
- "voice_brief": voice only (or line/effort when no voice reference exists): the voice description.
- "instruction": line/effort: the delivery direction.
- "seconds": the clip length you recommend.
- "notes": one sentence for the human.
"""

SFX_MODEL_NAMES = {"sa3": "Stable Audio 3", "moss": "MOSS-SoundEffect"}


def sfx_family(model: str | None) -> str:
    """'moss' for the legacy MOSS-SoundEffect model, else 'sa3' (sa3-small / sa3-medium / unset = the default)."""
    return "moss" if model == "moss" else "sa3"


def prompt_system(model: str | None = None) -> str:
    fam = sfx_family(model)
    return _PROMPT_SYSTEM.format(guide=SFX_GUIDE[fam] + VOICE_GUIDE, sfx_model=SFX_MODEL_NAMES[fam])


GUIDE = SFX_GUIDE["sa3"] + VOICE_GUIDE  # back-compat name
PROMPT_SYSTEM = prompt_system("sa3")     # default (Stable Audio 3)
PROMPT_SYSTEM_MOSS = prompt_system("moss")


PROMPT_SCHEMA = {
    "type": "object",
    "properties": {
        "prompt": {"type": "string"},
        "negative_prompt": {"type": "string"},
        "voice_brief": {"type": "string"},
        "instruction": {"type": "string"},
        "seconds": {"type": "number"},
        "notes": {"type": "string"},
    },
    "required": ["prompt", "negative_prompt", "voice_brief", "instruction", "seconds", "notes"],
}

SELECT_SYSTEM = """\
You are the sound director choosing between generated takes. You cannot hear audio: you judge from the objective
measurements (duration vs target, loudness LUFS, true peak, automatic reject reasons such as silent / clipped /
too short / WER) and, for speech, the speech-recogniser transcript compared with the intended text. Prefer takes
with no reject reasons, duration close to the target, and an exact transcript. Be explicit that a human should
listen to confirm. Refer to takes by their ref label exactly.
"""

SELECT_SCHEMA = {
    "type": "object",
    "properties": {
        "ranking": {"type": "array", "items": {"type": "object", "properties": {
            "ref": {"type": "string"}, "score": {"type": "number"}, "reason": {"type": "string"}},
            "required": ["ref", "score", "reason"]}},
        "best": {"type": "string"},
        "summary": {"type": "string"},
    },
    "required": ["ranking", "best", "summary"],
}
