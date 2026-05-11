"""
WPS Xiezuo (WPS365 协作) platform adapter for Hermes gateway.

Provides WebSocket long-connection and Webhook dual-mode integration
with the WPS Open Platform API.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import struct
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    SessionSource,
    build_session_key,
)
from gateway.platforms.wps_xiezuo_crypto import (
    build_handshake,
    compute_signature,
    decrypt_event,
    encrypt_event,
    parse_frame,
    verify_signature,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MESSAGE_TOPIC = "kso.app_chat.message"
DEFAULT_BASE_URL = "https://openapi.wps.cn"
DEFAULT_CONNECTION_MODE = "websocket"
MAX_MESSAGE_LENGTH = 5000

# Tool names exported for test validation
WPS_TOOL_NAMES = [
    "wps_chat_create",
    "wps_chat_list",
    "wps_chat_get",
    "wps_chat_members",
    "wps_chat_is_member",
    "wps_chat_find_by_name",
    "wps_message_send",
    "wps_message_reply",
]

# Scoped lock for preventing duplicate adapter instances per app_id
_scoped_locks: dict[str, bool] = {}
_scoped_lock_mutex = threading.Lock()


def _acquire_scoped_lock(app_id: str) -> bool:
    """Acquire a scoped lock for the given app_id. Returns False if already held."""
    with _scoped_lock_mutex:
        if app_id in _scoped_locks:
            return False
        _scoped_locks[app_id] = True
        return True


def _release_scoped_lock(app_id: str) -> None:
    """Release a scoped lock for the given app_id."""
    with _scoped_lock_mutex:
        _scoped_locks.pop(app_id, None)


def _calc_backoff(attempt: int, *, base: float = 1.0, maximum: float = 60.0,
                  multiplier: float = 2.0, jitter: float = 0.2) -> float:
    """Calculate exponential backoff with jitter.

    Args:
        attempt: Zero-based retry attempt number.
        base: Base delay in seconds.
        maximum: Maximum delay in seconds.
        multiplier: Exponential multiplier.
        jitter: Fraction of jitter to add (0.2 = ±20%).

    Returns:
        Delay in seconds within [base * (multiplier**attempt) * (1-jitter),
                                   base * (multiplier**attempt) * (1+jitter)]
        capped at *maximum*.
    """
    delay = min(base * (multiplier ** attempt), maximum)
    jitter_range = delay * jitter
    return delay - jitter_range + random.random() * jitter_range * 2


# ---------------------------------------------------------------------------
# App Token Store (client_credentials + in-flight dedup)
# ---------------------------------------------------------------------------

class AppTokenStore:
    """Manages WPS app-level access_token with caching and in-flight dedup."""

    REFRESH_MARGIN_S = 60  # Refresh 60s before expiry

    def __init__(self, base_url: str, app_id: str, app_secret: str):
        self._base_url = base_url.rstrip("/")
        self._app_id = app_id
        self._app_secret = app_secret
        self._token: Optional[str] = None
        self._token_expires_at: float = 0
        self._inflight: Optional[asyncio.Future] = None

    def _get_cached_token(self) -> Optional[str]:
        """Return cached token if not expired (with margin), else None."""
        if self._token and time.time() < self._token_expires_at - self.REFRESH_MARGIN_S:
            return self._token
        return None

    def _get_inflight(self) -> Optional[asyncio.Future]:
        """Return the in-flight future if one exists."""
        return self._inflight

    async def get_token(self) -> str:
        """Get a valid access_token, refreshing if needed.

        Concurrent calls share a single in-flight HTTP request.
        """
        cached = self._get_cached_token()
        if cached:
            return cached

        if self._inflight is not None and not self._inflight.done():
            return await self._inflight

        loop = asyncio.get_event_loop()
        self._inflight = loop.create_future()
        try:
            token, expires_in = await self._request_token()
            self._token = token
            self._token_expires_at = time.time() + expires_in
            self._inflight.set_result(token)
            return token
        except Exception as e:
            self._inflight.set_exception(e)
            self._inflight = None
            raise
        finally:
            if self._inflight and self._inflight.done():
                self._inflight = None

    def invalidate(self) -> None:
        """Clear cached token (called on 401 errors)."""
        self._token = None
        self._token_expires_at = 0

    async def _request_token(self) -> Tuple[str, int]:
        """POST client_credentials to WPS token endpoint."""
        import aiohttp

        token_paths = ["/oauth2/token", "/openapi/oauth2/token"]
        last_exc: Optional[Exception] = None

        async with aiohttp.ClientSession() as session:
            for path in token_paths:
                try:
                    async with session.post(
                        f"{self._base_url}{path}",
                        data={
                            "grant_type": "client_credentials",
                            "client_id": self._app_id,
                            "client_secret": self._app_secret,
                        },
                    ) as resp:
                        body = await resp.json()
                        if resp.status == 200 and body.get("access_token"):
                            return body["access_token"], body.get("expires_in", 7200)
                except Exception as exc:
                    last_exc = exc
                    continue

        raise RuntimeError(f"Failed to obtain WPS access_token: {last_exc}")


# ---------------------------------------------------------------------------
# WPS HTTP Client (Bearer injection + error handling)
# ---------------------------------------------------------------------------

class WpsClient:
    """HTTP client for WPS Open Platform API with automatic Bearer auth."""

    def __init__(self, base_url: str, token_store: AppTokenStore):
        self._base_url = base_url.rstrip("/")
        self._token_store = token_store

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Make an authenticated API request."""
        import aiohttp

        token = await self._token_store.get_token()
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {token}"
        headers.setdefault("Content-Type", "application/json")

        url = f"{self._base_url}{path}"

        async with aiohttp.ClientSession() as session:
            async with session.request(
                method, url, headers=headers, **kwargs
            ) as resp:
                body = await resp.json()
                if resp.status == 401:
                    self._token_store.invalidate()
                if resp.status >= 400:
                    raise WpsRequestError(
                        status=resp.status,
                        code=body.get("code", -1),
                        msg=body.get("msg", body.get("message", "unknown")),
                        request_id=body.get("request_id", ""),
                    )
                return body


class WpsRequestError(Exception):
    """Error from WPS Open Platform API."""

    def __init__(self, status: int, code: int, msg: str, request_id: str = ""):
        super().__init__(f"WPS API error {status} code={code}: {msg} (rid={request_id})")
        self.status = status
        self.code = code
        self.msg = msg
        self.request_id = request_id


# ---------------------------------------------------------------------------
# Message normalization
# ---------------------------------------------------------------------------

def normalize_message_content(content: dict) -> dict:
    """Normalize raw WPS message content into a canonical form.

    Handles:
    - text (plain string → {text: {content, type: "plain"}})
    - text (nested → pass through)
    - image → {image: {storage_key}}
    - file → {file: {storage_key}}
    - rich_text → markdown
    """
    result: dict = {}

    # Text normalization
    if "text" in content:
        text_val = content["text"]
        if isinstance(text_val, str):
            result["text"] = {"content": text_val, "type": "plain"}
        elif isinstance(text_val, dict) and "content" in text_val:
            result["text"] = text_val
        else:
            result["text"] = text_val

    # Image normalization
    if "image" in content:
        img = content["image"]
        storage_key = img.get("file_id") or img.get("storage_key", "")
        result["image"] = {"storage_key": storage_key}

    # File normalization
    if "file" in content:
        f = content["file"]
        storage_key = f.get("storage_key") or f.get("file_id", "")
        result["file"] = {"storage_key": storage_key}

    # Rich text → markdown
    if "rich_text" in content:
        rich = content["rich_text"]
        lines: list[str] = []
        if isinstance(rich, list):
            for elem in rich:
                if isinstance(elem, dict):
                    lines.append(elem.get("text", ""))
                elif isinstance(elem, str):
                    lines.append(elem)
        markdown = " ".join(lines)
        result["text"] = {"content": markdown, "type": "markdown"}

    # Copy any other keys as-is
    for k, v in content.items():
        if k not in result:
            result[k] = v

    return result


def extract_text(normalized: dict) -> str:
    """Extract plain text from normalized message content."""
    if "text" in normalized:
        return normalized["text"].get("content", "")
    return ""


# ---------------------------------------------------------------------------
# Webhook helpers
# ---------------------------------------------------------------------------

def _handle_webhook_challenge(body: dict) -> dict:
    """Return challenge response for webhook URL verification."""
    return {"challenge": body["challenge"]}


def _validate_webhook_signature(
    signature: str,
    app_id: str,
    app_secret: str,
    topic: str,
    nonce: str,
    time: int,
    encrypted_data: str,
) -> bool:
    """Validate webhook request signature."""
    return verify_signature(
        signature=signature,
        app_id=app_id,
        app_secret=app_secret,
        topic=topic,
        nonce=nonce,
        timestamp=time,
        encrypted_data=encrypted_data,
    )


def _should_decrypt(body: dict) -> bool:
    """Determine if a webhook body needs decryption."""
    return "encrypted_data" in body and "nonce" in body and "signature" in body


# ---------------------------------------------------------------------------
# WpsXiezuoAdapter
# ---------------------------------------------------------------------------

class WpsXiezuoAdapter(BasePlatformAdapter):
    """Hermes adapter for WPS Xiezuo (WPS365 协作)."""

    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform.WPS_XIEZUO)
        self._settings = self._load_settings(config.extra or {})
        self._apply_settings(self._settings)

        # Connection state
        self._ws_client = None
        self._wps_client: Optional[WpsClient] = None
        self._token_store: Optional[AppTokenStore] = None
        self._connected = False
        self._watchdog_active = False
        self._stop_reconnect = False
        self._recv_task: Optional[asyncio.Task] = None
        self._ping_task: Optional[asyncio.Task] = None

    # -- Settings --

    @staticmethod
    def _load_settings(extra: dict) -> dict:
        return {
            "app_id": (
                extra.get("app_id")
                or os.getenv("WPS_XIEZUO_APP_ID")
                or os.getenv("WPS_APP_ID")
                or ""
            ),
            "app_secret": (
                extra.get("app_secret")
                or os.getenv("WPS_XIEZUO_APP_SECRET")
                or os.getenv("WPS_APP_SECRET")
                or ""
            ),
            "base_url": (
                extra.get("base_url")
                or os.getenv("WPS_XIEZUO_BASE_URL")
                or os.getenv("WPS_BASE_URL")
                or DEFAULT_BASE_URL
            ),
            "connection_mode": (
                extra.get("connection_mode")
                or os.getenv("WPS_XIEZUO_CONNECTION_MODE")
                or os.getenv("WPS_CONNECTION_MODE")
                or DEFAULT_CONNECTION_MODE
            ),
            "enable_encryption": extra.get("enable_encryption", True),
            "encrypt_key": extra.get("encrypt_key", ""),
            "verification_token": extra.get("verification_token", ""),
            "bot_id": extra.get("bot_id") or os.getenv("WPS_XIEZUO_BOT_ID", ""),
            "webhook_port": int(extra.get("webhook_port", 3000)),
            "webhook_path": extra.get("webhook_path", "/wps/webhook"),
            "group_policy": extra.get("group_policy", "allowlist"),
            "allowed_groups": extra.get("allowed_groups", []),
            "dm_policy": extra.get("dm_policy", "open"),
            "allow_from": extra.get("allow_from", []),
        }

    def _apply_settings(self, settings: dict) -> None:
        self._app_id = settings["app_id"]
        self._app_secret = settings["app_secret"]
        self._base_url = settings["base_url"]
        self._connection_mode = settings["connection_mode"]
        self._enable_encryption = settings["enable_encryption"]
        self._encrypt_key = settings["encrypt_key"]
        self._verification_token = settings["verification_token"]
        self._bot_id = settings["bot_id"]
        self._webhook_port = settings["webhook_port"]
        self._webhook_path = settings["webhook_path"]
        self._group_policy = settings["group_policy"]
        self._allowed_groups = settings["allowed_groups"]
        self._dm_policy = settings["dm_policy"]
        self._allow_from = settings["allow_from"]

    # -- Requirement check --

    def _on_ping(self) -> None:
        """Called when a ping frame is received; activates watchdog."""
        self._watchdog_active = True

    def _on_goaway(self, payload: dict) -> None:
        """Handle goaway frame — stop reconnecting if connection replaced."""
        reason = payload.get("reason", "")
        if reason == "connection_replaced":
            self._stop_reconnect = True
            logger.warning(
                "WPS Xiezuo: connection replaced by another instance, stopping reconnect"
            )

    # -- Inbound event handling --

    def _should_handle_event(self, event: dict) -> bool:
        """Determine if an inbound event should be processed."""
        topic = event.get("topic", "")
        if topic != MESSAGE_TOPIC:
            return False

        chat = event.get("chat", {})
        chat_type = chat.get("type", "")

        # Private chat: always handle (subject to DM policy)
        if chat_type in ("p2p", "single", "direct"):
            return True

        # Group chat: check for @bot mention
        if chat_type == "group":
            mentions = event.get("mentions", [])
            for mention in mentions:
                identity = mention.get("identity", {})
                mention_id = identity.get("id", "")
                # Strip possible prefixes
                for prefix in ("wps-xiezuo:", "wps:", "user:"):
                    if mention_id.startswith(prefix):
                        mention_id = mention_id[len(prefix):]
                if mention_id == self._bot_id:
                    return True
            return False

        # Unknown chat type: skip
        return False

    # -- Outbound send helpers --

    def _build_send_body(
        self,
        receiver_type: str,
        receiver_id: str,
        msg_type: str,
        content: str,
        mentions: Optional[list] = None,
    ) -> dict:
        """Build the request body for /v7/messages/create."""
        body: dict = {
            "type": msg_type,
            "receiver": {
                "type": receiver_type,
                "receiver_id": receiver_id,
            },
            "content": json.loads(content) if isinstance(content, str) else content,
        }
        if mentions:
            body["mentions"] = mentions
        return body

    def _send_result_not_connected(self) -> SendResult:
        """Return a failure SendResult when not connected."""
        return SendResult(success=False, error="Not connected to WPS Xiezuo")

    # -- BasePlatformAdapter implementation --

    async def connect(self) -> bool:
        """Connect to WPS Xiezuo via WebSocket or Webhook."""
        if not _acquire_scoped_lock(self._app_id):
            logger.error("WPS Xiezuo: another instance is already running for app_id=%s", self._app_id)
            return False

        # Initialize token store and client
        self._token_store = AppTokenStore(
            base_url=self._base_url,
            app_id=self._app_id,
            app_secret=self._app_secret,
        )
        self._wps_client = WpsClient(self._base_url, self._token_store)

        if self._connection_mode == "websocket":
            return await self._connect_ws()
        else:
            return await self._connect_webhook()

    async def _connect_ws(self) -> bool:
        """Open WebSocket connection with KSO-1 signed headers, start recv loop.

        The WPS open-event-sdk uses HTTP header authentication (X-Kso-Date +
        X-Kso-Authorization) on the WS upgrade request, not a custom frame
        protocol.  Events arrive as plain JSON with topic/operation fields.
        """
        import aiohttp

        ws_endpoint = f"{self._base_url.replace('https://', 'wss://').replace('http://', 'ws://')}/v7/event/ws"
        uri = "/v7/event/ws"
        headers = self._sign_ws_headers(uri)

        try:
            session = aiohttp.ClientSession()
            ws = await session.ws_connect(ws_endpoint, headers=headers)
            self._ws_client = ws
            self._ws_session = session

            # Connection confirmed by successful WS upgrade (no handshake frame)
            self._connected = True
            self._stop_reconnect = False
            self._recv_task = asyncio.create_task(self._recv_loop())
            logger.info("WPS Xiezuo: WebSocket connected (app_id=%s)", self._app_id)
            return True

        except Exception as exc:
            logger.error("WPS Xiezuo: WebSocket connection failed: %s", exc)
            await self._cleanup_ws()
            return False

    def _sign_ws_headers(self, uri: str) -> dict:
        """Compute KSO-1 signed headers for WebSocket handshake.

        Follows the open-event-sdk signForWebSocket protocol:
          stringToSign = "KSO-1" + "GET" + uri + "" + dateStr + ""
          signature   = HMAC-SHA256-Hex(stringToSign, appSecret)
          Headers: X-Kso-Date, X-Kso-Authorization
        """
        from email.utils import formatdate

        date_str = formatdate(timeval=None, localtime=False, usegmt=True)
        string_to_sign = f"KSO-1GET{uri}{date_str}"
        signature = hmac.new(
            self._app_secret.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        return {
            "X-Kso-Date": date_str,
            "X-Kso-Authorization": f"KSO-1 {self._app_id}:{signature}",
        }

    async def _connect_webhook(self) -> bool:
        """Start aiohttp web server for webhook mode."""
        import aiohttp.web

        app = aiohttp.web.Application()
        app.router.add_post(self._webhook_path, self._webhook_handler)
        self._webhook_runner = aiohttp.web.AppRunner(app)
        await self._webhook_runner.setup()
        site = aiohttp.web.TCPSite(self._webhook_runner, "0.0.0.0", self._webhook_port)
        await site.start()
        self._connected = True
        logger.info("WPS Xiezuo: Webhook server started on port %d", self._webhook_port)
        return True

    async def _webhook_handler(self, request: Any) -> Any:
        """Handle incoming webhook POST request."""
        import aiohttp.web

        body = await request.json()

        # Challenge verification
        if "challenge" in body:
            return aiohttp.web.json_response(_handle_webhook_challenge(body))

        # Encrypted event
        if self._enable_encryption and _should_decrypt(body):
            sig_valid = _validate_webhook_signature(
                signature=body.get("signature", ""),
                app_id=self._app_id,
                app_secret=self._app_secret,
                topic=body.get("topic", ""),
                nonce=body.get("nonce", ""),
                time=int(body.get("time", 0)),
                encrypted_data=body.get("encrypted_data", ""),
            )
            if not sig_valid:
                return aiohttp.web.Response(status=403, text="Invalid signature")

            decrypted = decrypt_event(
                body["encrypted_data"], self._app_secret, body["nonce"]
            )
            payload = json.loads(decrypted)
        else:
            # Plaintext event
            topic = body.get("topic", "")
            if topic != MESSAGE_TOPIC:
                return aiohttp.web.json_response({"ok": True})
            payload = body

        # Dispatch to inbound handler
        if self._should_handle_event(payload):
            await self._dispatch_inbound(payload)

        return aiohttp.web.json_response({"ok": True})

    async def _dispatch_inbound(self, event: dict) -> None:
        """Build a MessageEvent and call handle_message()."""
        chat = event.get("chat", {})
        chat_type = chat.get("type", "p2p")
        sender = event.get("sender", {})
        sender_id = sender.get("id", "")
        company_id = event.get("company_id", "")
        message = event.get("message", {})
        message_id = message.get("id", str(uuid.uuid4()))

        # Normalize content
        raw_content = message.get("content", "{}")
        if isinstance(raw_content, str):
            try:
                content_dict = json.loads(raw_content)
            except json.JSONDecodeError:
                content_dict = {"text": raw_content}
        else:
            content_dict = raw_content

        normalized = normalize_message_content(content_dict)
        text = extract_text(normalized)

        # Build session key
        if chat_type in ("p2p", "single", "direct"):
            scope = f"p2p:{sender_id}"
        else:
            scope = f"group:{chat.get('id', '')}"

        session_key = f"wps-xiezuo:{company_id}:{scope}:bot:{self._bot_id}"
        source = SessionSource(
            platform=Platform.WPS_XIEZUO,
            session_key=session_key,
            chat_id=chat.get("id", ""),
            chat_name=chat.get("name", ""),
            user_id=sender_id,
            message_id=message_id,
        )

        msg_event = MessageEvent(
            text=text,
            message_type=MessageType.TEXT,
            source=source,
            raw_message=event,
            message_id=message_id,
        )

        await self.handle_message(msg_event)

    async def _recv_loop(self) -> None:
        """Receive loop for WebSocket connection.

        The SDK sends events as JSON with topic/operation fields, and
        goaway messages with type="goaway". WS-level pings are handled
        by aiohttp automatically.
        """
        if not self._ws_client:
            return

        try:
            async for msg in self._ws_client:
                if msg.type == 1:  # TEXT
                    data = json.loads(msg.data)
                    await self._handle_ws_message(data)
                elif msg.type == 256:  # BINARY (aiohttp int constant)
                    pass  # ignore binary frames
                elif msg.type in (8, 256, 257):  # CLOSE, CLOSING, CLOSED
                    break
                elif msg.type == 4:  # ERROR
                    logger.error("WPS Xiezuo: WS error: %s", self._ws_client.exception())
                    break
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error("WPS Xiezuo: recv loop error: %s", exc)
        finally:
            self._connected = False
            if not self._stop_reconnect:
                await self._reconnect()

    async def _handle_ws_message(self, data: dict) -> None:
        """Handle a single JSON message from the WPS event stream."""
        msg_type = data.get("type", "")

        if msg_type == "goaway":
            self._on_goaway(data)
            return

        # SDK-format event messages have topic + operation
        topic = data.get("topic", "")
        operation = data.get("operation", "")

        if not topic or not operation:
            logger.debug("WPS Xiezuo: skipping message without topic/operation")
            return

        # Activate watchdog on any inbound message
        self._on_ping()

        event_code = f"{topic}.{operation}"

        # Handle ACK messages
        if msg_type == "ack":
            logger.debug("WPS Xiezuo: ACK nonce=%s", data.get("nonce"))
            return

        # Process event data (may be encrypted)
        event_data = data.get("data", data.get("encrypted_data", ""))

        if data.get("encrypted_data") and data.get("nonce") and data.get("signature"):
            # Encrypted event — verify signature then decrypt
            if not verify_signature(
                signature=data["signature"],
                app_id=self._app_id,
                app_secret=self._app_secret,
                topic=topic,
                nonce=data["nonce"],
                timestamp=int(data.get("time", 0)),
                encrypted_data=data["encrypted_data"],
            ):
                logger.error("WPS Xiezuo: signature verification failed for event %s", event_code)
                return
            try:
                decrypted = decrypt_event(data["encrypted_data"], self._app_secret, data["nonce"])
                event_data = json.loads(decrypted)
            except Exception as exc:
                logger.error("WPS Xiezuo: decryption failed: %s", exc)
                return
        elif isinstance(event_data, str):
            try:
                event_data = json.loads(event_data)
            except json.JSONDecodeError:
                pass

        # Build a unified event dict for _should_handle_event / _dispatch_inbound
        event = {
            "topic": topic,
            "operation": operation,
            "company_id": data.get("company_id", ""),
            "chat": data.get("chat", {}),
            "message": data.get("message", {}),
            "sender": data.get("sender", {}),
            "mentions": data.get("mentions", []),
            **({"data": event_data} if isinstance(event_data, dict) else {}),
        }

        if self._should_handle_event(event):
            await self._dispatch_inbound(event)

        # Send ACK if required
        if data.get("nonce"):
            ack = {"type": "ack", "nonce": data["nonce"], "code": 200}
            if self._ws_client and not self._ws_client.closed:
                await self._ws_client.send_json(ack)

    async def _reconnect(self) -> None:
        """Reconnect with exponential backoff."""
        attempt = 0
        while not self._stop_reconnect:
            delay = _calc_backoff(attempt)
            logger.info("WPS Xiezuo: reconnecting in %.1fs (attempt %d)", delay, attempt + 1)
            await asyncio.sleep(delay)
            if await self._connect_ws():
                return
            attempt += 1

    async def disconnect(self) -> None:
        """Disconnect from WPS Xiezuo."""
        self._stop_reconnect = True
        if self._recv_task:
            self._recv_task.cancel()
        if self._ping_task:
            self._ping_task.cancel()
        await self._cleanup_ws()

        if hasattr(self, "_webhook_runner"):
            await self._webhook_runner.cleanup()

        _release_scoped_lock(self._app_id)
        self._connected = False

    async def _cleanup_ws(self) -> None:
        """Clean up WebSocket resources."""
        if self._ws_client and not self._ws_client.closed:
            await self._ws_client.close()
        if hasattr(self, "_ws_session") and self._ws_session:
            await self._ws_session.close()
        self._ws_client = None
        self._ws_session = None

    async def send(self, target: str, content: str, **kwargs: Any) -> SendResult:
        """Send a message to WPS Xiezuo."""
        if not self._connected or not self._wps_client:
            return self._send_result_not_connected()

        # Parse target: user:<id> or chat:<id>
        receiver_type, receiver_id = "user", target
        if target.startswith("chat:"):
            receiver_type, receiver_id = "chat", target[5:]
        elif target.startswith("user:"):
            receiver_type, receiver_id = "user", target[5:]

        body = self._build_send_body(
            receiver_type=receiver_type,
            receiver_id=receiver_id,
            msg_type="text",
            content=json.dumps({"text": {"content": content, "type": "markdown"}}),
        )

        try:
            result = await self._wps_client.request("POST", "/v7/messages/create", json=body)
            return SendResult(
                success=True,
                message_id=result.get("data", {}).get("message_id", ""),
            )
        except WpsRequestError as exc:
            return SendResult(success=False, error=str(exc))

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        """Get information about a WPS Xiezuo chat."""
        if not self._connected or not self._wps_client:
            return {"name": "", "type": "unknown"}

        try:
            result = await self._wps_client.request("GET", f"/v7/chats/{chat_id}")
            data = result.get("data", {})
            chat_type = "p2p" if data.get("type") in ("p2p", "single", "direct") else "group"
            return {
                "name": data.get("name", ""),
                "type": chat_type,
                "chat_id": chat_id,
            }
        except Exception:
            return {"name": "", "type": "unknown"}

    def call_tool(self, tool_name: str, params: dict) -> Any:
        """Call a WPS tool by name. Raises ValueError for unknown tools."""
        if tool_name not in WPS_TOOL_NAMES:
            raise ValueError(f"Unknown WPS tool: {tool_name}")
        # Tool execution will be implemented in iteration 6
        raise NotImplementedError(f"Tool {tool_name} not yet implemented")


# ---------------------------------------------------------------------------
# Requirement check function
# ---------------------------------------------------------------------------

def check_wps_xiezuo_requirements() -> bool:
    """Return True when WPS APP_ID and APP_SECRET are set (with or without XIEZUO_ prefix)."""
    return bool(
        (os.getenv("WPS_XIEZUO_APP_ID") or os.getenv("WPS_APP_ID"))
        and (os.getenv("WPS_XIEZUO_APP_SECRET") or os.getenv("WPS_APP_SECRET"))
    )
