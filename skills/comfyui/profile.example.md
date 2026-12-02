# ComfyUI profile: http://127.0.0.1:8188

_(Example profile from a reference install — regenerate for your own server.)_

Generated 2026-12-02T18:04:55+03:00 by `comfy_profile`. **Regenerate, do not edit** — this file records facts about the server, not intentions.

## Runtime

- ComfyUI `0.45.0`, Python 3.12.15 (main, Oct  9 2026, 15:21:55) [MSC v.1944 64 bit (AMD64)], PyTorch 2.14.1+cu130
- GPU: cuda:0 NVIDIA GeForce RTX 3060 : cudaMallocAsync — 12.9 GB VRAM (1.2 free)
- RAM: 34.3 GB total (6.9 free)
- Queue: 1 running / 0 pending

## What can run here

- **No checkpoints**: anything built on `CheckpointLoaderSimple` (SD1.5/XL/SD3, most civitai workflows) fails. Use `diffusion_models` + `text_encoders` + `vae`.
- Video models: yes
- configs: 11
- loras: 9
- vae: 6
- text_encoders: 7
- diffusion_models: 4
- unet_gguf: 1

## Models

### configs (11)

- `anything_v3.yaml`
- `v1-inference.yaml`
- `v1-inference_clip_skip_2.yaml`
- `v1-inference_clip_skip_2_fp16.yaml`
- `v1-inference_fp16.yaml`
- `v1-inpainting-inference.yaml`
- `v2-inference-v.yaml`
- `v2-inference-v_fp32.yaml`
- `v2-inference.yaml`
- `v2-inference_fp32.yaml`
- `v2-inpainting-inference.yaml`

### loras (9)

- `Qwen-Image-2.1-Natural-Exposure-LoRA-4000.safetensors`
- `krea2_darkbrush.safetensors`
- `minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors`
- `moss_image_edit_lora_rank_64_bf16.safetensors`
- `pika_h3_flex_fl2va_v1_bf16.safetensors`
- `qwen-image-2.1-outpaint-v2.safetensors`
- `qwen-image-2.1-outpaint.safetensors`
- `qwen-image-2.1-restore-1250.safetensors`
- `qwen-image-2.1-restore.safetensors`

### vae (6)

- `flux2-vae_small.safetensors`
- `minimax_h3_audio_vae_fp32.safetensors`
- `minimax_h3_image_vae_fp16.safetensors`
- `minimax_h3_video_vae_int8_convrot.safetensors`
- `qwen_image_2.1_vae_bf16.safetensors`
- `qwen_image_vae.safetensors`

### text_encoders (7)

- `qwen3.5_9b_qwen_image_2.1_pe_i2i.int8_convrot.safetensors`
- `qwen3.5_9b_qwen_image_2.1_pe_t2i_w4a8.safetensors`
- `qwen3.5_9b_w4a8_gptq.safetensors`
- `qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors`
- `qwen3vl_4b_fp8_scaled.safetensors`
- `qwen3vl_8b_int8_convrot.safetensors`
- `qwen3vl_8b_w4a8.safetensors`

### diffusion_models (4)

- `krea2_turbo_fp8_scaled.safetensors`
- `minimax_h3_fl2va_pruned_int8_convrot.safetensors`
- `moss_image_sft_int8_convrot.safetensors`
- `qwen_image_2.1_int8_convrot.safetensors`

### unet_gguf (1)

- `MiniMax-H3-Image-Pruned-Q3_K_M.gguf`

## Node packs

- `ComfyUI-AusBoss` — 49 classes
- `rgthree-comfy` — 24 classes
- `ComfyUI-GGUF` — 6 classes
- `websocket_image_save` — 1 class

## Templates

### ComfyUI-AusBoss (11)
- Klein 9B Outpaint (AusBoss)
- Krea 2 Inpaint Masked (AusBoss)
- Krea 2 Outpaint (AusBoss)
- Krea 2 Rotate + Outpaint (AusBoss)
- LTX 2.3 Video Outpaint (AusBoss)
- Mask by Name (AusBoss)
- Mask by Touch (AusBoss)
- Qwen Image 2.1 Edit + Realign (AusBoss)
- Qwen Image 2.1 Inpaint (AusBoss)
- Qwen Image 2.1 Upscale + Restore (AusBoss)
- Simple Video Watermark Remover (AusBoss)

### Workflows saved on the server

- image_minimax_h3_image_t2i_gguf.json
- minimax_h3_image_t2i_api.json
