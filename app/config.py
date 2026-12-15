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
