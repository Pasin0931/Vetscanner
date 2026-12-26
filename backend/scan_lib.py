import os
import io
import base64
import functools
import threading
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
import torch
import cv2
from PIL import Image as PILImage

from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Image as RLImage, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib import colors
from reportlab.lib.units import inch
from reportlab.graphics.shapes import Drawing
from reportlab.graphics.charts.barcharts import HorizontalBarChart
from datetime import datetime

from torchvision import transforms

if hasattr(torch.serialization, "add_safe_globals"):
    torch.serialization.add_safe_globals([functools.partial])

_original_torch_load = torch.load


def _patched_torch_load(*args, **kwargs):
    kwargs["weights_only"] = False
    return _original_torch_load(*args, **kwargs)


torch.load = _patched_torch_load

from fastai.vision import load_learner

import openslide


# configs

MODEL_DIR = Path(__file__).parent / "model"
SEGMENTATION_MODEL_FILE = "UNet_resnet18_512_2_sdata.pkl"
CLASSIFICATION_MODEL_FILE = "efficientnet_1024_0_sdata.pkl"

SEGMENTATION_PATCH_SIZE = 512
SEGMENTATION_LEVEL = 2

CLASSIFICATION_PATCH_SIZE = 1024
CLASSIFICATION_LEVEL = 0

# Index 5 = "Tumor" in the segmentation label scheme used by the authors
# (Bg=0, Dermis=1, Epidermis=2, Subcutis=3, Inflamm/Necrosis=4, Tumor=5)
SEGMENTATION_TUMOR_CLASS_INDEX = 5

# Classification label scheme used by the authors (index -> name)
# 0 = normal tissue (not a tumor type). The classifier is only ever run on
# tiles segmentation already flagged as tumor, so a "Normal tissue" vote
# here means the classifier disagrees with segmentation on that tile —
# such votes are excluded entirely rather than allowed to win the final
# diagnosis (see _run_classification_on_tiles).
CLASSIFICATION_LABELS = {
    0: "Normal tissue",
    1: "Melanoma",
    2: "Plasmacytoma",
    3: "Mast Cell Tumor",
    4: "Peripheral Nerve Sheath Tumor",
    5: "Squamous Cell Carcinoma",
    6: "Trichoblastoma",
    7: "Histiocytoma",
}

# Fixed RGB color per tumor subtype, used both for annotation boxes on the
# thumbnail and for the matching swatch in the PDF breakdown table. Chosen
# to be visually distinct from one another. Class 0 ("Normal tissue") never
# appears on the thumbnail since those tiles are excluded from
# classification voting, but a color is defined here for completeness.
CLASSIFICATION_COLORS_RGB = {
    0: (160, 160, 160),   # Normal tissue — gray (not actually drawn)
    1: (255, 0, 0),       # Melanoma — bright red
    2: (255, 165, 0),     # Plasmacytoma — bright orange
    3: (180, 0, 255),     # Mast Cell Tumor — bright violet
    4: (0, 230, 200),     # Peripheral Nerve Sheath Tumor — bright teal
    5: (255, 0, 200),     # Squamous Cell Carcinoma — bright pink/magenta
    6: (0, 230, 0),       # Trichoblastoma — bright green
    7: (0, 120, 255),     # Histiocytoma — bright blue
}

MIN_TUMOR_TILES_FOR_DIAGNOSIS = 3  # below this, treat result as inconclusive

# A tile (or sub-cell) counts as tumor when at least this share of its
# pixels is tumor. 0.5 = "mostly tumor"; lower catches tumors spread
# across many tiles that are each only partly tumor.
TUMOR_FRACTION_THRESHOLD = 0.3

# Each SEGMENTATION_PATCH_SIZE tile is subdivided into a grid of
# SUB_TILE_GRID x SUB_TILE_GRID cells when drawing annotations, using the
# per-pixel class map we already computed during segmentation. This gives a
# finer-grained outline that follows the tumor shape more closely than one
# box per full tile, without any extra model inference.
SUB_TILE_GRID = 2


# --- Model loading (lazy, thread-safe, once per process) ---------------------

_model_load_lock = threading.Lock()
_segmentation_lock = threading.Lock()
_classification_lock = threading.Lock()

segmentation_learner = None
classification_learner = None
_device = torch.device("cuda" if torch.cuda.is_available() else "cpu")


def load_models():
    """Load segmentation and classification models once per process."""
    global segmentation_learner, classification_learner

    if segmentation_learner is not None and classification_learner is not None:
        return segmentation_learner, classification_learner

    with _model_load_lock:
        if segmentation_learner is None:
            print(f"[scan_service pid={os.getpid()}] Loading segmentation model...")
            seg = load_learner(MODEL_DIR, SEGMENTATION_MODEL_FILE)
            seg.model.eval()
            segmentation_learner = seg

        if classification_learner is None:
            print(f"[scan_service pid={os.getpid()}] Loading classification model...")
            clf = load_learner(MODEL_DIR, CLASSIFICATION_MODEL_FILE)
            clf.model.eval()
            classification_learner = clf

        print(f"[scan_service pid={os.getpid()}] Models loaded.")

    return segmentation_learner, classification_learner


# --- Helpers ------------------------------------------------------------------

def _normalize_patch(patch_rgb_float: np.ndarray, stats) -> torch.Tensor:
    """Convert an HxWx3 float [0,1] numpy array into a normalized CHW tensor."""

    tensor = torch.from_numpy(patch_rgb_float.transpose(2, 0, 1)).float()
    mean, std = stats
    
    return transforms.Normalize(mean, std)(tensor)


def _find_tumor_sub_boxes(pred_class_map: np.ndarray, loc_x: int, loc_y: int, downsample: float,
                          skip_x: int = 0, skip_y: int = 0) -> list:
    """
    Given a tile's per-pixel class map, subdivide it into a SUB_TILE_GRID x
    SUB_TILE_GRID grid of smaller cells and return the level-0 (x, y, w, h)
    box for every cell that is at least TUMOR_FRACTION_THRESHOLD tumor.

    skip_x / skip_y: how many tile pixels (from the left / top) overlap the
    previous tile. Edge tiles are shifted back to stay inside the slide, so
    that strip is already covered; boxes are trimmed to start after it so
    they don't stack on top of the neighbour's boxes.
    """
    boxes = []
    map_h, map_w = pred_class_map.shape
    cell_h = max(1, map_h // SUB_TILE_GRID)
    cell_w = max(1, map_w // SUB_TILE_GRID)

    # Level-0 size of one pixel in the (downsampled) class map
    px_size_l0 = downsample * (SEGMENTATION_PATCH_SIZE / map_w)

    # Overlap converted from tile pixels to class-map pixels
    skip_x_map = int(skip_x * map_w / SEGMENTATION_PATCH_SIZE)
    skip_y_map = int(skip_y * map_h / SEGMENTATION_PATCH_SIZE)

    for row in range(SUB_TILE_GRID):
        for col in range(SUB_TILE_GRID):
            y0, y1 = row * cell_h, min((row + 1) * cell_h, map_h)
            x0, x1 = col * cell_w, min((col + 1) * cell_w, map_w)
            # Trim away the part already covered by the previous tile
            y0, x0 = max(y0, skip_y_map), max(x0, skip_x_map)
            if y0 >= y1 or x0 >= x1:
                continue
            cell = pred_class_map[y0:y1, x0:x1]
            if cell.size == 0:
                continue

            if np.mean(cell == SEGMENTATION_TUMOR_CLASS_INDEX) < TUMOR_FRACTION_THRESHOLD:
                continue

            box_x = loc_x + int(x0 * px_size_l0)
            box_y = loc_y + int(y0 * px_size_l0)
            box_w = int((x1 - x0) * px_size_l0)
            box_h = int((y1 - y0) * px_size_l0)
            boxes.append((box_x, box_y, box_w, box_h))

    return boxes


def _generate_annotated_thumbnail_base64(
    slide: "openslide.OpenSlide",
    colored_sub_boxes: list,
    max_size: int = 768,
) -> str:
    """
    Generate a base64-encoded JPEG thumbnail of the whole slide with boxes
    drawn over every fine-grained sub-region flagged as Tumor during
    segmentation, colored by that region's classified tumor subtype.

    colored_sub_boxes is a list of (x, y, w, h, color_rgb) in level-0 slide
    coordinates, where color_rgb is an (R, G, B) tuple.
    """
    thumbnail = slide.get_thumbnail((max_size, max_size)).convert("RGB")
    thumb_w, thumb_h = thumbnail.size
    slide_w, slide_h = slide.level_dimensions[0]

    # Scale factor from level-0 slide coordinates down to thumbnail coordinates
    scale_x = thumb_w / slide_w
    scale_y = thumb_h / slide_h

    thumb_array = np.array(thumbnail)

    for box_x, box_y, box_w, box_h, color_rgb in colored_sub_boxes:
        tx = int(box_x * scale_x)
        ty = int(box_y * scale_y)
        x2 = min(thumb_w - 1, tx + max(2, int(box_w * scale_x)))
        y2 = min(thumb_h - 1, ty + max(2, int(box_h * scale_y)))
        # thumb_array is RGB (built from a PIL .convert("RGB") image), so the
        # color tuple should be written directly without BGR conversion —
        # converting to BGR here would write swapped channels into an
        # already-RGB array, producing incorrect colors.
        cv2.rectangle(thumb_array, (tx, ty), (x2, y2), color_rgb, thickness=3)

    annotated = PILImage.fromarray(thumb_array)
    buffer = io.BytesIO()
    annotated.save(buffer, format="JPEG", quality=88)
    encoded = base64.b64encode(buffer.getvalue()).decode("utf-8")
    return f"data:image/jpeg;base64,{encoded}"


def _tile_starts(length: int, patch_size: int) -> list:
    """
    Start positions that cover 0..length with patch_size tiles, all fully
    inside the slide. e.g. length=1300, patch=512 -> [0, 512, 788]
    """
    if length < patch_size:
        return []
    starts = list(range(0, length - patch_size + 1, patch_size))
    if starts[-1] + patch_size < length:
        starts.append(length - patch_size)
    return starts


def _run_segmentation_grid(slide: "openslide.OpenSlide") -> tuple:
    """
    Walk the slide in a grid at SEGMENTATION_LEVEL, run the segmentation
    model on each tile, and return:
      - tumor_tile_coords: level-0 (x, y) of every tile whose DOMINANT
        predicted pixel class is Tumor (used for tile counting and as the
        center point for classification crops, same as before)
      - sub_boxes_by_tile: dict mapping each (x, y) in tumor_tile_coords to
        the list of finer-grained (x, y, w, h) sub-boxes within that tile,
        derived from its per-pixel class map. Kept separate per tile (not
        flattened) so each tile's boxes can later be colored according to
        that same tile's classification result.
      - tumor_mask: a full-slide binary mask (uint8, 0/255) at
        SEGMENTATION_LEVEL resolution, where each pixel is 255 if that
        pixel's per-tile class map said Tumor, else 0. Used to draw a
        smooth polygon outline of the actual tumor region (as opposed to
        the box-grid annotation), via cv2.findContours on this mask.
    """
    tumor_tile_coords = []
    sub_boxes_by_tile = {}

    level = SEGMENTATION_LEVEL
    patch_size = SEGMENTATION_PATCH_SIZE
    downsample = slide.level_downsamples[level]
    level_w, level_h = slide.level_dimensions[level]

    # Full-slide mask at segmentation-level resolution. This level is
    # already heavily downsampled from level-0, so even a full-slide mask
    # here is small enough to comfortably hold in memory (unlike trying to
    # build a level-0 resolution mask, which could be gigabytes for a large
    # whole-slide image).
    tumor_mask = np.zeros((level_h, level_w), dtype=np.uint8)

    seg_learner, _ = load_models()
    stats = seg_learner.data.stats

    with torch.no_grad():
        # The last row/column is shifted back to end exactly at the slide
        # edge, so the whole slide is covered without reading past it
        # (reading past the edge gives padding data and false tumor strips)
        for y in _tile_starts(level_h, patch_size):
            for x in _tile_starts(level_w, patch_size):
                # location for read_region must be in level-0 coordinates
                loc_x = int(x * downsample)
                loc_y = int(y * downsample)

                region = slide.read_region(
                    location=(loc_x, loc_y), level=level, size=(patch_size, patch_size)
                )
                rgb = np.array(region.convert("RGB"), dtype=np.float32) / 255.0

                # Skip near-blank background tiles cheaply before running the model
                gray = cv2.cvtColor((rgb * 255).astype(np.uint8), cv2.COLOR_RGB2GRAY)
                if gray.mean() > 240:
                    continue

                tensor = _normalize_patch(rgb, stats).unsqueeze(0).to(_device)
                # Fastai v1 DynamicUnet uses stateful forward hooks; guard per-process inference
                with _segmentation_lock:
                    pred = seg_learner.model(tensor)
                # Per-pixel class map for this tile (H x W), not a single scalar
                pred_class_map = torch.softmax(pred, dim=1).argmax(dim=1).squeeze(0).cpu().numpy()

                # Write this tile's tumor pixels into the full-slide mask,
                # regardless of whether the tile's DOMINANT class is tumor —
                # this keeps the polygon outline faithful to the actual
                # per-pixel prediction rather than only the tiles that
                # happened to be tumor-dominant overall.
                tile_tumor_pixels = (pred_class_map == SEGMENTATION_TUMOR_CLASS_INDEX)
                tumor_mask[y:y + patch_size, x:x + patch_size][tile_tumor_pixels] = 255

                if tile_tumor_pixels.mean() >= TUMOR_FRACTION_THRESHOLD:
                    tile_key = (loc_x, loc_y)
                    tumor_tile_coords.append(tile_key)
                    # Overlap with the previous tile (only non-zero for the
                    # shifted edge tiles), e.g. x=788, patch=512 -> 236
                    sub_boxes_by_tile[tile_key] = _find_tumor_sub_boxes(
                        pred_class_map, loc_x, loc_y, downsample,
                        skip_x=(-x) % patch_size, skip_y=(-y) % patch_size
                    )

    return tumor_tile_coords, sub_boxes_by_tile, tumor_mask


def _generate_polygon_annotated_thumbnail_base64(
    slide: "openslide.OpenSlide",
    tumor_mask: np.ndarray,
    max_size: int = 768,
) -> Optional[str]:
    """
    Generate a base64-encoded JPEG thumbnail with a smooth polygon outline
    traced around the actual tumor region(s), using cv2.findContours on the
    full-slide tumor_mask. This is a separate visualization from the
    box-grid annotation — it shows the tumor area as a continuous outline
    rather than a set of discrete rectangles.

    Returns None if no tumor pixels exist in the mask (nothing to outline),
    so the caller can skip adding this image to the report entirely.
    """
    if not np.any(tumor_mask):
        return None

    # Light smoothing before contour detection so the outline isn't jagged
    # from individual misclassified pixels — a small closing operation
    # merges nearby tumor pixels into more continuous regions first.
    kernel = np.ones((5, 5), np.uint8)
    smoothed_mask = cv2.morphologyEx(tumor_mask, cv2.MORPH_CLOSE, kernel)

    contours, _ = cv2.findContours(smoothed_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None

    # Discard tiny contours (a handful of stray pixels), which would
    # otherwise clutter the outline with noise unrelated to the real
    # tumor region(s)
    min_contour_area = 50  # in mask-resolution pixels, not level-0 pixels
    contours = [c for c in contours if cv2.contourArea(c) >= min_contour_area]
    if not contours:
        return None

    thumbnail = slide.get_thumbnail((max_size, max_size)).convert("RGB")
    thumb_w, thumb_h = thumbnail.size
    mask_h, mask_w = tumor_mask.shape

    # Scale factor from mask resolution (SEGMENTATION_LEVEL) to thumbnail coordinates
    scale_x = thumb_w / mask_w
    scale_y = thumb_h / mask_h

    thumb_array = np.array(thumbnail)

    outline_color = (255, 0, 0)  # solid red outline, distinct from the
    # per-subtype colors used on the box-grid thumbnail, since this image
    # is meant to show "where the tumor is" as a single region, not a
    # subtype breakdown
    for contour in contours:
        scaled_contour = contour.astype(np.float32)
        scaled_contour[:, 0, 0] *= scale_x
        scaled_contour[:, 0, 1] *= scale_y
        scaled_contour = scaled_contour.astype(np.int32)
        cv2.drawContours(thumb_array, [scaled_contour], -1, outline_color, thickness=3)

    annotated = PILImage.fromarray(thumb_array)
    buffer = io.BytesIO()
    annotated.save(buffer, format="JPEG", quality=88)
    encoded = base64.b64encode(buffer.getvalue()).decode("utf-8")
    return f"data:image/jpeg;base64,{encoded}"


def _run_classification_on_tiles(slide: "openslide.OpenSlide", tumor_tile_coords: list) -> tuple:
    """
    For each tumor-flagged tile location, crop a larger patch at
    CLASSIFICATION_LEVEL/CLASSIFICATION_PATCH_SIZE centered on it and run
    the classification model. Returns:
      - vote_counts: dict of class index -> number of tiles that voted for it
      - class_by_tile: dict mapping each tile's (x, y) to its predicted
        class index, for tiles where the classifier agreed a tumor is
        present (class 0 / "Normal tissue" tiles are omitted from this
        dict entirely, same exclusion logic as the vote count)

    Class 0 ("Normal tissue") votes are excluded — these only occur when
    the classifier disagrees with segmentation about a given tile, and
    letting them count risks an actual tumor slide being mislabeled as
    "Normal tissue" if enough tiles disagree (see process_slide's handling
    of an empty vote_counts result for what happens if ALL tiles disagree).
    """
    patch_size = CLASSIFICATION_PATCH_SIZE
    _, clf_learner = load_models()
    stats = clf_learner.data.stats
    vote_counts: dict = {}
    class_by_tile: dict = {}

    slide_w, slide_h = slide.level_dimensions[0]
    half = patch_size // 2

    with torch.no_grad():
        for loc_x, loc_y in tumor_tile_coords:
            crop_x = max(0, min(loc_x - half, slide_w - patch_size))
            crop_y = max(0, min(loc_y - half, slide_h - patch_size))

            region = slide.read_region(
                location=(crop_x, crop_y), level=CLASSIFICATION_LEVEL, size=(patch_size, patch_size)
            )
            rgb = np.array(region.convert("RGB"), dtype=np.float32) / 255.0

            tensor = _normalize_patch(rgb, stats).unsqueeze(0).to(_device)
            with _classification_lock:
                pred = clf_learner.model(tensor)
            pred_class = torch.softmax(pred, dim=1).argmax(dim=1).item()

            if pred_class == 0:
                continue  # classifier disagrees this tile is tumor; exclude from vote

            vote_counts[pred_class] = vote_counts.get(pred_class, 0) + 1
            class_by_tile[(loc_x, loc_y)] = pred_class

    return vote_counts, class_by_tile


def _build_colored_sub_boxes(sub_boxes_by_tile: dict, class_by_tile: dict) -> list:
    """
    Flatten sub_boxes_by_tile into a single list of (x, y, w, h, color_rgb),
    coloring every sub-box within a tile according to that tile's
    classification result. Tiles with no classification result (the
    classifier disagreed and voted "Normal tissue", so they were excluded
    from class_by_tile) are skipped entirely — no box is drawn for them,
    consistent with excluding those tiles from the diagnosis itself.
    """
    colored_boxes = []
    for tile_key, boxes in sub_boxes_by_tile.items():
        predicted_class = class_by_tile.get(tile_key)
        if predicted_class is None:
            continue
        color_rgb = CLASSIFICATION_COLORS_RGB.get(predicted_class, (255, 0, 0))
        for box_x, box_y, box_w, box_h in boxes:
            colored_boxes.append((box_x, box_y, box_w, box_h, color_rgb))
    return colored_boxes


def _build_vote_chart(vote_breakdown: dict, label_to_class_index: dict) -> Drawing:
    """Horizontal bar chart of tile votes per tumor type, colored like the thumbnail boxes."""
    votes = sorted(vote_breakdown.items(), key=lambda kv: kv[1], reverse=True)
    labels = [label for label, _ in votes]
    counts = [count for _, count in votes]

    bar_space = 26
    chart_height = bar_space * len(votes)
    drawing = Drawing(450, chart_height + 20)

    chart = HorizontalBarChart()
    chart.x = 170
    chart.y = 10
    chart.width = 240
    chart.height = chart_height
    chart.data = [counts]
    chart.categoryAxis.categoryNames = labels
    chart.categoryAxis.reverseDirection = 1  # most vote on top
    chart.categoryAxis.labels.fontSize = 9
    chart.categoryAxis.labels.dx = -4
    chart.valueAxis.valueMin = 0
    chart.valueAxis.valueMax = max(counts) * 1.2  # room for the bar labels
    chart.valueAxis.visible = False
    chart.barLabelFormat = "%d"
    chart.barLabels.fontSize = 9
    chart.barLabels.nudge = 10
    chart.bars.strokeColor = None

    for i, label in enumerate(labels):
        r, g, b = CLASSIFICATION_COLORS_RGB.get(label_to_class_index.get(label), (255, 0, 0))
        chart.bars[(0, i)].fillColor = colors.Color(r / 255, g / 255, b / 255)

    drawing.add(chart)
    return drawing


def generate_pdf_report(result: dict, patient_name: str, scan_id: int) -> bytes:
    """
    Build a PDF report containing the annotated slide thumbnail and
    diagnosis details. Returns the PDF as raw bytes (not written to disk) —
    the caller streams this directly to the browser and never persists it.
    """

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter, topMargin=0.6 * inch, bottomMargin=0.6 * inch)
    styles = getSampleStyleSheet()
    story = []

    story.append(Paragraph("Vetscanner — Histopathology Scan Report", styles["Title"]))
    story.append(Spacer(1, 12))

    meta_rows = [
        ["Patient", patient_name],
        ["Scan ID", str(scan_id)],
        ["Date", datetime.now().strftime("%Y-%m-%d %H:%M")],
        ["Tumor detected", "Positive" if result["tumor_detected"] else "Negative"],
    ]
    if result["tumor_detected"] and result["diagnosis"]:
        meta_rows.append(["Diagnosis", result["diagnosis"]])
        meta_rows.append(["Confidence", f"{result['confidence_score']:.0%}"])
    meta_rows.append(["Tumor-flagged tiles", str(result["tumor_tile_count"])])

    meta_table = Table(meta_rows, colWidths=[150, 320])
    meta_table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 11),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, colors.lightgrey),
    ]))
    story.append(meta_table)
    story.append(Spacer(1, 20))

    # Embed the annotated thumbnail image, decoding the base64 data URI back to bytes
    thumbnail_data_uri = result["thumbnail"]
    base64_payload = thumbnail_data_uri.split(",", 1)[1]
    image_bytes = base64.b64decode(base64_payload)
    image_buffer = io.BytesIO(image_bytes)

    story.append(Paragraph("Slide thumbnail (tumor regions outlined by type, see legend below)", styles["Heading3"]))
    story.append(Spacer(1, 6))
    story.append(RLImage(image_buffer, width=4.5 * inch, height=4.5 * inch, kind="proportional"))
    story.append(Spacer(1, 20))

    story.append(Paragraph("Summary", styles["Heading3"]))
    story.append(Paragraph(result["message"], styles["Normal"]))

    if result.get("vote_breakdown"):
        story.append(Spacer(1, 16))
        story.append(Paragraph("Tile classification breakdown", styles["Heading3"]))

        # Reverse lookup from label text back to its class index so each
        # row can pull the matching color swatch
        label_to_class_index = {v: k for k, v in CLASSIFICATION_LABELS.items()}

        breakdown_rows = [["", "Class", "Tiles"]]
        for label, count in result["vote_breakdown"].items():
            breakdown_rows.append(["", label, str(count)])

        breakdown_table = Table(breakdown_rows, colWidths=[30, 270, 100])
        style_commands = [
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("FONTSIZE", (0, 0), (-1, -1), 10),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ]

        # Color the first cell of each data row (the swatch column) to
        # match that tumor type's annotation box color on the thumbnail
        for row_idx, label in enumerate(result["vote_breakdown"].keys(), start=1):
            class_index = label_to_class_index.get(label)
            color_rgb = CLASSIFICATION_COLORS_RGB.get(class_index, (255, 0, 0))
            swatch_color = colors.Color(color_rgb[0] / 255, color_rgb[1] / 255, color_rgb[2] / 255)
            style_commands.append(("BACKGROUND", (0, row_idx), (0, row_idx), swatch_color))
            style_commands.append(("TOPPADDING", (0, row_idx), (0, row_idx), 10))
            style_commands.append(("BOTTOMPADDING", (0, row_idx), (0, row_idx), 10))

        breakdown_table.setStyle(TableStyle(style_commands))
        story.append(breakdown_table)

        # Voting chart: one bar per tumor type, most votes on top
        story.append(Spacer(1, 16))
        story.append(Paragraph("Tile voting", styles["Heading3"]))
        story.append(_build_vote_chart(result["vote_breakdown"], label_to_class_index))

        votes = sorted(result["vote_breakdown"].items(), key=lambda kv: kv[1], reverse=True)
        total_votes = sum(count for _, count in votes)
        winner, winner_votes = votes[0]
        story.append(Spacer(1, 6))
        story.append(Paragraph(
            f"Winner: <b>{winner}</b> with {winner_votes} of {total_votes} votes ({winner_votes / total_votes:.0%})",
            styles["Normal"]
        ))

    # Polygon-outline thumbnail: a second view of the slide showing the
    # tumor region as a smooth traced outline, as opposed to the box-grid
    # annotation above. Only added if one was actually generated (it's
    # None when no tumor pixels existed at all, e.g. a fully negative scan).
    polygon_thumbnail_data_uri = result.get("polygon_thumbnail")
    if polygon_thumbnail_data_uri:
        polygon_base64_payload = polygon_thumbnail_data_uri.split(",", 1)[1]
        polygon_image_bytes = base64.b64decode(polygon_base64_payload)
        polygon_image_buffer = io.BytesIO(polygon_image_bytes)

        story.append(Spacer(1, 20))
        story.append(Paragraph("Tumor area outline (traced boundary)", styles["Heading3"]))
        story.append(Spacer(1, 6))
        story.append(RLImage(polygon_image_buffer, width=4.5 * inch, height=4.5 * inch, kind="proportional"))

    story.append(Spacer(1, 24))
    story.append(Paragraph(
        "Generated by Vetscanner. Model: CATCH dataset pretrained segmentation + classification "
        "(Wilm et al., 2022, CC BY 4.0). This report is for research/educational use and does not "
        "substitute professional veterinary pathology review.",
        styles["Italic"]
    ))

    doc.build(story)
    return buffer.getvalue()


def process_slide(svs_path: str) -> dict:
    """
    Main entry point. Takes a path to a .svs file already saved to disk and
    returns a dict with the diagnosis, confidence, tumor tile count, and a
    base64 thumbnail with tumor regions annotated, colored by predicted
    subtype. Does not delete the file — caller is responsible for cleanup.
    """
    slide = openslide.open_slide(svs_path)

    try:
        tumor_tile_coords, sub_boxes_by_tile, tumor_mask = _run_segmentation_grid(slide)
        tumor_tile_count = len(tumor_tile_coords)

        if tumor_tile_count < MIN_TUMOR_TILES_FOR_DIAGNOSIS:
            # No classification run in this branch, so there's no per-tile
            # class info to color boxes with — show the plain thumbnail
            # with no boxes drawn at all, since nothing was confidently
            # flagged as tumor in the first place.
            annotated_thumbnail_b64 = _generate_annotated_thumbnail_base64(slide, [])
            polygon_thumbnail_b64 = _generate_polygon_annotated_thumbnail_base64(slide, tumor_mask)
            return {
                "tumor_detected": False,
                "diagnosis": None,
                "confidence_score": None,
                "tumor_tile_count": tumor_tile_count,
                "thumbnail": annotated_thumbnail_b64,
                "polygon_thumbnail": polygon_thumbnail_b64,
                "message": (
                    "No significant tumor regions detected on this slide. "
                    f"Boxes are drawn only when at least {MIN_TUMOR_TILES_FOR_DIAGNOSIS} "
                    f"tumor tiles are found ({tumor_tile_count} found)."
                ),
            }

        vote_counts, class_by_tile = _run_classification_on_tiles(slide, tumor_tile_coords)

        # Classification now runs before the thumbnail is drawn, so each
        # tile's sub-boxes can be colored by that tile's predicted class
        colored_sub_boxes = _build_colored_sub_boxes(sub_boxes_by_tile, class_by_tile)
        annotated_thumbnail_b64 = _generate_annotated_thumbnail_base64(slide, colored_sub_boxes)
        polygon_thumbnail_b64 = _generate_polygon_annotated_thumbnail_base64(slide, tumor_mask)

        if not vote_counts:
            return {
                "tumor_detected": True,
                "diagnosis": None,
                "confidence_score": None,
                "tumor_tile_count": tumor_tile_count,
                "thumbnail": annotated_thumbnail_b64,
                "polygon_thumbnail": polygon_thumbnail_b64,
                "message": "Tumor regions found, but classification was inconclusive "
                           "(the classifier did not agree with any tumor tile).",
            }

        total_votes = sum(vote_counts.values())
        winning_class = max(vote_counts, key=vote_counts.get)
        confidence = vote_counts[winning_class] / total_votes

        diagnosis_label = CLASSIFICATION_LABELS.get(winning_class, "Unknown")

        return {
            "tumor_detected": True,
            "diagnosis": diagnosis_label,
            "confidence_score": round(confidence, 4),
            "tumor_tile_count": tumor_tile_count,
            "vote_breakdown": {
                CLASSIFICATION_LABELS.get(k, str(k)): v for k, v in vote_counts.items()
            },
            "thumbnail": annotated_thumbnail_b64,
            "polygon_thumbnail": polygon_thumbnail_b64,
            "message": f"Detected {diagnosis_label} with {confidence:.0%} confidence "
                       f"across {tumor_tile_count} tumor-flagged tiles.",
        }

    finally:
        slide.close()


def run_slide_pipeline(svs_path: str, patient_name: str, scan_id: str) -> Tuple[dict, bytes]:
    """
    Top-level picklable worker entry point for ProcessPoolExecutor.
    Runs slide inference and PDF report generation in a worker process and
    returns (result_dict, pdf_bytes).
    """
    result = process_slide(svs_path)
    pdf_bytes = generate_pdf_report(result, patient_name, scan_id)
    return result, pdf_bytes