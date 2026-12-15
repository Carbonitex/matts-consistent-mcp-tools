"""Library operations shared by the image and sound services (daemon side)."""

from __future__ import annotations

from pathlib import Path

from .director import Director
from .engines import Residency
from .jobs import Job, Jobs
from .store import Ref, Store, StoreError, parse_ref

MAX_CONTEXT_FILE_CHARS = 24000


class ServiceBase:
    domain = "asset"
    spec_keys: tuple[str, ...] = ()

    def __init__(self, store: Store, residency: Residency, jobs: Jobs):
        self.store = store
        self.residency = residency
        self.jobs = jobs

    # ------------------------------------------------------------ helpers

    @staticmethod
    def project(params: dict) -> str:
        p = (params.get("project") or "").strip()
        if not p:
            raise StoreError("project is required")
        return p

    def refs(self, items: list[str], project: str) -> list[Ref]:
        if not items:
            raise StoreError("no references given")
        return [parse_ref(s, project) for s in items]

    def director(self, fn):
        """Run fn(director) with the director resident."""
        with self.residency.use("director") as d:
            assert isinstance(d, Director)
            return fn(d)

    def context_text(self, params: dict, project: str) -> str:
        parts = []
        proj = self.store.project(project)
        if proj["style_guide"]:
            parts.append(f"PROJECT STYLE GUIDE ({project}):\n{proj['style_guide'].strip()}")
        for f in params.get("context_files") or []:
            p = Path(f).expanduser()
            if not p.is_file():
                raise StoreError(f"context file not found: {f}")
            text = p.read_text(errors="replace")
            if len(text) > MAX_CONTEXT_FILE_CHARS:
                text = text[:MAX_CONTEXT_FILE_CHARS] + "\n[... truncated]"
            parts.append(f"CONTEXT FILE {p.name}:\n{text}")
        if params.get("context"):
            parts.append(f"CONTEXT:\n{params['context'].strip()}")
        return "\n\n".join(parts)

    def spec_from(self, item: dict) -> dict:
        return {k: item[k] for k in self.spec_keys if k in item and item[k] is not None}

    def job_submit(self, kind: str, lane: str, fn, meta: dict) -> dict:
        job = self.jobs.submit(kind, lane, fn, meta)
        return {"job_id": job.id, "status": job.status}

    @staticmethod
    def item_loop(job: Job, items: list, fn) -> list[dict]:
        """Run fn(item) for each item, collecting per-item errors instead of failing the batch."""
        out = []
        for i, it in enumerate(items):
            job.check_cancel()
            job.update(items_done=i, items_total=len(items))
            try:
                out.append(fn(it))
            except StoreError as e:
                out.append({"item": it if isinstance(it, str) else it.get("id"), "error": str(e)})
            except Exception as e:
                if job.cancel_event.is_set():
                    raise
                out.append({"item": it if isinstance(it, str) else it.get("id"), "error": f"{type(e).__name__}: {e}"})
        job.update(items_done=len(items), items_total=len(items))
        return out

    # ------------------------------------------------------------ add (copy files in as new versions)

    def add(self, params: dict) -> dict:
        project = self.project(params)
        added, errors = [], []
        for it in params.get("items") or []:
            try:
                src = Path(it["path"]).expanduser()
                if not src.is_file():
                    raise StoreError(f"file not found: {it['path']}")
                data = src.read_bytes()
                metrics = self.probe(data, src.suffix.lower())
                self.store.upsert(project, it["id"], brief=it.get("brief"), prompt=it.get("prompt"),
                                  spec=self.spec_from(it), tags=it.get("tags"), notes=it.get("notes"))
                (v,) = self.store.reserve_versions(project, it["id"], 1)
                ver = self.store.add_version(project, it["id"], v, data, src.suffix, None, "added",
                                             params={"source_path": str(src)}, metrics=metrics,
                                             analysis=it.get("description"))
                if it.get("select"):
                    self.store.upsert(project, it["id"], selected_version=v)
                added.append({"ref": ver["ref"], **({"url": ver["url"]} if ver["url"] else {}), **metrics})
            except (StoreError, KeyError, OSError) as e:
                errors.append({"item": it.get("id") or it.get("path"), "error": str(e)})
        return {"added": added, **({"errors": errors} if errors else {})}

    def probe(self, data: bytes, ext: str) -> dict:  # pragma: no cover - overridden
        return {}

    # ------------------------------------------------------------ remove / list / get / update

    def remove(self, params: dict) -> dict:
        project = self.project(params)
        out, errors = [], []
        for s in params.get("refs") or []:
            try:
                ref = parse_ref(s, project)
                if ref.path:
                    raise StoreError("cannot remove an external file reference")
                out.append(self.store.remove(ref))
            except StoreError as e:
                errors.append({"ref": s, "error": str(e)})
        return {"removed": out, **({"errors": errors} if errors else {}),
                "note": "moved to the trash (encrypted, recoverable): manage_trash lists / restores / purges"}

    def trash(self, params: dict) -> dict:
        action = params.get("action") or "list"
        if action == "list":
            project = None if params.get("all_projects") else self.project(params)
            return {"trash": self.store.trash_list(project, int(params.get("limit") or 200))}
        if action == "restore":
            return self.store.restore(params.get("trash_ids") or [])
        if action == "purge":
            return self.store.purge(params.get("trash_ids"), params.get("older_than_days"), bool(params.get("all")))
        raise StoreError("action must be list, restore or purge")

    def list(self, params: dict) -> dict:
        project = None if params.get("all_projects") else self.project(params)
        assets = self.store.list(project, params.get("prefix"), params.get("tag"),
                                 int(params.get("limit") or 200), int(params.get("offset") or 0))
        rows = []
        for a in assets:
            vs = self.store.versions(a["project"], a["id"])
            rows.append({k: v for k, v in {
                "ref": f"{a['project']}:{a['id']}" if project is None else a["id"],
                "versions": [v["version"] for v in vs] or None,
                "selected": a["selected_version"],
                "prompt": (a["prompt"][:140] + "…") if a["prompt"] and len(a["prompt"]) > 140 else a["prompt"],
                "brief": a["brief"], "spec": a["spec"] or None, "tags": a["tags"] or None,
            }.items() if v not in (None, "", [], {})})
        return {"project": project or "*", "count": len(rows), "assets": rows,
                **({"projects": self.store.projects()} if project is None or not rows else {})}

    def get(self, params: dict) -> dict:
        project = self.project(params)
        out = []
        for s in params.get("refs") or []:
            ref = parse_ref(s, project)
            if ref.path:
                out.append({"ref": ref.path, "external": True})
                continue
            a = self.store.require(ref.project, ref.id)
            summ = self.store.summary(a)
            if params.get("history"):
                summ["prompt_history"] = self.store.prompt_history(ref.project, ref.id)
            if ref.version or params.get("resolve", True):
                try:
                    v = self.store.resolve(ref)
                    summ["resolved"] = {k: x for k, x in {
                        "version": v["version"], "url": v["url"], "params": v["params"], "metrics": v["metrics"],
                        "analysis": v["analysis"]}.items() if x not in (None, {})}
                except StoreError as e:
                    summ["resolved"] = {"error": str(e)}
            out.append(summ)
        return {"items": out}

    def update(self, params: dict) -> dict:
        project = self.project(params)
        out, errors = [], []
        for it in params.get("items") or []:
            try:
                for r in it.get("references") or []:
                    parse_ref(r, project)
                a = self.store.upsert(project, it["id"], prompt=it.get("prompt"),
                                      negative_prompt=it.get("negative_prompt"), brief=it.get("brief"),
                                      spec=self.spec_from(it), tags=it.get("tags"), notes=it.get("notes"),
                                      selected_version=it.get("selected_version"))
                out.append(self.store.summary(a, with_versions=False))
            except (StoreError, KeyError) as e:
                errors.append({"item": it.get("id"), "error": str(e)})
        return {"updated": out, **({"errors": errors} if errors else {})}

    def download(self, params: dict) -> dict:
        """Save versions to a folder (default ~/Downloads) as <project>_<id>_v<N>.<ext>, never overwriting: an existing
        name gets a -1, -2 ... suffix. format converts (png/webp/jpg for images, wav/ogg/mp3/m4a for sounds)."""
        project = self.project(params)
        dest_dir = Path(params.get("dest_dir") or "~/Downloads").expanduser()
        dest_dir.mkdir(parents=True, exist_ok=True)
        fmt = (params.get("format") or "").lower().lstrip(".")
        items, errors = [], []
        for s in params.get("refs") or []:
            try:
                v = self.store.resolve(parse_ref(s, project))
                ext = f".{fmt}" if fmt else v["ext"]
                stem = f"{v['project']}_{v['id']}_v{v['version']}" if v.get("project") else Path(v["path"]).stem
                dest, n = dest_dir / f"{stem}{ext}", 0
                while dest.exists():
                    n += 1
                    dest = dest_dir / f"{stem}-{n}{ext}"
                items.append({"ref": v["ref"], "dest": str(dest)})
            except StoreError as e:
                errors.append({"ref": s, "error": str(e)})
        res = self.export({"project": project, "items": items}) if items else {"exported": []}
        if errors:
            res["errors"] = res.get("errors", []) + errors
        if params.get("reveal") and res.get("exported"):
            import subprocess
            subprocess.run(["open", "-R", res["exported"][-1]["dest"]], capture_output=True)
        return {"downloaded": res.get("exported", []), **({"errors": res["errors"]} if res.get("errors") else {})}

    def export(self, params: dict) -> dict:  # pragma: no cover - overridden
        raise NotImplementedError

    def configure_project(self, params: dict) -> dict:
        project = self.project(params)
        sg = params.get("style_guide")
        if params.get("style_guide_file"):
            p = Path(params["style_guide_file"]).expanduser()
            if not p.is_file():
                raise StoreError(f"style guide file not found: {p}")
            sg = p.read_text(errors="replace")
        return self.store.set_project(project, style_guide=sg, defaults=params.get("defaults"),
                                      replace_defaults=bool(params.get("replace_defaults")))
