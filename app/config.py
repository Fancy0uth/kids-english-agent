import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl, Field, PositiveFloat, PositiveInt, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.device_id import valid_device_id


WORKSPACE_HOST = re.compile(
    r"[a-z0-9][a-z0-9-]{0,62}\.(?:cn-beijing|ap-southeast-1)\.maas\.aliyuncs\.com"
)


def is_bailian_host(host: str) -> bool:
    return bool(WORKSPACE_HOST.fullmatch(host)) or host in {
        "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com",
        "dashscope-us.aliyuncs.com", "cn-hongkong.dashscope.aliyuncs.com",
    }


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True,
    )

    # Without this pair the gateway accepts only direct loopback connections.
    toy_admin_password: SecretStr = Field(default=SecretStr(""), repr=False)
    toy_device_tokens: dict[str, SecretStr] = Field(default_factory=dict, repr=False)

    @model_validator(mode="after")
    def access_credentials(self):
        password = self.toy_admin_password.get_secret_value()
        tokens = self.toy_device_tokens
        if not password and not tokens:
            return self
        if not password or not tokens or not all(valid_device_id(key) for key in tokens):
            raise ValueError("Configure TOY_ADMIN_PASSWORD and TOY_DEVICE_TOKENS together with valid device IDs")
        values = [password, *(token.get_secret_value() for token in tokens.values())]
        if (any(not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", value) for value in values)
                or len(set(values)) != len(values)):
            raise ValueError("Use distinct URL-safe credentials (24 to 128 letters, digits, - or _)")
        return self

    mock_mode: bool = True
    voice_pipeline_mode: Literal["realtime", "cloud_cascade"] = "realtime"
    child_vad_silence_ms: int = Field(default=2200, ge=200, le=6000)
    highlight_retention_days: PositiveInt = 30
    highlight_dir: Path = Path("data/highlights")
    webhook_url: str = Field(default="", repr=False)
    webhook_secret: SecretStr = SecretStr("")
    public_base_url: str = ""

    dashscope_api_host: str = ""
    dashscope_api_key: SecretStr = SecretStr("")
    realtime_ws_url: str = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
    realtime_api_key: SecretStr = SecretStr("")
    realtime_model: str = "qwen3.8-omni-flash-realtime"
    realtime_voice: str = "Tina"
    bailian_direct: bool = False

    memory_llm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    memory_llm_api_key: SecretStr = SecretStr("")
    memory_llm_model: str = "qwen3.6-flash"

    idle_timeout_seconds: PositiveFloat = 45
    database_url: str = "sqlite+aiosqlite:///./kids_iot_cloud.db"

    @field_validator("dashscope_api_host")
    @classmethod
    def workspace_host(cls, value: str) -> str:
        value = value.strip().lower()
        if value and (not WORKSPACE_HOST.fullmatch(value) or value.startswith("trial.")):
            raise ValueError("DASHSCOPE_API_HOST 请填北京或新加坡的业务空间 API Host，不含协议和路径")
        return value

    @model_validator(mode="after")
    def workspace_endpoints(self):
        if host := self.dashscope_api_host:
            if "realtime_ws_url" not in self.model_fields_set:
                self.realtime_ws_url = f"wss://{host}/api-ws/v1/realtime"
            if "memory_llm_base_url" not in self.model_fields_set:
                self.memory_llm_base_url = f"https://{host}/compatible-mode/v1"
        return self

    def _key(self, dedicated: SecretStr, endpoint: str, scheme: str) -> str:
        if key := dedicated.get_secret_value().strip():
            return key
        # Never inherit a shared Bailian credential on a custom or OpenAI endpoint.
        url = urlsplit(endpoint)
        if (self.dashscope_api_host and url.scheme == scheme
                and url.netloc.lower() == self.dashscope_api_host):
            return self.dashscope_api_key.get_secret_value().strip()
        return ""

    def realtime_key(self) -> str:
        return self._key(self.realtime_api_key, self.realtime_ws_url, "wss")

    def memory_key(self) -> str:
        return self._key(self.memory_llm_api_key, self.memory_llm_base_url, "https")

    @field_validator("highlight_dir")
    @classmethod
    def private_directory(cls, value: Path) -> Path:
        root = value.resolve()
        static = (Path(__file__).resolve().parents[1] / "static").resolve()
        if root.is_relative_to(static) or static.is_relative_to(root):
            raise ValueError("HIGHLIGHT_DIR must be a dedicated directory outside /static")
        return value

    @field_validator("webhook_url", "public_base_url")
    @classmethod
    def http_url(cls, value: str, info) -> str:
        value = value.strip()
        if value:
            url = AnyHttpUrl(value)
            if url.username or url.password or url.fragment or (
                info.field_name == "public_base_url" and url.query
            ):
                raise ValueError("Expected HTTP(S) endpoint without credentials or fragment")
        return value.rstrip("/") if info.field_name == "public_base_url" else value


settings = Settings()
