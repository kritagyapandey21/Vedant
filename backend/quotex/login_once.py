"""Log in to Quotex by hand and save the session the feed will reuse. Needed only when Quotex emails a code.

    python login_once.py
"""

import asyncio
import getpass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

from config import QX_DATA_DIR, QX_EMAIL, QX_IS_DEMO, QX_PASSWORD
from pyquotex_client import PyQuotexClient


async def main() -> None:
    email = QX_EMAIL or input("Quotex email: ").strip()
    password = QX_PASSWORD or getpass.getpass("Quotex password (hidden): ")
    client = PyQuotexClient(email, password, QX_IS_DEMO, QX_DATA_DIR, on_code=lambda m: input(m).strip())
    try:
        if not await client.connect():
            raise SystemExit(f"Login failed: {client.error}")
        print(f"Logged in. {len(await client.get_available_assets())} assets visible. Session saved in {QX_DATA_DIR}")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
