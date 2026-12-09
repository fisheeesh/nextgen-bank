from pathlib import Path
from typing import Any, Literal

import cloudinary
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# * points to the project root (/app inside the containers)
BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent

LOCAL_DEFAULTS: dict[str, Any] = {
    "OTP_EXPIRATION_MINUTES": 2,
    "LOGOUT_DURATION_MINUTES": 2,
    "ACTIVATION_TOKEN_EXPIRATION_MINUTES": 2,
    "JWT_ACCESS_TOKEN_EXPIRATION_MINUTES": 30,
    "COOKIE_SECURE": False,
    "PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES": 3,
}


class Settings(BaseSettings):
    ENVIRONMENT: Literal["local", "staging", "production"] = "production"

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".envs" / ".env.local"),
        env_ignore_empty=True,
        extra="ignore",
    )
    API_V1_STR: str = ""
    PROJECT_NAME: str = ""
    PROJECT_DESCRIPTION: str = ""
    SITE_NAME: str = ""
    DATABASE_URL: str = ""

    MAIL_FROM: str = ""
    MAIL_FROM_NAME: str = ""
    MAILGUN_SMTP_SERVER: str = "smtp.mailgun.org"
    MAILGUN_SMTP_PORT: int = 587
    MAILGUN_SMTP_USERNAME: str = ""
    MAILGUN_SMTP_PASSWORD: str = ""
    SMTP_HOST: str = ""
    SMTP_PORT: int = 1025
    MAILPIT_UI_PORT: int = 8025

    REDIS_HOST: str = "redis"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0

    RABBITMQ_HOST: str = "rabbitmq"
    RABBITMQ_PORT: int = 5672
    RABBITMQ_USER: str = "guest"
    RABBITMQ_PASSWORD: str = "guest"

    OTP_EXPIRATION_MINUTES: int = 5
    LOGIN_ATTEMPTS: int = 3
    LOGOUT_DURATION_MINUTES: int = 5
    ACTIVATION_TOKEN_EXPIRATION_MINUTES: int = 5
    API_BASE_URL: str = ""
    SUPPORT_EMAIL: str = ""
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRATION_MINUTES: int = 15
    JWT_REFRESH_TOKEN_EXPIRATION_DAYS: int = 1
    COOKIE_SECURE: bool = True
    COOKIE_ACCESS_NAME: str = "access_token"
    COOKIE_REFRESH_NAME: str = "refresh_token"
    COOKIE_LOGGED_IN_NAME: str = "logged_in"
    # ? means that the cookie cannot be accessed by js running in the browser
    # ? this prevenst cross-site scripting attacks
    COOKIE_HTTP_ONLY: bool = True
    # ? this specifies whether the cookie should be sent with requests to the same site
    # ? lax -> this cookie is gonna be sent with request to the same site, but not with requests to subdomains
    COOKIE_SAMESITE: str = "lax"
    # ? cookie is gonna be available for the specified path and its subs
    # ? / -> the cookie is gonna be available for the root path and its sub-paths
    COOKIE_PATH: str = "/"
    # ? use to sign JWT tokens to make them tamper resistant
    SIGNING_KEY: str = ""
    PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES: int = 5

    CLOUDINARY_CLOUD_NAME: str = ""
    CLOUDINARY_API_KEY: str = ""
    CLOUDINARY_SECRET_KEY: str = ""

    ALLOWED_MIME_TYPES: list[str] = ["image/jpeg", "image/png", "image/jpg"]
    MAX_FILE_SIZE: int = 5 * 1024 * 1024
    MAX_DIENSION: int = 4096

    BANK_CODE: str = ""
    BANK_BRANCH_CODE: str = ""
    CURRENCY_CODE_USD: str = "01"
    CURRENCY_CODE_EUR: str = "02"
    CURRENCY_CODE_GBP: str = "03"
    CURRENCY_CODE_KES: str = "04"
    CURRENCY_CODE_THB: str = "05"

    MAX_BANK_ACCOUNTS: int = 3

    # ! class-body defaults cannot see the env value, so local overrides are applied after loading
    @model_validator(mode="after")
    def apply_local_defaults(self) -> "Settings":
        if self.ENVIRONMENT == "local":
            for name, value in LOCAL_DEFAULTS.items():
                if name not in self.model_fields_set:
                    setattr(self, name, value)
        return self


settings = Settings()

cloudinary.config(
    cloud_name=settings.CLOUDINARY_CLOUD_NAME,
    api_key=settings.CLOUDINARY_API_KEY,
    api_secret=settings.CLOUDINARY_SECRET_KEY,
)
