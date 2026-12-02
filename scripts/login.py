import asyncio
import getpass
import os
from pathlib import Path
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError
from tg_assistant.config import ENV_PATH, load_settings, write_env_value

async def main():
    os.umask(0o077)
    config_path = Path(os.environ.get('TG_CONFIG_FILE', str(ENV_PATH))).expanduser()
    settings = load_settings(config_path)
    client = TelegramClient(StringSession(settings.session), settings.app_id, settings.api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            sent = await client.send_code_request(settings.phone)
            print("LOGIN_CODE_SENT", "delivery=" + type(sent.type).__name__, "next=" + type(sent.next_type).__name__, "timeout=" + str(sent.timeout), "length=" + str(getattr(sent.type, "length", None)), flush=True)
            code = await asyncio.to_thread(getpass.getpass, "Telegram code: ")
            try:
                await client.sign_in(phone=settings.phone, code=code, phone_code_hash=sent.phone_code_hash)
            except SessionPasswordNeededError:
                password = await asyncio.to_thread(getpass.getpass, "Telegram 2FA password: ")
                await client.sign_in(password=password)
        me = await client.get_me()
        if str(me.phone).lstrip("+") != settings.phone.lstrip("+"):
            raise RuntimeError("Account phone does not match requested account")
        write_env_value("tg_session", client.session.save(), config_path)
        config_path.chmod(0o600)
        print("ACCOUNT_VERIFIED_SESSION_SAVED; chat reader not started", flush=True)
    finally:
        await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
