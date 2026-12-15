"""The director: a local vision LLM (Qwen4-35B-A3B by default, GGUF) served by llama.cpp's llama-server.

Images go in as data URLs through the OpenAI-compatible /v1/chat/completions endpoint, using the mmproj vision
projector. Model, vision projector, speculative drafter and load flags all come from config (director_*).
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import shlex
import subprocess
import time
from pathlib import Path

import httpx

from . import config
from .engines import Engine, EngineError

log = logging.getLogger("localgen.director")

THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)


def image_data_url(data: bytes, max_side: int = 1024) -> str:
    """Downscale for the vision encoder; transparent pixels are shown over a grey checkerboard."""
    from PIL import Image

    im = Image.open(io.BytesIO(data))
    im.load()
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        w, h = im.size
        tile = max(8, min(w, h) // 32)
        bg = Image.new("RGB", (w, h), (200, 200, 200))
        dark = Image.new("RGB", (tile, tile), (150, 150, 150))
        for y in range(0, h, tile):
            for x in range((y // tile) % 2 * tile, w, tile * 2):
                bg.paste(dark, (x, y))
        bg.paste(im, mask=im.getchannel("A"))
        im = bg
    else:
        im = im.convert("RGB")
    im.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


class Director(Engine):
    name = "director"

    def __init__(self, gb: float):
        super().__init__(gb)
        self.proc: subprocess.Popen | None = None
        self.port = int(config.get("director_port"))
        self.base = f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def files(self) -> dict:
        return config.director_files()

    def start(self) -> None:
        if self.running:
            return
        f = self.files()
        server = config.get("llama_server")
        if not Path(server).exists():
            raise EngineError(f"llama-server not found at {server}; build vendor/llama.cpp or set LOCALGEN_LLAMA_SERVER")
        if not f["model"]:
            raise EngineError(f"director model not downloaded: hf download {config.get('director_repo')} "
                              f"--include '*{config.get('director_quant')}*' --include '{config.get('director_mmproj')}'")
        try:  # a server left over from a crashed daemon still holds the port (and its memory)
            httpx.get(self.base + "/health", timeout=1)
            raise EngineError(f"port {self.port} already in use (stale llama-server?); kill it or set "
                              "LOCALGEN_DIRECTOR_PORT")
        except httpx.TransportError:
            pass
        args = [server, "-m", f["model"], "--host", "127.0.0.1", "--port", str(self.port),
                "-ngl", "99", "-c", str(config.get("director_ctx")), "-np", "1",
                "--jinja", "--no-webui", "--reasoning-format", "deepseek"]
        args += shlex.split(config.get("director_load_args") or "")
        if f["mmproj"]:
            args += ["--mmproj", f["mmproj"]]
        if f.get("draft") and config.get("director_draft_type"):
            args += ["--spec-type", config.get("director_draft_type"), "-md", f["draft"]]
        args += shlex.split(config.get("director_extra_args") or "")
        config.LOGS.mkdir(parents=True, exist_ok=True)
        logf = open(config.LOGS / "director.log", "ab", buffering=0)
        log.info("starting director: %s", " ".join(args))
        self.proc = subprocess.Popen(args, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL, start_new_session=True)
        self.started_at = time.time()
        deadline = time.time() + 900
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.proc = None
                raise EngineError(f"llama-server exited during load; see {config.LOGS}/director.log")
            try:
                r = httpx.get(self.base + "/health", timeout=2)
                if r.status_code == 200:
                    log.info("director ready in %.0fs", time.time() - self.started_at)
                    return
            except httpx.TransportError:
                pass
            time.sleep(1)
        self.stop()
        raise EngineError("director did not become ready within 15 minutes")

    def stop(self) -> None:
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            log.info("stopping director")
            p.terminate()
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()

    def info(self) -> dict:
        f = self.files()
        return {**super().info(), "model": Path(f["model"]).name if f["model"] else "NOT DOWNLOADED",
                "vision": bool(f["mmproj"])}

    # ------------------------------------------------------------ chat

    def chat(self, system: str, user_text: str, images: list[tuple[str, bytes]] | None = None, *,
             schema: dict | None = None, max_tokens: int = 4096, temperature: float = 0.6,
             reasoning: bool = False, timeout: float = 1800, seed: int | None = None) -> str | dict:
        """One-shot chat. images: [(label, image bytes)] placed before the text, each preceded by its label.
        With a JSON schema the reply is constrained to it and parsed."""
        content: list[dict] = []
        for label, data in images or []:
            content.append({"type": "text", "text": label})
            content.append({"type": "image_url", "image_url": {"url": image_data_url(data)}})
        content.append({"type": "text", "text": user_text})
        messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
        body: dict = {"messages": messages}
        if not reasoning and config.get("director_skip_reasoning_prefill"):
            messages.append({"role": "assistant", "content": "", "reasoning_content": "Answering directly."})
            body.update(continue_final_message="content", add_generation_prompt=False)
        body.update({
            "max_tokens": max_tokens, "temperature": temperature, "top_p": 0.95,
            # enable_thinking: Qwen-style templates; reasoning_strength: Muse Glimmer (its template defaults to high).
            "chat_template_kwargs": {"enable_thinking": bool(reasoning),
                                     "reasoning_strength": "high" if reasoning else "low"},
        })
        if seed is not None:
            body["seed"] = seed
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "result", "schema": schema,
                                                                              "strict": True}}
        r = httpx.post(self.base + "/v1/chat/completions", json=body, timeout=timeout)
        if r.status_code != 200:
            raise EngineError(f"director HTTP {r.status_code}: {r.text[:500]}")
        msg = r.json()["choices"][0]["message"]
        text = THINK_RE.sub("", msg.get("content") or "").strip()
        if not schema:
            return text
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, re.S)
            if m:
                return json.loads(m.group(0))
            raise EngineError(f"director returned invalid JSON: {text[:300]}")
