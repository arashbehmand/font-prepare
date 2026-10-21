# font-prepare

I made this because changing fonts on an e-reader is annoyingly inconsistent. Two fonts at the same size setting can look completely different. The goal here is simple: make a folder of fonts feel closer in perceived size, so switching between them does not wreck reading comfort.

This is not a polished font engineering toolkit. It is a practical personal tool that turned out to be useful enough to share.

## What it does

- scans a folder of `.ttf` and `.otf` files
- measures each font and either normalizes metrics only, or rescales outlines and then normalizes metrics
- adds simple script labels like `[Latn·Arab]` to the font name table
- generates a side-by-side `preview.html` so you can compare original and output fonts at the same CSS size

## Current heuristics

- Latin defaults to `xheight`, measured from the real `x/z/v/w` outlines (`OS/2.sxHeight` is not trusted)
- Arabic/Persian defaults to `arabic`: the geometric mean of the medial beh/seen height and the mean letter advance
- `scale` is the default mode; CFF/`.otf` and Graphite fonts are scaled too (only variable fonts fall back to metrics-only)
- line spacing is normalized to `1.20 * UPM`
- CFF, variable, and some Graphite fonts fall back to metrics-only mode

This is heuristic by design. It works well for the reading-font problem I built it for, but it is not "correct" for every font family or every use case.

## Folder layout

```text
fonts-in/
fonts-out/
preview.html
font_prepare.py
```

Put source fonts in `fonts-in`. Output goes to `fonts-out`.

## Install

Base dependencies:

```bash
pip install -r requirements.txt
```

For better `scale` mode results, especially on Arabic/Persian fonts:

```bash
pip install uharfbuzz freetype-py pillow numpy
```

## Usage

Small argparse quirk: global flags go before the subcommand.

```bash
python font_prepare.py --no-browser report
python font_prepare.py --no-browser process --mode scale
python font_prepare.py --no-browser preview
```

Useful flags:

- `--mode metrics` only fixes vertical metrics (does NOT change glyph size)
- `--mode scale` (default) rescales outlines, then fixes metrics
- `--ref auto` uses `xheight` for Latin and rendered measurement for Arabic/Persian
- `--target-ratio` overrides the default visual target
- `--btbd-ratio` changes the baseline-to-baseline target

There are also separate `normalize` and `label` commands if you want those steps split.

## Verifying the result

The tool must not grade its own homework, so `verify_render.py` re-measures fonts with headless Chrome (Blink/Skia/HarfBuzz, no fontTools or FreeType) at one fixed size:

```bash
python verify_render.py                    # fonts-in vs fonts-out
python verify_render.py --min-within 0.9   # exit 1 unless >=90% of fonts land within +-15% of the median
```

Note: `process` also runs hyperglot labelling, which takes ~30 s per font. Use `normalize` when you only care about size.

## Notes

- Start with copies of fonts, not the only copy you have.
- The preview matters more than the theory. If it looks wrong for your use case, it probably is wrong.
- For Latin reading fonts, `xheight` often feels better than full rendered-height matching, even if uppercase-heavy preview text still looks a bit uneven.
- For weird Arabic display faces, the rendered-plus-width guard matters a lot.

If you are looking for a clean general-purpose font toolkit, this is probably the wrong repo. If you have the exact same annoying "why did this font suddenly become huge at the same size setting?" problem, it may save you some time.
