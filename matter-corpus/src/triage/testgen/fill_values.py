"""
LLM step: fill ONLY the empty number fields of a finding form.

    form with blanks (args: { sn: ~, payload: ~ })
      -> prompt: the finding, the human's property/steps/outcomes, tool docs, PAFTP notes
      -> LLM replies with JSON: {"inject.sn": 1, "inject.payload": "0xEE", ...}
      -> code checks the reply: exactly the blank fields, right types, in range,
         payloads all different, and the whole form passes the generator's checks
      -> one retry with the problems listed; still bad -> nothing is written
      -> values written into the form (comments kept), approved_by_human set to false,
         prompt + reply + model recorded in findings/llm_values/<id>.json

The LLM cannot add steps, change tools, properties or outcomes: its reply may only
contain the blank field names, and anything else is rejected.

Usage (from matter-corpus/, needs OPENROUTER_API_KEY):
    python -m src.triage.testgen.fill_values src/triage/testgen/paftp/findings/finding_X.yaml
    # experiment: let the LLM choose ALL values again, written to a copy
    python -m src.triage.testgen.fill_values finding_B.yaml --refill --out /tmp/finding_B_llm.yaml
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.scalarint import HexCapsInt

from . import generate as G
from .paftp import profile as P

PROMPT_VERSION = "testgen_values_v1"
MAX_ATTEMPTS = 2
PROVENANCE_DIR = P.FINDINGS_DIR / "llm_values"


class FillError(RuntimeError):
    pass


# --------------------------------------------------------------------------- blanks

def blanks(data: dict, refill: bool = False) -> list[str]:
    """Names of the fields the LLM must fill: empty ones, or all of them with refill."""
    return [name for name, (value, _p) in G.value_refs(data).items() if refill or value is None]


def _step_text(where: str, step: dict, todo: set[str]) -> str:
    name = step["action"]
    action = P.ACTIONS[name]
    args = step.get("args") or {}
    parts = []
    for p in action.params:
        ref = f"{where}.{p.name}"
        if ref in todo:
            parts.append(f"{p.name}=<{ref}>")
        else:
            parts.append(f"{p.name}={G._render_value(args[p.name], p)}")
    return f"  {where:<9} {name}({', '.join(parts)})\n            -- {P.ACTION_DOCS.get(name, '')}"


def build_prompt(data: dict, todo: list[str]) -> str:
    refs = G.value_refs(data)
    steps = [_step_text("inject", data["inject"], set(todo))]
    steps += [_step_text(f"probe[{i}]", s, set(todo)) for i, s in enumerate(data.get("probe") or [])]
    outcomes = "\n".join(
        f"  - {b['name']}  [{'breaks the property' if b['breaks_property'] else 'property holds'}]"
        f"\n      recognised by: {b['matches']}"
        for b in data["behaviours"])
    fields = "\n".join(f"  {r}: {refs[r][1].kind}"
                       + (f" (0..{P.KIND_MAX[refs[r][1].kind]})" if refs[r][1].kind in P.KIND_MAX else "")
                       for r in todo)
    keys = ", ".join(f'"{r}"' for r in todo)
    return f"""You are helping to test a gap in the Matter specification on the real Matter SDK.

The test and its expected outcomes were written by a human. Your only job is to choose
concrete values for the empty fields below. Do not change, add or remove any step.

FINDING
  TLA+ model: {data['model']}
  Gap: event {data['event']} happens in phase {data['phase']}; the specification has no rule for it.
  Spec: {data['spec_ref']}
  Security property: {data['property']}

TEST STEPS (in order; the harness starts in phase {data['phase']})
{chr(10).join(steps)}

OUTCOMES THE TEST WILL LOOK FOR (written by the human; "o" is what the test recorded)
{outcomes}

FACTS ABOUT VALUES
{P.VALUE_NOTES}
CHOOSE values that make the gap visible in the SDK, following the facts above.

FIELDS TO FILL
{fields}

Reply with ONE JSON object with exactly these keys and nothing else (no text, no code fence):
  {{{keys}}}
Numbers as integers (or "0x.." strings for bytes), booleans as true/false.
"""


# --------------------------------------------------------------------------- reply

def parse_reply(text: str, todo: list[str], refs: dict) -> dict:
    """Return {field: value}; raise ValueError listing every problem."""
    body = text.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body, re.S)
    if fence:
        body = fence.group(1)
    try:
        reply = json.loads(body)
    except json.JSONDecodeError as e:
        raise ValueError([f"reply is not JSON ({e.msg})"])
    if not isinstance(reply, dict):
        raise ValueError(["reply is not a JSON object"])

    problems, values = [], {}
    extra = set(reply) - set(todo)
    missing = set(todo) - set(reply)
    if extra:
        problems.append(f"fields that may not be filled: {', '.join(sorted(extra))}")
    if missing:
        problems.append(f"missing fields: {', '.join(sorted(missing))}")
    for name in todo:
        if name not in reply:
            continue
        v, param = reply[name], refs[name][1]
        if param.kind == "bool":
            if not isinstance(v, bool):
                problems.append(f"{name} must be true or false, got {v!r}")
                continue
        else:
            if isinstance(v, str) and re.fullmatch(r"0[xX][0-9A-Fa-f]+|\d+", v.strip()):
                v = int(v.strip(), 0)
            if isinstance(v, bool) or not isinstance(v, int):
                problems.append(f"{name} must be an integer, got {v!r}")
                continue
        values[name] = v
    if problems:
        raise ValueError(problems)
    return values


def merge(data: dict, values: dict) -> dict:
    """A plain copy of the form with the values put in."""
    merged = copy.deepcopy(_plain(data))
    for name, v in values.items():
        where, param = name.rsplit(".", 1)
        step = merged["inject"] if where == "inject" else merged["probe"][int(where[6:-1])]
        step.setdefault("args", {})
        if step["args"] is None:
            step["args"] = {}
        step["args"][param] = v
    return merged


def _plain(obj):
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return obj
    if isinstance(obj, int):
        return int(obj)
    return obj


def check_values(path: Path, data: dict, values: dict, check_report: bool) -> list[str]:
    form = G.Form(path, merge(data, values), "")
    try:
        G.check_form(form, check_report=check_report)
    except G.FormError as e:
        return e.problems
    return []


# --------------------------------------------------------------------------- main step

def fill(path: Path, client, out: Path | None = None, refill: bool = False,
         check_report: bool = True, provenance_dir: Path = PROVENANCE_DIR) -> dict:
    yaml = YAML()
    yaml.preserve_quotes = True
    doc = yaml.load(path.read_text())
    data = _plain(doc)

    todo = blanks(data, refill)
    if not todo:
        return {"status": "nothing to fill"}
    if refill:
        data = merge(data, {name: None for name in todo})
    refs = G.value_refs(data)

    # The rest of the form must already be right: the LLM is not asked to fix it.
    try:
        G.check_form(G.Form(path, data, ""), check_report=check_report)
    except G.FormError as e:
        other = [p for p in e.problems if "is not filled yet" not in p]
        if other:
            raise FillError(f"{path.name}: fix the form first: " + "; ".join(other))

    prompt = build_prompt(data, todo)
    attempts = []
    values = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        resp = client.complete(prompt, max_tokens=800)
        record = {"attempt": attempt, "prompt": prompt, "reply": resp.text,
                  "requested_model": resp.requested_model, "actual_model": resp.actual_model}
        try:
            candidate = parse_reply(resp.text, todo, refs)
            problems = check_values(path, data, candidate, check_report)
        except ValueError as e:
            problems = e.args[0]
        record["problems"] = problems
        attempts.append(record)
        if not problems:
            values = candidate
            break
        prompt = (build_prompt(data, todo)
                  + "\nYOUR PREVIOUS REPLY WAS REJECTED:\n"
                  + "\n".join(f"  - {p}" for p in problems)
                  + f"\nPrevious reply: {resp.text.strip()}\nReply again with corrected JSON only.\n")

    provenance = {
        "finding_id": data["finding_id"], "form": path.name, "prompt_version": PROMPT_VERSION,
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "refill": refill, "fields": todo, "accepted_values": values, "attempts": attempts,
    }
    provenance_dir.mkdir(parents=True, exist_ok=True)
    (provenance_dir / f"{data['finding_id']}.json").write_text(json.dumps(provenance, indent=2) + "\n")

    if values is None:
        raise FillError(f"{path.name}: LLM values rejected after {MAX_ATTEMPTS} attempts: "
                        + "; ".join(attempts[-1]["problems"]))

    for name, v in values.items():
        where, param_name = name.rsplit(".", 1)
        step = doc["inject"] if where == "inject" else doc["probe"][int(where[6:-1])]
        if step.get("args") is None:
            step["args"] = {}
        param = refs[name][1]
        step["args"][param_name] = HexCapsInt(v, width=2) if param.hex else v
    doc["approved_by_human"] = False  # new values: a human must look again
    target = out or path
    with target.open("w") as fh:
        yaml.dump(doc, fh)
    return {"status": "filled", "values": values, "written_to": str(target)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("forms", nargs="+", type=Path)
    ap.add_argument("--refill", action="store_true", help="let the LLM choose all values again (experiment)")
    ap.add_argument("--out", type=Path, help="write the filled form here instead of in place (one form only)")
    ap.add_argument("--model", help="OpenRouter model id (default: the pipeline's fixed model)")
    ap.add_argument("--no-report-check", action="store_true")
    args = ap.parse_args(argv)
    if args.out and len(args.forms) != 1:
        ap.error("--out takes one form")

    from src.generation.llm import OpenRouterClient
    client = OpenRouterClient(model=args.model)

    failed = 0
    for path in args.forms:
        try:
            r = fill(path, client, out=args.out, refill=args.refill, check_report=not args.no_report_check)
        except FillError as e:
            failed += 1
            print(f"REJECTED {e}")
            continue
        if r["status"] == "filled":
            shown = ", ".join(f"{k}={v}" for k, v in r["values"].items())
            print(f"FILLED   {path.name}: {shown}\n         -> {r['written_to']} (approved_by_human: false)")
        else:
            print(f"OK       {path.name}: {r['status']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
