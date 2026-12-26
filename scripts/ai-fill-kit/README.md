# AI Fill test kit

This kit checks, on your own PC, whether Qwen Image 2.1 Turbo can fill selections and grow pictures
well enough to build into RulZ Photocraft (`docs/ai-fill-plan.md`, step 0). It downloads the engine
and models, runs a set of test cases, lets you judge the results blind, and writes a report.

**Nothing here has been run on a GPU yet.** It has only been tested on a computer without one: against
a stand-in for the engine, and by starting the real engine (built for CPU) with stub model files. No
picture has been generated with it.

## What you need

- Windows with an NVIDIA card (12 to 16 GB of VRAM) and a current NVIDIA driver.
- Python 3.10 or newer, with two packages.
- About 13 GB of disk for the downloads (14 GB with `--extra`), about 2.5 GB more for the unpacked
  engine, and a few GB for the results. `fetch` prints the figure before it downloads.

```bash
python -m pip install pillow numpy
```

Open a terminal in this folder (`scripts\ai-fill-kit`). `--data` is where everything goes. It must be
outside the repository.

## Licence

The Qwen weights (model, VAE and LoRAs) are under the Qwen Research License: **research or evaluation
only**. Read it on the model pages that `fetch` lists before you accept. This is not legal advice.

## Steps, in this order

The counts are for the kit's 54 cases (13 remove, 10 add, 11 replace, 10 of each expand). Each GPU
command prints its real count first.

### 1. See what will be downloaded

This downloads nothing.

```bash
python kit.py fetch --data D:\ai-fill-test
```

### 2. Download

Run it again if it is interrupted; it carries on where it stopped. `--extra` adds the object-removal
LoRA and the texture-fix VAE (needed for `outline-lora` and `vae`).

```bash
python kit.py fetch --data D:\ai-fill-test --accept-qwen-licence --extra
```

Photos only:

```bash
python kit.py fetch --data D:\ai-fill-test --pictures-only
```

### 3. Look at what will be sent (no GPU)

Writes the images into `prepared\` with a contact sheet.

```bash
python kit.py prepare --data D:\ai-fill-test --all
```

### 4. Smoke test: 5 generations

Run this first. It shows that the engine starts and gives the times used for later estimates. Without
`--yes-use-gpu`, every GPU step only prints what it would do.

```bash
python kit.py smoke --data D:\ai-fill-test --yes-use-gpu
```

### 5. Screen: 155 generations (168 with `--extra`)

Every case with every strategy, one seed each.

```bash
python kit.py screen --data D:\ai-fill-test --yes-use-gpu
```

### 6. Judge, then report

`review` prints a web address on your own PC. The strategy names are hidden and the order is shuffled.
For each result, say whether it is usable and whether you see a seam. Press Ctrl+C to close it.

```bash
python kit.py review --data D:\ai-fill-test
```

```bash
python kit.py report --data D:\ai-fill-test
```

The report is `report.md` in the data folder. Under each group it names the strategies, so read it
after judging.

### 7. Confirm: 216 new generations with two strategies per group

Pick the **two** best strategies of each group from the report. This runs both with 3 seeds (the first
one is already done), mixed together, so you judge them blind against each other. Then judge and
report again.

```bash
python kit.py confirm --data D:\ai-fill-test --yes-use-gpu --strategy remove=outline --strategy remove=hole-lora --strategy add=outline --strategy add=two-refs --strategy replace=outline --strategy replace=two-refs --strategy expand-side=border --strategy expand-side=border-plain --strategy expand-all=border --strategy expand-all=border-plain
```

With only one strategy for a group it is half the work (108 for all groups), but **not blind**: you
know which strategy you are judging.

### 8. Larger sizes: 20 generations

Two cases per group at 1.5 and 2 megapixels. Add `--seeds 3` for 3 seeds (60 generations).

```bash
python kit.py sizes --data D:\ai-fill-test --yes-use-gpu --strategy remove=outline --strategy add=outline --strategy replace=outline --strategy expand-side=border --strategy expand-all=border
```

### 9. VAE comparison: up to 10 generations

Needs `--extra`. One case per group with the normal and the texture-fix VAE.

```bash
python kit.py vae --data D:\ai-fill-test --yes-use-gpu
```

### With a large document open

The plan asks for memory and speed while a large document is open in the app. The kit can't do that
for you: open a large document in RulZ Photocraft by hand, then run a few generations with a label. The
label gives them their own rows in the report, in the same data folder. Labelled rows do not decide
the quality limits; look at their speed and memory lines.

```bash
python kit.py smoke --data D:\ai-fill-test --yes-use-gpu --label large-doc --note "24 MP document open"
```

### On a card with more than 12 GB

The smallest supported card has 12 GB. A memory "pass" is only for the card it was measured on, so the
report has a separate line for 12 GB. To approximate such a card, limit the engine:

```bash
python kit.py smoke --data D:\ai-fill-test --yes-use-gpu --label sim-12gb --vram-limit 10
```

That runs one case per group. These two are likely to need the most memory (two pictures sent, and a
very large extension):

```bash
python kit.py screen --data D:\ai-fill-test --yes-use-gpu --label sim-12gb --vram-limit 10 --only add-beach-umbrella__two-refs --only expand-all-beach-huge__border__
```

The limit covers only the engine's own buffers, not the driver, Windows or other programs. So use 10,
not 12, and close other programs. The line says "yes" only if the whole card also stayed below 11.5 GB
(11776 MiB). A real 12 GB card can still behave differently.

## Useful options for the GPU steps

- `--only text` runs only results whose name contains the text (the label is
  not part of it). `--limit 10` stops after 10.
- Finished results, failed ones too, are skipped. `--retry-failed` runs failed ones again; the report
  still counts the earlier failures. An earlier timeout or crash keeps that row from passing speed and
  memory. If it had another cause, measure again under a new `--label`.
- `--label NAME` (letters, digits, dashes) stores results beside the others, with their own rows.
- `--memory offload` keeps the weights in normal RAM. Try it if you run out of video memory, with
  `--label offload`.
- If the pictures, prompts, files or settings have changed since a result was made, the kit stops and
  says so. Use `--label`, or `--redo-changed` to replace the old results.
- `--engine-arg=--some-flag` passes a flag to the engine.

A run ends with a summary line. If nothing succeeded, it says so and the exit code is not zero.

## Stopping

Press Ctrl+C. The kit cancels the job and stops the engine it started. If the window was closed or
something crashed, check Task Manager for `sd-server.exe`. Run the same command again to continue.

## Deleting everything

Stop the kit, then delete the data folder. Nothing is installed anywhere else.

```bash
rmdir /s /q D:\ai-fill-test
```

That is for Command Prompt. In PowerShell use `Remove-Item -Recurse -Force D:\ai-fill-test`.

## Using your own photos

Your own cases are run along with the kit's; use `--only my-` to run only yours. Put the photos in `D:\ai-fill-test\my\` and describe them in `pictures.json` and `cases.json` **in the
data folder**. They are added to the kit's own. A picture needs `id` and `path`; a case needs `id`,
`group`, `picture`, and either `selection` or `extend`. All positions are fractions of the picture's
width and height.

```json
{"pictures": [{"id": "my-dog", "path": "my/dog.jpg"}]}
```

```json
{"cases": [{"id": "remove-my-dog", "group": "remove", "picture": "my-dog",
            "selection": [{"ellipse": [0.3, 0.4, 0.6, 0.9]}], "prompt": ""}]}
```

Groups are `remove`, `add`, `replace`, `expand-side` and `expand-all`. `add` and `replace` need a
`prompt`. Expand cases use `"extend": {"right": 0.5}` and may have a `scene`.

## What the kit does not cover

- The app itself: layers, masks, colour modes, undo and the dialog.
- Linux, AMD, Intel and Apple cards.
- A large document open in the app, unless you do it by hand as above.
- Memory is sampled about once a second (less often for the Windows per-process counters), so a very
  short peak can be missed. The per-process numbers need English counter names; otherwise they read
  "not measured".
- With several graphics cards, the report names the card whose memory use clearly rose. If that is not
  clear, it says "not measured".
- The automatic numbers only help you look; your judgement decides.

## For developers

```bash
python -m unittest
```
