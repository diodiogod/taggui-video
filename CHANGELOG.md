# Changelog

All notable changes to TagGUI Video 1M are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.8.18] - 2026-12-15

### Fixed

- Docking Folders to the left of the Image List no longer shrinks both panels and unexpectedly expands the main viewer.

## [1.8.17] - 2026-12-15

### Added

- Quick Sort can sort destinations and qualifiers alphabetically without changing their shortcuts.
- Quick Tag Review lets you disable individual shortcuts without deleting them.

### Changed

- Quick drops inside an expanded docking preview keep the displayed placement. Pause for 250 ms to switch targets. A blue pulse marks the new placement.
- Folders opens to the left of the Image List by default, with room for its toolbar. You can still resize it freely.
- Compact Quick Sort fits more mappings on screen. Quick Sort and Quick Tag Review now include more tooltips.

### Fixed

- Auto-Captioner, Auto-Markings, Quick Sort and Quick Tag Review now shrink or stack controls to fit narrow panels.
- Quick Tag Review places rows correctly when dragging down and preserves disabled shortcuts when sorting and saving.
- Floating Quick Tag Review and both Image Lists now use standard window borders for easier resizing. The Image Lists retain a thin strip below the title bar for collapsing filters.

## [1.8.16] - 2026-12-15

### Changed

- Compact is now the default application skin. Existing saved skin selections are preserved.

## [1.8.15] - 2026-12-15

### Added

- Added a live **Compact** application skin alongside the original appearance. Switch skins in Settings.

### Changed

- Compact uses consistent panel typography, controls, headers and floating title bars, with refined dock tabs and dividers.
- Image List filter suggestions and history use denser rows in Compact. Scrollbars share a consistent style, with a wider Image List track for dragging and page jumps.
- Dock panels can be resized narrower. Compact Image List controls sit closer to the collapse bar.

### Fixed

- Ctrl+wheel panel and text zoom now work consistently across more panels. Reset zoom is available in Settings.

## [1.8.14] - 2026-12-10

### Changed

- Each panel remembers its floating size across restarts and scales it to the monitor's usable area. Detaching animates to the remembered size when dock animations are enabled. On Windows and Linux/X11, dragging a panel out starts the resize after release.

## [1.8.13] - 2026-12-10

### Changed

- On Windows and Linux/X11, floating panels show blue docking guides as you drag. Lights converge as you approach a split target. To dock, pause on an edge or tab target until the placement preview appears, then release. Moving clears the preview and restarts the delay. Releasing before the preview leaves the panel floating.

## [1.8.12] - 2026-12-10

### Fixed

- Saved Ideogram caption sidecars and JSONL exports omit `aspect_ratio`. Auto-Captioner can save an otherwise valid caption when the model returns this field with a malformed value. TagGUI removes the field from older sidecars when they are saved again.

## [1.8.11] - 2026-12-04

### Fixed

- Fixed see-through viewer margins and flicker when zooming on Linux Wayland. Thanks to [tazztone](https://github.com/diodiogod/taggui-video/pull/11).

## [1.8.10] - 2026-12-04

### Added

- Press **Ctrl+F** to search tags in the active gallery and mark matches in **Image Tags** and **All Tags**. The search narrows the current results. Submit an empty search to restore the previous filter.
- In Remote Auto-Captioner, click **Refresh** beside **API Model Name** to list models from the first configured server. Pick a model from the list or enter its ID manually.
- Added an export preset for **FLUX.2 and Z Image**, with preferred sizes on a 16-pixel grid.

### Fixed

- Qwen exports now use a 16-pixel grid so the preset’s preferred sizes can be preserved. Saved Qwen presets using the old grid update on restart.
- Tag filters in paginated galleries refresh their results after tags are imported from sidecar files in the background.
- Remote captioning accepts base URLs ending in **/v1**, such as an LM Studio or Ollama endpoint.
- The Linux launcher reuses a compatible virtual environment even when the system default is Python 3.14. New setups look for an installed Python 3.10–3.13. Thanks to [tazztone](https://github.com/diodiogod/taggui-video/pull/10).

## [1.8.9] - 2026-12-04

### Fixed

- Thumbnails load in the background in non-paginated folders, and thumbnail cache writes yield while you browse. Cached masonry tiles recover missing dimensions, including the correct proportions for rotated JPEGs.
- Image extension repairs run in the background. Valid `.jpeg` and `.tiff` filenames keep their extensions.
- Large collections reuse the seeded random order as missing dimensions are filled in. Page jumps preserve the selected image as neighboring pages load and return to a loaded page if the destination times out.
- The masonry scrollbar keeps the page preview visible while you drag and lands on the page shown when you release. Pages near either end remain reachable, and dragging to the bottom still reaches the last image.

## [1.8.8] - 2026-11-29

### Added

- On Windows, floating viewers from multiple TagGUI instances stay above TagGUI's main windows by default. Toggle this under **Settings → Advanced → Image List Display → Keep floating viewers above TagGUI**.
- Right-click a floating viewer and select **Always on top** to keep that image or video above other apps. On Windows, you can move, resize, or use play/pause in the pinned viewer while your current app keeps keyboard focus.

### Fixed

- Play/pause clicks reach the button when it overlaps a floating viewer's resize border.

## [1.8.7] - 2026-11-25

### Added

- Sort by Review Time to see the latest badge, heart, star rating, or bomb changes. Select the sort again to show the oldest changes first.

### Fixed

- Clearing a typed image filter reveals the selected file in the current sort order. Next and Previous continue from that selection and work across page boundaries.
- Refreshing new media with Alt+R captures the current scan and cache settings before starting the background scan.

## [1.8.6] - 2026-11-21

### Fixed

- During file drags, including Ctrl+Alt-drag from a workflow archive, TagGUI waits until the drag ends before reloading the viewer or rebuilding its video surface.

## [1.8.5] - 2026-11-17

### Fixed

- Opening a folder indexed by a newer TagGUI version now preserves the index and shows a compatibility message.
- Failed folder refreshes can be retried without leaving new files missing from the browser. Late validation results no longer replace the current results or start work after shutdown.
- Video thumbnails now load in nonpaginated folders.

### Changed

- Refreshing an unchanged folder skips reading every indexed path.
- Checking stale metadata for the selected video keeps the window responsive and offers Cancel.
- On Windows, opening a folder in an existing TagGUI window skips graphics startup in the launcher.

## [1.8.4] - 2026-11-17

### Fixed

- Opening a limited folder view now recovers in one reload when an indexed file has been removed or renamed.
- Closing the window during a folder refresh no longer lets delayed scroll and sort callbacks access closed widgets.

## [1.8.3] - 2026-11-16

### Fixed

- Preserve zoom and pan when moving or replacing stickers in the main and floating viewers, including undo and redo.

## [1.8.2] - 2026-11-16

### Added

- Resize all open floating viewers together by holding Ctrl while dragging an edge or corner. Viewers match the chosen dimensions live, and masonry walls retain those sizes when rearranging on release. Esc restores the starting sizes and positions.
- Refresh new media in the last active browser with Alt+R.

## [1.8.1] - 2026-11-13

### Added

- Archive ComfyUI workflows to save space
- Retrieve archived workflows with Ctrl+Alt+drag
- Open Workflow Archive from Advanced settings or Ctrl+Alt+Shift+F7
- Reuse unchanged workflows and skip recompression on cleanup-only runs
- Show live scan counts, elapsed time, and compression and verification percentages

### Changed

- Create or update workflows.7z from accompanying ComfyUI workflows while leaving metadata sidecars untouched

### Removed

- Remove archived originals by default and recover them with Restore Originals
## [1.8.0] - 2026-11-11

### Added

- Add image stickers
- Mark image details with review badges, hearts, and bombs using cursor shortcuts, toolbar drags, or the sticker menu.
- Use sticker menus for individual or image-wide clearing.
- Show saved stickers in floating viewers and Masonry Wall windows.
- Save relative image positions and individual sizes in sidecar metadata.
- Keep badge and reaction removal aligned with matching stickers, with fallback to a remaining numeric rank.
- Customize sticker size and review appearance in Settings, and follow the new illustrated Stickers Guide.

### Changed

- Edit sticker positions, sizes, and types, with undo and redo for every change.

### Fixed

- Fix accidental exclude markings from sticker-menu clicks.
## [1.7.6] - 2026-11-10

### Added

- Center the clicked detail when double-clicking to zoom, with an option to retain cursor positioning

### Fixed

- Improve detail zoom and crash diagnostics
- Capture stalled interface thread traces when crash diagnostics are enabled
## [1.7.5] - 2026-11-10

### Added

- See a thumbnail while large images load and keep your zoom position when the original appears.
- Inspect fine detail in tall plots and individual pixels at 100% zoom and above.
- Keep smooth downsampling when zoomed out and fast rendering while panning.

### Changed

- Improve still-image browsing and magnification
## [1.7.4] - 2026-11-10

### Added

- Keep the resize cursor steady along floating-window edges and corners
- Preserve image panning and other interactions near window borders

### Fixed

- Fix floating-viewer resize cursor flicker
## [1.7.3] - 2026-11-07

### Added

- Return focus to the image list after choosing a sort with the mouse
- Keep Home and End working while sorting and in large virtual lists
- Preserve keyboard controls and independent browser navigation

### Changed

- Improve image-list navigation after sorting
## [1.7.2] - 2026-11-06

### Added

- Restore reaction animations
- Keep Love and Bomb animations visible when the current image refreshes.

### Changed

- Improve stability when closing an image list after changing its selection.
## [1.7.1] - 2026-11-06

### Added

- Open a generation prompt by double-clicking a thumbnail using the Advanced setting.
- Browse prompts for adjacent images and videos while updating the associated viewer.
- Reduce thumbnail-list flicker and keep prompt controls responsive over floating viewers.

### Changed

- Improve generation prompt browsing
## [1.7.0] - 2026-11-05

### Added

- Masonry Wall anchors, previews, and clearer layout controls
- Ctrl-drag wall windows to pin their positions, with magnetic snapping and lightweight previews of the remaining layout.
- Preview rearrangement while resizing, preserve chosen sizes, and reflow around pinned windows, including those extending beyond the screen.
- See enlarged red pins during anchored dragging; click discreet corner icons to release position or size locks.
- Use a simpler Wall layout menu, grouped settings, and separate reset actions. Packing algorithm choices remain available for comparison.
- Resize floating viewers without video controls blocking their borders, and avoid accidental hint creation while Ctrl-dragging.
- Follow reorganized wall instructions with updated illustrations.
- View and copy generation prompts on demand from supported image and video metadata and ComfyUI workflows, without changing media or captions.
- Keep the image-list pane's relative width when resizing the main window.
- Speed up repeat Windows launches by reusing CUDA detection, with an option to recheck it.

### Fixed

- Avoid unnecessary video surface rebuilds during display changes and improve new-media refresh diagnostics when crash logging is enabled.
## [1.6.23] - 2026-10-21

### Added

- Fit mixed image and video walls with Best fit, Masonry, or MaxRects packing
- Repack after resizing while keeping manually chosen sizes and preserving playback
- Control automatic sizing and kept sizes from Settings and wall menus; use Alt or Manual Wall Layout for manual adjustments
- Hold Space and left-drag to move even tiny floating viewers while the close button is temporarily hidden
- Add illustrated guides for wall resizing, sizing options, and manual controls

### Changed

- Improve floating wall layouts and tiny-viewer controls
## [1.6.22] - 2026-10-16

### Added

- Keep opening folders responsive
- Prevent Explorer-launched TagGUI windows from freezing while scanning uncached folders.
- Add responsive cancellation for folder scans and initial media indexing.
- Keep the previous folder and saved session when a new folder scan is cancelled.

### Changed

- Improve window-close stability during pending browser layout updates.
## [1.6.21] - 2026-10-10

### Added

- Middle-click the start or end marker button to jump directly to its saved frame.
- Keep the source video selected while extracted clips are added to the list.
- Apply the current crop during precise extraction in the same encode pass as range, reverse, speed, and FPS changes.
- Keep crop outlines and resize guides visible while videos are playing.
- Prevent deleted crop boxes from returning on the source or appearing on extracted clips.

### Changed

- Improve video cropping and range extraction
## [1.6.20] - 2026-10-09

### Added

- Keep video range extraction from interrupting your next selection
- Add extracted clips to the media list without flashing black or restarting the source video
- Preserve playback position, play/pause state, and the next range markers while extraction finishes
- Replace the extraction success dialog with brief feedback so you can keep working
- Keep selection advancing correctly after deleting images in a randomly sorted list

### Changed

- Improve selection stability during media-list refreshes
## [1.6.19] - 2026-10-06

### Added

- Keep the previous frame visible when switching images and reduce repeated work during zoom.
- Prepare video playback in the background and preserve play/pause intent when changing decoders.
- Keep review badges on the clicked wall video through playback and background browser refreshes.
- Prevent delayed saved-folder restoration from replacing a newly selected folder.
- Stop pending startup and video-control work safely when windows close.
- Make text search consistent and reduce caption discovery, hover, filtered-count and Quick Sort overhead.
- Keep workflow JSON separate from TagGUI sidecar metadata when filtering crops.

### Changed

- Improve media viewing and review reliability

### Fixed

- Expand regression coverage for wall badges, folder restoration and video cleanup.
## [1.6.18] - 2026-10-03

### Added

- Speed up repeat visits while keeping old pages and thumbnails evictable.
- Keep the interface more responsive while opening images, preparing comparisons, filtering, sorting, and updating tag totals.
- Give visible thumbnails priority and limit memory held by pending image work and cache saves.
- Prevent large workflow files from causing long cleanup pauses and keep ComfyUI workflow dragging separate from TagGUI metadata.

### Changed

- Improve large-folder browsing and background loading
- Make distant page jumps faster and scrolling smoother after landing.
- Improve navigation through tied sort orders, saved-position restoration, and scoped folder refreshes.

### Fixed

- Fix outdated automated test setups and include video file-operation regression checks.
## [1.6.17] - 2026-09-29

### Added

- Add Realign wall from current frame to the wall's right-click menu
- Use the clicked video as the reference without restarting the playback cycle
- Respect different frame rates, loop markers, playback speeds, and shorter clips
- Keep paused walls paused and playing walls playing when realigning

### Changed

- Improve masonry wall video controls

### Fixed

- Fix first-frame flashes when rapidly clicking the previous/next frame controls
## [1.6.16] - 2026-09-21

### Added

- Make distant page jumps land on the requested item and remain stable
- Load thumbnails above and below the landing line more evenly
- Reduce blocking when scrolling or clicking immediately after a jump
- Prevent blank page boundaries and stale background work after rapid navigation
- Restore the saved image-list position more reliably after startup

### Changed

- Improve large-folder image list navigation
- Improve filtered tag counts and background refresh behavior in large folders
## [1.6.15] - 2026-09-18

### Added

- Page jumps now land on a stable starting row
- Scrolling after a jump is smoother and less likely to stall
- Thumbnail loading yields more readily to input

### Changed

- Improve large-folder masonry navigation
## [1.6.14] - 2026-09-18

### Added

- Reduce layout movement while scrolling through newly loaded pages
- Make page jumps prioritize their destination and avoid showing stale tiles
- Restore the image list to the previously selected image on startup

### Changed

- Improve large-folder masonry navigation

### Fixed

- Fix blank regions after buffered pages load during deep scrolling
## [1.6.13] - 2026-09-05

### Added

- Keep TagGUI responsive while precise video extraction runs
- Highlight the loop marker that will be dragged and select the nearest marker
- Undo and redo completed marker movements with Ctrl+Z and Ctrl+Y
- Prevent the timeline handle from jumping when loop playback is disabled

### Changed

- Improve precise extraction and loop marker editing
## [1.6.12] - 2026-09-05

### Added

- Correctly release videos before deleting them from the thumbnail list
- Support docked and reparented thumbnail layouts
- Prevent Windows file-lock errors during selected-video deletion

### Fixed

- Fix deletion of currently loaded videos
## [1.6.11] - 2026-09-05

### Added

- Remember the Extract as copy choice across dialogs and app restarts
- Allow extracted videos to be deleted when open in floating or comparison viewers

### Changed

- Improve extracted-video workflows
- Improve deletion reliability while Windows releases video file handles
## [1.6.10] - 2026-09-05

### Added

- Preserve loop markers when restoring a video and its metadata backup
- Prevent viewer reloads from clearing freshly restored loop ranges
- Step directly to the previous or next WAN or H3-compatible output frame count
- Use precise speed multipliers without automatically changing existing workflows
- Recalculate compatible targets when the FPS override changes

### Changed

- Improve video backup restoration and training-compatible speed controls
## [1.6.9] - 2026-09-04

### Added

- Make Reload Directory detect renamed media even when cached folder signatures are unchanged
- Prevent incomplete or transient MP4 files from crashing TagGUI during background indexing
- Avoid crashes from Qt events referencing already-destroyed interface objects

### Changed

- Improve restored-video reliability and prevent reload crashes
- Improve backup restoration and generated-video registration feedback

### Fixed

- Correct stale frame counts and FPS after videos are restored or replaced
## [1.6.8] - 2026-09-04

### Added

- Choose between WAN 4n+1 at 16 FPS and H3 MinMax 17n+5 at 24 FPS
- Use the selected profile for video badges, frame-count repairs, and FPS suggestions

### Changed

- Add H3 MinMax dataset preparation support and improve Quick Sort presets
- Improve reliability when adding and switching Quick Sort templates

### Fixed

- Fix built-in Quick Sort presets so selecting them consistently reuses the intended preset
## [1.6.7] - 2026-09-04

### Added

- Keep the folder panel stable while resizing media
- Preserve the chosen folder-tree width when resizing the image list and main viewer
- Keep masonry column snapping without shifting the folder panel
- Retain coordinated resizing for dual-browser layouts
## [1.6.6] - 2026-09-04

### Added

- Show immediate progress feedback when Explorer starts TagGUI without a console
- Automatically recover old folder indexes that could open with no visible media

### Changed

- Improve Explorer launches and media reliability
- Improve reliability when dragging media from TagGUI while video rendering is active
## [1.6.5] - 2026-08-28

### Added

- Restore external media dragging and prevent video-list flashing
- Make Alt-drag to other Windows applications work again
- Reduce native drag exposure to MPV and OpenGL-backed surfaces
- Stop valid portrait and panorama videos from being reset and repeatedly rearranging the image list
## [1.6.4] - 2026-08-28

### Added

- Stop the collapsible loading strip from remaining red after startup refreshes
- Prevent the media list from flashing gray while paginated layouts settle
- Make review badge changes feel smoother without rebuilding the entire list
- Open sorted limited folders at their newest item instead of an older saved selection
- Keep the media list responsive after pausing video playback

### Changed

- Improve startup and review smoothness
## [1.6.3] - 2026-08-28

### Added

- Add spatial review and reusable text transformations for caption editing
- Keep paginated selections stable when new media is indexed in the background
- Prevent native Windows file-drag failures from closing TagGUI
- Keep review filters and visible badges consistent when metadata copies differ

### Changed

- Add spatial caption tools and improve media workflow reliability
- Improve deletion of videos still held by TagGUI playback windows

### Fixed

- Fix global marked-item deletion and review metadata saving errors
## [1.6.2] - 2026-08-20

### Added

- Reduce crashes during repeated external file drags on Windows
- Avoid long MPV interface stalls when returning to TagGUI across GPU-driven monitors
- Keep excluded tags out of generated descriptions as configured

### Changed

- Improve video workflow stability and caption filtering
## [1.6.1] - 2026-08-15

### Added

- Keep included and excluded caption entries saved when navigating between images
- Prevent failed auto-caption requests from excluding existing tags
- Add a batch action to include all caption entries again
- Preserve caption review state across tag updates and reloads

### Changed

- Improve caption review reliability
## [1.6.0] - 2026-08-15

### Added

- Add caption status workflow
- Mark caption entries as needing review or excluded from the final caption
- Apply actions to multiple selected tags from the context menu
- Search images with caption entries needing attention
- Show a separate caption-status badge on affected thumbnails
- Preserve the existing tag workflow for users who do not use classifications
## [1.5.3] - 2026-08-14

### Added

- Navigate to a parent hierarchy without automatically loading another dataset
- Rename loaded folders with F2 while preserving the active media selection
- Show accurate recursive media counts for every displayed sibling folder after Up or Refresh
- Make Quick Sort overrides easier to review with compact entries and distinct automatic colors
- Reduce crashes while loading folders, restoring selections, and closing TagGUI

### Changed

- Improve folder management and browsing stability
## [1.5.2] - 2026-08-14

### Added

- Keep keyboard deletion marking working in both image browsers

### Fixed

- Fix Delete no longer marking selected images after the Image List panel layout update

### Removed

- Restore Delete-key deletion marking
## [1.5.1] - 2026-08-14

### Added

- Add folder hierarchy management and complete-selection editing
- Browse and manage loaded folder hierarchies from a dedicated panel and workspace
- Collapse or resize Folders beside Images using the new companion handle
- Apply tags, ratings, reactions, and review changes to complete Ctrl+A selections, including unloaded media
- Undo and redo folder and dataset-wide metadata changes

### Changed

- Improve stability during paginated Masonry selection restoration

### Removed

- Move folders by drag and drop, navigate into folders, and send a selected folder to Quick Sort
## [1.5.0] - 2026-08-14

### Added

- Add keyboard-driven Quick Sort
- Sort images rapidly into folders with configurable keyboard destinations and optional quality qualifiers
- Resume unfinished sessions without reprocessing previously sorted or skipped images
- Undo and redo sorting actions, handle filename collisions, and choose move or copy behavior
- Use a focused image-first sorting view with clearer progress, feedback, and completion controls

### Changed

- Improve Quick Sort setup, destination editing, panel visibility, and folder-source guidance
- Improve stability when changing folders and restoring the previously selected image

### Fixed

- Fix malformed image-extension repair and unnecessary OpenGL video fallback
## [1.4.12] - 2026-08-11

### Added

- Keep the text cursor in place while editing saved image descriptions
- Create reviewable crops that avoid selected markings
- Apply effects directly from individual markings or across chosen marking types
- Avoid crop HUD crashes during image and scene refreshes
- Fall back safely when native OpenGL initialization fails
- Show MPV as the recommended video playback option

### Changed

- Improve caption editing, marking tools, and graphics reliability
## [1.4.11] - 2026-08-09

### Added

- Expand marking, cropping, and undo tools
- Crop marked images individually or across the loaded folder
- Apply blur, fill, noise, or inpainting directly to Exclude markings
- Use lazy-loaded MI-GAN as the default high-quality inpainting option
- Undo marking movement, image effects, metadata edits, and selections consistently
- Cycle marking types with matching colors and sensible generated labels
- See automatic markings immediately without reloading the folder
- Use per-image placeholders in caption system prompts and prompts

### Changed

- Improve startup responsiveness and paginated selection reliability
## [1.4.10] - 2026-08-03

### Added

- Prevent crashes while dragging media to external applications
- Prevent limited folder views from crashing when new files are discovered
- Keep thumbnails, masonry layout, and background enrichment synchronized after refreshes
- Preserve existing drag, pagination, and automatic validation behavior

### Changed

- Improve stability during dragging and background folder refreshes
## [1.4.9] - 2026-08-01

### Added

- Make very large image selections safe to process
- Preserve large selections when navigating or adjusting individual selected images
- Process Selected, Filtered, and All scopes consistently in pipelines and exports
- Avoid silently applying loaded-only tools to just the visible page

### Fixed

- Fix Invert Selection for paginated folders containing hundreds of thousands or millions of images
- Improve selection guidance and regression coverage for large datasets
## [1.4.8] - 2026-08-01

### Added

- Select All and Invert Selection now cover the complete filtered dataset, including images not currently loaded as thumbnails
- Auto-Captioner and Auto-Markings can process those selections in stable database-backed batches
- The image footer shows useful multi-selection totals without cluttering single-image navigation
- Large paginated caption runs no longer scan every caption file before model startup

### Changed

- Improve large-dataset batch selection
## [1.4.7] - 2026-07-26

### Added

- Add Camie Tagger v2 auto-tagging
- Select Camie Tagger v2 from Auto-Captioner with its recommended threshold
- Download pinned ONNX assets on first use, including frozen builds
- Choose CPU or a specific GPU and unload cached tagger sessions

### Changed

- Improve lazy model startup and caption-console reliability
## [1.4.6] - 2026-07-24

### Added

- Make the volume popup clearer over both bright and dark videos
- Allow one continuous press-and-hold gesture to adjust volume
- Start volume changes only after the pointer enters the slider track

### Changed

- Improve video playback and volume controls

### Fixed

- Fix intermittent play and pause button clicks
## [1.4.5] - 2026-07-23

### Added

- Stop limited image sets from scrolling beyond their final image
- Make Home, End, index jumps, and scrollbar dragging work reliably in one-page and multi-page limited folders
- Prevent empty-tail scrolling from jumping back to the first image

### Changed

- Improve pagination stability and limited-folder navigation

### Fixed

- Fix a crash during asynchronous initial page completion
## [1.4.4] - 2026-07-23

### Added

- Keep the interface responsive while the first paginated media page loads
- Prevent startup sort, filter, and selection restoration from reintroducing synchronous page work
- Simplify the red loading strip by hiding its title during activity

### Changed

- Improve startup responsiveness and file-operation reliability

### Fixed

- Fix delete and move operations before the lazy video player has been opened

### Removed

- Eliminate multi-GPU OpenGL initialization stalls while retaining accelerated image rendering and MPV playback
## [1.4.3] - 2026-07-18

### Added

- Preserve responsive Auto-Markings categories and reuse models across repeated pipeline runs

### Changed

- Improve startup and interactive responsiveness
- Improve startup by loading optional features only when needed
- Improve large indexed folders, masonry layouts, thumbnails, and repeated skin menus

### Fixed

- Introduce performance architecture documentation and focused regression coverage
- Fix image deletion before video controls have been initialized
## [Unreleased]

### Added

- Add regression coverage for lazy startup dependencies, deferred video components, masonry layout behavior, thumbnail task bookkeeping, and skin-catalog caching
- Add a technical performance guide documenting the optimized boundaries, measured results, tradeoffs, and release checklist
- Add a file-signature-aware Auto-Markings class metadata cache and a shared in-session model runtime cache

### Changed

- Reduce normal GUI startup work by deferring machine-learning frameworks, Hugging Face cache discovery, optional video backends, media metadata libraries, command-only dialogs, hidden workflow widgets, and secondary-window modules until their features are used
- Restore cached large folders from the first page immediately, warm later pages in the background, and avoid materializing every indexed path when an unchanged directory signature is sufficient
- Speed up large masonry layouts, thumbnail cache lookups, cached-thumbnail assignment, and repeated video-skin menu construction
- Create the main video player and controls on the first video instead of during image-only startup, and defer OpenCV until an exact-frame or deep-validation fallback needs it
- Share and lazily create spell-check dictionaries, and load grammar-checking support only when grammar checking is invoked
- Populate previously inspected YOLO categories automatically without panel interaction or model loading, and reuse unchanged model runtimes across Auto-Markings and repeated pipeline runs

### Fixed

- Prevent fast thumbnail completions from leaving stale futures or an older task from removing a newer task for the same row
- Preserve lazy caption-model resolution without circular runtime imports
- Stop startup restoration and repeated category reads from constructing duplicate Auto-Markings ONNX sessions; prepare the saved model asynchronously on the first genuine panel interaction
- Allow image deletion before the lazy video player has been constructed

## [1.4.2] - 2026-07-08

### Added

- Roll up the latest TagGUI improvements
- Alt-drag from the image list now sends every selected file to external apps instead of only the clicked image
- Documentation, launcher, packaging, and bundled assets are refreshed for the current release
- The current batch of UI, workflow, captioning, startup, and playback improvements is now published together
## [1.4.1] - 2026-07-03

### Added

- Add pipelines, Ideogram workflow improvements, and ONNX GPU setup
- Add the visual automation pipeline editor and pipeline runner for marking and caption workflows
- Add a dedicated Ideogram tagging workspace and refine right-side tool layouts
- Automatically use ONNX Runtime GPU when CUDA is available, with CPU fallback when it is not

### Changed

- Improve Ideogram 4 caption editing, JSON repair, region syncing, and tagging integration
- Improve auto-marking model handling, including safer ONNX import and better per-model class mapping
## [1.4.0] - 2026-06-26

### Added

- Add Ideogram 4 structured dataset captioning
- Create, import, edit, validate, and export Ideogram 4 JSON captions
- Edit object and text bounding boxes directly in the viewer with undo, copy, paste, deletion, reordering, and group resizing
- Use automatic color sampling, manual pixel picking, palette choices, and configurable overlay appearance
- Generate structured captions with local vision models or remote APIs, including optional LM Studio JSON-schema enforcement
- Search structured descriptions and palette colors with database-backed filters
- Add a dedicated Ideogram workflow guide and updated captioning, filtering, marking, shortcut, and limitation references

### Changed

- Improve marking selection, history restoration, browser state restoration, and viewer refresh reliability
## [1.3.18] - 2026-06-17

### Added

- Add startup flags for limited folder views, launch diagnostics, and Qt startup tuning
- Reduce white-window stalls during startup restore and background refresh recentering
- Keep background validation visible while it runs without making the app blocking again
- Add documentation for the new startup flags in the documentation hub

### Changed

- Improve startup behavior for large folders
- Open large folders faster by letting cached paginated data appear before validation catches up
## [1.3.17] - 2026-06-13

### Added

- TagGUI now stores its own metadata in *.taggui.json so sibling workflow JSON files are no longer overwritten
- Legacy TagGUI JSON sidecars still load, preserving compatibility with existing folders
- Ctrl+Alt+drag can send a sibling workflow JSON to other apps when present, while Alt+drag still sends the media file
- The image thumbnail right-click menu now includes Refresh New Media for the owning browser
- Documentation now covers the new drag behavior and folder launch guidance

### Changed

- Protect external workflow JSON sidecars and improve refresh access
## [1.3.16] - 2026-06-12

### Added

- Add folder launch and file-manager integration
- You can launch TagGUI directly into a folder or media path
- Startup restore now keeps separate session state per launched folder
- Windows Explorer can now open folders in the current TagGUI window or a new one
- Explicit folder launches no longer reopen Browser 2 unintentionally
- Help now includes file-manager integration controls for this portable copy
## [1.3.15] - 2026-06-08

### Added

- Add a settings slider so held floating viewers can be made less visible or fully transparent
- Keep the H shortcut and middle-click hold behavior unchanged while making the shade configurable

### Changed

- Improve floating-viewer hold mode transparency controls
- Update the floating viewers guide to describe the new setting
## [1.3.14] - 2026-06-05

### Added

- The image list scrollbar track now blends with the surrounding edge without the stray border line
- Toolbar rows remain visually separated, but with a darker divider tone
- The image list footer controls and collapse strip remain available as before

### Changed

- Improve image list chrome and toolbar separation
## [1.3.13] - 2026-06-05

### Added

- Refresh New Media now works for the browser you last activated
- The menu label now reflects Browser 1 or Browser 2
- Large-folder validation no longer gets stuck behind repair-artifact scanning
- Secondary browser refreshes now restore list state more reliably

### Changed

- Improve Browser 2 refresh behavior and folder validation stability
## [1.3.12] - 2026-06-04

### Added

- Rating and love actions now follow the active split or floating viewer correctly
- Files with wrong extensions, such as AVIF images mislabeled as JPG, now recover more reliably
- Repaired media no longer pollutes the library with duplicate helper files
- Renamed repaired files now stay visible in the image list and filters

### Changed

- Improve multi-browser actions and AVIF recovery

### Removed

- Delete-marked actions now work consistently across both browser panes
## [1.3.11] - 2026-06-02

### Added

- Re-clicking the same image across split browsers now refreshes the expected viewer
- Rating and love actions now follow the last clicked floating viewer instead of the underlying browser selection
- Reaction animations now appear on the viewer you actually interacted with

### Changed

- Improve split browser and floating viewer reaction handling
- Thumbnail badges update immediately after rating and reaction changes in split browser flows
## [1.3.10] - 2026-05-23

### Added

- preview now reflects real review badge labels, colors, and appearance settings live
- new compact sample area shows review, reaction, and star overlays together

### Changed

- Improve badge preview clarity in Settings

### Removed

- remove redundant explanatory text to free space in the Badges settings tab
## [1.3.9] - 2026-05-22

### Added

- Expand thumbnail badge customization
- add multiple style families for review badges and love/bomb badges on thumbnails
- preview badge styles live in Settings before applying them to real thumbnails
- make Halo Tag 3★ the default star badge style for new and fallback settings
## [1.3.8] - 2026-05-22

### Added

- Add configurable star badge styles for thumbnails
- Thumbnail star ratings now support multiple visual styles and live placement controls
- Settings now include an inline preview so badge changes can be compared without closing the dialog

### Changed

- Halo and glass star badges were refined to look tighter and align better on real thumbnails
## [1.3.7] - 2026-05-22

### Added

- Show love and bomb badges directly on thumbnails
- Loved and bombed media now display compact badges on their thumbnails
- Reaction badges appear immediately after toggling without needing to click another item
- Thumbnail reaction feedback now stays in sync in both list and masonry browsing
## [1.3.6] - 2026-05-22

### Added

- Compare feedback now starts more reliably for main and floating viewers
- Open floating windows can be arranged in masonry layouts
- Reloading after new media appears now keeps focus on the previously selected image or video instead of drifting or jumping to index zero

### Changed

- Improve masonry browsing stability and refresh restore behavior
- Better masonry wall layout control handling during active browsing
## [1.3.5] - 2026-05-22

### Added

- Arrange existing floating windows as a Masonry Wall
- Control masonry spacing, alignment, and rearrange order
- Toggle Masonry Wall controls live from the right-click menu
- Keep selection-opened walls review-ready while rearranged walls start clean

### Changed

- Improve masonry wall workspace controls

### Removed

- Improve compare-drop feedback timing and floating resize behavior
## [1.3.4] - 2026-05-21

### Added

- Add a manual current-folder scan for already-loaded folders
- Keep Settings responsive while large folders are scanned
- Show progress, cancellation, repaired totals, skipped cached files, and rename failures
- Organize Advanced settings into clearer sections
- Add repaired images to the current image list without clearing folder caches

### Changed

- Improve extensionless image repair workflow
## [1.3.3] - 2026-05-21

### Added

- Add an advanced option to repair extensionless image files during folder scans
- Detect common image formats such as JPEG, PNG, GIF, WebP, BMP, TIFF, and JPEG XL
- Avoid repeated work for unchanged extensionless non-images or files that could not be renamed
- Show a concise total of repaired files instead of logging each rename

### Changed

- Improve large-folder repair and diagnostics

### Fixed

- Improve drag crash diagnostics for troubleshooting
## [1.3.2] - 2026-04-25

### Added

- Add a shared speed control for masonry wall videos
- Keep wall videos participating in the next cycle after pause or timeline scrub
- Add compact wall-wide pause and frame-step controls with clickable speed reset

### Changed

- Improve masonry wall video controls

### Fixed

- Fix Browser 2 reopening unexpectedly on startup after it was closed
- Fix slow wall playback restarting too early at reduced speeds
## [1.3.1] - 2026-04-25

### Added

- Two-browser workflow and detached browser routing
- Stabilize the secondary browser layout and snapping behavior
- Preserve browser placement across workspace changes and startup restore
- Keep browser selection driving the anchored main viewer instead of spawned snapshots

### Fixed

- Fix detached browser click, drag-spawn, and compare routing so floating docks still resolve the real main window
## [1.3.0] - 2026-04-25

### Added

- Two-browser workspace and splitter coordination
- Add and stabilize the secondary image browser
- Preserve split placement across workspace changes and startup restore
- Keep masonry snapping working correctly with the secondary browser

### Fixed

- Fix splitter snapping so the browser layouts stay independent
## [1.2.8] - 2026-04-17

### Added

- Add a compact hold-to-adjust volume slider with saved volume and mute state
- Make compare looping honor in and out markers more reliably, including after resync
- Keep compare controls near the same saved position used by the main viewer

### Changed

- Improve video compare controls and volume UX

### Fixed

- Fix compare fallback bottom controls so they behave like shared compare controls instead of flickering per video
- Fix stuck play and pause feedback when double-clicking the compare scrub zone
## [1.2.7] - 2026-04-17

### Added

- Keep diagnostic logs bounded so long sessions do not accumulate excessive log data

### Changed

- Improve folder-load stability and runtime diagnostics
- Reduce repeated sidecar JSON parsing to improve reload and pagination responsiveness

### Fixed

- Fix a folder-load crash caused by concurrent background database work
## [1.2.6] - 2026-04-17

### Added

- Press Escape to cancel a thumbnail drag before it opens a floating viewer or masonry wall
- Make dense multi-viewer layouts more reliable, especially with compact classic-style controls

### Changed

- Improve floating video controls and drag cancellation
- Improve recovery when floating viewers keep moving or resizing after mouse release

### Fixed

- Fix small floating video players sometimes ignoring play or stop clicks
## [1.2.5] - 2026-04-16

### Added

- Keep masonry wall sync stable when removing one video
- keep remaining wall videos playing on their current cycle after close/pause/stop
- preserve existing non-wall floating sync behavior

### Removed

- remove one wall viewer from active sync without restarting survivors
## [1.2.4] - 2026-04-16

### Added

- Video compare now keeps non-dominant clips audible instead of hard-switching all audio to a single source
- Right-click compare windows to switch between ambient mixed audio and dominant-only audio
- Ambient mixed audio is now the default for new compare windows

### Changed

- Improve video compare audio behavior
## [1.2.3] - 2026-04-16

### Added

- Stop the hidden main viewer from auto-playing videos in full masonry workspace
- Keep masonry wall sync scoped to the wall instead of pulling in the background viewer
- Preserve normal sync behavior for regular floating viewers when the main viewer is visible

### Fixed

- Fix hidden main-viewer background playback
## [1.2.2] - 2026-04-16

### Added

- Add Ctrl-click filtering for review badges
- Ctrl-click review toolbar badges to add matching filters to the image list
- Keep normal click behavior for applying or removing review badges
- Make review badge filtering match the existing rating and reaction toolbar workflow
## [1.2.1] - 2026-04-16

### Added

- Make review badge changes from wall interactions appear in the image list immediately
- Smooth out the masonry review workflow with more reliable first-item behavior

### Fixed

- Fix first-item masonry wall load and review repaint timing
- Fix the first selected image or video opening black in the masonry review wall
## [1.2.0] - 2026-04-16

### Added

- Add masonry review wall and review badges
- Open a multi-selection as a masonry wall of floating viewers for fast comparison
- Auto-sync and auto-play grouped videos in the review wall
- Add persistent review badges that show in the wall, toolbar, and image list
- Let you customize badge symbols, colors, tooltips, shortcuts, and appearance in Settings
- Add clear selected and clear current folder actions for review badges
- Add documentation for the masonry review wall and badge workflow

### Changed

- Improve wall startup, bulk close responsiveness, and settings dialog sizing
## [1.1.4] - 2026-04-14

### Added

- Add a global mass tag deletion workflow for large cleanup passes
- Let auto-captioning downloads be canceled before a model finishes downloading
- Show which caption models are already cached locally in the selector

### Changed

- Improve batch tag cleanup and caption model handling
- Improve auto-captioner behavior when switching between downloaded models
## [1.1.3] - 2026-04-14

### Added

- Add dataset-wide tag deletion tools
- You can now purge all tags from a dataset with a stronger confirmation flow
- Right-clicking no longer accidentally applies tag filters during bulk tag management

### Changed

- Large deletions use faster paginated database paths and update the layout immediately

### Removed

- The All Tags view now supports select-all and delete-selected actions for bulk cleanup
## [1.1.2] - 2026-04-14

### Added

- Auto-captioning now shows live progress, elapsed time, speed, and ETA in the panel
- The console now preserves raw or partial model output when captioning finishes or fails
- Unloading caption models frees VRAM more aggressively and reports memory cleanup in the console
- The compact auto-captioner console can collapse from its label, and video-only options stay hidden for models like JoyCaption

### Changed

- Improve auto-captioner feedback and compact layout
## [1.1.1] - 2026-04-13

### Added

- Clarify which models support full video captions instead of single-frame captions
- Keep the manual cu128 override path available when auto-detection still needs help

### Changed

- Improve captioning guidance and Windows GPU setup
- Improve Windows Torch detection when NVIDIA drivers are installed but nvidia-smi is not on PATH
## [1.1.0] - 2026-04-10

### Added

- Add Gemma 4 local captioning and model unload controls
- Add support for the Gemma 4 multimodal model family in auto-captioning
- Enable Gemma image and native video captioning from the model picker
- Let Max video frames use 0 as automatic backend-controlled sampling
- Add a compact unload control beside the model selector for switching local models
## [1.0.55] - 2026-04-09

### Added

- Clicking an image now rereads its sidecar without resetting the masonry layout
- External caption edits still appear when the image is selected
- Passive sidecar sync no longer causes paginated page reload churn

### Fixed

- Fix masonry churn when sidecar tags resync on click
## [1.0.54] - 2026-04-09

### Added

- Polish All Tags panel and captioning workspace defaults
- Add Ctrl+wheel zooming for the All Tags list while keeping the count column readable
- Refine the contextual clear-filter action so it takes less panel space
- Make the Auto Captioning workspace open with a more balanced split between Image Tags and Auto-Captioner

### Fixed

- Fix repeated sort selection so it toggles ascending and descending correctly
## [1.0.53] - 2026-04-09

### Added

- Refine captioning and tag panel UX
- Add a more compact All Tags panel layout with cleaner controls and count display
- Add Ctrl+wheel zooming for the All Tags list so text can be resized live
- Show filtered versus total tag counts only when they differ
- Make Clear Image List Filter contextual instead of always taking panel space

### Fixed

- Improve startup crash logging so failures are easier to diagnose
- Fix app shutdown so the window and terminal close cleanly after saving layout and selection
## [1.0.52] - 2026-04-09

### Added

- Add a cleaner compact auto-captioner layout while keeping the classic layout available
- Add reset defaults for advanced caption generation settings
- Make toolbar toggles easier to use from the View menu without it closing after every click
- Clean up Auto-Captioner and Toolbars menu organization

### Changed

- Improve auto-captioner compact mode and view menu organization
- Improve compact panel spacing, resizing, prompt editing, and advanced settings usability
## [1.0.51] - 2026-04-08

### Added

- Long descriptive entries now render on a single line instead of expanding the row height
- Tag editing, filtering, and counts continue to use the original tag value

### Fixed

- Fix oversized rows in the All Tags panel
## [1.0.50] - 2026-04-08

### Added

- UI: Added 'huihui-ai/Huihui-Qwen3.5-9B-abliterated' to the model suggestion dropdown.

### Changed

- FEATURE: Added 'Disable reasoning' checkbox for Qwen models (enabled by default) for 2-5x faster captioning.
## [1.0.49] - 2026-04-06

### Added

- DEPS: Updated and pinned stable dependency stack (Transformers 5.5, bitsandbytes 0.49, qwen-vl-utils 0.0.14).

### Fixed

- FIX: Resolved 'AttributeError' in Video Player when switching videos during active auto-captioning.
- FIX: Patched Qwen-VL image captioning to handle strict 'fps' validation in newer transformers versions.
## [1.0.48] - 2026-04-06

### Added

- Enable Native Video Captioning through Qwen3.5-VL
- Integrated full support for Qwen2.5-VL and Qwen3.5-VL models
- Added native video understanding that analyzes multiple frames across duration
- New System Prompt field in the Auto-Captioner sidebar for granular control
- Automatic Reasoning Stripping: Internal thoughts are now cleanly removed from metadata
- Advanced settings now support beams, repetition penalty, and length penalty

### Fixed

- Increased default Max output tokens and added explicit error on truncation
## [1.0.47] - 2026-04-05

### Added

- Remote API Improvements and Workspace Adjustments
- Improved the Remote API 'Endpoint' field by converting it into a dropdown with sane, pre-verified OpenAI-compatible suggestions (LM Studio, Ollama, Google AI, Groq, etc)
- The Remote API endpoint and model name fields now remember their history
- Updated the 'Auto Captioning' workspace layout specifically so that 'Image Tags' and 'Auto Captioner' panels sit on top of each other (split vertically) instead of behind tabs, allowing them to be used at the same time
## [1.0.46] - 2026-04-05

### Added

- Obfuscate API Key in UI
- The API Key field in the Remote model settings now masks input to prevent exposing credentials during screencasts or screen sharing
## [1.0.45] - 2026-04-04

### Added

- The default Remote API model name suggestion is now 'gemini-3-flash-preview', which has been confirmed to work well with the current Google Gemini endpoint

### Changed

- Update default Remote API model
## [1.0.44] - 2026-04-04

### Added

- Add Max output tokens control for Remote API captioning
- New 'Max output tokens' field appears in the Remote model settings panel
- Default is 8192 (enough for detailed captions without truncating)
- Adjustable from 100 to 200,000 to accommodate different API providers
- Improved default prompt to discourage verbose markdown output from models like Gemini
## [1.0.43] - 2026-04-04

### Added

- Add OpenAI-compatible remote API captioning
- Use any OpenAI-compatible vision API for captions (local or cloud)
- Works with LM Studio, Ollama, OpenAI, Google Gemini, Groq, etc.
- Configure endpoint URL, API key, and model name directly in the Auto-Captioner panel
- Remote settings (endpoint, key, model name) shown only when Remote is selected
- Irrelevant local settings (Device, 4-bit, Advanced) hidden for Remote mode
- Errors are shown in the console and never written as captions to images
- Safety-blocked or empty responses are skipped cleanly with a console message
## [1.0.42] - 2026-04-03

### Changed

- Improve Python 3.13 installation reliability
- Improve compatibility with newer Python environments

### Fixed

- Fix Windows installs failing while setting up sentencepiece
## [1.0.41] - 2026-04-03

### Added

- Add shortcut-based tag filter composition
- Click a tag in All Tags to replace the current image filter
- Ctrl/Cmd+click a tag to add it with AND
- Alt+click a tag to add it with OR
- Filtering and shortcuts docs now describe the new behavior
## [1.0.40] - 2026-04-03

### Added

- Opening a paginated folder now repairs loaded items first and continues small background sync work without full rescans
- Clicking an item or running bulk tag operations now refreshes stale DB tag rows more reliably

### Changed

- Improve sidecar tag sync reliability

### Fixed

- Fix cases where All Tags, tag filters, and search/replace could show stale tag values after sidecar edits
## [1.0.39] - 2026-04-02

### Added

- Different random seeds now produce different image orders in DB-backed paginated views
- Reusing a saved random seed now restores the expected order instead of silently reusing the same list
- Old cached random-order ranks are rebuilt automatically under the corrected logic

### Fixed

- Fix random sort seed replay in paginated folders
## [1.0.38] - 2026-04-02

### Added

- Cold-cache paginated folders recover masonry layouts more reliably after fresh loads
- Random sort now shows its active seed directly in the dropdown
- Right-click the Random sort control to copy, reuse, or enter a seed and restore a prior order
- Saved folder view preferences now keep the random seed with the Random sort mode

### Changed

- Improve masonry recovery and random sort replay
## [1.0.37] - 2026-04-02

### Added

- Keep masonry updating correctly as large thumbnails arrive instead of leaving random items stuck with placeholder sizing

### Changed

- Improve masonry recovery after clearing cache
- Improve cold-cache behavior on small folders where dimensions and thumbnails load progressively

### Fixed

- Fix paginated folders that could reopen with stale placeholder dimensions after a cache clear
## [1.0.36] - 2026-03-27

### Added

- Keep real image dimensions after sorting paginated results by Created
- Prevent masonry from falling back to placeholder aspect ratios after reloads

### Fixed

- Fix masonry placeholders returning after sort
- Fix the click crash triggered by virtual-list selection handling
## [1.0.35] - 2026-03-24

### Added

- Reduce masonry surprise recentering and clean up the top menu strip
- Clicking a visible masonry item after closing a spawned viewer no longer recenters the viewport unexpectedly
- The title bar now shows subfolder context for the selected media item
- The top menu strip should stay visually closer to its previous height

### Removed

- The red delete-marked button is back next to the menu items instead of appearing after the reaction controls on the far right
## [1.0.34] - 2026-03-24

### Added

- Reduce stale masonry recentering and show subfolder context in the title bar
- Clicking another visible masonry item after closing a spawned viewer no longer recenters the viewport unexpectedly
- The title bar now shows the selected file inside its collection subfolders, not just the root folder and filename
- It is easier to tell which nested set or collection a media item belongs to while browsing
## [1.0.33] - 2026-03-24

### Added

- Clean up image list controls and reduce masonry viewport jumps
- Simplify the image list header with a cleaner single-row layout and media scope tabs
- Keep reactions available on the menu row or on the main viewer overlay without the finicky detach behavior
- Clicking a partially visible masonry tile no longer forces the viewport to move just to fully reveal it
- Next and previous style navigation still reveals items when needed

### Removed

- Remove the old selection toggle from the image list controls
## [1.0.32] - 2026-03-23

### Added

- Clean up the image-list header
- Put filter, sort, and media scope on one cleaner header row
- Replace the media filter dropdown with clearer All, Images, and Videos tabs
- Use a more discreet tab style so the panel draws less attention

### Removed

- Remove the confusing selection toggle from the Images panel
## [1.0.31] - 2026-03-23

### Added

- Jumped items now stay anchored more consistently while nearby pages load and enrich
- Startup restore lands more smoothly and avoids long UI freezes
- Page dragging, typed jumps, and sort restores behave more predictably
- Splitter snapping works again after using the thumbnail zoom buttons

### Changed

- Improve deep jumps and masonry stability
- Deep page and startup jumps are much faster and more reliable on very large datasets
## [1.0.30] - 2026-03-21

### Added

- Love, bomb, and star state now survive DB rebuilds through sidecar metadata
- Love / Rate / Bomb sorting is more reliable after folder reloads and masonry repair
- Keyboard and control-based media navigation stay in sync with reaction state
- Scrub-zone play/pause uses the same persistent toggle as the main player controls

### Changed

- Improve curator resilience and navigation stability
## [1.0.29] - 2026-03-21

### Added

- Add contextual left and right seek zones with hover, click, hold, and wheel interactions
- Add a bottom scrub overlay for direct seek, drag scrubbing, and temporary speed control
- Keep contextual controls hidden while the normal video controls are visible

### Changed

- Improve video seeking and scrubbing interactions
- Improve consistency between contextual seek actions and the video control bar

### Fixed

- Fix overlay visibility during reverse playback and improve spawned viewer control behavior
## [1.0.28] - 2026-03-21

### Added

- Main viewer video controls now support always shown, auto-hide, or always hidden modes
- Videos now support left/right seek zones with hover feedback and accumulated click-to-seek behavior

### Changed

- Improve video controls and masonry interaction polish
- Masonry thumbnail zooming behaves more consistently and keeps the selected item centered better
## [1.0.27] - 2026-03-20

### Added

- Screenshot current video frames now appear almost instantly
- Duplicates sort more like newly created files in recent-first views

### Changed

- Duplicate media now shows up much faster in the current folder

### Removed

- Speed up duplicate, screenshot, and delete workflows
- Delete selected and Delete Marked now remove items without a full folder refresh
## [1.0.26] - 2026-03-20

### Added

- Page jumps, exact image jumps, and Home/End navigation are more stable in full masonry mode
- Double-click now spawns a floating viewer by default, with a setting to switch back to the system default app
- Auto-spawned viewers stay inside the current monitor on double-click, while drag-spawn still respects the release position
- Reaction feedback now appears reliably on video thumbnails in full masonry when the main viewer is hidden
- Batch rating and mixed reaction states are handled more cleanly

### Changed

- Improve masonry jumps, spawned viewers, and reaction feedback
- Opening media in the system default app behaves better on Windows
## [1.0.25] - 2026-03-19

### Added

- Refine reaction feedback and footer layout
- restore the bottom-left folder image count in the image list footer
- smooth the bomb burst timing, glow, and off-state readability
- make the love-off state animate as a visible crack through the heart

### Changed

- improve heart and bomb keyboard reaction overlays so feedback is clearer
## [1.0.24] - 2026-03-19

### Added

- The image list can now be resized much narrower without losing the media-type filter
- Masonry view can collapse down to single-column layouts more reliably
- Love, bomb, and star rating shortcuts now show on-screen feedback even when reaction controls are hidden
- Bomb feedback uses a restrained burst animation, while love and stars get softer visual confirmation
- When the main viewer is hidden, reaction feedback now appears on the current thumbnail instead

### Changed

- Improve narrow masonry layouts and reaction feedback
## [1.0.23] - 2026-03-19

### Added

- Harden crop persistence during image switches
- Cropped areas now stick more reliably when switching images and coming back
- Reduce stale Qt callback errors from late marking release events

### Fixed

- Fix a release-time crop save path that could fail during fast image changes
## [1.0.22] - 2026-03-18

### Added

- Add detachable reaction controls overlay
- Stars, love, and bomb can now live in a separate hover cluster on the main viewer
- The reaction cluster can be attached to the viewer or returned to the toolbar like the main controls
- Narrow windows now avoid overlay conflicts by revealing the hovered cluster instead of overlapping toolbars
## [1.0.21] - 2026-03-18

### Added

- Long recent-folder paths now stay easier to scan in the File menu
- The last folder stands out more clearly without breaking the path layout
- Hovered recent-folder rows are easier to read on dark themes

### Changed

- Improve recent folders menu readability
## [1.0.20] - 2026-03-18

### Added

- Reuse an existing Windows Explorer window for the same folder when revealing media
- Add Alt-drag to send the real file to other apps instead of spawning a floating viewer
- Add Alt-double-click to reveal media in Windows Explorer
- Automatically reinstall normal dependencies when requirements.txt changes
- Document the new launcher and shortcut behavior

### Changed

- Improve Explorer integration and launcher dependency refresh
## [1.0.19] - 2026-03-18

### Added

- Add reaction shortcuts and reaction filter gestures
- love and bomb can now be toggled with L and B when focus is not in a text field
- Ctrl+click on the love or bomb button now applies the matching filter like the star control

### Changed

- Update the rating and reaction tooltips to show the new shortcut and filter behavior
## [1.0.18] - 2026-03-18

### Added

- paginated folders can pick up newly discovered media without requiring a full reload

### Changed

- Improve paginated refresh and batch context actions

### Fixed

- right-clicking a selected thumbnail no longer collapses an existing multi-selection before batch actions
## [1.0.17] - 2026-03-12

### Added

- Refine compare drag reset timing
- Large cursor movement no longer resets compare loading while the target is still blue
- Reset behavior still applies after the target reaches the green ready state
- Compare drag feedback is more stable for thumbnails and floating viewers
## [1.0.16] - 2026-03-12

### Added

- Opening thumbnails now requires a left-button double-click
- Compare hover activation resets after large cursor movement
- Crop guides stay visible during resize and no longer render red triangle artifacts

### Changed

- Improve compare and marking stability

### Fixed

- Marker dragging is more responsive and avoids crash-prone state
## [1.0.15] - 2026-03-12

### Added

- Add thumbnail size minus/plus controls to the image-list footer
- Allow direct thumbnail size entry by clicking the px readout
- Footer thumbnail size changes no longer resize the image-list panel width

### Changed

- Improve image-list thumbnail size controls
- Thumbnail size changes now update masonry immediately without requiring scroll
- Selected-image landing cues and anchoring behave better during thumbnail size changes
## [1.0.14] - 2026-03-12

### Added

- Batch video captioning no longer reuses the first loaded video's frame for other selections
- Single selected videos still caption the frame currently shown in the viewer
- Batch captioning now uses each video's saved loop start when available, otherwise frame 0
- Saved crop regions continue to apply during video captioning

### Fixed

- Fix video captioning frame selection
## [1.0.13] - 2026-03-12

### Added

- Spawned viewers no longer stay black after hold/unhold
- Frozen floating viewers behave like passthrough overlays again
- The H shortcut works again for floating hold mode
- Hold mode keeps the familiar grayed-out visual without breaking spawned images

### Fixed

- Fix floating viewer hold mode regressions
## [1.0.12] - 2026-03-11

### Added

- Shift-resizing spawned viewers now keeps manual zoom focused on the same image detail while resizing the window
- Floating viewer corners now show a clearer animated aspect-lock cue when using Shift
- Masonry resize and splitter changes now guide the eye to the selected image's new position
- Small selected-image position changes in masonry now still get a visible tracking cue

### Changed

- Improve resize guidance and masonry tracking
## [1.0.11] - 2026-03-11

### Added

- Keep undo and redo support for these actions while avoiding unnecessary whole-model work
- Preserve the existing save behavior after the UI updates

### Changed

- Improve rating and reaction responsiveness
- Make heart, bomb, and star interactions update immediately in the viewer toolbar

### Removed

- Remove long pauses caused by reaction and rating changes blocking the UI thread
## [1.0.10] - 2026-03-11

### Added

- Reduce aliasing and shimmer when shrinking images in the main viewer
- Make zoomed-out images look closer to thumbnail quality
- Keep panning responsive by preserving the existing fast-pan fallback
- Avoid changing video rendering behavior

### Changed

- Improve zoomed-out still-image quality
## [1.0.9] - 2026-03-11

### Added

- keep a longer recent-folder history without making the File menu overly tall
- show recent folders in a compact scrollable list

### Changed

- Improve recent folders history

### Removed

- allow removing one recent folder at a time with Delete or the inline close button
- refine the recent-folder remove control styling
## [1.0.8] - 2026-03-11

### Added

- allow dragging folders from the file manager into the app to open them
- allow dragging supported image or video files into the app to open their folder and select the dropped file
- make external drops work across the main window, image list, and main viewer

### Removed

- Add drag-and-drop folder loading
## [1.0.7] - 2026-03-11

### Added

- Add main-viewer fullscreen mode
- add fullscreen for images and videos in the main viewer with F to toggle and Esc to exit
- keep previous and next media controls available in the viewer overlay and fullscreen mode
- support mouse back and forward buttons for media navigation across the app
- document the new fullscreen workflow, shortcuts, and floating-viewer behavior
## [1.0.6] - 2026-03-11

### Added

- Reduce black-frame flashes when scrubbing paused videos, including zoomed views
- Make paused timeline scrubbing smoother even before a clip has been played once
- Prevent paused seek interactions from leaking stale frames across video switches

### Changed

- Improve paused video scrubbing and masonry thumbnail paint stability
- Improve first paint reliability in paginated masonry so thumbnails replace placeholders sooner
## [1.0.5] - 2026-03-11

### Added

- Add a hover controls strip for the main viewer
- Let the controls switch between main-viewer overlay and toolbar fallback

### Changed

- Improve main viewer controls layout
- Improve hover stability and behavior on high-DPI displays
## [1.0.4] - 2026-03-10

### Added

- Hold Shift while resizing a spawned viewer to keep its aspect ratio
- Floating viewer docs and shortcuts now mention the new resize modifier

### Changed

- Improve floating viewer resizing
## [1.0.3] - 2026-03-10

### Added

- Release 1.0.3
- Toolbar groups remain movable and user-driven
- Reset actions restore the default toolbar and window layout
- Default toolbar packing is cleaner, with rating controls aligned to the right
## [1.0.2] - 2026-03-10

### Added

- Find and replace now persists correctly for paginated folders
- Undo and redo restore paginated bulk tag edits more reliably
- Batch reorder actions now ask for confirmation before running

### Fixed

- Fix paginated bulk tag editing

### Removed

- Remove duplicate tags and remove empty tags now handle sidecar captions correctly
## [1.0.1] - 2026-03-09

### Added

- Refine README support layout
- Move the large Ko-fi support button to the Support section at the end of the README
- Keep the compact donation badge visible in the top badge row
- Publish this patch through the new automated TagGUI version bump workflow
## [1.0.0] - 2026-03-09

### Added

- Establish the first TagGUI Video 1M semantic-version baseline
- Add an automated version bump script that updates the changelog and README
- Expose TagGUI release metadata from a single canonical version module
