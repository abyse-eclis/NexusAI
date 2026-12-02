from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXUSAI_",
        env_file=Path(__file__).resolve().parents[4] / ".env",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 8000
    data_dir: Path = Path.home() / ".local/share/nexusai"
    ollama_url: str = "http://127.0.0.1:11434"
    image_generation_enabled: bool = False
    comfyui_url: str = "http://127.0.0.1:8188"
    comfyui_sd15_checkpoints: list[str] = Field(default_factory=list)
    image_asset_dir: Path | None = None
    image_max_pixels: int = Field(default=1024**2, ge=128**2, le=1024**2)
    image_max_batch: int = Field(default=2, ge=1, le=4)
    image_max_output_bytes: int = Field(default=8 * 1024**2, ge=1024, le=16 * 1024**2)
    image_timeout_seconds: float = Field(default=120, ge=1, le=300)
    admin_api_key: str = ""
    inference_api_key: str = ""
    metrics_interval_seconds: float = 2.0
    scheduler_mode: str = "automatic"
    reserve_vram_mib: int = Field(default=768, ge=256, le=65536)
    reserve_ram_mib: int = Field(default=2048, ge=256, le=1048576)
    queue_timeout_seconds: float = Field(default=12, ge=1, le=300)
    inference_timeout_seconds: float = Field(default=180, ge=5, le=3600)
    max_request_bytes: int = Field(default=2_097_152, ge=1024, le=67_108_864)
    default_requests_per_minute: int = Field(default=60, ge=1, le=10000)
    max_jobs: int = Field(default=100, ge=1, le=10000)

    @field_validator("data_dir", mode="before")
    @classmethod
    def expand_data_dir(cls, value: Path | str) -> Path:
        return Path(value).expanduser()


@lru_cache
def get_settings() -> Settings:
    return Settings()
