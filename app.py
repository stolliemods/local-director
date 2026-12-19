"""
Local Director - your story -> beats + Hindi dialogue -> MiniMax H3 clips in ComfyUI -> one film.
The app runs on your PC; the writer can be Gemini (cloud) or a local model.
Start with start.bat (Windows) or `python app.py`.
"""
import copy
import io
import json
import logging
import math
import os
import queue
import random
import re
import shutil
import struct
import subprocess
import threading
import time
import uuid
import zlib
import hashlib
from pathlib import Path

import requests
from flask import Flask, jsonify, request, send_from_directory

import h3
import ideogram
import ph3img
import writer
import staging

BASE = Path(__file__).parent.resolve()
DATA = BASE / "data"
PROJECTS = DATA / "projects"
WORKFLOWS = DATA / "workflows"
CONFIG_PATH = DATA / "config.json"
writer.DEBUG_FILE = DATA / "last_reply.txt"
DEFAULT_H3 = BASE / "default_workflows" / "video_minimax.json"
# Best-effort flat API stub (not an official Comfy template export): prompt + size for Krea 2 Turbo T2I.
# Loaders use Krea2\… model names as listed by Comfy when weights live in models/.../Krea2/.
# Users replace via Setup → Workflows (Export API). See krea_workflow().
DEFAULT_KREA = BASE / "default_workflows" / "image_krea.json"
# Best-effort Qwen-Image 2.1 edit-style stub: TextEncodeQwenImage21 + 4 LoadImage refs (PROMPT_HERE).
# Install Qwen-Image 2.1 UNET/CLIP/VAE in Comfy; replace via Setup. See qwen_workflow().
DEFAULT_QWEN = BASE / "default_workflows" / "image.json"
for _p in (PROJECTS, WORKFLOWS):
    _p.mkdir(parents=True, exist_ok=True)

SLOTS = ["image", "image_ph3", "image_ideogram", "image_krea", "video_ltx", "video_minimax"]
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp"}
VID_EXT = {".mp4", ".webm", ".mov", ".mkv", ".gif"}

DEFAULT_CONFIG = {
    "llm": writer.DEFAULT_LLM,
    "comfy": {"url": "http://127.0.0.1:8188"},
    "film": {
        "clip_seconds": 10,
        "fps": 24,
        "image_model": "qwen",
        "ph3_width": 0,
        "ph3_height": 0,
        "ideogram_width": 0,
        "ideogram_height": 0,
        "ideogram_boxes": False,
        "width": 1280,
        "height": 720,
        "language": "Hindi",
        "ref_prefix": True,
        "chain_headshots": False,
    },
    "mappings": {s: {} for s in SLOTS},
    "minimax": {"skip_loras": [], "show_frame_to_prompt": True, "width": 0, "height": 0},
}

app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="/static")
LOCK = threading.RLock()


# --------------------------------------------------------------------------- config
def _merge(base, over):
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def cfg():
    with LOCK:
        if CONFIG_PATH.exists():
            try:
                saved = json.loads(CONFIG_PATH.read_text("utf-8"))
                old = saved.get("llm") or {}
                if "provider" in old:  # settings from the first version of the app
                    prov = old.get("provider") if old.get("provider") in ("gemini", "ollama", "openai") else "gemini"
                    section = {}
                    keys = {"gemini": ("model", "api_key"), "ollama": ("url", "model"),
                            "openai": ("url", "model", "api_key")}[prov]
                    for k in keys:
                        v = str(old.get(k) or "").strip()
                        # the previous version shared one box for all three writers; skip leftovers
                        if not v or v == "gemini-3.8-flash" or (k == "model" and prov != "gemini" and v.startswith("gemini")):
                            continue
                        if k == "url" and ((prov == "ollama") == ("/v1" in v) or "googleapis" in v):
                            continue
                        section[k] = v
                    new = {"writer": prov, prov: section}
                    key = str(old.get("api_key") or "").strip()
                    if key.startswith("nvapi-"):
                        section.pop("api_key", None)
                        new.setdefault("openai", {})["api_key"] = key
                    elif key and prov != "openai":
                        new.setdefault("gemini", {})["api_key"] = key
                        if prov == "ollama":
                            section.pop("api_key", None)
                    saved["llm"] = new
                return _merge(DEFAULT_CONFIG, saved)
            except Exception:
                pass
        return json.loads(json.dumps(DEFAULT_CONFIG))


def save_cfg(c):
    with LOCK:
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(c, indent=2), "utf-8")
        tmp.replace(CONFIG_PATH)


# --------------------------------------------------------------------------- helpers
class Cancelled(Exception):
    pass


class ApiError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


@app.errorhandler(ApiError)
def _api_err(e):
    return jsonify({"error": str(e)}), e.code


@app.errorhandler(Exception)
def _any_err(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify({"error": e.description}), e.code
    traceback_text = repr(e)
    return jsonify({"error": traceback_text}), 500


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def slugify(s):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s.strip().lower()).strip("-")
    return (s or "film")[:40]


def gray_png(size=64):
    row = b"\x00" + b"\x80\x80\x80" * size
    raw = row * size

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


# --------------------------------------------------------------------------- projects
def pdir(pid):
    if not re.fullmatch(r"[a-z0-9\-]+", pid or ""):
        raise ApiError("bad project id", 404)
    return PROJECTS / pid


def load_project(pid):
    f = pdir(pid) / "project.json"
    if not f.exists():
        raise ApiError("project not found", 404)
    proj = json.loads(f.read_text("utf-8"))
    for b in proj.get("beats", []):  # scenes saved by an earlier version lack some fields
        if "link" not in b:
            b["link"] = "continue" if b.get("chain_prev") and b is not proj["beats"][0] else "new_shot"
        for k, v in blank_beat(id=b.get("id")).items():
            b.setdefault(k, v)
        if not b.get("selected_image"):
            b["still_ok"] = False  # no still → cannot be approved
    if proj.get("schema") != 4:
        upgrade_project(proj)
        save_project(proj)
    elif ensure_clip_blocking(proj):
        save_project(proj)
    return proj


PLACE_WORDS = re.compile(r"\b(gali|study|store|shop|house|home|room|lane|street|market|mandir|temple|school|office|"
                         r"lawn|garden|kitchen|station|platform|terrace|hall|court|village|mandi|haveli)\b", re.I)


def upgrade_project(proj):
    """Bring projects from earlier versions (including the Gemini-edited one) to one reference library."""
    pid = proj["id"]
    proj.setdefault("refs", [])
    beats = proj.get("beats", [])
    places = {str(x.get("name", "")).lower() for x in proj.get("locations", []) if isinstance(x, dict)}
    places |= {str(b.get("location", "")).lower() for b in beats}
    people = {str(x.get("name", "")).lower() for x in proj.get("characters", []) if isinstance(x, dict)}
    for r in proj["refs"]:
        if r.get("kind"):
            continue
        name = r.get("name", "").strip()
        m = re.match(r"(?i)^(young|child|little|chota|chhota|baby|teen)\s+(.+)$", name)
        if m:
            full = next((x["name"] for x in proj["refs"] if x is not r and h3.same_person(m.group(2), x["name"])
                         and not re.match(r"(?i)^(young|child|little|teen)\b", x["name"])), m.group(2).title())
            r.update(kind="person", name=full, age="teen" if m.group(1).lower() == "teen" else "child")
            continue
        low = name.lower()
        is_place = low not in people and (low in places or bool(PLACE_WORDS.search(name)))
        r.update(kind="place" if is_place else "person", age="adult")
    for c in proj.pop("cast", []):  # headshots saved by the previous version
        src = media_dir(pid, "cast") / (c.get("file") or "_")
        if c.get("name") and src.is_file():
            shutil.copyfile(src, media_dir(pid, "refs") / c["file"])
            proj["refs"].append({"id": "r" + uuid.uuid4().hex[:6], "name": c["name"], "file": c["file"],
                                 "kind": "person", "age": c.get("age", "adult"), "who": c.get("who", ""),
                                 "look": c.get("look", "")})
    for r in proj["refs"]:
        r.setdefault("who", "")
        r.setdefault("look", "")
    for b in beats:
        if not b.get("action") and b.get("video_prompt"):
            b["legacy_prompt"] = b["video_prompt"]
        always = [r["id"] for r in proj["refs"] if r.get("always_ref")]
        b["refs"] = list(dict.fromkeys(b.get("refs", []) + always))
        if b["refs"]:
            b["refs_manual"] = True  # keep the choices already made
    assign_refs(proj)
    proj["schema"] = 4


def save_project(proj):
    proj["updated"] = now()
    f = pdir(proj["id"]) / "project.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(proj, indent=2, ensure_ascii=False), "utf-8")
    tmp.replace(f)


def update_project(pid, fn):
    with LOCK:
        proj = load_project(pid)
        res = fn(proj)
        save_project(proj)
        return res


def media_dir(pid, kind):
    d = pdir(pid) / "media" / kind
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_project(name):
    pid = f"{slugify(name)}-{uuid.uuid4().hex[:4]}"
    c = cfg()["film"]
    proj = {
        "id": pid, "name": name or "Untitled film", "created": now(), "updated": now(),
        "theme": "", "notes": "", "duration_sec": 120, "clip_seconds": c["clip_seconds"],
        "language": c["language"],
        "style_pref": "", "auto_length": True,
        "title": "", "logline": "", "style_bible": "",
        "characters": [], "locations": [], "refs": [], "beats": [], "costumes": {}, "sets": {}, "use_costumes": True, "schema": 4,
    }
    pdir(pid).mkdir(parents=True, exist_ok=True)
    save_project(proj)
    return proj


def find_beat(proj, bid):
    for b in proj["beats"]:
        if b["id"] == bid:
            return b
    raise ApiError("scene not found", 404)


def blank_beat(**kw):
    b = {"id": "b" + uuid.uuid4().hex[:8], "title": "New scene", "summary": "", "characters": [],
         "location": "", "shot": "", "image_prompt": "", "video_prompt": "", "dialogue": "",
         "refs": [], "images": [], "selected_image": None, "videos": [], "selected_video": None,
         "link": "new_shot", "wardrobe": "", "scene_card": {}, "action": "", "camera": "", "sound": "",
         "approved": False, "review_note": "", "prompt_override": "", "use_still": False, "ages": {}, "refs_manual": False, "legacy_prompt": "",
         "still_follow": True, "outfits": {}, "blocking": {}, "shot_size": "", "angle": "", "move": "", "shot_type": "", "seconds": "", "still_ok": False}
    b.update(kw)
    return b


def assign_refs(proj):
    """Tick the matching people (right age) and place for scenes the user hasn't chosen by hand."""
    ids = {r["id"] for r in proj["refs"]}
    people = [r for r in proj["refs"] if r.get("kind") not in ("place", "group")]
    places = [r for r in proj["refs"] if r.get("kind") == "place"]
    groups = [r for r in proj["refs"] if r.get("kind") == "group"]
    for b in proj["beats"]:
        b["refs"] = [r for r in b.get("refs", []) if r in ids]
        if b.get("refs_manual"):
            continue
        names = [str(n) for n in b.get("characters", [])]
        try:
            names += [s for s, _, _ in h3.parse_dialogue(b.get("dialogue", ""))]
        except RuntimeError:
            pass
        ages = h3.beat_ages(b)
        picked = []
        for name in names:
            cands = [r for r in people if h3.same_person(name, r["name"])]
            if not cands or any(p["id"] in picked for p in cands):
                continue
            want = next((v for k, v in ages.items() if h3.same_person(k, cands[0]["name"])), "")
            if want:
                match = [r for r in cands if r.get("age") == want]
                if not match and want in ("young adult", "adult"):
                    match = [r for r in cands if r.get("age") in ("young adult", "adult")]
            else:
                match = cands if len(cands) == 1 else []
            if match:
                picked.append(match[0]["id"])
        for g in groups:  # everyone in a group photo is in this scene: send that one picture instead of the separate ones
            mem = [m for m, _ in h3.split_members(g.get("members"))]
            if len(mem) >= 2 and all(any(h3.same_person(n, m) for n in names) for m in mem):
                byid = {r["id"]: r for r in people}
                picked = [x for x in picked if not any(h3.same_person(byid[x]["name"], m) for m in mem)]
                picked.append(g["id"])
        loc = str(b.get("location", "")).lower()
        if loc:
            hit = next((r for r in places if r["name"].lower() in loc or loc in r["name"].lower()), None)
            if hit:
                picked.append(hit["id"])
        b["refs"] = picked


def clip_cast(proj, beat):
    """People and places ticked for this clip. A group photo counts as each person in it."""
    people, places = [], []
    by_id = {r["id"]: r for r in proj.get("refs", [])}
    for rid in beat.get("refs") or []:
        r = by_id.get(rid)
        if not r:
            continue
        if r.get("kind") == "place":
            name = staging.shown(r.get("name"))
            if name and name not in places:
                places.append(name)
            continue
        names = [n for n, _ in h3.split_members(r.get("members"))] if r.get("kind") == "group" else [r.get("name")]
        for name in names:
            name = staging.shown(name)
            if name and not any(h3.same_person(name, x) for x in people):
                people.append(name)
    return people, places


def ensure_clip_blocking(proj):
    """Keep Shot & staging rows for the people ticked on the clip. Unticked people are removed."""
    changed = False
    for b in proj.get("beats", []):
        people, _places = clip_cast(proj, b)
        blk = dict(b.get("blocking") or {})
        kept = {n: x for n, x in blk.items() if any(h3.same_person(n, p) for p in people)}
        missing = [n for n in people if not any(h3.same_person(n, k) for k in kept)]
        if missing:
            kept.update(staging._default_blocking(missing, len(kept)))
        if kept != blk:
            b["blocking"] = kept
            changed = True
    return changed


# --------------------------------------------------------------------------- jobs
JOBS = {}
JOB_ORDER = []
LANES = {"llm": queue.Queue(), "comfy": queue.Queue(), "tools": queue.Queue()}


def submit(lane, kind, label, fn, pid=None, bid=None):
    job = {"id": uuid.uuid4().hex[:10], "lane": lane, "kind": kind, "label": label, "pid": pid, "bid": bid,
           "status": "queued", "stage": "", "message": "Waiting in queue", "progress": 0.0, "error": None,
           "cancel": False, "created": time.time()}
    with LOCK:
        JOBS[job["id"]] = job
        JOB_ORDER.append(job["id"])
        while len(JOB_ORDER) > 80:
            old = JOB_ORDER.pop(0)
            if JOBS.get(old, {}).get("status") in ("done", "error", "cancelled"):
                JOBS.pop(old, None)
            else:
                JOB_ORDER.append(old)
                break
    LANES[lane].put((job, fn))
    return job


def worker(lane):
    q = LANES[lane]
    while True:
        job, fn = q.get()
        if job["cancel"] or job["status"] == "cancelled":
            job["status"] = "cancelled"
            job["ended"] = time.time()
            continue
        job["status"] = "running"
        job["started"] = time.time()
        job["stage"] = ""
        job["message"] = "Starting"
        try:
            fn(job)
            job["status"] = "done"
            job["progress"] = 1.0
            job["stage"] = ""
            job["message"] = "Done"
            job["ended"] = time.time()
        except Cancelled:
            job["status"] = "cancelled"
            job["stage"] = ""
            job["message"] = "Cancelled"
            job["ended"] = time.time()
        except Exception as e:  # noqa
            job["status"] = "error"
            job["error"] = str(e)
            job["stage"] = ""
            job["message"] = str(e)
            job["ended"] = time.time()


# --------------------------------------------------------------------------- ComfyUI
def comfy_url():
    return cfg()["comfy"]["url"].rstrip("/")


def comfy_upload(data, name):
    try:
        r = requests.post(comfy_url() + "/upload/image", files={"image": (name, data, "image/png")},
                          data={"overwrite": "true"}, timeout=60)
        r.raise_for_status()
    except requests.ConnectionError:
        raise RuntimeError(f"Can't reach ComfyUI at {comfy_url()}. Is it running?")
    j = r.json()
    return (j["subfolder"] + "/" if j.get("subfolder") else "") + j["name"]


def upload_file(path):
    data = Path(path).read_bytes()
    h = hashlib.sha1(data).hexdigest()[:12]
    ext = Path(path).suffix.lower() or ".png"
    return comfy_upload(data, f"director_{h}{ext}")


def comfy_error_text(r):
    try:
        j = r.json()
    except Exception:
        return r.text[:500]
    parts = []
    err = j.get("error")
    if isinstance(err, dict):
        parts.append(err.get("message", "") + (" - " + err.get("details", "") if err.get("details") else ""))
    elif err:
        parts.append(str(err))
    for nid, ne in (j.get("node_errors") or {}).items():
        for e in ne.get("errors", []):
            parts.append(f"node {nid} ({ne.get('class_type')}): {e.get('message')} {e.get('details', '')}")
    return "; ".join(p for p in parts if p) or r.text[:500]


def comfy_node_label(wf, nid):
    """Human title for a Comfy node id (workflow _meta title, else class_type)."""
    if nid is None or nid == "":
        return ""
    n = wf.get(str(nid)) or {}
    title = ((n.get("_meta") or {}).get("title") or "").strip()
    ct = n.get("class_type") or ""
    if ct.startswith("VHS_VideoCombine"):
        return title or "Video Combine"
    return title or ct or f"node {nid}"


def comfy_node_quiet_progress(wf, nid):
    """True for nodes whose progress is frame spam (e.g. VHS Video Combine 180 of 263)."""
    if nid is None or nid == "":
        return False
    n = wf.get(str(nid)) or {}
    ct = (n.get("class_type") or "").replace(" ", "")
    return ct.startswith("VHS_VideoCombine")


def comfy_tqdm_interval(secs):
    """MM:SS or H:MM:SS, matching tqdm's format_interval."""
    secs = max(0, int(secs))
    if secs < 3600:
        return f"{secs // 60:02d}:{secs % 60:02d}"
    h, rem = divmod(secs, 3600)
    return f"{h}:{rem // 60:02d}:{rem % 60:02d}"


def comfy_tqdm_meter(n, total, elapsed):
    """Compact tqdm-style meter: '45% 18/40 [00:12<00:15]'."""
    n = max(0, int(n or 0))
    total = max(0, int(total or 0))
    elapsed = max(0.0, float(elapsed or 0.0))
    if not total:
        return ""
    pct = min(100, int(round(100.0 * n / total)))
    el_s = comfy_tqdm_interval(elapsed)
    if n <= 0 or elapsed <= 0:
        return f"{pct}% {n}/{total} [{el_s}<?]"
    rate = n / elapsed  # it/s, used only for ETA
    remaining = (total - n) / rate if n < total else 0.0
    rem_s = comfy_tqdm_interval(remaining)
    return f"{pct}% {n}/{total} [{el_s}<{rem_s}]"


def comfy_history_result(url, pid, wf_note=""):
    """Read /history for a prompt: return outputs, or raise on error/empty completion."""
    try:
        h = requests.get(f"{url}/history/{pid}", timeout=30).json()
    except requests.ConnectionError:
        raise RuntimeError("Lost connection to ComfyUI while rendering.")
    if pid not in h:
        return None
    entry = h[pid]
    st = entry.get("status", {})
    if st.get("status_str") == "error":
        msg = "ComfyUI reported an error while running the workflow."
        for m in st.get("messages", []):
            if m and m[0] == "execution_error":
                d = m[1]
                msg = (f"ComfyUI error in node {d.get('node_id')} ({d.get('node_type')}): "
                       f"{d.get('exception_message', '').strip()}")
        raise RuntimeError(msg)
    if entry.get("outputs"):
        return entry["outputs"]
    if st.get("completed"):
        raise RuntimeError("ComfyUI finished but produced no output. Check the workflow has a Save node."
                           + (f" {wf_note}" if wf_note else ""))
    return None


def comfy_run(wf, job, timeout=3 * 3600):
    """Queue a workflow and wait; job message shows current node and step/node progress."""
    url = comfy_url()
    client_id = uuid.uuid4().hex
    total = max(1, len(wf))
    t0 = time.time()
    current, finished, prog = None, set(), None  # prog = (value, max) sampler steps
    step_t0 = None  # wall time when the current node's step clock started

    def paint():
        # Overall job elapsed lives in the jobs-bar header (client tick from started).
        # Sampler nodes get tqdm-style step timing next to the node name.
        name = comfy_node_label(wf, current)
        quiet = comfy_node_quiet_progress(wf, current)
        idx = len(finished) + (1 if current else 0)
        idx = min(max(idx, 1), total) if (current or finished) else 0
        if name and prog and prog[1] and not quiet:
            elapsed = (time.time() - step_t0) if step_t0 else 0.0
            meter = comfy_tqdm_meter(prog[0], prog[1], elapsed)
            job["message"] = f"{name}: {meter} — {idx} of {total}" if meter else f"{name}: {prog[0]} of {prog[1]} — {idx} of {total}"
            job["progress"] = min(0.99, (len(finished) + prog[0] / float(prog[1])) / total)
        elif name:
            # VHS Video Combine etc.: one stage line; still drive the bar from frame progress
            job["message"] = f"{name} — {idx} of {total}"
            if prog and prog[1]:
                job["progress"] = min(0.99, (len(finished) + prog[0] / float(prog[1])) / total)
            else:
                job["progress"] = min(0.99, len(finished) / total)
        else:
            job["message"] = "ComfyUI starting…"

    def interrupt():
        try:
            requests.post(url + "/interrupt", timeout=10)
        except Exception:
            pass

    ws = None
    try:
        import websocket  # websocket-client
        ws_url = url.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + f"/ws?clientId={client_id}"
        ws = websocket.WebSocket()
        ws.settimeout(1.5)
        ws.connect(ws_url, timeout=8)
    except Exception:
        ws = None

    try:
        try:
            r = requests.post(url + "/prompt", json={"prompt": wf, "client_id": client_id}, timeout=30)
        except requests.ConnectionError:
            raise RuntimeError(f"Can't reach ComfyUI at {url}. Is it running?")
        if r.status_code != 200:
            raise RuntimeError("ComfyUI rejected the workflow: " + comfy_error_text(r))
        pid = r.json()["prompt_id"]
        paint()

        if ws is None:
            while True:
                if job.get("cancel"):
                    interrupt()
                    raise Cancelled()
                out = comfy_history_result(url, pid)
                if out is not None:
                    return out
                paint()
                job["message"] = "ComfyUI rendering…"
                if time.time() - t0 > timeout:
                    raise RuntimeError("Timed out waiting for ComfyUI.")
                time.sleep(1.5)

        while True:
            if job.get("cancel"):
                interrupt()
                raise Cancelled()
            if time.time() - t0 > timeout:
                raise RuntimeError("Timed out waiting for ComfyUI.")
            try:
                raw = ws.recv()
            except Exception as e:
                if type(e).__name__ in ("WebSocketTimeoutException", "timeout") or "timed out" in str(e).lower():
                    out = comfy_history_result(url, pid)
                    if out is not None:
                        return out
                    paint()
                    continue
                out = comfy_history_result(url, pid)
                if out is not None:
                    return out
                raise RuntimeError("Lost connection to ComfyUI while rendering.")
            if isinstance(raw, (bytes, bytearray)):
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            typ, data = msg.get("type"), msg.get("data") or {}
            if data.get("prompt_id") and data.get("prompt_id") != pid:
                continue
            if typ == "executing":
                nid = data.get("node")
                if current is not None and current != nid:
                    finished.add(str(current))
                if nid is None:
                    out = comfy_history_result(url, pid)
                    if out is not None:
                        return out
                    raise RuntimeError("ComfyUI finished but produced no output. Check the workflow has a Save node.")
                current, prog, step_t0 = nid, None, time.time()
                paint()
            elif typ == "progress":
                if data.get("node") is not None and data.get("node") != current:
                    current, step_t0 = data.get("node"), time.time()
                elif step_t0 is None:
                    step_t0 = time.time()
                prog = (int(data.get("value") or 0), int(data.get("max") or 0))
                paint()
            elif typ == "execution_error":
                d = data
                raise RuntimeError(
                    f"ComfyUI error in node {d.get('node_id')} ({d.get('node_type')}): "
                    f"{(d.get('exception_message') or '').strip()}" or "ComfyUI reported an error while running the workflow.")
            elif typ == "execution_success":
                out = comfy_history_result(url, pid)
                if out is not None:
                    return out
                raise RuntimeError("ComfyUI finished but produced no output. Check the workflow has a Save node.")
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def _output_saver_score(nid, key, filename, kind, wf=None):
    """Rank Comfy history files: real Save nodes first; mask/preview last.

    Workflows like Just A Prompt Guy emit MaskPreview / PreviewBridge images with
    higher node ids than Save Image; picking by nid alone returns the mask.
    """
    n = (wf or {}).get(str(nid)) or {}
    ct = (n.get("class_type") or "").lower().replace(" ", "")
    title = ((n.get("_meta") or {}).get("title") or "").lower()
    name = (filename or "").lower()
    slot = (key or "").lower()
    blob = f"{ct} {title} {name} {slot}"
    if slot in ("masks", "mask") or "mask" in ct or "mask" in title or "mask" in name:
        return -8
    if kind == "image":
        if ct.startswith("saveimage") or ct in ("saveimage", "saveimagewebsocket"):
            return 6
        if ct.startswith("vhs_videocombine") or ct in ("savevideo",):
            return -2  # video saver when asking for image
        if "preview" in ct or "preview" in title or "comparer" in ct:
            return -3
        return 0
    # video
    if ct in ("savevideo",) or ct.startswith("vhs_videocombine") or "videocombine" in ct:
        return 6
    if ct.startswith("saveimage"):
        return -2
    if "preview" in ct or "preview" in title or "mask" in blob:
        return -3
    return 0


def fetch_output(outputs, kind, wf=None):
    """Pick the best image/video file from Comfy history outputs.

    Prefers Save Image / Save Video (or VHS combine) over mask and preview nodes.
    """
    exts = IMG_EXT if kind == "image" else VID_EXT
    cands = []
    for nid, out in outputs.items():
        if not isinstance(out, dict):
            continue
        for key, files in out.items():
            if not isinstance(files, list):
                continue
            if str(key).lower() in ("masks", "mask"):
                continue
            for f in files:
                if not (isinstance(f, dict) and f.get("filename") and Path(f["filename"]).suffix.lower() in exts):
                    continue
                typ = 0 if f.get("type") == "output" else -1
                saver = _output_saver_score(nid, key, f.get("filename"), kind, wf)
                nid_n = int(nid) if str(nid).isdigit() else 0
                cands.append((typ, saver, nid_n, f))
    if not cands:
        raise RuntimeError(f"ComfyUI finished but returned no {kind} file. Does the workflow end in a Save node?")
    # Prefer: output folder, then saver score, then higher node id as weak tie-break
    cands.sort(key=lambda c: (c[0], c[1], c[2]))
    f = cands[-1][3]
    r = requests.get(comfy_url() + "/view", params={"filename": f["filename"], "subfolder": f.get("subfolder", ""),
                                                    "type": f.get("type", "output")}, timeout=300)
    r.raise_for_status()
    return r.content, Path(f["filename"]).suffix.lower()


# --------------------------------------------------------------------------- workflows
def wf_path(slot):
    if slot not in SLOTS:
        raise ApiError("unknown workflow slot", 404)
    return WORKFLOWS / f"{slot}.json"


def load_wf(slot):
    if slot == "image_krea":
        return krea_workflow()[0]
    if slot == "image":
        return qwen_workflow()[0]
    p = wf_path(slot)
    if not p.exists():
        raise RuntimeError(f"No workflow loaded for '{slot}'. Go to Setup -> Workflows and upload your API-format JSON.")
    return json.loads(p.read_text("utf-8"))


def is_api_format(d):
    return isinstance(d, dict) and d and all(isinstance(v, dict) and "class_type" in v for v in d.values())


def scalar(v):
    return isinstance(v, (str, int, float, bool))


def nkey(nid):
    return [int(t) if t.isdigit() else 0 for t in re.split(r"[^0-9]+", str(nid)) if t != ""] or [0]


PROMPT_MARKERS = ("PROMPT_HERE", "[PROMPT]", "{{prompt}}")


def prompt_score(n, k, v):
    if not isinstance(v, str):
        return -99
    title = ((n.get("_meta") or {}).get("title") or "").lower()
    ct = n["class_type"].lower()
    if any(m.lower() in v.lower() for m in PROMPT_MARKERS):
        return 1000
    s = 0
    s += 1 if k in ("text", "prompt", "value", "string", "caption", "text_prompt") else -2
    if "stringmultiline" in ct or ct in ("primitivestring", "string"):
        s += 3
    if "textencode" in ct:
        s += 3
    if "positive" in title:
        s += 3
    if "prompt" in title:
        s += 2
    for bad in ("negative", "system", "instruction", "template", "suffix", "prefix", "lora", "model", "path",
                "filename", "unet", "clip", "vae"):
        if bad in title or bad in ct:
            s -= 4
    if k in ("system_prompt", "instruction", "filename_prefix"):
        s -= 6
    if v == "":
        s -= 1
    return s + min(len(v), 600) / 300


PH3_NODE = "PH3ImageConditioning"
PH3_PIC = re.compile(r"(?:^|\.)image_(\d+)$")


def _upstream_loader(wf, nid, depth=0):
    """Follow a picture link back to the Load Image node that supplies it."""
    n = wf.get(nid)
    if not n or depth > 8:
        return None
    if "loadimage" in n["class_type"].lower().replace(" ", "") and isinstance(n["inputs"].get("image"), str):
        return nid
    for k, v in n.get("inputs", {}).items():
        if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and k.lower().startswith("image"):
            found = _upstream_loader(wf, v[0], depth + 1)
            if found:
                return found
    return None


def ph3_picture_nodes(wf):
    """{picture number: Load Image node id}, read from the links into the p-h3-image conditioning node."""
    out = {}
    for nid, n in wf.items():
        if n.get("class_type") != PH3_NODE:
            continue
        for k, v in n.get("inputs", {}).items():
            m = PH3_PIC.search(k)
            if m and isinstance(v, list) and len(v) == 2:
                ld = _upstream_loader(wf, v[0])
                if ld:
                    out[int(m.group(1))] = ld
    return out


def _unlink_ph3_picture(wf, loader):
    for n in wf.values():
        if n.get("class_type") != PH3_NODE:
            continue
        for k, v in list(n["inputs"].items()):
            if PH3_PIC.search(k) and isinstance(v, list) and len(v) == 2 and _upstream_loader(wf, v[0]) == loader:
                n["inputs"].pop(k)


def _prune_image_wf(wf):
    """Keep only what feeds the saved picture (drops the prompt upsampler and preview boxes)."""
    savers = [nid for nid, n in wf.items()
              if n["class_type"].startswith("Save") or n["class_type"] in ("PreviewImage", "SaveImageWebsocket")]
    if not savers:
        return wf
    keep, todo = set(), list(savers)
    while todo:
        nid = todo.pop()
        if nid in keep or nid not in wf:
            continue
        keep.add(nid)
        todo += h3.links_of(wf[nid])
    return {nid: n for nid, n in wf.items() if nid in keep}


def inspect_wf(wf):
    nodes = []
    for nid, n in sorted(wf.items(), key=lambda kv: nkey(kv[0])):
        fields = []
        if n.get("class_type") == PH3_NODE and isinstance(n["inputs"].get("prompt"), list):
            fields.append({"name": "prompt", "type": "str", "pscore": 50,
                           "value": "(connected to another node; the app replaces it with its own prompt)"})
        for k, v in n.get("inputs", {}).items():
            if scalar(v):
                t = "str" if isinstance(v, str) else "bool" if isinstance(v, bool) else "int" if isinstance(v, int) else "float"
                f = {"name": k, "type": t, "value": (str(v)[:50] + ("..." if len(str(v)) > 50 else ""))}
                if t == "str":
                    f["pscore"] = round(prompt_score(n, k, v), 2)
                fields.append(f)
        if fields:
            nodes.append({"id": nid, "class_type": n["class_type"],
                          "title": (n.get("_meta") or {}).get("title", n["class_type"]), "fields": fields})
    return nodes


def guess_mapping(slot, wf):
    g = {}
    order = sorted(wf.items(), key=lambda kv: nkey(kv[0]))
    best, best_score = None, -50
    for nid, n in order:
        for k, v in n.get("inputs", {}).items():
            if isinstance(v, str):
                s = prompt_score(n, k, v)
                if slot == "image_ideogram" and "high_level_description" in v:
                    s = 2000
                if slot == "image" and n.get("class_type") == "TextEncodeQwenImage21" and k == "prompt":
                    s = max(s, 1500)
                if s > best_score:
                    best, best_score = {"node": nid, "field": k}, s
    if best:
        g["prompt"] = best
    loads = [nid for nid, n in order
             if "loadimage" in n["class_type"].lower().replace(" ", "") and "mask" not in n["class_type"].lower()
             and isinstance(n["inputs"].get("image"), str)]
    if slot == "image_ph3":
        pics = ph3_picture_nodes(wf)
        pn = next((nid for nid, n in wf.items() if n.get("class_type") == PH3_NODE), None)
        if pn and "prompt" in wf[pn]["inputs"]:
            g["prompt"] = {"node": pn, "field": "prompt"}
        if pics:
            for num, nid in sorted(pics.items())[:9]:
                g[f"ref{num}"] = {"node": nid, "field": "image"}
        else:
            for i, nid in enumerate(loads[:9]):
                g[f"ref{i + 1}"] = {"node": nid, "field": "image"}
        if pn and all(isinstance(wf[pn]["inputs"].get(k), int) for k in ("width", "height")):
            g["width"] = {"node": pn, "field": "width"}
            g["height"] = {"node": pn, "field": "height"}
        return g
    if slot in ("image", "image_ideogram", "image_krea"):
        for i, nid in enumerate(loads[:4]):
            g[f"ref{i + 1}"] = {"node": nid, "field": "image"}
    elif loads:
        g["image"] = {"node": loads[0], "field": "image"}

    def isint(v):
        return isinstance(v, int) and not isinstance(v, bool)

    # width / height: same node first (prefer latent / size nodes), then separate nodes
    pair, pair_s = None, -1
    for nid, n in order:
        inp = n.get("inputs", {})
        if isint(inp.get("width")) and isint(inp.get("height")):
            ct = n["class_type"].lower()
            s = (3 if "latent" in ct else 0) + (2 if "empty" in ct else 0) + (1 if "size" in ct or "resolution" in ct else 0)
            if s > pair_s:
                pair, pair_s = nid, s
    if pair:
        g["width"] = {"node": pair, "field": "width"}
        g["height"] = {"node": pair, "field": "height"}
    else:
        for role in ("width", "height"):
            for nid, n in order:
                title = ((n.get("_meta") or {}).get("title") or "").lower()
                inp = n.get("inputs", {})
                if title.strip() == role or title.endswith(" " + role):
                    for k in ("value", role):
                        if isint(inp.get(k)):
                            g[role] = {"node": nid, "field": k}
                            break
                if role in g:
                    break
    for nid, n in order:
        inp = n.get("inputs", {})
        if slot not in ("image", "image_ideogram", "image_krea") and "frames" not in g:
            for k in ("length", "frames", "num_frames", "frame_count"):
                if isint(inp.get(k)):
                    g["frames"] = {"node": nid, "field": k}
                    break
        if slot == "video_minimax" and "seconds" not in g and isinstance(inp.get("duration"), (int, float)):
            g["seconds"] = {"node": nid, "field": "duration"}
    return g


def ltx_frames(seconds, fps):
    n = max(1, round((seconds * fps - 1) / 8))
    return 8 * n + 1


def build_workflow(slot, prompt, refs=None, image=None, width=None, height=None, frames=None, seconds=None):
    wf = load_wf(slot)
    m = cfg()["mappings"].get(slot) or {}

    def put(role, val):
        spec = m.get(role)
        if not spec or val is None:
            return
        node = wf.get(spec["node"])
        if node is None or spec["field"] not in node.get("inputs", {}):
            raise RuntimeError(f"Setup mapping for '{role}' points at node {spec['node']} which isn't in the "
                               f"workflow any more. Re-check Setup -> Workflows.")
        node["inputs"][spec["field"]] = val

    if "prompt" not in m:
        raise RuntimeError(f"Workflow '{slot}' has no prompt field mapped. Open Setup -> Workflows.")
    put("prompt", prompt)
    put("width", width)
    put("height", height)
    put("frames", frames)
    put("seconds", seconds)
    if image:
        put("image", image)
    slots = [r for r in (f"ref{k}" for k in range(1, 10)) if m.get(r)]
    if slot == "image_ph3":
        files = list(refs or [])
        for i, r in enumerate(slots):
            if i < len(files):
                put(r, files[i])
            else:
                _unlink_ph3_picture(wf, m[r]["node"])
        filled = {m[r]["node"] for i, r in enumerate(slots) if i < len(files)}
        # picture inputs of the workflow that are not mapped in Setup: cut them loose so an old file name cannot break the run
        for n in wf.values():
            if n.get("class_type") != PH3_NODE:
                continue
            for k, v in list(n["inputs"].items()):
                if PH3_PIC.search(k) and isinstance(v, list) and len(v) == 2 and _upstream_loader(wf, v[0]) not in filled:
                    n["inputs"].pop(k)
        wf = _prune_image_wf(wf)
        # any Load Image still in use that we did not fill gets a blank picture instead of a missing file
        blank = None
        for nid, n in wf.items():
            if "loadimage" in n["class_type"].lower().replace(" ", "") and "mask" not in n["class_type"].lower() \
                    and isinstance(n["inputs"].get("image"), str) and nid not in filled:
                blank = blank or comfy_upload(gray_png(), "director_blank.png")
                n["inputs"]["image"] = blank
    elif slots:
        files = list(refs or [])
        if not files:
            files = [comfy_upload(gray_png(), "director_blank.png")]
        for i, r in enumerate(slots):
            put(r, files[i] if i < len(files) else files[0])
    for n in list(wf.values()):
        for k, v in list(n.get("inputs", {}).items()):
            if k in ("seed", "noise_seed") and isinstance(v, (int, float)) and not isinstance(v, bool):
                n["inputs"][k] = random.randint(0, 2 ** 53)
    return wf


# --------------------------------------------------------------------------- job bodies
def orientation():
    f = cfg()["film"]
    w, h = int(f["width"]), int(f["height"])
    key = {"ph3": "ph3", "ideogram": "ideogram"}.get(image_model())
    if key and int(f.get(key + "_width") or 0) and int(f.get(key + "_height") or 0):
        w, h = int(f[key + "_width"]), int(f[key + "_height"])
    if h > w * 1.2:
        return "vertical 9:16 portrait"
    if w > h * 1.2:
        return "widescreen 16:9 landscape"
    return "square"




def _set_stage(job, stage):
    """Keep the durable scene/phase line; stream notify appends under it instead of replacing it."""
    job["stage"] = stage or ""
    job["message"] = stage or ""


def _notify(job):
    def say(msg):
        stage = (job.get("stage") or "").strip()
        job["message"] = f"{stage} — {msg}" if stage else msg
    return say


def enforce_speech(job, pid, only_ids=None):
    """Split every beat whose dialogue is more than one clip can carry into several beats (shot / reverse shot)."""
    llm = cfg()["llm"]
    writer.ORIENT = orientation()
    use_image_model()
    proj = load_project(pid)
    todo = []
    for b in proj["beats"]:
        if only_ids is not None and b["id"] not in only_ids:
            continue
        if str(b.get("seconds") or "").strip():
            cap, lines = writer.speech_limits(writer.beat_seconds(proj, b))
            chunks = writer.split_speech(b.get("dialogue", ""), cap, lines)
        else:
            chunks = writer.split_speech(b.get("dialogue", ""))
        if len(chunks) > 1:
            todo.append((b["id"], chunks))
    for n, (bid, chunks) in enumerate(todo):
        if job["cancel"]:
            raise Cancelled()
        _set_stage(job, f"Dialogue too long for one clip: splitting scene {n + 1} of {len(todo)} into {len(chunks)} clips...")
        proj = load_project(pid)
        beat = next(b for b in proj["beats"] if b["id"] == bid)
        parts = writer.resplit(llm, proj, beat, chunks, _notify(job), lambda: job["cancel"])

        def apply(p, bid=bid, chunks=chunks, parts=parts):
            k = next(i for i, b in enumerate(p["beats"]) if b["id"] == bid)
            base = p["beats"][k]
            orig = base.get("title", "Scene")
            new = []
            for i, (c, f) in enumerate(zip(chunks, parts)):
                nb = base if i == 0 else blank_beat(
                    characters=list(base.get("characters", [])), ages=dict(base.get("ages", {})),
                    location=base.get("location", ""), wardrobe=base.get("wardrobe", ""), outfits=dict(base.get("outfits") or {}),
                    blocking=copy.deepcopy(base.get("blocking") or {}), shot_size=base.get("shot_size", ""), angle=base.get("angle", ""),
                    move=base.get("move", ""), shot_type=base.get("shot_type", ""), seconds=base.get("seconds", ""),
                    scene_card=dict(base.get("scene_card", {})), refs=list(base.get("refs", [])),
                    refs_manual=base.get("refs_manual", False), link="new_shot", summary=base.get("summary", ""),
                    title=f"{orig} ({i + 1}/{len(chunks)})")
                if i == 0:
                    nb["title"] = f"{orig} (1/{len(chunks)})"
                    nb["link"] = base.get("link", "new_shot")
                action = str(f.get("action", "")).strip() or base.get("action", "")
                camera = str(f.get("camera", "")).strip() or base.get("camera", "")
                nb.update(shot=str(f.get("shot", "")) or base.get("shot", ""), action=action, camera=camera,
                          sound=str(f.get("sound", "")).strip() or base.get("sound", ""), dialogue=c,
                          image_prompt=str(f.get("image_prompt", "")).strip() or base.get("image_prompt", ""),
                          video_prompt=" ".join(x for x in (action, camera, c.replace("\n", " ")) if x),
                          review_note="Split from a longer scene so the dialogue fits one clip.",
                          approved=False, prompt_override="")
                if i:
                    nb["images"], nb["selected_image"], nb["videos"], nb["selected_video"] = [], None, [], None
                new.append(nb)
            p["beats"][k:k + 1] = new
        update_project(pid, apply)
    return len(todo)


def write_scripts(job, pid, indexes_by_id, enforce=True):
    """Write scripts in small batches, saving after each so nothing is lost if a call fails."""
    llm = cfg()["llm"]
    writer.ORIENT = orientation()
    use_image_model()
    total = len(indexes_by_id)
    done = 0
    size = writer.BATCH[llm["writer"]]
    while done < total:
        if job["cancel"]:
            raise Cancelled()
        proj = load_project(pid)
        ids = indexes_by_id[done:]
        pos = {b["id"]: i for i, b in enumerate(proj["beats"])}
        batch = []
        for bid in ids:
            if bid not in pos or len(batch) == size or (batch and pos[bid] != batch[-1] + 1):
                break
            batch.append(pos[bid])
        if not batch:
            done += 1
            continue
        job["progress"] = done / total
        _set_stage(job, (f"Writing scenes {batch[0] + 1}-{batch[-1] + 1} of {len(proj['beats'])} "
                         f"with {writer.writer_label(llm)}"))
        try:
            result = writer.write_batch(llm, proj, batch, _notify(job), lambda: job["cancel"])
        except RuntimeError as e:
            if job["cancel"]:
                raise Cancelled()
            bad_reply = isinstance(e, writer.Truncated) or "usable JSON" in str(e) or "skipped scene" in str(e)
            if bad_reply and len(batch) > 1:
                size = max(1, len(batch) // 2)
                continue
            raise
        ids_written = {proj["beats"][i]["id"]: fields for i, fields in result.items()}

        def apply(p):
            for b in p["beats"]:
                if b["id"] in ids_written:
                    b.update(ids_written[b["id"]])
                    if b.get("shot_size") or b.get("blocking") or b.get("move"):
                        b["shot"] = staging.shot_text(b) or b.get("shot", "")
            assign_refs(p)
        update_project(pid, apply)
        done += len(batch)
    if enforce:
        enforce_speech(job, pid, set(indexes_by_id))
        update_project(pid, lambda p: staging.fix_variety(p["beats"]))


def job_score(pid):
    def run(job):
        proj = load_project(pid)
        if not proj["beats"]:
            raise RuntimeError("Plan the storyboard first. The music is written from the scenes.")
        llm = cfg()["llm"]
        _set_stage(job, f"Writing the music plan with {writer.writer_label(llm)}...")
        cues = writer.score_plan(llm, proj, _notify(job), lambda: job["cancel"])
        if not cues:
            raise RuntimeError("The writer returned no music cues. Try again.")
        update_project(pid, lambda p: p.update(score={"cues": cues, "made": time.strftime("%Y-%m-%d %H:%M")}))
    return run


def job_split_speech(pid):
    def run(job):
        n = enforce_speech(job, pid)
        _set_stage(job, "")
        job["message"] = f"Done: {n} scene(s) split." if n else "Nothing to split: every scene's dialogue already fits one clip."
    return run


def apply_costumes(p):
    """Rewrite every scene's wardrobe text from its outfit letters (the list's own words, so they never drift)."""
    for b in p["beats"]:
        b["outfits"] = writer.clean_outfits(p.get("costumes"), b.get("outfits"))
        text = writer.compose_wardrobe(p.get("costumes"), b["outfits"])
        if text:
            b["wardrobe"] = text


def job_staging(pid):
    """Decide each place's fixed layout, where everyone stands in each scene, and the shot size and angle of every beat."""
    def run(job):
        llm = cfg()["llm"]
        proj = load_project(pid)
        if not proj["beats"]:
            raise RuntimeError("Plan the storyboard first. The staging is planned from the scenes.")
        _set_stage(job, "Planning positions and shots...")
        total = len(staging.scenes(proj["beats"]))
        plan = {}
        nums = list(range(1, total + 1))
        for k in range(0, len(nums), 5):
            if job["cancel"]:
                raise Cancelled()
            part = nums[k:k + 5]
            job["progress"] = k / max(1, total)
            _set_stage(job, f"Planning positions and shots for scenes {part[0]}-{part[-1]} of {total}")
            proj = load_project(pid)
            got = writer.staging_plan(llm, proj, part, _notify(job), lambda: job["cancel"])
            plan.update(got)
            update_project(pid, lambda p, got=got: staging.apply_plan(p, got))
        update_project(pid, lambda p: staging.fix_variety(p["beats"]))
        _set_stage(job, "")
        job["message"] = "Positions and shots set. Now press 'Rewrite image prompts' so the pictures use them."
    return run


def job_costumes(pid, redo):
    """Decide the costumes (unless the user already wrote them) and give every scene its outfits."""
    def run(job):
        llm = cfg()["llm"]
        proj = load_project(pid)
        if redo or not proj.get("costumes"):
            if not proj["theme"].strip():
                raise RuntimeError("Write your story first.")
            _set_stage(job, "Deciding what each character wears...")
            found = writer.costume_plan(llm, proj, _notify(job), lambda: job["cancel"])
            if not found:
                raise RuntimeError("The writer gave no costumes. Add at least one character photo, or write them yourself in the Costumes box.")

            def put(p):
                p["costumes"] = found
            update_project(pid, put)
        proj = load_project(pid)
        ids, step, done = [b["id"] for b in proj["beats"]], 15, 0
        while done < len(ids):
            if job["cancel"]:
                raise Cancelled()
            proj = load_project(pid)
            pos = {b["id"]: i for i, b in enumerate(proj["beats"])}
            chunk = [pos[i] for i in ids[done:done + step] if i in pos]
            job["progress"] = done / max(1, len(ids))
            _set_stage(job, f"Choosing outfits for scenes {done + 1}-{done + len(chunk)} of {len(ids)}")
            got = writer.assign_outfits(llm, proj, chunk, _notify(job), lambda: job["cancel"]) if chunk else {}
            new = {proj["beats"][k]["id"]: v for k, v in got.items()}

            def apply(p):
                for b in p["beats"]:
                    if b["id"] in new:
                        b["outfits"] = new[b["id"]]
            update_project(pid, apply)
            done += step
        update_project(pid, apply_costumes)
        _set_stage(job, "")
        job["message"] = "Costumes set. Now press 'Rewrite image prompts' so the pictures use them."
    return run


def job_plan(pid):
    def run(job):
        proj = load_project(pid)
        if not proj["theme"].strip():
            raise RuntimeError("Write your story first.")
        llm = cfg()["llm"]
        if not proj.get("costumes") and proj.get("use_costumes", True):
            _set_stage(job, "Deciding what each character wears...")
            try:
                found = writer.costume_plan(llm, proj, _notify(job), lambda: job["cancel"])
            except Cancelled:
                raise
            except Exception:  # noqa: the film can still be planned without a costume list
                found = {}
            if found:
                def put_costumes(p):
                    p["costumes"] = found
                update_project(pid, put_costumes)
                proj = load_project(pid)
        _set_stage(job, f"Reading your story and planning beats with {writer.writer_label(llm)}...")
        d = writer.outline(llm, proj, _notify(job), lambda: job["cancel"])
        raw = [b for b in d.get("beats", []) if isinstance(b, dict)]
        if len(raw) < 1:
            raise RuntimeError("The writer returned no beats. Try again.")
        beats = []
        for i, b in enumerate(raw):
            card = b.get("scene_card") if isinstance(b.get("scene_card"), dict) else {}
            beats.append(blank_beat(
                title=str(b.get("title", f"Scene {i + 1}")), summary=str(b.get("summary", "")),
                characters=[str(x) for x in (b.get("characters") or [])],
                ages={str(k): h3.norm_age(v) for k, v in b["ages"].items() if h3.norm_age(v)}
                if isinstance(b.get("ages"), dict) else {},
                location=str(b.get("location", "")), wardrobe=str(b.get("wardrobe", "")),
                outfits=writer.clean_outfits(proj.get("costumes"), b.get("outfits")),
                scene_card={k: str(v) for k, v in card.items()},
                link="new_shot"))
        for nb in beats:
            if nb["outfits"]:
                nb["wardrobe"] = writer.compose_wardrobe(proj.get("costumes"), nb["outfits"])  # references only by default; the user opts in to "continue" per scene

        for i in range(1, len(beats)):
            if h3.age_changed({}, beats[i - 1], beats[i]):
                beats[i]["link"] = "new_shot"

        def apply_outline(p):
            p["title"] = str(d.get("title", p["name"]))
            p["logline"] = str(d.get("logline", ""))
            p["style_bible"] = str(d.get("style_bible", ""))
            p["characters"] = list({r["name"]: {"name": r["name"], "description": r.get("look", "")}
                                    for r in p["refs"] if r.get("kind") not in ("place", "group")}.values())
            p["locations"] = []
            p["beats"] = beats
            assign_refs(p)

        update_project(pid, apply_outline)
        try:  # positions and shots are planned before the scripts so every script keeps to them
            _set_stage(job, "Planning positions and shots...")
            proj = load_project(pid)
            total = len(staging.scenes(proj["beats"]))
            for k in range(1, total + 1, 5):
                if job["cancel"]:
                    raise Cancelled()
                part = list(range(k, min(total, k + 4) + 1))
                _set_stage(job, f"Planning positions and shots for scenes {part[0]}-{part[-1]} of {total}")
                got = writer.staging_plan(llm, load_project(pid), part, _notify(job), lambda: job["cancel"])
                update_project(pid, lambda p, got=got: staging.apply_plan(p, got))
            update_project(pid, lambda p: staging.fix_variety(p["beats"]))
        except Cancelled:
            raise
        except Exception:  # noqa: the film can still be written without a staging plan
            pass
        write_scripts(job, pid, [b["id"] for b in beats])
    return run


def job_write_missing(pid):
    def run(job):
        ids = [b["id"] for b in load_project(pid)["beats"] if not b.get("action") and not b.get("legacy_prompt")]
        if not ids:
            _set_stage(job, "")
            job["message"] = "Every scene already has a script."
            return
        write_scripts(job, pid, ids)
    return run


def job_rewrite_images(pid):
    def run(job):
        llm = cfg()["llm"]
        writer.ORIENT = orientation()
        use_image_model()
        proj = load_project(pid)
        ids = [b["id"] for b in proj["beats"] if b.get("action") or b.get("summary")]
        step, done = 6, 0
        while done < len(ids):
            if job["cancel"]:
                raise Cancelled()
            proj = load_project(pid)
            pos = {b["id"]: i for i, b in enumerate(proj["beats"])}
            chunk = [pos[i] for i in ids[done:done + step] if i in pos]
            job["progress"] = done / len(ids)
            _set_stage(job, f"Rewriting image prompts for {image_model().upper()}: scenes {done + 1}-{done + len(chunk)} of {len(ids)}")
            got = writer.rewrite_images(llm, proj, chunk, _notify(job), lambda: job["cancel"]) if chunk else {}
            new = {proj["beats"][k]["id"]: v for k, v in got.items()}

            def apply(p):
                for b in p["beats"]:
                    if b["id"] in new:
                        b["image_prompt"] = new[b["id"]]
            update_project(pid, apply)
            done += step
    return run


def job_beat_prompts(pid, bid):
    def run(job):
        find_beat(load_project(pid), bid)
        write_scripts(job, pid, [bid], enforce=False)
    return run


def ref_files_for(proj, beat):
    """Picture files and labels for the ticked references. A person who has a full-length photo for the scene's outfit
    gets it right after the face photo, labelled 'Name (outfit)'."""
    files, names = [], []
    for rid in beat.get("refs", []):
        r = next((x for x in proj["refs"] if x["id"] == rid), None)
        if r:
            path = media_dir(proj["id"], "refs") / r["file"]
            if path.exists():
                files.append(path)
                names.append(h3.group_label(r) if r.get("kind") == "group" else r["name"])
                if r.get("kind") == "person":
                    body = h3.pick_body(proj, beat, r)
                    bpath = media_dir(proj["id"], "refs") / body if body else None
                    if bpath and bpath.exists():
                        files.append(bpath)
                        names.append(f"{r['name']} (outfit)")
    return files, names


def fit_slots(files, names, slots, keep=()):
    """Too many pictures for the workflow: drop the full-length outfit photos first (last one first), then the last
    pictures. Pictures whose label is in `keep` (the place) are dropped only as a very last resort."""
    files, names = list(files), list(names)
    while len(files) > slots:
        k = next((j for j in range(len(names) - 1, -1, -1) if str(names[j] or "").endswith(" (outfit)")), None)
        if k is None:
            break
        del files[k], names[k]
    while len(files) > slots:
        k = next((j for j in range(len(names) - 1, -1, -1) if names[j] not in keep), len(names) - 1)
        del files[k], names[k]
    return files, names


def outfit_note(names):
    """One sentence telling an image model which picture is the face and which shows the clothes. names: label per picture."""
    out = []
    for k, n in enumerate(names):
        if n and str(n).endswith(" (outfit)"):
            who = n[:-9]
            face = next((j for j, x in enumerate(names) if x == who), None)
            out.append((f"picture {face + 1} is {who}'s face and hair (keep them exactly) and " if face is not None else "")
                       + f"picture {k + 1} shows {who}'s complete outfit")
    if not out:
        return ""
    return ("Reference pictures: " + "; ".join(out) + ". Copy the clothes exactly from the outfit picture: every garment and "
            "layer (a dupatta, scarf or jacket stays on if it is shown), the same colours and shades, and every accessory. "
            "If the written clothing and the outfit picture differ, the picture wins.")


def place_note(names, places):
    """One sentence telling Qwen which picture is the location, so it is used as the setting."""
    for k, n in enumerate(names):
        if n and n in places:
            return (f"Picture {k + 1} shows the location ({n}): set the scene in this place and keep its layout, "
                    f"furniture, materials and colours.")
    return ""


def _known(name, already):
    """True when everyone in this picture's label (one person or a group) is in the set `already`."""
    parts = [x.strip().lower() for x in re.split(r",|\band\b", re.sub(r" \(outfit\)$", "", str(name))) if x.strip()]
    return bool(parts) and all(x in already for x in parts)


def scene_people(proj, beat):
    """Names of the people (not places) ticked for a scene, each once."""
    places = {r["name"].lower() for r in proj["refs"] if r.get("kind") == "place"}
    out = []
    for rid in beat.get("refs", []):
        r0 = next((x for x in proj["refs"] if x["id"] == rid), None)
        for r in (h3.expand_ref(r0) if r0 else []):
            if r["name"].lower() not in places and r["name"] not in out:
                out.append(r["name"])
    return out


def chain_prefix(proj, beat, rnames, follows, film, prompt):
    """Words in front of the image prompt: which picture is who, and how many people must appear."""
    people = scene_people(proj, beat)
    prefix = " ".join(f"Image {i + 1} shows {n}." for i, n in enumerate(rnames) if n)
    if follows:
        i = next(k for k, b in enumerate(proj["beats"]) if b["id"] == beat["id"])
        already = [n for n in scene_people(proj, proj["beats"][i - 1]) if n in people]
        lead = ("Image 1 is the previous shot of this film"
                + (f" and already shows {' and '.join(already)}" if already else "")
                + ". Keep the same location, objects, colours and clothing, and show the new moment described "
                  "below with new poses and framing. Do not copy or duplicate anyone from Image 1.")
        prefix = f"{lead} {prefix}".strip()
        if any(n and any(x.strip() in people for x in re.split(r',| and ', n)) for n in rnames):
            prefix += " Use each person's own picture only for that person's face."
    elif not (rnames and film.get("ref_prefix", True)):
        prefix = ""
    if people:
        who = " and ".join(people) if len(people) < 3 else ", ".join(people[:-1]) + " and " + people[-1]
        count = "One person" if len(people) == 1 else f"Exactly {len(people)} people"
        prefix += f" {count} appear{'s' if len(people) == 1 else ''} in the new image: {who}{', each shown once' if len(people) > 1 else ''}, and nobody else."
    return f"{prefix.strip()} {prompt}".strip()


def still_inputs(proj, beat):
    """Pictures for one Qwen still: [previous scene's still] + people + places.

    Returns (files, names, follows). Without "follow" it is just the scene's own ticked pictures.
    """
    rfiles, rnames = ref_files_for(proj, beat)
    i = next(k for k, b in enumerate(proj["beats"]) if b["id"] == beat["id"])
    prev = proj["beats"][i - 1] if i else None
    if not prev or not beat.get("still_follow", True) or h3.age_changed(proj, prev, beat):
        places = {r["name"] for r in proj["refs"] if r.get("kind") == "place"}
        f4, n4 = fit_slots(rfiles, rnames, 4, places)
        return f4, n4, False
    name = prev.get("selected_image")
    path = media_dir(proj["id"], "images") / name if name else None
    if not path or not path.exists():
        raise RuntimeError(f"Scene {i} has no still yet. Make that one first, or untick "
                           f"'Still follows the previous still' in scene {i + 1}.")
    slots = sum(1 for r in ("ref1", "ref2", "ref3", "ref4") if (cfg()["mappings"].get("image") or {}).get(r))
    places = {r["name"] for r in proj["refs"] if r.get("kind") == "place"}
    pairs = list(zip(rfiles, rnames))
    everyone = [x for x in pairs if x[1] not in places]
    already = {n.lower() for n in scene_people(proj, prev)}
    # people already visible in the previous still do not get a headshot again, or the model draws them twice
    people = everyone if cfg()["film"].get("chain_headshots") else [x for x in everyone if not _known(x[1], already)]
    plc = [x for x in pairs if x[1] in places][:1]  # one place picture is always kept
    while 1 + len(people) + len(plc) > slots and any(str(x[1]).endswith(" (outfit)") for x in people):  # outfit photos give way first
        k = max(j for j, x in enumerate(people) if str(x[1]).endswith(" (outfit)"))
        del people[k]
    need = 1 + len(people) + len(plc)
    if need > slots:
        more = "Add Load Image nodes to your Qwen workflow, upload it again and map them" if need <= 4 else \
            "Qwen takes 4 pictures at most, so select fewer people"
        raise RuntimeError(f"Scene {i + 1} needs {need} picture slots (previous still + {len(people)} new people{' + the place' if plc else ''}) "
                           f"but only {slots} are mapped. {more}, or untick 'Still follows the previous still'.")
    use = people + plc
    return [path] + [x[0] for x in use], [None] + [x[1] for x in use], True


def image_model():
    m = cfg()["film"].get("image_model")
    return m if m in ("ph3", "ideogram", "krea") else "qwen"


def use_image_model():
    """Tell the writer which image model the prompts are for (call before any writer job)."""
    writer.IMAGE_MODEL = image_model()
    writer.IDEOGRAM_BOXES = bool(cfg()["film"].get("ideogram_boxes"))


def ideogram_inputs(proj, beat):
    """Reference pictures for Ideogram: only used when the workflow has Load Image nodes mapped in Setup."""
    slots = sum(1 for k in range(1, 5) if (cfg()["mappings"].get("image_ideogram") or {}).get(f"ref{k}"))
    if not slots:
        return [], []
    rfiles, rnames = ref_files_for(proj, beat)
    return fit_slots(rfiles, rnames, slots)


def ph3_inputs(proj, beat):
    """Pictures for P-H3: Picture 1 is the one being edited (the previous image, else the place), then the people."""
    rfiles, rnames = ref_files_for(proj, beat)
    i = next(k for k, b in enumerate(proj["beats"]) if b["id"] == beat["id"])
    prev = proj["beats"][i - 1] if i else None
    slots = sum(1 for k in range(1, 10) if (cfg()["mappings"].get("image_ph3") or {}).get(f"ref{k}"))
    places = {r["name"] for r in proj["refs"] if r.get("kind") == "place"}
    pairs = list(zip(rfiles, rnames))
    people = [x for x in pairs if x[1] not in places]
    plc = [x for x in pairs if x[1] in places]
    follows = bool(prev) and beat.get("still_follow", True) and not h3.age_changed(proj, prev, beat)
    if follows:
        name = prev.get("selected_image")
        path = media_dir(proj["id"], "images") / name if name else None
        if not path or not path.exists():
            raise RuntimeError(f"Image {i} has no picture yet. Make that one first, or untick "
                               f"'Follow the previous image' in image {i + 1}.")
        already = {n.lower() for n in scene_people(proj, prev)}
        extra = people if cfg()["film"].get("chain_headshots") else [x for x in people if not _known(x[1], already)]
        use = [(path, None)] + extra + plc[:1]
    else:
        use = plc[:1] + people + plc[1:]
    if not slots:
        raise RuntimeError("Upload and map your P-H3 image workflow in Setup first.")
    while len(use) > slots and any(str(x[1]).endswith(" (outfit)") for x in use):  # outfit photos give way first
        k = max(j for j, x in enumerate(use) if str(x[1]).endswith(" (outfit)"))
        del use[k]
    if len(use) > slots:
        if follows:
            raise RuntimeError(f"Image {i + 1} needs {len(use)} pictures but only {slots} are mapped for P-H3. "
                               f"Map more pictures in Setup, or untick 'Follow the previous image'.")
        use = use[:slots]
    return [x[0] for x in use], [x[1] for x in use], follows


def still_plan(proj, beat):
    """What the image model will receive for this scene: picture files, picture labels and the final prompt."""
    if image_model() == "ideogram":
        film = cfg()["film"]
        style = ph3img.shorten(ph3img.clean(proj.get("style_bible", ""))) if film.get("append_style", True) else ""
        files, names = ideogram_inputs(proj, beat)
        prompt = ideogram.for_model(beat["image_prompt"], style, bool(film.get("ideogram_boxes")))
        return files, list(names), False, prompt
    if image_model() == "krea":
        # v1 Turbo T2I: text only (Look + wardrobe). No reference packing, no still-follow chain.
        film = cfg()["film"]
        prompt = beat["image_prompt"].strip()
        if beat.get("wardrobe", "").strip() and beat["wardrobe"].strip().lower() not in prompt.lower():
            prompt = f"{prompt} Clothing, exactly: {beat['wardrobe'].strip().rstrip('.')}."
        stage = staging.text(proj, beat)
        if stage and stage.lower() not in prompt.lower():
            prompt = f"{prompt} {stage}"
        if film.get("append_style", True) and proj.get("style_bible", "").strip():
            style = ph3img.shorten(ph3img.clean(proj["style_bible"]))
            if style and style.lower() not in prompt.lower():
                prompt = f"{prompt} {style}".strip()
        return [], [], False, prompt
    if image_model() == "ph3":
        files, names, follows = ph3_inputs(proj, beat)
        film = cfg()["film"]
        style = ph3img.shorten(ph3img.clean(proj.get("style_bible", ""))) if film.get("append_style", True) else ""
        scene = ph3img.clean(beat["image_prompt"].strip())
        if beat.get("wardrobe", "").strip() and beat["wardrobe"].strip().lower() not in scene.lower():
            scene = f"{scene} Clothing, exactly: {beat['wardrobe'].strip().rstrip('.')}."
        stage = staging.text(proj, beat)
        if stage:
            scene = f"{scene} {stage}"
        who = lambda c: h3._who(c)
        if files:
            w, h = int(film.get("ph3_width") or 0), int(film.get("ph3_height") or 0)
            if w and h:
                canvas = "vertical 9:16 portrait" if h > w * 1.2 else "widescreen 16:9 landscape" if w > h * 1.2 else "square"
            else:
                canvas = "" if follows else orientation()
            prompt = ph3img.brief(proj, beat, names, follows, scene, style, who, canvas)
        else:
            prompt = f"{scene} {style}".strip()
        return files, [("The previous image" if n is None else n) for n in names], follows, prompt
    rfiles, rnames, follows = still_inputs(proj, beat)
    prompt = beat["image_prompt"].strip()
    film = cfg()["film"]
    if beat.get("wardrobe", "").strip() and beat["wardrobe"].strip().lower() not in prompt.lower():
        prompt = f"{prompt} Clothing, exactly: {beat['wardrobe'].strip().rstrip('.')}."
    note = outfit_note(rnames)
    if note:
        prompt = f"{prompt} {note}"
    pnote = place_note(rnames, {r["name"] for r in proj["refs"] if r.get("kind") == "place"})
    if pnote:
        prompt = f"{prompt} {pnote}"
    stage = staging.text(proj, beat)
    if stage and stage.lower() not in prompt.lower():
        prompt = f"{prompt} {stage}"
    if film.get("append_style", False) and proj.get("style_bible", "").strip():
        prompt = f"{prompt} Overall look: {proj['style_bible'].strip()}"
    prompt = chain_prefix(proj, beat, rnames, follows, film, prompt)
    labels = [("The previous image" if n is None else n) for n in rnames]
    return rfiles, labels, follows, prompt


def job_image(pid, bid, count, after=None):
    def run(job):
        if after and JOBS.get(after, {}).get("status") != "done":
            raise RuntimeError("Skipped: the image before this one was not made.")
        film = cfg()["film"]
        for k in range(count):
            if job["cancel"]:
                raise Cancelled()
            proj = load_project(pid)
            beat = find_beat(proj, bid)
            if not beat["image_prompt"].strip():
                raise RuntimeError("This scene has no image prompt yet.")
            job["progress"] = k / count
            rfiles, _labels, _follows, prompt = still_plan(proj, beat)
            job["message"] = (f"Uploading references (take {k + 1}/{count})" if rfiles
                              else f"Preparing prompt (take {k + 1}/{count})")
            uploaded = [upload_file(f) for f in rfiles]
            if image_model() == "ideogram":
                if not wf_path("image_ideogram").exists():
                    raise RuntimeError("Upload your Ideogram image workflow in Setup first (Image model -> Ideogram).")
                wf = build_workflow("image_ideogram", prompt, refs=uploaded, width=film.get("ideogram_width") or None,
                                    height=film.get("ideogram_height") or None)
            elif image_model() == "ph3":
                if not wf_path("image_ph3").exists():
                    raise RuntimeError("Upload your P-H3 image workflow in Setup first (Image model -> P-H3 image).")
                wf = build_workflow("image_ph3", prompt, refs=uploaded, width=film.get("ph3_width") or None,
                                    height=film.get("ph3_height") or None)
            elif image_model() == "krea":
                ensure_krea_mapping()
                wf = build_workflow("image_krea", prompt, width=film.get("width") or None,
                                    height=film.get("height") or None)
            else:
                ensure_qwen_mapping()
                wf = build_workflow("image", prompt, refs=uploaded, width=film["width"], height=film["height"])
            job["message"] = f"Rendering image (take {k + 1}/{count})"
            outs = comfy_run(wf, job)
            data, ext = fetch_output(outs, "image", wf)
            name = f"{bid}_{int(time.time())}_{k}{ext}"
            (media_dir(pid, "images") / name).write_bytes(data)

            def add(p):
                b = find_beat(p, bid)
                b["images"].append(name)
                b["selected_image"] = name
                b["still_ok"] = False  # a new picture needs a fresh OK
            update_project(pid, add)
    return run


def h3_workflow():
    """The uploaded MiniMax workflow if it is usable, otherwise the one shipped with the app."""
    p = wf_path("video_minimax")
    if p.exists():
        wf = json.loads(p.read_text("utf-8"))
        try:
            h3.check_workflow(wf)
            return wf, "your uploaded workflow"
        except RuntimeError:
            pass
    if DEFAULT_H3.exists():
        return json.loads(DEFAULT_H3.read_text("utf-8")), "built-in pi-H3 workflow"
    raise RuntimeError("Upload your MiniMax reference-to-video workflow in Setup.")


def check_krea_workflow(wf):
    """Light check: API format, a mappable prompt, and a Save Image node."""
    if not is_api_format(wf):
        raise RuntimeError("That doesn't look like an API-format ComfyUI workflow. Use Workflow -> Export (API).")
    g = guess_mapping("image_krea", wf)
    if "prompt" not in g:
        raise RuntimeError("The Krea workflow needs a prompt text field the app can fill in "
                           "(put PROMPT_HERE in the positive prompt box before exporting).")
    savers = [n for n in wf.values()
              if n.get("class_type") in ("SaveImage", "PreviewImage", "SaveImageWebsocket")
              or str(n.get("class_type", "")).startswith("Save")]
    if not savers:
        raise RuntimeError("The Krea workflow needs a Save Image node.")


def krea_workflow():
    """The uploaded Krea workflow if it is usable, otherwise the one shipped with the app.

    Built-in file is a best-effort flat Turbo T2I stub (prompt + size), not an official Comfy
    template export. Install Krea 2 Turbo weights in Comfy; replace via Setup upload.
    """
    p = wf_path("image_krea")
    if p.exists():
        wf = json.loads(p.read_text("utf-8"))
        try:
            check_krea_workflow(wf)
            return wf, "your uploaded workflow"
        except RuntimeError:
            pass
    if DEFAULT_KREA.exists():
        wf = json.loads(DEFAULT_KREA.read_text("utf-8"))
        check_krea_workflow(wf)
        return wf, "built-in Krea 2 Turbo workflow"
    raise RuntimeError("Upload your Krea 2 Turbo image workflow in Setup.")


def ensure_krea_mapping():
    """Make sure Setup mappings exist for the active Krea graph (built-in or uploaded)."""
    wf, _ = krea_workflow()
    c = cfg()
    if not (c["mappings"].get("image_krea") or {}).get("prompt"):
        c["mappings"]["image_krea"] = guess_mapping("image_krea", wf)
        save_cfg(c)
    return c["mappings"]["image_krea"]


def check_qwen_workflow(wf):
    """Light check: API format, mappable prompt, Save Image, and at least one Load Image for refs."""
    if not is_api_format(wf):
        raise RuntimeError("That doesn't look like an API-format ComfyUI workflow. Use Workflow -> Export (API).")
    g = guess_mapping("image", wf)
    if "prompt" not in g:
        raise RuntimeError("The Qwen workflow needs a prompt text field the app can fill in "
                           "(put PROMPT_HERE in the TextEncodeQwenImage21 prompt box before exporting).")
    savers = [n for n in wf.values()
              if n.get("class_type") in ("SaveImage", "PreviewImage", "SaveImageWebsocket")
              or str(n.get("class_type", "")).startswith("Save")]
    if not savers:
        raise RuntimeError("The Qwen workflow needs a Save Image node.")
    if not any(g.get(f"ref{i}") for i in range(1, 5)):
        raise RuntimeError("The Qwen workflow needs Load Image nodes for reference pictures (map ref1–ref4 in Setup).")


def qwen_workflow():
    """The uploaded Qwen image workflow if usable, otherwise the one shipped with the app.

    Built-in is a best-effort Qwen-Image 2.1 edit-style stub (TextEncodeQwenImage21 + 4 refs),
    not an official Comfy template export. Install Qwen-Image 2.1 weights; replace via Setup.
    """
    p = wf_path("image")
    if p.exists():
        wf = json.loads(p.read_text("utf-8"))
        try:
            check_qwen_workflow(wf)
            return wf, "your uploaded workflow"
        except RuntimeError:
            pass
    if DEFAULT_QWEN.exists():
        wf = json.loads(DEFAULT_QWEN.read_text("utf-8"))
        check_qwen_workflow(wf)
        return wf, "built-in Qwen-Image 2.1 workflow"
    raise RuntimeError("Upload your Qwen-Image 2.1 workflow in Setup.")


def ensure_qwen_mapping():
    """Make sure Setup mappings exist for the active Qwen graph (built-in or uploaded)."""
    wf, _ = qwen_workflow()
    c = cfg()
    if not (c["mappings"].get("image") or {}).get("prompt"):
        c["mappings"]["image"] = guess_mapping("image", wf)
        save_cfg(c)
    return c["mappings"]["image"]


def h3_plan(proj, i):
    """Work out references, the pinned frame source and the prompt for scene i."""
    beat = proj["beats"][i]
    members = h3.selected_refs(proj, beat)
    people = [r for r in members if r.get("kind") != "place"]
    for r in people:
        if sum(h3.same_person(r["name"], x["name"]) and r["name"].lower() == x["name"].lower() for x in people) > 1:
            raise RuntimeError(f"Two photos of {r['name']} are ticked in this scene. Keep only one.")
    files = h3.member_files(members)
    continued = beat.get("link") == "continue" and i > 0 and not h3.age_changed(proj, proj["beats"][i - 1], beat)
    prev_video = proj["beats"][i - 1].get("selected_video") if continued else None
    still = None
    if not continued and beat.get("use_still") and beat.get("selected_image"):
        still = beat["selected_image"]
    if not files and not continued and not still:
        raise RuntimeError("Open the scene and click the characters (or place) that should be in it.")
    show = cfg()["minimax"].get("show_frame_to_prompt", True)
    frame_pic = len(files) + 1 if (continued or still) and show else None
    if len(files) + bool(frame_pic) > 9:
        raise RuntimeError("MiniMax takes at most 9 pictures. Untick some references in this scene.")
    prompt = (beat.get("prompt_override") or "").strip() or \
        h3.compose_prompt(proj, beat, members, bool(continued or still), frame_pic)
    missing = [n for n in beat.get("characters", [])
               if not any(h3.same_person(str(n), r["name"]) for r in people)]
    warning = f"No photo is ticked for: {', '.join(map(str, missing))}." if missing else ""
    return {"files": files, "child": h3.has_child(beat, people, prompt), "continued": continued,
            "prev_video": prev_video, "still": still, "frame_pic": frame_pic, "prompt": prompt, "warning": warning}


def job_minimax(pid, bid, seconds):
    def run(job):
        proj = load_project(pid)
        i = next((k for k, b in enumerate(proj["beats"]) if b["id"] == bid), None)
        if i is None:
            raise RuntimeError("scene not found")
        beat = proj["beats"][i]
        if not beat.get("approved"):
            raise RuntimeError(f"Scene {i + 1} isn't approved yet. Check the dialogue, then tick Approved.")
        plan = h3_plan(proj, i)
        refs = []
        job["message"] = "Uploading references"
        for fn in plan["files"]:
            path = media_dir(pid, "refs") / fn
            if not path.exists():
                raise RuntimeError("A reference image is missing. Add it again on the Story tab.")
            refs.append(upload_file(path))
        first = None
        if plan["continued"]:
            if not plan["prev_video"]:
                raise RuntimeError(f"Render scene {i} first - scene {i + 1} continues from its last frame.")
            src = media_dir(pid, "videos") / plan["prev_video"]
            if not src.exists():
                raise RuntimeError("The previous clip file is missing.")
            job["message"] = f"Taking the last frame of scene {i}"
            png = h3.last_frame(src, media_dir(pid, "frames") / f"{bid}_start.png")
            first = upload_file(png)
        elif plan["still"]:
            first = upload_file(media_dir(pid, "images") / plan["still"])
        if first and plan["frame_pic"]:
            refs.append(first)
        wf, _ = h3_workflow()
        mm = cfg()["minimax"]
        graph = h3.build(wf, plan["prompt"], refs, seconds, first_frame=first, skip_loras=mm.get("skip_loras", []),
                         prefix=f"local-director/{pid}/scene{i + 1:02d}", width=mm.get("width") or None,
                         height=mm.get("height") or None, child_scene=plan["child"])
        job["message"] = "Freeing the GPU"
        writer.unload_ollama(cfg()["llm"])
        job["message"] = f"Rendering scene {i + 1}"
        outs = comfy_run(graph, job)
        data, ext = fetch_output(outs, "video", graph)
        name = f"{bid}_minimax_{int(time.time() * 1000)}{ext}"
        (media_dir(pid, "videos") / name).write_bytes(data)
        job["message"] = "Saving the last frame"
        h3.last_frame(media_dir(pid, "videos") / name, media_dir(pid, "frames") / f"{Path(name).stem}_last.png")

        def add(p):
            b = find_beat(p, bid)
            b["videos"].append({"file": name, "backend": "minimax", "seconds": seconds, "created": now(),
                                "continued_from": plan["prev_video"], "pinned": bool(first),
                                "prompt": plan["prompt"]})
            b["selected_video"] = name
        update_project(pid, add)
    return run


def job_join(pid):
    def run(job):
        proj = load_project(pid)
        clips, prev = [], None
        for i, b in enumerate(proj["beats"]):
            fn = b.get("selected_video")
            if not fn or not (media_dir(pid, "videos") / fn).exists():
                raise RuntimeError(f"Scene {i + 1} has no video yet.")
            rec = next((v for v in b["videos"] if v["file"] == fn), {})
            drop = bool(prev and rec.get("continued_from") == prev)
            clips.append((media_dir(pid, "videos") / fn, drop))
            prev = fn
        if not clips:
            raise RuntimeError("There are no scenes to join.")
        job["message"] = f"Joining {len(clips)} clips"
        out = pdir(pid) / "film"
        out.mkdir(exist_ok=True)
        h3.join(clips, out / "film.mp4")

        def done(p):
            p["film"] = {"file": "film.mp4", "created": now(), "clips": len(clips)}
        update_project(pid, done)
    return run


def job_video(pid, bid, backend, seconds):
    def run(job):
        film = cfg()["film"]
        slot = "video_ltx" if backend == "ltx" else "video_minimax"
        proj = load_project(pid)
        beat = find_beat(proj, bid)
        if not beat.get("selected_image"):
            raise RuntimeError("Generate and select a still image for this scene first.")
        img = media_dir(pid, "images") / beat["selected_image"]
        if not img.exists():
            raise RuntimeError("The selected image file is missing.")
        if not beat["video_prompt"].strip():
            raise RuntimeError("This scene has no video prompt yet.")
        job["message"] = "Uploading start frame"
        up = upload_file(img)
        wf = build_workflow(slot, beat["video_prompt"], image=up,
                            frames=ltx_frames(seconds, film["fps"]) if backend == "ltx" else None,
                            seconds=seconds)
        job["message"] = "Rendering video"
        outs = comfy_run(wf, job)
        data, ext = fetch_output(outs, "video", wf)
        name = f"{bid}_{backend}_{int(time.time())}{ext}"
        (media_dir(pid, "videos") / name).write_bytes(data)

        def add(p):
            b = find_beat(p, bid)
            b["videos"].append({"file": name, "backend": backend, "seconds": seconds, "created": now()})
            b["selected_video"] = name
        update_project(pid, add)
    return run


# --------------------------------------------------------------------------- routes: pages / media
@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/media/<pid>/<kind>/<path:fn>")
def media(pid, kind, fn):
    if kind not in ("images", "videos", "refs", "cast", "frames"):
        raise ApiError("not found", 404)
    return send_from_directory(media_dir(pid, kind), fn)


# --------------------------------------------------------------------------- routes: config / status
def public_cfg():
    c = cfg()
    for k in ("gemini", "openai"):
        c["llm"][k]["key_set"] = bool(c["llm"][k].get("api_key")) or \
            (k == "gemini" and bool(writer.gemini_key(c["llm"])))
        c["llm"][k]["api_key"] = ""
    return c


@app.route("/api/config", methods=["GET", "PUT"])
def api_config():
    if request.method == "PUT":
        body = request.get_json(force=True)
        with LOCK:
            c = cfg()
            llm = body.get("llm") or {}
            if llm.get("writer") in ("gemini", "ollama", "openai"):
                c["llm"]["writer"] = llm["writer"]
            if "review" in llm:
                c["llm"]["review"] = bool(llm["review"])
            for k in ("gemini", "ollama", "openai"):
                for field, v in (llm.get(k) or {}).items():
                    if field not in writer.DEFAULT_LLM[k] or field == "base":
                        continue
                    if field == "api_key":
                        v = str(v).strip()
                        if not v:
                            continue  # blank means keep the saved key
                        v = "" if v == "-" else v
                    c["llm"][k][field] = v
            c["llm"]["ollama"]["temperature"] = float(c["llm"]["ollama"]["temperature"])
            c["llm"]["openai"]["temperature"] = float(c["llm"]["openai"]["temperature"])
            c["llm"]["ollama"]["num_ctx"] = int(c["llm"]["ollama"]["num_ctx"])
            for k in ("comfy", "film", "minimax"):
                if k in body:
                    c[k].update(body[k])
            for k in ("clip_seconds", "fps", "width", "height", "ph3_width", "ph3_height",
                      "ideogram_width", "ideogram_height"):
                c["film"][k] = int(c["film"].get(k) or 0)
            c["film"]["ideogram_width"] = c["film"]["ideogram_width"] // 16 * 16
            c["film"]["ideogram_height"] = c["film"]["ideogram_height"] // 16 * 16
            c["film"]["ideogram_boxes"] = bool(c["film"].get("ideogram_boxes"))
            c["film"]["ph3_width"] = c["film"]["ph3_width"] // 32 * 32
            c["film"]["ph3_height"] = c["film"]["ph3_height"] // 32 * 32
            if c["film"].get("image_model") not in ("qwen", "ph3", "ideogram", "krea"):
                c["film"]["image_model"] = "qwen"
            for k in ("width", "height"):
                c["minimax"][k] = int(c["minimax"].get(k) or 0) // 32 * 32
            save_cfg(c)
    return jsonify(public_cfg())


@app.route("/api/writer/test", methods=["POST"])
def api_writer_test():
    llm = cfg()["llm"]
    try:
        text = writer.chat(llm, "You write natural spoken Hindi film dialogue.",
                           "Write one short line a wife says as her train is leaving. Reply with the line only.",
                           json_mode=False)
    except RuntimeError as e:
        raise ApiError(str(e))
    return jsonify({"writer": writer.writer_label(llm), "reply": text.strip()[:500]})


@app.route("/api/minimax")
def api_minimax():
    wf, source = h3_workflow()
    return jsonify({"source": source, "loras": h3.loras(wf), "settings": cfg()["minimax"]})


@app.route("/api/status")
def api_status():
    c = cfg()
    llm = c["llm"]
    w = llm["writer"]
    out = {"llm": {"ok": False, "models": [], "error": "", "writer": w}, "comfy": {"ok": False, "error": ""}}
    try:
        r = requests.get(llm["ollama"]["url"].rstrip("/") + "/api/tags", timeout=3)
        r.raise_for_status()
        out["llm"]["models"] = [m["name"] for m in r.json().get("models", [])]
        if w == "ollama":
            out["llm"]["ok"] = True
    except Exception:
        if w == "ollama":
            out["llm"]["error"] = "Ollama not reachable"
    if w == "gemini":  # no network call here, so the free quota isn't spent on status checks
        out["llm"]["ok"] = bool(writer.gemini_key(llm))
        out["llm"]["error"] = "" if out["llm"]["ok"] else "no API key"
    elif w == "openai":
        out["llm"]["ok"] = bool(llm["openai"]["url"] and llm["openai"]["model"])
    try:
        r = requests.get(c["comfy"]["url"].rstrip("/") + "/system_stats", timeout=4)
        r.raise_for_status()
        out["comfy"]["ok"] = True
    except Exception as e:  # noqa
        out["comfy"]["error"] = "Not reachable" if isinstance(e, requests.ConnectionError) else str(e)[:120]
    return jsonify(out)


# --------------------------------------------------------------------------- routes: projects
@app.route("/api/projects", methods=["GET", "POST"])
def api_projects():
    if request.method == "POST":
        name = (request.get_json(force=True).get("name") or "Untitled film").strip()
        return jsonify(new_project(name))
    items = []
    for d in sorted(PROJECTS.iterdir()):
        f = d / "project.json"
        if f.exists():
            try:
                p = json.loads(f.read_text("utf-8"))
                items.append({"id": p["id"], "name": p["name"], "updated": p.get("updated", ""),
                              "beats": len(p.get("beats", []))})
            except Exception:
                pass
    items.sort(key=lambda x: x["updated"], reverse=True)
    return jsonify(items)


PROJECT_FIELDS = {"name", "theme", "notes", "duration_sec", "clip_seconds", "language", "style_pref", "auto_length", "score", "title",
                  "logline", "style_bible", "characters", "locations", "use_costumes"}


@app.route("/api/projects/<pid>", methods=["GET", "PATCH", "DELETE"])
def api_project(pid):
    if request.method == "DELETE":
        shutil.rmtree(pdir(pid), ignore_errors=True)
        return jsonify({"ok": True})
    if request.method == "PATCH":
        body = request.get_json(force=True)

        def setp(p):
            for k, v in body.items():
                if k in PROJECT_FIELDS:
                    p[k] = int(v) if k in ("duration_sec", "clip_seconds") else v
            if "characters" in body or "locations" in body:
                assign_refs(p)
        update_project(pid, setp)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/rewrite-images", methods=["POST"])
def api_rewrite_images(pid):
    load_project(pid)
    return jsonify(job_public(submit("llm", "write", "Rewrite image prompts", job_rewrite_images(pid), pid)))


@app.route("/api/projects/<pid>/score", methods=["POST"])
def api_score(pid):
    load_project(pid)
    return jsonify(job_public(submit("llm", "write", "Write music plan", job_score(pid), pid)))


@app.route("/api/projects/<pid>/split-speech", methods=["POST"])
def api_split_speech(pid):
    load_project(pid)
    return jsonify(job_public(submit("llm", "write", "Split long dialogue", job_split_speech(pid), pid)))


@app.route("/api/projects/<pid>/write-missing", methods=["POST"])
def api_write_missing(pid):
    load_project(pid)
    return jsonify(job_public(submit("llm", "write", "Write missing scripts", job_write_missing(pid), pid)))


@app.route("/api/projects/<pid>/approve-all", methods=["POST"])
def api_approve_all(pid):
    def op(p):
        for b in p["beats"]:
            if b.get("action") or b.get("prompt_override") or b.get("legacy_prompt"):
                b["approved"] = True
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/beats/<bid>/h3-prompt")
def api_h3_prompt(pid, bid):
    proj = load_project(pid)
    find_beat(proj, bid)
    i = next(k for k, b in enumerate(proj["beats"]) if b["id"] == bid)
    try:
        plan = h3_plan(proj, i)
    except RuntimeError as e:
        return jsonify({"prompt": "", "problem": str(e)})
    return jsonify({"prompt": plan["prompt"], "problem": "", "warning": plan["warning"], "pictures": len(plan["files"]),
                    "continued": plan["continued"]})


@app.route("/api/projects/<pid>/render-remaining", methods=["POST"])
def api_render_remaining(pid):
    proj = load_project(pid)
    todo = [(i, b) for i, b in enumerate(proj["beats"]) if not any(v["backend"] == "minimax" for v in b["videos"])]
    waiting = [i + 1 for i, b in todo if not b.get("approved")]
    if waiting:
        raise ApiError(f"Approve these scenes first: {', '.join(map(str, waiting))}")
    busy = {j["bid"] for j in list(JOBS.values())
            if j["pid"] == pid and j["kind"] == "video" and j["status"] in ("queued", "running")}
    jobs = [job_public(submit("comfy", "video", f"Scene {i + 1} (MiniMax)",
                              job_minimax(pid, b["id"], writer.beat_seconds(proj, b)), pid, b["id"]))
            for i, b in todo if b["id"] not in busy]
    return jsonify(jobs)


@app.route("/api/projects/<pid>/join", methods=["POST"])
def api_join(pid):
    load_project(pid)
    return jsonify(job_public(submit("comfy", "join", "Join film", job_join(pid), pid)))


def _tc(frames, fps=h3.FPS):
    f = int(round(frames))
    return f"{f // (fps * 3600):02d}:{f // (fps * 60) % 60:02d}:{f // fps % 60:02d}:{f % fps:02d}"


def job_editor_export(pid):
    """Everything an editor needs: clips named in order, an EDL for DaVinci Resolve and others, the stills, and a shot list."""
    def run(job):
        import csv
        import zipfile
        proj = load_project(pid)
        base = slugify(proj.get("title") or proj["name"]) or "film"
        out = pdir(pid) / "editor_export"
        shutil.rmtree(out, ignore_errors=True)
        (out / base / "clips").mkdir(parents=True)
        (out / base / "stills").mkdir()
        rows, edl, rec, missing, unread = [], [], 0, [], []
        edl.append(f"TITLE: {proj.get('title') or proj['name']}")
        edl.append("FCM: NON-DROP FRAME")
        edl.append("")
        n = 0
        for i, b in enumerate(proj["beats"]):
            job["progress"] = i / max(1, len(proj["beats"]))
            stem = f"{i + 1:03d}_{slugify(b.get('title') or 'scene')[:40] or 'scene'}"
            vname, iname = b.get("selected_video"), b.get("selected_image")
            vpath = media_dir(pid, "videos") / vname if vname else None
            ipath = media_dir(pid, "images") / iname if iname else None
            secs = 0.0
            if vpath and vpath.exists():
                shutil.copy2(vpath, out / base / "clips" / f"{stem}.mp4")
                try:
                    secs = h3.probe(vpath)["seconds"]
                except Exception:  # noqa: a clip we can't read still goes in the folder
                    secs = 0.0
                if not secs:
                    unread.append(i + 1)
                if secs:
                    n += 1
                    frames = int(round(secs * h3.FPS))
                    edl.append(f"{n:03d}  AX       AA/V  C        {_tc(0)} {_tc(frames)} {_tc(rec + 3600 * h3.FPS)} {_tc(rec + frames + 3600 * h3.FPS)}")
                    edl.append(f"* FROM CLIP NAME: {stem}.mp4")
                    edl.append("")
                    rec += frames
            else:
                missing.append(i + 1)
            if ipath and ipath.exists():
                shutil.copy2(ipath, out / base / "stills" / f"{stem}{ipath.suffix}")
            rows.append({
                "scene": i + 1, "file": f"{stem}.mp4" if secs or (vpath and vpath.exists()) else "", "seconds": round(secs, 2),
                "planned_seconds": writer.beat_seconds(proj, b),
                "title": b.get("title", ""), "location": b.get("location", ""), "characters": ", ".join(b.get("characters", [])),
                "shot_size": b.get("shot_size", ""), "angle": b.get("angle", ""), "shot_type": b.get("shot_type", ""),
                "camera_move": b.get("move", ""), "dialogue": (b.get("dialogue") or "").replace("\n", " / "),
                "action": b.get("action", ""), "image_prompt": b.get("image_prompt", ""), "video_prompt": b.get("video_prompt", ""),
                "wardrobe": b.get("wardrobe", "")})
        (out / base / f"{base}.edl").write_text("\n".join(edl), encoding="utf-8")
        with open(out / base / "shotlist.csv", "w", newline="", encoding="utf-8-sig") as f:
            wr = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["scene"])
            wr.writeheader()
            wr.writerows(rows)
        (out / base / "README.txt").write_text(
            "Clips are numbered in story order. In DaVinci Resolve: File > Import > Timeline > Import AAF, EDL, XML... and choose the .edl file.\n"
            f"If Resolve asks, point it at the clips folder (or import the clips into the media pool first; they are matched by file name). Timeline: {h3.FPS} fps.\n"
            "shotlist.csv has every scene's shot size, angle, shot type, camera move, dialogue and prompts. The stills folder holds the chosen picture of each scene.\n"
            + (f"Scenes without a video yet (not in the timeline): {', '.join(map(str, missing))}.\n" if missing else "")
            + (f"Scenes whose clip length could not be read (the file is in clips but not in the timeline): {', '.join(map(str, unread))}.\n" if unread else ""), encoding="utf-8")
        zpath = out / f"{base}-for-editor.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for fpath in (out / base).rglob("*"):
                if fpath.is_file():
                    z.write(fpath, fpath.relative_to(out))
        job["message"] = f"Export ready: {n} clips in the timeline" + (f"; {len(missing)} scenes still have no video" if missing else "") + (f"; {len(unread)} clips could not be read" if unread else "")

        def done(p):
            p["editor_export"] = {"file": zpath.name, "created": now(), "clips": n, "missing": missing}
        update_project(pid, done)
    return run


@app.route("/api/projects/<pid>/editor-export", methods=["POST"])
def api_editor_export(pid):
    load_project(pid)
    return jsonify(job_public(submit("tools", "editor_export", "Export for editor", job_editor_export(pid), pid)))


@app.route("/editor-export/<pid>")
def editor_export_file(pid):
    ex = load_project(pid).get("editor_export") or {}
    if not ex.get("file"):
        return jsonify(error="Nothing exported yet."), 404
    return send_from_directory(pdir(pid) / "editor_export", ex["file"], as_attachment=True)


@app.route("/film/<pid>")
def film_file(pid):
    return send_from_directory(pdir(pid) / "film", "film.mp4")


@app.route("/api/projects/<pid>/costume-plan", methods=["POST"])
def api_costume_plan(pid):
    load_project(pid)
    redo = bool((request.get_json(silent=True) or {}).get("redo"))
    return jsonify(job_public(submit("llm", "costumes", "Costume plan", job_costumes(pid, redo), pid)))


@app.route("/api/projects/<pid>/staging-plan", methods=["POST"])
def api_staging_plan(pid):
    load_project(pid)
    return jsonify(job_public(submit("llm", "staging", "Positions and shots", job_staging(pid), pid)))


@app.route("/api/projects/<pid>/sets", methods=["PUT"])
def api_sets(pid):
    parsed = staging.parse_sets((request.get_json(force=True) or {}).get("text", ""))

    def op(p):
        p["sets"] = parsed
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/costumes", methods=["PUT"])
def api_costumes(pid):
    parsed = writer.parse_costumes((request.get_json(force=True) or {}).get("text", ""))

    def op(p):
        p["costumes"] = parsed
        apply_costumes(p)
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/plan", methods=["POST"])
def api_plan(pid):
    load_project(pid)
    job = submit("llm", "plan", "Plan story & prompts", job_plan(pid), pid)
    return jsonify(job_public(job))


BEAT_FIELDS = {"title", "summary", "characters", "location", "shot", "image_prompt", "video_prompt",
               "dialogue", "refs", "selected_image", "selected_video", "link", "wardrobe", "scene_card",
               "action", "camera", "sound", "approved", "prompt_override", "use_still", "ages", "still_follow", "outfits",
               "blocking", "shot_size", "angle", "move", "shot_type", "seconds", "still_ok"}


@app.route("/api/projects/<pid>/beats", methods=["POST"])
def api_beat_add(pid):
    body = request.get_json(force=True) or {}

    def add(p):
        b = blank_beat(title=body.get("title", "New scene"))
        idx = body.get("after")
        pos = next((i + 1 for i, x in enumerate(p["beats"]) if x["id"] == idx), len(p["beats"]))
        p["beats"].insert(pos, b)
    update_project(pid, add)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/beats/<bid>/add-shot", methods=["POST"])
def api_add_shot(pid, bid):
    """A new shot right after this one, in the same place with the same people, outfits and positions."""
    new = {}

    def op(p):
        k = next((i for i, x in enumerate(p["beats"]) if x["id"] == bid), None)
        if k is None:
            raise KeyError(bid)
        base = p["beats"][k]
        nb = blank_beat(
            title="New shot", summary="", characters=list(base.get("characters", [])), ages=dict(base.get("ages", {})),
            location=base.get("location", ""), wardrobe=base.get("wardrobe", ""), outfits=dict(base.get("outfits") or {}),
            blocking=copy.deepcopy(base.get("blocking") or {}), scene_card=dict(base.get("scene_card", {})),
            refs=list(base.get("refs", [])), refs_manual=base.get("refs_manual", False), link="new_shot",
            shot_size="", angle=base.get("angle", ""), move="", shot_type="")
        p["beats"].insert(k + 1, nb)
        new["id"] = nb["id"]
    update_project(pid, op)
    out = load_project(pid)
    out["_new_beat"] = new.get("id")
    return jsonify(out)


@app.route("/api/projects/<pid>/beats/<bid>", methods=["PATCH", "DELETE"])
def api_beat(pid, bid):
    body = request.get_json(silent=True) or {}

    def op(p):
        if request.method == "DELETE":
            p["beats"] = [b for b in p["beats"] if b["id"] != bid]
            return
        b = find_beat(p, bid)
        changed = False
        old_block = copy.deepcopy(b.get("blocking") or {})
        for k, v in body.items():
            if k in BEAT_FIELDS:
                if k in ("dialogue", "action", "camera", "sound", "link", "wardrobe", "prompt_override") \
                        and b.get(k) != v:
                    changed = True
                if k == "selected_image" and v != b.get("selected_image") and "still_ok" not in body:
                    b["still_ok"] = False
                if k == "still_ok" and v and not (body.get("selected_image") or b.get("selected_image")):
                    v = False
                b[k] = v
                if k == "refs":
                    b["refs_manual"] = True
                    ensure_clip_blocking(p)
                if k == "seconds":
                    try:
                        b["seconds"] = max(2, min(30, int(float(v)))) if str(v).strip() else ""
                    except (TypeError, ValueError):
                        b["seconds"] = ""
                if k == "blocking":
                    b["blocking"] = {n: staging.clean_person(x) for n, x in (v or {}).items() if isinstance(x, dict)}
                    for g in staging.scenes(p["beats"]):
                        ids_ = [p["beats"][i] for i in g]
                        if b in ids_:
                            for later in ids_[ids_.index(b) + 1:]:
                                for n, x in b["blocking"].items():
                                    if n in (later.get("blocking") or {}) and later["blocking"][n] == old_block.get(n):
                                        later["blocking"][n] = dict(x)
                if k in ("blocking", "shot_size", "angle", "shot_type"):
                    b["shot"] = staging.shot_text(b) or b.get("shot", "")
                if k == "outfits":
                    b["outfits"] = writer.clean_outfits(p.get("costumes"), v)
                    text = writer.compose_wardrobe(p.get("costumes"), b["outfits"])
                    if text and text != b.get("wardrobe"):
                        b["wardrobe"] = text
                        changed = True
        if changed and "approved" not in body:
            b["approved"] = False  # edited text needs a fresh OK
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/beats/<bid>/move", methods=["POST"])
def api_beat_move(pid, bid):
    d = -1 if request.get_json(force=True).get("dir") == "up" else 1

    def op(p):
        i = next((k for k, b in enumerate(p["beats"]) if b["id"] == bid), None)
        if i is None:
            return
        j = i + d
        if 0 <= j < len(p["beats"]):
            p["beats"][i], p["beats"][j] = p["beats"][j], p["beats"][i]
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/beats/<bid>/media", methods=["DELETE"])
def api_beat_media_delete(pid, bid):
    fn = request.get_json(force=True).get("file", "")

    def op(p):
        b = find_beat(p, bid)
        if fn in b["images"]:
            b["images"].remove(fn)
            if b["selected_image"] == fn:
                b["selected_image"] = b["images"][-1] if b["images"] else None
                b["still_ok"] = False  # selection changed or cleared — needs a fresh OK
            if not b.get("selected_image"):
                b["still_ok"] = False
            (media_dir(pid, "images") / fn).unlink(missing_ok=True)
        else:
            b["videos"] = [v for v in b["videos"] if v["file"] != fn]
            if b["selected_video"] == fn:
                b["selected_video"] = b["videos"][-1]["file"] if b["videos"] else None
            (media_dir(pid, "videos") / fn).unlink(missing_ok=True)
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/beats/<bid>/prompts", methods=["POST"])
def api_beat_prompts(pid, bid):
    find_beat(load_project(pid), bid)
    return jsonify(job_public(submit("llm", "prompts", "Rewrite prompts", job_beat_prompts(pid, bid), pid, bid)))


@app.route("/api/projects/<pid>/beats/<bid>/upload-image", methods=["POST"])
def api_upload_image(pid, bid):
    """Your own picture for a scene. It becomes the selected still and the clip opens on it."""
    f = request.files.get("file")
    if not f:
        raise ApiError("Choose an image to upload.")
    ext = Path(f.filename or "").suffix.lower()
    if ext not in IMG_EXT:
        raise ApiError("The image must be a png / jpg / webp file.")
    find_beat(load_project(pid), bid)
    name = f"{bid}_up{int(time.time())}{ext}"
    f.save(media_dir(pid, "images") / name)

    def add(p):
        b = find_beat(p, bid)
        b["images"].append(name)
        b["selected_image"] = name
        b["still_ok"] = False  # new picture needs a fresh OK
        b["use_still"] = True
        if b.get("link") == "continue":
            b["link"] = "new_shot"  # a picture you chose replaces the previous clip's last frame
    update_project(pid, add)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/next-still", methods=["POST"])
def api_next_still(pid):
    """One still at a time: the first scene whose still the user has not approved yet."""
    proj = load_project(pid)
    for i, b in enumerate(proj["beats"]):
        if b.get("still_ok") and b.get("selected_image"):
            continue
        if b.get("images"):
            raise ApiError(f"Scene {i + 1} has a still waiting for your OK. Open it, pick the take you like and press "
                           f"'Approve this still'. Then make the next one.")
        if not b["image_prompt"].strip():
            raise ApiError(f"Scene {i + 1} has no image prompt yet. Write the scripts first.")
        out = job_public(submit("comfy", "image", f"Still for scene {i + 1}", job_image(pid, b["id"], 1), pid, b["id"]))
        out["scene"] = i + 1
        return jsonify(out)
    raise ApiError("Every scene's still is approved.")


@app.route("/api/projects/<pid>/beats/<bid>/image", methods=["POST"])
def api_beat_image(pid, bid):
    count = max(1, min(8, int((request.get_json(silent=True) or {}).get("count", 1))))
    find_beat(load_project(pid), bid)
    return jsonify(job_public(submit("comfy", "image", f"Image x{count}", job_image(pid, bid, count), pid, bid)))


def pic_labels(proj, beat, files, labels):
    """Readable names for the picture list: 'Maya (face)', 'Maya (clothes, outfit A)', 'Station (place)'."""
    places = {r["name"] for r in proj["refs"] if r.get("kind") == "place"}
    people = {r["name"] for r in proj["refs"] if r.get("kind") == "person"}
    out = []
    for f, n in zip(files, labels):
        n = str(n)
        base = Path(str(f)).name
        if n.endswith(" (outfit)"):
            who = n[:-9]
            r = next((x for x in proj["refs"] if x["name"] == who), None)
            letter = next((str(b.get("outfit") or "").upper() for b in (r or {}).get("bodies", []) if b["file"] == base), "")
            out.append(f"{who} (clothes{', outfit ' + letter if letter else ''})")
        elif n in places:
            out.append(f"{n} (place)")
        elif n in people:
            out.append(f"{n} (face)")
        else:
            out.append(n)
    return out


@app.route("/api/projects/<pid>/beats/<bid>/still-prompt")
def api_still_prompt(pid, bid):
    proj = load_project(pid)
    beat = find_beat(proj, bid)
    if not beat["image_prompt"].strip():
        return jsonify({"problem": "No image prompt yet."})
    try:
        _f, labels, follows, prompt = still_plan(proj, beat)
    except RuntimeError as e:
        return jsonify({"problem": str(e)})
    out = {"prompt": prompt, "pictures": pic_labels(proj, beat, _f, labels), "follows": follows}
    if image_model() == "ideogram":
        warn = ideogram.problems(beat["image_prompt"])
        for r in proj["refs"]:
            if r.get("kind") in ("place", "group") or r["id"] not in beat.get("refs", []):
                continue
            if not (r.get("look") or "").strip():
                warn.append(f"{r['name']} has no Look text in the cast. Ideogram has no photo to copy, so add age, build, "
                            f"hair and face there or {r['name']} will look different in every scene.")
        out["warnings"] = warn
    elif image_model() == "krea":
        warn = []
        for r in proj["refs"]:
            if r.get("kind") in ("place", "group") or r["id"] not in beat.get("refs", []):
                continue
            if not (r.get("look") or "").strip():
                warn.append(f"{r['name']} has no Look text in the cast. Krea 2 has no photo to copy, so add age, build, "
                            f"hair and face there or {r['name']} will look different in every scene.")
        if warn:
            out["warnings"] = warn
    return jsonify(out)


@app.route("/api/projects/<pid>/link-all", methods=["POST"])
def api_link_all(pid):
    mode = "continue" if (request.get_json(silent=True) or {}).get("mode") == "continue" else "new_shot"

    def op(p):
        for i, b in enumerate(p["beats"]):
            b["link"] = mode if i else "new_shot"
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/images-all", methods=["POST"])
def api_images_all(pid):
    proj = load_project(pid)
    body = request.get_json(silent=True) or {}
    only_missing = body.get("only_missing", True)
    start = 0
    if body.get("from"):
        start = proj["beats"].index(find_beat(proj, body["from"]))
        only_missing = False
    jobs, last = [], None  # last = the job queued for the scene directly before this one
    for i, b in enumerate(proj["beats"]):
        if i < start or (only_missing and b["images"]):
            last = None
            continue
        after = last if b.get("still_follow", True) and image_model() not in ("ideogram", "krea") else None
        j = submit("comfy", "image", f"Still, scene {i + 1}", job_image(pid, b["id"], 1, after), pid, b["id"])
        last = j["id"]
        jobs.append(job_public(j))
    return jsonify(jobs)


@app.route("/api/projects/<pid>/beats/<bid>/video", methods=["POST"])
def api_beat_video(pid, bid):
    body = request.get_json(force=True)
    backend = body.get("backend", "ltx")
    if backend not in ("ltx", "minimax"):
        raise ApiError("backend must be ltx or minimax")
    proj = load_project(pid)
    b = find_beat(proj, bid)
    if backend == "minimax":
        if not b.get("approved"):
            raise ApiError("Approve this scene first (check the dialogue, then tick Approved).")
    elif not b.get("selected_image"):
        raise ApiError("Pick a still image for this scene first.")
    seconds = float(body.get("seconds") or writer.beat_seconds(proj, b))
    seconds = int(seconds) if seconds == int(seconds) else seconds
    n = next(k for k, x in enumerate(proj["beats"]) if x["id"] == bid) + 1
    label = f"Scene {n} ({'LTX' if backend == 'ltx' else 'MiniMax'})"
    fn = job_video(pid, bid, backend, seconds) if backend == "ltx" else job_minimax(pid, bid, seconds)
    return jsonify(job_public(submit("comfy", "video", label, fn, pid, bid)))


# references
@app.route("/api/projects/<pid>/refs", methods=["POST"])
def api_ref_add(pid):
    f = request.files.get("file")
    name = (request.form.get("name") or "").strip()
    if not f or not name:
        raise ApiError("Give the reference a name and choose an image.")
    ext = Path(f.filename).suffix.lower()
    if ext not in IMG_EXT:
        raise ApiError("Reference must be a png / jpg / webp image.")
    rid = "r" + uuid.uuid4().hex[:6]
    fn = f"{rid}{ext}"
    load_project(pid)
    f.save(media_dir(pid, "refs") / fn)
    info = ref_info(request.form)

    def add(p):
        p["refs"].append({"id": rid, "name": name, "file": fn, "kind": "person", "age": "adult", "who": "",
                          "look": "", **info})
        if p.get("refs_drag_order"):
            p["refs_drag_order"] = [x for x in p["refs_drag_order"] if x != rid] + [rid]
        assign_refs(p)
    update_project(pid, add)
    return jsonify(load_project(pid))


def ref_info(data):
    out = {k: str(data[k]).strip() for k in ("kind", "age", "who", "look", "members") if k in data}
    if out.get("kind") not in (None, "person", "place", "group") or out.get("age") not in (None, *h3.AGES):
        raise ApiError("unknown reference type or age")
    return out


@app.route("/api/projects/<pid>/refs", methods=["PUT"])
def api_refs_reorder(pid):
    """Save a new display order for headshot and scene references. Scene ticks stay on the same ids."""
    body = request.get_json(force=True) or {}
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
        raise ApiError("Send the reference ids in the new order.")

    def op(p):
        current = [r["id"] for r in p["refs"]]
        if sorted(ids) != sorted(current) or len(ids) != len(set(ids)):
            raise ApiError("The new order must list every reference once.")
        by_id = {r["id"]: r for r in p["refs"]}
        p["refs"] = [by_id[i] for i in ids]
        if body.get("remember_drag"):
            p["refs_drag_order"] = list(ids)
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/refs/<rid>", methods=["PATCH"])
def api_ref_edit(pid, rid):
    body = request.get_json(force=True)
    info = ref_info(body)
    if str(body.get("name", "")).strip():
        info["name"] = str(body["name"]).strip()

    def op(p):
        r = next((x for x in p["refs"] if x["id"] == rid), None)
        if not r:
            raise ApiError("reference not found", 404)
        r.update(info)
        assign_refs(p)
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/refs/<rid>/file", methods=["POST"])
def api_ref_replace(pid, rid):
    """Swap the picture for an existing reference. The id stays the same, so scene ticks stay."""
    f = request.files.get("file")
    ext = Path(f.filename or "").suffix.lower() if f else ""
    if not f or ext not in IMG_EXT:
        raise ApiError("Choose a png / jpg / webp image.")
    load_project(pid)
    fn = f"{rid}{uuid.uuid4().hex[:5]}{ext}"
    dest = media_dir(pid, "refs") / fn
    f.save(dest)

    def op(p):
        r = next((x for x in p["refs"] if x["id"] == rid), None)
        if not r:
            dest.unlink(missing_ok=True)
            raise ApiError("reference not found", 404)
        old = r.get("file")
        r["file"] = fn
        if old and old != fn:
            (media_dir(pid, "refs") / Path(old).name).unlink(missing_ok=True)
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/refs/<rid>/body", methods=["POST"])
def api_ref_body_add(pid, rid):
    """A full-length photo of this person wearing one outfit (A, B, C...). Empty outfit = any."""
    f = request.files.get("file")
    ext = Path(f.filename).suffix.lower() if f else ""
    if not f or ext not in IMG_EXT:
        raise ApiError("Choose a png / jpg / webp full-length photo.")
    outfit = re.sub(r"[^A-Za-z0-9]", "", request.form.get("outfit") or "")[:3].upper()
    fn = f"{rid}_body{uuid.uuid4().hex[:5]}{ext}"
    load_project(pid)
    f.save(media_dir(pid, "refs") / fn)

    def op(p):
        r = next((x for x in p["refs"] if x["id"] == rid), None)
        if not r or r.get("kind") != "person":
            (media_dir(pid, "refs") / fn).unlink(missing_ok=True)
            raise ApiError("Add full-length photos to a person's photo.", 404)
        bodies = [b for b in r.get("bodies") or [] if str(b.get("outfit", "")).upper() != outfit or not outfit]
        for b in (r.get("bodies") or []):
            if outfit and str(b.get("outfit", "")).upper() == outfit:  # replaces the old photo of that outfit
                (media_dir(pid, "refs") / b["file"]).unlink(missing_ok=True)
        r["bodies"] = bodies + [{"file": fn, "outfit": outfit}]
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/refs/<rid>/body/<fn>", methods=["POST"])
def api_ref_body_replace(pid, rid, fn):
    """Swap one full-length outfit photo. The outfit letter stays the same."""
    f = request.files.get("file")
    ext = Path(f.filename or "").suffix.lower() if f else ""
    if not f or ext not in IMG_EXT:
        raise ApiError("Choose a png / jpg / webp full-length photo.")
    load_project(pid)
    new_fn = f"{rid}_body{uuid.uuid4().hex[:5]}{ext}"
    dest = media_dir(pid, "refs") / new_fn
    f.save(dest)
    old = Path(fn).name

    def op(p):
        r = next((x for x in p["refs"] if x["id"] == rid), None)
        body = next((b for b in (r or {}).get("bodies") or [] if b.get("file") == old), None)
        if not r or not body:
            dest.unlink(missing_ok=True)
            raise ApiError("outfit photo not found", 404)
        body["file"] = new_fn
        (media_dir(pid, "refs") / old).unlink(missing_ok=True)
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/refs/<rid>/body/<fn>", methods=["DELETE"])
def api_ref_body_del(pid, rid, fn):
    def op(p):
        r = next((x for x in p["refs"] if x["id"] == rid), None)
        if r:
            r["bodies"] = [b for b in r.get("bodies") or [] if b["file"] != fn]
            (media_dir(pid, "refs") / Path(fn).name).unlink(missing_ok=True)
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/refs/<rid>", methods=["DELETE"])
def api_ref_del(pid, rid):
    def op(p):
        r = next((x for x in p["refs"] if x["id"] == rid), None)
        if r:
            (media_dir(pid, "refs") / r["file"]).unlink(missing_ok=True)
            for b in r.get("bodies") or []:
                (media_dir(pid, "refs") / b["file"]).unlink(missing_ok=True)
        p["refs"] = [x for x in p["refs"] if x["id"] != rid]
        if p.get("refs_drag_order"):
            p["refs_drag_order"] = [x for x in p["refs_drag_order"] if x != rid]
        for b in p["beats"]:
            b["refs"] = [x for x in b["refs"] if x != rid]
    update_project(pid, op)
    return jsonify(load_project(pid))


@app.route("/api/projects/<pid>/assign-refs", methods=["POST"])
def api_assign_refs(pid):
    update_project(pid, assign_refs)
    return jsonify(load_project(pid))


# export
@app.route("/api/projects/<pid>/export", methods=["POST"])
def api_export(pid):
    proj = load_project(pid)
    out = pdir(pid) / "export"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    lines = [f"# {proj['title'] or proj['name']}", "", proj["logline"], "", f"_Style:_ {proj['style_bible']}", ""]
    concat = []
    for i, b in enumerate(proj["beats"], 1):
        stem = f"{i:02d}_{slugify(b['title'])}"
        lines += [f"## {i}. {b['title']}", "", b["summary"], "", f"**Shot:** {b['shot']}", "",
                  f"**Image prompt:** {b['image_prompt']}", "", f"**Video prompt:** {b['video_prompt']}", ""]
        if b["dialogue"]:
            lines += [f"**Dialogue:** {b['dialogue']}", ""]
        if b["selected_image"]:
            src = media_dir(pid, "images") / b["selected_image"]
            if src.exists():
                shutil.copy(src, out / f"{stem}{src.suffix}")
                lines += [f"![scene {i}]({stem}{src.suffix})", ""]
        if b["selected_video"]:
            src = media_dir(pid, "videos") / b["selected_video"]
            if src.exists():
                shutil.copy(src, out / f"{stem}{src.suffix}")
                concat.append(f"file '{stem}{src.suffix}'")
    (out / "storyboard.md").write_text("\n".join(lines), "utf-8")
    (out / "clips_in_order.txt").write_text("\n".join(concat), "utf-8")
    (out / "project.json").write_text(json.dumps(proj, indent=2, ensure_ascii=False), "utf-8")
    return jsonify({"path": str(out), "videos": len(concat)})


@app.route("/api/projects/<pid>/open-folder", methods=["POST"])
def api_open(pid):
    p = pdir(pid)
    target = p / "export" if (p / "export").exists() and (request.get_json(silent=True) or {}).get("export") else p
    try:
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(target)])
    except Exception:
        pass
    return jsonify({"path": str(target)})


# --------------------------------------------------------------------------- routes: jobs
def job_public(j):
    out = {k: j[k] for k in ("id", "lane", "kind", "label", "pid", "bid", "status", "message", "progress",
                             "error", "created")}
    out["stage"] = j.get("stage") or ""
    started, ended = j.get("started"), j.get("ended")
    if started is not None:
        out["started"] = float(started)
    if ended is not None and started is not None:
        out["duration"] = max(0.0, round(float(ended) - float(started), 1))
    return out


@app.route("/api/jobs")
def api_jobs():
    with LOCK:
        return jsonify([job_public(JOBS[i]) for i in JOB_ORDER if i in JOBS][-40:])


@app.route("/api/jobs/<jid>/cancel", methods=["POST"])
def api_job_cancel(jid):
    j = JOBS.get(jid)
    if not j:
        raise ApiError("job not found", 404)
    j["cancel"] = True
    if j["status"] == "queued":
        j["status"] = "cancelled"
        j["stage"] = ""
        j["message"] = "Cancelled"
        j["ended"] = time.time()
    return jsonify(job_public(j))


@app.route("/api/jobs/clear", methods=["POST"])
def api_jobs_clear():
    with LOCK:
        for i in list(JOB_ORDER):
            if JOBS[i]["status"] in ("done", "error", "cancelled"):
                JOB_ORDER.remove(i)
                JOBS.pop(i, None)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- routes: workflows
@app.route("/api/workflows/<slot>", methods=["GET", "POST"])
def api_workflow(slot):
    p = wf_path(slot)
    if request.method == "POST":
        f = request.files.get("file")
        try:
            wf = json.loads(f.read().decode("utf-8-sig")) if f else request.get_json(force=True)
        except Exception:
            raise ApiError("That file isn't valid JSON.")
        if isinstance(wf, dict) and "nodes" in wf and "links" in wf:
            raise ApiError("That's the normal workflow save. In ComfyUI use Workflow -> Export (API) and upload that file instead.")
        if not is_api_format(wf):
            raise ApiError("That doesn't look like an API-format ComfyUI workflow. Use Workflow -> Export (API).")
        if slot == "video_minimax":
            try:
                h3.check_workflow(wf)
            except RuntimeError as e:
                raise ApiError(str(e))
        if slot == "image_krea":
            try:
                check_krea_workflow(wf)
            except RuntimeError as e:
                raise ApiError(str(e))
        if slot == "image":
            try:
                check_qwen_workflow(wf)
            except RuntimeError as e:
                raise ApiError(str(e))
        p.write_text(json.dumps(wf), "utf-8")
        c = cfg()
        c["mappings"][slot] = guess_mapping(slot, wf)
        if slot == "video_minimax":
            c["minimax"]["skip_loras"] = []
        save_cfg(c)

    def _builtin_slot_payload(resolve):
        try:
            wf, source = resolve()
        except RuntimeError:
            return jsonify({"exists": False, "nodes": [], "mapping": {}, "source": None, "uploaded": False})
        c = cfg()
        mapping = c["mappings"].get(slot) or {}
        if not mapping.get("prompt"):
            c["mappings"][slot] = guess_mapping(slot, wf)
            save_cfg(c)
            mapping = c["mappings"][slot]
        return jsonify({"exists": True, "nodes": inspect_wf(wf), "mapping": mapping,
                        "guess": guess_mapping(slot, wf), "source": source, "uploaded": p.exists()})

    if slot == "image_krea":
        return _builtin_slot_payload(krea_workflow)
    if slot == "image":
        return _builtin_slot_payload(qwen_workflow)
    if not p.exists():
        return jsonify({"exists": False, "nodes": [], "mapping": {}})
    wf = json.loads(p.read_text("utf-8"))
    return jsonify({"exists": True, "nodes": inspect_wf(wf), "mapping": cfg()["mappings"].get(slot, {}),
                    "guess": guess_mapping(slot, wf)})


@app.route("/api/workflows/<slot>/guess", methods=["POST"])
def api_guess(slot):
    wf = load_wf(slot)
    c = cfg()
    c["mappings"][slot] = guess_mapping(slot, wf)
    save_cfg(c)
    return jsonify(c["mappings"][slot])


@app.route("/api/workflows/<slot>/mapping", methods=["PUT"])
def api_mapping(slot):
    if slot == "image_krea":
        krea_workflow()  # ensure a graph exists (built-in or uploaded) before saving maps
    elif slot == "image":
        qwen_workflow()
    else:
        wf_path(slot)
    m = request.get_json(force=True)
    clean = {k: v for k, v in m.items() if isinstance(v, dict) and v.get("node") and v.get("field")}
    c = cfg()
    c["mappings"][slot] = clean
    save_cfg(c)
    return jsonify(clean)


# --------------------------------------------------------------------------- main
# Access lines ("GET /… 200") are pure spam once the UI is open; keep WARNING+ for real faults.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

for _lane in LANES:
    threading.Thread(target=worker, args=(_lane,), daemon=True).start()

if __name__ == "__main__":
    print("\n  Local Director running at http://127.0.0.1:7860\n")
    app.run(host="127.0.0.1", port=7860, threaded=True, debug=False)
