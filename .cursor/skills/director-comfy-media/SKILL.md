---
name: director-comfy-media
description: >-
  Change Local Director ComfyUI stills and MiniMax H3 video pipelines (workflow
  mapping, reference pictures, prompt assembly, join/export). Use when editing
  h3.py, ideogram/ph3img/Krea still paths, app.py image/video jobs, or default workflows.
---

# Local Director — ComfyUI / stills / video

## Desired result

Media-pipeline changes that keep workflow slot mappings, picture slot limits, continue-chains, and safety rules (children / LoRAs) intact.

## Ownership

| Piece | File |
|---|---|
| Upload, run, fetch outputs, still/video jobs | `app.py` (`comfy_*`, `job_image`, `job_video` / `job_minimax`, `job_join`, editor export) |
| MiniMax prompt + workflow patch + last frame + join | `h3.py` |
| Ideogram JSON sanitize | `ideogram.py` |
| P-H3 still paragraph | `ph3img.py` |
| Default MiniMax graph | `default_workflows/video_minimax.json` |
| Default Qwen-Image 2.1 edit-style stub | `default_workflows/image.json` |
| Default Krea 2 Turbo T2I stub | `default_workflows/image_krea.json` |
| User graphs | `data/workflows/<slot>.json` |

## Workflow slots

`SLOTS = image, image_ph3, image_ideogram, image_krea, video_ltx, video_minimax`

- Users must upload **Workflow → Export (API)** JSON (not the UI save format).
- Mapping roles live in `config.mappings[slot]` as `{role: {node, field}}`.
- `guess_mapping` suggests roles; Setup UI lets the user fix them.
- MiniMax: `h3.check_workflow` then `h3.build(...)` patches prompt, images, frames, LoRAs.
- Qwen: `check_qwen_workflow` / `qwen_workflow()` (uploaded if valid, else built-in); `load_wf("image")` falls back so Setup maps the active graph. Built-in is a best-effort edit-style stub (TextEncodeQwenImage21 + 4 refs), not an official Comfy template.
- Krea: `check_krea_workflow` / `krea_workflow()` (uploaded if valid, else built-in); `load_wf("image_krea")` falls back so Setup maps the active graph. Built-in is a best-effort flat Turbo T2I stub (prompt + size), not an official Comfy template.

## Reference pictures

Order and meaning are product-critical (`h3.selected_refs`, `member_files`, `fit_slots` in app):

1. People (face), then full-length **outfit** photo for that scene’s outfit letter if present  
2. Places (location) — prefer keeping place over dropping it when slots are tight (v7k)  
3. Optional previous still / previous last frame for chain / continue  

Caps: practical UX is 2–4 refs; hard limit **9** pictures. When slots are insufficient, outfit bodies are dropped before faces.

Group photo (`kind: group` + `members` string): one picture stands in for several people when all members appear.

## Still path (`job_image`)

1. Resolve `image_model()` → qwen / ph3 / ideogram / krea  
2. Build inputs (`still_inputs` / `ph3_inputs` / `ideogram_inputs`; krea: no refs)  
3. Inject prompt + images into mapped workflow (`build_workflow`; qwen uses `ensure_qwen_mapping` + `image`; krea uses `ensure_krea_mapping` + `image_krea`); `comfy_run`  
4. Save under project media; update beat `images` / selection; clearing approval when appropriate  

Qwen chaining: scene N can use previous selected still as Picture 1 when `still_follow` is true.  
Ideogram / Krea: no reference photos and no still-follow chain — character **Look** text (+ wardrobe) matters.  
One-at-a-time mode: `next-still` + beat `still_ok` approval gate.

## Video path (MiniMax H3)

1. `h3_plan` / `h3.compose_prompt` — six sections: subject_definitions, summary, retention_analysis, detailed_description, soundscape, non_diegetic_music  
2. Subjects tagged `<Subject N>` / `<Picture N>`; dialogue wrapped `<d>[Language] ...</d>`  
3. `link: continue` + previous clip last frame as first frame (`h3.last_frame`) unless age jump / new_shot  
4. `h3.frame_count(seconds)` — frames satisfy MiniMax constraint (`n % 17 == 5`)  
5. Child scenes / body LoRAs stripped (`has_child`, `BODY_LORA`, `skip_loras`)  
6. `writer.unload_ollama()` before GPU render when applicable  

Staging sentences enter video via `staging.short_text` (moves included); stills use fuller `staging.text` without relying on camera move.

## Join & export

- `h3.join` — list of `(path, drop_first_frame)` → one MP4 via imageio-ffmpeg  
- Editor export zip: ordered clips, `.edl`, `shotlist.csv`, stills, README for missing clips  
- `/film/<pid>` and `/editor-export/<pid>` serve artifacts  

## Safe edit steps

1. Decide if the change is **prompt text**, **slot packing**, **workflow node mapping**, or **ffmpeg/join**.  
2. For prompt assembly, edit `h3.compose_prompt` / `ph3img.brief` / `ideogram.*` — not the UI.  
3. For new Comfy node requirements, extend `guess_mapping` + Setup labels + `h3.build` / `build_workflow` together.  
4. Re-read `fit_slots` / `still_plan` before changing picture order.  
5. Keep API-format validation messages pointing users at Export (API).

## Exceptions / gotchas

- Prompt upsampler in the user’s graph is skipped — the app supplies the MiniMax prompt.  
- Voices are not referenced (known limit).  
- Long continue chains drift — product advises new shots periodically; don’t “fix” by always continuing.  
- LTX slot exists in mappings but MiniMax is the primary video path in docs/UI.  
- Never commit user `data/workflows` or media.

## Checks

- [ ] Upload of API workflow still guesses a usable mapping  
- [ ] Continue scene still pins previous last frame; age change forces new_shot  
- [ ] Child scene renders without LoRAs  
- [ ] Outfit photo sent after face when letter matches; dropped before faces if over slot count  
- [ ] Ideogram prompts pass `ideogram.problems` / length cap  
- [ ] Qwen still uses `image` / built-in fallback; still-follow refs when enabled  
- [ ] Krea still uses `image_krea` / built-in fallback; no still-follow dependency  
- [ ] Join and editor-export still produce playable / importable outputs
