# flux3 — FLUX 3 Image Klein for the app's pictures

A second, small image server, on `127.0.0.1:8731`. It exists beside
`local_services/genserver` because FLUX 3 needs a diffusers that only runs on
Python 3.11 or newer, and that server's environment is Python 3.10.

The model is [FLUX 3 Image Klein](https://huggingface.co/black-forest-labs/flux-3-image-klein),
the distilled checkpoint: 5.6B, 16 steps, no guidance, text-to-image and
editing in one. Licence: FLUX Kommunity License (commercial use of the
pictures under US$5M of yearly revenue; read it before relying on it).

## Setup

1. Accept the licence on the model's Hugging Face page, signed in.
2. Sign this machine in with a Read token: `hf auth login`. An old `HF_TOKEN`
   environment variable takes priority over the sign-in; the server ignores it.
3. Build the environment and fetch the weights (about 20 GB):

```bash
cd local_services/flux3
uv venv --python 3.11 .venv
uv pip install --python .venv/Scripts/python.exe "torch==2.11.0+cu128" "torchvision==0.26.0+cu128" --index-url https://download.pytorch.org/whl/cu128
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
```

The weights download on the first picture (the diffusers-layout files of the
repository; the root `model.safetensors`, `ae.safetensors` and `variants/` are
duplicates in other formats and are not needed).

4. In `config.toml`: `flux3_image_base_url = "http://127.0.0.1:8731/v1"`.
   "FLUX 3 Klein" then appears among the picture models.

`scripts/start-local.sh` starts it when `local_services/flux3/.venv` exists.
By hand: `local_services/flux3/.venv/Scripts/python local_services/flux3/server.py`.

## What is different about this model

**It takes full scene captions.** Black Forest Labs: "Do not use the model
without a prompt upsampler"; a short prompt sent as typed gives a generic
picture. Their upsampler is a 19 GB model that does not fit beside the image
model here, so the app (`app/services/flux3_image.py`) has its own language
model write the caption, with BFL's instructions for that job, which this
server hands out at `/prompts`. The playground shows the caption under "What
was sent". A change to a picture is sent as the instruction, as typed.

**It does not share the machine.** Loaded, it holds about 28 GB of commit
charge and peaks at 11.1 GB of the card. The app asks the genserver to
`/unload` before FLUX 3 draws, and this server to `/unload` before the
genserver draws. Here `/unload` ends the child process that holds the model:
dropping the pipeline inside one process left the 28 GB held, and the
genserver then crashed loading Z-Image (exit 139).

## Measured (RTX 5060 Ti 16 GB, 32 GB RAM, 1536x864, 16 steps)

| | |
|---|---|
| Load, weights on disk | 11–12 s |
| A picture, model loaded | 38–51 s |
| A picture through the app, after another model held the card | 75–120 s (caption, both unloads, load, draw) |
| Peak on the card | 11.1 GB |

Not set up: reference pictures for a cast (refused with a message), the FP8
and NVFP4 builds, layout boxes.
