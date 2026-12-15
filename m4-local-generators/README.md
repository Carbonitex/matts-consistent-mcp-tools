# m4-local-generators

**Setting it up: [INSTALL.md](INSTALL.md)** (every step and download, in order).

Local generation services for this Mac, exposed as two global stdio MCP servers:

| MCP server   | Models | Tools |
|---|---|---|
| `image-gen`  | Qwen-Image 2.1 **base** (40 steps), **turbo** (8 steps) | add_images, analyze_images, generate_prompts, generate_images, remove_images, list_images, view_images, update_images, export_images, download_images, configure_project, list_models |
| `moss-audio` | **Stable Audio 3** small / medium (ui / sfx / ambience, default), MOSS-SoundEffect-v2 (legacy sfx option, `model="moss"`), MOSS-VoiceGenerator (voice design), MOSS-TTS-v1.5 (cloned lines / efforts), faster-whisper (checks) | add_sounds, analyze_sounds, generate_prompts, generate_sounds, remove_sounds, list_sounds, get_sounds, play_sounds, update_sounds, export_sounds, download_sounds, configure_project, list_models |

Both servers also have: `open_gallery`, `get_job`, `list_jobs`, `cancel_job`, `manage_trash`, `service_status`,
`unload_models`.

The **director** is a local vision LLM (`unsloth/Qwen4-35B-A3B-GGUF`, UD-Q4_K_XL, served by a llama.cpp build in
`vendor/`). It writes prompts (`generate_prompts`) and looks at images (`analyze_images`). The
prompting rules it follows come from the hero-battles art and sound runs: see `localgen/image/prompts.py` and
`localgen/sound/prompts.py`.

## How it fits together

```
Claude session ──stdio──> localgen-image-mcp ─┐
Claude session ──stdio──> localgen-sound-mcp ─┼─ unix socket .run/daemon.sock ─> localgen daemon (one per machine)
                                              │                                  ├─ jobs (lanes: gen, director)
browser ──http://127.0.0.1:8740 (gallery) ────┘                                  ├─ libraries (SQLite + files)
                                                                                 └─ engines (memory budget, LRU):
   director    llama-server   vendor/llama.cpp            ~36 GB
   qwen-image  workers/qwen_image_worker.py  (.venvs/qwen-image)      ~64 GB
   sa3         workers/sa3_worker.py         (~/.venvs/sa3-mlx)       ~11 GB
   moss-sfx    workers/moss_sfx_worker.py    (~/.venvs/moss-sfx)      ~12 GB   (legacy, model="moss")
   moss-voice  workers/moss_voice_worker.py  (~/.venvs/moss-voice)    ~22 GB
```

- The daemon runs as a launchd agent, `~/Library/LaunchAgents/localgen.plist` (INSTALL.md step 7). It starts at login
  and is always restarted, so the gallery URL always works. It logs to `~/Library/Logs/localgen.log` and
  `.logs/daemon.log`. If the agent isn't loaded, the MCP servers start a daemon themselves on first use. One daemon
  serves every session, so models load once, and a batch keeps running when the session that started it closes.
- Each engine runs as a separate process in its model family's own env. Engines load on demand. One that is idle
  for 20 minutes is stopped. When starting another engine would exceed the 104 GB budget, or the OS reports less
  free memory than its estimate plus 12 GB headroom, the least recently used idle engine is stopped first.
- The director (~26-34 GB) and qwen-image (up to ~65 GB with a reference image) stay loaded together, so a
  brief-to-image request doesn't reload either. Tested on a 128 GB Mac: a render with a reference image while the
  director wrote another prompt kept >= 35% memory free with no swap growth. With a bigger director, list engines
  that must never share memory in `exclusive_engines` (e.g. `director,qwen-image`): starting one then stops the
  other. A ~52 GB director next to a rendering Qwen-Image worker exhausted swap and panicked the Mac twice on
  2026-10-11.
- Memory guard: if system free memory (`kern.memorystatus_level`) stays under `memory_guard_free_percent` (6%) for
  a few seconds, the largest running engine is killed. Its job fails, but the machine stays up.
- Long calls (`generate_*`, `analyze_*`, `generate_prompts`) wait up to `wait_seconds`. If the job is still running
  after that, they return a `job_id`; call `get_job(job_id, wait_seconds=...)` to keep waiting.

## Libraries (encrypted at rest)

`image-generator/library/` and `sound-generator/library/` each hold:

- `library.db`: a SQLCipher database holding all metadata (ids, prompts, specs, params, analyses, history, trash).
  Every page, the WAL and the journal are encrypted, and temp storage stays in memory.
- `blobs/xx/<random>.lge`: the media, encrypted with AES-256-GCM, one blob each for the final file, the untouched model
  output and the cached thumbnail. Blob names are random, so even ids and project names exist only inside the
  database.

Nothing on disk is readable without the key. Media only comes out through the daemon: the MCP tools, the gallery,
or `export_*` / `download_*` to a path you choose. Model workers get their inputs and return their outputs as base64
over their pipes, so no temp files are written. Playback pipes audio into `ffplay`. Everything the daemon creates is
mode 0600/0700.

- **Key**: a 256-bit master key in the login Keychain (service `localgen`, account `library-master-key`). It is
  created on first start, and HKDF derives a separate database key and blob key per library. **If the Keychain item
  is lost, the libraries are unreadable**, so back it up: `localgen-admin key export` (and `key import` to
  restore). The daemon refuses to create a new key while encrypted libraries exist.
- **What this protects against**: anything reading the files directly, such as backups, cloud sync, Spotlight /
  QuickLook, other tools or agents browsing the folder, or a copied disk. Note FileVault is off on this Mac. It does
  not protect against code running as your user while you're logged in: such code can ask the Keychain (the
  `security` tool is on the item's access list) or call the daemon's socket / the loopback gallery.
- **Trash**: `remove_*` moves versions to the trash table and keeps their blobs. `manage_trash` lists, restores
  (a removed asset comes back with its prompt history) or purges them. Only purge deletes. Version numbers are never
  reused, even after an id is removed and re-created.
- **Schema**: migrations are an append-only list in `localgen/store.py` (`PRAGMA user_version`). An old plaintext
  library is encrypted and its plaintext deleted automatically on first start.
- `localgen-admin stats | verify [--fix] | purge-trash --older-than DAYS | key status|export|import`. `verify`
  decrypts every blob, checks hashes, and finds orphaned blobs.

- **project** defaults to the git-root folder name of the session's working directory, e.g. `hero-battles`. Set
  `LOCALGEN_PROJECT` to override it, or pass `project=` on any tool.
- **refs** look like `hero.rampart` (the selected version, else the latest), `hero.rampart@3`,
  `otherproject:hero.rampart@3`, or an absolute file path.
- `configure_project` stores a style guide per project that the director always follows, for example
  `style_guide_file=assets/STYLE_GUIDE.md` (see [`examples/tread-lightly.STYLE_GUIDE.md`](examples/tread-lightly.STYLE_GUIDE.md) for a real one). It also stores defaults (model, size, alpha,
  count).

## Gallery

`open_gallery` opens <http://127.0.0.1:8740>, a read-only page listing every project, asset and version. Images
show as thumbnails (click to zoom, checkerboard behind alpha), sounds as audio players. Each version shows its
prompt, generation params, analysis and transcript, and has a ⬇ download link. Add `?refresh=10` to auto-refresh
while a batch runs. The page only binds to loopback, rejects other Host headers (DNS rebinding), and sends
`Cache-Control: no-store`, so the browser never caches decrypted media on disk. Downloads you click are plaintext,
by design.

## One-shot API

`POST http://127.0.0.1:8740/generate-image` (JSON, `Content-Type: application/json`) takes a `brief` (the director
writes the prompt) or a `prompt`, renders one image, and returns the image bytes. Nothing is stored: no asset, no
history, and the job is dropped from the list when it finishes. The timeout is 30 minutes (queue wait included); past that the render is
cancelled and the API returns 504. Requests with a foreign `Origin` are refused. A second listener on port 8741 (**no auth**) serves only this endpoint plus `GET /health` (and the generator page at `/`), with at most 4 requests in flight. It binds `127.0.0.1` by default; set `public_api_host: "0.0.0.0"` in `config.json` (or `LOCALGEN_PUBLIC_API_HOST=0.0.0.0`) to open it to every IPv4 interface, e.g. your LAN. Disable it with `public_api_port: 0`.

`POST /write-prompt` takes the same body with a `brief` and runs only the director. It returns
`{"prompt": "..."}`, the exact text `/generate-image` would have rendered. Both listeners serve it, and it counts
toward the same in-flight limit.

## Remote API (port 8742, bearer key)

`localgen/remote_api.py`: a JSON API for other machines, meant for another machine reaching this Mac over a VPN
tunnel. It binds `0.0.0.0:8742`, but answers only loopback and `remote_api_allow`
peers (comma-separated CIDRs, empty by default, e.g. your VPN subnet) that connected to a loopback or tunnel address. Other connections (the LAN) are closed with no
reply. Every non-loopback request needs `Authorization: Bearer <key>` (or `X-API-Key`). The key is created once in
`.secrets/remote-api.key` (0600, directory 0700) and re-read when the file changes, so rotating it needs no restart.
Key-less loopback calls must not look like a browser (loopback Host, no Origin). Results go into the normal libraries
under the caller's `project` (default `remote`), tagged `remote-api` plus the caller's `tags`; list or prune them with
`list_images tag=remote-api` / `remove_*`. Jobs run on the shared `gen` lane, behind whatever is already rendering, and
at most `remote_api_max_active` (6) can be queued or running at once (429 beyond that).

| Request | Body / query | Answer |
|---|---|---|
| `GET /v1/health` | | `{ok, busy, queue_length, lanes, loaded, engines, models, remote}` |
| `POST /v1/image` | `prompt` or `brief`, `model` (turbo), `width`+`height`, `alpha`, `tileable`, `seed`, `max_megapixels`, `instructions`, `vary`, `project`, `id`, `tags` | 202 `{job_id, status, ahead, project, id, links}` |
| `POST /v1/sound` | `kind` (ambience, sfx or ui), `caption` or `brief`, `seconds` (ambience 6-28, default 24), `count` (1-4), `seed`, `negative_prompt`, `project`, `id`, `tags` | 202, as above |
| `GET /v1/jobs[/<id>?wait=60]` | | the job, with `result {ref, version, url, formats, ...}` when done |
| `POST /v1/jobs/<id>/cancel` | | the job |
| `GET /v1/jobs/<id>/result` | image `format=png\|webp\|jpg&max=<px>&quality=`; sound `format=wav\|mp3\|m4a` | the bytes (`X-Ref`, `X-Loop`, `X-Duration`) |
| `GET /v1/assets/<image\|sound>/<project>/<id>?version=N` | same query | the bytes (jobs live in memory; this works after a restart) |

Sound formats: `wav` is the stored file and loops sample-exactly. `mp3` and `m4a` are encoded in memory through pipes,
because decrypted media is never written to disk. A pipe can't hold a seekable MP4, so `m4a` is fragmented MP4 (AAC via
AudioToolbox). Both lossy formats add 20-40 ms of encoder padding, so use them for one-shots, not loops. The API
reads only assets it created, and sees or cancels only its own jobs. Turn it off with `remote_api_port: 0`.

**Stateless one-shots** (`/v1/oneshot/image|sound|voice`, same port and auth): SA3 sound, MOSS voice design or TTS
cloned from an uploaded clip, and Qwen-Image, with nothing written to the libraries or logged. Results are held in
memory until fetched once or for 10 minutes. The same port also has `POST /v1/unload`, and `/v1/health` reports SA3 /
voice availability, per-engine loaded state and per-lane busy / queue length. Contract: `ONESHOT-API.md`.

The generator page (`/generate` on the gallery, `/` on the public port) has two operating modes:

- **Generate images**: the prompt source is a brief (director), an exact prompt, or a **prompt file**. File prompts
  are used in order (or shuffled), one per image, wrapping around when the quantity is larger than the set.
- **Write prompts only**: N (or endless) fresh director takes on a brief, with no rendering, so the director stays
  loaded and qwen-image is never swapped in. The prompts collect in an editable panel. Export them as `.json`
  (`{"format": "localgen-prompts", "version": 1, brief, instructions, variety, width, height, alpha, tileable,
  references, "prompts": [...]}`) or `.txt` (blank-line separated), or send them straight to image mode with
  "Render these →". Importing a `.json` file restores its size, transparency and tiling. If its prompts were written
  for reference images, attach the same images in the same order.

## Image notes

- Speed on the M4 Max: turbo takes ~5.5 s/step at 768², so ~45 s per image; base takes ~3–4 min at 768². Step time
  grows faster than pixel count, and 1024² is ~2.5× slower per step. The default render is therefore ≤1 MP with a
  short side ≥768, then resized and cropped to the requested `width`/`height`. Pass `max_megapixels` or
  `render_width`/`render_height` for more detail.
- The worker expands each GGUF transformer to plain bf16 on load. diffusers' GGUF layers otherwise dequantize on
  every forward pass, which made Q8 turbo ~3× slower. Set `image_dequantize: false` (or `LOCALGEN_IMAGE_DEQUANTIZE=0`)
  to keep them quantized; the small memory tier does.
- `alpha=true` generates true RGBA, and Qwen's recommended RGBA phrasing is added to the prompt automatically. The
  post-processing ported from hero-battles cleans up the alpha, trims white "card" bars, and makes tileable textures
  seamless.
- `references` become condition images (image 1, image 2, ... up to 10), used for edits and multi-reference
  composition.

## Sound notes

- **ui / sfx / ambience default to Stable Audio 3** (Stability AI, MLX port, `workers/sa3_worker.py`). A blind test
  for Tread Lightly (2026-11-29) rated it ~4/5 against ~1.2/5 for MOSS-SoundEffect-v2. Defaults: `sa3-small`
  (SA3 Small SFX + SAME-S codec) for ui / sfx, `sa3-medium` (SA3 Medium + SAME-L codec) for ambience and for
  variations; 8 steps, CFG 1. At CFG 1 the negative prompt does nothing; pass `cfg` > 1 to use it. One worker keeps
  T5Gemma, both DiTs and both codecs resident (~9 GB measured), and a take renders in about 1-2 s.
  - `generate_sounds model=` (per item or for the batch): `sa3-small`, `sa3-medium`, or `moss` for the legacy
    MOSS-SoundEffect-v2 (50 steps, CFG 4 + negative prompt). The choice is stored on the asset (`spec.model`), and
    `generate_prompts` writes captions for that model: short concrete sound-design phrases for SA3, natural
    sentences for MOSS.
  - Variations: `init_ref="id@3"` (any library ref or path) with `variation_strength` 0.4-0.6 (default 0.5) runs SA3
    Medium audio-to-audio on the approved take (rated 3-5/5). A new id inherits the reference's kind and caption,
    and the length defaults to the reference's. `inpaint_range=[start, end]` regenerates a span and keeps the rest
    (rated 1-3/5).
  - Every take records `params.model`, `engine`, `license` (SA3: Stability AI Community License; outputs owned by
    the user; commercial use needs a free registration, Enterprise licence over $1M revenue), and for SA3 also
    `variant`, `decoder`, `negative_prompt_active`, `init_ref` / `variation_strength`, and `pre_peak` (the raw peak
    before scaling; CFG > 1 overshoots 1.0, so the raw is scaled rather than clipped).
  - Files: code `~/.cache/sa3-mlx-src` (Stability's `optimized/mlx` scripts + model defs, MIT, LICENSE/NOTICE),
    venv `~/.venvs/sa3-mlx` (mlx, numpy, sentencepiece, soundfile, huggingface_hub, pyloudnorm), weights
    `stabilityai/stable-audio-3-optimized` `MLX/*.npz` in the HF hub cache (~8.2 GB). The worker never downloads.
    Settings: `sa3_python`, `sa3_src`.
  - The remote API (`POST /v1/sound`) still uses MOSS-SoundEffect.
- Every take is post-processed (trim, fades, loudness to target, true-peak ceiling; ambience is crossfaded into a
  loop) and auto-checked (silent, clipped, length; speech gets a Whisper transcript and WER).
- Voice workflow: generate a `voice` (brief plus audition text), pick a take (select it), then generate `line` /
  `effort` with `voice_ref="voice.id"`. TTS clones that take.
- The director can't hear audio. `analyze_sounds mode=select` ranks takes from measurements and transcripts only,
  so listen (`play_sounds` or the gallery) before shipping.

## Memory tiers (32 GB Macs and up)

The daemon picks a tier from installed RAM at start-up (`memory_tier: "auto"`). A tier only changes defaults; anything
in `config.json` / `LOCALGEN_*` still wins.

| | small (< 48 GB, e.g. 32 GB) | medium (< 96 GB, e.g. 64 GB) | large (128 GB) |
|---|---|---|---|
| Memory budget | RAM − 8 GB | RAM − 12 GB | RAM − 24 GB |
| Director next to Qwen-Image | no, they take turns | no, they take turns | yes |
| Image transformer | Q4_K_M, kept quantized | bf16 | bf16 |
| Text encoder (17.5 GB) | loaded only while encoding the prompt | always loaded | always loaded |
| `base` requests | rendered with **turbo** (noted in the result) | base | base |
| Render size cap | 0.6 MP default, 0.75 max | 1.0 / 2.0 | 1.0 / 2.0 |
| Reference images resized to | 512 px | 1024 px | 1024 px |
| Director | Qwen4-35B-A3B UD-IQ3_XXS, Engram on SSD | UD-Q4_K_XL, Engram on SSD | UD-Q4_K_XL |

Measured with the small tier forced on a 128 GB Mac (`memory_ram_gb: 32`): the image worker peaks at ~23 GB with a
plain prompt and ~25 GB with a reference image (vs 42 / 65 GB on the large tier), while the prompt is encoded; a
768x768 turbo render takes ~45-50 s. That's a simulation: on a real 32 GB Mac the peak competes with macOS and your
apps, so close heavy apps while rendering.

Downloads for a 32 GB Mac:

```sh
hf download unsloth/Qwen-Image-2.1 --exclude "transformer/*.safetensors"   # text encoder, VAE, configs
hf download unsloth/Qwen-Image-2.1-Turbo-GGUF --include "qwen-image-2.1-turbo-Q4_K_M.gguf"
hf download unsloth/Qwen4-35B-A3B-GGUF --include "UD-IQ3_XXS/*" --include "mmproj-BF16.gguf"
```

Settings behind the tiers: `memory_tier`, `memory_ram_gb` (plan for less RAM than the Mac has), `memory_budget_gb`,
`exclusive_engines`, `image_dequantize`, `image_text_encoder_resident`, `image_quant`, `image_force_turbo`,
`image_max_megapixels`, `image_megapixels_cap`, `image_condition_resolution`, `qwen_image_gb`, `director_quant`,
`director_load_args`, `director_gb`, `director_ctx`.

## Director model

Default: **Qwen4-35B-A3B** (Apache-2.0; MoE with 256 experts, 8 active, ~3B active parameters; vision), GGUF
UD-Q4_K_XL from `unsloth/Qwen4-35B-A3B-GGUF`:

```sh
hf download unsloth/Qwen4-35B-A3B-GGUF --include "UD-Q4_K_XL/*" --include "mmproj-BF16.gguf"
```

Compared on an M4 Max (128 GB) with the director's real prompt-writing request (system prompt + JSON schema), plus
renders of each model's prompts:

| Director | Runtime | Text prompt | With a reference image | Resident | Next to Qwen-Image |
|---|---|---|---|---|---|
| **Qwen4-35B-A3B, UD-Q4_K_XL** | llama.cpp | **~5 s** (~70 tok/s) | **~8.5 s** | 26-34 GB | yes, >= 35% free |
| Qwen4-35B-A3B, MLX 4-bit | mlx-vlm | ~6 s (~62 tok/s) | ~9.7 s | ~35 GB | not tested |
| Muse Glimmer 30B, UD-Q4_K_XL + DFlash | llama.cpp | ~13 s (~24 tok/s) | ~21 s | ~22 GB | yes, >= 54% free |
| Qwen3.8-Flash-Next GSQ-RCO, IQ3_XXS | llama.cpp | ~6-8 s | ~10 s | ~52 GB | no (`exclusive_engines`) |

Notes from the comparison:
- Speculative decoding slowed Qwen4-35B-A3B down (DFlash -10%, MTP on MLX -20%); with 3B active parameters each
  token is already cheap. It helps dense models: Glimmer's DFlash drafter gave ~15%.
- MLX can't combine JSON-schema output with speculative decoding, and would need its own engine; the GGUF runs in the
  existing llama.cpp director.
- In renders, Qwen4 followed briefs most closely (braids, a real "friendly mascot"); Glimmer copied a reference
  image's style most literally.

Other models are config only. Settings: `director_repo`, `director_quant` (a `<quant>/` folder or a top-level file
containing the name), `director_mmproj` (vision projector glob), `director_draft` + `director_draft_type`
(speculative decoding), `director_skip_reasoning_prefill` (for models that reason whatever the template says),
`director_load_args` (extra llama-server flags), `director_gb` (memory estimate). For example, Muse Glimmer:

```json
{
  "director_repo": "unsloth/Muse-Glimmer-30B-GGUF",
  "director_quant": "UD-Q4_K_XL",
  "director_mmproj": "mmproj-Muse-Glimmer-30B-BF16.gguf",
  "director_draft": "dflash-kquant.gguf",
  "director_skip_reasoning_prefill": true,
  "director_gb": 26
}
```

or Qwen3.8-Flash-Next GSQ-RCO (needs lazy loading, and is too big to share memory with Qwen-Image):

```json
{
  "director_repo": "ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF",
  "director_quant": "IQ3_XXS",
  "director_load_args": "--load-mode mmap --lazy-mode on",
  "director_gb": 52,
  "exclusive_engines": "director,qwen-image"
}
```

## Config

Settings are `LOCALGEN_*` environment variables or `config.json` in this folder; the keys are listed in
`localgen/config.py`. Common ones: `memory_budget_gb`, `exclusive_engines`, `memory_headroom_gb`, `memory_guard_free_percent`,
`idle_unload_minutes`, `sa3_python`, `sa3_src`, `director_ctx`, `gallery_port`, and the worker interpreter paths.
The director model is all config (see "Director model" above).
`extra_image_models` adds your own Qwen-Image 2.1 fine-tunes next to base / turbo; `webui_default_model` picks the one
preselected on the generator page.

Logs are in `.logs/`: `daemon.log`, `director.log`, and `worker-*.log`.

```sh
# (re)install / register
uv venv --python 3.13 && uv pip install -e .
# Qwen-Image worker env (torch, diffusers >= 0.43, transformers, gguf; ~0.9 GB)
uv venv --python 3.13 .venvs/qwen-image && uv pip install --python .venvs/qwen-image/bin/python -r workers/requirements-qwen-image.txt
claude mcp add -s user image-gen  -- /path/to/m4-local-generators/.venv/bin/localgen-image-mcp
claude mcp add -s user moss-audio -- /path/to/m4-local-generators/.venv/bin/localgen-sound-mcp
# rebuild llama.cpp (the director's qwen4exp architecture needs a recent build)
cd vendor/llama.cpp && git pull && cmake --build build --target llama-server
# reload after editing code (launchd restarts it within ~10 s)
launchctl kickstart -k gui/$(id -u)/localgen
# stop / start the agent
launchctl bootout gui/$(id -u)/localgen
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/localgen.plist
```
