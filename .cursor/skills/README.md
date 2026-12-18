# Local Director — agent skills

Project skills for enhancing or altering **Local Director** (`D:\Director`). Read the matching skill before editing that area. Prefer these over generic Flask/SPA advice — the app’s patterns are unusual (single-file UI, job lanes, schema upgrades).

| Skill | Use when |
|---|---|
| [director-architecture](director-architecture/SKILL.md) | Orienting, choosing where a change belongs, understanding stack and data flow |
| [director-ui](director-ui/SKILL.md) | Changing Story / Storyboard / Music / Setup UI in `static/index.html` |
| [director-backend](director-backend/SKILL.md) | Flask routes, project JSON, config, job queue, persistence |
| [director-writer](director-writer/SKILL.md) | LLM planning/writing, prompt templates, costumes, staging, music score |
| [director-comfy-media](director-comfy-media/SKILL.md) | ComfyUI workflows, stills (Qwen / P-H3 / Ideogram / Krea 2), MiniMax H3 video, join/export |
| [director-verify](director-verify/SKILL.md) | Checking a change without a test suite; safe smoke paths |

## Hard rules for every change

1. **Do not invent modules.** Logic lives in `app.py`, `writer.py`, `h3.py`, `staging.py`, `ideogram.py`, `ph3img.py`, and `static/index.html`.
2. **Never commit or share `data/`.** It holds API keys, projects, and private workflows (see `.gitignore`).
3. **Preserve project schema upgrades.** `schema: 4` + `upgrade_project` / `blank_beat` defaults must keep old films loadable.
4. **Long work goes through job lanes** (`llm` / `comfy` / `tools`), not request threads.
5. **User-facing copy stays plain and short** (matches README tone); avoid jargon in UI strings.

Product overview for humans: root `README.md`. Animated walkthrough: `Local Director_ How it works.html`.
