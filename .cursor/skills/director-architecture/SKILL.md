---
name: director-architecture
description: >-
  Orient on Local Director: Flask + single-page UI that turns a story into
  storyboard beats, stills, MiniMax H3 ComfyUI clips, and a joined film.
  Use when starting work in D:\Director, choosing where a feature belongs,
  or explaining how the app is structured.
---

# Local Director — architecture

## Desired result

An agent can place a change in the right file, name the real modules, and avoid inventing layers that do not exist.

## What the app is

**Local Director** is a local Windows app: paste a story → LLM plans beats and dialogue → optional costumes/staging → image stills via ComfyUI (Qwen / P-H3 / Ideogram / Krea 2 Turbo) → MiniMax H3 video clips → join into one MP4, plus a Music score plan.

Entry points:

- `start.bat` — creates `.venv`, installs `requirements.txt`, opens `http://127.0.0.1:7860`, runs `python app.py`
- `app.py` — Flask app on `127.0.0.1:7860`, starts three daemon job workers

## Stack (grounded)

| Layer | Reality |
|---|---|
| Server | Flask 3 (`flask`, `requests`, `imageio-ffmpeg`, `json-repair`) |
| UI | One file: `static/index.html` (CSS + vanilla JS, no bundler, no React) |
| LLM | `writer.py` → Gemini, Ollama, or OpenAI-compatible (NVIDIA etc.) |
| Images / video | ComfyUI HTTP API (`comfy.url`, default `http://127.0.0.1:8188`) |
| Domain helpers | `h3.py` (MiniMax prompts, refs, join), `staging.py`, `ideogram.py`, `ph3img.py` |
| Persistence | `data/config.json`, `data/projects/<id>/project.json` + `media/`, `data/workflows/` |
| Tests | **None** in-repo (see `director-verify`) |

There is no separate frontend package, no ORM, no database, no TypeScript.

## Folder map

```
D:\Director\
  app.py                 # Flask routes, jobs, Comfy orchestration, project I/O
  writer.py              # LLM chat + planning/writing prompts
  h3.py                  # MiniMax H3 prompt + workflow patch + ffmpeg join
  staging.py             # Sets, blocking, shot size/angle/move/type
  ideogram.py            # Ideogram JSON prompt coerce/normalize
  ph3img.py              # P-H3 still prompt paragraph
  start.bat / requirements.txt
  static/index.html      # Entire UI
  default_workflows/     # Bundled MiniMax + Krea 2 Turbo API workflows
  data/                  # Local only — gitignored; secrets + projects
  docs/                  # README screenshots
```

## Main data flow

1. **Setup** — `/api/config`, writer test, Comfy URL, workflow upload + field mapping (`mappings` in config).
2. **Story** — theme, cast `refs` (person / place / group + optional full-length outfit photos), costumes, sets.
3. **Plan** — `POST .../plan` → job lane `llm`: costume_plan (optional) → `writer.outline` → staging chunks → `write_scripts` batches.
4. **Storyboard** — edit beats, tick refs, approve; stills (`.../image`, `images-all`, `next-still`); video (`.../video`, `render-remaining`).
5. **Join / export** — `.../join`, `.../editor-export`, Music `.../score`.

Client polls `/api/jobs` every 2s; long work never blocks the HTTP handler beyond enqueue.

## Module ownership

| Concern | Own it in |
|---|---|
| HTTP, jobs, Comfy run, project CRUD, workflow mapping | `app.py` |
| Any LLM call or prompt template | `writer.py` |
| MiniMax six-section prompt, ref selection, LoRA prune, clip join | `h3.py` |
| Shot vocabulary + apply/fix staging plan | `staging.py` |
| Ideogram JSON shape | `ideogram.py` |
| P-H3 still wording | `ph3img.py` |
| Tabs, drawers, toasts, job bar | `static/index.html` |

## Project document (schema 4)

Key top-level fields on `project.json`: `id`, `name`, `theme`, `duration_sec`, `clip_seconds`, `language`, `auto_length`, `style_pref` / `style_bible`, `refs[]`, `beats[]`, `costumes`, `sets`, `use_costumes`, `score`, `schema`.

Each **beat** (scene) comes from `blank_beat()` — keep new fields defaulted there and in `load_project` so old projects open. Important beat fields: `dialogue`, `action`, `image_prompt`, `link` (`new_shot`|`continue`), `refs`, `outfits`, `blocking`, `shot_size` / `angle` / `move` / `shot_type`, `seconds`, `still_ok`, `approved`, media lists.

## Config

`data/config.json` merges over `DEFAULT_CONFIG` in `app.py`: `llm`, `comfy`, `film` (image model, size, language), `mappings` per workflow slot, `minimax`. API keys live only here — never log or paste them.

Workflow slots: `image`, `image_ph3`, `image_ideogram`, `image_krea`, `video_ltx`, `video_minimax`.

`film.image_model`: `qwen` | `ph3` | `ideogram` | `krea`. Qwen and Krea resolve like MiniMax: uploaded `data/workflows/image.json` / `image_krea.json` if valid, else `default_workflows/image.json` / `image_krea.json` (`qwen_workflow()` / `krea_workflow()`).

## Job lanes

`LANES = {llm, comfy, tools}` — one worker thread each. Use:

- `llm` — plan, write, rewrite images, costumes, staging, score, split speech
- `comfy` — stills and video renders (serialized so GPU isn’t contended)
- `tools` — join film, editor export, folder open

Submit with `submit(lane, kind, label, fn, pid=, bid=)`; honor `job["cancel"]` / `Cancelled`.

## Exceptions / gotchas

- **Not a git repo** on some machines (folder may be a plain extract). Do not assume remotes.
- UI and server must stay in sync on field names; PATCH bodies are free-form JSON keyed like the beat/project.
- `writer.unload_ollama` frees VRAM before Comfy renders — keep that sequencing if you add render paths.
- Age jumps always force `link: new_shot`; “continue” chains pin previous last frame as Picture 1.
- Child scenes: no LoRAs; body-shape LoRAs never applied (`h3.py`).

## Checks before finishing an architecture-touching change

- [ ] Change lives in an existing module (no new framework)
- [ ] New project fields default in `blank_beat` / `new_project` / `upgrade_project` as needed
- [ ] Long work uses the correct job lane
- [ ] `data/` untouched in any shared commit
