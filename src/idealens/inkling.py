"""Inkling-2-Mini unified format classifier and outline extractor.

Two released LoRA adapters (fine-tuned on 320K WildOutlines examples):
  - `inkling` (default, raw): rishanthrajendhran/IdeaLens-Extractor-Inkling-2-Mini
    Drop-in replacement for gemini-3.7-flash outline extraction.
  - `inkling-paraphrased` (deleaked): rishanthrajendhran/IdeaLens-Extractor-Inkling-2-Mini-Paraphrased
    Produces neutral, source-independent paraphrased outlines.

Supports two transports:
  - Tinker (default, no GPU needed): uses `tinker` and `tml-renderers` against the public checkpoints.
  - OpenAI-compatible GPU server (`base_url=...`): calls a local vLLM/SGLang server hosting the adapter.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from . import assets, formats as F
from .outline import Outline
from .providers import Provider, Reply

INKLING_BASE_MODEL = "thinkingmachines/Inkling-2-Mini"
INKLING_RAW_REPO = "rishanthrajendhran/IdeaLens-Extractor-Inkling-2-Mini"
INKLING_PARAPHRASED_REPO = "rishanthrajendhran/IdeaLens-Extractor-Inkling-2-Mini-Paraphrased"

INKLING_RAW_TINKER_PATH = (
    "tinker://f59e9ed5-6ea6-558f-9be1-af2d9e3990a2:train:0/"
    "sampler_weights/scale_320k_raw_r64_roles_1797601682_sampler_step_002000"
)
INKLING_PARAPHRASED_TINKER_PATH = (
    "tinker://06df841f-3074-58f0-8f65-222dbd628e57:train:0/"
    "sampler_weights/scale_320k_deleaked_r64_roles_1796893085_sampler_step_002500"
)

INKLING_HF_REPOS = {
    "inkling": INKLING_RAW_REPO,
    "inkling-paraphrased": INKLING_PARAPHRASED_REPO,
}
INKLING_TINKER_PATHS = {
    "inkling": INKLING_RAW_TINKER_PATH,
    "inkling-paraphrased": INKLING_PARAPHRASED_TINKER_PATH,
}
INKLING_PROMPT_STYLES = {
    "inkling": "raw",
    "inkling-paraphrased": "deleaked",
}

MAX_PROMPT_TOKENS = 60_000
MAX_OUTPUT_TOKENS = 4_096
CLASSIFY_MAX_TOKENS = 20

_CANONICAL_BY_LOWER = {f.lower(): f for f in F.FORMATS}
_ITEM_LINE_RE = re.compile(r"^\[([^\[\]]+)\]\s*(.+)$")

_BASE_SYSTEM_PROMPT = """# TASK

Infer the document's latent composition and structural plan and express it as a flat, ordered, ROLE-LABELLED OUTLINE.

The latent plan is the document-implied model of what the writer chose to say, do, and include, and in what order, before those choices were realized as particular sentences, formatting, markup, and document components. A competent writer given only the outline should be able to produce a substantively, rhetorically, and structurally equivalent document.

# FORMATS

Every document must be assigned to one of these eight formats based on its purpose and structure (not its topic):
- Academic Writing: research papers, paper abstracts, theses, literature reviews (not other pages merely about academia).
- Creative Writing: short stories, novel chapters, poems, or song lyrics (not reviews or articles about literature).
- Knowledge Article: objective, neutral reference articles published on a moderated platform (like Wikipedia) or by a reputable source.
- News Article: written by journalists on current events and published by news organizations (for long reads, profiles, editorials, and essays, choose Nonfiction Writing).
- Nonfiction Writing: long reads, profiles, editorials, essays, obituaries, memoirs, and other professional nonfiction writing.
- Personal About Page: an "About Page" on a personal or hobby website containing a self-description, introduction, or profile.
- Personal Blog: written by an individual typically relating personal experiences and opinions.
- User Reviews: reviews posted by users (e.g., on Yelp, TripAdvisor).

If the input specifies `Format: Auto`, assign the single closest format from the eight above, even if the document does not fit cleanly. If the input specifies a format, use that exact format.

# EXTRACTION PRINCIPLES

- Filter scraping, OCR, navigation, markup, and ingestion artifacts rather than assigning them roles.
- Each outline item represents one locally continuous substantive, rhetorical, or structural commitment answering a single governing question, in document order.
- Choose the least fragmented segmentation that preserves every independently meaningful commitment: keep conditions, exceptions, rationales, and incidental details with their governing move; split only when a new independently meaningful commitment or bounded structural component begins.
- Enforce paraphrase and structural invariance: do not split or merge based on sentence, paragraph, or heading boundaries, and express every item's content in neutral, concise, source-independent paraphrased wording (<= 60 words per item) that avoids lifted source phrasing while preserving substantive facts, scope, attribution, and modality.
- Assign each item exactly one primary role from the chosen format's role vocabulary (or `Other` only for a genuine vocabulary gap). Do not prefix item content with labels.
- Document Description: a concise, content-blind, source-independent description of the document subtype, likely venue, audience, and register (no topic, named entities, or claims).
- Global Themes: one or more concise, source-independent sentences stating the document's highest-level substantive contributions (no item enumerations or minor details).

# OUTPUT FORMAT

Return plain text in this exact structure:

Format: <one of the eight formats>

Document Description:
<content-blind description>

Global Themes:
- <theme 1>

Outline:
[Role Name] <item content>
[Role Name] <item content>"""


@lru_cache(maxsize=1)
def load_role_vocabularies() -> dict[str, set[str]]:
    """Allowed role vocabulary per canonical format, read from the package's frozen extraction.json."""
    data = assets.extraction()
    vocabs: dict[str, set[str]] = {}
    for fmt in F.FORMATS:
        roles = set(data["formats"][fmt]["role_names"])
        roles.add("Other")
        vocabs[fmt] = roles
    return vocabs


@lru_cache(maxsize=1)
def _role_vocabularies_block() -> str:
    data = assets.extraction()
    lines = ["# ROLE VOCABULARIES", "", "Use only exact role names from the chosen format below (or Other):"]
    for fmt in F.FORMATS:
        roles = [r for r in data["formats"][fmt]["role_names"] if r != "Other"]
        lines.append(f"- {fmt}: " + " | ".join(roles) + " | Other")
    return "\n".join(lines)


@lru_cache(maxsize=4)
def system_prompt(prompt_style: str = "raw", include_roles: bool = True) -> str:
    """Return the Inkling extractor system prompt ('raw' or 'deleaked')."""
    if prompt_style not in ("raw", "deleaked"):
        raise ValueError(f"Unsupported prompt_style {prompt_style!r}; expected 'raw' or 'deleaked'")
    base = _BASE_SYSTEM_PROMPT
    if prompt_style == "raw":
        old = (
            "and express every item's content in neutral, concise, source-independent paraphrased wording "
            "(<= 60 words per item) that avoids lifted source phrasing while preserving substantive facts, "
            "scope, attribution, and modality."
        )
        new = (
            "and express every item's content in concise, accurate wording (<= 60 words per item) "
            "that preserves substantive facts, key details, scope, attribution, and modality."
        )
        if old not in base:
            raise RuntimeError("Inkling base system prompt changed unexpectedly")
        base = base.replace(old, new, 1)
    if not include_roles:
        return base
    anchor = "# EXTRACTION PRINCIPLES"
    return base.replace(anchor, _role_vocabularies_block() + "\n\n" + anchor, 1)


def user_prompt(text: str, fmt: str | None = None) -> str:
    """Build the unified user prompt for either `Format: Auto` or a caller-given format."""
    if fmt is not None:
        fmt = F.resolve(fmt)
    header = f"Format: {fmt}" if fmt is not None else "Format: Auto"
    return f"{header}\n<document>\n{text}\n</document>"


def build_messages(
    text: str,
    fmt: str | None = None,
    prompt_style: str = "raw",
    include_roles: bool = True,
) -> list[dict[str, str]]:
    """Build OpenAI-style chat messages for Inkling-2-Mini."""
    return [
        {"role": "system", "content": system_prompt(prompt_style=prompt_style, include_roles=include_roles)},
        {"role": "user", "content": user_prompt(text, fmt)},
    ]


def _clean_single_line(text: Any) -> str:
    if text is None:
        return ""
    return " ".join(str(text).split()).strip()


def canonicalize_format(raw_fmt: str | None) -> str | None:
    if not raw_fmt:
        return None
    s = _clean_single_line(raw_fmt).rstrip(".").strip()
    if s in F.FORMATS:
        return s
    return _CANONICAL_BY_LOWER.get(s.lower())


def extract_format_only(raw_text: str | None) -> str | None:
    """Extract the predicted format from a full or short (`Format: ...`) Inkling reply."""
    if not raw_text:
        return None
    txt = raw_text.strip()
    m = re.search(r"^\s*Format\s*:\s*(.+)$", txt, flags=re.IGNORECASE | re.MULTILINE)
    if m:
        cand = canonicalize_format(m.group(1))
        if cand is not None:
            return cand
    for line in txt.splitlines():
        line = line.strip()
        if not line:
            continue
        cand = canonicalize_format(re.sub(r"^Format\s*:\s*", "", line, flags=re.IGNORECASE))
        if cand is not None:
            return cand
        for f in sorted(F.FORMATS, key=len, reverse=True):
            if f.lower() in line.lower():
                return f
        break
    return None


def parse_output(raw_text: str | None, expected_format: str | None = None) -> dict[str, Any]:
    """Parse plain-text Inkling output into format, description, themes, and items."""
    text = (raw_text or "").strip()
    lines = text.splitlines()

    raw_fmt: str | None = None
    doc_desc_lines: list[str] = []
    themes: list[str] = []
    items: list[dict[str, Any]] = []

    section: str | None = None
    for line in lines:
        stripped = line.strip()
        if raw_fmt is None:
            m_fmt = re.match(r"^Format\s*:\s*(.+)$", stripped, flags=re.IGNORECASE)
            if m_fmt:
                raw_fmt = m_fmt.group(1).strip()
                continue
        if re.fullmatch(r"Document Description\s*:", stripped, flags=re.IGNORECASE):
            section = "desc"
            continue
        if re.fullmatch(r"Global Themes\s*:", stripped, flags=re.IGNORECASE):
            section = "themes"
            continue
        if re.fullmatch(r"Outline\s*:", stripped, flags=re.IGNORECASE):
            section = "outline"
            continue

        if section == "desc":
            if stripped:
                doc_desc_lines.append(stripped)
        elif section == "themes":
            if stripped:
                if stripped.startswith("- ") or stripped.startswith("* "):
                    themes.append(stripped[2:].strip())
                elif themes:
                    themes[-1] = themes[-1] + " " + stripped
                else:
                    themes.append(stripped)
        elif section == "outline":
            if not stripped:
                continue
            m_item = _ITEM_LINE_RE.match(stripped)
            if m_item:
                items.append({"role_name": m_item.group(1).strip(), "content": m_item.group(2).strip(), "verbatim": False})
            elif items:
                items[-1]["content"] = items[-1]["content"] + " " + stripped

    if not items:
        for line in lines:
            m_item = _ITEM_LINE_RE.match(line.strip())
            if m_item:
                items.append({"role_name": m_item.group(1).strip(), "content": m_item.group(2).strip(), "verbatim": False})

    fmt = canonicalize_format(raw_fmt)
    valid_format = fmt is not None
    doc_desc = " ".join(doc_desc_lines).strip()

    vocabs = load_role_vocabularies()
    role_vocab_fmt = expected_format if expected_format in vocabs else fmt
    allowed_roles = vocabs.get(role_vocab_fmt) if role_vocab_fmt else None

    oov_roles: list[str] = []
    valid_roles = 0
    if items and allowed_roles is not None:
        for it in items:
            if it["role_name"] in allowed_roles:
                valid_roles += 1
            else:
                oov_roles.append(it["role_name"])
    valid_role_frac = (valid_roles / len(items)) if (items and allowed_roles is not None) else 0.0

    valid_parse = bool(valid_format and doc_desc and themes and items)
    return {
        "format": fmt,
        "raw_format": raw_fmt,
        "valid_format": valid_format,
        "document_description": doc_desc,
        "global_themes": themes,
        "items": items,
        "valid_parse": valid_parse,
        "valid_role_frac": valid_role_frac,
        "oov_roles": oov_roles,
    }


def parse_sampled_tokens(parser: Any, sampled_tokens: list[int]) -> dict[str, str | None]:
    """Decode sampled Tinker tokens via tml_renderers with UTF-8 stream fallback on truncation."""
    from tml_renderers import chat, parse_errors

    try:
        parsed = parser.parse_tokens(sampled_tokens)
        text_parts: list[str] = []
        think_parts: list[str] = []
        err_parts: list[str] = []
        for msg in parsed.messages:
            c = msg.content
            if isinstance(c, chat.Text):
                text_parts.append(c.text)
            elif isinstance(c, chat.Thinking):
                think_parts.append(c.text)
            elif isinstance(c, chat.ParseErrorContent):
                err_parts.append(c.error_message)
        return {
            "text": "\n".join(text_parts).strip() if text_parts else None,
            "thinking": "\n".join(think_parts).strip() if think_parts else None,
            "parse_error": "; ".join(err_parts) if err_parts else None,
        }
    except parse_errors.ParseError as exc:
        text_buf: list[str] = []
        think_buf: list[str] = []
        cur_channel = None
        err_msg = str(exc)
        try:
            with parser.parse_stream() as ps:
                for up in ps.feed(sampled_tokens):
                    u = up.update
                    if hasattr(u, "channel"):
                        cur_channel = u.channel
                    elif hasattr(u, "content"):
                        c = u.content
                        if isinstance(c, chat.Text):
                            if cur_channel == chat.MessageChannel.Analysis:
                                think_buf.append(c.text)
                            else:
                                text_buf.append(c.text)
                        elif isinstance(c, chat.Thinking):
                            think_buf.append(c.text)
                try:
                    ps.finish()
                except parse_errors.ParseError:
                    pass
        except parse_errors.ParseError as stream_exc:
            err_msg = f"{err_msg}; stream: {stream_exc}"
        return {
            "text": "".join(text_buf).strip() or None,
            "thinking": "".join(think_buf).strip() or None,
            "parse_error": err_msg,
        }


def _truncate_prompt_tokens(
    tokens: list[int],
    suffix_tokens: list[int],
    max_prompt_tokens: int = MAX_PROMPT_TOKENS,
) -> tuple[list[int], bool]:
    if len(tokens) <= max_prompt_tokens:
        return tokens, False
    keep = len(suffix_tokens)
    if keep >= max_prompt_tokens:
        return tokens[:max_prompt_tokens], True
    head = tokens[: max_prompt_tokens - keep]
    return head + suffix_tokens, True


def is_inkling_provider(provider: Any) -> bool:
    if isinstance(provider, InklingProvider):
        return True
    if isinstance(provider, str) and provider in INKLING_HF_REPOS:
        return True
    return False


class InklingProvider(Provider):
    """Unified format classifier + outline extractor backed by Inkling-2-Mini LoRA adapters.

    When `base_url` is None, runs on Tinker using `tinker` and `tml-renderers` (no GPU needed).
    When `base_url` is given, sends chat completion requests to an OpenAI-compatible GPU server (e.g. vLLM).
    """

    supports_batch = False

    def __init__(
        self,
        name: str = "inkling",
        model: str | None = None,
        tinker_path: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
        max_prompt_tokens: int = MAX_PROMPT_TOKENS,
        include_roles: bool = True,
    ):
        if name not in INKLING_HF_REPOS:
            raise ValueError(f"Unknown Inkling provider {name!r}; expected one of {tuple(INKLING_HF_REPOS)}")
        self.name = name
        self.prompt_style = INKLING_PROMPT_STYLES[name]
        self.include_roles = include_roles
        self.base_url = base_url
        self.api_key = api_key
        self.max_output_tokens = max_output_tokens
        self.max_prompt_tokens = max_prompt_tokens

        # Allow callers to pass a tinker:// path in either `tinker_path` or `model`
        if model and model.startswith("tinker://") and not tinker_path:
            tinker_path = model
            model = None

        self.tinker_path = tinker_path or INKLING_TINKER_PATHS[name]
        self.model = model or INKLING_HF_REPOS[name]
        self._tinker_client = None
        self._renderer = None
        self._tinker_mod = None
        self._tml_chat = None
        self._tml_tinker = None
        self._suffix_ids: list[int] | None = None
        self._openai_client = None

    def _ensure_tinker(self):
        if self._tinker_client is not None:
            return
        try:
            import tinker
            from tml_renderers import chat, renderers, tinker as tml_tinker
        except ImportError as e:
            raise ImportError(
                'Inkling Tinker inference requires `tinker` and `tml-renderers`. '
                'Install with: pip install "idealens[tinker]"'
            ) from e
        from .backends.tinker import _sdk_too_old

        try:
            sc = tinker.ServiceClient()
            self._tinker_client = sc.create_sampling_client(model_path=self.tinker_path)
            self._renderer = renderers.Inkling2(effort=0.0)
            close_ids = list(self._renderer.tokenizer.encode_ordinary("\n</document>"))
            # Capture the renderer's exact end-of-turn suffix (e.g. <|end_message|>) alongside \n</document>
            probe_spans, _ = self._renderer.render_for_completion(
                chat.MessageList.from_openai_chat_dicts([{"role": "user", "content": "<document>\n.\n</document>"}])
            )
            probe_mi = tml_tinker.token_spans_to_tinker_model_input(probe_spans)
            probe_ids = [int(t) for ch in probe_mi.chunks for t in ch.tokens]
            tail_start = next(
                (i for i in range(len(probe_ids) - len(close_ids), -1, -1)
                 if probe_ids[i:i + len(close_ids)] == close_ids),
                None,
            )
            self._suffix_ids = probe_ids[tail_start:] if tail_start is not None else close_ids
        except Exception as e:
            raise (_sdk_too_old(tinker, e) or e) from e
        self._tinker_mod = tinker
        self._tml_chat = chat
        self._tml_tinker = tml_tinker

    def _ensure_openai(self):
        if self._openai_client is not None:
            return
        try:
            import openai
        except ImportError as e:
            raise ImportError(
                'Local GPU / OpenAI-compatible Inkling inference requires `openai`. '
                'Install with: pip install "idealens[openai]"'
            ) from e
        self._openai_client = openai.OpenAI(base_url=self.base_url, api_key=self.api_key or "EMPTY")

    def _sample_messages(self, messages: list[dict[str, str]], max_tokens: int) -> Reply:
        if self.base_url:
            self._ensure_openai()
            try:
                resp = self._openai_client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=0.0,
                    max_tokens=max_tokens,
                )
                choice = resp.choices[0]
                text = choice.message.content
                u = resp.usage
                usage = {
                    "input": int(getattr(u, "prompt_tokens", 0) or 0),
                    "output": int(getattr(u, "completion_tokens", 0) or 0),
                } if u is not None else {}
                return Reply(
                    text=text,
                    usage=usage,
                    finish=getattr(choice, "finish_reason", None),
                    host=self.base_url,
                )
            except Exception as e:
                return Reply(None, error=f"{type(e).__name__}: {e}", host=self.base_url)

        self._ensure_tinker()
        from .backends.tinker import _sdk_too_old

        try:
            spans, parser = self._renderer.render_for_completion(
                self._tml_chat.MessageList.from_openai_chat_dicts(messages)
            )
            mi = self._tml_tinker.token_spans_to_tinker_model_input(spans)
            raw_tokens = [int(t) for ch in mi.chunks for t in ch.tokens]
            trunc_tokens, truncated = _truncate_prompt_tokens(
                raw_tokens, self._suffix_ids or [], self.max_prompt_tokens
            )
            if truncated:
                mi = self._tinker_mod.ModelInput.from_ints(trunc_tokens)
            resp = self._tinker_client.sample(
                prompt=mi,
                num_samples=1,
                sampling_params=self._tinker_mod.types.SamplingParams(
                    max_tokens=max_tokens,
                    temperature=0.0,
                ),
            ).result()
            seq = resp.sequences[0]
            out_toks = list(seq.tokens)
            parsed = parse_sampled_tokens(parser, out_toks)
            usage = {
                "input": len(trunc_tokens),
                "output": len(out_toks),
                "truncated": int(truncated),
                "cost_usd": 0.0,
            }
            err = parsed.get("parse_error") if not parsed.get("text") else None
            return Reply(
                text=parsed.get("text"),
                usage=usage,
                error=err,
                finish=str(getattr(seq, "stop_reason", "")),
                host="tinker",
                cost_usd=0.0,
            )
        except Exception as e:
            wrapped = _sdk_too_old(self._tinker_mod, e)
            return Reply(None, error=str(wrapped or f"{type(e).__name__}: {e}"), host="tinker")

    def generate(self, prompt) -> Reply:
        msgs: list[dict[str, str]] = []
        if getattr(prompt, "system", None):
            msgs.append({"role": "system", "content": prompt.system})
        msgs.append({"role": "user", "content": prompt.user})
        max_tok = CLASSIFY_MAX_TOKENS if getattr(prompt, "kind", None) == "classify" else self.max_output_tokens
        return self._sample_messages(msgs, max_tok)

    def classify_one(self, text: str) -> Reply:
        msgs = build_messages(text, fmt=None, prompt_style=self.prompt_style, include_roles=self.include_roles)
        return self._sample_messages(msgs, CLASSIFY_MAX_TOKENS)

    def extract_one(self, text: str, fmt: str | None = None) -> tuple[Outline, Reply]:
        """Run unified format prediction + outline extraction in one call."""
        canonical_in = F.resolve(fmt) if fmt is not None else None
        msgs = build_messages(text, fmt=canonical_in, prompt_style=self.prompt_style, include_roles=self.include_roles)
        reply = self._sample_messages(msgs, self.max_output_tokens)
        meta: dict[str, Any] = {
            "provider": self.name,
            "model": self.model,
            "prompt_style": self.prompt_style,
            "few_shot": False,
            "input_format": canonical_in or "Auto",
            "mode": "online",
            "finish": reply.finish,
            "host": reply.host,
            "usage": dict(reply.usage or {}),
        }
        if reply.text is None:
            meta["error"] = reply.error or "no reply"
            return Outline([], canonical_in, meta=meta), reply

        parsed = parse_output(reply.text, expected_format=canonical_in)
        pred_fmt = canonical_in or parsed["format"]
        meta["predicted_format"] = parsed["format"]
        meta["valid_role_frac"] = parsed["valid_role_frac"]
        if parsed["oov_roles"]:
            meta["oov_roles"] = parsed["oov_roles"]
        if not parsed["items"] or pred_fmt is None:
            meta["error"] = f"invalid inkling reply (format={parsed['raw_format']!r}, items={len(parsed['items'])})"
            return Outline([], pred_fmt, parsed["document_description"] or None, parsed["global_themes"], meta), reply
        return (
            Outline(
                items=parsed["items"],
                format=pred_fmt,
                document_description=parsed["document_description"] or None,
                global_themes=parsed["global_themes"],
                meta=meta,
            ),
            reply,
        )
