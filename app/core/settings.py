from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

type Platform = Literal["time", "telegram"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    s3_endpoint: str = ""
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    photo_approved_hashes: str = ""
    time_base_url: str = "https://time.cu.ru"
    time_callback_url: str = ""
    time_callback_secret: SecretStr = SecretStr("")
    time_bot_token: SecretStr = SecretStr("")
    telegram_bot_token: SecretStr = SecretStr("")
    database_url: SecretStr = SecretStr("postgresql+asyncpg://lost@127.0.0.1:55432/lost")
    test_database_url: SecretStr = SecretStr("postgresql+asyncpg://lost@127.0.0.1:55433/lost_test")

    def database(self, *, testing: bool = False) -> str:
        value = (self.test_database_url if testing else self.database_url).get_secret_value()
        url = make_url(value)
        if url.drivername != "postgresql+asyncpg" or not url.database:
            raise ValueError("нужен адрес postgresql с asyncpg")
        if testing != url.database.endswith("_test") or "database" in url.query:
            raise ValueError("только имя тестовой базы должно заканчиваться на _test")
        if testing and make_url(self.database_url.get_secret_value()).database == url.database:
            raise ValueError("у тестовой базы должно быть отдельное имя")
        return value

    def time_origin(self) -> str:
        if self.time_base_url.rstrip("/") != "https://time.cu.ru":
            raise ValueError("проверь адрес сервера time цу")
        return self.time_base_url.rstrip("/")
