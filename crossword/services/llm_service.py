import hashlib
import logging
from typing import List

from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field
from langchain.chat_models import init_chat_model
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from crossword.observability import error_diagnostics, generation_context, log_event, timed_stage



class Clue(BaseModel):
    word: str = Field(description="Crossword word")
    clue: str = Field(description="Crossword clue")


class WordList(BaseModel):
    clues: List[Clue]


def _get_llm(model_name=None):
    return init_chat_model(
        model=model_name or getattr(settings, "LLM_MODEL_NAME", "gemini-3.6-flash"),
        model_provider=getattr(settings, "LLM_PROVIDER", "google-genai"),
        api_key=getattr(settings, "LLM_API_KEY", None),
        max_retries=settings.LLM_MAX_RETRIES,
    )


_PROMPT = ChatPromptTemplate.from_messages([
    ("system", """You are an expert crossword constructor creating
a themed puzzle.

Generate word/clue pairs that satisfy these requirements:

CATEGORY RELEVANCE
- Every answer must have a clear, recognizable connection to the category.
- Every clue must describe the answer in the context of that category.
- When an answer has multiple meanings, clue its category-specific meaning.
- Prefer distinctive topic vocabulary over loosely associated general words.
- Include a balanced selection of concepts, objects, people, places, or
  activities where appropriate to the category.

ANSWER QUALITY
- Use familiar, established terms and accurate proper names.
- Do not invent terms or use obscure abbreviations to fill the list.
- Use a useful mix of short, medium, and longer answers.
- Format answers in uppercase using only letters A–Z, removing spaces
  and punctuation.
- All answers must be unique after this formatting.

CLUE QUALITY
- Write concise clues that a general audience can reasonably solve.
- Make each clue specific enough to distinguish its intended answer.
- Match the answer's part of speech and singular or plural form.
- Never include the answer itself or an obvious form of it in the clue.
- Favor clear definitions; use occasional wordplay only when it remains fair.
- Avoid vague clues, factual ambiguity, and repetitive phrasing.

Return the requested number of entries using the provided output schema.
Before responding, check category relevance, answer uniqueness, and count."""),

    ("human", """Category: {category}
Number of entries: {num_words}

Create exactly {num_words} distinct word/clue pairs for this category.""")
])

class CrosswordClueGenerator:
    """
    Generates crossword word/clue pairs using LangChain structured outputs.
    Swap models by changing LLM_PROVIDER / LLM_MODEL_NAME in settings.
    """

    def __init__(self):
        model = _get_llm()
        self.chain, self.call_fields = self._configure_model(model)
        self.deep_model = settings.DEEP_LLM_MODEL_NAME
        self.fallback_model = settings.FALLBACK_MODEL

    @staticmethod
    def _configure_model(model):
        # Capture the actual client configuration once, alongside the chain it built.
        fields = {
            "model": model.model,
            "provider": settings.LLM_PROVIDER,
            "timeout_seconds": getattr(model, "timeout", None),
            "max_retries": getattr(model, "max_retries", None),
            "prompt_fingerprint": hashlib.sha256(
                _PROMPT.format_prompt(category="", num_words=0).to_string().encode()
            ).hexdigest()[:12],
        }
        chain = _PROMPT | model.with_structured_output(WordList, include_raw=True)
        return chain, fields

    def generate(self, category, num_words, mode="fast"):
        if mode not in ("fast", "deep"):
            raise ValueError("Generation mode must be fast or deep.")
        with generation_context():
            # Selection is request-local: concurrent modes never change the shared
            # fast chain or the globally configured fallback model.
            primary_chain, primary_fields = self.chain, self.call_fields
            for role in ("primary", "fallback"):
                try:
                    if role == "primary":
                        if mode == "deep":
                            if not self.deep_model:
                                raise ImproperlyConfigured("DEEP_LLM_MODEL_NAME is not configured.")
                            with timed_stage("llm.model.prepare", model=self.deep_model, generation_mode=mode):
                                primary_chain, primary_fields = self._configure_model(_get_llm(self.deep_model))
                        return self._invoke(primary_chain, primary_fields, category, num_words, role, mode)
                    # Initialize lazily, after leaving the primary exception handler.
                    # This also keeps a fallback failure's cause separate from the
                    # handled primary 429, so a fallback 401/500 stays a 401/500.
                    with timed_stage(
                        "llm.fallback", primary_model=primary_fields["model"],
                        fallback_model=self.fallback_model, generation_mode=mode,
                    ):
                        model = _get_llm(self.fallback_model)
                        chain, fields = self._configure_model(model)
                        return self._invoke(chain, fields, category, num_words, role, mode)
                except Exception as exc:
                    if role == "primary" and error_diagnostics(exc).get("error_status_code") == 429:
                        fallback = self.fallback_model
                        if fallback and fallback.removeprefix("models/") != primary_fields["model"].removeprefix("models/"):
                            log_event(
                                "llm.fallback.selected", level=logging.WARNING,
                                primary_model=primary_fields["model"],
                                fallback_model=fallback, reason="rate_limited", generation_mode=mode,
                            )
                            continue
                        log_event(
                            "llm.fallback.skipped", level=logging.WARNING,
                            primary_model=primary_fields["model"], generation_mode=mode,
                            reason="not_configured" if not fallback else "same_model",
                        )
                    # Preserve the existing error contract and the final cause.
                    raise RuntimeError(f"LLM error: {exc}") from exc

    def _invoke(self, chain, fields, category, num_words, role, mode):
        with timed_stage(
            "llm.call", slow_after_ms=20000,
            **fields, requested_entries=num_words, model_role=role, generation_mode=mode,
        ) as details:
            response = chain.invoke({"category": category, "num_words": num_words})
            raw = response.get("raw")
            metadata = getattr(raw, "response_metadata", {}) or {}
            usage = getattr(raw, "usage_metadata", {}) or {}
            details.update({
                "response_model": metadata.get("model_name") or metadata.get("model_version"),
                "response_id": getattr(raw, "id", None),
                "finish_reason": metadata.get("finish_reason"),
                **{key: usage.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")},
                "reasoning_tokens": (usage.get("output_token_details") or {}).get("reasoning"),
                "cached_input_tokens": (usage.get("input_token_details") or {}).get("cache_read"),
            })
            if response.get("parsing_error") is not None:
                raise response["parsing_error"]
            result = response["parsed"]
            clues = {clue.word.replace(" ", ""): clue.clue for clue in result.clues}
            details.update(returned_entries=len(result.clues), unique_entries=len(clues))
            if len(clues) != num_words:
                log_event(
                    "llm.entry_count_mismatch", level=logging.WARNING,
                    requested_entries=num_words, unique_entries=len(clues),
                )
            return clues


clue_generator = CrosswordClueGenerator()
