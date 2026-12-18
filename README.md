# Local Director

Turn a story into a storyboard, stills and AI video clips with ComfyUI and a local LLM.

Your story -> beats -> dialogue -> stills -> MiniMax H3 clips in ComfyUI -> one finished film.

![Storyboard tab](docs/storyboard.webp)

## What it does
- **Plans the film.** The writer reads your story and splits it into beats (scenes). In narrative mode it decides how many scenes the story needs; in timer mode you choose the length.
- **Writes the dialogue** (Hindi by default, any language) and keeps each scene's speech to about 10 seconds, the most one video clip can carry. Longer exchanges are split into several scenes: the speaker, the reply, a cutaway.
- **Keeps the cast consistent.** Add photos of your characters and places, at several ages if needed. Each scene picks the right ones. A group photo can stand in for several people at once, and a costume plan keeps every character's clothes the same until the story changes them.
- **Makes the stills** with Qwen-Image 2.1, P-H3, Ideogram or Krea 2 Turbo. The writer writes each scene's image prompt in the format that model expects.
- **Makes the video clips** with a MiniMax H3 workflow in ComfyUI, then joins them into one film.
- **Plans the music.** The Music tab writes a score plan with ready-to-paste MiniMax Music prompts.
- You can upload your own start image for any clip.

Everything runs on your own PC. The writer can be Ollama (offline), Gemini, or any NVIDIA / OpenAI-compatible service.

## What you need
- A Windows PC with Python 3 installed (tick "Add Python to PATH" when you install it).
- ComfyUI, running (default `http://127.0.0.1:8188`), with the workflows you want to use: a MiniMax H3 video workflow, and for stills either a built-in Qwen-Image 2.1 or Krea 2 Turbo graph (plus the matching weights in Comfy) or a P-H3 / Ideogram image workflow you upload.
- A writer: Ollama with a model, or an API key for Gemini or an NVIDIA / OpenAI-compatible service.

## Quick start
1. Click the green **Code** button, then **Download ZIP**, and extract it. (Or download the zip from **Releases**.)
2. Double-click `start.bat`. The first start creates a Python environment and installs a few small packages (needs internet). Your browser opens `http://127.0.0.1:7860`.
3. Open the **Setup** tab: choose a writer, press **Save**, then **Test writer**. Set the ComfyUI URL and upload your workflows.
4. Follow "Making a film" below.

The app keeps your projects, settings and API keys in a `data` folder next to it. Never share or upload that folder.

## Writer (Setup tab)
| Writer | What you need | Notes |
|---|---|---|
| Gemini | API key from Google AI Studio, model `gemini-4-hydrogen` | Recommended. Free tier has limits; Google may use free-tier text. Thinking: low = fastest. |
| Ollama | Ollama running, model `director` | Offline. Slower, especially the first call while the model loads. |
| NVIDIA / OpenAI | API key, URL, model | Reasoning is switched off for Nemotron so it answers directly. |

Press **Save**, then **Test writer**. Do this before planning a film.

The "Second pass" checkbox re-checks logic and Hindi. It is off by default because it roughly doubles writing time.

## Making a film
1. **Story tab**: add a photo for every character and place. For a childhood photo use the same name and choose age
   "child". Write your story, choose the length, press the break-into-beats button.
   ![Story tab](docs/Story-Building.webp)
2. **Storyboard tab**: scenes are written a few at a time. Open a scene and **click the characters and places** that
   should be in it (they are pre-selected by name and age). Keeping 2-4 per scene works best; 9 pictures is the limit.
   ![Storyboard tab](docs/storyboard.webp)
3. Check the dialogue, tick **Approved** (or Approve all).
4. Render **scenes 1 and 2 first** and watch them. Then **Render remaining** and **Join film**.

Only the selected pictures are sent to MiniMax. A scene marked "continue" also has the previous clip's last frame
pinned as its first frame, so render scenes in order. A change of age always starts a new shot.
Scenes with a child are kept age-appropriate and rendered without any LoRA. Body-shape LoRAs are never applied.

## ComfyUI
- Default URL `http://127.0.0.1:8188`. Start ComfyUI before rendering.
- A MiniMax H3 video workflow is included in `default_workflows/`. To use a changed one: Workflow -> Export (API), upload it in the MiniMax slot.
- A Qwen-Image 2.1 still workflow stub is included in `default_workflows/image.json` (edit-style: TextEncodeQwenImage21 + 4 Load Image refs). Install the Qwen-Image 2.1 weights in Comfy yourself; replace the graph in Setup if you use a different one (Workflow -> Export (API)).
- A Krea 2 Turbo still workflow stub is also included in `default_workflows/image_krea.json` (flat API export: prompt + size). Install the Krea weights in Comfy yourself; replace the graph in Setup if you use a different one (Workflow -> Export (API)).
- The app writes its own MiniMax prompt, so the workflow's prompt upsampler is skipped.
- Setup lists the workflow's LoRAs. Untick any you don't want applied to every clip.

## Features in detail

### Choose the image model for the stills
Setup -> "Image model for the stills": Qwen-Image 2.1, P-H3 image, Ideogram or Krea 2 (Turbo). Set it before writing the scripts; the writer then writes each scene's image prompt for that model. Prompts you already wrote still work with any model, and "Rewrite image prompts" redoes them for the model you picked.

- **Qwen-Image 2.1:** each still (from scene 2) uses the previous scene's selected still as picture 1, then the selected people, then places if a slot is free. A built-in edit-style workflow ships with the app; upload an API export in the "Image workflow (Qwen-Image 2.1)" slot to replace it. Map enough "Reference image" slots in Setup (3 for two people). Untick "Still follows the previous scene's still" when the place or time changes. "Qwen stills" makes the missing ones in order. "Redo stills from this scene onward" remakes the rest after you change one. Install the Qwen-Image 2.1 weights (UNET / CLIP / VAE) in Comfy yourself.
- **P-H3 image:** upload your P-H3 API workflow in the "Image workflow (P-H3 image)" slot and check Picture 1 to 9. Prompts follow MiniMax's edit guide: one paragraph that defines `<Subject N>` / `<Picture N>`, states the target image and how each subject is preserved, then the scene. When a still follows the previous one, the previous still is Picture 1.
- **Ideogram (JSON prompt):** the writer writes every scene's image prompt as an Ideogram 4.0 JSON object (high_level_description, style_description, compositional_deconstruction with background and elements). The app checks and tidies it before sending (key order, upper-case hex colours, bbox 0-1000 with Y first, no code fences, 9000-character cap) and puts it into the prompt box of your Ideogram workflow (Setup -> Image workflow (Ideogram)). Ideogram has no reference photos, so fill in each character's **Look** in the cast. Optional: layout boxes (bbox) and Ideogram width / height. Format source: https://docs.ideogram.ai/prompting/json-prompting
- **Krea 2 (Turbo):** text-to-image stills through ComfyUI. A built-in flat Turbo workflow ships with the app; upload an API export in the "Image workflow (Krea 2 Turbo)" slot to replace it. No reference photos and no still-follow chain in v1 — fill in each character's **Look** in the cast (and wardrobe) so faces stay consistent. Prefer still sizes about 1024–2048. You must install the Krea 2 Turbo weights (and matching text encoder / VAE) in Comfy yourself and follow the Krea AI Community License.

### Your own start image
"Upload my own start image" in a scene: your picture becomes the still and the clip opens on it.

### Group photo reference
Cast -> Type "Group photo (several people)", then list the people left to right: `Ishaan (man), Ria (woman), Kabir (man)`. A scene where all of them appear uses that one picture (stills and MiniMax video); scenes with only some of them use their separate photos.

### Costume plan
Story tab -> Costumes. The writer decides each character's outfits (A, B, C) once; every scene then names an outfit letter per person and the clothes are copied word for word from the list into the scene's Wardrobe, the still prompts (Qwen, P-H3, Ideogram, Krea) and the MiniMax video prompt. Edit the list or pick another outfit per scene in the scene drawer. For a film that is already planned: "Let the writer decide the costumes" / "Choose outfits for every scene", then "Rewrite image prompts".

### Sets and staging (v7f)
Shots cut together only when the room and the people stay in the same place. On the Story tab, **Plan positions and shots** makes the writer decide, once:
- **The set of each place:** where the door, window and furniture are. Every scene in that place copies the same sentence.
- **Who stands where in each scene:** left, centre or right of the frame, near or far, facing which way. Two people who talk keep their sides in every shot, singles included (the 180-degree rule). Someone moves only when the story says so.
- **Shot size and angle for every scene:** an establishing wide shot when the place changes, no three shots of the same size in a row, singles or over-the-shoulder for dialogue, a close-up for the emotional peak.

You can edit the sets in the box and change size, angle, side, facing and pose in each scene. A change to a person's position carries on to the later shots of that scene. The sentences are copied word for word into the Qwen, P-H3, Ideogram and Krea still prompts and the MiniMax video prompt. Press **Rewrite image prompts** after planning.

### Camera movement and shot type (v7g)
Every scene now has **size, angle, shot type** (single, two-shot, group, over-the-shoulder, point of view, insert) and **camera move** (static, push in, pan, tracking, handheld and so on) as dropdowns. The writer plans them with the staging, and the storyboard cards show them as short tags (WS, MCU, CU, OTS). Camera moves go into the video prompt only, not the still.

### Add a shot here (v7g)
Open any scene and press **+ Shot after**. The new shot starts in the same place with the same people, outfits and positions, so you can add a cutaway or a reaction without redoing the staging.

### Export for editor (v7g)
**Export for editor** on the Storyboard tab builds one zip: the chosen clips named in story order (`001_title.mp4`), a `.edl` timeline, `shotlist.csv` (shot size, angle, type, move, dialogue, prompts for every scene) and the chosen stills. In DaVinci Resolve use File, Import, Timeline, then pick the `.edl`; clips are matched by file name. The download starts when the zip is ready. Scenes without a video yet are listed in the zip's `README.txt`.

### Clip length per scene (v7h)
Every scene uses the film's default clip length (Story tab, "Seconds per video clip") unless you change it. Open a scene and choose **Clip length** (3 to 20 seconds) in the Script section; scenes you changed show a small "6 s" tag. The setting is used when that scene is rendered, in the film's total length, in the music timing, and for the dialogue check: the scene tells you how many seconds its dialogue needs, and "Split long dialogue" uses the scene's own length. Check which clip lengths your MiniMax workflow accepts; very long clips may not render as expected.

### Full-length outfit photos (v7i)
A headshot gives the face; a full-length photo gives the clothes. On the Story tab, open **Headshot & scene references**, and under a person's photo choose the outfit letter (the same A, B, C as in the Costumes box) and press **+ Add** to upload a full-length photo wearing that outfit. When a scene uses that outfit, the photo is sent right after the face photo. The prompts tell the model which picture is the face and which is the outfit, and to copy every garment, colour, shade and accessory (a dupatta stays on if the photo shows it). If the written costume and the photo differ, the photo wins. A scene whose outfit has no photo still uses the written costume. If the workflow has too few picture slots, the outfit photos are dropped first, so the faces are always sent.

### Costume plan switch (v7j)
On the Story tab, under Costumes, untick **Let the writer plan the costumes when I plan the film**. The writer then invents no clothes: wardrobe and outfits stay empty, and the clothes come only from your photos (add full-length outfit photos under each person). You can still press "Let the writer decide the costumes" at any time.

### One still at a time, with approval (v7j)
Tools -> **Make the next still (one at a time, you approve each)** makes the still for the first scene you have not approved, and only that scene. It will not start the next one until you open the scene, pick the take you like and press **Approve this still**. Each scene has a Still bar under its picture (Make still, x4 takes, My own image, Approve this still). Making a new image, or choosing another take, removes the approval. Scene cards show "still ok" once approved, and the top bar counts approved stills. "Make stills for scenes without one" still makes them all at once.

### Dialogue limit
A video clip carries about 10 seconds of speech (roughly 20 words, 2 to 3 short sentences). The planner splits longer exchanges, and "Split long dialogue" does the same for a film you already planned.

### Music tab
"3 · Music" reads your scenes and writes a score plan: cues (scene ranges with times), a MiniMax Music style prompt and a structure (lyrics box, tags only) for each, plus level and fades. Edit any cue; there are copy buttons for each box.

## Known limits
- Image models do not always obey positions. Staging makes the prompts consistent, but if a still flips the people, use a place photo for that location and remake that still.
- Voices can differ between clips (no voice reference is connected).
- Faces and clothes can drift over long "continue" chains; use a new shot every few scenes.
- Long films are planned in chunks, so planning takes several writer calls. A small Ollama context size can cut a plan short; raise "Context size" in Setup (for example 32768) for long stories.
- Tested with stand-in services and the author's own ComfyUI workflows. Your workflows may need their fields mapped in Setup.

## If writing fails
The red message says which service failed and why. The last raw reply is saved in `data/last_reply.txt`.
- "rate limited / 429": the free limit is used up. Wait, or switch the Writer.
- "model is thinking" for several minutes: use thinking level low (Gemini) or a smaller / non-thinking model.

## Updating
1. Close the app.
2. Copy your old `local-director` folder somewhere safe (backup).
3. Unzip the new files over the old folder. Keep your `data` folder - it holds your projects and settings.
4. Double-click `start.bat`.

## Changelog
- **v7k** The place picture is no longer dropped when people and outfit photos fill the workflow's slots; Qwen is told which picture is the location; the picture list names each picture (face, clothes with outfit letter, place).
- **v7j** Switch to turn the writer's costume plan off. One still at a time with Approve this still.
- **v7i** Full-length outfit photos per outfit, used for the clothes while the headshot is used for the face.
- **v7h** Clip length per scene, with the film's default used when you don't change it.
- **v7g** New layout: collapsible sections (open and closed state is remembered), a two-pane scene editor, film-frame storyboard cards with shot tags. Camera move and shot type dropdowns, **+ Shot after**, and **Export for editor** (clips, EDL, shot list).
- **v7f** Sets and staging: a fixed layout per place, fixed positions per scene (180-degree rule), and varied shot sizes and angles.
- **v7e** Costume plan: locked outfits per character, copied into every prompt.
- **v7d** Ideogram image model with JSON prompts.
- **v7c** Group photo reference.
- **v7b** Automatic splitting of speech longer than one clip, plus a "Split long dialogue" button.
- **v7a** Narrative mode: the writer decides the number of scenes.
- **v7** Music tab.
- **v6** P-H3 image model beside Qwen; upload your own start image.
- **v5** Chained Qwen stills; long films planned in chunks.

## Contributing and safety
- Bug reports and ideas are welcome: open an Issue. Never post API keys, your `data` folder or private workflow files in an Issue.
- Use photos of real people only with their permission.

## License
MIT. See [LICENSE](LICENSE). The software is provided "as is", without warranty of any kind.

No model weights are included. You must obtain each model or service yourself and follow its license and terms, which may limit commercial use or where it can be used. MiniMax H3 and P-H3 exclude the US, EU, UK and South Korea without separate permission. Qwen-Image 2.1 is non-commercial without a separate license. Ideogram and LTX have their own commercial conditions. Krea 2 weights are not shipped with Local Director; install them in ComfyUI and follow the Krea AI Community License.
