"""MiniMax H3 reference-to-video: prompt building, workflow patching, last-frame grab and film joining."""
import staging
import json
import random
import re
import subprocess
from pathlib import Path

REF_NODE = "MiniMaxH3ReferenceToVideo"
GUIDE_NODE = "MiniMaxH3AddGuide"
FPS = 24

INLINE_RE = re.compile(r'([^\s:"“”.…,;|/-][^:"“”]{0,40}?)\s*(?:\(([^)]*)\))?\s*[:：]\s*["“]([^"”]+)["”]')
DIALOGUE_RE = re.compile(r"^\s*([^:()]{1,60}?)\s*(?:\(([^)]*)\))?\s*[:：]\s*(.+?)\s*$")


# --------------------------------------------------------------------------- prompt
def parse_dialogue(text):
    """'Name (acting note): line' per row. Returns list of (speaker, note, line)."""
    out = []
    for row in (text or "").splitlines():
        row = row.strip().replace("**", "")
        if not row:
            continue
        inline = list(INLINE_RE.finditer(row))  # Name: "..." Name: "..." on one row
        if inline and not INLINE_RE.sub("", row).strip(" .…,;|/-—"):
            out += [(m.group(1).strip(), (m.group(2) or "").strip(), m.group(3).strip()) for m in inline]
            continue
        m = DIALOGUE_RE.match(row)
        if not m:
            raise RuntimeError(f"Dialogue line needs the form  Name (acting note): words  ->  {row}")
        out.append((m.group(1).strip(), (m.group(2) or "").strip(), m.group(3).strip()))
    return out


AGES = ("child", "teen", "young adult", "adult", "older")
MINOR_AGES = {"child", "teen"}
CHILD_WORDS = re.compile(r"\b(child|children|childhood|kids?|baby|toddler|infant|minor|teen|teens|teenager|teenage|"
                         r"schoolgirl|schoolboy|little (?:girl|boy)|young (?:girl|boy))\b|बच्च|बालक|बालिका", re.I)
ADULT_ONLY = re.compile(r"\b(nude|nudity|naked|sex|sexual|sexy|erotic|seductive|sensual|lingerie|undress\w*|"
                        r"topless|cleavage|breasts?)\b", re.I)
BODY_LORA = re.compile(r"breast|boob|bust|butt|nsfw|nude|naked|porn|body.?slider", re.I)


def norm_age(value):
    v = str(value or "").strip().lower()
    return {"kid": "child", "childhood": "child", "teenager": "teen", "young": "young adult",
            "youth": "young adult", "old": "older", "elderly": "older"}.get(v, v if v in AGES else "")


def beat_ages(beat):
    return {str(k).strip().lower(): norm_age(v) for k, v in (beat.get("ages") or {}).items() if norm_age(v)}


def same_person(a, b):
    """'Arjun' and 'Arjun Verma' are the same person."""
    a, b = (re.sub(r"\s*[\(\[].*?[\)\]]", "", x).strip().lower() for x in (a, b))  # "Charan Singh (man)" -> "charan singh"
    return bool(a and b) and (a == b or a == b.split()[0] or b == a.split()[0])


def split_members(text):
    """"Ishaan (man), Ria (woman), Kabir (man)" -> [("Ishaan", "man"), ...] (names left to right in a group photo)."""
    out = []
    for part in re.split(r"[,;\n]+", text or ""):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(.*?)\s*[\(\[](.*?)[\)\]]\s*$", part)
        out.append((m.group(1).strip(), m.group(2).strip().lower()) if m else (part, ""))
    return [x for x in out if x[0]]


def group_label(r):
    names = [n for n, _ in split_members(r.get("members"))] or [r["name"]]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def expand_ref(r):
    """A group photo becomes one person per member, all pointing at the same picture."""
    if r.get("kind") != "group":
        return [r]
    mem = split_members(r.get("members"))
    if not mem:
        return [{**r, "kind": "person"}]
    n = len(mem)
    where = {2: ["on the left", "on the right"], 3: ["on the left", "in the middle", "on the right"]}.get(n)
    out = []
    for i, (name, who) in enumerate(mem):
        pos = where[i] if where else f"number {i + 1} from the left"
        look = f"the person {pos} in the group photo" + (f", {r['look'].strip().rstrip('.')}" if r.get("look", "").strip() else "")
        out.append({**r, "kind": "person", "name": name, "who": who or r.get("who", ""), "look": look,
                    "pic_key": group_label(r)})
    return out


def pick_body(proj, beat, r):
    """File name of the full-length (outfit) photo of this person that matches the outfit chosen for the scene, or ''."""
    bodies = r.get("bodies") or []
    if not bodies:
        return ""
    outs = beat.get("outfits") or {}
    letter = next((str(v).upper() for k, v in outs.items() if same_person(k, r["name"])), "")
    if letter:
        for b in bodies:
            if str(b.get("outfit", "")).upper() == letter:
                return b["file"]
        for b in bodies:
            if not b.get("outfit"):
                return b["file"]
        return ""  # the scene wears an outfit that has no photo: the written costume is used
    return bodies[0]["file"]


def selected_refs(proj, beat):
    """The pictures ticked for this scene: people first, then places. A group photo gives one person per member.
    A person who has a full-length photo for the scene's outfit carries it as body_file."""
    by_id = {r["id"]: r for r in proj.get("refs", [])}
    chosen = []
    for i in beat.get("refs", []):
        if i not in by_id:
            continue
        for x in expand_ref(by_id[i]):
            if by_id[i].get("kind") == "person":
                body = pick_body(proj, beat, by_id[i])
                if body:
                    x = {**x, "body_file": body}
            chosen.append(x)
    return sorted(chosen, key=lambda r: r.get("kind") == "place")


def member_files(members):
    """Picture files in connection order: each person's face photo, then their full-length outfit photo."""
    files = []
    for c in members:
        for f in (c["file"], c.get("body_file")):
            if f and f not in files:
                files.append(f)
    return files


def scene_ages(proj, beat):
    return {r["name"].strip().lower(): r.get("age", "adult")
            for r in selected_refs(proj, beat) if r.get("kind") != "place"}


def age_changed(proj, a, b):
    """True when someone who is in both scenes is a different age (a time jump)."""
    def grown(ages):
        return {n: "adult" if v == "young adult" else v for n, v in ages.items()}
    x = grown(scene_ages(proj, a) or beat_ages(a))
    y = grown(scene_ages(proj, b) or beat_ages(b))
    return any(x[n] != y[n] for n in set(x) & set(y))


def has_child(beat, members, prompt=""):
    ages = set(beat_ages(beat).values()) | {c.get("age", "adult") for c in members}
    text = " ".join([prompt] + [str(beat.get(k, "")) for k in ("title", "summary", "action", "wardrobe", "legacy_prompt")]
                    + [str(x) for x in beat.get("characters", [])])
    return bool(ages & MINOR_AGES) or bool(CHILD_WORDS.search(text))


def _who(c):
    who = (c.get("who") or "person").strip()
    age = c.get("age", "adult")
    if not c.get("who"):
        return {"child": "young child", "teen": "teenager", "young adult": "young adult",
                "older": "older person"}.get(age, "person")
    young = {"woman": "girl", "female": "girl", "wife": "girl", "man": "boy", "male": "boy", "husband": "boy"}
    if age == "child":
        return f"{young.get(who.lower(), who)} (a young child)"
    if age == "teen":
        return f"teenage {young.get(who.lower(), who)}"
    if age in ("young adult", "older"):
        return f"{'young' if age == 'young adult' else 'older'} {who}"
    return who


def unticked_person_names(proj, members):
    """Library people who are not ticked for this clip, including group members."""
    ticked = [c["name"] for c in members if c.get("kind") != "place"]
    names = []
    for r in proj.get("refs") or []:
        if r.get("kind") == "place":
            continue
        raw = [n for n, _ in split_members(r.get("members"))] if r.get("kind") == "group" else [r.get("name")]
        for name in raw:
            name = (name or "").strip()
            if name and not any(same_person(name, t) for t in ticked) and name not in names:
                names.append(name)
    return names


def omit_unticked_names(text, names, ticked):
    """Drop unticked people from prompt text. Stored scene fields are left unchanged."""
    out = str(text or "")
    labels = []
    ticked_first = {t.split()[0].lower() for t in ticked if t.split()}
    for name in names:
        labels.append(name)
        first = name.split()[0] if name.split() else ""
        if first and first.lower() not in ticked_first:
            labels.append(first)
    for label in sorted(set(labels), key=len, reverse=True):
        out = re.sub(rf"(?<!\w){re.escape(label)}(?!\w)", "", out, flags=re.I)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def compose_prompt(proj, beat, members, continued, frame_picture):
    """Build the six-section MiniMax H3 full-reference prompt.

    members: the ticked references in the order their pictures are connected (<Picture 1>, <Picture 2>...).
    """
    files = member_files(members)
    people = [c for c in members if c.get("kind") != "place"]
    unticked = unticked_person_names(proj, members)
    ticked_names = [c["name"] for c in people]
    firsts = [c["name"].split()[0].lower() for c in people if c["name"].split()]
    tags = {}
    for i, c in enumerate(members):
        name = c["name"].strip()
        tags[name] = f"<Subject {i + 1}>"
        first = name.split()[0]
        if c.get("kind") != "place" and firsts.count(first.lower()) == 1:
            tags.setdefault(first, f"<Subject {i + 1}>")

    def tagged(text):
        if not tags:
            return text
        pattern = "|".join(re.escape(n) for n in sorted(tags, key=len, reverse=True))
        lower = {n.lower(): t for n, t in tags.items()}
        return re.sub(rf"(?<!\w)(?:{pattern})(?!\w)", lambda m: lower[m.group(0).lower()], text, flags=re.I)

    defs, keep = [], []
    for i, c in enumerate(members):
        pic = files.index(c["file"]) + 1
        look = f", {c['look'].strip().rstrip('.')}" if c.get("look", "").strip() else ""
        if c.get("kind") == "place":
            defs.append(f"<Subject {i + 1}> is the {c['name']} environment in <Picture {pic}>{look}.")
            keep.append(f"<Subject {i + 1}> (appears in [Shot 1]): partially_preserved - the architecture, furnishings, "
                        f"materials and colours from <Picture {pic}> are retained; the camera angle may differ.")
        else:
            body = files.index(c["body_file"]) + 1 if c.get("body_file") else 0
            defs.append(f"<Subject {i + 1}> is {c['name']}, the {_who(c)} in <Picture {pic}>{look}."
                        + (f" The full outfit of <Subject {i + 1}> is shown in <Picture {body}>." if body else ""))
            keep.append(f"<Subject {i + 1}> (appears in [Shot 1]): fully_preserved - the face, facial structure, "
                        f"skin tone and hair from <Picture {pic}> are retained exactly"
                        + (f", and the complete outfit from <Picture {body}> (every garment, accessory, colour and shade, "
                           f"including any dupatta, scarf or jacket) is worn exactly as shown." if body else "."))
    if continued and frame_picture:
        defs.append(f"<Picture {frame_picture}> is the first frame of [Shot 1], the final frame of the previous clip.")
        keep.append(f"<Picture {frame_picture}> ([Shot 1] first frame): fully_preserved - composition, positions, "
                    f"clothing, background and lighting carry on without a jump.")

    present = " and ".join(f"<Subject {i + 1}>" for i, c in enumerate(members) if c.get("kind") != "place")
    task = "keyframe completion + reference generation" if continued and frame_picture else "reference generation"
    head = ["subject_definitions:", *defs, "",
            "summary:",
            f"[{task}] {tagged(omit_unticked_names(beat.get('summary') or beat.get('title') or 'A single scene', unticked, ticked_names)).rstrip('.')}. "
            f"The scene features {present or 'the described setting'}.", "",
            "retention_analysis:", *keep, ""]

    legacy = "" if beat.get("action") else (beat.get("legacy_prompt") or "").strip()
    if legacy:  # scene written by an earlier version of the app: keep its text, add the picture references
        legacy = re.sub(r"^integrated_multimodal_description\s*:\s*", "", legacy)
        spoken = re.split(r"(\n\s*overall_soundscape\s*:)", legacy, maxsplit=1)
        body = tagged(spoken[0]) + "".join(spoken[1:])
        out = head + ["detailed_description:", body]
        if "overall_soundscape" not in legacy:
            out += ["", "overall_soundscape: " + (beat.get("sound") or "Quiet natural ambience matching the location."),
                    "", "non_diegetic_music: N/A"]
        return "\n".join(out)

    lines = parse_dialogue(beat.get("dialogue", ""))
    speakers = {}
    spoken = []
    for speaker, note, words in lines:
        if any(same_person(speaker, name) for name in unticked):
            continue
        sid = speakers.setdefault(speaker.lower(), f"S{len(speakers) + 1}")
        tag = next((t for n, t in tags.items() if n.lower() == speaker.lower()), None) or \
            next((f"<Subject {i + 1}>" for i, c in enumerate(members)
                  if c.get("kind") != "place" and same_person(speaker, c["name"])), None)
        who = f"{tag} ({sid})" if tag else f"{speaker} ({sid})"
        manner = f", {tagged(note).rstrip('.')}," if note else ""
        words = words.strip().strip('"“”')
        if not re.search(r"[.?!।…]$", words):
            words += "।" if proj.get("language", "").lower().startswith("hi") else "."
        lang = proj.get("language") or "Hindi"
        spoken.append(f"{who}{manner} says, <d>[{lang}] {words}</d>")

    action = tagged(omit_unticked_names(beat.get("action") or beat.get("summary") or "", unticked, ticked_names)).strip()
    if not action:
        raise RuntimeError("This scene has no action description yet. Write the script first.")
    opening = f"The shot begins from <Picture {frame_picture}>. " if continued and frame_picture else ""
    stage = staging.short_text(proj, beat) if (beat.get("blocking") or beat.get("shot_size") or beat.get("move")) else ""
    if stage:
        parts = [opening, tagged(stage).rstrip() + " "]
    else:
        parts = [opening, f"{beat.get('shot', '').rstrip('.')}. " if beat.get("shot") else ""]
    if beat.get("location"):
        parts.append(f"Setting: {beat['location'].rstrip('.')}. ")
    if beat.get("wardrobe"):
        parts.append(f"{tagged(beat['wardrobe']).rstrip('.')}. ")
    parts.append(action.rstrip(".") + ". ")
    if beat.get("camera"):
        parts.append(f"{tagged(beat['camera']).rstrip('.')}. ")
    if spoken:
        parts.append(" ".join(spoken) + " Lips stay closed whenever a person is not speaking.")
    else:
        parts.append("Nobody speaks.")

    style = (proj.get("style_bible") or proj.get("style_pref") or "Cinematic realism").strip().rstrip(".")
    return "\n".join(head + [
        "detailed_description:",
        f"The target video is live-action. {style}.",
        "[Shot 1] " + "".join(parts).strip(), "",
        "overall_soundscape: " + (beat.get("sound") or "Quiet natural ambience matching the location."), "",
        "non_diegetic_music: N/A",
    ])


# --------------------------------------------------------------------------- workflow
def frame_count(seconds):
    n = max(5, round(float(seconds) * FPS))
    while n % 17 != 5:
        n += 1
    return n


def find_nodes(wf, class_type):
    return [nid for nid, n in wf.items() if n.get("class_type") == class_type]


def links_of(node):
    return [v[0] for v in node.get("inputs", {}).values()
            if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], int)]


def check_workflow(wf):
    if len(find_nodes(wf, REF_NODE)) != 1:
        raise RuntimeError("The MiniMax workflow needs exactly one 'MiniMax H3 Reference to Video' node.")
    if not find_nodes(wf, "SaveVideo") and not find_nodes(wf, "VHS_VideoCombine"):
        raise RuntimeError("The MiniMax workflow needs a Save Video node.")
    ref = wf[find_nodes(wf, REF_NODE)[0]]
    if not isinstance(ref["inputs"].get("vae"), list):
        raise RuntimeError("Connect the video VAE to the MiniMax H3 Reference to Video node.")


def loras(wf):
    out = []
    for nid, n in wf.items():
        if "lora" in n.get("class_type", "").lower() and "lora_name" in n.get("inputs", {}):
            out.append({"node": nid, "name": n["inputs"]["lora_name"],
                        "strength": n["inputs"].get("strength_model")})
    return out


def _free_id(wf, start):
    while str(start) in wf:
        start += 1
    return str(start)


def _rewire(wf, old, new, skip=()):
    for nid, n in wf.items():
        if nid in skip:
            continue
        for k, v in n.get("inputs", {}).items():
            if isinstance(v, list) and v == old:
                n["inputs"][k] = list(new)


def _prune(wf):
    """Keep only what feeds the saved video (plus clean-up nodes hanging off it).

    This drops the built-in prompt upsampler, preview boxes and unused image loaders.
    """
    savers = [nid for nid, n in wf.items() if n.get("class_type") in ("SaveVideo", "VHS_VideoCombine")]
    roots = list(savers)
    roots += [nid for nid, n in wf.items()
              if n.get("class_type") in ("VRAMCleanup", "RAMCleanup") and set(links_of(n)) & set(savers)]
    keep, todo = set(), roots
    while todo:
        nid = todo.pop()
        if nid in keep or nid not in wf:
            continue
        keep.add(nid)
        todo += links_of(wf[nid])
    return {nid: n for nid, n in wf.items() if nid in keep}


def build(wf, prompt, ref_images, seconds, first_frame=None, skip_loras=(), prefix=None,
          width=None, height=None, seed=None, child_scene=False):
    """Return a patched copy of the workflow.

    ref_images: ComfyUI file names, in <Picture N> order.
    first_frame: ComfyUI file name to pin at frame 0 of the new clip.
    """
    wf = json.loads(json.dumps(wf))
    check_workflow(wf)
    ref_id = find_nodes(wf, REF_NODE)[0]
    ref = wf[ref_id]["inputs"]
    if len(ref_images) > 9:
        raise RuntimeError("MiniMax H3 accepts at most 9 reference images.")

    if child_scene and ADULT_ONLY.search(prompt):
        raise RuntimeError("This scene includes a child, so adult or body-focused wording is not allowed in it.")
    drop = set(skip_loras)
    for nid, n in wf.items():
        if "lora" in n.get("class_type", "").lower():
            # body-shape / adult LoRAs are never applied; scenes with a child get no LoRA at all
            if child_scene or BODY_LORA.search(json.dumps(n.get("inputs", {}))):
                drop.add(nid)
    for nid in drop:
        node = wf.get(nid)
        if not node:
            continue
        if isinstance(node["inputs"].get("model"), list):
            _rewire(wf, [nid, 0], node["inputs"]["model"], skip=(nid,))
        if isinstance(node["inputs"].get("clip"), list):
            _rewire(wf, [nid, 1], node["inputs"]["clip"], skip=(nid,))

    for k in [k for k in ref if k.startswith(("ref_images.", "ref_videos.", "ref_video_audios.", "ref_audios."))]:
        del ref[k]
    for i, name in enumerate(ref_images):
        nid = _free_id(wf, 9001 + i)
        wf[nid] = {"class_type": "LoadImage", "inputs": {"image": name}, "_meta": {"title": f"Reference {i + 1}"}}
        ref[f"ref_images.ref_image_{i}"] = [nid, 0]

    ref["prompt"] = prompt
    ref["length"] = frame_count(seconds)
    if width:
        ref["width"] = int(width)
    if height:
        ref["height"] = int(height)

    # remove guides saved inside the workflow: the app decides what gets pinned
    for gid in find_nodes(wf, GUIDE_NODE):
        _rewire(wf, [gid, 0], wf[gid]["inputs"]["positive"], skip=(gid,))
        del wf[gid]

    if first_frame:
        load_id = _free_id(wf, 9101)
        wf[load_id] = {"class_type": "LoadImage", "inputs": {"image": first_frame},
                       "_meta": {"title": "Last frame of previous clip"}}
        guide_id = _free_id(wf, 9201)
        _rewire(wf, [ref_id, 0], [guide_id, 0])
        wf[guide_id] = {"class_type": GUIDE_NODE,
                        "inputs": {"positive": [ref_id, 0], "latent": [ref_id, 1], "vae": list(ref["vae"]),
                                   "image": [load_id, 0], "frame_idx": 0},
                        "_meta": {"title": "Pin first frame"}}

    seed = random.randint(0, 2 ** 53) if seed is None else seed
    for n in wf.values():
        inp = n.get("inputs", {})
        for k in ("seed", "noise_seed"):
            if isinstance(inp.get(k), (int, float)) and not isinstance(inp.get(k), bool):
                inp[k] = seed
        if prefix and n.get("class_type") in ("SaveVideo", "VHS_VideoCombine"):
            inp["filename_prefix"] = prefix
    graph = _prune(wf)
    if any(nid in graph and "lora" in graph[nid]["class_type"].lower() for nid in drop) or (
            child_scene and any("lora" in n["class_type"].lower() for n in graph.values())):
        raise RuntimeError("A LoRA in this workflow can't be switched off automatically. Remove it in ComfyUI, "
                           "export the workflow again and upload it.")
    return graph


# --------------------------------------------------------------------------- ffmpeg
def ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        import shutil
        exe = shutil.which("ffmpeg")
        if exe:
            return exe
    raise RuntimeError("ffmpeg is missing. Close the app and run start.bat again to install it.")


def _run(args):
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-y", *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + r.stderr.strip()[-600:])
    return r


def last_frame(video, out_png):
    """Save the very last frame of a clip as a PNG."""
    out_png = Path(out_png)
    out_png.unlink(missing_ok=True)
    for seek in (["-sseof", "-2"], []):  # the fallback decodes the whole (short) clip
        try:
            _run([*seek, "-i", str(video), "-map", "0:v:0", "-update", "1", str(out_png)])
        except RuntimeError:
            if not seek:
                raise
        if out_png.exists() and out_png.stat().st_size:
            return out_png
    raise RuntimeError(f"Could not read the last frame of {Path(video).name}.")


def probe(video):
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(video)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    size = re.search(r"Video:.*?[ ,](\d{2,5})x(\d{2,5})", r.stderr)
    dur = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    if not size or not dur:
        raise RuntimeError(f"Can't read video file {Path(video).name}.")
    h, m, s = dur.groups()
    return {"width": int(size.group(1)), "height": int(size.group(2)),
            "seconds": int(h) * 3600 + int(m) * 60 + float(s), "audio": "Audio:" in r.stderr}


def join(clips, out):
    """clips: list of (path, drop_first_frame). Re-encodes into one MP4 with audio."""
    infos = [probe(p) for p, _ in clips]
    W, H = infos[0]["width"] // 2 * 2, infos[0]["height"] // 2 * 2
    args, graph, labels = [], [], ""
    for i, ((path, drop), info) in enumerate(zip(clips, infos)):
        args += ["-i", str(path)]
        skip = 1 / FPS if drop else 0
        dur = max(0.1, info["seconds"] - skip)
        graph.append(f"[{i}:v:0]fps={FPS},trim=start_frame={1 if drop else 0},setpts=PTS-STARTPTS,"
                     f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,"
                     f"setsar=1,format=yuv420p[v{i}]")
        if info["audio"]:
            graph.append(f"[{i}:a:0]aresample=48000,aformat=channel_layouts=stereo,atrim=start={skip:.6f},"
                         f"asetpts=PTS-STARTPTS,apad,atrim=duration={dur:.6f}[a{i}]")
        else:
            graph.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={dur:.6f}[a{i}]")
        labels += f"[v{i}][a{i}]"
    graph.append(f"{labels}concat=n={len(clips)}:v=1:a=1[v][a]")
    _run([*args, "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]", "-c:v", "libx264",
          "-crf", "16", "-preset", "medium", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)])
    return out
