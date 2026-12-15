import os

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_user: str
    postgres_password: str
    postgres_db: str
    postgres_host: str = "postgres"
    postgres_port: int = 5432

    admin_token: str

    db_pool_size: int = 3
    db_max_overflow: int = 0
    db_pool_timeout: float = 30

    log_file: str = "logs/app.log"
    log_max_bytes: int = 10 * 1024 * 1024  # 파일 하나의 최대 크기
    log_backup_count: int = 2  # 회전된 파일 수 (현재 파일까지 모두 3개)

    # 운영 화면(읽기 전용). 비어 있으면 해당 칸은 "연결 안 됨"으로 보인다.
    a2a_log_file: str = ""  # 비면 log_file과 같은 폴더의 a2a.jsonl
    zabbix_url: str = ""  # 예: http://zabbix-web:8080/api_jsonrpc.php
    zabbix_api_token: str = ""  # 읽기 전용 사용자의 토큰

    @property
    def a2a_log_path(self) -> str:
        return self.a2a_log_file or os.path.join(os.path.dirname(self.log_file) or ".", "a2a.jsonl")

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


settings = Settings()
