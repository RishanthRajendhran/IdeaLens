"""Tests for the Inkling-2-Mini unified format classifier and outline extractor."""
from __future__ import annotations

import json
import math
import sys
import types

import numpy as np
import pytest

import idealens as il
from idealens import cli, formats as F, inkling, thresholds as T
from idealens.providers import Reply, make


SAMPLE_OUTLINE = """Format: News Article

Document Description:
A concise local news report covering a municipal vote.

Global Themes:
- The council approved a library renovation budget.

Outline:
[Central Development] The council voted 7-2 to approve $18 million for library renovations.
[Background Context] Attendance at after-school programs rose 40 percent since 2022."""


class FakeInklingProvider(inkling.InklingProvider):
    def __init__(self, name="inkling", reply_text=SAMPLE_OUTLINE, **kw):
        super().__init__(name=name, **kw)
        self.reply_text = reply_text
        self.calls = []

    def _sample_messages(self, messages, max_tokens):
        self.calls.append((messages, max_tokens))
        return Reply(
            text=self.reply_text,
            usage={"input": 120, "output": 80, "cost_usd": 0.0},
            finish="stop",
            host="fake-tinker",
            cost_usd=0.0,
        )


class FakeBackend:
    name = "fake"

    def encode(self, text):
        return list(range(len(text.split())))

    def score_ids(self, id_lists):
        return np.array([[math.log(0.05), math.log(0.95)]] * len(id_lists))


@pytest.fixture
def det():
    from pathlib import Path
    th = il.Thresholds(json.loads((Path(__file__).parent / "data/idealens_thresholds.json").read_text()), "test")
    return il.Detector("IdeaLens", backend=FakeBackend(), thresholds=th)


def test_prompts_and_vocabularies():
    raw_sys = inkling.system_prompt("raw")
    para_sys = inkling.system_prompt("deleaked")
    assert "accurate wording" in raw_sys
    assert "source-independent paraphrased wording" in para_sys
    assert "# ROLE VOCABULARIES" in raw_sys
    vocabs = inkling.load_role_vocabularies()
    assert set(vocabs) == set(F.FORMATS)
    assert "Central Development" in vocabs["News Article"]
    assert "Other" in vocabs["News Article"]
    assert inkling.user_prompt("hello").startswith("Format: Auto\n<document>\nhello\n</document>")
    assert inkling.user_prompt("hello", "news_article").startswith("Format: News Article\n<document>\n")


def test_parse_output_and_extract_format_only():
    parsed = inkling.parse_output(SAMPLE_OUTLINE)
    assert parsed["valid_parse"] is True
    assert parsed["format"] == "News Article"
    assert parsed["valid_role_frac"] == 1.0
    assert parsed["oov_roles"] == []
    assert len(parsed["items"]) == 2
    assert parsed["items"][0]["role_name"] == "Central Development"
    assert parsed["items"][0]["verbatim"] is False
    assert inkling.extract_format_only("Format: User Reviews\n") == "User Reviews"
    assert inkling.extract_format_only("Format: Academic Writing.") == "Academic Writing"
    assert inkling.extract_format_only("garbage output") is None


def test_truncate_prompt_tokens():
    kept, trunc = inkling._truncate_prompt_tokens([1, 2, 3, 4], [98, 99], max_prompt_tokens=10)
    assert kept == [1, 2, 3, 4] and trunc is False
    kept2, trunc2 = inkling._truncate_prompt_tokens([1, 2, 3, 4, 5, 6, 7], [98, 99], max_prompt_tokens=5)
    assert kept2 == [1, 2, 3, 98, 99] and trunc2 is True


def test_provider_factory_and_openai_transport(monkeypatch):
    p_raw = make("inkling")
    p_para = make("inkling-paraphrased")
    assert p_raw.prompt_style == "raw" and p_raw.model == inkling.INKLING_RAW_REPO
    assert p_para.prompt_style == "deleaked" and p_para.model == inkling.INKLING_PARAPHRASED_REPO

    captured = {}

    class FakeCompletions:
        def create(self, **kw):
            captured.update(kw)
            msg = types.SimpleNamespace(content=SAMPLE_OUTLINE)
            choice = types.SimpleNamespace(message=msg, finish_reason="stop")
            usage = types.SimpleNamespace(prompt_tokens=111, completion_tokens=44)
            return types.SimpleNamespace(choices=[choice], usage=usage)

    class FakeOpenAI:
        def __init__(self, base_url, api_key):
            captured["base_url"] = base_url
            captured["api_key"] = api_key
            self.chat = types.SimpleNamespace(completions=FakeCompletions())

    fake_openai = types.SimpleNamespace(OpenAI=FakeOpenAI)
    monkeypatch.setitem(sys.modules, "openai", fake_openai)

    gpu_prov = make("inkling", model="idealens-extractor", base_url="http://localhost:8000/v1")
    outline, reply = gpu_prov.extract_one("A city council voted.")
    assert captured["base_url"] == "http://localhost:8000/v1"
    assert captured["model"] == "idealens-extractor"
    assert captured["temperature"] == 0.0
    assert outline.format == "News Article" and len(outline.items) == 2
    assert reply.usage == {"input": 111, "output": 44}


def test_parse_sampled_tokens_utf8_fallback(monkeypatch):
    class FakeParseError(Exception):
        pass

    class FakeText:
        def __init__(self, text):
            self.text = text

    class FakeThinking:
        def __init__(self, text):
            self.text = text

    class FakeParseErrorContent:
        def __init__(self, msg):
            self.error_message = msg

    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def feed(self, toks):
            yield types.SimpleNamespace(update=types.SimpleNamespace(content=FakeText("Format: News Article\n")))
            raise FakeParseError("invalid streamed UTF-8")

        def finish(self):
            pass

    class FakeParser:
        def parse_tokens(self, toks):
            raise FakeParseError("truncated")

        def parse_stream(self):
            return FakeStream()

    fake_chat = types.SimpleNamespace(
        Text=FakeText,
        Thinking=FakeThinking,
        ParseErrorContent=FakeParseErrorContent,
        MessageChannel=types.SimpleNamespace(Analysis="analysis"),
    )
    fake_errors = types.SimpleNamespace(ParseError=FakeParseError)
    fake_tml = types.SimpleNamespace(chat=fake_chat, parse_errors=fake_errors)
    monkeypatch.setitem(sys.modules, "tml_renderers", fake_tml)
    monkeypatch.setitem(sys.modules, "tml_renderers.chat", fake_chat)
    monkeypatch.setitem(sys.modules, "tml_renderers.parse_errors", fake_errors)

    res = inkling.parse_sampled_tokens(FakeParser(), [1, 2, 3])
    assert res["text"] == "Format: News Article"
    assert "invalid streamed UTF-8" in res["parse_error"]


def test_classify_extract_and_single_pass_pipeline(det):
    prov = FakeInklingProvider()
    fmts = il.classify(["doc one"], method="inkling", provider=prov)
    assert fmts[0].format == "News Article" and fmts[0].method == "inkling"
    assert prov.calls[-1][1] == inkling.CLASSIFY_MAX_TOKENS

    outs = il.extract(["doc auto", "doc given"], [None, "News Article"], provider=prov)
    assert outs[0].format == "News Article" and outs[0].meta["input_format"] == "Auto"
    assert outs[1].format == "News Article" and outs[1].meta["input_format"] == "News Article"

    # Single-pass il.run: 1 Inkling call per unlabelled doc (no separate classify call)
    sp = FakeInklingProvider()
    recs = il.run(["unlabelled", "given", "oos"], det, formats=[None, "News Article", "Product Page"],
                  force_fit=True, check_format=True, provider=sp)
    assert len(sp.calls) == 3
    assert recs[0]["format"] == "News Article" and recs[0]["format_method"] == "inkling"
    assert recs[0]["outline"]["items"] and recs[0]["verdict"]["ai"] is True
    assert recs[1]["format_method"] == "user" and recs[1]["format_check"]["agrees"] is True
    assert recs[2]["forced_format"] is True and recs[2]["original_format"] == "Product Page"


def test_builtin_thresholds_shortcut(tmp_path, monkeypatch):
    fake_file = tmp_path / "thresholds_auto_format.json"
    fake_data = {
        "model": "rishanthrajendhran/IdeaLens",
        "global": {"0.01": 0.0601},
        "provenance": {"extractor_provider": "inkling", "extractor_model": inkling.INKLING_RAW_REPO, "few_shot": False},
    }
    fake_file.write_text(json.dumps(fake_data))
    called = {}

    def fake_dl(repo, filename):
        called["repo"] = repo
        called["filename"] = filename
        return str(fake_file)

    fake_hub = types.SimpleNamespace(hf_hub_download=fake_dl)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hub)

    th = T.Thresholds.load("inkling")
    assert called == {"repo": inkling.INKLING_RAW_REPO, "filename": "thresholds_auto_format.json"}
    assert th.cut("global", 0.01) == 0.0601
    assert th.check("IdeaLens", {"extractor_provider": "inkling", "extractor_model": inkling.INKLING_RAW_REPO, "few_shot": False}) == []


def test_cli_dry_run_and_run_inkling(tmp_path, monkeypatch, capsys):
    src = tmp_path / "docs.jsonl"
    src.write_text(json.dumps({"id": "d1", "text": "Council voted on library."}) + "\n")
    cli.main(["run", str(src), "-o", str(tmp_path / "out.jsonl"), "--provider", "inkling", "--backend", "tinker", "--dry-run"])
    out_txt = capsys.readouterr().out
    assert "Inkling-2-Mini on Tinker is free tier" in out_txt
    assert "classify" not in out_txt.lower().split("note:")[0]

    sp = FakeInklingProvider()
    monkeypatch.setattr(cli, "_provider", lambda a: sp)
    from pathlib import Path
    th = il.Thresholds(json.loads((Path(__file__).parent / "data/idealens_thresholds.json").read_text()), "test")
    monkeypatch.setattr(cli, "_detector", lambda a: il.Detector("IdeaLens", backend=FakeBackend(), thresholds=th))
    cli.main(["run", str(src), "-o", str(tmp_path / "out.jsonl"), "--provider", "inkling"])
    rows = [json.loads(l) for l in open(tmp_path / "out.jsonl")]
    assert len(rows) == 1 and rows[0]["format"] == "News Article" and len(sp.calls) == 1


def test_tinker_backend_defaults_to_inkling(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    from idealens import pipeline
    from idealens.providers import Provider

    class FakeTinkerBackend(FakeBackend):
        name = "tinker"

    th = il.Thresholds(json.loads((Path(__file__).parent / "data/idealens_thresholds.json").read_text()), "test")
    det_tinker = il.Detector("IdeaLens", backend=FakeTinkerBackend(), thresholds=th)

    # provider=None with tinker backend defaults to single-pass inkling
    sp = FakeInklingProvider()
    seen = {}

    def fake_make(name, *args, **kw):
        seen["name"] = name
        return sp

    monkeypatch.setattr(pipeline, "make_provider", fake_make)
    recs = il.run(["Council voted on library."], det_tinker)
    assert seen["name"] == "inkling"
    assert len(sp.calls) == 1
    assert recs[0]["format_method"] == "inkling"

    # Explicit non-Inkling provider still overrides the tinker default
    class ExplicitLLM(Provider):
        name, model = "fake-explicit", "fake-1"

        def __init__(self):
            self.calls = []

        def generate(self, p):
            self.calls.append(p.kind)
            if p.kind == "classify":
                return Reply("News Article", {"input": 3, "output": 1})
            role = sorted(il.extract.__globals__["prompts"].assets.extraction()["formats"]["News Article"]["role_names"])[0]
            body = json.dumps({"document_description": "d", "global_themes": ["t"],
                               "items": [{"role_name": role, "content": "idea", "verbatim": False}]})
            return Reply(body, {"input": 10, "output": 5})

    explicit = ExplicitLLM()
    recs2 = il.run(["Council voted on library."], det_tinker, provider=explicit)
    assert explicit.calls == ["classify", "extract"]
    assert recs2[0]["format_method"] == "llm"

    # CLI --backend tinker --dry-run defaults to inkling; explicit --provider gemini overrides
    src = tmp_path / "docs.jsonl"
    src.write_text(json.dumps({"id": "d1", "text": "Council voted on library."}) + "\n")
    cli.main(["run", str(src), "-o", str(tmp_path / "o1.jsonl"), "--backend", "tinker", "--dry-run"])
    out_default = capsys.readouterr().out
    assert "inkling/" in out_default and "Inkling-2-Mini on Tinker is free tier" in out_default

    cli.main(["run", str(src), "-o", str(tmp_path / "o2.jsonl"), "--backend", "tinker", "--provider", "gemini", "--dry-run"])
    out_gemini = capsys.readouterr().out
    assert "gemini/gemini-3.7-flash" in out_gemini
