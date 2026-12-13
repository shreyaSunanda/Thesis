"""
Table handling in PDFExtractor.extract_tables():
  Step 1 - find tables on a page and return their cleaned cell grids.
  Step 2 - match each table to its "Table N. Title" caption (same page, or
           orphaned at the bottom of the previous page), give captioned tables
           an id, re-join cells that find_tables() cut apart, and drop line
           diagrams mistaken for tables.
  Step 3 - extract_rich_lines(tables=...) replaces each table's cell lines
           with one "[TABLE p<page>_t<n>]" line.
  Step 4 - a table that runs across page breaks is joined into one table
           (repeated header row dropped), with one placeholder.
  Step 5 - each table is linked to the section whose text holds its
           placeholder, gets its final id (core_table_N / <section>_table_k),
           and its words count toward that section's ranking score.
  Step 7 - "Table N" references resolve to the real table and the section
           containing it (captions are not references), references inside
           table cells are found, and the dependency graph links to the
           table's section.
  Step 8 - in the LLM context each "[TABLE <id>]" line is replaced by the
           table's markdown.
  Step 7 - "Table N" references resolve to the real table and its section
           (captions are not references); references inside table cells count.

The real-PDF tests use pages of the Matter 1.6 Core Specification that were
checked by hand; they are skipped when the (gitignored) PDF isn't present.
Pages are given as "PDF p<file page> (printed p. <footer page>)"; the code's
page_num is always the file page. In this PDF, printed = file page - 4.

The whole-document check (every caption matched exactly once) takes ~80s and
only runs with FULL_PDF_TESTS=1.
"""
import json
import os
from pathlib import Path

import pytest

from src.build_corpus import table_markdown, table_records
from src.ingestion.pdf_extractor import PDFExtractor, RichLine, TableRegion, clean_cell
from src.parsing.section_splitter import SectionSplitter
from src.generation.context import build_context, expand_tables, load_tables, render_context
from src.parsing.crossref_extractor import CrossRefExtractor
from src.parsing.dependency_graph import build_dependency_graph
from src.parsing.table_linker import link_tables, table_text_by_section
from src.parsing.crossref_extractor import CrossRefExtractor
from src.parsing.dependency_graph import build_dependency_graph
from src.ranking.candidate_ranker import rank_candidates

CORE_PDF = Path(__file__).resolve().parent.parent / "data/raw_pdfs/Matter-1.6-Core-Specification.pdf"

# PDF p63 (printed p. 59): "Table 1. Vendor ID Allocations" (section 2.5.2),
#     a 2-column table with one cell wrapped over three lines.
TABLE_1_PAGE = 63
# PDF p960 (printed p. 956): two uncaptioned data-model tables (ID | Name |
#     Type | Constraint | Quality | Fallback | Conformance) -- SetTrustedTimeSource,
#     with an "Access Modifier: Fabric Scoped" banner row, and SetTimeZone (11.17.9.3).
DATA_MODEL_PAGE = 960
# PDF p57-62 (printed p. 53-58): Chapter 2 prose and figures only, no tables.
PROSE_PAGES = [57, 58, 59, 60, 61, 62]
# PDF p134 (printed p. 130) ends with the caption "Table 13. Exchange Flags
#     field definition"; the table itself is at the top of PDF p135 (printed p. 131).
ORPHAN_CAPTION_PAGE, ORPHAN_TABLE_PAGE = 134, 135
# PDF p510 (printed p. 506): "Return AtomicResponse" is one cell that
#     find_tables() splits with a column border that isn't drawn.
SPLIT_CELL_PAGE = 510
# PDF p1212 (printed p. 1208): header "Threat Description" spans 3 columns.
GROUP_HEADER_PAGE = 1212
# PDF p1262 (printed p. 1258): TLV examples -- description | hex encoding are
#     two real cells that merely share a text line; must NOT be joined.
ADJACENT_CELLS_PAGE = 1262
# NFC/ISO-DEP sequence diagrams drawn with lines, which find_tables() mistakes
# for tables: Figure 37 on PDF p259 (printed p. 255), Figures 38-39 on PDF p260
# (printed p. 256), Figure 40 on PDF p261 (printed p. 257), Figure 41 on PDF
# p265 (printed p. 261). PDF p261 also has a real table, Table 43.
DIAGRAM_PAGES = [259, 260, 261, 265]
# PDF p52 (printed p. 48): references table; its cell "X.509 Internet Public
#     Key Infrastructure ..." used to be misread as an appendix heading, which
#     created a fake section core_X.509.
REFERENCES_TABLE_PAGE = 52
# Tables running across a page break:
#   Table 4 "Node Identifier Allocations": PDF p64 -> p65 (printed p. 60 -> 61),
#     header row "Range | Type" repeated at the top of p65.
#   Operational Credentials command table: PDF p977 -> p978 (printed p. 973 -> 974),
#     0x00..0x0B then 0x0C..0x0E, header NOT repeated.
TABLE_4_PAGES = [64, 65]
COMMAND_TABLE_PAGES = [977, 978]
# NOT a continuation: PDF p136 (printed p. 132) ends with a table, but PDF p137
#     (printed p. 133) starts with heading "4.4.3.8. Application Payload" before its table.
NEW_TABLE_AFTER_HEADING_PAGES = [136, 137]
# Bit-layout drawings (each narrow column = 1 bit; fields are boxes):
#   Table 28 "BTP Packet PDU format", PDF p228 (printed p. 224)
#   Table 31 "BTP Handshake Request format", PDF p229-230 (printed p. 225-226)
#   Table 41 "PAFTP Handshake Response format", PDF p247 (printed p. 243)
#   Table 58 "Packing of the onboarding payload", PDF p281 (printed p. 277)
BIT_LAYOUT_PAGES = [228, 229, 230, 247, 281]


def test_clean_cell():
    assert clean_cell(None) == ""
    assert clean_cell("  0x0000 ") == "0x0000"
    # Soft-hyphen line break inside a cell is re-joined into one word.
    assert clean_cell("Confor­\nmance") == "Conformance"
    assert clean_cell("list[Time­\nZoneStruct]") == "list[TimeZoneStruct]"
    # A stray soft hyphen without a wrap is just dropped.
    assert clean_cell("commis­sioning") == "commissioning"
    # Ordinary wraps inside a cell become a single space.
    assert clean_cell("CM6, CM7,\nCM8") == "CM6, CM7, CM8"


def test_table_id():
    captioned = TableRegion(page_num=1, bbox=(0, 0, 1, 1), rows=[["a"]],
                            caption_number="4", caption_title="Node Identifier Allocations")
    assert captioned.table_id("core") == "core_table_4"
    uncaptioned = TableRegion(page_num=1, bbox=(0, 0, 1, 1), rows=[["a"]])
    assert uncaptioned.table_id("core") is None


@pytest.fixture(scope="module")
def core_tables():
    if not CORE_PDF.exists():
        pytest.skip(f"{CORE_PDF} not present")
    pages = [TABLE_1_PAGE, DATA_MODEL_PAGE, ORPHAN_CAPTION_PAGE, ORPHAN_TABLE_PAGE,
             SPLIT_CELL_PAGE, GROUP_HEADER_PAGE, ADJACENT_CELLS_PAGE,
             REFERENCES_TABLE_PAGE] + PROSE_PAGES + DIAGRAM_PAGES \
        + TABLE_4_PAGES + COMMAND_TABLE_PAGES + NEW_TABLE_AFTER_HEADING_PAGES + [884] \
        + BIT_LAYOUT_PAGES
    return PDFExtractor(str(CORE_PDF)).extract_tables(pages=pages)


def _on_page(tables, page_num):
    return [t for t in tables if t.page_num == page_num]


# ---------------------------------------------------------------- Step 1

def test_table_1_rows_and_columns(core_tables):
    tables = _on_page(core_tables, TABLE_1_PAGE)
    assert len(tables) == 1
    t = tables[0]

    assert t.col_count == 2
    assert t.rows == [
        ["Range", "Type"],
        ["0x0000", "Matter Standard"],
        ["0x0001 - 0xFFF0",
         "reserved for individual Manufacturer Codes as per "
         "[Connectivity Standards Alliance Manufacturer Code Database]"],
        ["0xFFF1", "Test Vendor #1"],
        ["0xFFF2", "Test Vendor #2"],
        ["0xFFF3", "Test Vendor #3"],
        ["0xFFF4", "Test Vendor #4"],
    ]


def test_caption_is_not_a_row(core_tables):
    t = _on_page(core_tables, TABLE_1_PAGE)[0]
    assert not any("Table 1" in cell for row in t.rows for cell in row)


def test_uncaptioned_data_model_tables_found(core_tables):
    tables = _on_page(core_tables, DATA_MODEL_PAGE)
    assert len(tables) == 2
    expected = ["ID", "Name", "Type", "Constraint", "Quality", "Fallback", "Conformance"]
    for t in tables:
        assert expected in t.rows[:2]

    time_zone_row = next(r for t in tables for r in t.rows if "TimeZone" in r)
    assert time_zone_row == ["0", "TimeZone", "list[TimeZoneStruct]", "1 to 2", "", "", "M"]


def test_prose_pages_have_no_tables(core_tables):
    for page in PROSE_PAGES:
        assert _on_page(core_tables, page) == [], \
            f"false-positive table on PDF p{page} (printed p. {page - 4})"


def test_table_shape_invariants(core_tables):
    for t in core_tables:
        assert t.row_count >= 1
        # Every row has the same number of cells (a rectangular grid).
        assert all(len(row) == t.col_count for row in t.rows)
        # No fully-empty rows survive, and cells are cleaned strings.
        assert all(any(row) for row in t.rows)
        assert all("­" not in c and "\n" not in c for row in t.rows for c in row)
        x0, y0, x1, y1 = t.bbox
        assert x0 < x1 and y0 < y1


# ---------------------------------------------------------------- Step 2: captions and ids

def test_caption_above_table_same_page(core_tables):
    t = _on_page(core_tables, TABLE_1_PAGE)[0]
    assert t.caption_number == "1"
    assert t.caption_title == "Vendor ID Allocations"
    assert t.table_id("core") == "core_table_1"


def test_orphan_caption_goes_to_next_page_table(core_tables):
    # Nothing on the caption's own page gets Table 13.
    assert all(t.caption_number != "13" for t in _on_page(core_tables, ORPHAN_CAPTION_PAGE))
    first = min(_on_page(core_tables, ORPHAN_TABLE_PAGE), key=lambda t: t.bbox[1])
    assert first.caption_number == "13"
    assert first.caption_title == "Exchange Flags field definition"
    # "bit 7": the PDF has a space there (checked on the rendered page).
    assert first.rows[0] == ["bit 7", "6", "5", "4", "3", "2", "1", "0"]


def test_uncaptioned_tables_have_no_id(core_tables):
    for t in _on_page(core_tables, DATA_MODEL_PAGE):
        assert t.caption_number is None and t.caption_title is None
        assert t.table_id("core") is None


# ---------------------------------------------------------------- Step 2: spanning cells

def test_banner_row_rejoined(core_tables):
    # Was ['Access Modif', 'ier: Fabric Sc', 'oped', '', '', '', ''].
    trusted = next(t for t in _on_page(core_tables, DATA_MODEL_PAGE)
                   if any("TrustedTimeSource" in c for r in t.rows for c in r))
    assert trusted.rows[0] == ["Access Modifier: Fabric Scoped", "", "", "", "", "", ""]
    assert trusted.rows[2] == ["0", "TrustedTimeSource", "FabricScopedTrustedTimeSourceStruct",
                               "", "X", "", "M"]


def test_cell_split_by_undrawn_border_rejoined(core_tables):
    # Was ['3', 'Return', 'AtomicResponse', ...].
    cells = [c for t in _on_page(core_tables, SPLIT_CELL_PAGE) for r in t.rows for c in r]
    assert "Return AtomicResponse" in cells
    assert "AtomicResponse" not in cells


def test_group_header_rejoined(core_tables):
    # Was ['Threa', 't Description', '', 'Threat Evaluation', '', 'Countermeasure'].
    t = _on_page(core_tables, GROUP_HEADER_PAGE)[0]
    assert t.rows[0] == ["Threat Description", "", "", "Threat Evaluation", "", "Countermeasure"]


def test_adjacent_cells_on_one_line_not_joined(core_tables):
    rows = [r for t in _on_page(core_tables, ADJACENT_CELLS_PAGE) for r in t.rows]
    assert ["Octet String, 1-octet length, octets 00 01 02 03 04", "10 05 00 01 02 03 04"] in rows


# ---------------------------------------------------------------- diagrams mistaken for tables

def test_sequence_diagrams_dropped(core_tables):
    on_diagram_pages = [t for t in core_tables if t.page_num in DIAGRAM_PAGES]
    # Only the real Table 43 on PDF p261 (printed p. 257) is left.
    assert len(on_diagram_pages) == 1
    t = on_diagram_pages[0]
    assert (t.page_num, t.caption_number) == (261, "43")
    assert t.rows[0][:2] == ["Class", "Commands"]
    # No sequence-diagram text survives as a table cell.
    assert not any("ISO-DEP layer" in c for t in core_tables for r in t.rows for c in r)


# ---------------------------------------------------------------- cell text: underscores

def test_underscores_stay_in_place(core_tables):
    # Table 4, PDF p64-65 (printed p. 60-61). table.extract() used to give
    # "0xFFFF FFFF FFFF xxxx _ _ _" -- the PDF has "0xFFFF_FFFF_FFFF_xxxx".
    t4 = next(t for t in core_tables if t.caption_number == "4")
    assert t4.rows[1] == ["0xFFFF_FFFF_FFFF_xxxx", "Group Node ID"]
    assert ["0xFFFF_FFFE_xxxx_xxxx", "Temporary Local Node ID"] in t4.rows
    assert not any(c.endswith(" _") or " _ " in c for t in core_tables for r in t.rows for c in r)


def test_cell_text_ignores_letters_touching_from_neighbour():
    # Two cells side by side; "A" of the right-hand cell overlaps the border
    # by 1pt, but its centre is in the right cell.
    def ch(c, x0, x1):
        return {"c": c, "bbox": (x0, 100, x1, 110)}
    lines = [((10, 100, 80, 110), [ch("I", 10, 15), ch("n", 15, 20), ch("A", 49, 56), ch("B", 56, 62)])]
    assert PDFExtractor._cell_text(lines, (0, 95, 50, 115)) == "In"
    assert PDFExtractor._cell_text(lines, (50, 95, 100, 115)) == "AB"
    lines = [((10, 100, 80, 110), [ch("X", 10, 16), ch("_", 16, 22), ch("Y", 22, 28)])]
    assert PDFExtractor._cell_text(lines, (0, 95, 100, 115)) == "X_Y"


def test_identifier_broken_by_narrow_column_rejoined(core_tables):
    # ArmFailSafe command fields, PDF p884 (printed p. 880): the PDF prints
    # "ExpiryLengt" / "hSeconds" on two lines with no hyphen.
    if not any(t.page_num == 884 for t in core_tables):
        pytest.skip("PDF p884 not in the tested pages")
    rows = [r for t in core_tables if t.page_num == 884 for r in t.rows]
    assert any(r[1] == "ExpiryLengthSeconds" for r in rows)


def test_forced_break_rule():
    def ch(c, x0):
        return {"c": c, "bbox": (x0, 0, x0 + 5, 10)}

    def cell(*lines):      # lines of a cell 0..62pt wide; each line ends near the right edge
        out = []
        for k, text in enumerate(lines):
            x = 60 - 5 * len(text)
            out.append(((x, 12 * k, 60, 12 * k + 10),
                        [dict(ch(c, x + 5 * i), bbox=(x + 5 * i, 12 * k, x + 5 * i + 5, 12 * k + 10))
                         for i, c in enumerate(text)]))
        return out

    all_words = {"ExpiryLengthSeconds", "ProtocolCode", "Protocol", "Code", "Bit", "index"}
    prose = {"Protocol", "Code", "Bit", "index"}
    vocab = (all_words, prose)
    rect = (0, 0, 62, 40)
    # Neither piece is a word -> joined.
    assert PDFExtractor._cell_text(cell("ExpiryLengt", "hSeconds"), rect, vocab) == "ExpiryLengthSeconds"
    # Both pieces are words -> normal wrap at a space, kept as two lines.
    assert PDFExtractor._cell_text(cell("Protocol", "Code"), rect, vocab) == "Protocol\nCode"
    # Joined form is not a word anywhere -> kept.
    assert PDFExtractor._cell_text(cell("Bit", "index"), rect, vocab) == "Bit\nindex"
    # Without a vocabulary nothing is joined.
    assert PDFExtractor._cell_text(cell("ExpiryLengt", "hSeconds"), rect) == "ExpiryLengt\nhSeconds"


# ---------------------------------------------------------------- bit-layout tables

def _bits(table):
    return [(f["row"], f["bit_from"], f["bit_to"], f["field"]) for f in table.bit_fields]


def test_bit_layout_table_28(core_tables):
    t = next(t for t in core_tables if t.caption_number == "28")
    assert t.kind == "bit_layout"
    assert _bits(t) == [
        (1, 0, 7, "Control Flags"), (1, 8, 15, "[Management Opcode]"),
        (2, 0, 7, "[Ack Number]"), (2, 8, 15, "[Sequence Number]"),
        (3, 0, 15, "[Message Length]"), (4, 0, 15, "[Segment Payload]\u2026"), (5, 0, 15, "\u2026"),
    ]


def test_bit_layout_joined_across_pages_table_31(core_tables):
    t = next(t for t in core_tables if t.caption_number == "31")
    assert (t.page_num, t.page_end) == (229, 230)
    bits = _bits(t)
    assert bits[:2] == [(1, 0, 7, "Control Flags = 0x65"), (1, 8, 15, "Management Opcode = 0x6C")]
    assert [f[3] for f in bits if f[3].startswith("Ver[")] == [f"Ver[{i}]" for i in range(8)]
    assert (3, 12, 15, "Ver[7]") in bits                      # from the PDF p230 piece
    assert bits[-2:] == [(4, 0, 15, "Requested ATT_MTU"), (5, 0, 7, "Client Window Size")]


def test_bit_layout_field_split_over_rows_table_41(core_tables):
    t = next(t for t in core_tables if t.caption_number == "41")
    bits = _bits(t)
    assert (2, 0, 3, "Final Protocol Version") in bits and (2, 4, 7, "Reserved") in bits
    assert (3, 8, 15, "Selected Window Size") in bits


def test_bit_layout_bytes_table_58(core_tables):
    # Header in bytes ("lsb Byte 0 msb ...", bits numbered 0..7 per byte):
    # version is 3 bits, Vendor ID and Product ID 16 bits each.
    t = next(t for t in core_tables if t.caption_number == "58")
    assert _bits(t) == [(1, 0, 2, "version"), (1, 3, 18, "Vendor ID"), (1, 19, 34, "Product ID")]


def test_flag_table_counting_down_is_not_a_bit_layout(core_tables):
    # Table 13 "bit 7 | 6 | ... | 0": one flag per column, an ordinary grid.
    t = next(t for t in core_tables if t.caption_number == "13")
    assert t.kind is None and t.bit_fields is None


def test_bit_layout_markdown():
    rec = _record([["bit 0", "1"], ["Flags", ""]], caption=("28", "BTP Packet PDU format"), page=228)
    rec.update(kind="bit_layout", bit_fields=[{"row": 1, "bit_from": 0, "bit_to": 7, "field": "Control Flags"},
                                              {"row": 1, "bit_from": 8, "bit_to": 8, "field": "A|B"}])
    assert table_markdown(rec) == (
        "[TABLE core_table_28 | Table 28: BTP Packet PDU format | PDF page 228 (printed 224) | bit layout]\n"
        "| Row | Bits | Field |\n|---|---|---|\n"
        "| 1 | 0-7 | Control Flags |\n| 1 | 8 | A\\|B |")
    # Borders not readable -> grid kept, with a warning line.
    rec.update(bit_fields=None)
    md = table_markdown(rec).splitlines()
    assert md[1] == "Bit-layout diagram: the columns below do not show which bits each field uses."
    assert md[2] == "| bit 0 | 1 |"


# ---------------------------------------------------------------- Step 3: placeholders in the text

def _line(text, page, y, x0=50, x1=500):
    return RichLine(text=text, page_num=page, font_name="", font_size=10.5,
                    is_bold=False, bbox=(x0, y, x1, y + 12))


def test_replace_table_lines_synthetic():
    table = TableRegion(page_num=5, bbox=(40, 100, 550, 200), rows=[["a", "b"]], index_on_page=0)
    lines = [
        _line("Before the table.", 5, 60),
        _line("Table 7. Something", 5, 84),          # caption: above the box, kept
        _line("a", 5, 110, 50, 100),                 # cells: inside the box, dropped
        _line("b", 5, 110, 300, 350),
        _line("After the table.", 5, 220),
        _line("a", 6, 110, 50, 100),                 # same position, other page: kept
    ]
    out = [l.text for l in PDFExtractor._replace_table_lines(lines, [table])]
    assert out == ["Before the table.", "Table 7. Something", "[TABLE p5_t0]",
                   "After the table.", "a"]


def test_soft_hyphen_not_merged_into_placeholder():
    lines = [_line("commis­", 5, 60), _line("[TABLE p5_t0]", 5, 100)]
    out = [l.text for l in PDFExtractor._merge_soft_hyphenated_lines(lines)]
    assert out == ["commis", "[TABLE p5_t0]"]


@pytest.fixture(scope="module")
def core_lines(core_tables):
    # ~3s: text extraction always reads the whole PDF.
    return PDFExtractor(str(CORE_PDF)).extract_rich_lines(tables=core_tables)


def test_table_1_replaced_by_placeholder(core_lines):
    texts = [l.text for l in core_lines if l.page_num == TABLE_1_PAGE]
    i = texts.index("Table 1. Vendor ID Allocations")
    assert texts[i + 1] == "[TABLE p63_t0]"
    assert texts[i + 2].startswith("All other allocations of Vendor ID")
    # The cell lines are gone.
    for cell in ["Range", "Type", "Matter Standard", "0xFFF1", "Test Vendor #1", "Database]"]:
        assert cell not in texts


def test_every_table_on_tested_pages_has_one_placeholder(core_tables, core_lines):
    placeholders = [l.text for l in core_lines if l.text.startswith("[TABLE ")]
    for t in core_tables:
        assert placeholders.count(t.placeholder) == 1, t.key


def test_table_cell_no_longer_misread_as_heading(core_lines):
    # Was a fake section "core_X.509".
    texts = [l.text for l in core_lines if l.page_num == REFERENCES_TABLE_PAGE]
    assert not any(t.startswith("X.509 Internet Public Key") for t in texts)
    sections = SectionSplitter(doc_name="core").split_sections(
        [l for l in core_lines if l.page_num >= 39])
    assert "core_X.509" not in [s["id"] for s in sections]


# ---------------------------------------------------------------- Step 4: tables across page breaks

def test_table_4_joined_across_page_break(core_tables):
    t4 = next(t for t in core_tables if t.caption_number == "4")
    assert (t4.page_num, t4.page_end) == (64, 65)
    assert [p for p, _ in t4.parts] == [64, 65]
    # Header once (the copy repeated on p65 is dropped); 1 row on p64 + 8 on p65.
    assert t4.rows[0] == ["Range", "Type"]
    assert sum(1 for r in t4.rows if r == ["Range", "Type"]) == 1
    assert t4.row_count == 10
    assert t4.rows[1][1] == "Group Node ID"
    assert t4.rows[-1][1] == "Unspecified Node ID"
    # The p65 piece is not returned as a table of its own.
    assert _on_page(core_tables, 65) == []


def test_command_table_joined_without_repeated_header(core_tables):
    cmd = next(t for t in core_tables
               if any("AddTrustedRootCertificate" in c for r in t.rows for c in r))
    assert (cmd.page_num, cmd.page_end) == (977, 978)
    ids = [r[0] for r in cmd.rows[1:]]
    assert ids == [f"0x{i:02X}" for i in range(0x00, 0x0F)]
    assert cmd.rows[-1][1] == "SignVIDVerificationResponse"


def test_table_after_heading_not_joined(core_tables):
    prev_last = max(_on_page(core_tables, 136), key=lambda t: t.bbox[3])
    assert prev_last.page_end == 136
    assert prev_last.continuation_parts == []
    assert len(_on_page(core_tables, 137)) >= 1


def test_joined_table_has_one_placeholder(core_tables, core_lines):
    # PDF p64 (printed p. 60) has Tables 2, 3 and 4; Table 4 is the third (t2).
    t4 = next(t for t in core_tables if t.caption_number == "4")
    assert t4.placeholder == "[TABLE p64_t2]"
    p64 = [l.text for l in core_lines if l.page_num == 64]
    assert p64.count(t4.placeholder) == 1
    # Its placeholder comes right after its caption.
    assert p64[p64.index("Table 4. Node Identifier Allocations") + 1] == t4.placeholder
    # No placeholder on p65 (the table's placeholder is on p64) and no cell lines.
    t65 = [l.text for l in core_lines if l.page_num == 65]
    assert not any(t.startswith("[TABLE ") for t in t65)
    for cell in ["Temporary Local Node ID", "CASE Authenticated Tag", "Unspecified Node ID"]:
        assert cell not in t65


def test_replace_table_lines_covers_continuation_parts():
    table = TableRegion(page_num=5, bbox=(40, 700, 550, 790), rows=[["a"]], index_on_page=0,
                        continuation_parts=[(6, (40, 36, 550, 120))])
    lines = [
        _line("Text.", 5, 600),
        _line("a", 5, 720),
        _line("b", 6, 50),          # piece on the next page: dropped, no 2nd placeholder
        _line("After.", 6, 150),
    ]
    out = [l.text for l in PDFExtractor._replace_table_lines(lines, [table])]
    assert out == ["Text.", "[TABLE p5_t0]", "After."]


# ---------------------------------------------------------------- tables.json records

def test_table_records_fields():
    t = TableRegion(page_num=64, bbox=(42.51, 712.7, 541.3, 756.4),
                    rows=[["Range", "Type"], ["0x1", "A"], ["0x2", "B"]],
                    caption_number="4", caption_title="Node Identifier Allocations",
                    index_on_page=2, continuation_parts=[(65, (54.0, 36.0, 552.8, 295.2))])
    u = TableRegion(page_num=960, bbox=(54, 300, 553, 360), rows=[["ID", "Name"]])
    records = table_records([t, u], "core", {64: 60, 65: 61, 960: 956})
    json.dumps(records)  # JSON-serialisable

    r = records[0]
    assert r["key"] == "p64_t2" and r["placeholder"] == "[TABLE p64_t2]"
    assert r["id"] == "core_table_4"
    assert (r["caption_number"], r["caption_title"]) == ("4", "Node Identifier Allocations")
    assert r["section_id"] is None
    assert (r["page_start"], r["page_end"]) == (64, 65)
    assert (r["printed_page_start"], r["printed_page_end"]) == (60, 61)
    assert r["parts"] == [{"page": 64, "printed_page": 60, "bbox": [42.5, 712.7, 541.3, 756.4]},
                          {"page": 65, "printed_page": 61, "bbox": [54.0, 36.0, 552.8, 295.2]}]
    assert (r["row_count"], r["col_count"]) == (3, 2)
    assert r["rows"] == t.rows

    assert records[1]["id"] is None and records[1]["caption_number"] is None
    assert records[1]["printed_page_start"] == 956


def _record(rows, caption=None, page=960, page_end=None, index=0):
    t = TableRegion(page_num=page, bbox=(54, 300, 553, 360), rows=rows,
                    caption_number=caption[0] if caption else None,
                    caption_title=caption[1] if caption else None, index_on_page=index,
                    continuation_parts=[(page_end, (54, 36, 553, 100))] if page_end else [])
    printed = {p: p - 4 for p in range(5, 1336)}
    return table_records([t], "core", printed)[0]


def test_markdown_captioned_multi_page():
    r = _record([["Range", "Type"], ["0x0000", "Unspecified Node ID"]],
                caption=("4", "Node Identifier Allocations"), page=64, page_end=65, index=2)
    assert r["markdown"] == (
        "[TABLE core_table_4 | Table 4: Node Identifier Allocations | PDF pages 64-65 (printed 60-61)]\n"
        "| Range | Type |\n"
        "|---|---|\n"
        "| 0x0000 | Unspecified Node ID |")


def test_markdown_banner_and_empty_cells():
    r = _record([["Access Modifier: Fabric Scoped", "", "", ""],
                 ["ID", "Name", "Type", "Fallback"],
                 ["0", "TrustedTimeSource", "FabricScopedTrustedTimeSourceStruct", ""]])
    assert r["markdown"] == (
        "[TABLE p960_t0 | no caption | PDF page 960 (printed 956)]\n"
        "Access Modifier: Fabric Scoped\n"
        "| ID | Name | Type | Fallback |\n"
        "|---|---|---|---|\n"
        "| 0 | TrustedTimeSource | FabricScopedTrustedTimeSourceStruct |  |")


def test_markdown_not_a_banner():
    # Header with an empty first column (Table 108-style, PDF p562): a header, not a banner.
    r = _record([["", "Description"], ["0x0001/0x0000", "Cluster ID = Standard"]])
    assert r["markdown"].splitlines()[1:3] == ["|  | Description |", "|---|---|"]
    # Single-row table: its only row is kept as the header.
    r = _record([["bedroom temperature", ""]])
    assert r["markdown"].splitlines()[1] == "| bedroom temperature |  |"


def test_markdown_escapes_pipe():
    r = _record([["Expr", "Meaning"], ["a | b", "a or b"]])
    assert r["markdown"].splitlines()[-1] == "| a \\| b | a or b |"


def test_printed_page_numbers():
    if not CORE_PDF.exists():
        pytest.skip(f"{CORE_PDF} not present")
    numbers = PDFExtractor(str(CORE_PDF)).printed_page_numbers()
    # Footer "Page N" = PDF page - 4 on every page from PDF p5; cover pages have none.
    assert numbers[63] == 59 and numbers[960] == 956 and numbers[1335] == 1331
    assert all(numbers[p] == p - 4 for p in range(5, 1336))
    assert not any(p in numbers for p in range(1, 5))


# ---------------------------------------------------------------- Step 5: tables linked to sections

def _section(sid, text):
    return {"id": sid, "title": sid, "full_text": text}


def test_link_tables_ids_and_placeholders():
    captioned = TableRegion(page_num=64, bbox=(0, 0, 1, 1), rows=[["a"]],
                            caption_number="4", caption_title="T4", index_on_page=2)
    unc1 = TableRegion(page_num=960, bbox=(0, 0, 1, 1), rows=[["b"]], index_on_page=0)
    unc2 = TableRegion(page_num=961, bbox=(0, 0, 1, 1), rows=[["c"]], index_on_page=0)
    unc3 = TableRegion(page_num=962, bbox=(0, 0, 1, 1), rows=[["d"]], index_on_page=0)
    sections = [
        _section("core_2.5.5", "2.5.5. Node Identifier\nText.\n[TABLE p64_t2]\nMore."),
        _section("core_11.17.9.3", "11.17.9.3. SetTimeZone\n[TABLE p960_t0]\nx\n[TABLE p961_t0]"),
        _section("core_11.17.9.4", "11.17.9.4. Next\n[TABLE p962_t0]"),
        _section("core_1", "1. No tables here\n[TABLE p999_t0]"),   # unknown key: left alone
    ]
    links = link_tables(sections, [captioned, unc1, unc2, unc3], "core")

    assert links == {
        "p64_t2": {"id": "core_table_4", "section_id": "core_2.5.5"},
        "p960_t0": {"id": "core_11.17.9.3_table_1", "section_id": "core_11.17.9.3"},
        "p961_t0": {"id": "core_11.17.9.3_table_2", "section_id": "core_11.17.9.3"},
        "p962_t0": {"id": "core_11.17.9.4_table_1", "section_id": "core_11.17.9.4"},
    }
    assert sections[0]["full_text"] == "2.5.5. Node Identifier\nText.\n[TABLE core_table_4]\nMore."
    assert sections[1]["tables"] == ["core_11.17.9.3_table_1", "core_11.17.9.3_table_2"]
    # Numbering restarts in every section.
    assert sections[2]["tables"] == ["core_11.17.9.4_table_1"]
    assert sections[3]["tables"] == [] and "[TABLE p999_t0]" in sections[3]["full_text"]


def test_table_records_use_links():
    t = TableRegion(page_num=960, bbox=(0, 0, 1, 1), rows=[["ID"], ["0"]], index_on_page=1)
    links = {"p960_t1": {"id": "core_11.17.9.3_table_1", "section_id": "core_11.17.9.3"}}
    r = table_records([t], "core", {960: 956}, links)[0]
    assert (r["id"], r["section_id"]) == ("core_11.17.9.3_table_1", "core_11.17.9.3")
    assert r["markdown"].startswith("[TABLE core_11.17.9.3_table_1 | no caption | PDF page 960 (printed 956)]")


def test_ranking_counts_table_words_not_placeholders():
    body = " ".join(["filler"] * 60)
    sec = _section("core_9.9", body + "\n[TABLE core_9.9_table_1]")
    t = TableRegion(page_num=100, bbox=(0, 0, 1, 1),
                    rows=[["State", "Timer"], ["Idle", "timeout"]], index_on_page=0)
    links = {"p100_t0": {"id": "core_9.9_table_1", "section_id": "core_9.9"}}
    text = table_text_by_section([t], links)
    assert text == {"core_9.9": "State Timer\nIdle timeout"}

    without = rank_candidates([dict(sec)], threshold=0.0)[0]
    with_tables = rank_candidates([dict(sec)], threshold=0.0, table_text=text)[0]
    # Placeholder line is not counted as words.
    assert without.word_count == 60 and without.raw_score == 0.0
    # Table words count: state(1.5) + timer(3) + timeout(3), 4 extra words.
    assert with_tables.word_count == 64 and with_tables.raw_score == 7.5


@pytest.fixture(scope="module")
def core_sections_linked(core_tables, core_lines):
    sections = SectionSplitter(doc_name="core").split_sections(
        [l for l in core_lines if l.page_num >= 39])
    links = link_tables(sections, core_tables, "core")
    return {s["id"]: s for s in sections}, links


def test_real_tables_linked_to_right_sections(core_tables, core_sections_linked):
    sections, links = core_sections_linked
    by_caption = {t.caption_number: t for t in core_tables if t.caption_number}
    by_key = {t.key: t for t in core_tables}
    expected = [
        # table, final id, section -- each checked against the heading above it in the PDF
        (by_caption["1"], "core_table_1", "core_2.5.2"),          # PDF p63 (printed p. 59)
        (by_caption["4"], "core_table_4", "core_2.5.5"),          # PDF p64 (printed p. 60)
        (by_caption["13"], "core_table_13", "core_4.4.3.1"),      # PDF p135 (printed p. 131)
        (by_key["p960_t0"], "core_11.17.9.2_table_1", "core_11.17.9.2"),  # SetTrustedTimeSource
        (by_key["p960_t1"], "core_11.17.9.3_table_1", "core_11.17.9.3"),  # SetTimeZone
        (by_key["p977_t0"], "core_11.18.6_table_1", "core_11.18.6"),      # Commands, PDF p977 (printed p. 973)
    ]
    for table, table_id, section_id in expected:
        assert links[table.key] == {"id": table_id, "section_id": section_id}
        assert f"[TABLE {table_id}]" in sections[section_id]["full_text"].splitlines()
        assert table_id in sections[section_id]["tables"]
    # Table 1's placeholder still follows its caption in section 2.5.2.
    lines = sections["core_2.5.2"]["full_text"].splitlines()
    assert lines[lines.index("Table 1. Vendor ID Allocations") + 1] == "[TABLE core_table_1]"


def test_no_temporary_placeholders_left(core_sections_linked):
    sections, _ = core_sections_linked
    for s in sections.values():
        assert not any(l.startswith("[TABLE p") for l in s["full_text"].splitlines()), s["id"]


# ---------------------------------------------------------------- Step 7: table references

def test_table_reference_resolves_to_table_and_section():
    ex = CrossRefExtractor("core", table_sections={"core_table_2": "core_2.5.4",
                                                   "core_table_5": "core_4.3.1.11"})
    text = ("The Group ID space is allocated as described in Table 2, \u201cGroup ID Allocations\u201d:\n"
            "Table 2. Group ID Allocations\n"           # caption line: not a reference
            "[TABLE core_table_2]\n"                     # placeholder: not a reference
            "The bitmap is defined in Table 5.\n"        # mid-line, ends a sentence: a reference
            "See Table 999 for more.")                   # no such table
    refs = [r for r in ex.extract_from_text(text)["cross_refs"] if r["type"] == "table"]
    assert [(r["number"], r["resolved"], r["table_section"]) for r in refs] == [
        ("2", "core_table_2", "core_2.5.4"),
        ("5", "core_table_5", "core_4.3.1.11"),
        ("999", None, None),
    ]
    assert refs[0]["title"] == "Group ID Allocations"


def test_reference_inside_table_cell_found_and_graph_edge():
    sections = [
        {"id": "core_4.3.1.11", "full_text": "4.3.1.11. PH\nTable 5. Hints\n[TABLE core_table_5]"},
        {"id": "core_5.7.1", "full_text": "5.7.1. Flow\nUse the hints in Table 5, \u201cHints\u201d."},
        {"id": "core_4.18.2", "full_text": "4.18.2. Peer state\n[TABLE core_4.18.2_table_1]"},
        {"id": "core_9.1", "full_text": "9.1. Other\n[TABLE core_9.1_table_1]"},
    ]
    ex = CrossRefExtractor("core", table_sections={"core_table_5": "core_4.3.1.11",
                                                   "core_4.18.2_table_1": "core_4.18.2",
                                                   "core_9.1_table_1": "core_9.1"})
    # A cell of core_9.1's table says "see Section 4.18.2".
    ex.resolve_corpus_references(sections, table_text={"core_9.1": "Field A see Section 4.18.2"})
    by_id = {s["id"]: s for s in sections}
    assert [r["resolved"] for r in by_id["core_9.1"]["cross_refs"]] == ["core_4.18.2"]
    # The caption in 4.3.1.11 is not a reference to its own table.
    assert by_id["core_4.3.1.11"]["cross_refs"] == []

    graph = build_dependency_graph(sections)
    # "Table 5" in 5.7.1 -> edge to the section that contains Table 5.
    assert graph.references["core_5.7.1"] == {"core_4.3.1.11"}
    assert graph.referenced_by["core_4.3.1.11"] == {"core_5.7.1"}
    assert graph.references["core_9.1"] == {"core_4.18.2"}


# ---------------------------------------------------------------- Step 7: "Table N" references

def _crossref_corpus():
    sections = [
        _section("core_2.5.4", "2.5.4. Group Identifier\n"
                 "The Group ID space is allocated as described in Table 2, \u201cGroup ID Allocations\u201d:\n"
                 "Table 2. Group ID Allocations\n[TABLE core_table_2]"),
        _section("core_4.3.1.11", "4.3.1.11. TXT key for pairing hint (PH)\n"
                 "Table 5. Pairing and Reset Hint Values\n[TABLE core_table_5]"),
        _section("core_5.7.1", "5.7.1. Pairing hint\nThe bits are listed in Table 5. See also Table 99."),
        _section("core_4.18.2", "4.18.2. Group Peer State\n[TABLE core_4.18.2_table_1]"),
        _section("core_4.17", "4.17. Group Key Management\nText."),
    ]
    table_sections = {"core_table_2": "core_2.5.4", "core_table_5": "core_4.3.1.11",
                      "core_4.18.2_table_1": "core_4.18.2"}
    table_text = {"core_4.18.2": "Field Notes\nPeer as described in Section 4.17"}
    ex = CrossRefExtractor(doc_name="core", table_sections=table_sections)
    sections = ex.resolve_corpus_references(sections, table_text=table_text)
    return {s["id"]: s for s in sections}


def test_caption_is_not_a_reference():
    secs = _crossref_corpus()
    raws = [r["raw"] for r in secs["core_2.5.4"]["cross_refs"] if r["type"] == "table"]
    assert raws == ["Table 2, \u201cGroup ID Allocations\u201d"]     # prose mention only
    assert [r for r in secs["core_4.3.1.11"]["cross_refs"] if r["type"] == "table"] == []


def test_table_reference_resolves_to_table_and_section():
    refs = {r["raw"]: r for r in _crossref_corpus()["core_5.7.1"]["cross_refs"] if r["type"] == "table"}
    assert refs["Table 5"]["resolved"] == "core_table_5"
    assert refs["Table 5"]["table_section"] == "core_4.3.1.11"
    # Not a table in this corpus -> unresolved.
    assert refs["Table 99"]["resolved"] is None and refs["Table 99"]["table_section"] is None


def test_reference_inside_table_cell_found():
    refs = _crossref_corpus()["core_4.18.2"]["cross_refs"]
    assert [(r["type"], r["resolved"]) for r in refs] == [("section", "core_4.17")]


def test_dependency_graph_links_table_reference_to_its_section():
    secs = list(_crossref_corpus().values())
    graph = build_dependency_graph(secs).to_dict()
    # "see Table 5" in 5.7.1 -> depends on 4.3.1.11, where Table 5 is.
    assert "core_4.3.1.11" in graph["core_5.7.1"]["references"]
    assert "core_5.7.1" in graph["core_4.3.1.11"]["referenced_by"]
    # Reference from a table cell (Section 4.17 inside 4.18.2's table).
    assert "core_4.17" in graph["core_4.18.2"]["references"]
    # 2.5.4 refers to its own Table 2: no self-loop.
    assert "core_2.5.4" not in graph.get("core_2.5.4", {}).get("references", [])


# ---------------------------------------------------------------- Step 8: tables in the LLM context

def test_expand_tables():
    tables = {"core_table_4": {"markdown": "[TABLE core_table_4 | Table 4: X | PDF page 64 (printed 60)]\n| a |\n|---|"}}
    text = "Intro\n[TABLE core_table_4]\nAfter\n[TABLE core_unknown_table_1]"
    assert expand_tables(text, tables) == (
        "Intro\n[TABLE core_table_4 | Table 4: X | PDF page 64 (printed 60)]\n| a |\n|---|\n"
        "After\n[TABLE core_unknown_table_1]")


def test_build_context_puts_table_markdown_in_place():
    sections = {
        "core_11.17.9.3": {"id": "core_11.17.9.3", "title": "SetTimeZone Command", "doc_name": "core",
                           "parent_id": None, "page_start": 960, "page_end": 960, "references": [],
                           "tables": ["core_11.17.9.3_table_1"],
                           "full_text": "11.17.9.3. SetTimeZone Command\nas follows:\n"
                                        "[TABLE core_11.17.9.3_table_1]\nIf the given list ..."},
    }
    md = ("[TABLE core_11.17.9.3_table_1 | no caption | PDF page 960 (printed 956)]\n"
          "| ID | Name | Type |\n|---|---|---|\n| 0 | TimeZone | list[TimeZoneStruct] |")
    tables = {"core_11.17.9.3_table_1": {"id": "core_11.17.9.3_table_1", "markdown": md}}
    bundle = build_context(sections, "core_11.17.9.3", tables=tables)
    assert bundle["sections"][0]["tables"] == ["core_11.17.9.3_table_1"]
    text = render_context(bundle)
    assert "as follows:\n" + md + "\nIf the given list" in text
    # Without tables the placeholder line stays (old behaviour).
    assert "[TABLE core_11.17.9.3_table_1]\n" in render_context(build_context(sections, "core_11.17.9.3"))


def test_load_tables(tmp_path):
    assert load_tables(tmp_path / "missing.json") == {}
    (tmp_path / "tables.json").write_text(json.dumps(
        {"tables": [{"id": "core_table_1", "markdown": "m"}, {"id": None, "markdown": "x"}]}))
    assert list(load_tables(tmp_path / "tables.json")) == ["core_table_1"]


# ---------------------------------------------------------------- whole document (slow)

@pytest.mark.skipif(not os.environ.get("FULL_PDF_TESTS"), reason="set FULL_PDF_TESTS=1 (~80s)")
def test_every_caption_matched_exactly_once():
    if not CORE_PDF.exists():
        pytest.skip(f"{CORE_PDF} not present")
    # Front matter (before PDF p39, printed p. 35) is skipped by the pipeline too.
    tables = [t for t in PDFExtractor(str(CORE_PDF)).extract_tables() if t.page_num >= 39]
    numbers = [int(t.caption_number) for t in tables if t.caption_number is not None]
    # Matter 1.6 Core has captions "Table 1." .. "Table 130.", each on one table.
    assert sorted(numbers) == list(range(1, 131))
    # 1067 pieces detected, minus the 5 sequence diagrams = 1062 pieces;
    # 195 of those continue a table from the previous page -> 867 tables.
    assert sum(len(t.parts) for t in tables) == 1062
    assert len(tables) == 867
    # Longest: "Table 125. Threats", PDF p1204-1219 (printed p. 1200-1215).
    t125 = next(t for t in tables if t.caption_number == "125")
    assert (t125.page_num, t125.page_end, len(t125.parts)) == (1204, 1219, 16)

    # Step 3: each table appears in the text as exactly one placeholder line.
    lines = PDFExtractor(str(CORE_PDF)).extract_rich_lines(tables=tables)
    placeholders = [l.text for l in lines if l.text.startswith("[TABLE ")]
    assert sorted(placeholders) == sorted(t.placeholder for t in tables)

    # Step 5: every table is linked to a section, and every final id is unique.
    sections = SectionSplitter(doc_name="core").split_sections(
        [l for l in lines if l.page_num >= 39])
    links = link_tables(sections, tables, "core")
    assert len(links) == len(tables) == 867
    # Bit layouts: exactly Tables 28, 31, 32, 37, 40, 41, 58, all read from their borders.
    bit = sorted((t.caption_number for t in tables if t.kind == "bit_layout"), key=int)
    assert bit == ["28", "31", "32", "37", "40", "41", "58"]
    assert all(t.bit_fields for t in tables if t.kind == "bit_layout")
    # Headings must be bold: no fake sections from hex-dump lines.
    assert len(sections) == 2472
    assert not any(s["id"] in ("core_00000040", "core_28", "core_10", "core_17") for s in sections)
    ids = [link["id"] for link in links.values()]
    assert len(set(ids)) == len(ids)

    # Step 7: every "Table N" reference in the spec text resolves to a real table.
    table_sections = {link["id"]: link["section_id"] for link in links.values()}
    CrossRefExtractor(doc_name="core", table_sections=table_sections).resolve_corpus_references(
        sections, table_text=table_text_by_section(tables, links))
    table_refs = [r for sec in sections for r in sec["cross_refs"] if r["type"] == "table"]
    assert len(table_refs) == 96          # 226 matches before, minus the 130 caption lines
    assert all(r["resolved"] and r["table_section"] for r in table_refs)
    by_id = {sec["id"]: sec for sec in sections}
    t5 = [r for r in by_id["core_5.7.1"]["cross_refs"] if r["type"] == "table"]
    assert t5 and t5[0]["resolved"] == "core_table_5" and t5[0]["table_section"] == "core_4.3.1.11"

    # Step 7: no caption is counted as a reference; every "Table N" reference
    # in the spec (96) resolves to a real table.
    table_sections = {l["id"]: l["section_id"] for l in links.values()}
    CrossRefExtractor("core", table_sections=table_sections).resolve_corpus_references(
        sections, table_text=table_text_by_section(tables, links))
    table_refs = [r for s in sections for r in s["cross_refs"] if r["type"] == "table"]
    assert len(table_refs) == 96
    assert all(r["resolved"] in table_sections for r in table_refs)
