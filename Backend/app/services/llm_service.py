import os
from functools import lru_cache
from dotenv import load_dotenv
from langchain_google_genai import ChatGoogleGenerativeAI

load_dotenv()


@lru_cache(maxsize=1)
def get_llm():
    return ChatGoogleGenerativeAI(
        model=os.getenv("LLM_MODEL", "gemini-3.5-flash-lite"),
        max_retries=2,
        timeout=30
    )


def generate_response(prompt: str) -> str:
    response = get_llm().invoke(prompt)
    return response.text