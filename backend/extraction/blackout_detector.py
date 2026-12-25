import pymupdf
import numpy as np


class BlackoutDetector:

    def __init__(self, page, scale=2):

        self.page = page
        self.scale = scale
        self.page_rect = page.rect

        self.black_rectangles = []
        self.redaction_rectangles = []

        self.image = None

        # Rotated pages require additional
        # coordinate handling
        if page.rotation != 0:
            return

        self.detect_vector_blackouts()
        self.detect_redactions()
        self.render_page()


    # ==========================================
    # 1. VECTOR BLACKOUT DETECTION
    # ==========================================

    def detect_vector_blackouts(self):

        def is_rectangular_path(drawing):

            items = drawing.get("items", [])

            # Detect rectangles constructed
            # from three or four lines
            if len(items) not in (3, 4):
                return False

            if not all(
                item[0] == "l"
                for item in items
            ):
                return False

            rect = pymupdf.Rect(drawing["rect"])

            # Ignore thin table borders
            if rect.width < 3 or rect.height < 3:
                return False

            corners = set()

            for _, start, end in items:

                # Check horizontal or vertical lines
                if (
                    abs(start.x - end.x) > 0.25
                    and abs(start.y - end.y) > 0.25
                ):

                    return False

                for point in (start, end):

                    if abs(point.x - rect.x0) <= 0.25:

                        x = 0

                    elif abs(point.x - rect.x1) <= 0.25:

                        x = 1

                    else:

                        return False

                    if abs(point.y - rect.y0) <= 0.25:

                        y = 0

                    elif abs(point.y - rect.y1) <= 0.25:

                        y = 1

                    else:

                        return False

                    corners.add((x, y))

            return len(corners) == 4


        drawings = self.page.get_drawings()

        for drawing in drawings:

            fill = drawing.get("fill")

            if fill is None:
                continue

            opacity = drawing.get(
                "fill_opacity", 1
            )

            # Ignore light or transparent shapes
            if max(fill) >= 0.22 or opacity < 0.85:
                continue

            # Case 1: Standard rectangle commands
            for item in drawing.get("items", []):

                if item[0] == "re":

                    rect = pymupdf.Rect(item[1])

                    if rect.width >= 3 and rect.height >= 3:

                        self.black_rectangles.append(rect)

            # Case 2: Filled rectangles constructed
            # using connected lines

            if is_rectangular_path(drawing):

                rect = pymupdf.Rect(drawing["rect"])

                self.black_rectangles.append(rect)


    # ==========================================
    # 2. REDACTION ANNOTATION DETECTION
    # ==========================================

    def detect_redactions(self):

        for annotation in self.page.annots() or []:

            if annotation.type[1] == "Redact":

                self.redaction_rectangles.append(
                    annotation.rect
                )


    # ==========================================
    # 3. RENDER PAGE AS GRAYSCALE IMAGE
    # ==========================================

    def render_page(self):

        matrix = pymupdf.Matrix(
            self.scale,
            self.scale
        )

        pixmap = self.page.get_pixmap(
            matrix=matrix,
            colorspace=pymupdf.csGRAY,
            alpha=False,
            annots=True
        )

        self.image = np.frombuffer(
            pixmap.samples,
            dtype=np.uint8
        ).reshape(
            pixmap.height,
            pixmap.width
        )

        self.origin_x = pixmap.x
        self.origin_y = pixmap.y


    # ==========================================
    # 4. INSPECT AN INDIVIDUAL CELL
    # ==========================================

    def inspect_cell(self, cell_rect):

        rect = pymupdf.Rect(cell_rect)

        if self.image is None:

            return "REVIEW"

        cell_area = rect.get_area()

        if cell_area <= 0:

            return "REVIEW"

        # Reject cells outside the page
        intersection = rect & self.page_rect

        if intersection.get_area() < cell_area * 0.99:

            return "REVIEW"

        # Check explicit redaction annotations
        for redaction in self.redaction_rectangles:

            overlap = (
                rect & redaction
            ).get_area()

            if overlap > 0:

                return "MASKED"

        # Check black vector rectangles
        for black_rect in self.black_rectangles:

            overlap = (
                rect & black_rect
            ).get_area()

            overlap_ratio = overlap / cell_area

            if overlap_ratio >= 0.04:

                return "MASKED"

        # ======================================
        # Convert PDF coordinates to pixels
        # Exclude thin table borders
        # ======================================

        x0 = max(
            0,
            int((rect.x0 + 1) * self.scale)
            - self.origin_x
        )

        y0 = max(
            0,
            int((rect.y0 + 1) * self.scale)
            - self.origin_y
        )

        x1 = min(
            self.image.shape[1],
            int((rect.x1 - 1) * self.scale)
            - self.origin_x
        )

        y1 = min(
            self.image.shape[0],
            int((rect.y1 - 1) * self.scale)
            - self.origin_y
        )

        if x1 <= x0 or y1 <= y0:

            return "REVIEW"

        cell_image = self.image[y0:y1, x0:x1]

        if cell_image.size == 0:

            return "REVIEW"

        # Identify near-black pixels
        dark_pixels = cell_image < 65

        dark_ratio = dark_pixels.mean()

        # Detect mostly black cells
        if dark_ratio >= 0.38:

            return "MASKED"

        # ======================================
        # Detect thick horizontal black strips
        # ======================================

        row_coverage = dark_pixels.mean(axis=1)

        dark_rows = row_coverage >= 0.65

        consecutive_rows = 0

        required_rows = max(
            3,
            int(cell_image.shape[0] * 0.12)
        )

        for is_dark in dark_rows:

            if is_dark:

                consecutive_rows += 1

                if consecutive_rows >= required_rows:

                    return "MASKED"

            else:

                consecutive_rows = 0

        return "CLEAR"