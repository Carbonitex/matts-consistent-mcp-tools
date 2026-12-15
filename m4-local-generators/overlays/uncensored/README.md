# Uncensored overlay

Optional settings that turn the stock install into the uncensored one. Nothing here is loaded unless you link it in.

`config.json`:
- swaps the director for the abliterated build (`SC117/Qwen3.8-Flash-Next-GSQ-RCO-abliterated-GGUF`)
- adds an `uncensored` image model (`abenzerps/Qwen-Image-2.1-Uncensored-GGUF`) through `extra_image_models`, and
  makes it the web page default
- serves the no-auth one-shot port (8741) on every IPv4 interface
- allows a WireGuard subnet (`10.77.0.0/24`) on the remote API (8742); change it to your own or remove it

`generate-image-api.txt`: reference for other agents calling the one-shot API with the uncensored model.

Enable (from `m4-local-generators/`), then restart the daemon:

```sh
ln -s overlays/uncensored/config.json config.json
launchctl kickstart -k gui/$(id -u)/com.carbonitex.localgen   # or however you run localgen-daemon
```

Download the weights:

```sh
hf download SC117/Qwen3.8-Flash-Next-GSQ-RCO-abliterated-GGUF --include "IQ3_XXS/*" --include "mmproj-*"
hf download abenzerps/Qwen-Image-2.1-Uncensored-GGUF --include "qwen-image-2.1-UC-Q8_0.gguf"
```
