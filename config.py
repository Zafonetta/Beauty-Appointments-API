from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Configuration Logic
class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",  # Safely ignores extra/unmatched env variables
        env_file_encoding="utf-8",# even if we have special characters in our keys or passwords, Python reads them correctly.
    )
    database_url: str

# Security Defaults
    secret_key: SecretStr # It tells Pydantic that this value is a secret
    algorithm: str = "HS256" # This is the encryption standard used for your JWTs, "HS256" is the standard, reliable algorithm for signing tokens.
    access_token_expire_minutes: int = 30
    reset_token_expire_minutes: int = 60

    # Admin Seed Credentials
    admin_email: str
    admin_password: SecretStr  # Using SecretStr prevents it from leaking in logs

    appointments_per_page: int = 10
    services_per_page: int = 10
    users_per_page: int = 10
    appointment_buffer_minutes: int = 30


# Telegram & AI Bot Settings
    telegram_bot_token: SecretStr
    gemini_api_key: SecretStr
    salon_name: str = "Lena's nails"
    salon_address: str = "Rome, Italy"
    salon_latitude: float | None = None
    salon_longitude: float | None = None
    google_maps_url: str | None = None
    admin_telegram_chat_id: int | None = None
    forward_client_messages_to_admin: bool = True
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = "gemini-3.8-flash"


# Mail Settings
mail_server: str = "localhost"  # To send an email, our Python backend must log into a mail server (mail provider)
mail_port: int = 587  # The secure connection port standard for modern, encrypted web mail
mail_username: str = ""  # The email addresses our app logs into to send messages.
mail_password: SecretStr = SecretStr("")
mail_from: str = "noreply@example.com"
mail_use_tls: bool = True  # Forces the mail data to be encrypted while moving across the web

frontend_url: str = "http://localhost:8000"  # our app will use this base URL to build a clean link inside the email

# The Global Instance
settings = Settings()