"""LLM step (src/triage/testgen/fill_values): the LLM fills only blank numbers, code checks them.

Uses a stand-in LLM, so no API key or network is needed.
"""
import json

import pytest

from src.generation.llm import LLMResponse
from src.triage.testgen import fill_values as F
from src.triage.testgen import generate as G
from src.triage.testgen.paftp import profile as P

BLANK_ARGS = {
    "args: { sn: 1, payload: 0xEE }": "args: { sn: ~, payload: ~ }",
    "args: { ack: 0, sn: 0, payload: 0xAA }": "args: { ack: ~, sn: ~, payload: ~ }",
    "args: { sn: 1, payload: 0xBB }": "args: { sn: ~, payload: ~ }",
}
GOOD = {"inject.sn": 1, "inject.payload": "0xEE",
        "probe[1].ack": 0, "probe[1].sn": 0, "probe[1].payload": 170,
        "probe[2].sn": 1, "probe[2].payload": "0xBB"}


class FakeLLM:
    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def complete(self, prompt, *, max_tokens):
        self.prompts.append(prompt)
        r = self.replies.pop(0)
        return LLMResponse(text=r if isinstance(r, str) else json.dumps(r),
                           requested_model="fake", actual_model="fake", finish_reason="stop")


@pytest.fixture
def blank_form(tmp_path):
    text = (P.FINDINGS_DIR / "finding_B.yaml").read_text()
    for old, new in BLANK_ARGS.items():
        assert old in text
        text = text.replace(old, new)
    text = text.replace("approved_by_human: false", "approved_by_human: true")
    path = tmp_path / "finding_B.yaml"
    path.write_text(text)
    return path


def test_blank_form_is_refused_by_the_generator(blank_form):
    with pytest.raises(G.FormError) as e:
        G.check_form(G.load_form(blank_form))
    assert any("not filled yet" in p for p in e.value.problems)


def test_fill_writes_values_keeps_comments_and_resets_approval(blank_form, tmp_path):
    llm = FakeLLM(GOOD)
    r = F.fill(blank_form, llm, provenance_dir=tmp_path / "prov")
    assert r["status"] == "filled"
    text = blank_form.read_text()
    assert "# llm" in text and "# human" in text          # comments kept
    assert "approved_by_human: false" in text             # human must look again
    assert "payload: 0xEE" in text and "payload: 0xAA" in text
    form = G.load_form(blank_form)
    G.check_form(form)                                    # now passes the generator's checks
    cpp = G.render(form, P.TEMPLATE.read_text())
    assert "o.Delivered(0xEE)" in cpp                     # outcome follows the chosen value
    prov = json.loads((tmp_path / "prov" / "B.json").read_text())
    assert prov["prompt_version"] == F.PROMPT_VERSION and prov["accepted_values"]["probe[1].payload"] == 170


def test_prompt_shows_human_parts_and_only_blank_fields(blank_form):
    llm = FakeLLM(GOOD)
    F.fill(blank_form, llm, provenance_dir=blank_form.parent / "prov")
    prompt = llm.prompts[0]
    assert "Security property: No data received before the PAFTP handshake" in prompt
    assert "queues the early packet" in prompt
    assert "<inject.payload>" in prompt and '"probe[2].sn"' in prompt


@pytest.mark.parametrize("bad, msg", [
    ({**GOOD, "probe[3].sn": 4}, "may not be filled"),             # tries to add a field
    ({k: v for k, v in GOOD.items() if k != "inject.sn"}, "missing fields"),
    ({**GOOD, "inject.sn": 300}, "is not a u8"),                    # out of range
    ({**GOOD, "probe[2].payload": "0xEE"}, "payloads must differ"),  # same marker twice
    ({**GOOD, "inject.sn": "one"}, "must be an integer"),
    ("Sure! Here are the values: sn=1", "not JSON"),
])
def test_bad_reply_is_retried_then_rejected(blank_form, tmp_path, bad, msg):
    before = blank_form.read_text()
    llm = FakeLLM(bad, bad)
    with pytest.raises(F.FillError) as e:
        F.fill(blank_form, llm, provenance_dir=tmp_path / "prov")
    assert msg in str(e.value)
    assert len(llm.prompts) == F.MAX_ATTEMPTS
    assert "REJECTED" in llm.prompts[1] and msg in llm.prompts[1]  # retry is told why
    assert blank_form.read_text() == before                         # nothing written


def test_second_attempt_can_succeed(blank_form, tmp_path):
    llm = FakeLLM({**GOOD, "probe[2].payload": "0xEE"}, GOOD)
    assert F.fill(blank_form, llm, provenance_dir=tmp_path / "prov")["status"] == "filled"


def test_code_fence_is_accepted(blank_form, tmp_path):
    llm = FakeLLM("```json\n" + json.dumps(GOOD) + "\n```")
    assert F.fill(blank_form, llm, provenance_dir=tmp_path / "prov")["status"] == "filled"


def test_filled_form_needs_no_llm(tmp_path):
    llm = FakeLLM()
    r = F.fill(P.FINDINGS_DIR / "finding_B.yaml", llm, provenance_dir=tmp_path)
    assert r["status"] == "nothing to fill" and not llm.prompts


def test_refill_writes_a_copy_and_leaves_the_form(tmp_path):
    src = P.FINDINGS_DIR / "finding_B.yaml"
    before = src.read_text()
    out = tmp_path / "copy.yaml"
    llm = FakeLLM({**GOOD, "inject.sn": 0})
    F.fill(src, llm, out=out, refill=True, provenance_dir=tmp_path / "prov")
    assert src.read_text() == before
    assert "sn: 0, payload: 0xEE" in out.read_text()


def test_broken_form_is_not_sent_to_the_llm(blank_form, tmp_path):
    blank_form.write_text(blank_form.read_text().replace("reach: ReachHandshake", "reach: ReachEstablished"))
    llm = FakeLLM()
    with pytest.raises(F.FillError, match="fix the form first"):
        F.fill(blank_form, llm, provenance_dir=tmp_path)
    assert not llm.prompts
