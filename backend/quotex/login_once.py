"""Log in to Quotex by hand and save the session the feed will reuse. Needed only when Quotex emails a code.

    python login_once.py

If the QX_OTP_* settings are present in .env (see pyquotex.utils.email_otp),
the emailed PIN is read from the inbox automatically and you do not have to
type anything; otherwise it falls back to asking for the code on the console.
"""

import asyncio
import getpass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

from config import QX_DATA_DIR, QX_EMAIL, QX_IS_DEMO, QX_PASSWORD
from pyquotex_client import PyQuotexClient


def _on_code(message: str) -> str:
    """Supply the Quotex PIN: auto-read from email when configured, else ask.

    pyquotex adds backend/pyquotex_lib to sys.path during connect(), so the
    email reader is imported lazily here (it is only ever called mid-login,
    by which point the import path is set).
    """
    try:
        from pyquotex.utils.email_otp import fetch_otp_from_email, is_enabled
        if is_enabled():
            print("Waiting for the Quotex PIN by email…", flush=True)
            code = fetch_otp_from_email()
            if code:
                print(f"PIN received from email: {code}", flush=True)
                return code
            print("Could not read the PIN from email; enter it manually.", flush=True)
    except Exception as exc:  # reader unavailable -> fall back to manual entry
        print(f"Email PIN reader unavailable ({exc}); enter it manually.", flush=True)
    return input(message).strip()


async def main() -> None:
    email = QX_EMAIL or input("Quotex email: ").strip()
    password = QX_PASSWORD or getpass.getpass("Quotex password (hidden): ")
    client = PyQuotexClient(email, password, QX_IS_DEMO, QX_DATA_DIR, on_code=_on_code)
    try:
        if not await client.connect():
            raise SystemExit(f"Login failed: {client.error}")
        print(f"Logged in. {len(await client.get_available_assets())} assets visible. Session saved in {QX_DATA_DIR}")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
