# One-shot API (stateless generation on the remote API)

Contract for clients that generate media through this Mac without touching its asset libraries (written for
rooster-router's `LocalGenBackend`, usable by anything). Code: `localgen/oneshot.py`, routed from
`localgen/remote_api.py`. Tests: `tests/test_oneshot.py` (`.venv/bin/python -I -m unittest discover -s tests -v`).

## Where and why

Everything lives on the **remote API, port 8742**, under `/v1/oneshot/...`, plus `POST /v1/unload` and the extended
`GET /v1/health`.

- 8742 already has the access model a relay needs: loopback callers (the rooster-router client on this Mac) and the
  `remote_api_allow` peers (e.g. a VPN subnet, bearer key) are answered, every other connection is dropped before HTTP is read.
- It already has job ids, `?wait=` long-polls and JSON errors; the one-shot endpoints reuse them.
- `:8740` (gallery, loopback, `POST /generate-image`) is left unchanged. It's a blocking request that returns bytes
  with no job id, progress or cancel other than hanging up. `:8741` (public, **no auth**) is unchanged too and gets
  no new routes.
- No separate `GET /health` was added on `:8740`: `GET http://127.0.0.1:8742/v1/health` answers loopback callers
  without a key and carries everything below.

## Auth

The rules are the same as the rest of the remote API:

| Caller | Requirement |
|---|---|
| Loopback (`127.0.0.1`) | No key needed if the request doesn't look like a browser: `Host` must be `127.0.0.1:8742` or `localhost:8742`, and there must be no `Origin` and no cross-site `Sec-Fetch-Site`. Sending the key also works. |
| Allowed peer (`remote_api_allow` → a tunnel address of this Mac) | `Authorization: Bearer <key>` or `X-API-Key: <key>`. The key is `.secrets/remote-api.key` and is re-read when the file changes. |
| Anything else | The connection is closed with no reply. |

A wrong key gets `401 {"error": "invalid key"}`.

POST bodies must be `Content-Type: application/json`. One-shot submits accept bodies up to `oneshot_max_body_mb`
(48 MB) for base64 reference images and voice clips. Other remote API routes keep their 64 KB limit. Over the limit:
`413`.

## Content-free by design

- **Nothing is stored.** No asset, version, prompt history, project style guide or library reference is read or
  written. Jobs are ephemeral: they leave the daemon's job list when they finish, and the result exists only in this
  API's memory.
- **Nothing is logged.** Prompts, captions, briefs, text, reference audio and images, and results never reach a log.
  Logs record the job id, the kind and model at submit, and the **exception type** on failure. Unexpected handler
  errors on `/v1/oneshot/*` are logged without a traceback.
- Results are held **in memory** until one of these happens first: they are fetched (each result index is handed out
  once), `DELETE` is called, `oneshot_result_ttl_seconds` (600) pass after the job finished, or the daemon restarts.
- Don't log what comes back either. `revised_prompt`, `transcript` and the `error` text can quote the request.
- Known gap (pre-existing, shared with `/generate-image`): if a worker process raises, its traceback goes to
  `.logs/worker-<engine>.log`. The traceback can include the exception message. The workers' own errors don't quote
  prompts, but a third-party library's error could.

## Limits

| Setting (`config.json` / `LOCALGEN_*`) | Default | Effect |
|---|---|---|
| `oneshot_max_active` | 8 | One-shot jobs queued + running. More get `429` + `Retry-After: 30`. |
| `oneshot_max_held_mb` | 1024 | Unfetched result bytes. At or over the cap, new submits get `503` + `Retry-After: 30`. |
| `oneshot_result_ttl_seconds` | 600 | How long finished results and failed/cancelled statuses are kept. |
| `oneshot_max_body_mb` | 48 | Submit body cap (`413`). |
| per-request `timeout` | 1800 s (10-3600) | Queue wait included. Past it the job is cancelled and reports `error_type: "Timeout"`. |

All jobs run on the daemon's shared **`gen` lane**: one at a time, in FIFO order, behind library renders from the MCP
tools, `/v1/image`, `/v1/sound` and `/generate-image`. Engines load on demand under the memory budget. Loading the
first job of a kind adds the model load time (~25 s for qwen-image, a few seconds for SA3, longer for MOSS).

## Submit

Every submit answers **`202`** with the job view (below) plus
`links {self, result, cancel}`. Validation errors are `400 {"error": "..."}` and never echo the values. A model that
isn't installed gives `503`. Unknown routes give `404`.

Shared optional fields: `seed` (0-2147483647, random if omitted; take *i* uses `seed + i`), `timeout` (seconds).

### `POST /v1/oneshot/image`: Qwen-Image 2.1

| Field | Type | Notes |
|---|---|---|
| `prompt` or `brief` | string ≤ 4000 | `prompt` is used as-is. With `brief`, the local director writes the prompt first, on the same job; the director and qwen-image are exclusive, so this swaps models. |
| `model` | `base` \| `turbo` | Default `base`, the same as `/generate-image`. **Always send it.** |
| `width`, `height` | int 64-4096 | Delivered size; give both or neither. Rendering is ≤ `max_megapixels`, then resized and cropped. |
| `max_megapixels` | 0.25-1.5 | Default 1.0. |
| `alpha`, `tileable`, `raw`, `trim` | bool | `raw` returns the untouched model output. |
| `steps` | int 1-100 | Ignored by `turbo`. |
| `instructions` | string | Extra guidance for the director when using `brief`. |
| `vary` | 0-3 (or bool) | How much the director varies its prompt. |
| `images` | [base64] ≤ 10 | Reference / condition images. |
| `format` | `png` \| `webp` \| `jpg` | Format of the stored result (default png). `quality` 1-100. |

`project`, `references` and unknown fields are refused (`400`).

### `POST /v1/oneshot/sound`: Stable Audio 3 (ui / sfx / ambience)

| Field | Type | Notes |
|---|---|---|
| `caption` (alias `prompt`) | string ≤ 4000, required | A short, concrete sound-design phrase sent to SA3 as-is. There is no director here. |
| `kind` | `ui` \| `sfx` \| `ambience` | Default `sfx`. |
| `model` | `sa3-small` \| `sa3-medium` | Default `sa3-small` for ui/sfx and `sa3-medium` for ambience. MOSS isn't offered here. |
| `seconds` | ui 0.1-10, sfx 0.2-30, ambience 4-60 | Defaults: ui 0.4, sfx 1, ambience 24. |
| `count` | 1-4 | Takes (default 1). |
| `steps` | 1-100 | Default 8. |
| `cfg` | 1-15 | Default 1. `negative_prompt` only has an effect when `cfg` > 1. |
| `negative_prompt` | string | Default: the library's SA3 default for the kind. |

Each take is post-processed exactly as on the library path: trim, fades, loudness, true-peak ceiling, and the QC
checks. **Ambience is crossfaded into a seamless loop** (`loop: true`; fetch it as `wav` to keep it sample-exact).

### `POST /v1/oneshot/voice`: MOSS voice

| Field | Type | Notes |
|---|---|---|
| `model` | `moss-voicegen` \| `moss-tts` | Required. |
| `text` | string ≤ 4000, required | The words to speak. For an `effort`, a short vocalisation. |
| `kind` | voicegen: `voice` (default) \| `line` \| `effort`; tts: `line` (default) \| `effort` | |
| `voice_brief` | string, **voicegen only, required** | Who is speaking and how they sound (voice design). |
| `instruction` | string, voicegen only | Delivery direction, appended to the brief. |
| `reference_audio` | base64, **tts only, required** | The voice to clone. wav/flac/ogg/mp3 (anything ffmpeg reads from a pipe). Decoded in memory, mixed to mono, cut to 30 s; it must have ≥ 0.5 s of non-silent audio. ≤ 32 MB decoded. |
| `seconds` | voice 2-30, line 0.3-30, effort 0.2-5 | Target length. Defaults: voice 8, line 2, effort 0.8. |
| `count` | 1-4 | Default 1. |
| `check` | bool | Whisper transcript + WER check. Default true for voice/line, false for effort. |
| `wer_threshold` | 0-1 | Default 0.25. A take over it gets `reject: ["WER 0.31"]` but is still returned. |

## Status: `GET /v1/oneshot/jobs/<id>[?wait=<s>]`

`wait` long-polls until the job finishes, up to 60 s. `GET /v1/oneshot/jobs` lists every one-shot job still held
(`{"jobs": [...], ...stats}`).

```json
{
  "job_id": "3f9c1a2b7d", "domain": "sound", "model": "sa3-small",
  "status": "queued | running | done | failed | cancelled",
  "created": 1796380000.123,
  "queued_s": 4.2, "ahead": 1,
  "elapsed_s": 1.8,
  "cancel_requested": true,
  "progress": {"stage": "sampling", "step": 0, "total": 2, "detail": "take 1/2 step 5/8"},
  "error": "EngineError: ...", "error_type": "EngineError",
  "expires_in_s": 598.2,
  "result": {
    "count": 2, "remaining": 2, "url": "/v1/oneshot/jobs/3f9c1a2b7d/result", "formats": ["wav", "mp3", "m4a"],
    "items": [{"index": 0, "content_type": "audio/wav", "bytes": 88244, "fetched": false,
               "seed": 7, "seconds": 0.5, "lufs": -16.0, "true_peak_db": -1.0, "reject": [], "pre_peak": 0.81}],
    "model": "sa3-small", "engine": "sa3", "kind": "sfx", "loop": false, "seconds": 1.0, "sample_rate": 44100,
    "steps": 8, "cfg": 1.0, "negative_prompt_active": false, "license": "Stability AI Community License; ..."
  }
}
```

Which fields appear depends on the state:

- `queued_s` and `ahead` appear only while queued. `ahead` counts the jobs in the `gen` lane that will run first,
  including the one running now.
- `elapsed_s` appears once the job has started.
- `cancel_requested` appears only between a cancel and the job actually stopping.
- `error` and `error_type` appear for `failed`, and for a timed-out job (`error_type: "Timeout"`, status
  `cancelled`). The `error` text is for the caller only and may quote the request, so don't log it; log
  `error_type`.
- `expires_in_s` appears once the job finished.
- `result` appears only when `done`.

**Progress** is whatever the engine reports, as `stage` (string), `step` / `total` (ints) and `detail` (string):

| Job | What progress shows |
|---|---|
| Any, before the engine starts | `stage: "waiting for sa3"`, `"waiting for moss-voice"`, or `"writing prompt"` for an image with `brief` |
| Engine starting | `stage: "loading"` |
| Image | `stage: "sampling"` with diffusion `step` / `total` |
| SA3 | `step` / `total` count takes; `detail` gives the step within the take |
| Voice | `step` / `total` count takes; then `stage: "transcribing"` when `check` is on |

Progress isn't monotonic across stages, so treat it as display only.

**Result metadata** (`result.*` and per item):

| Domain | Fields |
|---|---|
| Image | `model`, `seed`, `revised_prompt` (the prompt actually rendered; with `brief`, the director's text); item `format`, `seed` |
| Sound | as in the example |
| Voice | `model`, `engine` (`voicegen` \| `tts`), `kind`, `loop: false`, `seconds`, `sample_rate`, `reference_seconds` (tts); items carry `seed`, `seconds`, `lufs`, `true_peak_db`, `reject`, and with `check` also `transcript`, `wer` |

Takes with no audio at all are dropped. If none are left, the job fails with
`error_type: "RuntimeError"` ("no usable take (...QC reasons...)"). Takes that fail QC are still returned, with
non-empty `reject`.

## Fetch: `GET /v1/oneshot/jobs/<id>/result[?index=i&format=...]`

Returns the raw bytes of result `index` (default 0) with `Cache-Control: no-store`.

- **Single fetch:** a successful response drops those bytes. Fetching the same index again gives `410`. When every
  index has been fetched, the job disappears and its status gives `404`. If the connection breaks mid-send, the
  bytes stay until the TTL.
- Error codes: `409` if the job isn't `done` (the body carries the job view), `400` for a bad index or format, `404`
  for an unknown or expired job.
- Image query: `format=png|webp|jpg`, `max=<px>` (16-8192, longest side), `quality=1-100`. With none of them you get
  the stored bytes in the submit `format`.
- Sound and voice query: `format=wav` (default, sample-exact) or `mp3|m4a` (encoded in memory; `m4a` is fragmented MP4
  / AAC; both add 20-40 ms of encoder padding, so they aren't for loops), and `bitrate=128k`.

Response headers:

| Header | When |
|---|---|
| `Content-Type`, `Content-Length` | always |
| `X-Job-Id`, `X-Index`, `X-Count` | always |
| `X-Remaining` | always: indexes still unfetched after this one |
| `X-Model`, `X-Seed` | always |
| `X-Duration` (s), `X-Loop`, `X-Sample-Rate` | audio |

The prompt is **never** sent in a header. It is only in the JSON `revised_prompt`.

## Cancel / delete

- `POST /v1/oneshot/jobs/<id>/cancel` cancels a queued job, or a running one within one step. It answers with the job
  view. The status stays readable (`cancelled`) until the TTL. Cancelling a finished job changes nothing.
- `DELETE /v1/oneshot/jobs/<id>` cancels the job if it's still running and drops everything held for it now. It
  answers `{"job_id", "deleted": true}`; after that the job gives `404`.

## Health: `GET /v1/health`

The existing fields are unchanged: `ok`, `service`, `api`, `pid`, `uptime_s`, `busy`, `queue_length`, `lanes`,
`loaded`, `engines`, `system_free_percent`, `models.image`, `models.sound` and `remote`. `models.sound` still
describes the **MOSS** library path `/v1/sound`.

New fields:

```json
{
  "lanes": {"gen": {"running": {"kind": "oneshot.sound", "remote": false, "oneshot": true, "elapsed_s": 1.2},
                    "queued": 1, "busy": true, "queue_length": 1},
            "director": {"running": null, "queued": 0, "busy": false, "queue_length": 0}},
  "engines": {"sa3": {"running": true, "busy": true, "loaded": true, "detail": {"dit": ["sm-sfx"], "...": "..."},
                      "est_gb": 11.0, "idle_s": 3}},
  "models": {"sa3": {"sa3-small": true, "sa3-medium": true},
             "voice": {"moss-voicegen": true, "moss-tts": true}},
  "generators": {
    "image/qwen-image-turbo": {"kind": "image", "engine": "qwen-image", "available": true, "loaded": false,
                               "busy": false, "memory_gb": 64.0, "lane": "gen", "endpoint": "/v1/oneshot/image"},
    "image/qwen-image-base": {"...": "..."},
    "sound/sa3-small": {"...": "..."}, "sound/sa3-medium": {"...": "..."},
    "voice/moss-voicegen": {"...": "..."}, "voice/moss-tts": {"...": "..."}
  },
  "oneshot": {"active": 1, "max_active": 8, "held_jobs": 0, "held_bytes": 0, "max_held_bytes": 1073741824,
              "result_ttl_s": 600.0, "accepting": true}
}
```

What the new fields mean:

- `generators`: keys use rooster-router's model names.
  - `available` means the weights and environment are installed. For images it also requires the base pipeline repo.
  - `loaded` means the engine process is running. `busy` means it is rendering now.
  - `memory_gb` is the daemon's eviction estimate.
  - Generators that share an engine share `loaded` and `busy`: both SA3 models run on `sa3`, both voice models on
    `moss-voice`, and all three image models on `qwen-image`.
- `engines.<name>`:
  - `loaded` is the same as `running`.
  - `detail` is the worker's own report of what it holds, and its shape varies by engine. For example, SA3 reports
    its DiTs, decoders and T5Gemma; the moss-voice worker reports which checkpoint is resident.
- `lanes.<lane>`: `busy` is true when a job is running on the lane. `queue_length` counts the jobs waiting behind it.
- `oneshot.accepting`: false means a submit would get `429` or `503` right now.
- `director` is the prompt-writing LLM, about 36 GB with the default model. By default it stays loaded next to
  `qwen-image`; if `exclusive_engines` lists both, starting either one stops the other.

## Unload: `POST /v1/unload`

Body `{"engines": ["sa3", "moss-voice"]}`, or no body / `{}` for every idle engine. Engine names: `director`,
`qwen-image`, `sa3`, `moss-sfx`, `moss-voice`.

The answer is `{"unloaded": [...], "busy": [...], "loaded": [...]}`:

- `busy` lists the requested engines that were rendering. They are **skipped, not interrupted**.
- `loaded` is what is still running afterwards.

Unknown names give `400`. This is the MCP tools' `unload_models`. Engines reload automatically on next use, and idle
engines unload by themselves after 20 minutes.
