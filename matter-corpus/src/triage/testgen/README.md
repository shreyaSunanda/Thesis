# Test case generation for TLC findings (SpecLens-style skeleton)

Turns a gap found by TLC ("event X in phase Y, no rule in the spec") into a test on the
real Matter SDK, without writing new test code per finding.

Every test makes the same four moves: **REACH** the phase, **INJECT** the event once,
**PROBE** with normal traffic, **CLASSIFY** which listed outcome happened. Only the
values change per finding.

## Files

| File | Role | Written by |
|---|---|---|
| `paftp/PafTestHarness.h` | the fixed part: one tool per TLA+ phase/event, a recorder that watches the SDK, the verdict printer | once, by hand |
| `paftp/finding_template.cpp.tmpl` | the test shape with `{{slots}}` | once, by hand |
| `paftp/findings/finding_<id>.yaml` | the form for one finding; each field says who fills it (code / human / llm) | per finding |
| `paftp/profile.py` | phase/event → tool tables, tool arguments, what outcome conditions may use, facts for the LLM prompt | once, by hand |
| `generate.py` | checks a form, fills the template, optionally builds and runs it in the SDK | program |
| `fill_values.py` | LLM step: fills only blank (`~`) number fields; reply is checked, retried once, recorded | program + LLM |
| `paftp/TestPafFinding_*.cpp` | the first three tests, written by hand to validate the skeleton | reference |
| `paftp/generated/` | tests generated from the forms (drafts until the form is approved) | program |

## Who decides what

* **Program:** phase, event, REACH and INJECT tools (from the TLC report).
* **Human:** security property, probe steps, possible outcomes and which ones break the
  property, and `approved_by_human: true`. Nothing is built or run before approval.
* **LLM:** concrete values only (sequence numbers, payload bytes). It cannot add steps or
  change tools, properties or outcomes.
* **Real SDK:** which outcome actually happens.

## Commands (from `matter-corpus/`)

```bash
# check all forms and write draft tests for review
python -m src.triage.testgen.generate --draft
# build and run the approved forms in the SDK, verdicts in paftp/generated/results.json
python -m src.triage.testgen.generate --run --sdk /path/to/connectedhomeip
# LLM step: fill the blank numbers of a form (needs OPENROUTER_API_KEY)
python -m src.triage.testgen.fill_values src/triage/testgen/paftp/findings/finding_X.yaml
# tests
pytest tests/test_testgen.py tests/test_fill_values.py
```

Output of each test: a `[TRIAGE]` line (which outcome, VIOLATED / HOLDS / NEEDS_HUMAN)
and an `[EVIDENCE]` line (what the SDK delivered, sent, closed, its final state). A test
fails only for NEEDS_HUMAN: the SDK did something no listed outcome predicted.

`--run` copies the harness and tests into `src/wifipaf/tests/` of the SDK and adds them
to its `BUILD.gn` (build dir `out/linux-x64-tests-clang`).

## Status

* Finding B (data packet during the handshake) reproduces the manual result: attacker
  data delivered (VIOLATED) and, with the second form `B_RealPacketLost`, the real
  Commissioner packet lost (VIOLATED, DoS).
* HandshakeInEstablished: HOLDS. CloseInHandshake: VIOLATED, candidate finding; still to
  check whether wpa_supplicant delivers frames after the publish is cancelled.
* All forms are still `approved_by_human: false`; properties and outcomes need review.
* Not done yet: form starter (TLC report → new form), real LLM runs, the 10 harness
  tools that have never been run, `SendPacket` (no SDK call), the other 16 findings.

The forms are checked against `tla_models/core_4.20.3_session/verification/PAFTPSessionNaive/report.json`,
which is committed for this reason although verification outputs are otherwise gitignored.
