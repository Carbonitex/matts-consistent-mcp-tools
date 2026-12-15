"""Sound service (daemon side): Stable Audio 3 (ui / sfx / ambience, default; MOSS-SoundEffect-v2 as the legacy
option), MOSS-VoiceGenerator (voice design) and MOSS-TTS-v1.5 (cloned lines / efforts), with director prompt writing
and measured take analysis.

Asset fields for sounds:
  prompt         ui/sfx/ambience: the caption sent to the sound-effect model; voice/line/effort: the words to speak
  spec.kind      ui | sfx | ambience | voice | line | effort
  spec.seconds   target length
  spec.voice_brief   voice description (voice design; VoiceGenerator fallback for lines)
  spec.instruction   delivery direction (line / effort)
  spec.voice_ref     ref of the chosen audition take that lines clone from (TTS engine)
  spec.engine        line/effort: tts (clone voice_ref, default when set) or voicegen
  spec.model         ui/sfx/ambience: sa3-small | sa3-medium | moss (unset = config.DEFAULT_SFX_MODEL[kind])

Every generated version records params.model, params.engine and params.license.
"""

from __future__ import annotations

import base64
import io
import math
import random
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from .. import config
from ..jobs import Job
from ..service_base import ServiceBase
from ..store import StoreError, parse_ref
from . import prompts as P

sys.path.insert(0, str(config.WORKERS))
import audio_post  # noqa: E402
import audio_qc  # noqa: E402

TOKENS_PER_SECOND = 12.5
BITRATE = {"effort": "64k", "line": "64k", "voice": "64k", "ui": "96k", "sfx": "96k", "ambience": "128k"}
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPLAY = shutil.which("ffplay") or "/opt/homebrew/bin/ffplay"
AUDIO_EXT = (".wav", ".flac", ".ogg", ".mp3", ".m4a", ".aiff", ".aif")


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def max_tokens(seconds: float, n_vq: int) -> int:
    return int(math.ceil((seconds * 2 + 3) * TOKENS_PER_SECOND)) + n_vq + 16


class SoundService(ServiceBase):
    domain = "sound"
    spec_keys = ("kind", "seconds", "voice_brief", "instruction", "voice_ref", "engine", "model")

    def probe(self, data: bytes, ext: str) -> dict:
        import soundfile as sf

        if ext not in AUDIO_EXT:
            raise StoreError(f"unsupported audio type {ext} ({', '.join(AUDIO_EXT)})")
        try:
            info = sf.info(io.BytesIO(data))
            return {"seconds": round(info.duration, 3), "sample_rate": info.samplerate, "channels": info.channels}
        except Exception:
            return {}

    def models(self, params: dict | None = None) -> dict:
        def have(repo: str) -> bool:
            snap = config.snapshot(repo)
            return bool(snap and any(snap.glob("*.safetensors")) or snap and any(snap.glob("*/*.safetensors")))
        def have_sa3(files: list[str]) -> bool:
            snap = config.snapshot(config.SA3_REPO)
            return bool(snap and all((snap / f).exists() for f in files)
                        and Path(config.get("sa3_python")).exists() and Path(config.get("sa3_src")).is_dir())
        sfx = {}
        for name in ("sa3-small", "sa3-medium"):
            m = config.SFX_MODELS[name]
            sfx[name] = {"repo": m["repo"], "kinds": list(P.SFX_KINDS), "model": name, "engine": "sa3",
                         "default_for": [k for k, v in config.DEFAULT_SFX_MODEL.items() if v == name]
                         + (["variations (init_ref)"] if name == config.VARIATION_SFX_MODEL else []),
                         "steps": m["steps"], "cfg": m["cfg"], "license": m["license"], "about": m["about"],
                         "available": have_sa3(m["files"])}
        return {
            **sfx,
            "moss-soundeffect": {"repo": "OpenMOSS-Team/MOSS-SoundEffect-v2.0", "kinds": list(P.SFX_KINDS),
                                 "model": "moss", "engine": "moss-sfx", "legacy": True,
                                 "license": config.MOSS_SFX_LICENSE, "about": config.SFX_MODELS["moss"]["about"],
                                 "available": have("OpenMOSS-Team/MOSS-SoundEffect-v2.0")},
            "moss-voicegenerator": {"repo": "OpenMOSS-Team/MOSS-VoiceGenerator", "kinds": ["voice", "line", "effort"],
                                    "available": have("OpenMOSS-Team/MOSS-VoiceGenerator")},
            "moss-tts-v1.5": {"repo": "OpenMOSS-Team/MOSS-TTS-v1.5", "kinds": ["line", "effort"],
                              "available": have("OpenMOSS-Team/MOSS-TTS-v1.5")},
        }

    # ------------------------------------------------------------ measurements

    def measure(self, data: bytes, kind: str | None, target: float | None) -> dict:
        import soundfile as sf

        x, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=False)
        mono = x if x.ndim == 1 else x.mean(axis=1)
        m = {"seconds": round(len(mono) / sr, 3), "sample_rate": sr, "channels": 1 if x.ndim == 1 else x.shape[1]}
        lufs = audio_post.integrated_lufs(x, sr)
        m["lufs"] = round(lufs, 1) if math.isfinite(lufs) else None
        m["true_peak_db"] = round(audio_post.true_peak_db(x, sr), 1)
        if kind:
            m["reject"] = audio_qc.qc(x, sr, kind, float(target or P.DEFAULT_SECONDS.get(kind, 1.0)))
        return m

    # ------------------------------------------------------------ analyze

    def analyze(self, params: dict) -> dict:
        project = self.project(params)
        mode = params.get("mode") or "measure"
        if mode not in ("measure", "select"):
            raise StoreError("mode must be measure or select")
        targets = []
        for ref in self.refs(params.get("refs"), project):
            if ref.path:
                targets.append((ref.path, self.store.resolve(ref), None))
                continue
            a = self.store.require(ref.project, ref.id)
            vs = self.store.versions(ref.project, ref.id) if (ref.version is None and params.get("all_versions")) \
                else [self.store.resolve(ref)]
            targets += [(v["ref"], v, a) for v in vs]
        transcribe = params.get("transcribe")

        def run(job: Job) -> dict:
            rows = []
            speech = []
            for label, v, a in targets:
                job.check_cancel()
                spec = (a or {}).get("spec", {})
                kind = spec.get("kind")
                audio = self.store.data(v)
                m = self.measure(audio, kind, spec.get("seconds"))
                row = {"ref": label, "kind": kind, "target_seconds": spec.get("seconds"), **m}
                text = (a or {}).get("prompt") if kind in P.VOICE_KINDS else None
                if transcribe or (transcribe is None and kind in ("voice", "line")):
                    speech.append((row, audio, text))
                rows.append(row)
            if speech:
                job.update(stage="transcribing")
                with self.residency.use("moss-voice") as eng:
                    job.on_cancel.append(eng.cancel)
                    tr = eng.call("transcribe", {"audios_b64": [b64(x) for _, x, _ in speech]})["transcripts"]
                for (row, _, text), t in zip(speech, tr):
                    row["transcript"] = t
                    if text:
                        row["wer"] = round(audio_qc.wer(text, t), 3)
            for (label, v, a), row in zip(targets, rows):
                if v.get("project") and params.get("save", True):
                    self.store.set_version_fields(v["project"], v["id"], v["version"], metrics={
                        k: row[k] for k in ("seconds", "lufs", "true_peak_db", "reject", "transcript", "wer") if k in row})
            out = {"mode": mode, "takes": rows}
            if mode == "select" and len(rows) > 1:
                intents = {}
                for label, v, a in targets:
                    if a:
                        intents[f"{a['project']}:{a['id']}"] = {"prompt": a["prompt"], **a["spec"]}
                import json
                user = (f"{params.get('task') or 'Rank these takes from best to worst.'}\n\nIntended:\n"
                        f"{json.dumps(intents, indent=1)}\n\nTakes (measurements):\n{json.dumps(rows, indent=1)}")
                res = self.director(lambda d: d.chat(P.SELECT_SYSTEM, user, schema=P.SELECT_SCHEMA, temperature=0.2,
                                                     reasoning=bool(params.get("reasoning"))))
                out.update(res)
                if params.get("apply_selection") and res.get("best"):
                    try:
                        best = parse_ref(res["best"], project)
                        if best.version and not best.path:
                            self.store.upsert(best.project, best.id, selected_version=best.version)
                            out["applied_selection"] = str(best)
                    except StoreError as e:
                        out["apply_error"] = str(e)
            return out

        lane = "director" if mode == "select" else "gen"
        return self.job_submit("sound.analyze", lane, run, {"project": project, "mode": mode, "takes": len(targets)})

    # ------------------------------------------------------------ prompts

    def prompts(self, params: dict) -> dict:
        project = self.project(params)
        items = params.get("items") or []
        if not items:
            raise StoreError("no items")
        for it in items:
            if not it.get("id"):
                raise StoreError("every item needs an id")
        context = self.context_text(params, project)
        save = params.get("save", True)

        def one(it: dict) -> dict:
            a = self.store.get(project, it["id"])
            spec = {**(a["spec"] if a else {}), **self.spec_from(it)}
            kind = spec.get("kind")
            if kind not in P.KINDS:
                raise StoreError(f"{it['id']}: kind must be one of {', '.join(P.KINDS)}")
            brief = it.get("brief") or (a or {}).get("brief")
            current = (a or {}).get("prompt")
            if not brief and not current and not it.get("text"):
                raise StoreError(f"{it['id']}: give a brief")
            voice_info = ""
            if spec.get("voice_ref"):
                vr = parse_ref(spec["voice_ref"], project)
                va = self.store.get(vr.project, vr.id) if not vr.path else None
                if va:
                    voice_info = f"Voice reference {vr}: brief {va['spec'].get('voice_brief') or va['brief'] or '?'}"
            lines = [
                context,
                f"SOUND: {project}:{it['id']}  kind={kind}" + (f"  seconds={spec['seconds']}" if spec.get("seconds") else ""),
                f"BRIEF: {brief}" if brief else "",
                f"EXACT WORDS TO SPEAK (keep them): {it['text']}" if it.get("text") else "",
                f"VOICE BRIEF: {spec['voice_brief']}" if spec.get("voice_brief") else "",
                voice_info,
                f"CURRENT PROMPT (revise it): {current}" if current and it.get("feedback") else "",
                f"FEEDBACK TO ADDRESS: {it['feedback']}" if it.get("feedback") else "",
                f"EXTRA INSTRUCTIONS: {params['instructions']}" if params.get("instructions") else "",
                "Write it now.",
            ]
            res = self.director(lambda d: d.chat(P.prompt_system(spec.get("model")), "\n\n".join(x for x in lines if x),
                                                 schema=P.PROMPT_SCHEMA, temperature=0.7,
                                                 reasoning=bool(params.get("reasoning"))))
            prompt = (it.get("text") or res.get("prompt") or "").strip()
            neg = (res.get("negative_prompt") or "").strip() if kind in P.SFX_KINDS else ""
            upd = {"kind": kind}
            if not spec.get("seconds"):
                upd["seconds"] = float(res.get("seconds") or P.DEFAULT_SECONDS[kind])
            if kind == "voice" or (kind in ("line", "effort") and res.get("voice_brief") and not spec.get("voice_brief")):
                if res.get("voice_brief"):
                    upd["voice_brief"] = res["voice_brief"].strip()
            if kind in ("line", "effort") and res.get("instruction"):
                upd["instruction"] = res["instruction"].strip()
            out = {"ref": f"{project}:{it['id']}", "kind": kind, "prompt": prompt, "notes": res.get("notes", ""),
                   **({"negative_prompt": neg} if neg else {}), **{k: v for k, v in upd.items() if k != "kind"}}
            if save:
                self.store.upsert(project, it["id"], prompt=prompt, negative_prompt=neg or None, brief=it.get("brief"),
                                  spec={**self.spec_from(it), **upd}, prompt_author="director",
                                  prompt_meta={"feedback": it.get("feedback"), "notes": out["notes"]})
            return out

        return self.job_submit("sound.prompts", "director",
                               lambda job: {"prompts": self.item_loop(job, items, one)},
                               {"project": project, "items": len(items)})

    # ------------------------------------------------------------ generate

    def generate(self, params: dict) -> dict:
        project = self.project(params)
        items = params.get("items") or []
        if not items:
            raise StoreError("no items")
        defaults = self.store.project(project)["defaults"]
        plans = []
        for it in items:
            if not it.get("id"):
                raise StoreError("every item needs an id")
            a = self.store.get(project, it["id"])
            init = None
            if it.get("init_ref"):  # audio-to-audio variation of an existing take ("id@3", "project:id@3", path)
                init_v = self.store.resolve(parse_ref(it["init_ref"], project))
                init_a = self.store.get(init_v["project"], init_v["id"]) if init_v.get("project") else None
                init_data = self.store.data(init_v)
                init_secs = (init_v.get("metrics") or {}).get("seconds") \
                    or self.probe(init_data, init_v["ext"]).get("seconds")
                it = dict(it)
                if init_a:  # a new id inherits what it varies: kind, caption, negative prompt
                    if not it.get("kind") and not (a and a["spec"].get("kind")):
                        it["kind"] = init_a["spec"].get("kind")
                    if not it.get("prompt") and not (a and a["prompt"]):
                        it["prompt"] = init_a["prompt"]
                    if not it.get("negative_prompt") and not (a and a["negative_prompt"]) and init_a["negative_prompt"]:
                        it["negative_prompt"] = init_a["negative_prompt"]
                init = {"ref": init_v["ref"], "data": init_data, "seconds": init_secs}
            if it.get("prompt") or it.get("brief") or self.spec_from(it) or not a:
                a = self.store.upsert(project, it["id"], prompt=it.get("prompt"), brief=it.get("brief"),
                                      negative_prompt=it.get("negative_prompt"), spec=self.spec_from(it),
                                      prompt_author="generate_sounds")
            spec = a["spec"]
            kind = spec.get("kind")
            if kind not in P.KINDS:
                raise StoreError(f"{it['id']}: set kind ({', '.join(P.KINDS)})")
            if init and kind not in P.SFX_KINDS:
                raise StoreError(f"{it['id']}: init_ref variations are for ui / sfx / ambience only")
            prompt = a["prompt"]
            if not prompt:
                raise StoreError(f"{it['id']}: no prompt/text (pass one, or run generate_prompts first)")
            seconds = float(spec.get("seconds") or P.DEFAULT_SECONDS[kind])
            if init and init["seconds"] and not it.get("seconds"):
                seconds = round(float(init["seconds"]), 3)  # a variation keeps the reference's length
            count = int(it.get("count") or params.get("count") or defaults.get("count")
                        or (4 if kind in P.SFX_KINDS else 3))
            seed = it.get("seed", params.get("seed"))
            seed = int(seed) if seed is not None else random.randrange(1, 2**31)
            plan = {"id": it["id"], "kind": kind, "prompt": prompt, "seconds": seconds, "count": count, "seed": seed,
                    "select": bool(it.get("select"))}
            if kind in P.SFX_KINDS:
                model = (it.get("model") or params.get("model") or spec.get("model")
                         or (config.VARIATION_SFX_MODEL if init else config.DEFAULT_SFX_MODEL[kind]))
                if model not in config.SFX_MODELS:
                    raise StoreError(f"{it['id']}: model must be one of {', '.join(config.SFX_MODELS)}")
                m = config.SFX_MODELS[model]
                cfg = it.get("cfg") if it.get("cfg") is not None else params.get("cfg")
                plan.update(model=model, engine=m["engine"], license=m["license"],
                            negative_prompt=a["negative_prompt"] or P.default_negative(kind, model),
                            steps=int(it.get("steps") or params.get("steps") or m["steps"]),
                            cfg=float(cfg if cfg is not None else m["cfg"]))
                if m["engine"] == "sa3":
                    plan.update(variant=m["variant"], decoder=m["decoder"])
                    if init:
                        vs = it.get("variation_strength", params.get("variation_strength"))
                        vs = float(vs) if vs is not None else 0.5
                        if not 0.01 <= vs <= 1.0:
                            raise StoreError(f"{it['id']}: variation_strength must be 0.01-1.0 (0.4-0.6 works best)")
                        plan.update(init_ref=init["ref"], init_b64=b64(init["data"]), variation_strength=vs)
                        if it.get("inpaint_range"):
                            r = [float(x) for x in it["inpaint_range"]]
                            if len(r) != 2 or not 0 <= r[0] < r[1]:
                                raise StoreError(f"{it['id']}: inpaint_range is [start, end] seconds")
                            plan["inpaint_range"] = r
                    elif it.get("inpaint_range"):
                        raise StoreError(f"{it['id']}: inpaint_range needs init_ref")
                elif init:
                    raise StoreError(f"{it['id']}: init_ref variations need an SA3 model (sa3-medium / sa3-small)")
            else:
                engine = it.get("engine") or spec.get("engine") or ("tts" if spec.get("voice_ref") and kind != "voice"
                                                                    else "voicegen")
                if kind == "voice":
                    engine = "voicegen"
                req = {"engine": engine, "text": prompt, "kind": kind, "seconds": seconds,
                       "whisper": kind in ("voice", "line"), "wer_threshold": float(params.get("wer_threshold") or 0.25)}
                if engine == "tts":
                    if not spec.get("voice_ref"):
                        raise StoreError(f"{it['id']}: TTS needs voice_ref (a chosen voice take)")
                    ref_v = self.store.resolve(parse_ref(spec["voice_ref"], project))
                    req["reference_b64"] = b64(self.store.data(ref_v))
                    req["reference"] = ref_v["ref"]
                    req["max_new_tokens"] = max_tokens(seconds, 32)
                else:
                    brief = spec.get("voice_brief") or (a["brief"] if kind == "voice" else None)
                    if spec.get("voice_ref") and not brief:
                        vr = parse_ref(spec["voice_ref"], project)
                        va = self.store.get(vr.project, vr.id)
                        brief = va and (va["spec"].get("voice_brief") or va["brief"])
                    if not brief:
                        raise StoreError(f"{it['id']}: VoiceGenerator needs a voice_brief")
                    instr = " ".join(x.strip().rstrip(".") + "." for x in [brief, spec.get("instruction")] if x)
                    req["instruction"] = instr
                    req["max_new_tokens"] = max_tokens(max(seconds, 8.0) if kind == "voice" else seconds, 16)
                if kind == "effort":
                    req["tokens"] = max(4, round(seconds * TOKENS_PER_SECOND))
                plan.update(worker="moss-voice", request=req, engine=engine)
            plans.append(plan)

        def run(job: Job) -> dict:
            results = []
            total = sum(p["count"] for p in plans)
            done = 0
            for p in plans:
                job.check_cancel()
                job.update(clips_done=done, clips_total=total, current=p["id"], stage="queued")
                try:
                    versions = self.store.reserve_versions(project, p["id"], p["count"])
                    eng_name = p["engine"] if p["kind"] in P.SFX_KINDS else "moss-voice"
                    with self.residency.use(eng_name) as eng:
                        job.on_cancel.append(eng.cancel)

                        def on_event(ev, p=p):
                            job.update(current=p["id"], **{k: ev[k] for k in ("stage", "step", "total", "detail")
                                                           if k in ev})

                        if eng_name == "sa3":
                            res = eng.call("generate", {
                                "variant": p["variant"], "prompt": p["prompt"], "negative_prompt": p["negative_prompt"],
                                "kind": p["kind"], "seconds": p["seconds"], "seed": p["seed"], "steps": p["steps"],
                                "cfg": p["cfg"], "count": len(versions),
                                **({"init_audio_b64": p["init_b64"], "init_noise_level": p["variation_strength"]}
                                   if "init_b64" in p else {}),
                                **({"inpaint_range": p["inpaint_range"]} if "inpaint_range" in p else {})},
                                on_event=on_event)
                        elif eng_name == "moss-sfx":
                            res = eng.call("generate", {
                                "prompt": p["prompt"], "negative_prompt": p["negative_prompt"], "kind": p["kind"],
                                "seconds": p["seconds"], "seed": p["seed"], "steps": p["steps"], "cfg": p["cfg"],
                                "count": len(versions)}, on_event=on_event)
                        else:
                            req = {k: x for k, x in p["request"].items() if k != "reference"}
                            res = eng.call("generate", {**req, "seed": p["seed"], "count": len(versions)},
                                           on_event=on_event)
                    for v, take in zip(versions, res["takes"]):
                        if not take.get("wav_b64"):
                            results.append({"ref": f"{project}:{p['id']}@{v}", "error": ", ".join(take["reject"])})
                            continue
                        params_rec = {"engine": p["engine"], "prompt": p["prompt"], "seed": take.get("seed"),
                                      "kind": p["kind"], "seconds": p["seconds"]}
                        for k in ("model", "negative_prompt", "steps", "cfg", "variant", "decoder", "init_ref",
                                  "variation_strength", "inpaint_range", "license"):
                            if k in p:
                                params_rec[k] = p[k]
                        if p.get("engine") == "sa3":
                            params_rec["negative_prompt_active"] = p["cfg"] != 1.0
                            params_rec["sample_rate"] = res.get("sample_rate")
                            if take.get("pre_peak") is not None:
                                params_rec["pre_peak"] = take["pre_peak"]
                        if "request" in p:
                            params_rec.update({k: p["request"][k] for k in ("instruction", "reference") if k in p["request"]})
                        metrics = {k: take[k] for k in ("seconds", "lufs", "true_peak_db", "reject", "transcript", "wer")
                                   if k in take}
                        ver = self.store.add_version(project, p["id"], v, base64.b64decode(take["wav_b64"]), ".wav",
                                                     base64.b64decode(take["raw_b64"]), "generated",
                                                     params=params_rec, metrics=metrics)
                        results.append({"ref": ver["ref"], "url": ver["url"], **metrics})
                    if p["select"]:
                        ok = [r for r in results if r.get("ref", "").startswith(f"{project}:{p['id']}@")
                              and not r.get("reject") and "error" not in r]
                        if ok:
                            self.store.upsert(project, p["id"], selected_version=int(ok[0]["ref"].rsplit("@", 1)[1]))
                except Exception as e:
                    if job.cancel_event.is_set():
                        break
                    results.append({"ref": f"{project}:{p['id']}", "error": f"{type(e).__name__}: {e}"})
                done += p["count"]
            job.update(clips_done=done, stage="done")
            return {"clips": results}

        return self.job_submit("sound.generate", "gen", run,
                               {"project": project, "clips": sum(p["count"] for p in plans)})

    # ------------------------------------------------------------ export / play

    def export(self, params: dict) -> dict:
        project = self.project(params)
        out, errors = [], []
        for it in params.get("items") or []:
            try:
                v = self.store.resolve(parse_ref(it["ref"], project))
                a = self.store.get(v["project"], v["id"]) if v.get("project") else None
                kind = (a or {}).get("spec", {}).get("kind", "sfx")
                dest = Path(it["dest"]).expanduser()
                if it["dest"].endswith("/") or dest.is_dir():
                    dest = dest / f"{v['id']}.ogg"
                if dest.exists() and not it.get("overwrite", params.get("overwrite", False)):
                    raise StoreError(f"{dest} exists (pass overwrite=true)")
                dest.parent.mkdir(parents=True, exist_ok=True)
                ext = dest.suffix.lower()
                audio = self.store.data(v)
                if ext == v["ext"] and not it.get("sample_rate"):
                    dest.write_bytes(audio)
                else:
                    cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", "pipe:0"]
                    if ext in (".ogg", ".opus"):
                        cmd += ["-c:a", "libopus", "-b:a", it.get("bitrate") or BITRATE.get(kind, "96k"), "-ar", "48000"]
                    elif ext == ".mp3":
                        cmd += ["-c:a", "libmp3lame", "-b:a", it.get("bitrate") or "192k"]
                    elif ext == ".m4a":
                        cmd += ["-c:a", "aac", "-b:a", it.get("bitrate") or "160k"]
                    if it.get("sample_rate"):
                        cmd += ["-ar", str(int(it["sample_rate"]))]
                    cmd.append(str(dest))
                    r = subprocess.run(cmd, input=audio, capture_output=True)
                    if r.returncode != 0:
                        raise StoreError(f"ffmpeg failed: {r.stderr.decode(errors='replace').strip()[:300]}")
                out.append({"ref": v["ref"], "dest": str(dest)})
            except (StoreError, KeyError, OSError) as e:
                errors.append({"item": it.get("ref"), "error": str(e)})
        return {"exported": out, **({"errors": errors} if errors else {})}

    def play(self, params: dict) -> dict:
        project = self.project(params)
        files = [(self.store.resolve(parse_ref(r, project))) for r in params.get("refs") or []]

        def run():  # decoded in memory and piped to ffplay: nothing is written to disk
            for v in files:
                subprocess.run([FFPLAY, "-nodisp", "-autoexit", "-loglevel", "error", "-i", "pipe:0"],
                               input=self.store.data(v), capture_output=True)
                if params.get("gap"):
                    subprocess.run(["sleep", str(float(params["gap"]))])
        threading.Thread(target=run, daemon=True).start()
        return {"playing": [v["ref"] for v in files]}
