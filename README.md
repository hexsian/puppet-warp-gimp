# Puppet Warp (ARAP) for GIMP 3

A non-destructive **puppet warp** filter for GIMP 3. Drop pins on a layer, drag them, and the image deforms *as rigidly as possible* (ARAP: as-rigid-as-possible deformation) with selectable **deformation modes** including an **Adaptive Hybrid ARAP** solver. Pins rotate, scale, taper, and carry a **depth** value so you can decide which part of the image overlaps in front when two regions cross. The warp lives as a regular GIMP layer filter, so you can close the dialog, keep editing, and reopen it later — nothing is baked in.

Equipped with an ultra-fast **C 1:1 Viewport Compositor**, hardware-accelerated **AVX2/FMA** routines, multi-level **Mipmap pyramids**, **Bicubic interpolation**, and alignment guides/snapping, the filter stays smooth and responsive (~60 FPS) even when working on large 4K/8K images with complex layer stacks.

## Features

### Warping, Deformation Modes & Rigidity
- **5 Deformation Modes** (`Mode` selector):
  - **Normal — Balanced**: Standard ARAP deformation balancing rigidity and flexibility (default)
  - **Rigid — Preserve**: Pure rigid local rotations with reinforced diagonal shear resistance and weighted multi-pass rotation smoothing across neighboring cells to keep straight structures intact
  - **Distort — Flexible**: Allows strong local scaling with relaxed diagonal shear stiffness for elastic stretching, squashing, and free-form distortion
  - **Organic**: Combines weighted rotation smoothing with nonlinear `tanh` scale saturation for natural, curved, tissue/cloth-like bends without mesh tearing
  - **Hybrid ARAP**: Adaptive solver that blends rigid ARAP on low-stress regions with similarity (ASAP) on high-stretch regions, preventing triangle pinching and collapse under extreme pulls
- Click to add pins, drag to deform; Shift snaps a drag to an axis
- Rotate and scale around any pin (orange ring: drag the dot to rotate, drag the body to scale; or Alt+wheel for rotate and Ctrl+wheel over a pin for scale, including smooth trackpad scrolling)
- Per-pin **taper** — how far a pin's influence reaches before it fades to the rest of the mesh (Ctrl+Alt+wheel, or the `T` field)
- Per-pin **depth** — when two warped regions overlap, higher depth draws in front (`[` / `]`, or the `D` field). See [Pin depth](#pin-depth)
- Custom pivot placement per pin (Ctrl+drag)
- **Pin Edge** keeps the outer mesh border at its rest position
- Adaptive stiffness mesh derived from the layer's alpha (compact `uint8` footprint): transparent areas stay soft, while artwork silhouettes stay firm

### Canvas & Preview
- **Resizable editor**: `Maximize` / `Restore` button (and the window's own maximize button); the view auto-fits whenever the window is maximized or restored
- **GIMP-style navigation**: wheel scrolls vertically, Shift+wheel scrolls horizontally, Ctrl+wheel zooms
- **1:1 C Viewport Compositor**: Renders background, active warp, and foreground directly at screen viewport resolution using multiple threads + AVX2 with watertight edge rasterization (no semi-transparent diagonal seam artifacts)
- **Mipmap Pyramid**: Automatically generates 1/2, 1/4, 1/8 downscaled textures for huge layers, eliminating zoom-out lag and pixel shimmering
- **Preview Opacity**: Real-time 0–100% opacity slider to align artwork against underlying layers without affecting final export
- **Layers Below & Layers Above**: Independently toggle and composite context layers:
  - *Off* (none)
  - *Nearest* (single visible layer immediately adjacent)
  - *Composite* (stack of all visible layers)
- **Mathematical Checkerboard**: Generated in zero-allocation RAM space
- **Mesh Overlay**: Display as Cells, Triangles, Both, or Off with custom line color, backed by cached Cairo paths
- **Extend Image**: Automatically grows the layer bounds (and its mask) if pixels are warped outside original edges

### Alignment & Guides
- **Snapping (`Snap`)**: Snaps pin movements to Guides, Alignment Grid, and smart axis alignments with other pins
- **Guides**: Automatically loads GIMP image guides (Cyan); allows creating, dragging, and deleting custom local guides (Magenta)
- **Alignment Grid**: Configurable pixel-grid overlay (`Step px`) independent of the ARAP deformation mesh

### Workflow, Comparison & Multi-Layer Export
- **Snapshots (`A`, `B`, `C`)**: Quick one-click state slots to save, restore, overwrite, or clear setup variations (including deformation mode, grid, and options)
- **`A⇄B⇄C` Compare & Cycle (`→` / `` ` ``)**: Non-destructively toggle or step sequentially through all saved variations (`Live → A → B → C → Live`) without losing unsaved work
- **`Export A-C` to New Layers**: Optionally export all saved snapshots (`A`, `B`, `C`) as separate, non-destructive layers above the active layer when applying (`OK`), each with its own editable Puppet Warp filter and `Extend Image` bounds
- **`Orig` Before/After (`\`)**: Instant visual comparison against the unwarped original layer
- **Apply & merge** option: after `OK`, merge the new filter into the layer instead of keeping it as an editable filter
- Full-state undo / redo inside the dialog (Ctrl+Z, Ctrl+Shift+Z / Ctrl+Y)
- Multi-select pins (Shift+click, Ctrl+A), nudge with arrow keys (Shift = 10 px)
- Save / load setups (pins, deformation mode, depth, taper, guides, options) as JSON **presets**
- Non-destructive & Locale-safe: Full parameter persistence via GEGL filter config; unaffected by system comma/period decimal settings

## Requirements

- GIMP 3.2 (Python plug-ins enabled, default)
- Windows x64 or Linux x86_64
- **NumPy is optional but strongly recommended.** Without it, alpha stiffness and vector bounding box optimizations fall back to slower pure-Python loops.

## Demo

https://github.com/user-attachments/assets/5bd12069-d2a2-4147-b73a-235c6677b966

## How to use

The filter appears in two menus:
- Filters ▸ Deform ▸ Puppet Warp (ARAP)…
- Tools ▸ Transform Tools ▸ Puppet Warp (ARAP)…

Isolate the part you want to warp onto **its own layer** first — puppet warp deforms the entire layer, so a clean cutout gives the cleanest result.

### Re-editing an existing Puppet Warp filter

Clicking a filter in the layer **`fx`** popover normally opens GIMP's generic GEGL dialog, which only shows the internal `State (read-only)` JSON parameter (GIMP 3 cannot launch a plug-in UI from the `fx` list). The plug-in works around this with a small **filter-dialog watcher** (enabled by default, see [Filter-dialog watcher](#filter-dialog-watcher)):

1. Click the Puppet Warp filter in the layer's `fx` list.
2. The generic dialog is hidden immediately and closed once the Puppet Warp window is up; your previous pins, mode and settings are reloaded.

This works with several images and layers open: the editor opens for the image of the tab you clicked in and for the layer whose `fx` entry you clicked, even if that layer is not the selected one (see [Filter-dialog watcher](#filter-dialog-watcher)).

Without the watcher re-edit the usual way: select the layer, run **Filters ▸ Deform ▸ Puppet Warp (ARAP)…** again (or assign a keyboard shortcut to `plug-in-puppet-warp` under *Edit ▸ Keyboard Shortcuts*). The plug-in reloads the pins and updates the active filter when you click **OK**.

### Filter-dialog watcher

How it works: the GEGL module (inside GIMP) listens for the generic filter dialog of this operation to appear (a GTK `map` hook, no polling), hides it and writes a trigger file that also contains the title of the image window the dialog belongs to. A small persistent Python process started with GIMP (`plug-in-puppet-warp-watcher`) is notified through inotify, works out which image and layer you clicked and opens the Puppet Warp window for it. Once that window has drawn its first frame, the hidden dialog is cancelled.

Which image and layer opens:
- **Image**: matched from the window title (it contains `<image name>-<image id>.<n>`), so it is the image in the tab you clicked in, not the first image that happens to have a Puppet Warp filter.
- **Layer**: the one GIMP is editing. GIMP adds a fresh preview filter to that layer, so it is the layer owning the newest Puppet Warp filter (with two or more on it). Selecting the layer first is not needed.
- If either lookup fails, the plug-in falls back to the selected layer that carries the filter, then to any layer with the filter in that image.
- Update `puppet-warp.so`/`.dll` and the Python files together; with an old library and new Python files it still works but cannot tell which image you clicked.

Requirements and limits:
- The GEGL module must be built **with** `-DPW_HAVE_GTK` and `gtk+-3.0` (on Linux also `-Wl,-z,nodelete`; on Windows the DLL pins itself in memory), see [Build from source](#build-from-source). Without them everything else works, but `fx` keeps opening the generic dialog.
- Only top-level GTK dialogs are detected (the generic dialog in GIMP 3.2 is one). Developed and tested on GIMP 3.2 on Linux (Wayland) and on Windows (MSYS2 UCRT64 build with GTK 3), including several open images and several filtered layers.
- The watcher process stays resident while GIMP runs; it has no timers and does no work while idle. The native op and GTK are pre-loaded about 3 seconds after start so that the first `fx` click is not slower than the rest (`PW_WATCH_PREWARM=0` skips this and saves that memory until first use).
- The editor opened by the watcher has no transient parent, so it may not stay on top of the main window on every window manager.
- Re-opening from `fx` is slower than from the menu on very large layers (roughly 2 s vs 0.5 s on a ~10000×3500 px layer) because GIMP renders its own preview of the filter while the editor starts.

## Install

### Windows
1. Download or extract the plugin files into `%APPDATA%\GIMP\3.2\plug-ins\puppet-warp\`
   (ensure `puppet-warp.py`, `puppet_warp_extras.py`, `puppet_warp_native.py`, `puppet_warp_resize.py`, and `puppet-warp.dll` are in this folder).
2. Start GIMP and run the filter once. The plug-in automatically loads or installs `puppet-warp.dll` into `%LOCALAPPDATA%\gegl-0.4\plug-ins\` and prompts for a restart if newly installed.
3. Restart GIMP.

### Linux
```sh
mkdir -p ~/.config/GIMP/3.2/plug-ins/puppet-warp
cp * ~/.config/GIMP/3.2/plug-ins/puppet-warp/
chmod +x ~/.config/GIMP/3.2/plug-ins/puppet-warp/puppet-warp.py
```
Start GIMP, run the filter once, then restart GIMP so GEGL registers `custom:puppet-warp` from `~/.local/share/gegl-0.4/plug-ins/`.

To use the [Filter-dialog watcher](#filter-dialog-watcher) build the module yourself with the GTK flags below and copy it to `~/.local/share/gegl-0.4/plug-ins/puppet-warp.so` (the plug-in also builds the module itself when the C sources sit next to the Python files, and then includes the watcher if the GTK 3 development files are found).

## Build from source

Sources: `puppet-warp.c` (GEGL op + viewport compositor + mipmap pyramid) and `arap_grid.c` (banded Cholesky ARAP / Hybrid solver).

No OpenMP is needed: the C code uses the system thread pool on Windows and POSIX threads on Linux, so there is no `libgomp` dependency.

**Linux** (`gcc`, `pkg-config`, `gegl-0.4`, `glib-2.0`):
```sh
gcc -O3 -ftree-vectorize -fno-math-errno -fno-trapping-math -shared -fPIC -pthread \
    puppet-warp.c arap_grid.c -o puppet-warp.so -lm \
    $(pkg-config --cflags --libs gegl-0.4 glib-2.0)
```
*(Add `-std=gnu17` if compiling on modern GCC targeting older glibc distributions).*

**Linux, with the filter-dialog watcher** (needs the GTK 3 development files):
```sh
gcc -O3 -ftree-vectorize -fno-math-errno -fno-trapping-math -shared -fPIC -pthread \
    -DPW_HAVE_GTK -Wl,-z,nodelete \
    puppet-warp.c arap_grid.c -o puppet-warp.so -lm \
    $(pkg-config --cflags --libs gegl-0.4 glib-2.0 gtk+-3.0)
```
`-Wl,-z,nodelete` is required: GEGL may unload and reload the module, and the watcher's hook must stay mapped.

**Windows** (MSYS2 UCRT64 shell):
```sh
pacman -S --needed mingw-w64-ucrt-x86_64-gcc mingw-w64-ucrt-x86_64-pkgconf \
    mingw-w64-ucrt-x86_64-gegl mingw-w64-ucrt-x86_64-cairo
gcc -O3 -ftree-vectorize -fno-math-errno -fno-trapping-math -shared -static-libgcc \
    puppet-warp.c arap_grid.c -o puppet-warp.dll -lm \
    $(pkg-config --cflags --libs gegl-0.4 glib-2.0)
```

**Windows, with the filter-dialog watcher** (also install `mingw-w64-ucrt-x86_64-gtk3`):
```sh
gcc -O3 -ftree-vectorize -fno-math-errno -fno-trapping-math -shared -static-libgcc \
    -DPW_HAVE_GTK \
    puppet-warp.c arap_grid.c -o puppet-warp.dll -lm \
    $(pkg-config --cflags --libs gegl-0.4 glib-2.0 gtk+-3.0)
```
No `-Wl,-z,nodelete` is needed on Windows: the DLL pins itself when the watcher starts.

## Controls

| Action | Control |
| --- | --- |
| **Add pin** | Click empty space |
| **Move pin** | Drag it |
| **Multi-select pins** | Shift+click to toggle selection, then drag any selected pin |
| **Select / Clear all pins** | Ctrl+A (all) / Alt+Esc (clear selection) |
| **Nudge pins** | Arrow keys (Shift = 10 px) |
| **Delete pin** | Right-click, Alt+click, or Delete |
| **Reset pin to rest** | Double-click the pin |
| **Rotate** | Drag dot on orange ring, or Alt+wheel / smooth scroll (Shift = 15° steps) |
| **Scale** | Drag orange ring body, or Ctrl+wheel / smooth scroll while pointing at a pin (Shift = 10% steps) |
| **Clear rotate / scale** | Double-click the orange ring |
| **Move pin pivot** | Ctrl+drag on canvas |
| **Taper (influence reach)** | Ctrl+Alt+wheel / smooth scroll over pin, or `T` spinbox |
| **Depth (overlap order)** | `[` = send back, `]` = bring front, or `D` spinbox |
| **Deformation mode** | `Mode` dropdown (`Normal`, `Rigid`, `Distort`, `Organic`, `Hybrid ARAP`) |
| **Cycle snapshots (`A → B → C → Live`)** | `` ` `` (backtick/grave), `→` button, or Right-click `A⇄B⇄C` |
| **Before / After toggle** | `\` (backslash) or `Orig` button |
| **Guides toggle** | Ctrl+; or `Guides` button |
| **Add / Move Guide** | Drag top / left edge tabs; right-click tab to remove |
| **Zoom** | Ctrl+wheel (over empty canvas) |
| **Pan** | Wheel = vertical, Shift+wheel = horizontal, or Middle-drag |
| **Maximize / Restore** | `Maximize` button or the window's maximize button (view auto-fits) |
| **Fit view** | `Fit` button |
| **Reset deformation** | `Reset` button (preserves pins) |
| **Remove all pins** | `Clear` button |
| **Undo / Redo** | Ctrl+Z / Ctrl+Shift+Z (or Ctrl+Y) |
| **Apply / Cancel** | Enter (`OK`) / Esc (`Cancel`) |

### Pin depth

When warped areas overlap, depth decides which region renders in front:
1. Select a pin in the target area.
2. Press **`]`** to bring forward or **`[`** to send backward (shows as `d=+1`, `d=-2`, etc.).
3. Triangle depth interpolates to the maximum depth of its vertices, matching Photoshop-style front-bleeding.
4. Depth is resolved via back-to-front sorted triangle blending inside the C viewport compositor and depth-aware compositing in the final GEGL filter.

### Snapshots, A-B-C Compare & Layer Export

- **Slots `A`, `B`, `C`**: Click to save/load. Shift+click (or Right-click) to overwrite. Alt+click (or Middle-click) to clear.
- **`A⇄B⇄C` & `→` (`` ` ``)**:
  - Click **`A⇄B⇄C`** to toggle a non-destructive preview against the active compare slot without erasing or altering your live work (Right-click **`A⇄B⇄C`** to jump to the next saved slot).
  - Click **`→`** (or press **`` ` ``**) to step sequentially through all saved snapshots and back to your live edit (`Live → A → B → C → Live`).
  - Clicking the canvas while peeking keeps the displayed snapshot for editing and pushes your previous live state onto the Undo stack (`Ctrl+Z` restores it).
- **`Export A-C`**:
  - Enable **`Export A-C`** before pressing **`OK`** to export every saved snapshot (`A`, `B`, `C`) as a separate layer right above the active layer (`<Layer> [Warp A]`, `[Warp B]`, `[Warp C]`).
  - Each exported layer remains fully non-destructive with its own editable Puppet Warp filter and independent `Extend Image` padding, grouped into a single GIMP undo step.

## Troubleshooting & Environment Variables

- `PW_DEBUG=1`: Prints solver iteration counters, deformation mode, viewport compositor timings (`[pw-c-vp]`) and timestamped (`[t=ms]`) milestones of the watcher and editor start-up, including `target: image matched=...` and `target: editing layer id=...` when the watcher picks the image and layer.
- `fx` opens the wrong image or layer: update the library and the Python files together, restart GIMP, and check the two `target:` lines with `PW_DEBUG=1`.
- `PW_DEBUG_ROI=1`: With `PW_DEBUG`, also prints one line per GEGL tile (very noisy).
- `PW_WATCH=0`: Disables the filter-dialog watcher (`PW_WATCH=2`: dry run, only logs what it would close).
- `PW_WATCH_PREWARM=0`: Do not pre-load the native op and GTK in the watcher process at start-up.
- `PW_APPLY_BICUBIC=1`: Forces high-quality Catmull-Rom Bicubic filtering on final layer apply (default applies fast Bilinear).
- `PW_NO_C_PREVIEW=1`: Forces fallback to the slower Python/Cairo preview renderer.
- `PW_NO_BG=1`: Disables all background layer compositing.
- `PW_PREVIEW_SCALE=0.5`: Clamps viewport preview scale (0.25–1.0) on ultra-high-resolution canvases.
- `PW_NO_MASK_EXTEND=1`: Pads the layer bounds but ignores the layer mask on extend.
- `PW_THREADS=4`: Caps the threads used by the C renderer and by the final layer apply (default: one per CPU).
