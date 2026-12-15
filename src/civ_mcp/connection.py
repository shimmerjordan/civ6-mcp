"""Persistent, reconnectable FireTuner connection to Civilization VI.

Wraps tuner_client.py into a stateful connection manager with:
- Lua state index discovery (GameCore_Tuner, InGame)
- asyncio lock for serializing commands
- Sentinel-based multi-line response collection
- Output prefix parsing (O\x00<context>: <value>)
- Reconnection on connection loss
"""

from __future__ import annotations

import asyncio
import logging

from civ_mcp import tuner_client
from civ_mcp.lua._helpers import SENTINEL

log = logging.getLogger(__name__)


class LuaError(Exception):
    """Raised when Lua code execution returns an error."""


class GameConnection:
    """Persistent FireTuner TCP connection to Civ 6."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 4318,
        connect_timeout: float = 2.0,
    ):
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._last_connect_fail_at: float = 0.0
        self._last_connect_error: str = ""
        self.app_identity: str | None = None  # APP: reply from the last handshake
        self.lua_states: dict[int, str] = {}  # index -> name
        self.gamecore_index: int | None = None
        self.ingame_index: int | None = None

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        """Connect to Civ 6 and discover Lua state indexes."""
        now = asyncio.get_running_loop().time()
        if (
            self._last_connect_fail_at > 0
            and (now - self._last_connect_fail_at) < 1.5
            and self._last_connect_error
        ):
            # Coalesce bursts of queued concurrent calls when game is offline
            raise ConnectionError(self._last_connect_error)

        log.info("Connecting to Civ 6 at %s:%d", self.host, self.port)
        try:
            self._reader, self._writer = await tuner_client.connect(
                self.host, self.port, timeout=self.connect_timeout
            )
        except (asyncio.TimeoutError, OSError) as e:
            msg = (
                f"Cannot connect to Civ 6 at {self.host}:{self.port}. "
                "Is the game running with EnableTuner=1?"
            )
            self._last_connect_fail_at = asyncio.get_running_loop().time()
            self._last_connect_error = msg
            raise ConnectionError(msg) from e
        self._last_connect_fail_at = 0.0
        self._last_connect_error = ""
        try:
            app_identity, raw_states = await asyncio.wait_for(
                tuner_client.handshake(self._reader, self._writer),
                timeout=max(self.connect_timeout + 3.0, 5.0),
            )
        except (asyncio.TimeoutError, OSError, asyncio.IncompleteReadError) as e:
            await self.disconnect()
            raise ConnectionError(
                f"FireTuner handshake with Civ 6 at {self.host}:{self.port} failed or timed out."
            ) from e
        self.app_identity = app_identity
        log.info("Connected: %s", app_identity)

        # The state list is alternating [index_number, state_name] pairs
        self.lua_states = tuner_client.pair_lua_states(raw_states)
        self.gamecore_index = tuner_client.find_lua_state(
            self.lua_states, tuner_client.GAMECORE_STATE
        )
        self.ingame_index = tuner_client.find_lua_state(
            self.lua_states, tuner_client.INGAME_STATE
        )

        log.info(
            "Discovered %d Lua states (GameCore=%s, InGame=%s)",
            len(self.lua_states),
            self.gamecore_index,
            self.ingame_index,
        )

    async def disconnect(self) -> None:
        if self._writer and not self._writer.is_closing():
            self._writer.close()
            await self._writer.wait_closed()
        self._writer = None
        self._reader = None

    async def ensure_connected(self) -> None:
        """Connect (or reconnect) if not connected. Raises ConnectionError on failure."""
        if self.is_connected:
            return
        log.info("Connecting to Civ 6...")
        await self.connect()

    async def reconnect(self) -> None:
        """Force a fresh connection and re-discover Lua states."""
        await self.disconnect()
        await self.connect()

    async def _ensure_game_states(self) -> None:
        """Ensure we have GameCore and InGame state indexes.

        If connected but missing game states (e.g. connected at main menu),
        reconnect to re-discover states now that a game may be loaded.
        """
        await self.ensure_connected()
        if self.gamecore_index is None or self.ingame_index is None:
            log.info("Game states not found, reconnecting to re-discover...")
            await self.reconnect()
        if self.gamecore_index is None or self.ingame_index is None:
            raise ConnectionError(
                "GameCore_Tuner/InGame states not found. "
                "Make sure a game is in progress (not at the main menu)."
            )

    async def execute_read(self, lua_code: str, timeout: float = 5.0) -> list[str]:
        """Execute Lua in GameCore context (read state). Strictly serialized by global lock."""
        async with self._lock:
            await self._ensure_game_states()
            assert self.gamecore_index is not None
            return await self._locked_execute_with_retry(
                "gamecore", lua_code, timeout
            )

    async def execute_write(self, lua_code: str, timeout: float = 5.0) -> list[str]:
        """Execute Lua in InGame context (issue commands). Strictly serialized by global lock."""
        async with self._lock:
            await self._ensure_game_states()
            assert self.ingame_index is not None
            return await self._locked_execute_with_retry(
                "ingame", lua_code, timeout
            )

    async def execute_in_state(
        self, state_index: int, lua_code: str, timeout: float = 5.0
    ) -> list[str]:
        """Execute Lua in an arbitrary state index. Strictly serialized by global lock."""
        return await self._execute_and_collect(state_index, lua_code, timeout)

    async def _locked_execute_with_retry(
        self, target: str, lua_code: str, timeout: float
    ) -> list[str]:
        """Execute while already holding ``self._lock``; reconnect once on dead socket."""
        idx = self.gamecore_index if target == "gamecore" else self.ingame_index
        assert idx is not None
        try:
            return await self._locked_execute(idx, lua_code, timeout)
        except asyncio.TimeoutError:
            # Reset socket so half-read output cannot corrupt subsequent commands
            await self.disconnect()
            raise ConnectionError(
                f"Civ 6 FireTuner timed out after {timeout:.1f}s (game may be busy or on main menu)."
            ) from None
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            log.info("Connection lost, reconnecting...")
            await self.reconnect()
            if self.gamecore_index is None or self.ingame_index is None:
                raise ConnectionError(
                    "GameCore_Tuner/InGame states not found after reconnect."
                ) from None
            retry_idx = self.gamecore_index if target == "gamecore" else self.ingame_index
            assert retry_idx is not None
            return await self._locked_execute(retry_idx, lua_code, timeout)

    async def _execute_and_collect(
        self, state_index: int, lua_code: str, timeout: float
    ) -> list[str]:
        """Send Lua code and collect output lines until sentinel or timeout.

        Auto-reconnects once on dead socket (e.g. after game crash/reload).
        """
        async with self._lock:
            await self.ensure_connected()
            try:
                return await self._locked_execute(state_index, lua_code, timeout)
            except asyncio.TimeoutError:
                await self.disconnect()
                raise ConnectionError(
                    f"Civ 6 FireTuner timed out after {timeout:.1f}s."
                ) from None
            except (ConnectionError, OSError, asyncio.IncompleteReadError):
                # Dead socket — reconnect once and retry (still holding lock)
                log.info("Connection lost, reconnecting...")
                await self.reconnect()
                return await self._locked_execute(state_index, lua_code, timeout)

    async def _locked_execute(
        self, state_index: int, lua_code: str, timeout: float
    ) -> list[str]:
        """Inner execute — must be called while holding self._lock."""
        assert self._reader is not None
        assert self._writer is not None

        # Drain any stale messages
        await tuner_client.drain_messages(self._reader, timeout=0.1)

        await tuner_client.send_message(
            self._writer, tuner_client.TAG_COMMAND, f"CMD:{state_index}:{lua_code}"
        )

        lines: list[str] = []
        deadline = asyncio.get_running_loop().time() + timeout

        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break

            msg = await tuner_client.recv_message_timeout(
                self._reader, timeout=min(remaining, 2.0)
            )
            if msg is None:
                break

            if msg.payload.startswith("ERR:"):
                raise LuaError(msg.payload)

            text = _parse_output(msg.payload)
            if text is not None:
                if text.strip() == SENTINEL:
                    break
                lines.append(text)
            # Ignore non-output messages (e.g. tag=3 empty ack)

        # Drain any trailing unsolicited output
        await tuner_client.drain_messages(self._reader, timeout=0.2)
        return lines


def _parse_output(payload: str) -> str | None:
    """Extract value from a print() output message.

    Format: O\\x00<context_name>: <value>
    Returns the value part, or None if not an output message.
    """
    if not payload.startswith("O"):
        return None

    # Find the ': ' separator after the context name
    sep = payload.find(": ", 2)
    if sep >= 0:
        return payload[sep + 2 :]

    # Fallback: strip the O and null byte prefix
    return payload.lstrip("O").lstrip("\x00").strip()
