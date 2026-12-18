"""Story writer: talks to Gemini / Ollama / OpenAI-compatible servers and builds the storyboard."""
import json
import os
import re
import time

import requests

import ideogram
import staging

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
# scenes per writing call: bigger saves free-tier requests, smaller is safer for local models
BATCH = {"gemini": 5, "openai": 3, "ollama": 2}

DEFAULT_LLM = {
    "writer": "gemini",  # "gemini" | "ollama" | "openai"
    "gemini": {"model": "gemini-4-hydrogen", "api_key": "", "thinking": "low", "base": GEMINI_BASE},
    "ollama": {"url": "http://127.0.0.1:11434", "model": "director", "temperature": 0.7, "num_ctx": 16384},
    "openai": {"url": "https://integrate.api.nvidia.com/v1", "model": "nvidia/nemotron-3-ultra-550b-a55b",
               "api_key": "", "temperature": 0.7},
    "review": False,
}


DEBUG_FILE = None  # app.py points this at data/last_reply.txt


def strip_think(t):
    t = re.sub(r"<think>.*?</think>", "", t or "", flags=re.S | re.I)
    t = re.sub(r"^.*?</think>", "", t, flags=re.S | re.I) if "</think>" in t else t
    return t.strip()


def parse_json(text):
    """Read the JSON object in a model reply, repairing small syntax slips (commas, quotes)."""
    text = re.sub(r"```(?:json)?", "", strip_think(text))
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object found")
    try:
        obj, _ = json.JSONDecoder(strict=False).raw_decode(text[start:])
    except ValueError:
        try:
            from json_repair import repair_json
        except ImportError:
            raise
        obj = repair_json(text[start:], return_objects=True)
    if not isinstance(obj, dict):
        raise ValueError("reply is not a JSON object")
    return obj


class Truncated(RuntimeError):
    pass


def gemini_key(llm):
    return (llm["gemini"].get("api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()


def writer_label(llm):
    w = llm["writer"]
    return f"{w}: {llm[w].get('model', '')}"


def _error_text(r):
    try:
        j = r.json()
        e = j.get("error", j)
        return (e.get("message") if isinstance(e, dict) else str(e))[:300]
    except Exception:
        return r.text[:300]


def _stream(url, body, headers, name, read_line, idle, notify=None, cancelled=None):
    """Stream a reply so long generations never hit a fixed timeout, with live progress.

    read_line(dict) -> (new_text, new_thinking, finish_reason)
    """
    waits = [15, 40]
    for attempt in range(len(waits) + 1):
        try:
            r = requests.post(url, json=body, headers=headers, timeout=(20, idle), stream=True)
        except requests.ConnectionError:
            raise RuntimeError(f"Can't reach {name}. Check the internet connection / that the server is running.")
        except requests.Timeout:
            raise RuntimeError(f"{name} sent nothing for {idle // 60} minutes. Try again or switch the Writer.")
        if r.status_code in (429, 500, 502, 503, 504) and attempt < len(waits):
            if notify:
                notify(f"{name} is busy or rate limited ({r.status_code}). Retrying in {waits[attempt]}s...")
            r.close()
            for _ in range(waits[attempt]):
                if cancelled and cancelled():
                    raise RuntimeError("Cancelled")
                time.sleep(1)
            continue
        break
    if r.status_code != 200:
        hint = " The free limit may be used up - wait, or switch the Writer." if r.status_code == 429 else ""
        raise HttpError(r.status_code, f"{name} error {r.status_code}: {_error_text(r)}{hint}")
    text, thought, finish = [], 0, None
    started = shown = time.time()
    try:
        for raw in r.iter_lines(chunk_size=None):
            if cancelled and cancelled():
                raise RuntimeError("Cancelled")
            if time.time() - started > 3600:
                raise RuntimeError(f"{name} ran for 60 minutes without finishing. Try a faster model.")
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line.startswith("{"):
                continue
            j = json.loads(line)
            if j.get("error"):
                e = j["error"]
                raise RuntimeError(f"{name}: {e.get('message') if isinstance(e, dict) else e}")
            piece, thinking, done = read_line(j)
            text.append(piece or "")
            thought += len(thinking or "")
            finish = done or finish
            if notify and time.time() - shown > 1:
                shown = time.time()
                n = sum(map(len, text))
                approx_tokens = (n + thought) // 4
                if n:
                    state = f"{n:,} chars written  (~{approx_tokens:,} tokens)"
                elif thought:
                    state = f"thinking… {thought:,} chars  (~{approx_tokens:,} tokens)"
                else:
                    state = "waiting"
                notify(f"{name}: {state}  ({int(shown - started)}s)")
    except requests.RequestException:
        raise RuntimeError(f"The connection to {name} stopped (no data for {idle // 60} minutes). Try again.")
    finally:
        r.close()
    return "".join(text), finish, thought


class HttpError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _finish(text, finish, thought, name):
    if str(finish).lower() in ("length", "max_tokens"):
        raise Truncated(f"{name} ran out of room before finishing"
                        + (" (it spent it on thinking)" if thought and len(text) < 500 else "") + ".")
    if text and not finish:
        raise RuntimeError(f"{name} stopped in the middle of its reply. Try again.")
    text = strip_think(text)
    if not text:
        raise RuntimeError(f"{name} returned no text ({finish or 'no reason given'})"
                           + (" - it only produced thinking." if thought else
                              ". If it refused the scene, soften it or switch the Writer."))
    return text


def _ollama_line(j):
    m = j.get("message") or {}
    return m.get("content"), m.get("thinking"), (j.get("done_reason") or "stop") if j.get("done") else None


def _openai_line(j):
    c = (j.get("choices") or [{}])[0]
    d = c.get("delta") or c.get("message") or {}
    return d.get("content"), d.get("reasoning_content") or d.get("reasoning"), c.get("finish_reason")


def _gemini_line(j):
    block = (j.get("promptFeedback") or {}).get("blockReason")
    c = (j.get("candidates") or [{}])[0]
    parts = (c.get("content") or {}).get("parts") or []
    return ("".join(p.get("text", "") for p in parts if not p.get("thought")),
            "".join(p.get("text", "") for p in parts if p.get("thought")),
            block or c.get("finishReason"))


def chat(llm, system, user, json_mode=True, notify=None, cancelled=None):
    w = llm["writer"]
    if w == "gemini":
        g = llm["gemini"]
        key = gemini_key(llm)
        if not key:
            raise RuntimeError("No Gemini API key. Open Setup -> Writer, paste your key and Save.")
        model = g["model"].strip().removeprefix("models/")
        gen = {"maxOutputTokens": 32768}
        if json_mode:
            gen["responseMimeType"] = "application/json"
        if g.get("thinking"):
            gen["thinkingConfig"] = {"thinkingLevel": g["thinking"]}
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": gen}
        base = (g.get("base") or GEMINI_BASE).rstrip("/")
        out = _stream(f"{base}/models/{model}:streamGenerateContent?alt=sse", body, {"x-goog-api-key": key},
                      "Gemini", _gemini_line, 240, notify, cancelled)
        return _finish(*out, "Gemini")
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    if w == "ollama":
        o = llm["ollama"]
        body = {"model": o["model"], "messages": msgs, "stream": True, "think": False, "keep_alive": "10m",
                "options": {"temperature": o["temperature"], "num_ctx": o["num_ctx"], "num_predict": max(12288, min(28672, int(o["num_ctx"]) - 4096)),
                            "repeat_penalty": 1.05}}
        if json_mode:
            body["format"] = "json"
        out = _stream(o["url"].rstrip("/") + "/api/chat", body, {}, "Ollama", _ollama_line, 600, notify, cancelled)
        return _finish(*out, "Ollama")
    o = llm["openai"]
    url = o["url"].rstrip("/")
    if not url.endswith("/v1"):
        url += "/v1"
    body = {"model": o["model"], "messages": msgs, "temperature": o["temperature"], "max_tokens": 131072,
            "stream": True}
    name = "NVIDIA" if "nvidia" in url else "the writer API"
    if "nemotron" in o["model"].lower():
        body["reasoning_effort"] = "none"  # long reasoning is slow and breaks JSON
    headers = {"Authorization": "Bearer " + (o.get("api_key") or "none")}
    try:
        out = _stream(url + "/chat/completions", body, headers, name, _openai_line, 300, notify, cancelled)
    except HttpError as e:
        if e.status not in (400, 422) or "reasoning_effort" not in body:
            raise
        del body["reasoning_effort"]
        out = _stream(url + "/chat/completions", body, headers, name, _openai_line, 300, notify, cancelled)
    return _finish(*out, name)


def chat_json(llm, system, user, need, notify=None, cancelled=None, tries=3):
    """Ask until we get valid JSON containing a list under `need`."""
    last = None
    for i in range(tries):
        suffix = "" if i == 0 else "\n\nIMPORTANT: reply with ONE complete, valid JSON object only."
        try:
            text = chat(llm, system, user + suffix, notify=notify, cancelled=cancelled)
        except Truncated:
            raise  # the caller retries with fewer scenes
        if DEBUG_FILE:
            try:
                DEBUG_FILE.write_text(text, "utf-8")
            except OSError:
                pass
        try:
            d = parse_json(text)
            if not isinstance(d.get(need), (list, dict)) or not d[need]:
                raise ValueError(f"'{need}' missing")
            return d
        except Exception as e:  # noqa
            last = e
    raise RuntimeError(f"The writer did not return usable JSON after {tries} tries ({last}).")


def unload_ollama(llm):
    """Free the GPU before ComfyUI renders. Harmless if Ollama isn't running."""
    o = llm["ollama"]
    url = o["url"].rstrip("/")
    try:
        running = requests.get(url + "/api/ps", timeout=3).json().get("models", [])
        for m in running:
            requests.post(url + "/api/generate", json={"model": m["name"], "keep_alive": 0}, timeout=30)
    except Exception:
        pass


# --------------------------------------------------------------------------- prompts
def fill(tpl, **kw):
    for k, v in kw.items():
        tpl = tpl.replace("@" + k + "@", str(v))
    return tpl


SYSTEM = ("You are a film director and a Hindi-cinema screenwriter preparing a short film for an AI video model. "
          "You follow the writer's story faithfully: keep their events, order, characters, ending and any dialogue "
          "they wrote. Do not invent new plot turns. Reply with ONE valid JSON object and nothing else.")


TIMER_RUNTIME = ("RUNTIME: about @MIN@ minutes. Each beat becomes ONE video clip of @CLIP@ seconds. "
                 "Plan about @N@ beats (between @LO@ and @HI@).")
TIMER_FIT = "Each beat is one moment that really fits in @CLIP@ seconds. Cover the whole story from start to ending."
NARRATIVE_RUNTIME = ("NARRATIVE MODE: Analyze the provided script and extract the natural narrative beats. Do not force a "
                     "specific number of scenes. Only create a new beat when there is a significant shift in emotion, a "
                     "change in power, or a plot revelation. Focus on quality and subtext over quantity. Never pad the "
                     "story with filler or repeated beats, and never cut real story to be short.")
NARRATIVE_FIT = "Cover the whole story from start to ending, with exactly as many beats as it truly needs."
SPEECH_CAP = 10  # seconds of speech that one video clip can carry
BEATRULES = """BEAT RULES (always):
1. Do NOT map beats one to one onto the "Scene X" headings of the script. Decide the number of beats from:
   narrative shift + dialogue duration -> final beat count. One script scene may become several beats, and a very small
   scene may share a beat with its neighbour.
2. Dialogue duration audit: a video clip can carry only about 8 to 10 seconds of speech (about 20 words of Hindi, 2 to 3
   short sentences). Check the spoken pacing of EVERY beat and put your estimate in "speech_seconds". If the lines of a
   beat would take more than 8 to 10 seconds to say naturally, split it into several beats.
3. When you split long dialogue, change the picture instead of making a plain text cut:
   - Beat N: character A speaks (close-up or medium shot of A).
   - Beat N+1: character B reacts or answers (reverse shot).
   - Beat N+2 (when it helps): a cutaway or B-roll, a detail of an object or a reaction, to break up the flow.
   Say in each "summary" exactly which lines are spoken in that beat.
4. Before you finalize the JSON, check that no single beat holds more than 2 to 3 short sentences of dialogue, so that it
   fits the 10-second video window."""

OUTLINE = """THE STORY (follow it faithfully):
@STORY@

EXTRA NOTES: @NOTES@
VISUAL STYLE FROM THE WRITER OF THE STORY: @STYLE@
CAST PHOTOS (use these exact names; one line per photo, a person may have several ages):
@CAST@
@COSTUMES@
@RUNTIME@
@PART@

@BEATRULES@

STYLE RULES: choose the look that best suits THIS story (palette, light, lens feel, era, mood) and write it in "style_bible".
If the writer of the story gave a visual style, keep their choices and only expand them. Keep it consistent with calm,
mostly static camera work: people and setting in focus at natural size; no extreme close-ups, heavy bokeh or exaggerated
skin texture unless a scene truly needs one. Never put camera moves or "cinematic / epic / stunning" words in the style.
@FIT@

Ages: the story may show a person at different ages (childhood, youth, later). For every beat give "ages" for each
visible lead, using exactly one of: child, teen, young adult, adult, older. A change of age is always a "new_shot".
Any beat with a child or teen must be strictly age-appropriate: no romantic, sexual or body-focused content.

"link" rules:
- "continue": same place and moment, the camera carries straight on from the last frame of the previous beat.
- "new_shot": a new location, a time jump, or a deliberate cut to a different angle.
- Beat 1 is always "new_shot". Use "new_shot" at least every 3-4 beats so picture quality does not drift.

Return JSON:
{
 "title": "...",
 "logline": "one sentence",
 "style_bible": "one English paragraph: lens, colour, light, era, mood",
 "done": true,
 "beats": [{
   "title": "...",
   "summary": "2-3 sentences: what happens, and which spoken lines belong to this beat",
   "speech_seconds": "your estimate of how many seconds the spoken lines in this beat take, as a number (0 if silent)",
   "link": "new_shot or continue",
   "characters": ["cast names visible in this beat"],
   "ages": {"cast name": "child | teen | young adult | adult | older"},
   "location": "short location name with time of day",
   "outfits": {"cast name": "outfit letter from the COSTUME LIST, for every visible character (empty object when there is no list)"},
   "wardrobe": "English: what each visible character wears. With a COSTUME LIST leave this empty; otherwise keep it identical across beats until the story changes it",
   "scene_card": {
     "positions": "who is where, facing which way",
     "just_happened": "what happened immediately before",
     "emotion": "the feeling underneath that nobody says",
     "key_object": "one everyday object or small action that carries the feeling, or empty"
   }
 }]
}"""

WRITE = """FILM: @TITLE@ - @LOGLINE@
STYLE: @STYLE@
THE ORIGINAL STORY:
@STORY@

LEAD CAST (use these exact names):
@CAST@

WHOLE OUTLINE:
@OUTLINE@

DIALOGUE ALREADY WRITTEN JUST BEFORE THIS PART:
@PREV@

Write the scripts for beats @FIRST@ to @LAST@ only. Their details and scene cards:
@BEATS@

DIALOGUE RULES (language: @LANG@):
- Natural spoken @LANG@, as people really talk. Hindi must be in Devanagari. Correct gender and number agreement.
- At most 2-3 short sentences and at most @WORDS@ words in total per beat: it must be spoken in under 10 seconds. Silence is allowed (empty list).
- If the story has more speech than that for this beat, write only the part that belongs to this beat (see its summary); the other lines belong to the neighbouring beats.
- Do not state the emotion; show it through the key object, a pause or a small action.
- Every reply must respond to the line before it. Keep "tum / aap / tu" consistent between two people.

DESCRIPTION RULES (English):
- "action": 60-120 words, present tense, only what can be seen in @CLIP@ seconds, consistent with the scene card
  positions. Refer to leads by their exact names. Do not put dialogue here.
- Each person is the age given in the beat's "ages"; looks, behaviour and speech must match that age. A beat with a
  child or teen stays strictly age-appropriate: no romantic, sexual or body-focused content.
- For a "continue" beat, start from exactly where the previous beat ends: same positions, clothes and light.
- When a beat has "staging", the action and the image prompt must keep every person on the side of the frame it states, facing
  the way it states, in the stated shot size, and must not move the furniture of the set layout.
@IMGRULES@

Return JSON:
{"beats": [{
  "n": 1,
  "shot": "shot size and angle",
  "action": "...",
  "camera": "one camera movement with its speed, or a still camera",
  "dialogue": [{"speaker": "exact name", "delivery": "short English acting note", "line": "..."}],
  "sound": "ambience and physical sounds only, one or two sentences",
  "image_prompt": "@IMGSPEC@"
}]}"""

REVIEW = """You are the script supervisor. Check these beats of the film "@TITLE@" and fix ONLY real problems:
1. Positions: nobody is somewhere that contradicts the scene card (for example, a person on the platform looking out of the train).
2. Each spoken line answers the one before and fits what just happened.
3. @LANG@ grammar, gender and number agreement, consistent form of "you", natural spoken wording.
4. At most 2-3 short sentences and @WORDS@ words per beat (under 10 seconds of speech).
5. "continue" beats start where the previous beat ended.

STORY:
@STORY@

CAST:
@CAST@

BEATS:
@BEATS@

Return every beat in the same JSON shape, corrected where needed, plus "note": a short English note on what you changed ("" if nothing):
{"beats": [{"n": 1, "shot": "", "action": "", "camera": "", "dialogue": [{"speaker": "", "delivery": "", "line": ""}], "sound": "", "image_prompt": "", "note": ""}]}"""


IMAGE_MODEL = "qwen"  # "qwen", "ph3", "ideogram" or "krea"; app.py sets this before each job
IDEOGRAM_BOXES = False  # True: the writer also gives a bbox for each element (Setup tick box)
ORIENT = "widescreen 16:9 landscape"
HYPE_NOTE = ("Do not use these words anywhere: stunning, epic, cinematic, vibrant, hyper-detailed, 8k, masterpiece, "
             "breathtaking. Plain, concrete photographic language works best.")
BOXES_ON = ("Give every \"obj\" element a \"bbox\": [y_min, x_min, y_max, x_max], four whole numbers from 0 to 1000, Y first, "
            "[0, 0] is the top-left corner (for example a person standing in the left third: [150, 60, 950, 380]). "
            "People must not overlap by more than a little.")
BOXES_OFF = ("Do not use \"bbox\". Say in each \"desc\" where the element is in the frame (left, centre, right; "
             "foreground, background).")


def img_rules():
    """The image-prompt rules of the chosen image model, with the film's orientation filled in."""
    return (IMGRULES.get(IMAGE_MODEL, "").replace("@HYPE@", HYPE_NOTE).replace("@ORIENT@", ORIENT)
            .replace("@BOXES@", BOXES_ON if IDEOGRAM_BOXES else BOXES_OFF))


def img_text(v):
    """What the writer returned for an image prompt, as the text stored in the scene."""
    if IMAGE_MODEL == "ideogram":
        return ideogram.coerce(v, "", IDEOGRAM_BOXES)
    return str(v or "").strip()


IMGSPEC = {
    "qwen": "70-100 word English description of the opening still, with full appearance of everyone visible",
    "ph3": "90-130 word English description of the opening still as one paragraph, following the IMAGE PROMPT RULES",
    "ideogram": "a JSON OBJECT (not text) with high_level_description, style_description and compositional_deconstruction, exactly as the IMAGE PROMPT RULES show",
    "krea": "70-120 word English paragraph describing the opening still, with full appearance of everyone visible from cast Look notes",
}
IMGRULES = {
    "qwen": """IMAGE PROMPT RULES: for every visible person write their clothes exactly as given in the beat's "wardrobe" (same
garments, same colours), never different ones.""",
    "ph3": """IMAGE PROMPT RULES (the "image_prompt" goes to the P-H3 image model, composed for @ORIENT@):
- Open with ONE sentence naming what the picture is, for example "A candid 35mm photograph of ..." with the shot size
  and viewpoint. Then ONE scene: the people caught in a single moment, a few concrete objects, and the light with its
  source and direction (for example "low golden sunlight from the left").
- Describe the final picture as it looks, never as an editing command. Stop once the picture is fully described.
- Use each person's exact cast name. The app links each name to their reference photo, so do NOT describe faces or
  features that the photo already shows. Do describe hair only if the story changes it, clothes (from the beat's
  wardrobe), pose, gesture, facing direction, expression and where the eyes look.
- Describe the place with specific details. Show emotion only through posture, expression and distance.
- @HYPE@
- No text, logos or watermark in the picture unless the story needs it; then give the exact short words in quotes
  and where they sit.
- Keep it under 130 words: very long prompts make the picture worse.""",
    "ideogram": """IMAGE PROMPT RULES (the "image_prompt" goes to the Ideogram image model, composed for @ORIENT@).
Write it as a JSON OBJECT, not as text, in exactly this shape:
{
  "high_level_description": "one or two sentences: who is where, doing what, and the camera view",
  "style_description": {"aesthetics": "the look in a few words", "lighting": "source, direction and quality of the light",
                        "photo": "camera and lens, for example 35mm lens, shallow depth of field",
                        "medium": "photograph", "color_palette": ["#RRGGBB", "up to 6 colours"]},
  "compositional_deconstruction": {
    "background": "the place around and behind the people: walls, furniture, windows, time of day",
    "elements": [
      {"type": "obj", "desc": "one person or one important object"},
      {"type": "text", "text": "exact words that must be readable", "desc": "where the lettering is and how it looks"}
    ]
  }
}
- This model has no reference photos and does not know names. NEVER write a character's name inside the JSON.
  Give each visible person their own "obj" element and describe them fully: age and gender, build, face shape, skin
  tone, hair, facial hair, clothes (from the beat's wardrobe), pose, hands, facing direction, expression and where the
  eyes look. Copy the cast "look" notes word for word every time that person appears, so they look the same in every scene.
- 3 to 7 elements, the most important first: the people, then the objects that matter. Keep each "desc" under 45 words.
- The model sees no previous image, so every prompt stands alone: describe the place in full every time with the same details.
- "style_description" follows the STYLE OF THE FILM and stays the same in every scene (same lens, same palette).
  Use "photo" for a live-action look; for an illustration use "art_style" instead of "photo", never both.
- Add a "text" element ONLY when words must be readable in the picture (a sign, a screen); otherwise leave text out.
- @BOXES@
- @HYPE@""",
    "krea": """IMAGE PROMPT RULES (the "image_prompt" goes to the Krea 2 Turbo text-to-image model, composed for @ORIENT@).
Write ONE natural English paragraph (not JSON, not bullet points) that describes the final photograph as it looks.
- Open with the shot size and viewpoint, then the people in one moment, a few concrete objects, and the light with its
  source and direction.
- This model has no reference photos and does not know cast names. NEVER write a character's name in the prompt.
  Describe each visible person fully: age and gender, build, face shape, skin tone, hair, facial hair, clothes (from
  the beat's wardrobe, same garments and colours), pose, hands, facing direction, expression and where the eyes look.
  Copy the cast "look" notes word for word every time that person appears, so they look the same in every scene.
- The model sees no previous still, so every prompt stands alone: describe the place in full each time with the same
  recurring details. Match the STYLE OF THE FILM (same lens feel and palette across scenes).
- Show emotion only through posture, expression and distance. No editing commands.
- No text, logos or watermark in the picture unless the story needs it; then give the exact short words in quotes
  and where they sit.
- @HYPE@
- Keep it under 120 words.""",
}



def cast_text(proj):
    people, places = [], []
    for r in proj.get("refs", []):
        if r.get("kind") == "group":
            continue  # a group photo only helps the picture models, the writer knows each person already
        if r.get("kind") == "place":
            places.append(r["name"])
        else:
            outs = sorted({str(b.get("outfit") or "any") for b in r.get("bodies") or []})
            people.append(f"- {r['name']} ({r.get('who') or 'character'}), photo as {r.get('age') or 'adult'}"
                          + (f": {r['look']}" if r.get("look") else "")
                          + (f". Has full-length photos for outfit {', '.join(outs)}: the picture models copy the clothes "
                             f"from them, so never invent different clothes or leave out a garment" if outs else ""))
    out = "\n".join(people) or "(no photos given - take the names from the story)"
    if places:
        out += "\nPLACES with a reference photo (use these exact names as the location when it fits): " + ", ".join(places)
    return out


def dialogue_to_text(items):
    out = []
    for d in items or []:
        if not isinstance(d, dict) or not str(d.get("line", "")).strip():
            continue
        delivery = re.sub(r"[()]", "", str(d.get("delivery", ""))).strip()
        speaker = re.sub(r"[():]", "", str(d.get("speaker", ""))).strip() or "Voice"
        line = " ".join(str(d["line"]).split())
        out.append(f"{speaker} ({delivery}): {line}" if delivery else f"{speaker}: {line}")
    return "\n".join(out)


CHUNK = {"gemini": 20, "openai": 14, "ollama": 12}


COSTUME = """You are the costume designer of the film "@TITLE@". Decide what each lead wears, ONCE, for the whole film.

THE STORY:
@STORY@

EXTRA NOTES: @NOTES@
VISUAL STYLE: @STYLE@

LEADS (use exactly these names):
@PEOPLE@

For each lead give 1 to 3 outfits, lettered A, B, C. Outfit A is what they wear from the start. Add a second outfit ONLY when the
story gives a reason: a time jump, a different day, a ceremony, work versus home, being out in the rain, a change the story names.
People wear the same clothes for the whole of one day. Write each outfit as plain English a picture model can draw: garment,
colour, fabric, one or two details, and the hair if it is styled. Fit the era, place and the person's age and means.
Return JSON: {"costumes": {"Name": {"A": "outfit", "B": "outfit"}}, "note": "one short sentence"}"""

ASSIGN = """Film "@TITLE@". Below are the beats in order and the COSTUME LIST. For every beat say which outfit each visible character wears.

COSTUME LIST:
@COSTUMES@

RULES: people keep the same outfit from beat to beat. Change a person's outfit only where the story gives a reason (a time jump,
a new day, a named change of clothes, an event). When unsure, keep the previous outfit. Use only the letters in the list.

BEATS:
@BEATS@

Return JSON: {"beats": [{"n": 1, "outfits": {"Name": "A"}}]}"""


def people_names(proj):
    """The leads that have a photo in the cast, once each."""
    out, seen = [], set()
    for r in proj.get("refs", []):
        if r.get("kind") in ("place", "group"):
            continue
        key = re.sub(r"\(.*?\)", "", r["name"]).strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(re.sub(r"\(.*?\)", "", r["name"]).strip())
    return out


def base_name(name):
    return re.sub(r"\(.*?\)", "", str(name)).strip().lower()


def costumes_to_text(costumes):
    lines = []
    for who, outs in (costumes or {}).items():
        lines.append(who)
        lines += [f"{k}: {v}" for k, v in outs.items()]
        lines.append("")
    return "\n".join(lines).strip()


def parse_costumes(text):
    """'Maya' header lines followed by 'A: outfit' lines -> {"Maya": {"A": "outfit"}}."""
    out, who = {}, None
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([A-Za-z0-9]{1,3})\s*[:.)\-]\s*(.+)$", line)
        if m and who:
            out[who][m.group(1).upper()] = " ".join(m.group(2).split())
        elif not m:
            who = line.rstrip(":").strip()
            out.setdefault(who, {})
    return {k: v for k, v in out.items() if v}


def costume_block(proj):
    c = proj.get("costumes") or {}
    if not c and not proj.get("use_costumes", True):
        return ("\nCLOTHES COME FROM THE PHOTOS: the cast's reference photos show what each person wears. Do NOT invent or "
                "describe clothes anywhere: leave every beat's \"wardrobe\" and \"outfits\" empty and write no garments in "
                "the action or the image prompt.\n")
    if not c:
        return ""
    return ("\nCOSTUME LIST (decided for the whole film; each beat names the outfit letter every visible person wears, "
            "and the clothes themselves are then taken from this list word for word):\n" + costumes_to_text(c) + "\n")


def compose_wardrobe(costumes, outfits):
    """'Maya: orange kurta; Raj: grey t-shirt' from {"Maya": "A", "Raj": "A"}, in the list's own words."""
    parts = []
    index = {base_name(k): v for k, v in (costumes or {}).items()}
    for who, letter in (outfits or {}).items():
        outs = index.get(base_name(who))
        txt = outs.get(str(letter).strip().upper()) if outs else None
        if txt:
            parts.append(f"{re.sub(r'[(].*?[)]', '', str(who)).strip()}: {txt.rstrip('. ')}")
    return "; ".join(parts)


def clean_outfits(costumes, outfits):
    """Keep only outfits that exist in the list, keyed by the list's own spelling of the name."""
    index = {base_name(k): (k, v) for k, v in (costumes or {}).items()}
    out = {}
    for who, letter in (outfits or {}).items() if isinstance(outfits, dict) else []:
        hit = index.get(base_name(who))
        L = str(letter).strip().upper()
        if hit and L in hit[1]:
            out[hit[0]] = L
    return out


def costume_plan(llm, proj, notify=None, cancelled=None):
    """The writer decides each lead's outfits once. Returns {"Name": {"A": "..."}} (empty if it cannot)."""
    people = people_names(proj)
    if not people:
        return {}
    ppl = "\n".join(f"- {r['name']} ({r.get('who') or 'character'}), age in photo: {r.get('age') or 'adult'}"
                    + (f"; look: {r['look']}" if r.get("look") else "")
                    for r in proj["refs"] if r.get("kind") not in ("place", "group"))
    user = fill(COSTUME, TITLE=proj.get("title") or proj.get("name", ""), STORY=proj["theme"], NOTES=proj.get("notes") or "none",
                STYLE=(proj.get("style_pref") or proj.get("style_bible") or "").strip() or "you choose what suits the story",
                PEOPLE=ppl)
    d = chat_json(llm, SYSTEM, user, "costumes", notify, cancelled)
    raw = d.get("costumes") if isinstance(d.get("costumes"), dict) else {}
    out = {}
    for name in people:
        hit = next((v for k, v in raw.items() if base_name(k) == base_name(name) and isinstance(v, dict)), None)
        if hit:
            cl = {str(a).strip().upper()[:3]: " ".join(str(b).split()) for a, b in hit.items() if str(b).strip()}
            if cl:
                out[name] = cl
    return out


def assign_outfits(llm, proj, indexes, notify=None, cancelled=None):
    """Which outfit each visible person wears in the given beats. Returns {index: {"Name": "A"}}."""
    beats = proj["beats"]
    text = "\n".join(f"{k + 1}. {beats[k]['title']}: {beats[k]['summary']} (people: "
                     f"{', '.join(map(str, beats[k].get('characters', [])))}; place: {beats[k].get('location', '')}; "
                     f"was wearing: {beats[k].get('wardrobe', '') or 'unknown'})" for k in indexes)
    user = fill(ASSIGN, TITLE=proj.get("title") or proj.get("name", ""), COSTUMES=costumes_to_text(proj.get("costumes")), BEATS=text)
    d = chat_json(llm, SYSTEM, user, "beats", notify, cancelled)
    out = {}
    for x in d.get("beats", []):
        try:
            k = int(x.get("n")) - 1
        except (TypeError, ValueError, AttributeError):
            continue
        if k in indexes:
            out[k] = clean_outfits(proj.get("costumes"), x.get("outfits"))
    return out


def _runtime(narrative, **kw):
    if narrative:
        return NARRATIVE_RUNTIME, NARRATIVE_FIT
    return fill(TIMER_RUNTIME, **kw), fill(TIMER_FIT, **kw)


def _beat_list(items):
    return [x for x in items if isinstance(x, dict)]


def outline(llm, proj, notify=None, cancelled=None):
    """Plan the beats.

    Narrative mode (proj["auto_length"]): the writer decides how many beats the story needs. Target minutes and seconds
    per clip are NOT part of the prompt. The plan is asked for in rounds until the writer says the story is done.
    Timer mode: the old quota, in chunks for long films (one huge reply gets cut off).
    """
    clip = max(3, int(proj["clip_seconds"]))
    narrative = bool(proj.get("auto_length"))
    size = CHUNK.get(llm.get("writer"), 12)
    base = dict(STORY=proj["theme"], NOTES=proj.get("notes") or "none",
                STYLE=(proj.get("style_pref") or "").strip() or "none given - you choose what suits this story",
                CAST=cast_text(proj), BEATRULES=BEATRULES, COSTUMES=costume_block(proj))
    if narrative:
        beats, head, rounds = [], {}, 0
        while rounds < 15:
            if cancelled and cancelled():
                break
            rounds += 1
            a = len(beats) + 1
            runtime, fit = _runtime(True)
            if a == 1:
                part = ("Write the beats of the whole story. If the story needs more than %d beats, write the first %d "
                        'and set "done": false; the next call will continue. Set "done": true only when the last beat '
                        "is the story's ending." % (size, size))
            else:
                done = "\n".join(f"{k + 1}. {x.get('title', '')}: {x.get('summary', '')}" + (f" [outfits {x['outfits']}]" if x.get("outfits") else "") for k, x in enumerate(beats))
                part = (f"The beats planned so far:\n{done}\n\nContinue straight after beat {a - 1}: write the next beats "
                        f"(up to {size}), numbered from {a}. Do not repeat anything. Set \"done\": true when your last beat "
                        'is the ending of the story, otherwise false. Return only {"done": ..., "beats": [...]}.')
            if notify:
                notify("Reading the story and finding its beats..." if a == 1 else f"Finding the next beats (after {a - 1})...")
            user = fill(OUTLINE, RUNTIME=runtime, FIT=fit, PART=part, **base)
            d = chat_json(llm, SYSTEM, user, "beats", notify, cancelled)
            got = _beat_list(d.get("beats", []))
            if a == 1:
                head = {k: d.get(k, "") for k in ("title", "logline", "style_bible")}
            if not got:
                break
            beats += got
            if d.get("done") in (True, "true", "True") or len(got) < size and d.get("done") is not False:
                break
        head["beats"] = beats
        return split_long_speech(llm, head, notify, cancelled)
    total = max(2, round(proj["duration_sec"] / clip))
    vals = dict(MIN=round(proj["duration_sec"] / 60, 1), CLIP=clip)
    if total <= size + 3:
        runtime, fit = _runtime(False, N=total, LO=max(2, round(total * 0.8)), HI=max(3, round(total * 1.2)), **vals)
        d = chat_json(llm, SYSTEM, fill(OUTLINE, RUNTIME=runtime, FIT=fit, PART="", **base), "beats", notify, cancelled)
        return split_long_speech(llm, d, notify, cancelled)
    head, beats, tries = {}, [], 0
    while len(beats) < total and tries < total:
        if cancelled and cancelled():
            break
        a = len(beats) + 1
        m = min(size, total - len(beats))
        if total - len(beats) - m < size // 3:  # do not leave a tiny last chunk
            m = total - len(beats)
        b = a + m - 1
        if notify:
            notify(f"Planning beats {a}-{b} of about {total}...")
        done = "\n".join(f"{k + 1}. {x.get('title', '')}: {x.get('summary', '')}" + (f" [outfits {x['outfits']}]" if x.get("outfits") else "") for k, x in enumerate(beats)) or "(none yet)"
        part = (f"THE FILM HAS {total} BEATS IN ALL. THIS CALL: write ONLY beats {a} to {b} ({m} beats), numbered in order.\n"
                f"The story runs from the start (0%) to its ending (100%). Beats {a}-{b} cover roughly "
                f"{round((a - 1) / total * 100)}% to {round(b / total * 100)}% of it, so pace the story to land there. "
                + ("Beat 1 is the opening. " if a == 1 else f"Continue straight after the beats already planned:\n{done}\n")
                + (f"Beat {total} must be the ending of the story. " if b >= total else
                   "Do not wrap the story up yet: it carries on after these beats. ")
                + ("" if a == 1 else 'Return only {"beats": [...]} with the same fields (no title / logline / style_bible).'))
        runtime, fit = _runtime(False, N=m, LO=m, HI=m, **vals)
        d = chat_json(llm, SYSTEM, fill(OUTLINE, RUNTIME=runtime, FIT=fit, PART=part, **base), "beats", notify, cancelled)
        got = _beat_list(d.get("beats", []))
        if a == 1:
            head = {k: d.get(k, "") for k in ("title", "logline", "style_bible")}
        if not got:
            tries += 1
            continue
        beats += got[:m]
    head["beats"] = beats
    return split_long_speech(llm, head, notify, cancelled)


SPLIT = """These beats of the film "@TITLE@" have too much speech for ONE video clip (a clip carries at most @CAP@ seconds of
speech: 2 to 3 short sentences, about 20 words).

For each beat below, replace it with 2 or 3 beats that together cover the same moment and the same lines, so that every new
beat holds no more than @CAP@ seconds of speech. Change the picture between them: Beat N: the speaker (close-up or
medium); Beat N+1: the other person reacts or answers (reverse shot); and, when it helps, a cutaway to a detail or a
reaction. In each "summary" say exactly which lines are spoken in that beat. Keep the same fields, place, wardrobe and
characters as the original beat.

THE BEATS TO REPLACE:
@BEATS@

Return JSON: {"replacements": [{"index": <the number of the original beat>, "beats": [ <beats with the same fields as the
original, plus "speech_seconds"> ]}]}"""


def _secs(b):
    try:
        return float(str(b.get("speech_seconds", 0)).split()[0].replace("s", "") or 0)
    except (ValueError, IndexError):
        return 0.0


def split_long_speech(llm, d, notify=None, cancelled=None):
    """Ask the writer to split beats whose speech is more than a clip can carry. Keeps the plan if that fails."""
    beats = _beat_list(d.get("beats", []))
    long_ = [k for k, b in enumerate(beats) if _secs(b) > SPEECH_CAP]
    if not long_:
        return d
    if notify:
        notify(f"Splitting {len(long_)} beat(s) with too much dialogue for one clip...")
    try:
        text = json.dumps([{"index": k + 1, **beats[k]} for k in long_], ensure_ascii=False, indent=1)
        r = chat_json(llm, SYSTEM, fill(SPLIT, TITLE=d.get("title", ""), CAP=SPEECH_CAP, BEATS=text),
                      "replacements", notify, cancelled)
        rep = {}
        for item in r["replacements"]:
            try:
                k = int(item.get("index")) - 1
            except (TypeError, ValueError, AttributeError):
                continue
            new = _beat_list(item.get("beats", []))
            if k in long_ and len(new) >= 2:
                for x in new:  # a split beat is a new angle on the same moment: it never "continues" a last frame
                    x.setdefault("link", "new_shot")
                rep[k] = new
        out = []
        for k, b in enumerate(beats):
            out += rep.get(k, [b])
        d = {**d, "beats": out}
    except Exception:  # noqa: keep the original plan if the split step fails
        if cancelled and cancelled():
            raise
    return d


STAGING = """You are the director and cinematographer of the film "@TITLE@". Plan the staging of the scenes below so that the shots cut
together: the room stays the same and people stay on the same side of the frame.

LOOK OF THE FILM: @STYLE@
LEADS: @PEOPLE@

For EACH scene give:
1. "set": the fixed layout of the place in one sentence, from the camera's main viewpoint: which wall has the door, the window,
   the main furniture, the big objects, and where they are (left, right, back, centre). Only things that never move. Skip this
   (write "") for a place whose SET IS ALREADY DECIDED below.
2. "blocking": where each person stands at the start of the scene: "side" (left | centre | right of the frame), "depth"
   (foreground | midground | background), "facing" (left | right | camera | away) and "pose" (a few words: sitting on the sofa).
3. For every beat: "shot_size", "angle", "move" (camera movement) and "shot_type", and "changes" ONLY when the story makes someone move (then give that person's new
   side, depth, facing and pose; it stays like that for the rest of the scene).

RULES (the 180-degree rule):
- Two people who talk face each other: one is on the left of the frame facing right, the other on the right facing left. They
  keep those sides in EVERY shot of the scene, also in singles and close-ups. A single of the person on the left shows them on
  the left of the frame looking right. Never flip them.
- People move only when the story says so (someone stands up, walks to the door). Then use "changes".
- Shot sizes (use exactly these words): establishing wide | wide | medium | medium close-up | close-up | over-the-shoulder | insert.
  The first beat of a scene is an establishing wide or wide. Never three beats in a row with the same size. In a conversation
  go wide or medium, then singles or over-the-shoulder for each speaker, and close-up on the emotional peak. Use an insert for
  the key object. Do not use close-ups everywhere.
- Angles: "eye level" unless a power shift or a feeling needs "low angle" or "high angle".
- Camera movement ("move", exactly one of: static | push in | pull out | pan left | pan right | tilt up | tilt down | tracking |
  handheld | crane up | orbit): "static" for most dialogue, a slow "push in" toward an emotional moment, "tracking" when a person
  walks, "handheld" for panic. Do not move the camera in every shot.
- Shot type ("shot_type", exactly one of: single | two-shot | group | over-the-shoulder | point of view | insert): how many
  people are in the frame and how it is framed.

SCENES (numbered; "beats" are the global beat numbers):
@SCENES@

Return JSON:
{"scenes": [{"scene": 1, "set": "...", "blocking": {"Name": {"side": "left", "depth": "midground", "facing": "right", "pose": "..."}},
  "beats": [{"n": 1, "shot_size": "wide", "angle": "eye level", "move": "static", "shot_type": "two-shot", "changes": {}}]}]}"""


def staging_plan(llm, proj, scene_numbers, notify=None, cancelled=None):
    """The writer plans sets, positions and shot sizes for the given scene numbers (1-based). Returns {scene_no: {...}}."""
    beats = proj["beats"]
    groups = staging.scenes(beats)
    sets = proj.get("sets") or {}
    blocks = []
    for sn in scene_numbers:
        g = groups[sn - 1]
        key = staging.loc_key(beats[g[0]].get("location"))
        lines = [f"Scene {sn}: {beats[g[0]].get('location', '')}; people: {', '.join(staging.people_of(beats, g)) or 'none'}"]
        if key in sets:
            lines.append(f"  SET IS ALREADY DECIDED: {sets[key]}")
        for i in g:
            lines.append(f"  beat {i + 1}: {beats[i].get('title', '')}: {beats[i].get('summary', '')[:220]}"
                         f" (visible: {', '.join(map(staging.shown, beats[i].get('characters', []))) or 'nobody'})")
        blocks.append("\n".join(lines))
    people = "; ".join(f"{r['name']}" + (f" ({r['look']})" if r.get("look") else "")
                       for r in proj["refs"] if r.get("kind") not in ("place", "group")) or "see the beats"
    user = fill(STAGING, TITLE=proj.get("title") or proj["name"], STYLE=proj.get("style_bible") or proj.get("style_pref") or "natural",
                PEOPLE=people, SCENES="\n\n".join(blocks))
    d = chat_json(llm, SYSTEM, user, "scenes", notify, cancelled)
    out = {}
    for x in d["scenes"]:
        try:
            out[int(x.get("scene"))] = x
        except (TypeError, ValueError, AttributeError):
            pass
    return {k: v for k, v in out.items() if k in scene_numbers}


def staging_all(llm, proj, notify=None, cancelled=None, per_call=5):
    """Plan every scene in chunks and return the combined plan. Sets decided in earlier chunks are reused in later ones."""
    groups = staging.scenes(proj["beats"])
    plan, nums = {}, list(range(1, len(groups) + 1))
    for k in range(0, len(nums), per_call):
        if cancelled and cancelled():
            raise RuntimeError("Cancelled")
        part = nums[k:k + per_call]
        if notify:
            notify(f"Planning positions and shots for scenes {part[0]}-{part[-1]} of {len(nums)}")
        got = staging_plan(llm, proj, part, notify, cancelled)
        plan.update(got)
        staging.apply_plan(proj, got)  # fills proj["sets"] so the next chunk sees them
    return plan


def beat_seconds(proj, b):
    """Length of this scene's clip: the scene's own setting, otherwise the film's default."""
    try:
        v = int(float(b.get("seconds")))
        if 2 <= v <= 30:
            return v
    except (TypeError, ValueError):
        pass
    return int(proj["clip_seconds"])


def _beat_brief(proj, i):
    b = proj["beats"][i]
    return {"n": i + 1, "title": b["title"], "summary": b["summary"], "link": b.get("link", "new_shot"),
            "characters": b.get("characters", []), "ages": b.get("ages", {}), "location": b.get("location", ""),
            "wardrobe": b.get("wardrobe", ""), "scene_card": b.get("scene_card", {}),
            **({"staging": staging.text(proj, b)} if b.get("blocking") or b.get("shot_size") else {})}


def write_batch(llm, proj, indexes, notify=None, cancelled=None):
    """Write (and review) the scripts for the given beat indexes. Returns {index: fields}."""
    beats = proj["beats"]
    clip = int(proj["clip_seconds"])
    words = max(6, round(min(clip, SPEECH_CAP) * 2))  # a clip carries at most 10 s of speech
    first = indexes[0]
    prev = "\n".join(f"Beat {k + 1}: {beats[k].get('dialogue') or '(silent)'}\n  ends: {beats[k].get('action', '')[-300:]}"
                     for k in range(max(0, first - 2), first)) or "(this is the opening)"
    common = dict(TITLE=proj["title"], LOGLINE=proj["logline"], STYLE=proj["style_bible"], STORY=proj["theme"],
                  CAST=cast_text(proj), LANG=proj["language"], WORDS=words, CLIP=clip,
                  IMGSPEC=IMGSPEC.get(IMAGE_MODEL, IMGSPEC["qwen"]),
                  IMGRULES=img_rules())
    user = fill(WRITE, OUTLINE="\n".join(f"{k + 1}. [{b.get('link')}] {b['title']}: {b['summary']}"
                                         for k, b in enumerate(beats)),
                PREV=prev, FIRST=first + 1, LAST=indexes[-1] + 1,
                BEATS=json.dumps([_beat_brief(proj, i) for i in indexes], ensure_ascii=False, indent=1), **common)

    def by_number(d):
        out = {}
        for pos, item in enumerate(x for x in d["beats"] if isinstance(x, dict)):
            try:
                n = int(item.get("n")) - 1
            except (TypeError, ValueError):
                n = indexes[pos] if pos < len(indexes) else -1
            if n in indexes:
                out[n] = item
        return out

    draft = by_number(chat_json(llm, SYSTEM, user, "beats", notify, cancelled))
    missing = [i + 1 for i in indexes if not str(draft.get(i, {}).get("action", "")).strip()]
    if missing:
        raise RuntimeError(f"The writer skipped scene(s) {missing}. Press 'Write missing scripts' to try again.")
    review_note = ""
    if llm.get("review", True):
        if notify:
            notify(f"Checking logic and {proj['language']} for scenes {first + 1}-{indexes[-1] + 1}...")
        packed = [{**_beat_brief(proj, i), **{k: v for k, v in draft[i].items() if k != "n"}} for i in indexes]
        try:
            checked = by_number(chat_json(llm, SYSTEM, fill(
                REVIEW, BEATS=json.dumps(packed, ensure_ascii=False, indent=1), **common),
                "beats", notify, cancelled))
            for i, item in checked.items():
                for k, v in item.items():
                    if k == "note" or (k == "dialogue" and isinstance(v, list)) or v:
                        draft[i][k] = v
        except Exception as e:  # keep the draft if only the check failed
            review_note = f"Automatic check did not run: {e}"
    result = {}
    for i in indexes:
        d = draft[i]
        text = dialogue_to_text(d.get("dialogue"))
        action = str(d.get("action", "")).strip()
        camera = str(d.get("camera", "")).strip()
        spoken = len(re.sub(r"(?m)^[^:\n]{1,40}:\s*", "", text).split())
        note = str(d.get("note", "") or review_note)
        if spoken > words * 1.4:
            note = (note + " " if note else "") + (
                f"Dialogue is about {round(spoken / 2)} s: too long for one clip. Split this scene in two.")
        result[i] = {
            "shot": str(d.get("shot", "")), "action": action, "camera": camera, "dialogue": text,
            "sound": str(d.get("sound", "")).strip(),
            "image_prompt": img_text(d.get("image_prompt", "")),
            "video_prompt": " ".join(x for x in (action, camera, text.replace("\n", " ")) if x),
            "review_note": note, "approved": False, "prompt_override": "",
        }
    return result


REIMG = """Rewrite ONLY the "image_prompt" of each beat of the film "@TITLE@". The rest of the beat stays as it is.

STYLE OF THE FILM: @STYLE@

CAST:
@CAST@

@IMGRULES@

BEATS:
@BEATS@

Return JSON: {"beats": [{"n": 1, "image_prompt": "@IMGSPEC@"}]}"""


def rewrite_images(llm, proj, indexes, notify=None, cancelled=None):
    """New image prompts, in the chosen image model's style, for existing scenes. Returns {index: prompt}."""
    beats = proj["beats"]
    text = []
    for k in indexes:
        b = beats[k]
        text.append(f"{k + 1}. [{b.get('link')}] shot: {b.get('shot', '')}; location: {b.get('location', '')}; "
                    f"people: {', '.join(map(str, b.get('characters', [])))}\n   scene: {b.get('action', '') or b.get('summary', '')}"
                    + (f"\n   current image prompt (keep its facts, change its style): {b['image_prompt']}" if b.get("image_prompt") else ""))
    user = fill(REIMG, TITLE=proj["title"], STYLE=proj["style_bible"], CAST=cast_text(proj), BEATS="\n".join(text),
                IMGSPEC=IMGSPEC.get(IMAGE_MODEL, IMGSPEC["qwen"]),
                IMGRULES=img_rules())
    d = chat_json(llm, SYSTEM, user, "beats", notify, cancelled)
    out = {}
    for x in d.get("beats", []):
        try:
            k = int(x.get("n")) - 1
        except (TypeError, ValueError):
            continue
        if k in indexes and img_text(x.get("image_prompt", "")):
            out[k] = img_text(x["image_prompt"])
    return out


LENGTH = """THE STORY:
@STORY@

EXTRA NOTES: @NOTES@

Decide how long this film should be so that it tells the story well without padding. Each scene is ONE video clip of
@CLIP@ seconds, and a scene is one continuous moment (one place, one action, a few lines of dialogue). Think about the
number of distinct moments, places and emotional turns in the story. Short, simple stories need 6 to 15 scenes; richer
ones 20 to 40; epics more. Return JSON: {"notes": ["one short sentence on why"], "scenes": <whole number>}"""


def suggest_length(llm, proj, notify=None, cancelled=None):
    """Let the writer pick the number of scenes. Returns an int."""
    clip = max(3, int(proj["clip_seconds"]))
    user = fill(LENGTH, STORY=proj["theme"], NOTES=proj.get("notes") or "none", CLIP=clip)
    d = chat_json(llm, SYSTEM, user, "notes", notify, cancelled)
    try:
        n = int(float(d.get("scenes")))
    except (TypeError, ValueError):
        n = 0
    return min(150, max(4, n)) if n else 0


SCORE = """You are the film composer's assistant. Plan the background score of the film "@TITLE@" and write ready-to-use
prompts for MiniMax Music for each cue.

STORY: @LOGLINE@
LOOK AND FEEL: @STYLE@
EXTRA NOTES: @NOTES@

THE SCENES IN ORDER (time is the start of the scene in the film; each scene is one clip of @CLIP@ seconds):
@SCENES@

HOW TO PLAN
- Group the scenes into CUES. A cue is a stretch of film with one mood, so a new cue starts at a change of place, time,
  emotion or tension. Aim for cues of about 20 to 60 seconds; a very short film may have 2 or 3, a long film many.
  Cues must cover scenes 1 to @LAST@ with no gaps and no overlaps, in order.
- One mood per cue. Never mix romantic, tense and joyful in one cue. Let the music support the feeling underneath the
  scene, not describe the action. Silence is allowed: a scene of quiet emotion may use "level": "none" or a single
  instrument. When people talk, the music stays soft and sparse so the voice can be heard.
- Give the film one musical identity: reuse a small set of instruments and one simple motif across cues, changing only
  the intensity, so that it sounds like one score. Choose instruments and style that suit this story, its place and its
  era (for an Indian story, bansuri, sitar, tabla, harmonium, tanpura or strings may suit; do not force them).
- No vocals, no lyrics, no hype words (epic, stunning, cinematic masterpiece).

FIELDS FOR EACH CUE
- "music_prompt": ONE line in English for the style box: genre, mood, tempo in BPM, the instruments, the scene or vibe,
  and end it with "no vocals". Specific words, no contradictions. For example: "Minimal cinematic underscore, solo felt
  piano and soft sustained strings, 60 BPM, restrained and tense, no vocals, no drums, lots of silence between notes".
- "lyrics": the structure box. NO words to sing: only tags from [Intro] [Build Up] [Inst] [Break] [Outro], each with a
  short instruction in brackets, for example "[Intro] (single piano notes, very quiet) [Inst] (strings enter slowly, low)
  [Outro] (fade to silence)". Make the length of the structure fit the cue's length.
- "level": one of "none", "very soft", "soft", "medium", "full".
- "fade_in" and "fade_out": short words such as "from silence", "2 s", "hard cut", "cross into next cue".
- "why": one short sentence on the emotion this cue serves.

Return JSON: {"cues": [{"from": 1, "to": 4, "title": "", "mood": "", "music_prompt": "", "lyrics": "", "level": "soft",
"fade_in": "", "fade_out": "", "why": ""}]}"""


def score_plan(llm, proj, notify=None, cancelled=None):
    """The music plan: a list of cues (scene ranges) with MiniMax Music prompts."""
    clip = max(3, int(proj["clip_seconds"]))
    beats = proj["beats"]
    lines, t = [], 0
    for i, b in enumerate(beats):
        card = b.get("scene_card") or {}
        talk = b.get("dialogue")
        talk = dialogue_to_text(talk) if isinstance(talk, list) else (talk or "")
        lines.append(f"{i + 1}. [{t // 60}:{t % 60:02d}] {b.get('title', '')} | place: {b.get('location', '')} | "
                     f"{b.get('summary') or (b.get('action') or '')[:200]}"
                     + (f" | emotion: {card.get('emotion')}" if card.get("emotion") else "")
                     + (f" | people speak: {talk[:140]}" if talk.strip() else " | no speech"))
        t += beat_seconds(proj, b)
    user = fill(SCORE, TITLE=proj.get("title") or proj["name"], LOGLINE=proj.get("logline") or proj["theme"][:600],
                STYLE=proj.get("style_bible") or "none", NOTES=proj.get("notes") or "none", CLIP=clip,
                SCENES="\n".join(lines), LAST=len(beats))
    d = chat_json(llm, SYSTEM, user, "cues", notify, cancelled)
    cues, nxt = [], 1
    for c in d["cues"]:
        if not isinstance(c, dict):
            continue
        try:
            a, z = int(c.get("from")), int(c.get("to"))
        except (TypeError, ValueError):
            continue
        a = max(a, nxt)  # no overlaps, no gaps
        if a > len(beats):
            break
        z = min(max(z, a), len(beats))
        cues.append({"from": a, "to": z, "title": str(c.get("title", "")), "mood": str(c.get("mood", "")),
                     "music_prompt": str(c.get("music_prompt", "")), "lyrics": str(c.get("lyrics", "")),
                     "level": str(c.get("level", "soft")), "fade_in": str(c.get("fade_in", "")),
                     "fade_out": str(c.get("fade_out", "")), "why": str(c.get("why", ""))})
        nxt = z + 1
    if cues and nxt <= len(beats):
        cues[-1]["to"] = len(beats)
    return cues


# ---- keeping speech inside one clip -------------------------------------------------------------
SPEECH_WORDS = 22   # about 8-10 seconds of natural speech
SPEECH_LINES = 3


def speech_limits(seconds):
    """(words, lines) that fit a clip of this many seconds. The default 10 s clip keeps the usual 22 words, 3 lines."""
    return max(8, round(2.2 * seconds)), max(2, round(seconds / 3.3))


def split_speech(text, cap=SPEECH_WORDS, max_lines=SPEECH_LINES):
    """Cut dialogue text ("Name (delivery): line" per row) into chunks of whole lines that each fit one clip."""
    rows = [r.strip() for r in (text or "").splitlines() if r.strip()]
    chunks, cur, n = [], [], 0
    for r in rows:
        body = r.split(":", 1)[1] if ":" in r[:90] else r
        k = len(body.split())
        if cur and (n + k > cap or len(cur) >= max_lines):
            chunks.append("\n".join(cur))
            cur, n = [], 0
        cur.append(r)
        n += k
    if cur:
        chunks.append("\n".join(cur))
    return chunks


RESPLIT = """In the film "@TITLE@" one beat has more dialogue than a single video clip can carry, so it is being split into
@K@ beats. The lines are already divided. Write the picture for each new beat.

ORIGINAL BEAT
place: @LOCATION@
people: @PEOPLE@
wardrobe: @WARDROBE@
what happens: @ACTION@
scene card: @CARD@
original shot: @SHOT@

THE NEW BEATS AND THEIR LINES (the speaker of the lines speaks them to the camera-side partner, lips moving):
@CHUNKS@

RULES
- Change the picture from one beat to the next: the speaker in close-up or medium shot, then the reverse shot of the person who
  listens or answers, and now and then a cutaway to a detail (an object, a hand, a glass, a reaction). Never repeat the same frame.
- The same place, time of day, light and clothes as the original in every beat. Nobody new appears.
- "action": 40-90 words, present tense, only what can be seen in about 8 seconds, ending on the moment of the last line. Do not
  write the dialogue in it. "camera": a calm, mostly static shot with a motivated slow move at most.
- "image_prompt": @IMGSPEC@
@IMGRULES@

Return JSON: {"beats": [{"n": 1, "shot": "", "action": "", "camera": "", "sound": "", "image_prompt": ""}]}"""


def resplit(llm, proj, beat, chunks, notify=None, cancelled=None):
    """Pictures for the beats a long-dialogue beat is split into. Returns a list of dicts, one per chunk."""
    card = beat.get("scene_card") or {}
    text = "\n".join(f"Beat {i + 1}:\n{c}" for i, c in enumerate(chunks))
    user = fill(RESPLIT, TITLE=proj.get("title") or proj["name"], K=len(chunks), LOCATION=beat.get("location", ""),
                PEOPLE=", ".join(map(str, beat.get("characters", []))), WARDROBE=beat.get("wardrobe", ""),
                ACTION=beat.get("action") or beat.get("summary", ""), CARD=json.dumps(card, ensure_ascii=False),
                SHOT=beat.get("shot", ""), CHUNKS=text, IMGSPEC=IMGSPEC.get(IMAGE_MODEL, IMGSPEC["qwen"]),
                IMGRULES=img_rules())
    try:
        d = chat_json(llm, SYSTEM, user, "beats", notify, cancelled)
        got = {}
        for x in d["beats"]:
            try:
                got[int(x.get("n"))] = x
            except (TypeError, ValueError, AttributeError):
                pass
        if len(got) >= len(chunks):
            res = [dict(got[i + 1]) for i in range(len(chunks))]
            for r in res:
                r["image_prompt"] = img_text(r.get("image_prompt", ""))
            return res
    except Exception:  # noqa: fall back to simple copies below
        if cancelled and cancelled():
            raise
    out = []
    for i, c in enumerate(chunks):
        speaker = c.split(":", 1)[0].split("(")[0].strip() or "the speaker"
        out.append({"shot": "close-up" if i % 2 == 0 else "reverse shot", "camera": beat.get("camera", ""),
                    "sound": beat.get("sound", ""), "image_prompt": beat.get("image_prompt", ""),
                    "action": f"{speaker} speaks; the others listen. " + (beat.get("action", "") if i == 0 else "")})
    return out
