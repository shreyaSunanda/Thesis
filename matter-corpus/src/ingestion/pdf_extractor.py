# import fitz  # PyMuPDF
# from typing import List, Dict, Any, Tuple
# from dataclasses import dataclass, asdict

# @dataclass
# class RichLine:
#     text: str
#     page_num: int  # 1-based index
#     font_name: str
#     font_size: float
#     is_bold: bool
#     bbox: Tuple[float, float, float, float]  # (x0, y0, x1, y1)

# class PDFExtractor:
#     """
#     Layout-aware PDF Extractor that preserves font sizes, positions,
#     and styling (boldness) to enable reliable section header detection.
#     """
#     def __init__(self, pdf_path: str):
#         self.pdf_path = pdf_path

#     def extract_rich_lines(self) -> List[RichLine]:
#         """
#         Extracts all text lines from the PDF, preserving their metadata
#         such as page number, font name, font size, boldness, and bounding box.
#         """
#         rich_lines: List[RichLine] = []
#         doc = fitz.open(self.pdf_path)
        
#         for page_idx in range(len(doc)):
#             page_num = page_idx + 1
#             page = doc[page_idx]
            
#             # Use page.get_text("dict") to get structural font and layout info
#             page_dict = page.get_text("dict")
            
#             for block in page_dict.get("blocks", []):
#                 # We only care about text blocks (type 0)
#                 if block.get("type") != 0:
#                     continue
                
#                 for line in block.get("lines", []):
#                     line_text = ""
#                     font_sizes = []
#                     font_names = []
#                     bold_flags = []
                    
#                     # Compute line bounding box
#                     lx0, ly0, lx1, ly1 = line.get("bbox", (0.0, 0.0, 0.0, 0.0))
                    
#                     for span in line.get("spans", []):
#                         span_text = span.get("text", "")
#                         line_text += span_text
                        
#                         # Store font size and name for determining the dominant styles
#                         font_sizes.append(span.get("size", 10.0))
#                         font_names.append(span.get("font", ""))
                        
#                         # Check flags for bold (usually bit 4 of flags is bold, or name contains Bold)
#                         flags = span.get("flags", 0)
#                         is_bold_flag = bool(flags & 2**4)
#                         font_name_lower = span.get("font", "").lower()
#                         is_bold_name = "bold" in font_name_lower or "black" in font_name_lower or "heavy" in font_name_lower
#                         bold_flags.append(is_bold_flag or is_bold_name)
                    
#                     # Clean the line text
#                     cleaned_text = line_text.strip()
#                     if not cleaned_text:
#                         continue
                    
#                     # Determine dominant font size, font name, and boldness for the line
#                     dominant_font_size = max(font_sizes) if font_sizes else 10.0
#                     dominant_font_name = font_names[0] if font_names else ""
#                     # If any part of the line is bold, or we classify it as bold, treat the line as bold
#                     is_bold = any(bold_flags) if bold_flags else False
                    
#                     rich_lines.append(RichLine(
#                         text=cleaned_text,
#                         page_num=page_num,
#                         font_name=dominant_font_name,
#                         font_size=dominant_font_size,
#                         is_bold=is_bold,
#                         bbox=(lx0, ly0, lx1, ly1)
#                     ))
                    
#         doc.close()
#         return rich_lines

#     def to_dict_list(self, rich_lines: List[RichLine]) -> List[Dict[str, Any]]:
#         """Utility to serialize rich lines to a JSON-compatible format."""
#         return [asdict(rl) for rl in rich_lines]




import re
import fitz  # PyMuPDF
from typing import List, Dict, Any, Tuple, Optional, Iterable
from dataclasses import dataclass, asdict, field

SOFT_HYPHEN = "\u00ad"

# A table's cell lines are replaced in the text by one line "[TABLE p63_t0]".
TABLE_PLACEHOLDER_PREFIX = "[TABLE "


@dataclass
class RichLine:
    text: str
    page_num: int  # 1-based index
    font_name: str
    font_size: float
    is_bold: bool
    bbox: Tuple[float, float, float, float]  # (x0, y0, x1, y1)


@dataclass
class TableRegion:
    """
    One table as detected on a single PDF page, before cross-page merging.
    rows[0] is the table's own first row (usually its column headings, or a
    spanning banner like "Access Modifier: Fabric Scoped"); the caption
    printed above the table ("Table 1. Vendor ID Allocations") is not part of
    rows — it is parsed into caption_number / caption_title instead.

    Most Matter tables (attribute/command/field tables, continuation pieces)
    have no caption; for those both caption fields are None.
    """
    page_num: int  # 1-based index
    bbox: Tuple[float, float, float, float]  # (x0, y0, x1, y1)
    rows: List[List[str]]
    caption_number: Optional[str] = None  # "1" for "Table 1. ..."
    caption_title: Optional[str] = None   # "Vendor ID Allocations"
    index_on_page: int = 0                # 0 = topmost table on its page
    # Pieces of this table on following pages, (page_num, bbox) each, for a
    # table that runs across a page break. Their rows are already in `rows`.
    continuation_parts: List[Tuple[int, Tuple[float, float, float, float]]] = field(default_factory=list)
    # "bit_layout" for a drawing of how bits are packed into a message (first
    # row "bit 0 | 1 | 2 | ..." or "lsb ... msb"), else None. For those,
    # bit_fields lists each field and the bits it covers, read from the drawn
    # box borders: [{"row": 1, "bit_from": 0, "bit_to": 7, "field": "Control Flags"}, ...];
    # None if the borders could not be read cleanly.
    kind: Optional[str] = None
    bit_fields: Optional[List[Dict[str, Any]]] = None

    @property
    def parts(self) -> List[Tuple[int, Tuple[float, float, float, float]]]:
        """Every (page_num, bbox) region this table covers, first page first."""
        return [(self.page_num, self.bbox)] + self.continuation_parts

    @property
    def page_end(self) -> int:
        return self.parts[-1][0]

    @property
    def key(self) -> str:
        """
        Position-based key, unique within one PDF: "p63_t0" = first table on
        PDF page 63. Used in the [TABLE ...] placeholder line until the table
        gets its final id (which, for an uncaptioned table, needs its section).
        """
        return f"p{self.page_num}_t{self.index_on_page}"

    @property
    def placeholder(self) -> str:
        """The single line that stands in for this table in the section text."""
        return f"{TABLE_PLACEHOLDER_PREFIX}{self.key}]"

    @property
    def row_count(self) -> int:
        return len(self.rows)

    @property
    def col_count(self) -> int:
        return len(self.rows[0]) if self.rows else 0

    def table_id(self, doc_name: str) -> Optional[str]:
        """
        "<doc_name>_table_<N>" for a captioned table — the same id the
        crossref extractor already emits for "Table N" mentions. None for an
        uncaptioned table: those get a section-based id once the section that
        contains them is known (section splitting).
        """
        if self.caption_number is None:
            return None
        return f"{doc_name}_table_{self.caption_number}"


# "Table 1. Vendor ID Allocations" — a caption is a whole line of its own.
TABLE_CAPTION_RE = re.compile(r'^Table\s+(\d+)\.\s+(.+)$')

# "Figure 39. ISO-DEP chaining from responder to initiator". Unlike table
# captions, figure captions are printed BELOW the figure.
FIGURE_CAPTION_RE = re.compile(r'^Figure\s+(\d+)\.\s+(.+)$')

# On the Matter 1.6 Core spec, every caption that has its table on the same
# page sits exactly 4.7pt above the table's top edge (119 of 130 captions).
MAX_CAPTION_GAP = 15.0

# The other 11 captions are the last line of their page and the table starts
# at the top of the next page (y0 ~= 36, right under the running header).
NEXT_PAGE_TABLE_MAX_TOP = 50.0

# Page body limits on the Matter 1.6 Core spec: on every content page the
# running header ("Matter Specification R1.6 ...") ends at y=30 and the
# footer ("Copyright © ...  Page N") starts at y=818. Text outside these
# limits is ignored when deciding whether a table continues across a page.
RUNNING_HEADER_BOTTOM = 30.0
FOOTER_TOP = 818.0

# Tolerance (pt) when testing whether a text span crosses a cell border.
SPAN_BORDER_TOLERANCE = 1.0

# Tolerance (pt) when matching a drawn field border in a bit-layout table to
# a bit column edge.
BIT_BORDER_TOLERANCE = 3.0


def _word_key(word: str) -> str:
    """A word as compared against the PDF's vocabulary: soft hyphens and surrounding punctuation removed."""
    return word.replace(SOFT_HYPHEN, "").strip(".,;:()\"'\u201c\u201d")


def clean_cell(cell: Optional[str]) -> str:
    """
    Normalises one table cell's text. PyMuPDF returns None for empty/merged
    cells, and keeps the cell's internal line wraps as "\\n" \u2014 including
    soft-hyphenated word breaks ("Confor\\u00ad\\nmance"), which are re-joined
    into one word here; ordinary wraps become a single space.
    """
    if cell is None:
        return ""
    text = cell.replace(SOFT_HYPHEN + "\n", "").replace(SOFT_HYPHEN, "")
    return re.sub(r"\s+", " ", text).strip()


class PDFExtractor:
    """
    Layout-aware PDF Extractor that preserves font sizes, positions,
    and styling (boldness) to enable reliable section header detection.
    """
    def __init__(self, pdf_path: str):
        self.pdf_path = pdf_path

    def extract_rich_lines(self, tables: Optional[List["TableRegion"]] = None) -> List[RichLine]:
        """
        Extracts all text lines from the PDF, preserving their metadata
        such as page number, font name, font size, boldness, and bounding box.

        If `tables` (from extract_tables()) is given, the lines that lie inside
        each table are dropped and replaced by one placeholder line
        "[TABLE <key>]" where the table was — see _replace_table_lines.
        Without it, table cells come out as separate body lines, as before.

        Soft-hyphen artifacts (U+00AD, inserted by PDF producers at optional
        hyphenation points) are cleaned up as a final pass — see
        _merge_soft_hyphenated_lines for why this matters and what it does.
        """
        rich_lines: List[RichLine] = []
        doc = fitz.open(self.pdf_path)
        
        for page_idx in range(len(doc)):
            page_num = page_idx + 1
            page = doc[page_idx]
            
            # Use page.get_text("dict") to get structural font and layout info
            page_dict = page.get_text("dict")
            
            for block in page_dict.get("blocks", []):
                # We only care about text blocks (type 0)
                if block.get("type") != 0:
                    continue
                
                for line in block.get("lines", []):
                    line_text = ""
                    font_sizes = []
                    font_names = []
                    bold_flags = []
                    
                    # Compute line bounding box
                    lx0, ly0, lx1, ly1 = line.get("bbox", (0.0, 0.0, 0.0, 0.0))
                    
                    for span in line.get("spans", []):
                        span_text = span.get("text", "")
                        line_text += span_text
                        
                        # Store font size and name for determining the dominant styles
                        font_sizes.append(span.get("size", 10.0))
                        font_names.append(span.get("font", ""))
                        
                        # Check flags for bold (usually bit 4 of flags is bold, or name contains Bold)
                        flags = span.get("flags", 0)
                        is_bold_flag = bool(flags & 2**4)
                        font_name_lower = span.get("font", "").lower()
                        is_bold_name = "bold" in font_name_lower or "black" in font_name_lower or "heavy" in font_name_lower
                        bold_flags.append(is_bold_flag or is_bold_name)
                    
                    # Clean the line text
                    cleaned_text = line_text.strip()
                    if not cleaned_text:
                        continue
                    
                    # Determine dominant font size, font name, and boldness for the line
                    dominant_font_size = max(font_sizes) if font_sizes else 10.0
                    dominant_font_name = font_names[0] if font_names else ""
                    # If any part of the line is bold, or we classify it as bold, treat the line as bold
                    is_bold = any(bold_flags) if bold_flags else False
                    
                    rich_lines.append(RichLine(
                        text=cleaned_text,
                        page_num=page_num,
                        font_name=dominant_font_name,
                        font_size=dominant_font_size,
                        is_bold=is_bold,
                        bbox=(lx0, ly0, lx1, ly1)
                    ))
                    
        doc.close()
        if tables:
            rich_lines = self._replace_table_lines(rich_lines, tables)
        return self._merge_soft_hyphenated_lines(rich_lines)

    @staticmethod
    def _replace_table_lines(rich_lines: List[RichLine], tables: List["TableRegion"]) -> List[RichLine]:
        """
        Drops every line whose centre lies inside a table's box, and puts the
        table's placeholder line where its first dropped line was. The caption
        ("Table 1. ...") is above the box, so it stays in the text.
        """
        # (table, bbox) for every region a table covers, by page — a table
        # that runs across a page break has a region on each page, but only
        # one placeholder, where its first region starts.
        regions_by_page: Dict[int, List[Tuple[TableRegion, Tuple[float, float, float, float]]]] = {}
        for t in tables:
            for page_num, bbox in t.parts:
                regions_by_page.setdefault(page_num, []).append((t, bbox))

        def containing_table(line: RichLine) -> Optional[TableRegion]:
            cx = (line.bbox[0] + line.bbox[2]) / 2
            cy = (line.bbox[1] + line.bbox[3]) / 2
            for t, (x0, y0, x1, y1) in regions_by_page.get(line.page_num, []):
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    return t
            return None

        out: List[RichLine] = []
        placed = set()
        for line in rich_lines:
            table = containing_table(line)
            if table is None:
                out.append(line)
                continue
            if table.key not in placed:
                placed.add(table.key)
                out.append(RichLine(
                    text=table.placeholder,
                    page_num=table.page_num,
                    font_name="",
                    font_size=0.0,
                    is_bold=False,
                    bbox=table.bbox,
                ))
        return out

    @staticmethod
    def _merge_soft_hyphenated_lines(rich_lines: List[RichLine]) -> List[RichLine]:
        """
        Cleans up soft-hyphen (U+00AD) artifacts.

        Matter's spec PDFs contain soft hyphens at optional hyphenation points.
        Two cases show up in practice:

          1. A soft hyphen sitting mid-word within a single extracted line
             (the hyphenation point existed but the line didn't actually
             wrap there) — these are just stripped.
          2. A soft hyphen at the very end of one extracted line, where the
             word genuinely was broken across the page's line width and
             continues at the start of the next line (e.g. "commis\u00ad" /
             "sioning") — these two lines are merged into one word, with the
             hyphen removed, so downstream header/keyword regexes don't see
             a corrupted word ("commis" and "sioning" as two unrelated
             tokens) on either side of the break.

        Ported from an equivalent fix validated on the full Matter 1.6 corpus,
        adapted here to operate over RichLine objects instead of flat text
        (this extractor tracks per-line layout metadata, so line-end soft
        hyphens are detected structurally rather than via a page-marker /
        newline text pattern).

        Note: merging across a physical page boundary (rare, but possible for
        a word broken right at the bottom of a page) keeps the first line's
        page_num/font metadata and drops the second line's own entry.
        """
        merged: List[RichLine] = []
        i = 0
        n = len(rich_lines)
        while i < n:
            line = rich_lines[i]
            text = line.text

            if (text.endswith(SOFT_HYPHEN) and i + 1 < n
                    and not rich_lines[i + 1].text.startswith(TABLE_PLACEHOLDER_PREFIX)):
                next_line = rich_lines[i + 1]
                joined_text = text[:-len(SOFT_HYPHEN)] + next_line.text.lstrip()
                merged.append(RichLine(
                    text=joined_text,
                    page_num=line.page_num,
                    font_name=line.font_name,
                    font_size=line.font_size,
                    is_bold=line.is_bold,
                    bbox=line.bbox,
                ))
                i += 2
                continue

            if SOFT_HYPHEN in text:
                line = RichLine(
                    text=text.replace(SOFT_HYPHEN, ""),
                    page_num=line.page_num,
                    font_name=line.font_name,
                    font_size=line.font_size,
                    is_bold=line.is_bold,
                    bbox=line.bbox,
                )

            merged.append(line)
            i += 1

        return merged

    def extract_tables(self, pages: Optional[Iterable[int]] = None) -> List[TableRegion]:
        """
        Detects tables with PyMuPDF's page.find_tables() (ruling-line based) and
        returns their cell grids, in page order. `pages` is an optional set of
        1-based page numbers to restrict detection to (all pages by default —
        roughly 75s on the full 1335-page Matter 1.6 Core spec).

        Pass the result to extract_rich_lines(tables=...) to replace each
        table's cell lines in the text with one placeholder line.

        A table that runs across page breaks is returned once, on its first
        page, with the rows of all its pieces (the header row the PDF repeats
        on each new page is dropped) and the later pieces in continuation_parts.

        Note: most detected tables have no "Table N." caption — Matter's
        attribute/command/field tables (ID | Name | Type | Constraint ...) and
        the continuation of a table onto the next page are uncaptioned, so
        nothing here filters on captions.

        Captions are always printed above their table. Normally the table
        starts right under the caption; when the caption is the last line of
        a page, the table is the first thing on the next page (so to match
        such a caption, `pages` must include that next page too).

        Diagrams drawn with vector lines (e.g. the NFC/ISO-DEP sequence
        diagrams, Figures 37-41) form a grid of lines that find_tables()
        mistakes for a table. Such a "table" has a "Figure N." caption right
        below it — a real table never does — so it is dropped.
        """
        tables: List[TableRegion] = []
        doc = fitz.open(self.pdf_path)
        page_nums = sorted(pages) if pages is not None else range(1, len(doc) + 1)

        # Pass 1: find the table grids on every page. Pass 2 (below) reads
        # their cells, which needs the PDF's vocabulary (see _cell_text) --
        # and that needs to know which words lie inside tables.
        found = []
        for page_num in page_nums:
            page = doc[page_num - 1]
            found.append((page_num, page, page.find_tables().tables))
        vocabulary = self._document_words(
            doc, {page_num: [t.bbox for t in page_found] for page_num, _, page_found in found})

        # Caption left at the bottom of the previous page with no table under it.
        orphan_caption: Optional[Tuple[int, str, str]] = None  # (page_num, number, title)
        # Table that ended the previous page with no text after it — it may
        # continue at the top of this page.
        open_table: Optional[Tuple[int, TableRegion]] = None  # (page_num, table)

        for page_num, page, page_found in found:
            page_tables: List[TableRegion] = []
            char_lines = self._char_lines(page)
            drawings = None     # vector lines of the page, read only if a bit layout needs them
            for table in page_found:
                # Cell text is read from the characters whose centre lies in
                # the cell, not with table.extract(): extract() treats the
                # low-lying "_" as a second line of text and moves it
                # ("UNSUPPORTED_COMMAND" -> "UNSUPPORTED COMMAND _"), while
                # page.get_textbox() pulls in letters that only touch the cell
                # from its neighbour ("Invoke" -> "Invoke A").
                rows = [[clean_cell(self._cell_text(char_lines, cell, vocabulary))
                         if cell is not None else ""
                         for cell in table_row.cells]
                        for table_row in table.rows]
                rows = self._merge_spanning_cells(page, table, rows, char_lines)
                kind, bit_fields = None, None
                if self._is_bit_layout(rows):
                    kind = "bit_layout"
                    if drawings is None:
                        drawings = page.get_drawings()
                    bit_fields = self._read_bit_fields(table, rows, char_lines, drawings)
                # Drop rows where every cell is empty (ruling-line artifacts).
                rows = [row for row in rows if any(row)]
                if not rows:
                    continue
                page_tables.append(TableRegion(
                    page_num=page_num,
                    bbox=tuple(table.bbox),
                    rows=rows,
                    kind=kind,
                    bit_fields=bit_fields,
                ))

            # Drop diagrams mistaken for tables: a figure caption right below.
            figure_captions = self._find_captions(page, FIGURE_CAPTION_RE)
            page_tables = [
                t for t in page_tables
                if not any(0 <= cap_bbox[1] - t.bbox[3] <= MAX_CAPTION_GAP
                           for cap_bbox, _, _ in figure_captions)
            ]
            page_tables.sort(key=lambda t: t.bbox[1])
            for idx, t in enumerate(page_tables):
                t.index_on_page = idx

            # A caption orphaned at the bottom of the previous page belongs to
            # the table at the top of this page.
            if orphan_caption is not None:
                prev_page, number, title = orphan_caption
                if (prev_page == page_num - 1 and page_tables
                        and page_tables[0].bbox[1] <= NEXT_PAGE_TABLE_MAX_TOP):
                    page_tables[0].caption_number = number
                    page_tables[0].caption_title = title
                orphan_caption = None

            for cap_bbox, number, title in self._find_captions(page, TABLE_CAPTION_RE):
                below = [t for t in page_tables
                         if t.caption_number is None
                         and 0 <= t.bbox[1] - cap_bbox[3] <= MAX_CAPTION_GAP]
                if below:
                    target = min(below, key=lambda t: t.bbox[1])
                    target.caption_number = number
                    target.caption_title = title
                elif not any(t.bbox[1] > cap_bbox[3] for t in page_tables):
                    orphan_caption = (page_num, number, title)

            # Join a table that runs across the page break: the previous page
            # ended with a table and no text after it, and this page starts
            # with an uncaptioned table, no text before it, same column count.
            body_lines = self._body_line_boxes(page)
            last_region: Optional[Tuple[TableRegion, Tuple[float, float, float, float]]] = None
            if page_tables:
                last_region = (page_tables[-1], page_tables[-1].bbox)
            if (open_table is not None and open_table[0] == page_num - 1 and page_tables):
                prev, first = open_table[1], page_tables[0]
                text_above = any(b[3] <= first.bbox[1] + 1 for b in body_lines)
                if (not text_above and first.caption_number is None
                        and first.col_count == prev.col_count):
                    rows = first.rows
                    # The PDF repeats the header row on the new page.
                    if rows[0] == prev.rows[0]:
                        rows = rows[1:]
                    prev.rows.extend(rows)
                    prev.continuation_parts.append((page_num, first.bbox))
                    if prev.kind == "bit_layout":
                        if prev.bit_fields is not None and first.bit_fields is not None:
                            offset = max((f["row"] for f in prev.bit_fields), default=0)
                            prev.bit_fields.extend(dict(f, row=f["row"] + offset)
                                                   for f in first.bit_fields)
                        else:
                            prev.bit_fields = None
                    page_tables.pop(0)
                    if last_region[0] is first:
                        last_region = (prev, first.bbox)

            open_table = None
            if last_region is not None:
                owner, bbox = last_region
                if not any(b[1] >= bbox[3] - 1 for b in body_lines):
                    open_table = (page_num, owner)

            tables.extend(page_tables)

        doc.close()
        return tables

    def printed_page_numbers(self) -> Dict[int, int]:
        """
        Maps PDF file page -> page number printed in the footer ("Page 59").
        In Matter 1.6 Core the printed number is the file page minus 4 on
        every page from PDF p5 on; the cover pages (PDF p1-4) have none and
        are left out of the map.
        """
        numbers: Dict[int, int] = {}
        doc = fitz.open(self.pdf_path)
        for page_idx in range(len(doc)):
            for block in doc[page_idx].get_text("dict").get("blocks", []):
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    if line["bbox"][1] < FOOTER_TOP - 1:
                        continue
                    text = "".join(s.get("text", "") for s in line.get("spans", [])).strip()
                    match = re.fullmatch(r"Page\s+(\d+)", text)
                    if match:
                        numbers[page_idx + 1] = int(match.group(1))
        doc.close()
        return numbers

    @staticmethod
    def _is_bit_layout(rows: List[List[str]]) -> bool:
        """
        First row "bit 0 | 1 | 2 | ..." (BTP/PAFTP formats) or "lsb ... msb"
        (Table 58). Flag tables numbered downwards ("bit 7 | 6 | ... | 0",
        e.g. Table 13), one flag per column, are ordinary grids and excluded.
        """
        first = [c for c in rows[0] if c] if rows else []
        if not first:
            return False
        return (re.match(r'^bit\s*0$', first[0]) is not None
                or "lsb" in first or "msb" in " ".join(first))

    @staticmethod
    def _read_bit_fields(table, rows: List[List[str]], char_lines, drawings) -> Optional[List[Dict[str, Any]]]:
        """
        Reads a bit-layout drawing as a list of fields. Every narrow column
        of the grid is one bit (column k = bit k, counted from the table's
        left edge). In each field row, the vertical lines drawn across that
        row are the borders of its boxes; a box from column a up to column b
        is a field covering bits a..b-1, named by the text inside it.

        Rows holding only bit numbers ("0 ... 7", "0 2 0 ... 15") are labels,
        not fields. Returns None (rather than a guess) if the header's bit
        numbers don't match the column positions, a border falls between
        columns, or a field row has no named box.
        """
        edges = [c[0] for c in table.rows[0].cells if c is not None] + [table.bbox[2]]
        ncols = len(edges) - 1
        if ncols < 8:
            return None
        number = re.compile(r'^(?:bit\s*)?(\d+)$')

        def column_at(x: float) -> Optional[int]:
            k = min(range(len(edges)), key=lambda i: abs(edges[i] - x))
            return k if abs(edges[k] - x) <= BIT_BORDER_TOLERANCE else None

        def borders(y0: float, y1: float) -> List[float]:
            xs = []
            for d in drawings:
                for item in d["items"]:
                    if item[0] == "l":
                        a, b = item[1], item[2]
                        if abs(a.x - b.x) < 0.5 and min(a.y, b.y) <= y0 + 2 and max(a.y, b.y) >= y1 - 2:
                            xs.append(a.x)
                    elif item[0] == "re":
                        r = item[1]
                        if r.width < 1.5 and r.y0 <= y0 + 2 and r.y1 >= y1 - 2:
                            xs.append((r.x0 + r.x1) / 2)
            return xs

        fields: List[Dict[str, Any]] = []
        field_row = 0
        for row_idx, (table_row, cells) in enumerate(zip(table.rows, rows)):
            numbers = [(k, number.match(c)) for k, c in enumerate(cells) if c]
            if all(m for _, m in numbers):
                # Bit-number labels: bit n under column n, or n under column
                # n+8*byte when numbered per byte (Table 58).
                if field_row == 0 and not all(int(m.group(1)) in (k, k % 8) for k, m in numbers):
                    return None
                continue
            if row_idx == 0:
                continue        # "lsb  Byte 0  msb  Byte 1 ..." header
            field_row += 1
            y0, y1 = table_row.bbox[1], table_row.bbox[3]
            found = [column_at(x) for x in borders(y0, y1)]
            if any(k is None for k in found):
                return None
            cols = sorted({0, ncols} | set(found))
            named = 0
            for a, b in zip(cols, cols[1:]):
                text = clean_cell(PDFExtractor._cell_text(char_lines, (edges[a] + 1, y0, edges[b] - 1, y1)))
                if text:
                    named += 1
                    fields.append({"row": field_row, "bit_from": a, "bit_to": b - 1, "field": text})
            if named == 0:
                return None
        return fields or None

    @staticmethod
    def _char_lines(page) -> List[Tuple[Tuple[float, float, float, float], list]]:
        """(line bbox, characters) for every text line on the page, in reading order."""
        lines = []
        for block in page.get_text("rawdict").get("blocks", []):
            for line in block.get("lines", []):
                chars = [c for span in line.get("spans", []) for c in span.get("chars", [])]
                if chars:
                    lines.append((tuple(line["bbox"]), chars))
        return lines

    @staticmethod
    def _cell_text(char_lines, rect, vocabulary: Optional[Tuple[set, set]] = None) -> str:
        """
        Text of the characters whose centre lies inside `rect`, one output
        line per PDF text line. Underscores stay in place, and a letter that
        only overlaps the cell border belongs to the cell its centre is in.

        A narrow column can force a long identifier onto two lines with no
        hyphen ("ExpiryLengt" / "hSeconds", PDF p884). Such a break is joined
        without a space when (1) the first line is a single word that runs up
        to the cell's right edge, (2) the next line starts with a letter or
        digit, (3) the joined word occurs somewhere in the PDF, and (4) at
        least one of the two pieces is not a word of the PDF's text outside
        tables. `vocabulary` = (all words, words outside tables).
        A normal wrap at a space keeps its space: "Bit" / "index" fails (3)
        ("Bitindex" is not a word), "Protocol" / "Code" fails (4) (both are
        words, even though "ProtocolCode" is one too).
        """
        x0, y0, x1, y1 = rect
        parts: List[str] = []
        prev_end: Optional[Tuple[float, float]] = None   # (x1 of last char, its width)
        for (lx0, ly0, lx1, ly1), chars in char_lines:
            if lx1 < x0 or lx0 > x1 or ly1 < y0 or ly0 > y1:
                continue
            inside = [c for c in chars
                      if x0 <= (c["bbox"][0] + c["bbox"][2]) / 2 <= x1
                      and y0 <= (c["bbox"][1] + c["bbox"][3]) / 2 <= y1]
            text = "".join(c["c"] for c in inside)
            if not text.strip():
                continue
            visible = [c for c in inside if c["c"].strip()]
            if parts and vocabulary and prev_end is not None:
                prev = parts[-1].strip()
                nxt = text.strip()
                gap = x1 - prev_end[0]
                all_words, prose_words = vocabulary
                first, second = _word_key(prev), _word_key(nxt.split()[0])
                if (" " not in prev and prev[-1].isalnum() and nxt[0].isalnum()
                        and gap < 2 * prev_end[1] + 4
                        and _word_key(prev + nxt.split()[0]) in all_words
                        and (first not in prose_words or second not in prose_words)):
                    parts[-1] = prev + nxt
                    prev_end = (visible[-1]["bbox"][2], visible[-1]["bbox"][2] - visible[-1]["bbox"][0])
                    continue
            parts.append(text)
            prev_end = (visible[-1]["bbox"][2], visible[-1]["bbox"][2] - visible[-1]["bbox"][0])
        return "\n".join(parts)

    @staticmethod
    def _document_words(doc, table_boxes: Dict[int, list]) -> Tuple[set, set]:
        """
        (every word of the PDF, the words outside the tables in `table_boxes`
        {page_num: [bbox, ...]}), punctuation around words stripped and soft
        hyphens removed.
        """
        all_words, prose_words = set(), set()
        for page_idx in range(len(doc)):
            boxes = table_boxes.get(page_idx + 1, [])
            for x0, y0, x1, y1, word, *_ in doc[page_idx].get_text("words"):
                key = _word_key(word)
                all_words.add(key)
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                if not any(bx0 <= cx <= bx1 and by0 <= cy <= by1 for bx0, by0, bx1, by1 in boxes):
                    prose_words.add(key)
        return all_words, prose_words

    @staticmethod
    def _body_line_boxes(page) -> List[Tuple[float, float, float, float]]:
        """Boxes of the non-empty text lines between the running header and the footer."""
        boxes = []
        for block in page.get_text("dict").get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                if not "".join(s.get("text", "") for s in line.get("spans", [])).strip():
                    continue
                x0, y0, x1, y1 = line["bbox"]
                if y0 > RUNNING_HEADER_BOTTOM and y1 < FOOTER_TOP:
                    boxes.append((x0, y0, x1, y1))
        return boxes

    @staticmethod
    def _find_captions(page, caption_re) -> List[Tuple[Tuple[float, float, float, float], str, str]]:
        """
        Returns (bbox, number, title) for every caption line on the page that
        matches caption_re (TABLE_CAPTION_RE or FIGURE_CAPTION_RE), top to bottom.
        """
        captions = []
        for block in page.get_text("dict").get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                text = clean_cell("".join(s.get("text", "") for s in line.get("spans", [])))
                match = caption_re.match(text)
                if match:
                    captions.append((tuple(line["bbox"]), match.group(1), match.group(2).strip()))
        captions.sort(key=lambda c: c[0][1])
        return captions

    @staticmethod
    def _merge_spanning_cells(page, table, rows: List[List[str]], char_lines) -> List[List[str]]:
        """
        Repairs cells that find_tables() cut apart. Some cells span several
        columns — banners like "Access Modifier: Fabric Scoped" or "TLV Type:
        Structure", group headings like "Threat Description" — and some rows
        get an extra column border that isn't drawn ("Return AtomicResponse"
        split as "Return" | "AtomicResponse"). find_tables() slices that text
        at the column borders, often mid-word: ["Access Modif", "ier: Fabric
        Sc", "oped", ...].

        The signal used: a run of text (one PDF span) that physically crosses
        a cell border. Those cells are joined back into one — the text is
        re-read from the PDF over the joined area (so spaces at the cut points
        survive), put in the first cell, and the others are emptied so every
        row keeps the same number of cells.

        Adjacent cells whose text merely shares a baseline (e.g. "Octet
        String, ... 00 01 02 03 04" | "10 05 00 01 02 03 04") are left alone,
        since neither span crosses the border between them.
        """
        for row_idx, (row, table_row) in enumerate(zip(rows, table.rows)):
            cells = table_row.cells  # (x0, y0, x1, y1), or None for a merged cell
            row_rect = fitz.Rect(table_row.bbox)

            # Ranges of cell indices joined by a border-crossing span.
            ranges = []
            for block in page.get_text("dict", clip=row_rect).get("blocks", []):
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        if not span.get("text", "").strip():
                            continue
                        x0, x1 = span["bbox"][0], span["bbox"][2]
                        hit = [i for i, c in enumerate(cells)
                               if c is not None
                               and c[0] < x1 - SPAN_BORDER_TOLERANCE
                               and c[2] > x0 + SPAN_BORDER_TOLERANCE]
                        if len(hit) >= 2:
                            ranges.append((min(hit), max(hit)))
            if not ranges:
                continue

            # Union overlapping ranges, then rebuild each joined group.
            ranges.sort()
            merged = [list(ranges[0])]
            for lo, hi in ranges[1:]:
                if lo <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], hi)
                else:
                    merged.append([lo, hi])

            new_row = list(row)
            for lo, hi in merged:
                area = fitz.Rect(cells[lo][0], row_rect.y0, cells[hi][2], row_rect.y1)
                new_row[lo] = clean_cell(PDFExtractor._cell_text(char_lines, tuple(area)))
                for i in range(lo + 1, hi + 1):
                    new_row[i] = ""
            rows[row_idx] = new_row
        return rows

    def to_dict_list(self, rich_lines: List[RichLine]) -> List[Dict[str, Any]]:
        """Utility to serialize rich lines to a JSON-compatible format."""
        return [asdict(rl) for rl in rich_lines]
