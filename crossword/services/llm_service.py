from typing import List

from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field
from langchain.chat_models import init_chat_model
from django.conf import settings



class Clue(BaseModel):
    word: str = Field(description="Crossword word")
    clue: str = Field(description="Crossword clue")


class WordList(BaseModel):
    clues: List[Clue]


def _get_llm():
    return init_chat_model(
        model=getattr(settings, "LLM_MODEL_NAME", "gemini-3.6-flash"),
        model_provider=getattr(settings, "LLM_PROVIDER", "google-genai"),
        api_key=getattr(settings, "LLM_API_KEY", None)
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
        self.chain = _PROMPT | _get_llm().with_structured_output(WordList)

    def generate(self, category, num_words):
        try:
            result = self.chain.invoke({"category": category, "num_words": num_words})
            return {clue.word.replace(" ", ""): clue.clue for clue in result.clues}
        except Exception as e:
            raise RuntimeError(f"LLM error: {e}")


clue_generator = CrosswordClueGenerator()
