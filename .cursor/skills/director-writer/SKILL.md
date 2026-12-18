---
name: director-writer
description: >-
  Edit Local Director LLM planning and script-writing in writer.py (and related
  staging/costume helpers). Use when changing prompts, beat planning, dialogue
  limits, image-prompt styles, costumes, staging plans, or music score generation.
---

# Local Director — writer / LLM domain

## Desired result

Prompt and planning changes that keep JSON contracts stable, respect clip speech limits, and match the selected image model’s prompt format.

## Ownership

| File | Role |
|---|---|
| `writer.py` | All LLM HTTP I/O + prompt constants + outline/write/review/score/costumes/staging/split |
| `staging.py` | Apply/clean writer staging JSON; shot vocabulary |
| `ideogram.py` | Coerce image_prompt to Ideogram JSON after the writer returns |
| `app.py` | `job_plan`, `write_scripts`, costume/staging/score jobs call into writer |

Do not put Comfy graph edits in `writer.py`.

## Writers

`cfg()["llm"]["writer"]` ∈ `gemini` | `ollama` | `openai`.

- `chat` / `chat_json` — stream replies; progress via notify callback; cancel via callable
- Batches: `BATCH = {gemini: 5, openai: 3, ollama: 2}` scenes per write call
- `review` flag (Setup “Second pass”) roughly doubles write time
- Failures: last raw text → `data/last_reply.txt` (`DEBUG_FILE`)
- `unload_ollama()` before Comfy — keep calling it from render jobs

## Planning pipeline (`job_plan` in app.py)

1. Optional `costume_plan` if `use_costumes` and no list yet  
2. `outline` → beats (narrative `auto_length` vs timer `duration_sec`)  
3. Staging in chunks of scenes (`staging_plan` / `staging_all`) → `staging.apply_plan` + `fix_variety`  
4. `write_batch` / `write_scripts` for dialogue + action + image_prompt + video fields  

Failures in costume/staging are often swallowed so the film can still write — preserve that softness unless the user wants hard fail.

## Prompt constants (edit carefully)

Large string templates live as module-level constants in `writer.py`: `SYSTEM`, `OUTLINE`, `WRITE`, `REVIEW`, `BEATRULES`, `IMGSPEC` / image-model rules via `img_rules()`, `COSTUME`, `ASSIGN`, `STAGING`, `SCORE`, `SPLIT`, etc.

When changing them:

1. Keep the **JSON shape** the parsers expect (`chat_json(..., need=...)`, beat field names used in `job_plan` / `write_batch`).
2. Mirror constraints already enforced in code (speech caps, max refs, Ideogram keys).
3. Prefer instructions that match product language (Hindi dialogue default, ~10s speech, 2–4 refs, ≤9 pictures).

## Speech / clip length

- Default clip ~10s → ~20 words / 2–3 short sentences (`speech_limits`, `SPEECH_CAP`)
- Per-beat override: beat `seconds` else project `clip_seconds` (`beat_seconds`)
- `split_long_speech` / `split_speech` / `resplit` for over-length dialogue
- Dialogue line format: `Name (acting note): line` — parsed by `h3.parse_dialogue`

## Image prompts by model

`film.image_model`: `qwen` | `ph3` | `ideogram` | `krea` (see `app.image_model`).

- Writer emits `image_prompt` using `img_rules()` / `IMGSPEC` for the active model
- Ideogram: writer returns JSON-ish text → `ideogram.coerce` / `for_model` before Comfy
- P-H3: paragraph with `<Subject N>` / `<Picture N>` (`ph3img.brief`)
- Krea: natural-English paragraph; full appearance from cast **Look** + wardrobe (T2I, no refs). `IMGRULES["krea"]` / `IMGSPEC["krea"]`
- After model switch: UI “Rewrite image prompts” → `writer.rewrite_images`

Camera **move** belongs in video prompts, not stills (product rule v7g).

## Costumes & staging

- Costumes text ↔ `parse_costumes` / `costumes_to_text`; outfits letters A/B/C → `compose_wardrobe`
- `use_costumes: false` → writer invents no clothes; photos supply look
- Staging plan keys are **1-based scene numbers**; `staging.apply_plan` writes `blocking`, `shot_size`, `angle`, `move`, `shot_type`, and project `sets`
- After staging/costume changes, user is told to **Rewrite image prompts** — keep that messaging

## Music

`score_plan` → project `score.cues` (scene ranges, MiniMax Music style prompt, structure, levels/fades). UI edits cues via project PATCH.

## Safe edit steps

1. Identify whether you are changing **transport** (`chat`/`chat_json`), a **constant prompt**, or a **post-process** (`clean_outfits`, `img_text`, staging cleaners).
2. Trace one call path from `job_*` → writer function → fields written onto beats.
3. Adjust prompt + parser together; run a dry mental check on JSON keys.
4. For image-format changes, update `img_rules` / `ideogram` / `ph3img` and the rewrite path.

## Exceptions

- Do not hardcode a single vendor; respect `llm.writer`.
- Nemotron / reasoning models: existing openai path turns reasoning off — don’t re-enable without need.
- Truncation (`Truncated`) and repair (`json_repair`) exist for flaky local models — keep them.
- Group photo members and ages are H3 concerns; writer should keep character names consistent with cast `refs`.

## Checks

- [ ] `outline` / `write_batch` still produce dicts with the fields `job_plan` / `write_scripts` read
- [ ] Speech splitting still uses per-scene seconds
- [ ] Image rewrite path works for qwen, ph3, ideogram, and krea
- [ ] Costume/staging cleaners reject unknown enum values (`staging.clean_*`)
- [ ] Failed writer calls still leave a useful `data/last_reply.txt` for debugging
