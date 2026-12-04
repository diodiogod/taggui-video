# Captioning Guide

[Back to Documentation Hub](HUB.md)

Captioning and tagging remain core workflows in TagGUI Video 1M.

The project started from dataset-preparation use cases, and that is still reflected in the current app: you can browse large collections, then filter, caption, and tag them for organization, cleanup, and training preparation.

> [!NOTE]
> Additional generation-parameter background is available in the [Hugging Face `GenerationConfig` documentation](https://huggingface.co/docs/transformers/main/en/main_classes/text_generation#transformers.GenerationConfig).

## What the Auto-Captioner Does

The Auto-Captioner can generate captions or tags for selected files inside TagGUI.

Current code indicates support for:

- manual prompt-driven captioning
- batch caption generation for multiple selected files
- local model discovery
- image-tagger generation with WD Tagger and Camie Tagger v2
- prompt history
- crop-limited captioning
- Ideogram 4 structured JSON captions with normalized bounding boxes

GPU use requires compatible hardware and model support, but CPU generation is also supported for some workflows.

> [!NOTE]
> Video captioning behavior depends on the selected model. Standard models (like Florence-2 or LLaVA) are frame-based and caption a single representative still frame per video (preferring the saved loop-start marker). Video-native models such as Qwen-VL and Gemma 4 keep the input as a real video path and let the Transformers backend sample across the timeline using your `Video FPS` and `Max video frames` settings. If `Max video frames` is set to `0`, TagGUI does not apply an extra frame cap and lets the backend decide automatically.

## Basic Workflow

1. Select one or more files in the image list.
2. Open the `Auto-Captioner` pane.
3. Choose a captioning model.
4. Configure the prompt and generation settings.
5. Click `Start Auto-Captioning`.

<p align="center">
  <img src="../images/captioning-guide-auto-captioner-panel.jpg" alt="Auto-Captioner panel" width="76%">
</p>

The app also supports loading previously downloaded local models through the models directory setting in `File -> Settings`.

## Remote Model Picker

Select **Remote**, enter the OpenAI-compatible endpoint, and click
**Refresh** beside **API Model Name**. TagGUI asks the first configured
server for its available model IDs. Choose one from the list or type an
ID directly if the server does not list models.

## Ideogram 4 Structured Captions

Set `Output format` to `Ideogram 4 JSON` to ask a local vision-language
model or the remote backend for a validated structured caption. TagGUI writes
the result beside each image as `<name>.ideogram.json`; it does not replace the
normal `.txt` caption.

Existing Ideogram regions are sent to the captioning model as locked hints.
Their order and bounding boxes are preserved while the model expands their
labels into visual descriptions and adds other visible objects or text. If no
Ideogram sidecar exists, current TagGUI markings are used as the initial locked
regions. Image taggers such as WD Tagger and Camie Tagger v2 are not
compatible with this output format.

Open `View -> Ideogram 4 Caption` to:

- paste, import, format, and save a complete structured caption
- add current TagGUI markings without duplicating the same labeled coordinates
- add object or text regions and drag or resize them in the main viewer
- edit exact text, descriptions, palettes, scene background, and style fields
- export all valid sidecars in the current folder to a JSONL manifest

The JSONL manifest stores each structured caption as a JSON string in its
`caption` field, matching Ideogram's string prompt input.

The raw JSON editor is collapsed by default. Selecting a different image loads
its preferred `.ideogram.json` sidecar immediately; a legacy sibling `.json`
is accepted only when it matches the Ideogram schema.

The Image Tags pane also provides an integrated `Ideogram` mode for editing
structured fields with tag-like rows, selecting viewer boxes, reordering
elements, and adding object regions through the normal `Add Tag` field.

When using the `Remote` backend, `Enforce JSON schema (remote)` can attach a
structured-output schema to Ideogram requests. LM Studio supports this mode;
leave it disabled for API-compatible servers or models that do not.

See the [Ideogram 4 Structured Caption Guide](IDEOGRAM4_GUIDE.md) for viewer
editing, palettes, filtering, settings, shortcuts, and sidecar details.

## Main Fields

The current UI exposes these main captioning controls.

### System Prompt

The system prompt defines behavioral constraints and deep-level instructions, distinct from the standard prompt.

- It is heavily utilized by modern reasoning models (e.g., Qwen3.5-VL) to direct their internal chain-of-thought analysis.
- It is highly recommended to encourage "private reasoning" in the system prompt for reasoning models, allowing them to think thoroughly and output a highly polished final description.

### Prompt

The prompt gives instructions to the captioning model.

Prompt formats are handled automatically based on the selected model.

Template variables are expanded separately for each image in both the System
Prompt and Prompt fields:

- `{tags}`: current tags, separated by commas
- `{name}`: file name without extension
- `{directory}` or `{folder}`: containing folder name

Example:

```text
Describe the image using the following tags as context: {tags}
```

### Start Caption With

Prepends a fixed starting string to generated captions.

This is useful when you want a consistent phrasing style across a dataset.

Note: some models may not support this field equally. The code explicitly shows at least one Florence-2 path warning that `Start caption with` is not supported there.

### Remove Tag Separators in Caption

When enabled, separators such as commas are removed from the generated caption text.

This is useful when you want more natural sentence-like output instead of tag-list formatting.

### Discourage from Caption

This field lets you provide words or phrases that the model should avoid.

- separate entries with commas
- useful for discouraging uncertain wording like `appears`, `seems`, or `possibly`

As with most generation constraints, this is guidance rather than a hard guarantee.

### Include in Caption

This field lets you provide words or phrases that should appear somewhere in the result.

- separate required entries with commas
- use `|` inside one entry to give the model a choice group

Example:

```text
cat,orange|white|black
```

That means the result should include `cat` and one of `orange`, `white`, or `black`.

### Tags to Exclude

This field is especially relevant for tagging-focused models such as WD Tagger
and Camie Tagger v2.

Use it to suppress specific tags from the generated output.

### Limit to Crop

The current Auto-Captioner UI includes `Limit to crop`.

This is important when you want captioning to follow the currently defined crop rather than the full image.

That makes it especially relevant for training-preparation workflows where crop and caption should describe the same visible subject area.

> [!TIP]
> `Limit to crop` is especially useful when you want the generated caption to match the exported or training-visible region instead of the entire source image or frame.

## Local Models

The settings dialog includes an `Auto-captioning models directory`.

This allows TagGUI to discover compatible local models without requiring every model to be downloaded on first use through the main flow.

Common local-model files include:

- `config.json`
- WD tagger support files such as `selected_tags.csv`
- Camie Tagger v2 support files:
  `camie-tagger-v2.onnx` and `camie-tagger-v2-metadata.json`

## Model Coverage

TagGUI includes a broad set of captioning backends, including examples like:

- CogVLM
- CogVLM2
- Camie Tagger v2
- Florence-2
- Florence-2 PromptGen
- Gemma 4
- JoyCaption
- Kosmos-2
- LLaVA variants
- Moondream
- Phi-3 Vision
- Qwen-VL (`Qwen2.5-VL`, `Qwen3.5-VL`) with native temporal video support
- WD Tagger
- remote generation path

Broadly, the current model families behave like this:

- Frame-based image-captioning models:
  Florence-2, LLaVA, CogVLM, Moondream, Phi-3 Vision, and similar image-first models caption one representative video frame rather than the full timeline.
- Video-native local models:
  Qwen-VL and Gemma 4 keep the input as a real video and use `Video FPS` plus `Max video frames` to guide native timeline sampling.
- Remote generation:
  the remote backend extracts frames inside TagGUI and sends them as an ordered sequence of images to the API endpoint.
- Tagging-focused models:
  WD Tagger and Camie Tagger v2 generate tag-style outputs instead of prose
  captions. Camie uses its refined ONNX predictions and omits rating labels
  from saved tags. Its author-recommended macro threshold rounds to `0.49`,
  which TagGUI uses as Camie's initial minimum-probability setting.

Other useful notes:

- `Max video frames = 0` means automatic backend-controlled sampling instead of a hard TagGUI cap.
- The Auto-Captioner includes a small unload control beside the model selector so you can free a cached local model before switching to another one.
- Exact prompt handling, reasoning controls, and generation constraints still vary by model family.

## Practical Use Cases

Captioning in TagGUI Video 1M is useful for:

- preparing captioned datasets for image-model training
- cleaning and normalizing existing text metadata
- generating first-pass tags before manual review
- captioning cropped subjects instead of whole images
- supporting image and video model preparation workflows

## Manual Text and Spatial Review

The Image Tags pane includes a compact Text Transform utility for configurable
replacement, atomic two-way swaps, presets, selection/current-caption scopes,
and previewed batch operations. Open it with the `⇄` title-bar button,
`Edit -> Text Transform...`, or `Ctrl` + `Shift` + `T`.

TagGUI can also highlight potentially ambiguous anatomical and frame-relative
left/right expressions produced by captioning models. These highlights never
trigger automatic corrections. Review the visible image or video, then use the
right-click Spatial Correction menu or the left-drag correction disk to choose
an anatomical side, frame/image side, foreground, or background explicitly.

See the [Text Transform and Spatial Caption Review Guide](TEXT_TRANSFORM_SPATIAL_REVIEW_GUIDE.md)
for matching options, batch scopes, gestures, phrase-level reviewed state, and
Settings controls.

## Notes

- Caption generation may take time on first use, especially when models need to be loaded or downloaded.
- Prompt quality still matters. Auto-captioning works best when followed by human review for important datasets.
- Different models expose different strengths: some are better at descriptive captions, others are better at tag-style outputs.

## Video Walkthrough

- [Old TagGUI video workflow walkthrough](https://youtu.be/FGNSq01nOT4)
- Still useful for the older captioning workflow and core auto-captioner concepts
- It predates some newer UI additions such as the current skin system
