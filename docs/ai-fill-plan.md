# AI Fill and AI Expand: implementation plan

> **Status:** proposed 2026-12-26, only the step 0 test kit exists · **Scope:** this fork (RulZ Photocraft)

Inpainting (**AI Fill**, a prompt on a selection) and outpainting (**AI Expand**, growing the canvas
from the Crop tool), run on the user's own computer. The first model is Qwen Image 2.1 Turbo. The
design lets more models be added as data plus, at most, a new fill strategy.

## Decisions already made

| Question | Decision |
| --- | --- |
| How the model runs | The app downloads, starts and stops `sd-server` from [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp) (MIT) as a hidden helper process. No Python, no ComfyUI. |
| Licence | Opt-in. The weights are never bundled; each user accepts the Qwen licence and downloads them. A model that allows commercial use comes second. |
| First hardware target | Windows x64, NVIDIA, 12-16 GB of VRAM. |
| First release | AI Fill and AI Expand. The Remove tool's Generative AI mode comes later. |

## What already exists

- `photocraft_doc::Generative` (`crates/doc/src/generative.rs`): a layer that keeps a prompt and
  several variations. Transform, crop, colour-mode change, `.pcraft` and PSD already handle it.
- `layer.generative.selectVariation` (`crates/engine-core/src/cmd/generative_cmds.rs`) switches
  variation. No panel uses it yet.
- `edit.generativeFill`: a greyed **AI Fill…** row in the Edit menu and the selection context menus.
- A reserved place for the expand button in `crates/ui-egui/src/tools/crop_task_bar.rs`.
- Background jobs with progress and cancel (`crates/engine-core/src/jobs.rs`), and a resumable,
  SHA-256-checked downloader (`craft::update::Http::download`).

Missing: anything that runs a model, a way to install one, the two commands, and their UI.

## The main technical finding

**Sending an image and a mask to the engine is not enough.** Read from its source at `bebb0a4`:

- Qwen Image 2.1 has no inpainting input there. The mask only blends latents between steps. It is cut
  to on/off at 50% and grown to 16 × 16 pixel blocks, so it has no soft edge.
- The server never puts the original pixels back. Everything outside the mask is re-encoded too.
- The ControlNet that adds real inpainting to Qwen Image 2.1 is not supported by the engine.

Published results for this model family point to another method: give it the picture as a *reference*
with the area **marked or greyed out**, ask for the change in words, then have the app paste only that
area back. The marking matters: a reference alone doesn't tell the model where the selection is. For
outpainting there is a Turbo-specific LoRA
([PrunaAI/P-Q-Image-2.1-Outpaint](https://huggingface.co/PrunaAI/P-Q-Image-2.1-Outpaint))
that fills flat grey (128, 128, 128) borders.

No published test was found of Turbo filling a hole *inside* a picture. That is the largest risk in
this plan, so step 0 tests it before app code is written.

## How a fill works

1. **Read** the selection and the picture up to the place where the new layer will go.
2. **Frame** a window around the selection with surrounding context, and scale it to a working size of
   about 1 megapixel (2 at most). Sides are padded, never stretched, to multiples of 32.
3. **Convert** the window to opaque 8-bit sRGB.
4. **Generate** with the model's strategy (below), one seed per variation.
5. **Fit** each result back: scale to the window, discard alpha, match colour along the border, and
   convert to the document's mode, profile and depth.
6. **Insert** one generative layer with a feathered layer mask made from the selection. Existing
   layers are never changed, and it is one undo step.

**Where the layer goes.** Directly above the active layer is wrong in some documents, so:

- Above a whole clipping stack, unclipped. Otherwise the fill is clipped to the layer below.
- Above the outermost group that has opacity, a mask, effects or a blend mode other than Normal or
  Pass Through. Otherwise the group's look is applied to the fill twice.
- If the active layer is a group or artboard, the model must see its contents. The existing sampler
  (`content_sampling::composite_region`) hides them, so it can't be used unchanged.
- Inside an artboard, refuse a selection that reaches outside it.

**Refused before any generation:** Bitmap, Indexed and Multichannel documents, which can't take a new
layer, and Duotone until it has a test. The commands check this themselves, not only the menus.

**Limits to state in the UI or docs:** a large selection in a large document is generated at the
working size and scaled up, so it is softer than its surroundings; 32-bit values above white are
clipped.

### AI Expand

The canvas grows and the new layer is added in one undo step.

- **The mask comes from geometry.** The Background's new area is filled with a colour, so transparency
  can't show it. It is solid over all the new area and fades *inward* over a narrow band of the old
  picture. The layers underneath stay untouched; only that band looks blended.
- **The window is a part of the canvas near the new edges**, chosen so that 1/6 to 9/10 of it is
  existing picture. That is what the LoRA was trained on. Extensions too large for this are refused
  with the largest size that works.
- **Not in the first release**, with the button greyed and a reason: rotated crop frames, a crop with
  a target size or resolution, several artboards or one that doesn't match the canvas, and new area
  that would uncover pixels hidden past the canvas edge.

### Strategies

A strategy belongs to the model, not to the command. The model entry picks one by operation and by
whether there is a prompt, and holds its instruction text, colours and LoRA.

| Strategy | What is sent | First choice for |
| --- | --- | --- |
| `Hole` | reference with the selection painted flat grey | AI Fill **without** a prompt (remove, continue) |
| `Marked` | reference with the area outlined, or a second reference that marks it | AI Fill **with** a prompt (add, change) |
| `Border` | reference padded with flat colour + outpaint LoRA | AI Expand |
| `LatentMask` | init image + mask, strength 1.0 | comparison, and models that suit it |

Every strategy ends with the paste-back in steps 5 and 6.

## Parts

### `crates/ml` (new, `photocraft-ml`, layer 4)

`xtask/src/layers.rs` already reserves the name and layer.

- **Shared types**, which also build for wasm: `GenerateRequest`, `GeneratedImage`, the
  `ImageGenerator` trait (generate, with progress and cancel) and the model registry.
- **Model registry:** one entry per model with id, name, licence, files (repository, pinned revision,
  size, SHA-256), VRAM tiers, sampling settings, size rules, supported operations, strategies with
  their instruction texts, and engine launch settings.
- **Desktop only:** the `sd-server` client and the supervisor that owns the process.

The client uses `POST /sdcpp/v1/img_gen`, `GET /sdcpp/v1/jobs/{id}` and `POST …/cancel`. It sends
Turbo's 8-step schedule with every request, because the engine otherwise uses one the model was not
trained for, with no error. It must ignore system proxy settings and redirects, or pictures could leave
the computer through a proxy. New direct dependencies: `ureq` and `process-wrap`; both are in
`Cargo.lock` already.

### Helper process

- Starts when the AI Fill dialog opens or a job needs it. Frees model memory after some idle minutes.
- **Private channel.** A normal local port is not safe enough on Windows: the server opens it in a way
  that lets another program share the same port and receive the pictures and the key. First choice is
  the server's Unix-socket mode, with the socket in a user-only folder. Step 1 starts by checking that
  this works from Rust on Windows. If it doesn't, the fallback is a random port, checked to belong to
  our own child before anything is sent, with the remaining gap written down.
- A random key per launch, in a user-only file. It matters because the server can read local files.
- **Must die with the app**, or it keeps ~10 GB of VRAM. The workspace forbids `unsafe`, so use
  `process-wrap`: a Windows job object **with** its kill-on-drop wrapper (without it, the
  kill-on-close flag is silently not set), and parent-death signalling on Linux.
- No console window; output goes to a log file. Working and output folders are private to the app.
- **One helper at a time across app windows, CLI and agents.** The lock covers the helper's whole life,
  not one job, because an idle helper still holds the model in memory. Removing files takes it too.

### Engine commands

| Id | What it does |
| --- | --- |
| `edit.generativeFill` | AI Fill: prompt, variation count, seed |
| `image.generativeExpand` | AI Expand: new canvas rectangle, optional scene description, count, seed |
| `ai.models.status` / `.install` / `.remove` / `.acceptLicence` | see, download and delete the engine and models |

The app injects the generator into the session, as printing does (`print_cmds.rs`), so `engine-core`
does no networking itself. The document is locked while a job runs, with the existing progress window
and Cancel. Cancel closes the job at once, but the engine only stops after its current step.

The web build has no local engine: the commands say they need the desktop app. The CLI and headless MCP
get their own wiring: they read the saved AI settings, use the models the desktop app installed, and
must load them on every run.

### Interface

- **AI Fill dialog:** prompt (empty = continue the surroundings), variations, model, and seed under
  Advanced. If no model is installed, it leads to setup.
- **Selection task bar:** an AI Fill button. **Crop task bar:** an AI Expand button, shown when the
  frame reaches past the canvas.
- **Properties panel:** variation thumbnails and the prompt. There is no **Generate More** yet: the layer
  doesn't store the original area or whether it came from Fill or Expand (see Later).
- **Preferences › Local AI:** install, licence, disk use, storage folder, remove, idle time.

Read the RulZ design guide before building these. "AI Expand" needs a naming record in
`docs/feature-names.md` first; "Generative Fill" and "Generative Expand" must not appear as labels.

### Downloads

Versions, sizes and hashes are fixed in the app, and a file that doesn't match is refused. Before
anything downloads, setup checks the GPU maker, VRAM, driver, system RAM and free disk space.

| File | Size | Licence |
| --- | --- | --- |
| Engine for Windows CUDA + CUDA runtime | 0.97 GB | MIT; NVIDIA's terms for the runtime |
| Turbo model, Q4_K_M (`unsloth`) | 4.20 GB | Qwen Research |
| Text encoder Qwen3-VL-8B, Q4 (`unsloth`) | 5.15 GB | Apache-2.0 |
| Vision part of the encoder | 1.16 GB | Apache-2.0 |
| VAE (`Comfy-Org`) | 0.68 GB | Qwen Research |
| Turbo outpaint LoRA (`PrunaAI`) | 0.17 GB | Qwen Research |
| **Total** | **about 12.3 GB** | |

16 GB cards could use the Q6 or Q8 model (6.27 or 7.64 GB).

- The engine, key and logs always stay in `%LOCALAPPDATA%\Photocraft\AI`. A folder that others can
  write to would let them swap the program. The app folder is replaced by updates, and the normal
  settings folder can roam between PCs.
- Only the weights can be moved, into a subfolder that the app creates.
- Remove deletes only files on the app's own list, never a whole folder.

### Licence

The Qwen licence allows **"research or evaluation purposes only"**; that is narrower than
"non-commercial" sounds. The setup screen shows the full text, says this in one plain sentence, and
records which version was accepted. The model picker keeps the label. This is not legal advice.

### Agents and automation

Automation allows new commands and preferences by default, so this needs explicit rules:

- Agents may never install, remove, accept a licence, or change AI paths and settings. These are
  commands that `crates/automation/src/workspace.rs` denies. Agents can also click and type in the
  window, so the buttons must refuse input that comes from automation.
- Agents may generate only if the user turned on **Let agents use local AI** (off by default). The rule
  in `workspace.rs` can't see preferences, so the generate commands check this themselves.
- No command takes a URL, port, executable or engine argument.

## Steps

Each step from 1 on is its own PR.

### 0. Prove the method on the PC

Needs the user's permission for the GPU, the downloads (about 12 GB) and accepting the licence.

**Prepare** (done): the kit is in
[`scripts/ai-fill-kit`](https://github.com/speedyrulz/rulz-photocraft/tree/main/scripts/ai-fill-kit);
its README has the commands.

- The engine is pinned to `master-1307-0a45f1e`, and every file by revision and SHA-256. In that
  release's source: a reference already at the output size, in multiples of 32, is not resized, so
  results line up for paste-back.
- The LoRA is applied with `--lora-apply-mode forward`, which logs the tensor count for every
  generation. A run without equal counts is marked invalid.
- The framing, marking, paste-back and colour code is in `imaging.py`, to be ported to Rust later.
- 54 cases on 14 photos. The first round uses one seed for every strategy; the best ones then get 3
  seeds. Larger sizes run on 2 cases per group.

**Run** at 1, 1.5 and 2 megapixels, 3 seeds each, with at least 8 pictures per group: remove, add,
replace, extend one side, extend all sides, including a thin strip and a very large extension. Cover
skin, foliage, sky and text.

- Compare the strategies. Also try grey hole + outpaint LoRA, and PrunaAI's
  [object-removal LoRA](https://huggingface.co/PrunaAI/P-Q-Image-2.1-Remove-Object), which marks the
  object with a red outline but has no Turbo version.
- Check that every LoRA tensor was applied: the log's `(x / y) LoRA tensors have been applied` must
  show equal numbers. A partial match gives no warning.
- Compare the normal VAE with the
  [texture-fix VAE](https://huggingface.co/madebyollin/texture-fix-vae-for-qwen-image-2.1); the engine
  has an open [grid-pattern bug](https://github.com/leejet/stable-diffusion.cpp/issues/2193).
- Measure dedicated VRAM, RAM, first-run and later times on the real card, with a large document open
  in the app. Windows can quietly use system RAM when VRAM runs out, so "no error" is not enough.

**Go on if** (limits confirmed by the user, 2026-12-26):

| | Limit |
| --- | --- |
| Fill, per group | one fixed strategy gives a usable result in 2 of 3 seeds for at least 75% of pictures |
| Expand | the same, with no visible seam at 100% zoom |
| Speed at 1 megapixel, model loaded | 60 seconds or less per variation |
| Memory | fits in dedicated VRAM on the smallest card supported |

If only one of Fill and Expand passes, or neither, the user decides: ship one first, test another model,
or change engine.

### 1. `crates/ml`

The private-channel check first, then types, registry, client and supervisor, tested against a fake
server and a fake child process. Check the types on paper against the second model too. Done when
progress, cancel, crash, busy, wrong key, port taken, proxy set and app-killed cases pass, and wasm
builds.

### 2. Setup and safety

Hardware check, downloads with resume, licence screen, Preferences page, removal, and the agent rules.
The page stays hidden until step 3. Done when an interrupted download resumes, a corrupted file is
refused, and tests show that an agent can't install, accept or change anything, by command or by
clicking.

### 3. AI Fill

Engine command and interface in one PR, because registering the command makes the menu rows live at
once. It also updates `command_ids.txt`, the parity mark and checklist, and the tests that expect a
greyed row.

Done when tests with a fake generator show: the picture is identical outside the mask and matches the
generator's output inside it, including in groups, clipping stacks and artboards; one undo restores
everything; cancel changes nothing; refused documents are refused before generating; RGB, CMYK, Gray
and Lab work at the depths they support; and it works by keyboard and screen reader. Then test on the
PC.

### 4. AI Expand

`image.generativeExpand` and the Crop task bar button. Done when existing layers keep their pixels, the
picture is identical beyond the blended band, one undo restores canvas and layers, and each excluded
case is refused with its reason.

### 5. Release

PC tests on each supported card size, on a clean Windows install (unsigned downloads may trigger
SmartScreen or antivirus), after a crash, and with two app windows. User guide, `ATTRIBUTION.md`,
`docs/gaps.md` and parity files.

### Later

1. **Second model: FLUX.2 [klein] 4B** (Apache-2.0, supported by the engine, with an Apache-2.0
   outpaint LoRA that uses green borders). It is much smaller and allows commercial use. Use an Apache-licensed VAE; the one
   the engine's docs link to has other terms. This is also the test that the registry is general.
2. The Remove tool's Generative AI mode.
3. AMD, Intel and Apple through the engine's Vulkan and Metal builds. The engine release checked has
   no Linux CUDA download, so Linux would use Vulkan too.
4. **Generate More** on an existing layer. It needs the operation, area, mask, model and seed stored in
   the layer, which changes the file formats shared with upstream. Until then, reselect and fill again.
5. The AI Expand cases left out above, starting with rotated crop frames.

## Risks

| Risk | Response |
| --- | --- |
| Turbo fills the wrong place or changes the framing | Marked area; step 0 decides; paste-back limits damage; a strategy can be swapped |
| 12 GB is too tight with the editor open | Q4, text encoder in system RAM, idle unload, clear out-of-memory message |
| Engine updates change its API | Pinned version; updates are deliberate and rerun step 0's pictures |
| Upstream adds its own AI Fill (its code points to a shared `craft-ai-integrations` layer) | Keep new code in new files; the trait could later wrap that layer |
| Downloads are large | Say the size first; resume; choose the folder |

This plan departs from two repository guidelines, to be repeated in the PRs: apps should be Rust only
(the helper is a separate C++ program), and shared parts should live in `craft-libs` (this fork can't
publish there).

## Not verified

Everything here comes from reading code and model cards; nothing was run on a GPU. In particular:
that the pinned engine loads these exact files and the LoRA, VRAM and speed for *edits* on 12 GB
(third-party reports for plain generation at 1 megapixel with Q4 are about 9 GB and 30 seconds on an
RTX 3060), resumable downloads through Hugging Face's redirect, and `process-wrap` on Windows.
