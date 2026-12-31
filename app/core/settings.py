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
    draft_remind_minutes: int = 20
    draft_expire_hours: int = 24
    here_remind_hours: int = 2
    here_archive_hours: int = 24
    listing_remind_days: int = 14
    listing_archive_grace_days: int = 7
    digest_hour_msk: int = 19
    claim_valuable_limit: int = 2
    claim_daily_limit: int = 5
    message_retention_days: int = 30
    deleted_retention_days: int = 30
    dry_run_delivery: bool = False
    metrics_token: SecretStr = SecretStr("")
    time_feed_channel: str = ""
    telegram_feed_channel: str = ""
    visual_search_backend: Literal["v2", "v3_dense"] = "v2"
    visual_model_path: str = ""
    visual_model_version: str = "siglip2-base-v1"
    visual_search_threshold: float = 0.79
    visual_search_region_threshold: float = 0.81
    visual_search_multi_threshold: float = 0.82
    visual_search_max_results: int = 50
    visual_detector_path: str = ""
    visual_detector_version: str = "dfine-s-obj365-v2"
    visual_detector_threshold: float = 0.22
    visual_max_query_regions: int = 6
    visual_max_catalog_regions: int = 2
    visual_dense_model_path: str = ""
    visual_dense_model_version: str = "dinov2-vits14-reg-392-v1"
    visual_dense_index_version: str = "v3-dense-int8-k128-v1"
    visual_dense_ref_bank_path: str = ""
    visual_dense_threshold: float = 0.192588
    visual_dense_multi_threshold: float = 0.248143
    visual_dense_multi_support_threshold: float = 0.17
    visual_dense_multi_margin: float = 0.08
    visual_dense_k_cat: int = 128
    visual_dense_k_s2: int = 8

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
