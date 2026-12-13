"""Generator (src/triage/testgen): it copies, never decides, and refuses bad forms."""
import copy
from pathlib import Path

import pytest

from src.triage.testgen import generate as G
from src.triage.testgen.paftp import profile as P

B_FORM = P.FINDINGS_DIR / "finding_B.yaml"
SIMPLE_OUTCOME = [{"name": "closes", "matches": "o.closeCount > 0", "breaks_property": False}]


def _form(**changes):
    form = G.load_form(B_FORM)
    form.data = copy.deepcopy(form.data)
    form.data.update(changes)
    return form


def _problems(form, check_report=True):
    with pytest.raises(G.FormError) as e:
        G.check_form(form, check_report=check_report)
    return " | ".join(e.value.problems)


def test_all_shipped_forms_pass_the_checks():
    for path in sorted(P.FINDINGS_DIR.glob("*.yaml")):
        G.check_form(G.load_form(path))


def test_render_fills_every_slot_from_the_form():
    form = _form()
    G.check_form(form)
    cpp = G.render(form, P.TEMPLATE.read_text())
    assert "{{" not in cpp
    assert "ReachHandshake();" in cpp
    assert "const CHIP_ERROR injected = ReceivePacket(/* sn */ 1, /* payload */ 0xEE);" in cpp
    assert "Probe(ReceivePacketWithAck(/* ack */ 0, /* sn */ 0, /* payload */ 0xAA));" in cpp
    assert "return o.Delivered(0xEE); }, /* breaksProperty */ true" in cpp
    assert "DRAFT, NOT APPROVED" in cpp  # the shipped form is not approved yet


def test_same_form_gives_same_test():
    t = P.TEMPLATE.read_text()
    assert G.render(_form(), t) == G.render(_form(), t)


def test_reach_must_match_phase():
    assert "reach must be ReachHandshake" in _problems(_form(reach="ReachEstablished"))


def test_inject_action_must_belong_to_the_event():
    form = _form(inject={"action": "AppCloseSession", "args": {}})
    assert "not allowed for event ReceivePacket" in _problems(form)


def test_event_without_sdk_tool_is_refused():
    form = _form(phase="Handshake", event="SendPacket")
    assert "no SDK-side tool" in _problems(form, check_report=False)


def test_finding_must_exist_in_tlc_report():
    form = _form(phase="Established", event="AppCloseSession", reach="ReachEstablished",
                 inject={"action": "AppCloseSession", "args": {}}, behaviours=SIMPLE_OUTCOME)
    assert "is not a finding in" in _problems(form)


@pytest.mark.parametrize("args, msg", [
    ({"sn": 1}, "takes (sn, payload)"),
    ({"sn": 1, "payload": 0x1FF}, "payload=511 is not a u8"),
    ({"sn": True, "payload": 1}, "sn=True is not a u8"),
    ({"sn": 1, "payload": 1, "extra": 2}, "takes (sn, payload)"),
])
def test_llm_values_are_checked(args, msg):
    assert msg in _problems(_form(inject={"action": "ReceivePacket", "args": args}))


@pytest.mark.parametrize("expr", [
    'system("rm -rf /")',
    "o.mEp->mState == 3",
    "o.secret > 0",
    "o.Delivered(0x1FF)",
    "(o.closeCount > 0",
    "1 == 1",
    "o.closeCount > 0; abort()",
])
def test_conditions_only_use_recorded_facts(expr):
    with pytest.raises(ValueError):
        G.translate_condition(expr)


def test_condition_constants_are_qualified():
    assert G.translate_condition("o.state == kState_Connected && !o.Delivered(0xAA)") == \
        "o.state == WiFiPAFEndPoint::kState_Connected && !o.Delivered(0xAA)"


def test_void_action_as_inject_still_records_a_result():
    form = _form(phase="Established", event="AckTimeout", reach="ReachEstablished",
                 inject={"action": "LetTimePass", "args": {"ms": 15000}}, behaviours=SIMPLE_OUTCOME)
    G.check_form(form)
    cpp = G.render(form, P.TEMPLATE.read_text())
    assert "const CHIP_ERROR injected = [&] { LetTimePass(/* ms */ 15000); return CHIP_NO_ERROR; }();" in cpp


def test_unapproved_form_is_not_written_without_draft(tmp_path, capsys):
    assert G.main([str(B_FORM), "--out", str(tmp_path)]) == 0
    assert not list(tmp_path.glob("*.cpp"))
    assert "approved_by_human is false" in capsys.readouterr().out


def test_refused_form_gives_nonzero_exit(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text(B_FORM.read_text().replace("reach: ReachHandshake", "reach: ReachEstablished"))
    assert G.main([str(bad), "--draft", "--out", str(tmp_path)]) == 1
    assert not list(tmp_path.glob("*.cpp"))


def test_outcome_may_name_a_value_instead_of_a_byte():
    form = _form()
    G.check_form(form)
    refs = G.value_refs(form.data)
    assert G.translate_condition("o.Delivered(inject.payload)", refs) == "o.Delivered(inject.payload)"
    assert G.translate_condition("o.Delivered(inject.payload)", refs, resolve=True) == "o.Delivered(0xEE)"


def test_outcome_naming_a_missing_value_is_refused():
    form = _form(inject={"action": "AppCloseSession", "args": {}}, event="AppCloseSession")
    assert "inject.payload is not an argument" in _problems(form, check_report=False)


def test_same_payload_twice_is_refused():
    form = _form(inject={"action": "ReceivePacket", "args": {"sn": 1, "payload": 0xAA}})
    assert "payloads must differ" in _problems(form)
