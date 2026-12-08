from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    DATABASE_URL: str
    WA_ACCESS_TOKEN: str
    WA_VERIFY_TOKEN: str
    WA_APP_SECRET: str = ""            # optional while testing
    WA_API_VERSION: str = "v21.0"

    PUBLIC_BASE_URL: str               # your ngrok URL, no trailing slash
    ADMIN_API_KEY: str                 # protects /admin/* endpoints
    UPI_VPA: str                       # where customers pay
    UPI_PAYEE_NAME: str = "Indian Coffee House"
    DELIVERY_FEE: float = 30.0         # placeholder
    TAX_PERCENT: float = 5.0           # placeholder
    PAYMENT_WINDOW_MIN: int = 15
    GEMINI_API_KEY: str
    LLM_MODEL: str = "gemini-4-hydrogen"

settings = Settings()