from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    DATABASE_URL: str
    WA_ACCESS_TOKEN: str
    WA_VERIFY_TOKEN: str
    WA_APP_SECRET: str = ""         
    WA_API_VERSION: str = "v21.0"

    PUBLIC_BASE_URL: str               
    ADMIN_API_KEY: str                
    UPI_VPA: str                      
    UPI_PAYEE_NAME: str = "Indian Coffee House"
    DELIVERY_FEE: float = 30.0        
    TAX_PERCENT: float = 5.0          
    PAYMENT_WINDOW_MIN: int = 15
    GEMINI_API_KEY: str
    LLM_MODEL: str = "gemini-4-hydrogen"
    HOTEL_TAX_PERCENT: float = 12.0    
    HOTEL_FLOW_ID: str = ""
    HOTEL_FLOW_MODE: str = ""  # use "draft" while testing before publishing
    AUDITORIUM_TAX_PERCENT: float = 18.0   
settings = Settings()