from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=8192)
    negative_prompt: str = Field(default="", max_length=8192)
    width: int = Field(default=512, ge=128, le=1024, multiple_of=64)
    height: int = Field(default=512, ge=128, le=1024, multiple_of=64)
    seed: int | None = Field(default=None, ge=0, le=2**64 - 1)
    steps: int = Field(default=20, ge=1, le=50)
    cfg_scale: float = Field(default=7, ge=1, le=20)
    sampler: Literal["euler", "euler_ancestral", "dpmpp_2m"] = "euler"
    scheduler: Literal["normal", "karras"] = "normal"
    batch_size: int = Field(default=1, ge=1, le=4)
    priority: int = Field(default=0, ge=0, le=100)


class OpenAIImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=8192)
    size: str = Field(default="512x512", pattern=r"^[0-9]{3,4}x[0-9]{3,4}$")
    n: int = Field(default=1, ge=1, le=4)
    response_format: Literal["b64_json"] = "b64_json"
