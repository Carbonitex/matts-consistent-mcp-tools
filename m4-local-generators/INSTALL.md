# Install (for people and agents)

Apple Silicon Mac, macOS, 32 GB RAM or more (see "Memory tiers" in README.md). Every step is a command you can run
as-is from this folder (`m4-local-generators/`). Steps 1-4 give you images and prompt writing; 5-6 add sound and
voices; 7 is optional. Check progress any time with the MCP tool `service_status` (or `list_models`), which shows
which model files are missing.

## 0. Prerequisites

```sh
xcode-select --install            # compilers + cmake prerequisites (skip if already installed)
brew install uv cmake hf          # hf = the Hugging Face CLI
```

## 1. The package and the MCP servers

```sh
uv venv --python 3.13 && uv pip install -e .
claude mcp add -s user image-gen  -- "$PWD/.venv/bin/localgen-image-mcp"
claude mcp add -s user moss-audio -- "$PWD/.venv/bin/localgen-sound-mcp"
```

The MCP servers start the daemon on first use. It creates the encrypted libraries and its Keychain key itself
(back the key up later: `.venv/bin/localgen-admin key export`).

## 2. Images: the Qwen-Image worker env and weights

```sh
uv venv --python 3.13 .venvs/qwen-image
uv pip install --python .venvs/qwen-image/bin/python -r workers/requirements-qwen-image.txt

hf download unsloth/Qwen-Image-2.1 --exclude "transformer/*.safetensors"     # text encoder, VAE, configs (~17 GB)
```

Then the transformer for your memory tier:

| RAM | Command |
|---|---|
| 32 GB | `hf download unsloth/Qwen-Image-2.1-Turbo-GGUF --include "qwen-image-2.1-turbo-Q4_K_M.gguf"` |
| 64 GB+ | `hf download unsloth/Qwen-Image-2.1-Turbo-GGUF --include "qwen-image-2.1-turbo-Q8_0.gguf"` and `hf download unsloth/Qwen-Image-2.1-GGUF --include "qwen-image-2.1-F16.gguf"` (base) |

## 3. The director: llama.cpp

```sh
git clone https://github.com/ggml-org/llama.cpp vendor/llama.cpp
cmake -S vendor/llama.cpp -B vendor/llama.cpp/build -DCMAKE_BUILD_TYPE=Release
cmake --build vendor/llama.cpp/build --config Release -j --target llama-server
```

## 4. The director model (Qwen4-35B-A3B)

| RAM | Command |
|---|---|
| 32 GB | `hf download unsloth/Qwen4-35B-A3B-GGUF --include "UD-IQ3_XXS/*" --include "mmproj-BF16.gguf"` |
| 64 GB+ | `hf download unsloth/Qwen4-35B-A3B-GGUF --include "UD-Q4_K_XL/*" --include "mmproj-BF16.gguf"` |

Images and prompt writing now work: ask Claude to use `generate_images` / `generate_prompts`.

## 5. Sound effects, UI sounds, ambience: Stable Audio 3 (MLX)

```sh
git clone https://github.com/Stability-AI/stable-audio-3 /tmp/sa3
mkdir -p ~/.cache/sa3-mlx-src && cp -R /tmp/sa3/optimized/mlx/. ~/.cache/sa3-mlx-src/ && cp /tmp/sa3/LICENSE ~/.cache/sa3-mlx-src/
uv venv --python 3.11 ~/.venvs/sa3-mlx
uv pip install --python ~/.venvs/sa3-mlx/bin/python -r workers/requirements-sa3.txt
hf download stabilityai/stable-audio-3-optimized --include "MLX/*"
```

Weights licence: Stability AI Community License (outputs are yours; commercial use needs a free registration with
Stability AI; Enterprise licence above USD 1M annual revenue).

## 6. Voices and spoken lines: MOSS

```sh
git clone https://github.com/OpenMOSS/MOSS-TTS ~/.cache/moss-tts-src
uv venv --python 3.12 ~/.venvs/moss-voice
uv pip install --python ~/.venvs/moss-voice/bin/python -r workers/requirements-moss-voice.txt
uv pip install --python ~/.venvs/moss-voice/bin/python -e ~/.cache/moss-tts-src
hf download OpenMOSS-Team/MOSS-VoiceGenerator
hf download OpenMOSS-Team/MOSS-TTS-v1.5
```

The worker patches the MOSS remote code for Apple MPS on start (`workers/patch_moss_remote.py`). faster-whisper
fetches its `small` model on first use.

Optional, legacy SFX model (`model="moss"`; Stable Audio 3 is the default):

```sh
uv venv --python 3.12 ~/.venvs/moss-sfx
uv pip install --python ~/.venvs/moss-sfx/bin/python -r workers/requirements-moss-sfx.txt
hf download OpenMOSS-Team/MOSS-SoundEffect-v2.0
```

## 7. Optional: keep the daemon running (launchd)

Without this the MCP servers start the daemon on demand. With it, it starts at login and the gallery
(<http://127.0.0.1:8740>) is always up.

```sh
cat > ~/Library/LaunchAgents/localgen.plist <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>localgen</string>
  <key>ProgramArguments</key><array><string>$PWD/.venv/bin/python</string><string>-m</string><string>localgen.daemon</string></array>
  <key>WorkingDirectory</key><string>$PWD</string>
  <key>EnvironmentVariables</key><dict>
    <key>LOCALGEN_DAEMON_IDLE_EXIT_MINUTES</key><string>0</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/localgen.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/localgen.log</string>
</dict></plist>
PLIST
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/localgen.plist
```

## Where things live, and overrides

- Paths for every worker env and source folder are settings in `localgen/config.py` (`qwen_image_python`,
  `sa3_python`, `sa3_src`, `moss_voice_python`, `moss_sfx_python`, `moss_src`, `llama_server`). Put a different
  path in `config.json` next to this file, or a `LOCALGEN_<NAME>` environment variable.
- Model weights go to the normal Hugging Face cache (`~/.cache/huggingface/hub`).
- Disk: about 40 GB for images + director on a 32 GB Mac, 60-70 GB on 64 GB+, plus ~20 GB for all the audio models.
