---
name: director-backend
description: >-
  Change Local Director Flask APIs, project persistence, config, and background
  job lanes in app.py. Use when adding or altering routes, project.json fields,
  workflow mapping, or enqueueing LLM/Comfy work.
---

# Local Director — backend / API / data

## Desired result

API and persistence changes that keep old projects loadable, use job lanes for long work, and match the UI’s existing `api()` calls.

## Core file

Almost all server behaviour is in **`app.py`** (~2448 lines). Helpers: `writer`, `h3`, `staging`, `ideogram`, `ph3img`.

Flask app: `host=127.0.0.1`, `port=7860`, `threaded=True`.

## Persistence layout

```
data/
  config.json              # merged with DEFAULT_CONFIG; holds API keys
  last_reply.txt           # writer debug (writer.DEBUG_FILE)
  workflows/<slot>.json    # uploaded Comfy API graphs
  projects/<pid>/
    project.json           # atomic write via .tmp + replace
    media/refs|images|videos|...
```

- `pdir(pid)` — id must match `[a-z0-9\-]+`
- `load_project` / `save_project` / `update_project(pid, fn)` — always mutate under `LOCK` via `update_project` when writing
- `schema != 4` triggers `upgrade_project` then save

**Never** write secrets into project JSON. Config keys stay in `data/config.json`.

## Adding a project or beat field

1. Default it in `blank_beat()` and/or `new_project()`.
2. If migrating old films, extend `upgrade_project` or rely on `setdefault` in `load_project`’s beat loop.
3. Expose via existing `PATCH /api/projects/<pid>` or `PATCH .../beats/<bid>` when possible (they merge known keys).
4. Update UI (`director-ui`) and any prompt builders (`director-writer` / `director-comfy-media`).

## Route map (mental model)

| Area | Routes |
|---|---|
| Config / health | `GET|PUT /api/config`, `POST /api/writer/test`, `GET /api/status`, `GET /api/minimax` |
| Projects | `GET|POST /api/projects`, `GET|PATCH|DELETE /api/projects/<pid>` |
| Plan / write | `.../plan`, `write-missing`, `rewrite-images`, `split-speech`, `costume-plan`, `staging-plan`, costumes/sets PUT |
| Beats | `.../beats`, `.../beats/<bid>`, move, add-shot, prompts, media delete |
| Stills / video | `.../image`, `images-all`, `next-still`, `still-prompt`, `.../video`, `h3-prompt`, `render-remaining`, `join` |
| Refs | `.../refs`, body photos, `assign-refs` |
| Jobs | `GET /api/jobs`, cancel, clear |
| Workflows | `GET|POST /api/workflows/<slot>`, guess, mapping PUT |
| Files | `/`, `/media/...`, `/film/<pid>`, `/editor-export/<pid>` |

Errors: raise `ApiError(msg, code)` → `{"error": "..."}`. Unhandled → 500 with `repr(e)`.

## Jobs

```python
submit("llm"|"comfy"|"tools", kind, label, fn, pid=..., bid=...)
```

`fn(job)` must:

- Update `job["message"]` / `job["progress"]` for the UI bar
- Check `job["cancel"]` and raise `Cancelled`
- Use `update_project` for durable changes (do not keep a stale `proj` dict across long LLM calls — reload after updates)

Public job shape: `job_public` strips internal fields for `/api/jobs`.

## Config merge

`cfg()` deep-merges saved JSON over `DEFAULT_CONFIG`. Legacy `llm.provider` shape is rewritten in place. `public_cfg` must not leak secrets to the client beyond what Setup already needs (follow existing redaction in `api_config`).

## Workflow mapping

Slots in `SLOTS`. Upload must be Comfy **API export** (`is_api_format`). MiniMax slot validated with `h3.check_workflow`. Mapping entries: `{role: {node, field}}` stored under `config["mappings"][slot]`. `guess_mapping` / `build_workflow` / `h3.build` consume those roles.

## Safe edit steps

1. Find the closest existing route + `job_*` function; extend rather than inventing a parallel queue.
2. Keep request handlers thin: validate → `submit(...)` → `jsonify(job_public(job))` or return updated project.
3. Atomic saves only (`tmp` + `replace`) for config and project.json.
4. If the UI will call a new endpoint, add the client call in the same change set.

## Exceptions

- Do not add SQL/Redis “for cleanliness” — the product is file-based by design.
- Do not run Comfy or multi-minute LLM work inline in the request thread.
- `assign_refs` skips beats with `refs_manual: true` — do not overwrite user ticks.
- Group refs replace individual people when all members are in the scene (`h3.split_members`).

## Checks

- [ ] Old `project.json` without the new keys still loads
- [ ] Long work is on the right lane
- [ ] Cancel path doesn’t leave corrupt JSON mid-write
- [ ] No API key echoed in JSON responses or logs
- [ ] Matching UI path exists or is intentionally API-only
