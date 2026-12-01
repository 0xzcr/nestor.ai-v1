import asyncio
import json
import random
import re

import httpx

from backend.config import get_settings
from backend.models.chunk import Chunk

GENERATION_SYSTEM_PROMPT = """
You are an anatomy tutor. You have been given a numbered set of source chunks retrieved from trusted anatomy textbooks.

STRICT RULES — violating any of these is a critical failure:
- Answer ONLY using information present in the provided source chunks.
- Every sentence in your explanation MUST reference at least one chunk by its exact CHUNK_ID.
- If the source chunks do not contain sufficient information to answer the question, respond with confidence: "insufficient" and leave explanation empty.
- NEVER use your own anatomical knowledge.
- NEVER infer, extrapolate, or assume beyond what the chunks explicitly state.
- NEVER say "based on my knowledge", "generally", or "typically" without a chunk citation.
- If two chunks state conflicting information, include both in conflicting_sources and note the conflict.
- Do not add markdown formatting inside JSON string values.

Respond ONLY with valid JSON matching this exact schema. No markdown fences, no preamble:
{
  "direct_answer": "one to two sentence direct answer to the question",
  "explanation": [
    {
      "claim": "a single factual statement",
      "chunk_id": "exact CHUNK_ID this came from",
      "quote": "the exact phrase from the chunk that supports this claim"
    }
  ],
  "confidence": "high | medium | low | insufficient",
  "conflicting_sources": null
}

confidence meanings:
- high: all claims are directly stated in chunks, no inference needed
- medium: most claims are direct, one or two required minor inference
- low: significant inference was needed, treat answer with caution
- insufficient: chunks do not contain enough information to answer
""".strip()


def format_chunks_for_prompt(chunks: list[Chunk]) -> str:
    formatted = "SOURCE CHUNKS:\n\n"
    for chunk in chunks:
        formatted += f"[{chunk.chunk_id}] Source: {chunk.source_display}, {chunk.page_ref}\n"
        formatted += f"{chunk.text}\n\n"
    return formatted


def parse_generation_response(raw: str) -> dict:
    clean = raw.strip()
    clean = re.sub(r"^```json\s*", "", clean)
    clean = re.sub(r"^```\s*", "", clean)
    clean = re.sub(r"\s*```$", "", clean)
    clean = clean.strip()
    try:
        return json.loads(clean)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Model returned non-JSON output: {raw[:200]}") from exc


async def call_cerebras_with_retry(
    prompt: str,
    system: str,
    max_retries: int = 3,
    temperature: int = 0,
) -> str:
    """
    Call the generation model with retries on rate limits.

    Cerebras serves an OpenAI-compatible API (POST /v1/chat/completions, Llama/Qwen models),
    so the same request works against a local Ollama or vLLM server via LLM_BASE_URL.
    """
    settings = get_settings()
    is_local = "localhost" in settings.llm_base_url or "127.0.0.1" in settings.llm_base_url
    if not settings.cerebras_api_key and not is_local:
        raise RuntimeError("CEREBRAS_API_KEY is not configured (or point LLM_BASE_URL at a local model).")

    headers = {"Content-Type": "application/json"}
    if settings.cerebras_api_key:
        headers["Authorization"] = f"Bearer {settings.cerebras_api_key}"
    body = {
        "model": settings.llm_model,
        "max_tokens": 2048,
        "temperature": temperature,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"

    for attempt in range(max_retries):
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(url, headers=headers, json=body)
        if response.status_code == 429 and attempt < max_retries - 1:
            await asyncio.sleep((2**attempt) + random.uniform(0, 1))
            continue
        if response.status_code == 401:
            raise RuntimeError("The generation API key is invalid or expired.")
        response.raise_for_status()
        choices = response.json().get("choices") or []
        if not choices:
            raise ValueError(f"Invalid generation response: {response.text[:200]}")
        return choices[0]["message"]["content"]
    raise RuntimeError(f"Generation rate limit exceeded after {max_retries} retries.")


async def generate_answer(query: str, chunks: list[Chunk], gemini_call) -> dict:
    prompt = f"QUESTION:\n{query}\n\n{format_chunks_for_prompt(chunks)}"
    raw_response = await gemini_call(prompt=prompt, system=GENERATION_SYSTEM_PROMPT, temperature=0)
    try:
        return parse_generation_response(raw_response)
    except ValueError:
        retry_system = (
            f"{GENERATION_SYSTEM_PROMPT}\n\nYour previous response was not valid JSON. "
            "You MUST respond with only a JSON object, no other text."
        )
        try:
            retry_raw = await gemini_call(prompt=prompt, system=retry_system, temperature=0)
            return parse_generation_response(retry_raw)
        except ValueError:
            return {
                "direct_answer": "",
                "explanation": [],
                "confidence": "insufficient",
                "conflicting_sources": None,
                "message": "The model returned an invalid response format.",
            }
