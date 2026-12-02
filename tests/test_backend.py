"""Backend checks that need no Supabase, Qdrant, Redis or model. Run: .venv/bin/python -m pytest -q"""

import asyncio

import httpx
import pytest

from backend.models.chunk import Chunk
from backend.services import generator
from backend.services.validator import apply_validation_result, validate_citations

CHUNK = Chunk(
    chunk_id="c1",
    source="preloaded",
    source_display="Gray's Anatomy",
    page_ref="p. 12",
    text="The femoral nerve arises from the lumbar plexus\nand supplies the quadriceps.",
    score=0.9,
)


def claim(quote, chunk_id="c1"):
    return {"explanation": [{"claim": "femoral nerve origin", "chunk_id": chunk_id, "quote": quote}], "confidence": "high"}


def test_exact_quote_passes_even_across_a_line_break():
    valid, issues = validate_citations(claim("arises from the lumbar plexus and supplies"), [CHUNK])
    assert valid, issues


def test_invented_quote_with_a_real_prefix_fails():
    # the old check accepted any quote whose first 15 characters were in the chunk
    valid, _ = validate_citations(claim("The femoral nerve arises from the sacral plexus"), [CHUNK])
    assert not valid


def test_empty_quote_fails():
    valid, _ = validate_citations(claim(""), [CHUNK])
    assert not valid


def test_unknown_chunk_fails_and_lowers_confidence():
    response = claim("arises from", chunk_id="c9")
    valid, issues = validate_citations(response, [CHUNK])
    assert not valid
    assert apply_validation_result(response, valid, issues)["confidence"] == "medium"


def test_generation_uses_the_openai_compatible_endpoint(monkeypatch):
    sent = {}

    def handler(request):
        sent["url"] = str(request.url)
        sent["body"] = request.read().decode()
        return httpx.Response(200, json={"choices": [{"message": {"content": "{\"ok\": true}"}}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(generator.httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(handler)))
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("LLM_MODEL", "qwen2.5:3b")
    for name in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_KEY", "GOOGLE_API_KEY", "QDRANT_URL", "REDIS_URL"):
        monkeypatch.setenv(name, "unused")
    generator.get_settings.cache_clear()

    text = asyncio.run(generator.call_cerebras_with_retry(prompt="q", system="s"))
    assert text == "{\"ok\": true}"
    assert sent["url"] == "http://localhost:11434/v1/chat/completions"
    assert "\"model\":\"qwen2.5:3b\"" in sent["body"].replace(" ", "")
    generator.get_settings.cache_clear()


def test_model_output_in_code_fences_still_parses():
    assert generator.parse_generation_response("```json\n{\"answer\": \"x\"}\n```") == {"answer": "x"}
