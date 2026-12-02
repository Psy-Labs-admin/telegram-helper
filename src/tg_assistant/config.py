import os
from dataclasses import dataclass
from pathlib import Path
from . import credentials

ENV_PATH = Path.cwd() / ".env"


@dataclass
class Settings:
    phone: str
    app_id: int
    api_hash: str
    session: str


def read_env_file(path: Path = ENV_PATH) -> dict[str, str]:
    values = {}
    if not path.exists():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def load_settings(path: Path = ENV_PATH) -> Settings:
    unlocked = credentials.telegram_values()
    env = unlocked if unlocked is not None else {**read_env_file(path), **os.environ}

    def require(key: str) -> str:
        if not env.get(key):
            raise SystemExit(f"missing {key} in {path}")
        return env[key]

    return Settings(
        phone=require("tg_phone_number"),
        app_id=int(require("tg_app_id")),
        api_hash=require("tg_api_hash"),
        session=env.get("tg_session", ""),
    )


def write_env_value(key: str, value: str, path: Path = ENV_PATH) -> None:
    if credentials.required():
        raise RuntimeError('Plaintext credentials are disabled; use encrypted setup')
    lines = path.read_text().splitlines() if path.exists() else []
    for i, line in enumerate(lines):
        if line.partition("=")[0].strip() == key:
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n")
