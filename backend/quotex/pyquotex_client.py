"""Quotex connection through pyquotex (backend/pyquotex_lib): curl_cffi HTTP login and websocket.

Offers the few methods quotex_feed.py needs from api_quotex's AsyncQuotexClient. Data only - never places orders.
pyquotex needs Python 3.12 or newer.
"""

import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

LIB_PATH = os.environ.get("QX_PYQUOTEX_PATH", str(Path(__file__).resolve().parents[1] / "pyquotex_lib"))
HOST = os.environ.get("QX_HOST", "quotex.com").strip()
LOGIN_MIN_INTERVAL = 600      # too many logins can get the account locked
TIMEOUT = 15

_last_login = 0.0
_code_wanted_at: Optional[float] = None


class LoginNeedsCode(RuntimeError):
    """Quotex emailed a code; only a person can finish this login (run login_once.py)."""


@dataclass
class Candle:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float


def _no_code(message: str) -> str:
    raise LoginNeedsCode("Quotex is asking for an emailed code - run backend/quotex/login_once.py")


class PyQuotexClient:
    def __init__(self, email: str, password: str, is_demo: bool, data_dir: Path,
                 on_code: Optional[Callable[[str], str]] = None) -> None:
        self.email, self.password, self.is_demo = email, password, is_demo
        self.data_dir = Path(data_dir).resolve()
        self.on_code = on_code
        self.error = ""
        self._q = None
        self._callbacks: List[Callable] = []
        self._waiting: Dict[tuple, asyncio.Future] = {}

    # ------------------------------------------------------------------ connection
    async def connect(self) -> bool:
        global _code_wanted_at
        if not (self.email and self.password):
            self.error = "QX_EMAIL / QX_PASSWORD are not set"
            return False
        if LIB_PATH not in sys.path:
            sys.path.insert(0, LIB_PATH)
        import pyquotex.config
        from pyquotex.qxtypes import ReconnectPolicy
        from pyquotex.stable_api import Quotex

        self.data_dir.mkdir(parents=True, exist_ok=True)
        pyquotex.config.base_dir = self.data_dir          # session.json lives here
        session_file = self.data_dir / "session.json"

        if _code_wanted_at is not None and self.on_code is None:
            if not session_file.exists() or session_file.stat().st_mtime <= _code_wanted_at:
                self.error = "waiting for a person to run login_once.py (Quotex asked for a code)"
                return False

        # feed.run() is the only thing allowed to reconnect
        self._q = Quotex(self.email, self.password, host=HOST, lang="en",
                         on_otp_callback=self.on_code or _no_code, reconnect_policy=ReconnectPolicy(enabled=False))
        self._q.account_is_demo = 1 if self.is_demo else 0

        # A saved token is tried first; if Quotex rejects it pyquotex forgets it and the second pass logs in again.
        for _ in range(2):
            if not self._q.session_data.get("token") and not self._may_log_in():
                return False
            try:
                ok, reason = await self._q.connect()
            except LoginNeedsCode as e:
                _code_wanted_at = time.time()
                self.error = str(e)
                return False
            except Exception as e:
                ok, reason = False, f"{type(e).__name__}: {e}"
            if ok:
                _code_wanted_at = None
                if session_file.exists():
                    os.chmod(session_file, 0o600)
                self._listen()
                return True
            self.error = str(reason)
            logger.warning("pyquotex connect failed: %s", reason)
            try:                                          # drop the rejected socket before the second pass
                await self._q.close()
            except Exception:
                pass
            self._q.api = None
        return False

    def _may_log_in(self) -> bool:
        global _last_login
        if self.on_code is None and time.time() - _last_login < LOGIN_MIN_INTERVAL:
            self.error = f"{self.error or 'login needed'} (next login attempt is throttled)"
            return False
        _last_login = time.time()
        return True

    @property
    def is_connected(self) -> bool:
        if self._q is None or self._q.api is None:
            return False
        ws = self._q.api.websocket_client
        return ws is not None and ws.is_alive()

    async def disconnect(self) -> None:
        if self._q is not None:
            await self._q.close()

    async def send_message(self, message: str) -> None:
        await self._q.api.send_websocket_request(message)

    def add_event_callback(self, event: str, callback: Callable) -> None:
        if event == "quote_stream":
            self._callbacks.append(callback)

    # ------------------------------------------------------------------ incoming frames
    def _listen(self) -> None:
        """See every frame before pyquotex handles it (its socket loop looks _on_message up per frame)."""
        api = self._q.api
        handle = api._on_message

        async def tap(msg):
            try:
                self._read(msg)
            except Exception as e:
                logger.warning("could not read a Quotex frame: %s", e)
            await handle(msg)

        api._on_message = tap

    def _read(self, msg) -> None:
        text = msg.decode("utf-8", errors="ignore") if isinstance(msg, bytes) else str(msg)
        starts = [i for i in (text.find("["), text.find("{")) if i >= 0]
        if not starts:
            return
        try:
            data = json.loads(text[min(starts):])
        except ValueError:
            return
        if isinstance(data, list):
            quotes = [q for q in data if isinstance(q, list) and len(q) == 4 and isinstance(q[0], str)]
            if quotes:
                for callback in self._callbacks:
                    callback(quotes)
        elif isinstance(data, dict) and isinstance(data.get("candles"), list):
            future = self._waiting.get((data.get("asset"), data.get("period")))
            if future is not None and not future.done():
                future.set_result(data["candles"])

    # ------------------------------------------------------------------ data
    async def get_available_assets(self) -> Dict[str, dict]:
        # Quotex answers the first request (sent on connect) and then pushes new lists by itself;
        # asking again gets no reply. pyquotex keeps the latest one.
        api = self._q.api
        for _ in range(TIMEOUT * 10):
            if api.instruments:
                break
            await asyncio.sleep(0.1)
        rows = api.instruments or []
        if not rows:
            raise RuntimeError("Quotex sent no instrument list")
        assets = {}
        for row in rows:
            if len(row) < 15 or not row[1]:
                continue
            frames = [int(x[0] if isinstance(x, list) else x) for x in (row[12] or [])]
            assets[str(row[1]).replace("_OTC", "_otc")] = {
                "name": str(row[2] or row[1]).replace("\n", ""),
                "type": str(row[3]),
                "payout": int(row[5] or 0),
                "is_open": bool(row[14]),
                "available_timeframes": frames,
            }
        return assets

    async def get_fresh_candles(self, asset: str, timeframe: int, count: int) -> List[Candle]:
        """Candles oldest first. As with api_quotex, the newest one may still be forming."""
        key = (asset, timeframe)
        future = self._waiting[key] = asyncio.get_running_loop().create_future()
        try:
            await self.send_message(f'42["instruments/follow","{asset}"]')
            await self.send_message(f'42["instruments/update",{{"asset":"{asset}","period":{timeframe}}}]')
            await self.send_message(f'42["chart_notification/get",{{"asset":"{asset}","version":"1.0.0"}}]')
            rows = await asyncio.wait_for(future, timeout=TIMEOUT)
        finally:
            self._waiting.pop(key, None)
        # server row: [ts, open, close, high, low, tick_count, last_tick_ts], newest first
        candles = [Candle(datetime.fromtimestamp(int(r[0])), float(r[1]), float(r[3]), float(r[4]), float(r[2]))
                   for r in rows if isinstance(r, list) and len(r) >= 5]
        return sorted(candles, key=lambda c: c.timestamp)[-count:]
