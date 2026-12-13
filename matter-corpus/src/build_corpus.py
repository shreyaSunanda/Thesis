"""
CLI entrypoint: run the full corpus-preparation pipeline over a single Matter
spec PDF (Core or Application Cluster) end-to-end.

Usage:
    python -m src.build_corpus --pdf data/raw_pdfs/Matter-1.6-Core-Specification.pdf --doc-name core

Pipeline:
    PDF
      -> PDFExtractor          (tables: cell grids + captions; rich lines: text + font/bold/page
                                metadata, table cells replaced by "[TABLE <key>]", soft-hyphen cleanup)
      -> SectionSplitter       (hierarchical sections, appendix-aware, footer-boilerplate-aware)
      -> CrossRefExtractor     (resolve "Section X.Y" / "Table Z" / "§" refs)
      -> HeuristicTagger       (keyword tags: state, timer, commissioning, ...)
      -> DependencyGraph       (bidirectional references / referenced_by)
      -> candidate_ranker      (score + rank sections for formal modelling)

Outputs (written under --out-dir, default data/processed/<doc-name>/):
    sections.json            - full structured corpus, one record per section
                                (includes cross_refs, tags, references, referenced_by)
    dependency_graph.json    - references / referenced_by per section id, standalone
    ranked_candidates.json   - sections scoring >= threshold, sorted highest first
    tables.json              - one record per table (rows, caption, pages, placeholder)

    --tables-only writes just tables.json and leaves the other three files untouched:
    python -m src.build_corpus --pdf data/raw_pdfs/Matter-1.6-Core-Specification.pdf \\
        --doc-name core --content-start-page 39 --tables-only
"""
import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from src.ingestion.pdf_extractor import PDFExtractor
from src.parsing.section_splitter import SectionSplitter
from src.parsing.crossref_extractor import CrossRefExtractor
from src.parsing.dependency_graph import DependencyGraph, build_dependency_graph
from src.tagging.heuristic_tagger import HeuristicTagger
from src.ranking.candidate_ranker import rank_candidates, MIN_WORD_COUNT, CANDIDATE_SCORE_THRESHOLD
from src.parsing.table_linker import link_tables, table_text_by_section

# Table-handling steps implemented so far (see tests/test_table_extraction.py).
TABLE_STEPS_DONE = [
    "1: tables detected on each page, cells cleaned",
    "2: 'Table N.' captions matched (incl. caption at page bottom -> table on next page); "
    "cells cut across column borders re-joined; line diagrams with a 'Figure N.' caption dropped",
    "3: each table's cell lines replaced in the section text by one placeholder line",
    "4: tables running across page breaks joined (repeated header row dropped)",
    "5: each table linked to the section containing it; final ids given (captioned: <doc>_table_<N>, uncaptioned: <section>_table_<k>) and used in the section text; table words count toward the section's ranking score",
    "6: all tables written to tables.json (rows, caption, pages, section, LLM-ready markdown)",
    "7: 'Table N' references resolved to the real table and its section (caption lines are not "
    "references); references written inside table cells are found too",
    "extra: bit-layout tables (Tables 28, 31, 32, 37, 40, 41, 58) rewritten as Row | Bits | Field "
    "lists read from the drawn box borders",
    "8: in the LLM context (generation/context.py) each [TABLE <id>] line is replaced by the "
    "table's markdown",
]


def table_markdown(record: dict) -> str:
    """
    The text form of a table that goes into the LLM context, in place of its
    "[TABLE ...]" placeholder:

        [TABLE core_table_4 | Table 4: Node Identifier Allocations | PDF pages 64-65 (printed 60-61)]
        | Range | Type |
        |---|---|
        | 0xFFFF FFFF FFFF xxxx _ _ _ | Group Node ID |

    - label line: id (or the temporary key while the table has none),
      caption or "no caption", pages;
    - a banner row ("Access Modifier: Fabric Scoped", "TLV Type: Structure")
      -- text only in the first cell of the first row, on a table with more
      than one row and column -- is written as a plain line above the table;
    - the next row is the column header; empty cells stay empty;
    - "|" inside a cell is escaped so it can't split a column.
    """
    name = record["id"] or record["key"]
    caption = (f"Table {record['caption_number']}: {record['caption_title']}"
               if record["caption_number"] is not None else "no caption")
    start, end = record["page_start"], record["page_end"]
    pstart, pend = record["printed_page_start"], record["printed_page_end"]
    if start == end:
        pages = f"PDF page {start}" + (f" (printed {pstart})" if pstart is not None else "")
    else:
        pages = f"PDF pages {start}-{end}" + (f" (printed {pstart}-{pend})" if pstart is not None else "")
    if record.get("kind") == "bit_layout":
        lines = [f"[TABLE {name} | {caption} | {pages} | bit layout]"]
        if record.get("bit_fields"):
            # Which bits each field covers, instead of a grid of one-bit columns.
            lines.append("| Row | Bits | Field |")
            lines.append("|---|---|---|")
            for f in record["bit_fields"]:
                bits = (str(f["bit_from"]) if f["bit_from"] == f["bit_to"]
                        else f"{f['bit_from']}-{f['bit_to']}")
                lines.append(f"| {f['row']} | {bits} | {f['field'].replace('|', chr(92) + '|')} |")
            return "\n".join(lines)
        lines.append("Bit-layout diagram: the columns below do not show which bits each field uses.")
    else:
        lines = [f"[TABLE {name} | {caption} | {pages}]"]

    rows = [[cell.replace("|", "\\|") for cell in row] for row in record["rows"]]
    first = rows[0]
    if (len(rows) > 1 and len(first) > 1
            and first[0] and not any(first[1:])):
        lines.append(first[0])
        rows = rows[1:]

    lines.append("| " + " | ".join(rows[0]) + " |")
    lines.append("|" + "|".join("---" for _ in rows[0]) + "|")
    lines += ["| " + " | ".join(row) + " |" for row in rows[1:]]
    return "\n".join(lines)


def table_records(tables, doc_name: str, printed_pages: dict, links: dict = None) -> list:
    """
    JSON-ready records for tables.json, one per table, in document order.
    `links` (from parsing.table_linker.link_tables) gives each table's final
    id and section; without it, section_id is null and uncaptioned tables
    have no id.
    """
    links = links or {}
    def bbox(b):
        return [round(v, 1) for v in b]

    records = []
    for t in tables:
        records.append({
            "key": t.key,
            "id": links.get(t.key, {}).get("id", t.table_id(doc_name)),
            "caption_number": t.caption_number,
            "caption_title": t.caption_title,
            "section_id": links.get(t.key, {}).get("section_id"),
            "page_start": t.page_num,
            "page_end": t.page_end,
            "printed_page_start": printed_pages.get(t.page_num),
            "printed_page_end": printed_pages.get(t.page_end),
            "parts": [{"page": p, "printed_page": printed_pages.get(p), "bbox": bbox(b)}
                      for p, b in t.parts],
            "placeholder": t.placeholder,
            "row_count": t.row_count,
            "col_count": t.col_count,
            "rows": t.rows,
            "kind": t.kind,
            "bit_fields": t.bit_fields,
        })
        records[-1]["markdown"] = table_markdown(records[-1])
    return records


def write_tables_json(tables, extractor: PDFExtractor, pdf_path: Path, doc_name: str,
                      out_path: Path, links: dict = None) -> Path:
    records = table_records(tables, doc_name, extractor.printed_page_numbers(), links)
    payload = {
        "source_pdf": pdf_path.name,
        "doc_name": doc_name,
        "table_steps_done": TABLE_STEPS_DONE,
        "notes": [
            "page_* fields are PDF file pages (as in sections.json); printed_page_* are "
            "the numbers printed in the page footer.",
            "key/placeholder are position-based names used while extracting (\"p64_t2\" = "
            "3rd table on PDF page 64); id is the final name, used in the section text "
            "as \"[TABLE <id>]\".",
            "section_id is the section whose text contains the table (where the table starts).",
            "markdown is the text form of the table that will be put into the LLM context "
            "in place of its placeholder; rows is the exact cell data.",
        ],
        "table_count": len(records),
        "captioned_count": sum(1 for r in records if r["caption_number"] is not None),
        "tables": records,
    }
    tables_path = out_path / "tables.json"
    with open(tables_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    return tables_path


def export_tables(pdf_path: str, doc_name: str, out_dir: str,
                  min_header_font_size: float = 11.0,
                  content_start_page: int = None) -> Path:
    """
    Writes only tables.json — every other output file is left untouched.
    Sections are still split (in memory) to link each table to its section.
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    print(f"Extracting tables from {pdf_path} ...")
    extractor = PDFExtractor(pdf_path=str(pdf_path))
    tables = extractor.extract_tables()
    rich_lines = extractor.extract_rich_lines(tables=tables)
    if content_start_page is not None:
        tables = [t for t in tables if t.page_num >= content_start_page]
        rich_lines = [l for l in rich_lines if l.page_num >= content_start_page]
    sections = SectionSplitter(doc_name=doc_name, min_header_font_size=min_header_font_size) \
        .split_sections(rich_lines)
    links = link_tables(sections, tables, doc_name)
    tables_path = write_tables_json(tables, extractor, pdf_path, doc_name, out_path, links)
    print(f"  -> {len(tables)} tables "
          f"({sum(1 for t in tables if t.caption_number)} with a 'Table N.' caption), "
          f"{len(links)} linked to a section")
    print(f"Wrote {tables_path}")
    return tables_path


def build_corpus(
    pdf_path: str,
    doc_name: str,
    out_dir: str,
    min_header_font_size: float = 11.0,
    content_start_page: int = None,
) -> dict:
    t0 = time.time()

    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    # 1. Detect tables, then extract rich lines (text + font/bold/page metadata)
    #    with each table's cell lines replaced by one "[TABLE <key>]" line,
    #    plus soft-hyphen cleanup.
    print(f"[1/6] Extracting tables and text from {pdf_path} ...")
    extractor = PDFExtractor(pdf_path=str(pdf_path))
    tables = extractor.extract_tables()
    print(f"      -> {len(tables)} tables detected "
          f"({sum(1 for t in tables if t.caption_number)} with a 'Table N.' caption)")
    rich_lines = extractor.extract_rich_lines(tables=tables)
    print(f"      -> {len(rich_lines)} lines extracted")

    # Front matter / table-of-contents pages repeat every real section number
    # (often bold, to mimic heading style), so without a cutoff each ToC entry
    # gets misdetected as its own duplicate "section" alongside the real one
    # later in the document. This inflates the section count and pollutes the
    # dependency graph and rankings with junk duplicate ids.
    if content_start_page is not None:
        before = len(rich_lines)
        rich_lines = [l for l in rich_lines if l.page_num >= content_start_page]
        tables = [t for t in tables if t.page_num >= content_start_page]
        print(f"      -> skipping front matter before page {content_start_page}: "
              f"removed {before - len(rich_lines)} lines, {len(rich_lines)} remain")

    # 2. Split into hierarchical sections (numeric + appendix-aware).
    print("[2/6] Splitting into sections ...")
    splitter = SectionSplitter(doc_name=doc_name, min_header_font_size=min_header_font_size)
    sections = splitter.split_sections(rich_lines)
    print(f"      -> {len(sections)} sections found")
    # Link each table to the section containing its placeholder; final table
    # ids replace the placeholders in full_text, and sections get "tables".
    links = link_tables(sections, tables, doc_name)
    print(f"      -> {len(links)} of {len(tables)} tables linked to a section")

    # 3. Extract and resolve cross-references.
    print("[3/6] Resolving cross-references ...")
    table_sections = {link["id"]: link["section_id"] for link in links.values()}
    tables_text = table_text_by_section(tables, links)
    crossref_extractor = CrossRefExtractor(doc_name=doc_name, table_sections=table_sections)
    sections = crossref_extractor.resolve_corpus_references(sections, table_text=tables_text)

    # 4. Apply heuristic keyword tags.
    print("[4/6] Applying heuristic tags ...")
    tagger = HeuristicTagger()
    sections = tagger.tag_sections(sections)

    # 5. Build the bidirectional dependency graph and attach it to sections.
    print("[5/6] Building dependency graph ...")
    graph = build_dependency_graph(sections)
    sections = DependencyGraph.attach_to_sections(sections, graph)

    # 6. Rank candidates for formal modelling.
    print("[6/6] Ranking candidates ...")
    # Table words count toward the score of the section the table belongs to.
    candidates = rank_candidates(sections, table_text=tables_text)
    print(f"      -> {len(candidates)} candidates scored >= {CANDIDATE_SCORE_THRESHOLD} "
          f"(min {MIN_WORD_COUNT} words)")

    # --- Write outputs ---
    sections_path = out_path / "sections.json"
    with open(sections_path, "w", encoding="utf-8") as f:
        json.dump(sections, f, indent=2, ensure_ascii=False)

    graph_path = out_path / "dependency_graph.json"
    with open(graph_path, "w", encoding="utf-8") as f:
        json.dump(graph.to_dict(), f, indent=2, ensure_ascii=False)

    ranked_path = out_path / "ranked_candidates.json"
    with open(ranked_path, "w", encoding="utf-8") as f:
        json.dump([asdict(c) for c in candidates], f, indent=2, ensure_ascii=False)

    tables_path = write_tables_json(tables, extractor, pdf_path, doc_name, out_path, links)

    elapsed = time.time() - t0
    print(f"\nDone in {elapsed:.1f}s. Wrote:")
    print(f"  {sections_path}")
    print(f"  {graph_path}")
    print(f"  {ranked_path}")
    print(f"  {tables_path}")

    if candidates:
        print("\nTop 10 ranked candidates:")
        for c in candidates[:10]:
            print(f"  {c.final_score:>7.2f}  {c.id:<20} {c.title}")

    return {
        "sections_path": str(sections_path),
        "graph_path": str(graph_path),
        "ranked_path": str(ranked_path),
        "tables_path": str(tables_path),
        "num_sections": len(sections),
        "num_candidates": len(candidates),
        "elapsed_seconds": elapsed,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Build a structured, cross-referenced Matter spec corpus from a PDF."
    )
    parser.add_argument("--pdf", required=True,
                         help="Path to the source spec PDF (Core or Application Cluster).")
    parser.add_argument("--doc-name", required=True,
                         help="Short doc identifier used as the id prefix for every section, "
                              "e.g. 'core' or 'app_cluster'.")
    parser.add_argument("--out-dir", default=None,
                         help="Output directory (default: data/processed/<doc-name>/).")
    parser.add_argument("--min-header-font-size", type=float, default=11.0,
                         help="Minimum font size (points) for a single-level numeric header "
                              "to be accepted without being bold. Default 11.0 — raise this if "
                              "body text is getting misdetected as headers, lower it if real "
                              "headers are being missed.")
    parser.add_argument("--content-start-page", type=int, default=None,
                         help="Skip all lines before this 1-based page number before parsing "
                              "sections, to exclude front matter / table-of-contents pages "
                              "(each ToC entry otherwise gets misdetected as its own duplicate "
                              "section). A collaborator's independently-built parser found page "
                              "39 to be the right cutoff for this exact spec version (Matter 1.6 "
                              "Core) — try --content-start-page 39 first and compare section "
                              "counts before and after.")
    parser.add_argument("--tables-only", action="store_true",
                         help="Only extract tables and write tables.json; sections.json, "
                              "dependency_graph.json and ranked_candidates.json are not touched.")
    args = parser.parse_args()

    out_dir = args.out_dir or f"data/processed/{args.doc_name}"

    try:
        if args.tables_only:
            export_tables(
                pdf_path=args.pdf,
                doc_name=args.doc_name,
                out_dir=out_dir,
                min_header_font_size=args.min_header_font_size,
                content_start_page=args.content_start_page,
            )
            return
        build_corpus(
            pdf_path=args.pdf,
            doc_name=args.doc_name,
            out_dir=out_dir,
            min_header_font_size=args.min_header_font_size,
            content_start_page=args.content_start_page,
        )
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
