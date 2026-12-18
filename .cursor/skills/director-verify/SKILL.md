---
name: director-verify
description: >-
  Verify Local Director changes without an automated test suite. Use after
  editing app.py, writer.py, h3.py, staging/ideogram/ph3img, or static/index.html
  to smoke-check APIs, UI tabs, and pipelines safely.
---

# Local Director — verification

## Desired result

Confidence that a change works, without requiring ComfyUI or paid LLM calls when those are out of scope — and clear steps when they are in scope.

## Reality check

There are **no** project unit/integration tests under `D:\Director` (only third-party package tests inside `.venv`). Verification is manual + small Python one-liners + HTTP smoke.

Do not invent a large test harness unless the user asks. Prefer targeted checks.

## Always (cheap)

1. **Syntax** — from `D:\Director` with the venv if present:

   ```bat
   .venv\Scripts\python -m py_compile app.py writer.py h3.py staging.py ideogram.py ph3img.py
   ```

2. **Imports** — `python -c "import app, writer, h3, staging, ideogram, ph3img"`

3. **UI static** — open `static/index.html` and confirm your new JS identifiers exist (search for the handler name). No bundler means a missing function is a runtime ReferenceError.

4. **Schema defaults** — if you added beat/project fields, load `blank_beat` / `new_project` mentally or via:

   ```python
   import app
   b = app.blank_beat()
   assert "your_field" in b
   ```

## Sync to the Downloads test copy

From `D:\Director`, run `sync.bat` to copy app code into
`C:\Users\cheyn\Downloads\local-director-main\local-director-main`
without touching that copy’s `data\` or `.venv\`. Optional:
`sync.bat "C:\path\to\other\test-copy"`.

## When the server can run

```bat
start.bat
```

or `.venv\Scripts\python app.py` → `http://127.0.0.1:7860`

Smoke without destroying user films:

| Check | How |
|---|---|
| App boots | Browser loads; pills show Writer / ComfyUI status |
| Config GET | Setup tab loads; **do not** paste secrets into chat logs |
| Projects list | `GET /api/projects` |
| New throwaway film | + New film → delete when done |
| Tabs | Story → Storyboard → Music → Setup all render |

Use browser devtools Network tab: failed calls return `{"error": "..."}`.

## When LLM is involved

- Setup → **Test writer** first  
- Prefer a tiny theme (2–3 beats) or timer mode with short duration  
- On failure read `data/last_reply.txt` (local only; do not copy secrets/PII into reports)  
- Cancel via job bar to confirm cancel path  

## When ComfyUI is involved

- Comfy must be up at `comfy.url`  
- Confirm workflow mapping in Setup before render  
- Render **one** still or **one** short clip on a disposable project  
- Continue-chain: two scenes with `link: continue` and check last-frame pin  
- Child + LoRA: scene with child age should not attach body LoRAs  

## Domain micro-checks (no GPU)

```python
import staging, ideogram, h3, ph3img
assert staging.clean_size("medium close-up")
assert ideogram.coerce('{"high_level_description":"x"}')
# dialogue parse
assert h3.parse_dialogue("Maya (soft): Hello")[0][0] == "Maya"
```

After staging enum changes, keep UI `ST_*` arrays and `staging.py` constants aligned.

## Regression hotspots

Touching these needs extra care:

- `upgrade_project` / `schema`  
- `assign_refs` vs `refs_manual`  
- `fit_slots` / picture order  
- `h3.compose_prompt` section headers (MiniMax format)  
- `write_batch` JSON field names  
- Job lane choice (`llm` vs `comfy` vs `tools`)

## What not to do

- Do not commit `data/`, `.venv/`, or exported zips  
- Do not run destructive deletes on the user’s real projects  
- Do not print API keys from `config.json` into agent transcripts  
- Do not claim “tests passed” if only `py_compile` ran — say what you actually checked  

## Checks checklist (paste into PR/notes)

- [ ] `py_compile` clean on touched modules  
- [ ] App starts (if server change)  
- [ ] Relevant tab(s) render; no console ReferenceError  
- [ ] New/changed API returns expected JSON on a throwaway project  
- [ ] If prompts changed: one short writer call or justify skip  
- [ ] If Comfy changed: one still or one clip, or justify skip  
- [ ] Old project fields still default-load  
