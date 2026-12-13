"""
Links tables to the sections that contain them and gives every table its
final id.

Input: sections from SectionSplitter, whose full_text still holds the
temporary placeholder lines "[TABLE p64_t2]" written by
PDFExtractor.extract_rich_lines(tables=...), and the TableRegion list those
placeholders came from.

A table belongs to the section whose text contains its placeholder (the
section in which the table starts). Final ids:
  - captioned table   -> "<doc>_table_<N>"            e.g. core_table_4
  - uncaptioned table -> "<section id>_table_<k>"     e.g. core_11.17.9.3_table_1
    where k counts the uncaptioned tables of that section in reading order.

Each placeholder in full_text is rewritten to use the final id
("[TABLE core_table_4]"), and each section gets a "tables" list of the
final ids of its tables, in reading order.
"""
import re
from typing import Dict, List

PLACEHOLDER_RE = re.compile(r'^\[TABLE (p\d+_t\d+)\]$', re.MULTILINE)


def link_tables(sections: List[dict], tables: list, doc_name: str) -> Dict[str, dict]:
    """
    Mutates `sections` (full_text placeholders rewritten, "tables" added) and
    returns {table key: {"id": final id, "section_id": section id}} for every
    table whose placeholder was found.
    """
    by_key = {t.key: t for t in tables}
    links: Dict[str, dict] = {}

    for section in sections:
        section_tables: List[str] = []
        uncaptioned = 0

        def to_final_id(match):
            nonlocal uncaptioned
            key = match.group(1)
            table = by_key.get(key)
            if table is None:
                return match.group(0)
            table_id = table.table_id(doc_name)
            if table_id is None:
                uncaptioned += 1
                table_id = f"{section['id']}_table_{uncaptioned}"
            links[key] = {"id": table_id, "section_id": section["id"]}
            section_tables.append(table_id)
            return f"[TABLE {table_id}]"

        section["full_text"] = PLACEHOLDER_RE.sub(to_final_id, section.get("full_text", ""))
        section["tables"] = section_tables

    return links


def table_text_by_section(tables: list, links: Dict[str, dict]) -> Dict[str, str]:
    """
    All cell text of each section's tables, joined — used so table words
    count toward a section's ranking score even though full_text only holds
    the table's placeholder line.
    """
    text: Dict[str, List[str]] = {}
    for t in tables:
        link = links.get(t.key)
        if link is None:
            continue
        cells = "\n".join(" ".join(c for c in row if c) for row in t.rows)
        text.setdefault(link["section_id"], []).append(cells)
    return {section_id: "\n".join(parts) for section_id, parts in text.items()}
