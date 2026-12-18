---
name: director-ui
description: >-
  Safely change Local Director’s single-page UI in static/index.html (Story,
  Storyboard, Music, Setup tabs, scene drawer, jobs bar). Use when editing
  layout, controls, client API calls, or front-end behaviour.
---

# Local Director — UI changes

## Desired result

UI edits that match existing vanilla patterns, keep tabs/drawer/jobs working, and call the real `/api/...` contracts.

## Where UI lives

**Only** `static/index.html` (~740 lines): embedded `<style>`, markup shell, then one `<script>` with global state.

There is no component library, build step, or CSS framework. Serve path: Flask `static_folder` + `@app.route("/")` → `index.html`.

## Structure to preserve

| Piece | Role |
|---|---|
| `S = {project, projects, jobs, status, config, tab, open, wf, seenDone}` | Client state |
| `api(path, method, body)` | `fetch` + JSON; FormData when `body instanceof FormData` |
| `guard(fn)` | Wrap async handlers; toast errors |
| `render()` | Switch on `S.tab`: `story` / `board` / `score` / `setup` |
| `pollJobs()` | Every 2s; refresh project when jobs finish |
| `#drawer` | Scene editor (board only) |
| `#jobs` | Bottom job queue UI |
| Accordion `data-acc` + `localStorage` | Remembers open/closed sections |

Tabs are `nav button[data-t=...]`. Do not introduce a router.

## Patterns to copy

1. **Re-render by string HTML** into `#main` / `#drawer`, then wire handlers on the new nodes. Prefer this over DOM frameworks.
2. **Save on change** — `onchange` → `api(... PATCH/PUT ...)` → assign `S.project` → selective redraw (`renderBoardIf`, `drawFields`, `drawMedia`).
3. **Long actions** — `POST` that enqueues a job, then `pollJobs()`; never await the whole LLM/Comfy run in the browser beyond the enqueue response.
4. **Escape user text** with `esc(...)` in templates.
5. **Confirm** destructive or rewrite actions with `confirm(...)`.
6. **Blur before render** when the open field must flush (`document.activeElement.blur()` + short timeout) — already used before video / stills-from-here.

## Tab ownership

| Tab | Renderer | Typical APIs |
|---|---|---|
| Story | `renderStory` | project PATCH, refs CRUD, costumes/sets PUT, `.../plan`, costume/staging plan |
| Storyboard | `renderBoard` + drawer | beats CRUD, image/video, approve, rewrite, join, editor-export |
| Music | `renderScore` | `.../score`, PATCH `score.cues` |
| Setup | `renderSetup` / `renderWf` / `renderMinimax` | `/api/config`, writer test, workflows + mapping |

Shot vocabulary dropdowns must stay aligned with `staging.py` constants (`SIZES`, `ANGLES`, `MOVES`, `TYPES`, sides/depths/facing). UI copies: `ST_SIZES`, `ST_ANGLES`, etc. in `index.html`.

## Safe edit steps

1. Read the existing renderer/helper for that surface (search `function renderBoard`, `drawMedia`, `openBeat`).
2. Add markup in the same template-string style; reuse classes (`.card`, `.b`, `.b.p`, `.hint`, `.pill`, `.warn`).
3. Wire with `guard(async () => { ... })`; update `S.project` from the JSON response.
4. If you need a new field on beats/projects, add the backend default first (`director-backend`), then the control.
5. Keep copy plain and short (product tone in root `README.md`).

## Exceptions

- Do not split the UI into modules unless the user explicitly asks — the app is intentionally one file.
- Do not add React/Vue/Svelte for a small enhancement.
- `localStorage` keys already used: `ld_last` (project id), accordion open state — avoid collisions.
- Media URLs: `/media/<pid>/<kind>/<filename>` via `media(kind, file)` helper.
- Setup workflow mapping UI expects `{node, field}` roles from `/api/workflows/<slot>`.

## Checks

- [ ] Story / Board / Score / Setup still switch and render
- [ ] Opening a scene drawer still loads H3 prompt + still prompt helpers
- [ ] Job bar still polls; finished jobs refresh the open project
- [ ] New buttons either PATCH immediately or enqueue + `pollJobs()`
- [ ] No secrets or raw `data/` paths shown in the UI
