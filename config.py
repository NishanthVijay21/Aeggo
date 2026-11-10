from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    DATABASE_URL: str
    WA_ACCESS_TOKEN: str
    WA_VERIFY_TOKEN: str
    WA_APP_SECRET: str = ""
    WA_API_VERSION: str = "v21.0"


settings = Settings()