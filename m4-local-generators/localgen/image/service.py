"""Image service (daemon side): Qwen-Image 2.1 generation + director prompt writing and image analysis."""

from __future__ import annotations

import base64
import io
import random
from pathlib import Path

from .. import config
from ..jobs import Job
from ..service_base import ServiceBase
from ..store import StoreError, parse_ref
from . import prompts as P

DEFAULT_SIZE = (1024, 1024)  # aspect only when no width/height is given

# One-shot API "vary" levels: director sampling temperature and how hard it is pushed to reinterpret the brief.
VARY_TEMPERATURE = {0: 0.7, 1: 0.85, 2: 1.0, 3: 1.15}
VARY_TEXT = {
    1: "VARIATION: this is one of several takes on the same brief. Keep the core concept, but choose your own specific "
       "details (pose, framing, background, props, colours) instead of the most obvious ones.",
    2: "VARIATION: this is one of several independent takes on the same brief. Read it fresh and commit to your own "
       "distinct interpretation: decide the specific subject details, setting, composition and camera angle, "
       "lighting, palette and mood yourself, filling everything the brief leaves open with a bold, specific choice. "
       "Avoid the most obvious, generic reading.",
}
VARY_TEXT[3] = VARY_TEXT[2] + (" Push it further: be surprising and unconventional while still satisfying everything "
                               "the brief states explicitly.")
VARY_HINTS = [
    "extreme close-up", "wide establishing shot", "low camera angle looking up", "overhead bird's-eye view",
    "dutch tilt", "over-the-shoulder framing", "symmetrical centred composition", "off-centre rule-of-thirds framing",
    "golden hour sunlight", "harsh midday sun", "neon-lit night", "candlelight", "soft overcast light",
    "dramatic rim lighting", "moonlight", "foggy atmosphere", "rain and wet reflections", "snowfall",
    "muted desaturated palette", "vivid saturated colours", "monochrome with one accent colour", "warm amber tones",
    "cool blue-green tones", "melancholic mood", "joyful energetic mood", "eerie unsettling mood", "serene calm mood",
    "cinematic film still", "vintage film photo", "painterly illustration", "shallow depth of field", "motion blur",
]


def thumb_bytes(data: bytes, max_side: int, png: bool = False) -> tuple[bytes, str]:
    """Downscaled copy for previews: PNG when there is alpha (or png=True), else JPEG. Returns (bytes, format)."""
    from PIL import Image

    im = Image.open(io.BytesIO(data))
    im.load()
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA" if "A" in im.mode or im.mode == "P" else "RGB")
    im.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    if im.mode == "RGBA" or png:
        im.save(buf, "PNG", optimize=True)
        return buf.getvalue(), "png"
    im.save(buf, "JPEG", quality=88)
    return buf.getvalue(), "jpeg"


def snap(v: float, multiple: int = 32) -> int:
    return max(multiple * 8, int(round(v / multiple)) * multiple)


def render_size(target: tuple[int, int] | None, max_mp: float, min_side: int = 768) -> tuple[int, int]:
    """Render with the short edge >= min_side, capped at max_mp megapixels, same aspect as the target, on a 32px grid.
    Step time grows faster than pixel count on MPS (turbo: 768x768 ~5.4 s/step, 1024x1024 ~13.5 s/step), so the
    default cap is 1.0 MP; small targets (icons) still render at >= 768 px for detail."""
    w, h = target or DEFAULT_SIZE
    scale = max(1.0, min_side / min(w, h))
    if w * h * scale * scale > max_mp * 1e6:
        scale = (max_mp * 1e6 / (w * h)) ** 0.5
    return snap(w * scale), snap(h * scale)


class ImageService(ServiceBase):
    domain = "image"
    spec_keys = ("width", "height", "alpha", "tileable", "references", "model")

    def probe(self, data: bytes, ext: str) -> dict:
        from PIL import Image

        try:
            with Image.open(io.BytesIO(data)) as im:
                return {"size": list(im.size), "mode": im.mode}
        except Exception as e:
            raise StoreError(f"not an image ({e})")

    def thumbs(self, params: dict) -> dict:
        """Previews for the MCP servers (they never touch library files): [{ref, format, data (base64)}]."""
        project = self.project(params)
        side = max(64, min(2048, int(params.get("max_side") or 768)))
        out = []
        for s in (params.get("refs") or [])[:16]:
            try:
                v = self.store.resolve(parse_ref(s, project))
                data, fmt = thumb_bytes(self.store.data(v), side)
                out.append({"ref": v["ref"], "format": fmt, "data": base64.b64encode(data).decode()})
            except StoreError as e:
                out.append({"ref": s, "error": str(e)})
        return {"images": out}

    def models(self, params: dict | None = None) -> dict:
        return {name: {"about": m["about"], "file": Path(f).name if (f := config.image_model_file(name)) else None,
                       "available": bool(f)} for name, m in config.IMAGE_MODELS.items()}

    # ------------------------------------------------------------ analyze

    def analyze(self, params: dict) -> dict:
        project = self.project(params)
        mode = params.get("mode") or "describe"
        if mode not in ("describe", "compare", "select"):
            raise StoreError("mode must be describe, compare or select")
        targets = []  # (label, version dict, asset or None)
        for ref in self.refs(params.get("refs"), project):
            if ref.path:
                targets.append((ref.path, self.store.resolve(ref), None))
                continue
            a = self.store.require(ref.project, ref.id)
            if ref.version is None and params.get("all_versions"):
                vs = self.store.versions(ref.project, ref.id)
                if not vs:
                    raise StoreError(f"{ref.project}:{ref.id} has no versions")
                targets += [(v["ref"], v, a) for v in vs]
            else:
                v = self.store.resolve(ref)
                targets.append((v["ref"], v, a))
        if not targets:
            raise StoreError("nothing to analyze")
        if mode != "describe" and len(targets) > 12:
            raise StoreError("compare/select take at most 12 images per call")
        task = (params.get("task") or "").strip()
        reasoning = bool(params.get("reasoning"))
        save = params.get("save", mode == "describe")

        def intent(a: dict | None, v: dict) -> str:
            p = (v.get("params") or {}).get("prompt") or (a or {}).get("prompt")
            b = (a or {}).get("brief")
            return " ".join(x for x in [f"Brief: {b}" if b else "", f"Prompt used: {p}" if p else ""] if x)

        def run(job: Job) -> dict:
            if mode == "describe":
                def one(t):
                    label, v, a = t
                    job.update(current=label)
                    want = task or ("Describe this image in detail: subject, composition, style, palette, lighting, "
                                    "any text, and visible flaws or artefacts. If an intended prompt is given, say "
                                    "how well the image matches it and what is missing.")
                    ctx = intent(a, v)
                    text = self.director(lambda d: d.chat(P.ANALYZE_SYSTEM, f"{want}\n\n{ctx}".strip(),
                                                          [(label, self.store.data(v))], reasoning=reasoning))
                    if save and v.get("project"):
                        self.store.set_version_fields(v["project"], v["id"], v["version"], analysis=text)
                    return {"ref": label, "analysis": text}
                return {"mode": mode, "results": self.item_loop(job, targets, one)}

            intents = "\n".join(f"- {label}: {intent(a, v) or '(no recorded prompt)'}" for label, v, a in targets)
            images = [(label, self.store.data(v)) for label, v, a in targets]
            job.update(current=f"{len(images)} images")
            if mode == "compare":
                want = task or "Compare these images: how they differ, which is strongest and why."
                text = self.director(lambda d: d.chat(P.ANALYZE_SYSTEM, f"{want}\n\nIntended prompts:\n{intents}",
                                                      images, reasoning=reasoning))
                return {"mode": mode, "analysis": text}
            want = task or ("Rank these candidates from best to worst for the intended use. Score each 0-10 for "
                            "overall quality and prompt adherence.")
            res = self.director(lambda d: d.chat(
                P.ANALYZE_SYSTEM, f"{want}\nUse each image's label exactly as the 'ref' value and for 'best'.\n\n"
                f"Intended prompts:\n{intents}", images, schema=P.SELECT_SCHEMA, reasoning=reasoning,
                temperature=0.3))
            if params.get("apply_selection") and res.get("best"):
                try:
                    best = parse_ref(res["best"], project)
                    if best.version and not best.path:
                        self.store.upsert(best.project, best.id, selected_version=best.version)
                        res["applied_selection"] = f"{best.project}:{best.id}@{best.version}"
                except StoreError as e:
                    res["apply_error"] = str(e)
            return {"mode": mode, **res}

        return self.job_submit("image.analyze", "director", run,
                               {"project": project, "mode": mode, "images": len(targets)})

    # ------------------------------------------------------------ prompts

    def prompts(self, params: dict) -> dict:
        project = self.project(params)
        items = params.get("items") or []
        if not items:
            raise StoreError("no items")
        defaults = self.store.project(project)["defaults"]
        for it in items:  # validate up front
            if not it.get("id"):
                raise StoreError("every item needs an id")
            for r in it.get("references") or []:
                self.store.resolve(parse_ref(r, project))
        context = self.context_text(params, project)
        save = params.get("save", True)
        reasoning = bool(params.get("reasoning"))

        def one(it: dict) -> dict:
            a = self.store.get(project, it["id"])
            spec = {**(a["spec"] if a else {}), **self.spec_from(it)}
            for k in ("width", "height", "alpha", "tileable"):
                if k not in spec and k in defaults:
                    spec[k] = defaults[k]
            brief = it.get("brief") or (a or {}).get("brief")
            current = (a or {}).get("prompt")
            if not brief and not current:
                raise StoreError(f"{it['id']}: give a brief (no brief or prompt stored yet)")
            refs = it.get("references") if it.get("references") is not None else spec.get("references") or []
            images, ref_lines = [], []
            for n, r in enumerate(refs, 1):
                v = self.store.resolve(parse_ref(r, project))
                ra = self.store.get(v["project"], v["id"]) if v.get("project") else None
                desc = v.get("analysis") or (ra or {}).get("brief") or (ra or {}).get("prompt") or ""
                images.append((f"image {n} ({v['ref']}):", self.store.data(v)))
                ref_lines.append(f"- image {n} = {v['ref']}" + (f": {desc[:600]}" if desc else ""))
            show_current = it.get("show_latest") or (it.get("feedback") and it.get("show_latest") is not False)
            if show_current and a:
                vs = self.store.versions(project, it["id"])
                if vs:
                    images.append((f"CURRENT OUTPUT {vs[-1]['ref']} (for critique only, NOT passed to the image "
                                   "model):", self.store.data(vs[-1])))
            w, h = spec.get("width"), spec.get("height")
            lines = [
                context,
                f"ASSET: {project}:{it['id']}",
                f"BRIEF: {brief}" if brief else "",
                f"OUTPUT: {f'{w}x{h} px' if w and h else 'size not fixed'}; "
                f"{'TRANSPARENT background (alpha)' if spec.get('alpha') else 'opaque'}"
                f"{'; TILEABLE seamless texture' if spec.get('tileable') else ''}.",
                ("REFERENCES passed to the image model:\n" + "\n".join(ref_lines) + "\nThe prompt MUST name each of "
                 "them as 'image 1', 'image 2' ... and say what to take from it (character, style, pose, setting), "
                 "while still restating the key visual traits in words.")
                if ref_lines else "No reference images: the prompt must stand alone.",
                f"CURRENT PROMPT (revise it): {current}" if current and (it.get("feedback") or not it.get("brief")) else "",
                f"FEEDBACK TO ADDRESS: {it['feedback']}" if it.get("feedback") else "",
                f"EXTRA INSTRUCTIONS: {params['instructions']}" if params.get("instructions") else "",
                "Write the final Qwen-Image prompt now.",
            ]
            user = "\n\n".join(x for x in lines if x)
            res = self.director(lambda d: d.chat(P.prompt_system(bool(ref_lines)), user, images, schema=P.PROMPT_SCHEMA,
                                                 reasoning=reasoning, temperature=0.7))
            prompt = res["prompt"].strip()
            if spec.get("alpha"):
                prompt = P.ensure_alpha(prompt)
            if spec.get("tileable"):
                prompt = P.ensure_tile(prompt)
            out = {"ref": f"{project}:{it['id']}", "prompt": prompt, "negative_prompt": res.get("negative_prompt", ""),
                   "notes": res.get("notes", "")}
            if save:
                spec_upd = self.spec_from({**it, "references": refs or None})
                self.store.upsert(project, it["id"], prompt=prompt, negative_prompt=out["negative_prompt"],
                                  brief=it.get("brief"), spec=spec_upd, prompt_author="director",
                                  prompt_meta={"feedback": it.get("feedback"), "notes": out["notes"]})
            return out

        return self.job_submit("image.prompts", "director",
                               lambda job: {"prompts": self.item_loop(job, items, one)},
                               {"project": project, "items": len(items)})

    # ------------------------------------------------------------ generate

    def generate(self, params: dict) -> dict:
        project = self.project(params)
        items = params.get("items") or []
        if not items:
            raise StoreError("no items")
        defaults = self.store.project(project)["defaults"]
        tasks = []
        for it in items:
            if not it.get("id"):
                raise StoreError("every item needs an id")
            a = self.store.get(project, it["id"])
            spec = {**defaults, **(a["spec"] if a else {}), **self.spec_from(it)}
            prompt = it.get("prompt") or (a or {}).get("prompt")
            if not prompt:
                raise StoreError(f"{it['id']}: no prompt (pass one, or run generate_prompts first)")
            model = it.get("model") or params.get("model") or spec.get("model") or defaults.get("model") or "base"
            if model not in config.IMAGE_MODELS:
                raise StoreError(f"unknown model {model!r} ({', '.join(config.IMAGE_MODELS)})")
            model, swap_note = config.resolve_image_model(model)
            gguf = config.image_model_file(model)
            if not gguf:
                raise StoreError(config.image_model_missing(model))
            refs = it.get("references") if it.get("references") is not None else spec.get("references") or []
            ref_versions = [self.store.resolve(parse_ref(r, project)) for r in refs]
            if len(ref_versions) > 10:
                raise StoreError(f"{it['id']}: at most 10 reference images")
            alpha, tileable = bool(spec.get("alpha")), bool(spec.get("tileable"))
            if alpha:
                prompt = P.ensure_alpha(prompt)
            if tileable:
                prompt = P.ensure_tile(prompt)
            target = (int(spec["width"]), int(spec["height"])) if spec.get("width") and spec.get("height") else None
            max_mp, mp_note = config.resolve_megapixels(it.get("max_megapixels") or params.get("max_megapixels")
                                                         or defaults.get("max_megapixels"))
            if it.get("render_width") and it.get("render_height"):
                rw, rh = snap(it["render_width"]), snap(it["render_height"])
            else:
                rw, rh = render_size(target, max_mp)
            m = config.IMAGE_MODELS[model]
            count = int(it.get("count") or params.get("count") or defaults.get("count") or 1)
            seed = it.get("seed", params.get("seed"))
            base_seed = int(seed) if seed is not None else random.randrange(1, 2**31)
            negative = it.get("negative_prompt") or (a or {}).get("negative_prompt") or ""
            steps = int(it.get("steps") or params.get("steps") or m["steps"])
            cfg = float(it.get("cfg") or params.get("cfg") or m["cfg"])
            if it.get("prompt") or it.get("brief") or self.spec_from(it) or not a:
                self.store.upsert(project, it["id"], prompt=it.get("prompt"), brief=it.get("brief"),
                                  negative_prompt=it.get("negative_prompt"),
                                  spec={**self.spec_from(it), **({"references": refs} if it.get("references") is not None else {})},
                                  prompt_author="generate_images")
            for k in range(count):
                tasks.append({
                    "id": it["id"], "model": model, "gguf": gguf, "prompt": prompt, "negative_prompt": negative,
                    "refs": [str(r) for r in refs], "ref_versions": ref_versions, "alpha": alpha, "tileable": tileable,
                    "target": list(target) if target else None, "render": [rw, rh], "seed": base_seed + k,
                    "steps": m["steps"] if m["sigmas"] else steps, "cfg": cfg, "sigmas": m["sigmas"],
                    "scheduler_overrides": m.get("scheduler_overrides"), "trim": it.get("trim", True),
                    "select": bool(it.get("select")), "notes": [n for n in (swap_note, mp_note) if n],
                })
        base_dir = config.snapshot(config.QWEN_BASE_REPO)
        if not base_dir:
            raise StoreError(f"base pipeline repo {config.QWEN_BASE_REPO} not downloaded")

        def run(job: Job) -> dict:
            results = []
            with self.residency.use("qwen-image") as eng:
                job.on_cancel.append(eng.cancel)
                for n, t in enumerate(tasks):
                    job.check_cancel()
                    job.update(images_done=n, images_total=len(tasks), current=t["id"], stage="queued", step=0)
                    try:
                        (v,) = self.store.reserve_versions(project, t["id"], 1)
                        cond = [base64.b64encode(self.store.data(rv)).decode() for rv in t["ref_versions"]]

                        def on_event(ev, t=t, v=v):
                            job.update(current=f"{t['id']}@{v}", **{k: ev[k] for k in ("stage", "step", "total",
                                                                                     "detail") if k in ev})

                        res = eng.call("generate", {
                            "variant": t["model"], "gguf": t["gguf"], "base": str(base_dir), "prompt": t["prompt"],
                            "negative_prompt": t["negative_prompt"], "width": t["render"][0],
                            "height": t["render"][1], "steps": t["steps"], "cfg": t["cfg"], "sigmas": t["sigmas"],
                            "scheduler_overrides": t["scheduler_overrides"], "seed": t["seed"],
                            "images_b64": cond, "alpha": t["alpha"], "tileable": t["tileable"],
                            "target": t["target"], "trim": t["trim"],
                        }, on_event=on_event)
                        params_rec = {k: t[k] for k in ("model", "prompt", "negative_prompt", "refs", "alpha",
                                                        "tileable", "target", "render", "seed", "steps", "cfg")}
                        params_rec["transformer"] = Path(t["gguf"]).name
                        ver = self.store.add_version(project, t["id"], v, base64.b64decode(res.pop("png_b64")), ".png",
                                                     base64.b64decode(res.pop("raw_b64")), "generated",
                                                     params=params_rec,
                                                     metrics={"seconds": res["seconds"], "size": res["size"],
                                                              "mode": res["mode"], **res.get("notes", {})})
                        if t["select"]:
                            self.store.upsert(project, t["id"], selected_version=v)
                        results.append({"ref": ver["ref"], "url": ver["url"], "seconds": res["seconds"],
                                        "seed": t["seed"], "model": t["model"], **res.get("notes", {}),
                                        **({"note": "; ".join(t["notes"])} if t["notes"] else {})})
                    except Exception as e:
                        if job.cancel_event.is_set():
                            break
                        results.append({"ref": f"{project}:{t['id']}", "error": f"{type(e).__name__}: {e}"})
                job.update(images_done=len([r for r in results if "error" not in r]), stage="done")
            return {"images": results}

        models = sorted({t["model"] for t in tasks})
        return self.job_submit("image.generate", "gen", run,
                               {"project": project, "images": len(tasks), "models": models})

    # ------------------------------------------------------------ one-shot API (POST /generate-image)

    def oneshot(self, params: dict, prompt_only: bool = False):
        """Prompt (or brief -> director prompt) -> one image, returned in memory. Nothing touches the library: no
        asset, version, prompt history or kept job. project (optional) is read only, for its style guide and for
        library references. Returns the submitted ephemeral Job; its result is {"data": bytes, ...}.

        prompt_only: brief -> director prompt and nothing else (no Qwen-Image load); the result is {"prompt": ...}.
        Lets a client write a batch of prompts up front instead of swapping the director and the renderer per image."""
        prompt = (params.get("prompt") or "").strip()
        brief = (params.get("brief") or "").strip()
        if prompt_only and not brief:
            raise StoreError("give a brief: the director writes a prompt from it")
        if not prompt and not brief:
            raise StoreError("give a prompt (used as-is) or a brief (the director writes the prompt)")
        project = (params.get("project") or "").strip() or None
        model = params.get("model") or "base"
        if model not in config.IMAGE_MODELS:
            raise StoreError(f"unknown model {model!r} ({', '.join(config.IMAGE_MODELS)})")
        model, _ = config.resolve_image_model(model)
        gguf = config.image_model_file(model)
        if not gguf and not prompt_only:
            raise StoreError(config.image_model_missing(model))
        base_dir = config.snapshot(config.QWEN_BASE_REPO)
        if not base_dir and not prompt_only:
            raise StoreError(f"base pipeline repo {config.QWEN_BASE_REPO} not downloaded")
        refs: list[tuple[str, bytes]] = []
        for r in params.get("references") or []:
            if not project:
                raise StoreError("library references need a project")
            v = self.store.resolve(parse_ref(r, project))
            refs.append((v["ref"], self.store.data(v)))
        for n, b64 in enumerate(params.get("images") or [], 1):
            try:
                refs.append((f"uploaded image {n}", base64.b64decode(b64, validate=True)))
            except Exception:
                raise StoreError(f"images[{n - 1}] is not valid base64") from None
        if len(refs) > 10:
            raise StoreError("at most 10 reference images")
        fmt = (params.get("format") or "png").lower().lstrip(".")
        if fmt not in ("png", "webp", "jpg", "jpeg"):
            raise StoreError("format must be png, webp or jpg")
        alpha, tileable = bool(params.get("alpha")), bool(params.get("tileable"))
        w, h = params.get("width"), params.get("height")
        target = (int(w), int(h)) if w and h else None
        rw, rh = render_size(target, config.resolve_megapixels(params.get("max_megapixels"))[0])
        m = config.IMAGE_MODELS[model]
        seed = int(params["seed"]) if params.get("seed") is not None else random.randrange(1, 2**31)
        steps = m["steps"] if m["sigmas"] else int(params.get("steps") or m["steps"])
        style = self.store.project(project)["style_guide"] if project else None
        vary = params.get("vary")
        vary = 2 if vary is True else max(0, min(3, int(vary or 0)))

        def run(job: Job) -> dict:
            p = prompt
            if not p:
                job.update(stage="writing prompt")
                lines = [
                    f"PROJECT STYLE GUIDE:\n{style.strip()}" if style else "",
                    f"BRIEF: {brief}",
                    f"OUTPUT: {f'{w}x{h} px' if target else 'size not fixed'}; "
                    f"{'TRANSPARENT background (alpha)' if alpha else 'opaque'}"
                    f"{'; TILEABLE seamless texture' if tileable else ''}.",
                    ("REFERENCES passed to the image model:\n" + "\n".join(f"- image {n} = {label}" for n, (label, _)
                                                                           in enumerate(refs, 1))
                     + "\nThe prompt MUST name each of them as 'image 1', 'image 2' ... and say what to take from it, "
                     "while still restating the key visual traits in words.") if refs
                    else "No reference images: the prompt must stand alone.",
                    f"EXTRA INSTRUCTIONS: {params['instructions']}" if params.get("instructions") else "",
                    VARY_TEXT.get(vary, ""),
                    ("If they fit the brief, lean towards: " + "; ".join(random.sample(VARY_HINTS, 2))
                     + " (ignore any that conflict with it).") if vary >= 3 else "",
                    "Write the final Qwen-Image prompt now.",
                ]
                images = [(f"image {n} ({label}):", data) for n, (label, data) in enumerate(refs, 1)]
                res = self.director(lambda d: d.chat(P.prompt_system(bool(refs)), "\n\n".join(x for x in lines if x), images,
                                                     schema=P.PROMPT_SCHEMA, temperature=VARY_TEMPERATURE[vary],
                                                     seed=random.randrange(2**31)))
                p = res["prompt"].strip()
            if alpha:
                p = P.ensure_alpha(p)
            if tileable:
                p = P.ensure_tile(p)
            if prompt_only:
                return {"prompt": p}
            job.check_cancel()
            with self.residency.use("qwen-image") as eng:
                job.on_cancel.append(eng.cancel)
                res = eng.call("generate", {
                    "variant": model, "gguf": gguf, "base": str(base_dir), "prompt": p, "negative_prompt": "",
                    "width": rw, "height": rh, "steps": steps, "cfg": m["cfg"], "sigmas": m["sigmas"],
                    "scheduler_overrides": m.get("scheduler_overrides"), "seed": seed,
                    "images_b64": [base64.b64encode(d).decode() for _, d in refs], "alpha": alpha,
                    "tileable": tileable, "target": list(target) if target else None,
                    "trim": params.get("trim", True),
                }, on_event=lambda ev: job.update(**{k: ev[k] for k in ("stage", "step", "total") if k in ev}))
            data = base64.b64decode(res["raw_b64" if params.get("raw") else "png_b64"])
            if fmt != "png":
                from PIL import Image

                im = Image.open(io.BytesIO(data))
                if fmt in ("jpg", "jpeg") and im.mode != "RGB":
                    im = im.convert("RGB")
                buf = io.BytesIO()
                im.save(buf, "JPEG" if fmt in ("jpg", "jpeg") else "WEBP", quality=int(params.get("quality") or 90))
                data = buf.getvalue()
            return {"data": data, "format": fmt, "seed": seed, "model": model, "prompt": p}

        if prompt_only:
            return self.jobs.submit("api.write-prompt", "director", run, {}, ephemeral=True)
        return self.jobs.submit("api.generate-image", "gen", run, {"model": model}, ephemeral=True)

    # ------------------------------------------------------------ export

    def export(self, params: dict) -> dict:
        from PIL import Image

        project = self.project(params)
        out, errors = [], []
        for it in params.get("items") or []:
            try:
                v = self.store.resolve(parse_ref(it["ref"], project))
                dest = Path(it["dest"]).expanduser()
                if it["dest"].endswith("/") or dest.is_dir():
                    dest = dest / f"{v['id']}.png"
                if dest.exists() and not it.get("overwrite", params.get("overwrite", False)):
                    raise StoreError(f"{dest} exists (pass overwrite=true)")
                im = Image.open(io.BytesIO(self.store.data(v)))
                im.load()
                if it.get("width") and it.get("height"):
                    w, h = int(it["width"]), int(it["height"])
                    s = max(w / im.width, h / im.height)
                    im = im.resize((max(w, round(im.width * s)), max(h, round(im.height * s))), Image.LANCZOS)
                    x, y = (im.width - w) // 2, (im.height - h) // 2
                    im = im.crop((x, y, x + w, y + h))
                ext = dest.suffix.lower()
                if ext in (".jpg", ".jpeg") and im.mode != "RGB":
                    im = im.convert("RGB")
                dest.parent.mkdir(parents=True, exist_ok=True)
                kw = {"quality": int(it.get("quality") or 90)} if ext in (".jpg", ".jpeg", ".webp") else {}
                if ext == ".webp" and it.get("lossless"):
                    kw = {"lossless": True}
                im.save(dest, **kw)
                out.append({"ref": v["ref"], "dest": str(dest), "size": list(im.size), "mode": im.mode})
            except (StoreError, KeyError, OSError) as e:
                errors.append({"item": it.get("ref"), "error": str(e)})
        return {"exported": out, **({"errors": errors} if errors else {})}
