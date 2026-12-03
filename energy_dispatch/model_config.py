"""Configure the project's DeepSeek credentials and resolve model settings."""

import os
import tempfile
import warnings
from getpass import GetPassWarning, getpass
from pathlib import Path
from urllib.parse import urlsplit

DEEPSEEK_MODEL = "deepseek-flash"
DEEPSEEK_URL = "https://api.deepseek.com"
DEEPSEEK_KEY_FILE = Path(__file__).resolve().parents[1] / "data" / "deepseek-api-key"
OPENAI_URL = "https://api.openai.com/v1"


def configure_deepseek() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            key = getpass("DeepSeek API Key（输入不会显示）: ").strip()
        except GetPassWarning:
            raise ValueError("请在交互式终端运行 configure，以便隐藏密钥输入") from None
    if not key:
        raise ValueError("API Key 不能为空")

    DEEPSEEK_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=DEEPSEEK_KEY_FILE.parent, delete=False,
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(key + "\n")
            stream.close()
            temporary.replace(DEEPSEEK_KEY_FILE)
        finally:
            temporary.unlink(missing_ok=True)


def model_settings() -> tuple[str, str, str]:
    model = os.getenv("ENERGY_MODEL")
    base_url = (os.getenv("ENERGY_MODEL_BASE_URL") or "").rstrip("/")
    key = os.getenv("ENERGY_MODEL_API_KEY")
    openai_key = os.getenv("OPENAI_API_KEY")

    # Credentials saved for DeepSeek must only go to its official endpoint.
    use_saved_deepseek = not key and (
        base_url == DEEPSEEK_URL
        or (not base_url and (not model or (model == DEEPSEEK_MODEL and not openai_key)))
    )
    if use_saved_deepseek:
        try:
            saved_key = DEEPSEEK_KEY_FILE.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            saved_key = ""
        if saved_key:
            return model or DEEPSEEK_MODEL, DEEPSEEK_URL, saved_key

    base_url = base_url or OPENAI_URL
    if urlsplit(base_url).hostname != "api.deepseek.com":
        key = key or openai_key
    if not model or not key:
        raise ValueError(
            "请先运行 python3 -m energy_dispatch configure（DeepSeek），"
            "或设置 ENERGY_MODEL 和对应服务的 API Key"
        )
    return model, base_url, key
