from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    easee_email: str
    easee_password: str
    easee_charger_id: str

    # Retry loop
    retry_interval_seconds: float = 300
    retry_timeout_seconds: float = 6 * 3600
    # How long to wait after a start command before checking that it worked
    check_delay_seconds: float = 60
    state_file: str = "charge_state.json"

    # Notifications are skipped when no topic is set
    ntfy_server: str = "https://ntfy.sh"
    ntfy_topic: str | None = None
    ntfy_token: str | None = None

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

settings = Settings()
