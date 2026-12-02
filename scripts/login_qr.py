import asyncio, os, getpass, base64
from pathlib import Path
import qrcode
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError
from tg_assistant.config import ENV_PATH, load_settings, write_env_value

async def main():
    os.umask(0o077)
    config_path=Path(os.environ.get('TG_CONFIG_FILE',str(ENV_PATH))).expanduser()
    settings=load_settings(config_path)
    client=TelegramClient(StringSession(settings.session),settings.app_id,settings.api_hash,device_model="Telegram Helper")
    await client.connect()
    try:
        qr=await client.qr_login()
        qrcode.make(qr.url).save("login-qr.png")
        print("QR_IMAGE:"+base64.b64encode(Path("login-qr.png").read_bytes()).decode(),flush=True)
        print("QR_READY expires="+qr.expires.isoformat(),flush=True)
        try:
            await qr.wait(timeout=120)
        except SessionPasswordNeededError:
            password=await asyncio.to_thread(getpass.getpass,"Telegram 2FA password: ")
            await client.sign_in(password=password)
        me=await client.get_me()
        if str(me.phone).lstrip("+")!=settings.phone.lstrip("+"):
            await client.log_out()
            raise RuntimeError("Wrong account scanned QR; new session logged out")
        write_env_value("tg_session",client.session.save(),config_path)
        config_path.chmod(0o600)
        print("ACCOUNT_VERIFIED_SESSION_SAVED; reader not started",flush=True)
    except asyncio.TimeoutError:
        print("QR_EXPIRED",flush=True)
    finally:
        Path("login-qr.png").unlink(missing_ok=True)
        await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
