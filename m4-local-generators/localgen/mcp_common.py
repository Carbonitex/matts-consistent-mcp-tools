"""Helpers shared by the stdio MCP servers."""

from __future__ import annotations

import base64
import json
import time

import logging

from typing import Literal

import anyio
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .client import DaemonError, default_project, rpc

POLL = 5.0
logging.getLogger("httpx").setLevel(logging.WARNING)


def dumps(obj) -> str:
    return json.dumps(obj, indent=1, ensure_ascii=False, default=str)


async def call(method: str, params: dict | None = None, timeout: float = 120) -> dict:
    try:
        return await anyio.to_thread.run_sync(lambda: rpc(method, params, timeout))
    except DaemonError as e:  # surfaced to the caller verbatim (other exceptions are masked by the SDK)
        raise ToolError(str(e)) from e


def project_of(project: str | None) -> str:
    return (project or "").strip() or default_project()


def clean(d: dict) -> dict:
    """Drop None values (so the daemon applies its defaults) and dump pydantic models."""
    out = {}
    for k, v in d.items():
        if v is None:
            continue
        if hasattr(v, "model_dump"):
            v = v.model_dump(exclude_none=True)
        elif isinstance(v, list):
            v = [x.model_dump(exclude_none=True) if hasattr(x, "model_dump") else x for x in v]
        out[k] = v
    return out


def _progress_text(job: dict) -> tuple[float, float | None, str]:
    p = job.get("progress") or {}
    done = p.get("images_done", p.get("clips_done", p.get("items_done", 0))) or 0
    total = p.get("images_total", p.get("clips_total", p.get("items_total")))
    bits = [job.get("status", "")]
    if p.get("current"):
        bits.append(str(p["current"]))
    if p.get("stage"):
        bits.append(p["stage"] + (f" {p['step']}/{p['total']}" if p.get("total") and "step" in p else ""))
    if p.get("detail"):
        bits.append(p["detail"])
    frac = 0.0
    if p.get("total") and p.get("step") is not None:
        frac = float(p["step"]) / float(p["total"])
    return float(done) + frac, float(total) if total else None, " · ".join(bits)


async def wait_job(ctx: Context | None, job: dict, wait_seconds: float) -> dict:
    """Wait for a daemon job up to wait_seconds, reporting MCP progress. Returns the latest job dict."""
    job_id = job["job_id"]
    deadline = time.time() + max(0.0, wait_seconds)
    while True:
        left = deadline - time.time()
        job = await call("job.get", {"job_id": job_id, "wait_seconds": max(0.0, min(POLL, left))},
                         timeout=POLL + 60)
        if job["status"] in ("done", "failed", "cancelled") or left <= 0:
            break
        if ctx is not None:
            try:
                prog, total, msg = _progress_text(job)
                await ctx.report_progress(prog, total, msg)
            except Exception:
                pass
    if job["status"] in ("queued", "running"):
        job["note"] = (f"Still {job['status']}. Call get_job(job_id='{job_id}', wait_seconds=...) to wait for it, "
                       f"or cancel_job to stop it.")
    return job


async def thumbnails(refs: list[str], project: str, max_side: int = 768) -> list:
    """[label, Image, label, Image, ...] for refs. The daemon decrypts and downsizes; library files are never read
    here."""
    if not refs:
        return []
    res = await call("image.thumbs", {"project": project, "refs": refs, "max_side": max_side}, timeout=300)
    out: list = []
    for it in res["images"]:
        if it.get("error"):
            out.append(f"{it['ref']}: {it['error']}")
            continue
        out += [it["ref"], Image(data=base64.b64decode(it["data"]), format=it["format"])]
    return out


def register_common(mcp: MCPServer, domain: str) -> None:
    @mcp.tool(structured_output=False)
    async def open_gallery(id: str | None = None, project: str | None = None, open_browser: bool = True) -> str:
        """Open the localhost gallery page in the browser: every asset of the project with all its versions,
        prompts, measurements and download buttons (plus active job progress). id opens that asset's page.
        Returns the URL."""
        from urllib.parse import quote

        base = (await call("gallery"))["url"]
        if not base:
            return "The gallery is disabled (LOCALGEN_GALLERY_PORT=0)."
        p = project_of(project)
        url = f"{base}/{domain}/{quote(p)}" + (f"/{quote(id)}" if id else "")
        if open_browser:
            import subprocess
            await anyio.to_thread.run_sync(lambda: subprocess.run(["open", url], capture_output=True))
        return url

    @mcp.tool(structured_output=False)
    async def get_job(job_id: str, wait_seconds: float = 0, ctx: Context = None) -> str:
        """Status/result of a background job (generation, analysis, prompt writing). wait_seconds > 0 blocks until the
        job finishes or the time runs out, reporting progress."""
        job = await call("job.get", {"job_id": job_id})
        if wait_seconds > 0 and job["status"] in ("queued", "running"):
            job = await wait_job(ctx, job, wait_seconds)
        return dumps(job)

    @mcp.tool(structured_output=False)
    async def list_jobs(active_only: bool = False) -> str:
        """Recent jobs across both services (image and sound), newest first."""
        return dumps(await call("job.list", {"active_only": active_only}))

    @mcp.tool(structured_output=False)
    async def cancel_job(job_id: str) -> str:
        """Cancel a queued or running job. A running generation stops after the current denoising step; versions
        already produced are kept."""
        return dumps(await call("job.cancel", {"job_id": job_id}))

    @mcp.tool(structured_output=False)
    async def manage_trash(action: Literal["list", "restore", "purge"] = "list", trash_ids: list[int] | None = None,
                           older_than_days: float | None = None, all: bool = False, all_projects: bool = False,
                           project: str | None = None) -> str:
        """The library trash (removed versions/assets, kept encrypted). list shows entries with trash_ids; restore puts
        trash_ids back (a removed asset comes back with its prompt history); purge PERMANENTLY deletes trash_ids,
        entries older_than_days, or everything with all=true. Only purge when the user asks."""
        return dumps(await call(f"{domain}.trash", clean({
            "project": project_of(project), "action": action, "trash_ids": trash_ids,
            "older_than_days": older_than_days, "all": all or None, "all_projects": all_projects or None})))

    @mcp.tool(structured_output=False)
    async def service_status() -> str:
        """Daemon status: resident models and their memory estimate vs. budget, active jobs, which model files are
        downloaded, library and log locations."""
        return dumps(await call("status"))

    @mcp.tool(structured_output=False)
    async def unload_models(engines: list[str] | None = None) -> str:
        """Free memory now by stopping idle model processes. engines: any of director, qwen-image, sa3,
        moss-sfx, moss-voice (default: all idle ones). They reload automatically on next use."""
        return dumps(await call("unload", {"engines": engines}))

