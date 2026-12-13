"""
Generator: finding form (YAML) + fixed template -> SDK test -> build -> run -> verdict.

    form (findings/<id>.yaml)  --check-->  refused, with every problem listed
                               --fill--->  generated/TestPafFinding_<id>.cpp
    --run:  copy harness + test into the SDK, add to BUILD.gn, build, run,
            read the [TRIAGE]/[EVIDENCE] lines -> generated/results.json

The generator makes no decisions. It copies values from the form into the
template's slots, after checking that:
  * the form is approved by a human (approved_by_human: true); --draft writes
    an unapproved form's test for review only, and never builds or runs it;
  * (phase, event) is a real finding in the model's TLC report;
  * REACH is the tool for that phase, INJECT a tool allowed for that event
    (paftp/profile.py lists them; an event without a tool is refused);
  * every action's arguments are exactly its parameters, in range;
  * behaviour conditions use only the recorded facts (o.Delivered(x),
    o.state, o.closeCount, ...), constants and operators: no other code.

Usage (from matter-corpus/):
    python -m src.triage.testgen.generate                       # all forms in paftp/findings/
    python -m src.triage.testgen.generate paftp/findings/finding_B.yaml --draft
    python -m src.triage.testgen.generate --run --sdk /mnt/matter/connectedhomeip
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .paftp import profile as P

CORPUS_ROOT = Path(__file__).resolve().parents[3]  # matter-corpus/
DEFAULT_BUILD_DIR = "out/linux-x64-tests-clang"

REQUIRED_KEYS = {
    "finding_id", "model", "phase", "event", "spec_ref", "property",
    "reach", "inject", "probe", "behaviours", "approved_by_human",
}


class FormError(Exception):
    def __init__(self, path: Path, problems: list[str]):
        self.path, self.problems = path, problems
        super().__init__(f"{path.name}: " + "; ".join(problems))


@dataclass
class Form:
    path: Path
    data: dict
    sha256: str
    problems: list[str] = field(default_factory=list)

    @property
    def finding_id(self) -> str:
        return str(self.data.get("finding_id"))

    @property
    def approved(self) -> bool:
        return self.data.get("approved_by_human") is True


# --------------------------------------------------------------------------- checks

def load_form(path: Path) -> Form:
    raw = path.read_bytes()
    data = yaml.safe_load(raw)
    if not isinstance(data, dict):
        raise FormError(path, ["not a YAML mapping"])
    return Form(path, data, hashlib.sha256(raw).hexdigest())


def check_form(form: Form, check_report: bool = True) -> None:
    """Fill form.problems; raise FormError if there are any."""
    d, problems = form.data, form.problems

    missing = REQUIRED_KEYS - d.keys()
    if missing:
        raise FormError(form.path, [f"missing field(s): {', '.join(sorted(missing))}"])
    unknown = d.keys() - REQUIRED_KEYS
    if unknown:
        problems.append(f"unknown field(s): {', '.join(sorted(unknown))}")

    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", form.finding_id):
        problems.append(f"finding_id {form.finding_id!r} must be a C identifier")
    for key in ("spec_ref", "property"):
        if not isinstance(d[key], str) or not d[key].strip():
            problems.append(f"{key} must be a non-empty string")
    if not isinstance(d["approved_by_human"], bool):
        problems.append("approved_by_human must be true or false")

    phase, event = d["phase"], d["event"]
    expected_reach = P.PHASE_TO_REACH.get(phase)
    if expected_reach is None:
        problems.append(f"phase {phase!r} has no REACH tool (known: {', '.join(P.PHASE_TO_REACH)})")
    elif d["reach"] != expected_reach:
        problems.append(f"reach must be {expected_reach} for phase {phase}, not {d['reach']!r}")

    allowed = P.EVENT_TO_ACTIONS.get(event)
    inject = d["inject"]
    if allowed is None:
        problems.append(f"event {event!r} is not an event of the model")
    elif not allowed:
        problems.append(f"event {event!r} has no SDK-side tool in the harness yet")
    elif not isinstance(inject, dict) or inject.get("action") not in allowed:
        got = inject.get("action") if isinstance(inject, dict) else inject
        problems.append(f"inject action {got!r} is not allowed for event {event} (allowed: {', '.join(allowed)})")
    else:
        _check_call(inject, "inject", problems)

    probe = d["probe"] or []
    if not isinstance(probe, list):
        problems.append("probe must be a list (may be empty)")
    else:
        for i, step in enumerate(probe):
            _check_call(step, f"probe[{i}]", problems)

    behaviours = d["behaviours"]
    if not isinstance(behaviours, list) or not behaviours:
        problems.append("behaviours must be a non-empty list")
    else:
        refs = value_refs(d)
        for i, b in enumerate(behaviours):
            _check_behaviour(b, f"behaviours[{i}]", problems, refs)

    _check_distinct(d, problems)

    if check_report and not problems:
        _check_against_report(d, problems)

    if problems:
        raise FormError(form.path, problems)


def _check_call(step, where: str, problems: list[str]) -> None:
    if not isinstance(step, dict) or "action" not in step:
        problems.append(f"{where}: needs an 'action'")
        return
    name = step["action"]
    action = P.ACTIONS.get(name)
    if action is None:
        problems.append(f"{where}: unknown action {name!r}")
        return
    args = step.get("args") or {}
    if not isinstance(args, dict):
        problems.append(f"{where}: args must be a mapping")
        return
    want = [p.name for p in action.params]
    if set(args) != set(want):
        problems.append(f"{where}: {name} takes ({', '.join(want) or 'no arguments'}), got ({', '.join(args) or 'none'})")
        return
    for p in action.params:
        v = args[p.name]
        if v is None:
            problems.append(f"{where}: {p.name} is not filled yet (run the LLM step: fill_values)")
        elif p.kind == "bool":
            if not isinstance(v, bool):
                problems.append(f"{where}: {p.name} must be true or false")
        elif isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= P.KIND_MAX[p.kind]:
            problems.append(f"{where}: {p.name}={v!r} is not a {p.kind} (0..{P.KIND_MAX[p.kind]})")


_REF = r"(?:inject|probe\[\d+\])\.[A-Za-z_]\w*"

_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<delivered>o\.Delivered\(\s*(?P<byte>0[xX][0-9A-Fa-f]+|\d+|""" + _REF + r""")\s*\))
  | (?P<ref>""" + _REF + r""")
  | (?P<field>o\.(?P<fname>[A-Za-z_]\w*))
  | (?P<num>0[xX][0-9A-Fa-f]+|\d+)
  | (?P<ident>[A-Za-z_]\w*)
  | (?P<op>&&|\|\||==|!=|>=|<=|>|<|!|\(|\))
""", re.VERBOSE)


def value_refs(d: dict) -> dict[str, tuple]:
    """Every argument of the form's steps, by name: 'inject.payload', 'probe[1].sn', ...

    Maps to (value or None if not filled yet, Param). Behaviour conditions may use
    these names, so the human can write them before the LLM has chosen the numbers.
    """
    refs = {}
    steps = [("inject", d.get("inject"))] + [(f"probe[{i}]", s) for i, s in enumerate(d.get("probe") or [])]
    for where, step in steps:
        if not isinstance(step, dict) or step.get("action") not in P.ACTIONS:
            continue
        args = step.get("args") or {}
        for p in P.ACTIONS[step["action"]].params:
            refs[f"{where}.{p.name}"] = (args.get(p.name) if isinstance(args, dict) else None, p)
    return refs


def _render_value(value, param) -> str:
    if param.kind == "bool":
        return "true" if value else "false"
    return f"0x{value:02X}" if param.hex else str(value)


def translate_condition(expr: str, refs: dict | None = None, resolve: bool = False) -> str:
    """Check a behaviour condition against the whitelist and return it as C++.

    refs: the form's value references (value_refs). With resolve=True every reference
    is replaced by its number, which must be filled by then.
    Raises ValueError naming the first token that is not allowed.
    """
    refs = refs or {}

    def ref_value(name: str, needs_byte: bool) -> str:
        if name not in refs:
            raise ValueError(f"{name} is not an argument of this form's steps "
                             f"(known: {', '.join(refs) or 'none'})")
        value, param = refs[name]
        if needs_byte and param.kind != "u8":
            raise ValueError(f"Delivered() takes one byte, {name} is a {param.kind}")
        if not resolve:
            return name
        if value is None:
            raise ValueError(f"{name} is not filled yet")
        return _render_value(value, param)

    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("empty condition")
    out, pos, depth, uses_obs = [], 0, 0, False
    while pos < len(expr):
        m = _TOKEN.match(expr, pos)
        if not m:
            raise ValueError(f"not allowed at {expr[pos:pos + 15]!r}")
        pos = m.end()
        if m.group("ws"):
            out.append(" ")
        elif m.group("delivered"):
            arg = m.group("byte")
            if re.fullmatch(_REF, arg):
                arg = ref_value(arg, needs_byte=True)
            elif int(arg, 0) > 0xFF:
                raise ValueError(f"Delivered() takes one byte, got {arg}")
            out.append(f"o.Delivered({arg})")
            uses_obs = True
        elif m.group("ref"):
            out.append(ref_value(m.group("ref"), needs_byte=False))
        elif m.group("field"):
            if m.group("fname") not in P.OBS_FIELDS:
                raise ValueError(f"o.{m.group('fname')} is not a recorded fact "
                                 f"(allowed: {', '.join(sorted(P.OBS_FIELDS))}, Delivered(x))")
            out.append(m.group("field"))
            uses_obs = True
        elif m.group("num"):
            out.append(m.group("num"))
        elif m.group("ident"):
            name = m.group("ident")
            if name not in P.CONSTANTS:
                raise ValueError(f"{name!r} is not an allowed constant")
            out.append(P.CONSTANTS[name])
        else:
            op = m.group("op")
            depth += {"(": 1, ")": -1}.get(op, 0)
            if depth < 0:
                raise ValueError("unbalanced ')'")
            out.append(op)
    if depth:
        raise ValueError("unbalanced '('")
    if not uses_obs:
        raise ValueError("does not look at the observation (o.…)")
    return re.sub(r" +", " ", "".join(out)).strip()


def _check_distinct(d: dict, problems: list[str]) -> None:
    """Payload bytes must all differ, or o.Delivered(x) cannot tell the messages apart."""
    seen = {}
    for name, (value, param) in value_refs(d).items():
        if param.name in P.DISTINCT_PARAMS and value is not None:
            if value in seen:
                problems.append(f"{name} = {_render_value(value, param)} is the same as {seen[value]}; "
                                f"payloads must differ so the test can tell messages apart")
            seen.setdefault(value, name)


def _check_behaviour(b, where: str, problems: list[str], refs: dict | None = None) -> None:
    if not isinstance(b, dict) or set(b) != {"name", "matches", "breaks_property"}:
        problems.append(f"{where}: needs exactly name, matches, breaks_property")
        return
    if not isinstance(b["name"], str) or not b["name"].strip() or "\n" in b["name"]:
        problems.append(f"{where}: name must be a one-line string")
    if not isinstance(b["breaks_property"], bool):
        problems.append(f"{where}: breaks_property must be true or false")
    try:
        translate_condition(b["matches"], refs)
    except ValueError as e:
        problems.append(f"{where}: condition {b['matches']!r}: {e}")


def _strip_quotes(v) -> str:
    return str(v).strip().strip('"')


def _check_against_report(d: dict, problems: list[str]) -> None:
    model = CORPUS_ROOT / d["model"]
    report = model.parent / "verification" / model.stem / "report.json"
    if not report.is_file():
        problems.append(f"no TLC report at {report.relative_to(CORPUS_ROOT)}")
        return
    findings = json.loads(report.read_text()).get("findings", [])
    pairs = {(_strip_quotes(f["pre_state"].get("phase")), _strip_quotes(f["pre_state"].get("pendingEvent")))
             for f in findings if "pre_state" in f}
    if (d["phase"], d["event"]) not in pairs:
        problems.append(f"({d['phase']}, {d['event']}) is not a finding in {report.relative_to(CORPUS_ROOT)}")


# --------------------------------------------------------------------------- rendering

def _c_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _one_line(s: str) -> str:
    return " ".join(str(s).split())


def render_call(step: dict) -> str:
    action = P.ACTIONS[step["action"]]
    args = step.get("args") or {}
    parts = []
    for p in action.params:
        parts.append(f"/* {p.name} */ {_render_value(args[p.name], p)}")
    return f"{step['action']}({', '.join(parts)})"


def render(form: Form, template: str) -> str:
    d = form.data
    inject_action = P.ACTIONS[d["inject"]["action"]]
    inject = render_call(d["inject"])
    if not inject_action.returns_error:  # e.g. LetTimePass: no result to record
        inject = f"[&] {{ {inject}; return CHIP_NO_ERROR; }}()"

    probe_lines = []
    for step in d["probe"] or []:
        call = render_call(step)
        probe_lines.append(f"Probe({call});" if P.ACTIONS[step["action"]].returns_error else f"{call};")
    probe = "\n    ".join(probe_lines) if probe_lines else "// (no probe steps)"

    refs = value_refs(d)
    behaviour_lines = []
    for b in d["behaviours"]:
        behaviour_lines.append(
            f"{{ {_c_string(b['name'])},\n"
            f"          [](const Observation & o) {{ return {translate_condition(b['matches'], refs, resolve=True)}; }}, "
            f"/* breaksProperty */ {'true' if b['breaks_property'] else 'false'} }},"
        )
    behaviours = "\n        ".join(behaviour_lines)

    slots = {
        "FINDING_ID": form.finding_id,
        "PHASE": _one_line(d["phase"]),
        "EVENT": _one_line(d["event"]),
        "SPEC_REF": _one_line(d["spec_ref"]),
        "PROPERTY": _one_line(d["property"]),
        "REACH": f"{d['reach']}();",
        "INJECT": inject,
        "PROBE": probe,
        "BEHAVIOURS": behaviours,
    }
    # The template's leading /* ... */ comment explains the slots by name; it is for
    # readers of the template, so drop it rather than fill the slot names inside it.
    out = re.sub(r"\A\s*/\*.*?\*/\s*", "", template, count=1, flags=re.S)
    for key, value in slots.items():
        out = out.replace("{{" + key + "}}", value)
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", out)
    if leftover:
        raise RuntimeError(f"template slots not filled: {leftover}")

    status = "APPROVED" if form.approved else "DRAFT, NOT APPROVED: for review only, never built or run"
    header = (f"// GENERATED by src/triage/testgen/generate.py from {form.path.name} "
              f"(sha256 {form.sha256[:12]}). Do not edit: change the form and regenerate.\n"
              f"// Status: {status}\n"
              f"// Slots: phase/event/reach/inject action from the TLC report (code); property, probe steps,\n"
              f"// behaviours and approval by a human; argument values by the LLM. See the form.\n")
    return header + out


# --------------------------------------------------------------------------- SDK

def install(sdk: Path, tests: list[Path]) -> None:
    dest = sdk / P.SDK_TEST_DIR
    shutil.copy2(P.HARNESS, dest / P.HARNESS.name)
    for t in tests:
        shutil.copy2(t, dest / t.name)

    build_gn = dest / "BUILD.gn"
    text = build_gn.read_text()
    m = re.search(r'(chip_test_suite\("tests"\)\s*\{.*?test_sources\s*=\s*\[)(.*?)(\n\s*\])', text, re.S)
    if not m:
        raise RuntimeError(f"cannot find test_sources in {build_gn}")
    names = set(re.findall(r'"([^"]+)"', m.group(2))) | {t.name for t in tests}
    body = "".join(f'\n    "{n}",' for n in sorted(names))
    new = text[:m.start(2)] + body + text[m.end(2):]
    if new != text:
        build_gn.write_text(new)


def build_and_run(sdk: Path, build_dir: str, tests: list[Path]) -> dict[str, dict]:
    targets = " ".join(f"tests/{t.stem}" for t in tests)
    cmd = f"source scripts/activate.sh >/dev/null 2>&1 && ninja -C {build_dir} {targets}"
    b = subprocess.run(["bash", "-c", cmd], cwd=sdk, capture_output=True, text=True)
    if b.returncode != 0:
        sys.stderr.write(b.stdout[-4000:] + b.stderr[-4000:])
        raise RuntimeError("SDK build failed (output above)")

    results = {}
    for t in tests:
        r = subprocess.run([str(sdk / build_dir / "tests" / t.stem)], cwd=sdk, capture_output=True, text=True, timeout=300)
        out = r.stdout + r.stderr
        triage = re.search(r'\[TRIAGE\] finding=(\S+) behaviour=(?:"([^"]*)"|(UNKNOWN)) property=(\S+)', out)
        evidence = re.search(r"\[EVIDENCE\] (.*)", out)
        results[t.stem] = {
            "finding_id": triage.group(1) if triage else None,
            "behaviour": (triage.group(2) or triage.group(3)) if triage else None,
            "property": triage.group(4) if triage else "NO_VERDICT",
            "evidence": evidence.group(1).strip() if evidence else None,
            "test_exit_code": r.returncode,
        }
    return results


# --------------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("forms", nargs="*", type=Path, help=f"form files (default: all in {P.FINDINGS_DIR.name}/)")
    ap.add_argument("--draft", action="store_true", help="also write tests for unapproved forms (review only, never run)")
    ap.add_argument("--out", type=Path, default=P.GENERATED_DIR, help="where generated tests go")
    ap.add_argument("--run", action="store_true", help="install approved tests in the SDK, build, run, collect verdicts")
    ap.add_argument("--sdk", type=Path, help="SDK root (connectedhomeip), needed with --run")
    ap.add_argument("--build-dir", default=DEFAULT_BUILD_DIR, help="SDK build dir, relative to --sdk")
    ap.add_argument("--no-report-check", action="store_true", help="skip the check against the TLC report")
    args = ap.parse_args(argv)

    if args.run and not args.sdk:
        ap.error("--run needs --sdk")
    paths = args.forms or sorted(P.FINDINGS_DIR.glob("*.yaml"))
    template = P.TEMPLATE.read_text()
    args.out.mkdir(parents=True, exist_ok=True)

    refused, approved_tests, drafts = 0, [], []
    for path in paths:
        try:
            form = load_form(path)
            check_form(form, check_report=not args.no_report_check)
        except FormError as e:
            refused += 1
            print(f"REFUSED  {e.path.name}")
            for p in e.problems:
                print(f"           - {p}")
            continue
        if not form.approved and not args.draft:
            print(f"SKIPPED  {path.name}: approved_by_human is false (use --draft to write it for review)")
            continue
        test = args.out / f"{P.TEST_PREFIX}{form.finding_id}.cpp"
        test.write_text(render(form, template))
        (approved_tests if form.approved else drafts).append(test)
        print(f"{'WROTE   ' if form.approved else 'DRAFT   '} {test.relative_to(CORPUS_ROOT) if test.is_relative_to(CORPUS_ROOT) else test}")

    if args.run:
        if drafts:
            print(f"not running {len(drafts)} draft(s): only approved forms are built and run")
        if approved_tests:
            install(args.sdk, approved_tests)
            results = build_and_run(args.sdk, args.build_dir, approved_tests)
            for name, r in results.items():
                print(f"{r['property']:<12} {name}: {r['behaviour']}")
                if r["evidence"]:
                    print(f"             {r['evidence']}")
            record = {"run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "sdk": str(args.sdk), "results": results}
            (args.out / "results.json").write_text(json.dumps(record, indent=2) + "\n")
        else:
            print("nothing to run: no approved forms")

    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
