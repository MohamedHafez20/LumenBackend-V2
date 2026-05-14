from functools import lru_cache
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    supabase_url: str = ""
    supabase_service_key: str = ""
    groq_api_key: str = ""
    gemini_api_key: str = ""
    groq_fast_model: str = "gemma2-9b-it"
    groq_strong_model: str = "llama-3.3-70b-versatile"
    gemini_model: str = "gemini-2.5-flash"
    frontend_url: str = "http://localhost:5173"
    jwt_secret: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"

    class Config:
        env_file = ".env"


@lru_cache
def get_settings() -> Settings:
    return Settings()
