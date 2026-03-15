#!/usr/bin/env python3
"""
font_prepare.py — Normalize TTF/OTF metrics and label fonts with language coverage.

Usage:
  python font_prepare.py report
  python font_prepare.py normalize [--mode metrics|scale] [--target-ratio 0.70] [--btbd-ratio 1.20]
  python font_prepare.py label
  python font_prepare.py process [--mode metrics|scale]
  python font_prepare.py preview

Requirements:
  pip install fonttools hyperglot
"""

import argparse
import shutil
import webbrowser
from pathlib import Path

from fontTools.ttLib import TTFont

# ── Defaults ──────────────────────────────────────────────────────────────────

INPUT_DIR = Path("fonts-in")
OUTPUT_DIR = Path("fonts-out")
PREVIEW_FILE = Path("preview.html")
FONT_EXTENSIONS = (".ttf", ".otf")

LATIN_SAMPLE = "AaBbHhXx — The quick brown fox 0123"
ARABIC_SAMPLE = "ابتث آزمایش سلام دنیا ۱۲۳"

# Unicode ranges for script detection
SCRIPT_BLOCKS = [
    (range(0x0041, 0x007B), "Latn"),   # Basic Latin A-Z a-z
    (range(0x0400, 0x0500), "Cyrl"),   # Cyrillic
    (range(0x0370, 0x0400), "Grek"),   # Greek
    (range(0x0600, 0x0700), "Arab"),   # Arabic
    (range(0x0590, 0x0600), "Hebr"),   # Hebrew
    (range(0x0900, 0x0980), "Deva"),   # Devanagari
    (range(0x4E00, 0xA000), "CJK"),    # CJK Unified Ideographs
]

# Arabic codepoint range (used to decide Arabic/Persian path)
ARABIC_RANGE = set(range(0x0600, 0x0700))


# ── Font discovery ─────────────────────────────────────────────────────────────

def find_fonts(directory: Path) -> list[Path]:
    fonts: set[Path] = set()
    for ext in FONT_EXTENSIONS:
        fonts.update(p for p in directory.rglob(f"*{ext}") if p.is_file())
    return sorted(fonts, key=lambda p: p.as_posix().lower())


def output_path(font: Path, input_dir: Path, output_dir: Path) -> Path:
    return output_dir / font.relative_to(input_dir)


# ── Metrics analysis ───────────────────────────────────────────────────────────

def _glyph_ymax(font: TTFont, codepoint: int) -> int | None:
    """Return yMax of the glyph mapped to codepoint, with a UPM sanity check."""
    cmap = font.getBestCmap()
    if not cmap or codepoint not in cmap or "glyf" not in font:
        return None
    upm = font["head"].unitsPerEm
    g = font["glyf"][cmap[codepoint]]
    g.recalcBounds(font["glyf"])
    h = getattr(g, "yMax", None)
    # Reject values that are zero, negative, or implausibly large (> 1.15× UPM)
    return h if h and 0 < h <= upm * 1.15 else None


def _robust_ref(vals: list[int]) -> int:
    """90th-percentile with outlier guard: fall back to median when p90 > 2× median."""
    n   = len(vals)
    p90 = vals[max(0, int(n * 0.90) - 1)]
    med = vals[n // 2]
    return med if p90 > 2.0 * med else p90


_SKIP_SAMPLE_CODEPOINTS = {0x0020, 0x00A0, 0x200F, 0x200E, 0x202B, 0x202A}


def _iter_sample_glyphs(font: TTFont, sample: str):
    cmap = font.getBestCmap()
    if not cmap:
        return

    seen: set[str] = set()
    for ch in sample:
        cp = ord(ch)
        if cp in _SKIP_SAMPLE_CODEPOINTS:
            continue
        gname = cmap.get(cp)
        if not gname or gname in seen:
            continue
        seen.add(gname)
        yield cp, gname


def _sample_glyphs(font: TTFont, sample: str) -> tuple[list[int], list[int]]:
    """Return (heights, widths) for unique glyphs in sample, spaces excluded.

    Heights = glyph yMax (bounding box top above baseline).
    Widths  = ink bounding-box width xMax-xMin.  Using the actual ink extent
              rather than advance width avoids calligraphic/cursive fonts where
              advance widths can reach 130%+ of UPM due to sidebearings and
              overlapping letterforms, which would inflate the geomean.
    """
    if "glyf" not in font:
        return [], []
    glyf = font["glyf"]
    upm  = font["head"].unitsPerEm
    heights: list[int] = []
    widths: list[int]  = []
    for cp, gname in _iter_sample_glyphs(font, sample):
        h = _glyph_ymax(font, cp)
        if h:
            heights.append(h)
        try:
            g = glyf[gname]
            g.recalcBounds(glyf)
            w = getattr(g, "xMax", 0) - getattr(g, "xMin", 0)
            if w and 0 < w <= upm * 3.0:
                widths.append(w)
        except Exception:
            pass
    return heights, widths


def _sample_advances(font: TTFont, sample: str) -> list[int]:
    """Return advance widths for the unique glyphs in sample, spaces excluded."""
    if "hmtx" not in font:
        return []

    upm = font["head"].unitsPerEm
    advances: list[int] = []
    for _, gname in _iter_sample_glyphs(font, sample):
        aw = font["hmtx"].metrics.get(gname, (0, 0))[0]
        if aw and 0 < aw <= upm * 3.0:
            advances.append(aw)
    return advances


def _apply_width_guard(ref_h: int, widths: list[int], upm: int,
                       threshold: float = 1.25) -> tuple[int, bool]:
    """
    Guard against wide/short designs that look visually large despite low height.

    If the height/width geomean materially exceeds the measured height, use it as
    the effective reference size so scale mode does not enlarge the font in the
    wrong direction.
    """
    if not ref_h or not widths:
        return ref_h, False

    widths.sort()
    ref_w   = _robust_ref(widths)
    guarded = round((ref_h * ref_w) ** 0.5)
    if not (0 < guarded <= upm * 1.15):
        return ref_h, False
    if guarded < ref_h * threshold:
        return ref_h, False
    return guarded, True


def _ink_interval_px(hist: "list[float]", pct: float = 0.85) -> tuple[int, int, int]:
    """
    Return (size, first, last) by trimming (1-pct)/2 of the total ink mass
    symmetrically from each end.

    The two boundaries are found independently:
      first = first index where the cumulative sum from the front exceeds trim
      last  = last  index where the cumulative sum from the back  exceeds trim

    This means the interval always trims equally from both sides — the
    boundaries are not allowed to slide toward one end to find a denser region.
    """
    import numpy as np
    hist  = np.asarray(hist, dtype=float)
    total = float(hist.sum())
    if total == 0:
        return 0, 0, 0
    trim    = total * (1.0 - pct) / 2.0
    cum_fwd = np.cumsum(hist)
    cum_bwd = np.cumsum(hist[::-1])
    first = int(np.searchsorted(cum_fwd, trim, side="left"))
    last  = len(hist) - 1 - int(np.searchsorted(cum_bwd, trim, side="left"))
    first = min(first, len(hist) - 1)
    last  = max(last, 0)
    if last < first:
        first, last = last, first
    return last - first + 1, first, last


DEBUG_DIR = Path("debug-render")


def _rendered_ref_height(font_path: str, sample: str, upm: int,
                          px: int = 72,
                          debug_path: "Path | None" = None) -> int | None:
    """
    Shape *sample* with HarfBuzz (BiDi/Arabic), rasterise with FreeType, then:
      - compute the 85%-ink-mass vertical   interval → h_px (returned in design units)
      - compute the 85%-ink-mass horizontal interval → w_px (debug image only)

    Only the vertical interval is returned — the horizontal ink width scales with
    line length, so it is not useful as a per-character reference.  The caller
    combines this height with per-glyph advance widths from font metrics.

    When debug_path is given, saves an annotated PNG:
      red lines    = top / bottom of vertical 85% interval
      yellow lines = left / right of horizontal 85% interval
      green line   = baseline

    Returns None when uharfbuzz or freetype-py are not installed.
    Install deps:  pip install uharfbuzz freetype-py
    """
    try:
        import uharfbuzz as hb
        import freetype
        import numpy as np
    except ImportError:
        return None

    try:
        with open(font_path, "rb") as fh:
            font_data = fh.read()

        # ── HarfBuzz: shape with full BiDi / Arabic / Persian support ─────────
        blob    = hb.Blob(font_data)
        hb_face = hb.Face(blob)
        hb_font = hb.Font(hb_face)
        # Default scale = UPM; positions come back in design units.

        buf = hb.Buffer()
        buf.add_str(sample)
        buf.guess_segment_properties()   # auto-detects RTL for Arabic/Persian
        hb.shape(hb_font, buf)

        infos     = buf.glyph_infos
        positions = buf.glyph_positions
        if not infos:
            return None

        scale = px / upm                 # design-units → pixels

        # ── Build canvas ───────────────────────────────────────────────────────
        total_adv = sum(abs(p.x_advance) for p in positions)
        canvas_w  = max(1, round(total_adv * scale) + px * 4)
        canvas_h  = px * 3
        baseline  = px * 2               # baseline measured from top

        # ── FreeType: rasterise each shaped glyph ─────────────────────────────
        ft_face      = freetype.Face(font_path)
        ft_face.set_pixel_sizes(0, px)
        FT_LOAD_RENDER = 0x4

        canvas   = np.zeros((canvas_h, canvas_w), dtype=np.uint8)
        cursor_x = px * 2               # left padding

        for info, pos in zip(infos, positions):
            try:
                ft_face.load_glyph(info.codepoint, FT_LOAD_RENDER)
            except Exception:
                cursor_x += round(abs(pos.x_advance) * scale)
                continue

            bmp = ft_face.glyph.bitmap
            if bmp.width == 0 or bmp.rows == 0:
                cursor_x += round(abs(pos.x_advance) * scale)
                continue

            pen_x = cursor_x + round(pos.x_offset * scale)
            pen_y = round(pos.y_offset * scale)
            bx    = pen_x + ft_face.glyph.bitmap_left
            by    = baseline - ft_face.glyph.bitmap_top - pen_y

            cx0 = max(0, bx)
            cy0 = max(0, by)
            cx1 = min(canvas_w, bx + bmp.width)
            cy1 = min(canvas_h, by + bmp.rows)

            if cx1 > cx0 and cy1 > cy0:
                arr = np.frombuffer(bytes(bmp.buffer), dtype=np.uint8
                                    ).reshape(bmp.rows, bmp.width)
                canvas[cy0:cy1, cx0:cx1] = np.maximum(
                    canvas[cy0:cy1, cx0:cx1],
                    arr[cy0 - by: cy1 - by, cx0 - bx: cx1 - bx])

            cursor_x += round(abs(pos.x_advance) * scale)

        # ── Histograms → 85% ink intervals (vertical + horizontal) ───────────
        import math as _math
        v_hist           = canvas.sum(axis=1).astype(float)
        h_hist           = canvas.sum(axis=0).astype(float)
        h_px, row0, row1 = _ink_interval_px(v_hist, pct=0.85)
        if h_px == 0:
            return None
        # Full horizontal ink extent (no trimming — matches how width is used)
        nonzero_cols = np.where(h_hist > 0)[0]
        col0 = int(nonzero_cols[0])  if len(nonzero_cols) else 0
        col1 = int(nonzero_cols[-1]) if len(nonzero_cols) else canvas_w - 1

        # ── Save debug PNG (annotated with both interval markers) ─────────────
        if debug_path is not None:
            try:
                from PIL import Image, ImageDraw
                BAR = 64   # px for histogram panel width/height

                # ── Normalised histograms for bar rendering ────────────────────
                v_max = float(v_hist.max()) or 1.0
                h_max = float(h_hist.max()) or 1.0

                # Total image: text canvas + right bar panel + bottom bar panel
                total_w = canvas_w + BAR
                total_h = canvas_h + BAR
                buf = np.zeros((total_h, total_w, 3), dtype=np.uint8)

                # Text canvas (grey-scale → RGB)
                buf[:canvas_h, :canvas_w] = np.stack([canvas, canvas, canvas], axis=-1)

                # Right panel — vertical histogram (one horizontal bar per row)
                for row in range(canvas_h):
                    bar_len = round(v_hist[row] / v_max * (BAR - 2))
                    if bar_len > 0:
                        col  = (255, 80, 80)  if row0 <= row <= row1 else (80, 80, 80)
                        buf[row, canvas_w: canvas_w + bar_len] = col

                # Bottom panel — horizontal histogram (full ink extent, all yellow)
                for col in range(canvas_w):
                    bar_len = round(h_hist[col] / h_max * (BAR - 2))
                    if bar_len > 0:
                        buf[canvas_h: canvas_h + bar_len, col] = (220, 180, 0)

                img  = Image.fromarray(buf, mode="RGB")
                draw = ImageDraw.Draw(img)

                # Red  = top/bottom of vertical 85% interval (main canvas + right panel)
                draw.line([(0,        row0), (total_w - 1, row0)], fill=(255, 0, 0),   width=2)
                draw.line([(0,        row1), (total_w - 1, row1)], fill=(255, 0, 0),   width=2)
                # Yellow = left/right of horizontal 85% interval (main canvas + bottom panel)
                draw.line([(col0, 0), (col0, total_h - 1)], fill=(220, 180, 0), width=2)
                draw.line([(col1, 0), (col1, total_h - 1)], fill=(220, 180, 0), width=2)
                # Green = baseline
                draw.line([(0, baseline), (canvas_w - 1, baseline)], fill=(0, 200, 0), width=1)

                debug_path.parent.mkdir(parents=True, exist_ok=True)
                img.save(str(debug_path))
            except Exception:
                pass  # debug save is best-effort

        # Return the vertical ink interval in design units.
        # The horizontal interval (w_px) is drawn in the debug image for
        # inspection; the advance-width component of max(h, geomean(h, adv))
        # comes from font metrics in _get_visual_ref_size.
        del _math  # not needed further
        result = round(h_px / px * upm)
        # Sanity-check: must be in (0, 1.15 × UPM]
        return result if 0 < result <= upm * 1.15 else None

    except Exception:
        return None


def _get_visual_ref_size(font: TTFont, sample: str,
                          metric: str = "rendered",
                          font_path: str = "",
                          debug_path: "Path | None" = None) -> "tuple[int, str] | tuple[None, None]":
    """
    Measure the visual reference height for outline scaling.

    metric choices:
      "xheight"  — OS/2 sxHeight (or measured 'x' glyph yMax). Best for Latin.
      "rendered" — 85%-ink-mass vertical interval via HarfBuzz+FreeType render.
                   Falls back to "bbox" if deps unavailable.
      "bbox"     — Robust p85 of per-glyph bounding-box heights in sample string.

    Returns (height_in_design_units, label_string) or (None, None) on failure.
    label is a short string describing what was measured, for log output.
    """
    import math
    upm = font["head"].unitsPerEm

    if metric == "xheight":
        v = _get_x_height(font)
        if v and 0 < v <= upm:
            return v, "xheight"
        # Fallback: rendered, then bbox
        metric = "rendered"

    if metric == "rendered":
        ref_h = _rendered_ref_height(font_path, sample, upm,
                                      debug_path=debug_path) if font_path else None
        if ref_h is not None:
            guarded_h, used_guard = _apply_width_guard(
                ref_h, _sample_advances(font, sample), upm
            )
            return guarded_h, "rendered+adv" if used_guard else "rendered"
        metric = "bbox"

    # bbox fallback
    heights, widths = _sample_glyphs(font, sample)
    if not heights:
        return None, None
    heights.sort()
    ref_h = _robust_ref(heights)
    if not widths:
        return ref_h, "bbox"
    widths.sort()
    ref_w   = _robust_ref(widths)
    geomean = round(math.sqrt(ref_h * ref_w))
    return max(ref_h, geomean), "bbox"


def _get_x_height(font: TTFont) -> int | None:
    os2 = font["OS/2"]
    v = getattr(os2, "sxHeight", None)
    if v:
        return v
    cmap = font.getBestCmap()
    if cmap and 0x78 in cmap and "glyf" in font:  # 'x' = U+0078
        g = font["glyf"][cmap[0x78]]
        g.recalcBounds(font["glyf"])
        return getattr(g, "yMax", None)
    return None


def _codepoints(font: TTFont) -> set[int]:
    pts = set()
    for table in font["cmap"].tables:
        pts.update(table.cmap.keys())
    return pts


def detect_scripts(codepoints: set[int]) -> list[str]:
    found = []
    for block, tag in SCRIPT_BLOCKS:
        if tag not in found and any(cp in block for cp in codepoints):
            found.append(tag)
    return found


def analyze_font(path: Path) -> dict:
    try:
        font = TTFont(str(path))
    except Exception as e:
        return {"path": path, "error": str(e)}

    try:
        os2   = font["OS/2"]
        head  = font["head"]
        hhea  = font["hhea"]
        upm   = head.unitsPerEm
        cps   = _codepoints(font)

        is_arabic = bool(_codepoints(font) & ARABIC_RANGE)
        sample    = ARABIC_SAMPLE if is_arabic else LATIN_SAMPLE
        _metric   = "rendered" if is_arabic else "xheight"
        cap_h, cap_metric = _get_visual_ref_size(font, sample, metric=_metric,
                                                 font_path=str(path))
        x_h       = _get_x_height(font)
        btbd_typo = os2.sTypoAscender - os2.sTypoDescender + os2.sTypoLineGap
        btbd_hhea = hhea.ascent - hhea.descent + hhea.lineGap

        return {
            "path":        path,
            "upm":         upm,
            "cap_height":  cap_h,
            "x_height":    x_h,
            "cap_ratio":   cap_h / upm if cap_h else None,
            "cap_metric":  cap_metric,
            "btbd_typo":   btbd_typo,
            "btbd_ratio":  btbd_typo / upm,
            "btbd_hhea":   btbd_hhea,
            "use_typo":    bool(os2.fsSelection & (1 << 7)),
            "is_arabic":   is_arabic,
            "is_variable": "fvar" in font,
            "is_cff":      "CFF " in font,
            "is_graphite": "Silf" in font,  # Graphite smart font (SIL)
            "scripts":     detect_scripts(cps),
            "error":       None,
        }
    finally:
        font.close()


# ── Language detection (hyperglot) ─────────────────────────────────────────────


def detect_languages(path: Path, fallback_scripts: list[str]) -> list[str]:
    """Return script tags for the font using hyperglot, falling back to block detection."""
    # hyperglot v0.8+ API: FontChecker.get_supported_languages() -> {script_name: ...}
    # Script name examples: 'Latin', 'Cyrillic', 'Arabic', 'Greek', etc.
    _NAME_TO_TAG = {
        "Latin": "Latn", "Cyrillic": "Cyrl", "Greek": "Grek",
        "Arabic": "Arab", "Hebrew": "Hebr", "Devanagari": "Deva",
        "Chinese": "CJK", "Japanese": "CJK", "Korean": "CJK",
    }
    try:
        from hyperglot.checker import FontChecker
        fc = FontChecker(str(path))
        supported = fc.get_supported_languages()   # {script_name: lang_data}
        tags = [_NAME_TO_TAG.get(s, s[:4]) for s in supported.keys()
                if s in _NAME_TO_TAG]
        # preserve order, dedupe
        seen: set[str] = set()
        unique = [t for t in tags if not (t in seen or seen.add(t))]
        return unique if unique else fallback_scripts

    except ImportError:
        print("  [!] hyperglot not installed - using Unicode block detection")
        return fallback_scripts
    except Exception as e:
        print(f"  [!] hyperglot error: {e} - using Unicode block detection")
        return fallback_scripts


def make_label(scripts: list[str]) -> str:
    return ("[" + "·".join(scripts) + "]") if scripts else ""


# ── Name table update ──────────────────────────────────────────────────────────

def _ps_safe(s: str, suffix: str, max_len: int = 63) -> str:
    """Build ASCII PostScript-safe name with suffix, truncating base as needed."""
    suffix = "-" + suffix.replace("[", "").replace("]", "").replace("·", "-")
    base = "".join(c for c in s if c.isascii() and c not in " []·").rstrip("-")
    return (base[: max_len - len(suffix)] + suffix)[:max_len]


def update_name_table(font: TTFont, label: str):
    if not label:
        return
    ps_suffix = label.replace("[", "").replace("]", "").replace("·", "-")
    name_table = font["name"]

    for rec in name_table.names:
        try:
            current = rec.toUnicode()
        except Exception:
            continue

        if rec.nameID in (1, 4):
            if label not in current:
                new_val = current + " " + label
                name_table.setName(new_val, rec.nameID, rec.platformID,
                                   rec.platEncID, rec.langID)

        elif rec.nameID == 6:
            if ps_suffix not in current:
                new_val = _ps_safe(current, ps_suffix)
                name_table.setName(new_val, rec.nameID, rec.platformID,
                                   rec.platEncID, rec.langID)


# ── Metrics normalization ──────────────────────────────────────────────────────

def normalize_metrics(font: TTFont, btbd_ratio: float = 1.2):
    """Sync OS/2 + hhea vertical metrics to a target baseline-to-baseline ratio."""
    os2  = font["OS/2"]
    hhea = font["hhea"]
    upm  = font["head"].unitsPerEm

    target = round(upm * btbd_ratio)

    # sTypoDescender must be <= 0 per spec.  Some fonts store it as a positive
    # number (e.g. Palatine-r), which makes the sTypo BTBD look tiny and causes
    # a huge bogus scale factor.  Detect and fix by substituting -usWinDescent.
    asc_raw  = os2.sTypoAscender
    desc_raw = os2.sTypoDescender if os2.sTypoDescender <= 0 else -int(os2.usWinDescent)
    lgap_raw = max(0, os2.sTypoLineGap)
    current  = asc_raw - desc_raw + lgap_raw

    if current <= 0:
        asc  = round(upm * 0.80)
        desc = -round(upm * 0.20)
    else:
        scale = target / current
        asc   = round(asc_raw  * scale)
        desc  = round(desc_raw * scale)

    gap = target - asc + desc

    os2.sTypoAscender   = asc
    os2.sTypoDescender  = desc
    os2.sTypoLineGap    = gap
    os2.usWinAscent     = asc
    os2.usWinDescent    = abs(desc)
    hhea.ascent         = asc
    hhea.descent        = desc
    hhea.lineGap        = 0

    # USE_TYPO_METRICS (bit 7) is only valid in OS/2 version >= 4.
    # Versions 2 and 3 have the same fields as v4 — safe to bump the version.
    if os2.version in (2, 3):
        os2.version = 4
    if os2.version >= 4:
        os2.fsSelection |= (1 << 7)


# ── Outline scaling (scale mode) ──────────────────────────────────────────────

def scale_outlines(font: TTFont, target_ratio: float = 0.70,
                   ref_metric: str = "rendered",
                   sample: str = "", font_path: str = "") -> bool:
    """
    Rescale glyph outlines so the visual reference height == target_ratio * UPM.

    ref_metric  what to measure (passed straight to _get_visual_ref_size):
      "xheight"   OS/2 sxHeight or measured 'x' (recommended for Latin)
      "rendered"  85%-ink-mass vertical interval, HarfBuzz+FreeType render
      "bbox"      bounding-box p85 of sample glyphs

    Uses the scale_upem sandwich trick.
    Returns True if scaling was applied, False if skipped.
    Saves an annotated debug PNG to DEBUG_DIR/<font-stem>.png.
    """
    try:
        from fontTools.ttLib.scaleUpem import scale_upem
    except ImportError:
        print("  [!] fontTools.ttLib.scaleUpem not found — skipping outline scaling")
        return False

    head = font["head"]
    upm  = head.unitsPerEm

    debug_path = (DEBUG_DIR / (Path(font_path).stem + ".png")) if font_path else None
    cap, ref_label = _get_visual_ref_size(font, sample, metric=ref_metric,
                                           font_path=font_path,
                                           debug_path=debug_path) if sample else (None, None)
    if not cap:
        print("  [!] Cannot determine reference height — skipping outline scaling")
        return False

    target_cap = target_ratio * upm
    if abs(cap - target_cap) / upm < 0.02:
        print(f"  [~] Visual size already {cap/upm:.1%} of UPM ({ref_label}) — no scaling needed")
        return False

    scale    = target_cap / cap
    temp_upm = round(upm / scale)

    # Sandwich: temporarily shrink the UPM so scale_upem stretches everything back
    head.unitsPerEm = temp_upm
    scale_upem(font, upm)          # scales all tables from temp_upm -> upm

    # Hinting is now invalid — drop the tables
    for tbl in ("fpgm", "prep", "cvt "):
        if tbl in font:
            del font[tbl]

    print(f"  [OK] Scaled outlines ({ref_label}): {cap} -> ~{round(cap*scale)} "
          f"({cap/upm:.1%} -> {target_ratio:.1%} of UPM={upm})")
    return True


# ── HTML Preview ───────────────────────────────────────────────────────────────

def _rel(path: Path) -> str:
    """Return a forward-slash path relative to CWD, suitable for browser file:// URLs."""
    try:
        return path.relative_to(Path.cwd()).as_posix()
    except ValueError:
        return path.as_posix()


def _preview_meta(info: dict, prefix: str = "") -> str:
    if info.get("error"):
        return f"{prefix}{info['error']}"

    metric  = info.get("cap_metric") or "ref"
    cap_s   = f"{info['cap_ratio']:.0%}" if info.get("cap_ratio") else "?"
    btbd_s  = f"{info['btbd_ratio']:.0%}"
    scripts = ", ".join(info.get("scripts", [])) or "—"
    flags   = [t for t, v in [("variable", info.get("is_variable")),
                              ("CFF",      info.get("is_cff"))] if v]
    flag_s  = f" ({', '.join(flags)})" if flags else ""
    return (f"{prefix}UPM={info['upm']} | ref={metric}:{cap_s} | "
            f"BTBD={btbd_s} | scripts={scripts}{flag_s}")


def build_preview(input_dir: Path, output_dir: Path, infos: list[dict]):
    face_decls: list[str] = []
    rows:       list[str] = []

    for i, info in enumerate(infos):
        if info.get("error"):
            continue

        path     = info["path"]
        rel_in   = _rel(path)
        fam_in   = f"fp_in_{i}"
        face_decls.append(
            f"  @font-face {{ font-family: '{fam_in}'; src: url('{rel_in}'); }}"
        )

        out      = output_path(path, input_dir, output_dir)
        fam_out  = None
        out_info = None
        if out.exists():
            out_info = analyze_font(out)
            fam_out = f"fp_out_{i}"
            face_decls.append(
                f"  @font-face {{ font-family: '{fam_out}'; src: url('{_rel(out)}'); }}"
            )

        is_arabic = info.get("is_arabic", False)
        sample    = ARABIC_SAMPLE if is_arabic else LATIN_SAMPLE
        direction = "rtl" if is_arabic else "ltr"
        meta_in  = _preview_meta(info, "in: ")
        meta_out = (_preview_meta(out_info, "out: ") if out_info else
                    "out: — not yet normalized —")

        out_cell = (
            f'<td class="samp" style="font-family:\'{fam_out}\';direction:{direction}">'
            f'{sample}</td>'
            if fam_out else
            '<td class="ph">— not yet normalized —</td>'
        )

        rows.append(f"""    <tr>
      <td class="meta"><strong>{path.name}</strong><br>
        <span class="sub">{meta_in}</span><br>
        <span class="sub">{meta_out}</span></td>
      <td class="samp" style="font-family:'{fam_in}';direction:{direction}">{sample}</td>
      {out_cell}
    </tr>""")

    faces = "\n".join(face_decls)
    body  = "\n".join(rows)

    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><title>font-prepare preview</title>
<style>
{faces}
body{{font-family:sans-serif;font-size:14px;background:#f4f4f4;margin:24px}}
h1{{margin:0 0 2px}}p.sub{{margin:0 0 16px;color:#888;font-size:12px}}
table{{border-collapse:collapse;width:100%;background:#fff;
  box-shadow:0 1px 4px rgba(0,0,0,.12);border-radius:6px;overflow:hidden}}
th{{background:#1a1a1a;color:#fff;padding:9px 12px;text-align:left;
  font-size:11px;text-transform:uppercase;letter-spacing:.06em}}
td{{padding:10px 12px;border-bottom:1px solid #eee;vertical-align:middle}}
tr:last-child td{{border-bottom:none}}
tr:nth-child(even){{background:#fafafa}}
td.meta{{width:280px;color:#333}}td.meta .sub{{font-size:11px;color:#999}}
td.samp{{font-size:28px;line-height:1.5}}
td.ph{{color:#ccc;font-style:italic;font-size:13px}}
</style></head><body>
<h1>font-prepare preview</h1>
<p class="sub">All samples at identical CSS font-size (28 px). Size differences are the problem to fix.</p>
<table>
  <thead><tr><th>Font</th><th>Original (fonts-in)</th><th>Normalized (fonts-out)</th></tr></thead>
  <tbody>
{body}
  </tbody>
</table></body></html>"""

    PREVIEW_FILE.write_text(html, encoding="utf-8")
    print(f"Preview -> {PREVIEW_FILE.resolve()}")


# ── Commands ───────────────────────────────────────────────────────────────────

def cmd_report(args):
    fonts = find_fonts(args.input)
    if not fonts:
        print(f"No fonts found in {args.input}/")
        return

    infos = []
    print(f"{'Font':<40} {'UPM':>5} {'cap':>6} {'BTBD':>6}  Scripts")
    print("-" * 72)
    for path in fonts:
        info = analyze_font(path)
        infos.append(info)
        if info.get("error"):
            print(f"{path.name:<40}  ERROR: {info['error']}")
            continue
        cap_s    = f"{info['cap_ratio']:.0%}" if info.get("cap_ratio") else "  ?"
        btbd_s   = f"{info['btbd_ratio']:.0%}"
        scripts  = ",".join(info["scripts"]) or "—"
        flags    = "".join([" [var]" if info["is_variable"] else "",
                            " [CFF]" if info["is_cff"]      else ""])
        print(f"{path.name:<40} {info['upm']:>5} {cap_s:>6} {btbd_s:>6}  {scripts}{flags}")

    build_preview(args.input, args.output, infos)
    if not args.no_browser:
        webbrowser.open(PREVIEW_FILE.resolve().as_uri())


def cmd_normalize(args):
    fonts = find_fonts(args.input)
    if not fonts:
        print(f"No fonts found in {args.input}/")
        return

    infos = []
    for path in fonts:
        info = analyze_font(path)
        infos.append(info)

        if info.get("error"):
            print(f"SKIP {path.name}: {info['error']}")
            continue

        out = output_path(path, args.input, args.output)
        out.parent.mkdir(parents=True, exist_ok=True)

        font = TTFont(str(path))
        mode = _effective_mode(args.mode, info)
        print(f"{'Scaling + normalizing' if mode == 'scale' else 'Normalizing'}: {path.name}")

        if mode == "scale":
            sample = ARABIC_SAMPLE if info["is_arabic"] else LATIN_SAMPLE
            ref, tgt = _resolve_ref(args.ref_metric, args.target_ratio, info["is_arabic"])
            scale_outlines(font, target_ratio=tgt, ref_metric=ref,
                           sample=sample, font_path=str(path))

        normalize_metrics(font, btbd_ratio=args.btbd_ratio)
        font.save(str(out))
        font.close()
        print(f"  -> {out}")

    build_preview(args.input, args.output, infos)
    if not args.no_browser:
        webbrowser.open(PREVIEW_FILE.resolve().as_uri())


def cmd_label(args):
    fonts = find_fonts(args.input)
    if not fonts:
        print(f"No fonts found in {args.input}/")
        return

    infos = []
    for path in fonts:
        info = analyze_font(path)
        infos.append(info)

        if info.get("error"):
            print(f"SKIP {path.name}: {info['error']}")
            continue

        out = output_path(path, args.input, args.output)
        out.parent.mkdir(parents=True, exist_ok=True)

        # Operate on already-normalized output if present, else copy original
        src = out if out.exists() else path
        if src == path:
            shutil.copy2(path, out)

        print(f"Labeling: {path.name}")
        scripts = detect_languages(path, info["scripts"])
        label   = make_label(scripts)
        print(f"  scripts={scripts}  label={label or '(none)'}")

        font = TTFont(str(out))
        update_name_table(font, label)
        font.save(str(out))
        font.close()
        print(f"  -> {out}")

    build_preview(args.input, args.output, infos)
    if not args.no_browser:
        webbrowser.open(PREVIEW_FILE.resolve().as_uri())


def _effective_mode(mode: str, info: dict) -> str:
    """Return the mode to actually use, falling back when the font can't be scaled."""
    if mode == "scale":
        if info["is_cff"]:
            reason = "CFF"
        elif info["is_variable"]:
            reason = "variable"
        elif info.get("is_graphite"):
            reason = "Graphite (Silf)"
        else:
            return "scale"
        print(f"  {info['path'].name}: {reason} -> metrics mode only")
        return "metrics"
    return mode


def _resolve_ref(ref_metric: str, target_ratio: "float | None",
                 is_arabic: bool) -> "tuple[str, float]":
    """
    Resolve (ref_metric, target_ratio) for a specific font.

    ref_metric "auto" selects:
      - "xheight"  for Latin/other (perceived size = x-height)
      - "rendered" for Arabic       (no x-height concept)

    target_ratio None picks sensible defaults per metric:
      - xheight  -> 0.48  (typical mid-range x-height/UPM)
      - rendered -> 0.70
      - bbox     -> 0.70
    """
    if ref_metric == "auto":
        ref_metric = "rendered" if is_arabic else "xheight"

    if target_ratio is None:
        target_ratio = 0.48 if ref_metric == "xheight" else 0.70

    return ref_metric, target_ratio


def cmd_process(args):
    """Normalize + label in one pass (single preview at the end)."""
    fonts = find_fonts(args.input)
    if not fonts:
        print(f"No fonts found in {args.input}/")
        return

    infos = []
    for path in fonts:
        info = analyze_font(path)
        infos.append(info)

        if info.get("error"):
            print(f"SKIP {path.name}: {info['error']}")
            continue

        out = output_path(path, args.input, args.output)
        out.parent.mkdir(parents=True, exist_ok=True)

        font = TTFont(str(path))
        mode = _effective_mode(args.mode, info)
        print(f"Processing ({mode}): {path.name}")

        if mode == "scale":
            sample = ARABIC_SAMPLE if info["is_arabic"] else LATIN_SAMPLE
            ref, tgt = _resolve_ref(args.ref_metric, args.target_ratio, info["is_arabic"])
            scale_outlines(font, target_ratio=tgt, ref_metric=ref,
                           sample=sample, font_path=str(path))

        normalize_metrics(font, btbd_ratio=args.btbd_ratio)

        scripts = detect_languages(path, info["scripts"])
        label   = make_label(scripts)
        print(f"  scripts={scripts}  label={label or '(none)'}")
        update_name_table(font, label)

        font.save(str(out))
        font.close()
        print(f"  -> {out}")

    build_preview(args.input, args.output, infos)
    if not args.no_browser:
        webbrowser.open(PREVIEW_FILE.resolve().as_uri())


def cmd_preview(args):
    infos = [analyze_font(p) for p in find_fonts(args.input)]
    build_preview(args.input, args.output, infos)
    if not args.no_browser:
        webbrowser.open(PREVIEW_FILE.resolve().as_uri())


# ── CLI ────────────────────────────────────────────────────────────────────────

def _add_norm_args(p):
    p.add_argument("--mode", choices=["metrics", "scale"], default="metrics",
                   help="metrics: adjust OS/2+hhea only; scale: rescale outlines")
    p.add_argument("--ref", choices=["auto", "xheight", "rendered", "bbox"],
                   default="auto", dest="ref_metric",
                   help=("Reference metric for scale mode. "
                         "auto: xheight for Latin, rendered for Arabic; "
                         "xheight: OS/2 sxHeight (best for Latin); "
                         "rendered: 85%%-ink-mass height (HarfBuzz+FreeType); "
                         "bbox: bounding-box fallback. (default: auto)"))
    p.add_argument("--target-ratio", type=float, default=None, metavar="R",
                   help=("Target ref_height/UPM ratio. "
                         "Defaults: 0.48 for xheight, 0.70 for rendered/bbox."))
    p.add_argument("--btbd-ratio", type=float, default=1.20, metavar="R",
                   help="Baseline-to-baseline/UPM target (default: 1.20)")


def main():
    parser = argparse.ArgumentParser(
        description="Normalize TTF/OTF metrics and label fonts with language coverage.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--input",      type=Path, default=INPUT_DIR, metavar="DIR")
    parser.add_argument("--output",     type=Path, default=OUTPUT_DIR, metavar="DIR")
    parser.add_argument("--no-browser", action="store_true",
                        help="Don't auto-open the preview in a browser")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("report",  help="Analyze fonts, print metrics table, open preview")
    _add_norm_args(sub.add_parser("normalize", help="Normalize font metrics"))
    sub.add_parser("label",   help="Detect languages and update font name tables")
    _add_norm_args(sub.add_parser("process",   help="Normalize + label in one pass"))
    sub.add_parser("preview", help="Regenerate preview.html only (no font changes)")

    args = parser.parse_args()

    # Ensure normalize args exist for commands that don't declare them
    for attr, default in [("mode", "metrics"), ("target_ratio", None),
                          ("btbd_ratio", 1.20), ("ref_metric", "auto")]:
        if not hasattr(args, attr):
            setattr(args, attr, default)

    {
        "report":    cmd_report,
        "normalize": cmd_normalize,
        "label":     cmd_label,
        "process":   cmd_process,
        "preview":   cmd_preview,
    }[args.command](args)


if __name__ == "__main__":
    main()
