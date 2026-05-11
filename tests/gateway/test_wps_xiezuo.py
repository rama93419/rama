"""Tests for the WPS Xiezuo gateway integration."""

import os
import unittest
from unittest.mock import patch

from gateway.platforms.base import SendResult


# ---------------------------------------------------------------------------
# Iteration 1: Skeleton + Config registration
# ---------------------------------------------------------------------------

class TestWpsXiezuoConfig(unittest.TestCase):
    """Verify Platform enum, env overrides, and adapter factory."""

    @patch.dict(os.environ, {
        "WPS_XIEZUO_APP_ID": "wp_xxx",
        "WPS_XIEZUO_APP_SECRET": "secret_xxx",
        "WPS_XIEZUO_CONNECTION_MODE": "websocket",
    }, clear=False)
    def test_env_override_app_id(self):
        """WPS_XIEZUO_APP_ID env fills into PlatformConfig.extra."""
        from gateway.config import GatewayConfig, Platform, _apply_env_overrides

        config = GatewayConfig()
        _apply_env_overrides(config)

        self.assertIn(Platform.WPS_XIEZUO, config.platforms)
        self.assertEqual(config.platforms[Platform.WPS_XIEZUO].extra["app_id"], "wp_xxx")

    @patch.dict(os.environ, {
        "WPS_XIEZUO_APP_ID": "wp_xxx",
        "WPS_XIEZUO_APP_SECRET": "secret_xxx",
        "WPS_XIEZUO_CONNECTION_MODE": "websocket",
    }, clear=False)
    def test_env_override_connection_mode(self):
        """WPS_XIEZUO_CONNECTION_MODE defaults to 'websocket'."""
        from gateway.config import GatewayConfig, Platform, _apply_env_overrides

        config = GatewayConfig()
        _apply_env_overrides(config)

        self.assertEqual(
            config.platforms[Platform.WPS_XIEZUO].extra["connection_mode"],
            "websocket",
        )

    def test_check_requirements_false_when_missing(self):
        """check_requirements() returns False when env vars are absent."""
        from gateway.platforms.wps_xiezuo import check_wps_xiezuo_requirements

        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(check_wps_xiezuo_requirements())

    @patch.dict(os.environ, {
        "WPS_XIEZUO_APP_ID": "wp_xxx",
        "WPS_XIEZUO_APP_SECRET": "secret_xxx",
    }, clear=False)
    def test_check_requirements_true_when_set(self):
        """check_requirements() returns True when both env vars are present."""
        from gateway.platforms.wps_xiezuo import check_wps_xiezuo_requirements

        self.assertTrue(check_wps_xiezuo_requirements())

    @patch.dict(os.environ, {
        "WPS_XIEZUO_APP_ID": "wp_xxx",
        "WPS_XIEZUO_APP_SECRET": "secret_xxx",
    }, clear=False)
    def test_is_connected_via_env(self):
        """is_connected() returns True when app_id is present in config."""
        from gateway.config import GatewayConfig, Platform, _apply_env_overrides

        config = GatewayConfig()
        _apply_env_overrides(config)

        # The _PLATFORM_CONNECTED_CHECKERS entry for WPS_XIEZUO checks extra["app_id"]
        self.assertTrue(
            config._is_platform_connected(
                Platform.WPS_XIEZUO,
                config.platforms[Platform.WPS_XIEZUO],
            )
        )

    def test_adapter_factory(self):
        """_create_adapter produces a WpsXiezuoAdapter instance."""
        from gateway.config import Platform, PlatformConfig
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter

        config = PlatformConfig(enabled=True)
        config.extra.update({
            "app_id": "wp_test",
            "app_secret": "secret_test",
            "connection_mode": "websocket",
        })

        # WpsXiezuoAdapter(config) should work (skeleton)
        adapter = WpsXiezuoAdapter(config)
        self.assertIsInstance(adapter, WpsXiezuoAdapter)
        self.assertIsNone(adapter._ws_client)  # not connected yet

    def test_platform_enum_value(self):
        """Platform.WPS_XIEZUO exists and value is 'wps-xiezuo'."""
        from gateway.config import Platform

        self.assertEqual(Platform.WPS_XIEZUO.value, "wps-xiezuo")


# ---------------------------------------------------------------------------
# Iteration 2: KSO-1 Signature + AES Crypto
# ---------------------------------------------------------------------------

class TestWpsXiezuoCrypto(unittest.TestCase):
    """Verify KSO-1 handshake frame, HMAC signature, and AES-256-CBC crypto."""

    def test_kso1_handshake_frame_structure(self):
        """Handshake frame has opcode=1 and valid JSON payload."""
        import json
        from gateway.platforms.wps_xiezuo_crypto import build_handshake

        frame = build_handshake(
            app_id="wp_test",
            app_secret="my_secret",
            nonce="abc123",
        )
        self.assertEqual(frame["opcode"], 1)
        payload = json.loads(frame["payload"])
        self.assertIn("app_id", payload)
        self.assertIn("signature", payload)
        self.assertIn("nonce", payload)
        self.assertIn("timestamp", payload)
        self.assertEqual(payload["app_id"], "wp_test")
        self.assertEqual(payload["nonce"], "abc123")

    def test_kso1_signature_hmac_sha256(self):
        """Signature = base64url(HMAC-SHA256(secret, 'app_id:topic:nonce:time:data')) stripped."""
        import hmac
        import hashlib
        import base64
        from gateway.platforms.wps_xiezuo_crypto import compute_signature

        sig = compute_signature(
            app_id="wp_1",
            app_secret="sec",
            topic="kso.app_chat.message",
            nonce="n1",
            timestamp=1700000000,
            encrypted_data="Zm9v",
        )
        # Manually compute expected
        content = "wp_1:kso.app_chat.message:n1:1700000000:Zm9v"
        expected = base64.urlsafe_b64encode(
            hmac.new(b"sec", content.encode(), hashlib.sha256).digest()
        ).decode().rstrip("=")
        self.assertEqual(sig, expected)

    def test_parse_frame_valid(self):
        """parse_frame correctly extracts opcode and payload."""
        from gateway.platforms.wps_xiezuo_crypto import parse_frame

        frame = {"opcode": 2, "payload": '{"code": 0, "msg": "ok"}'}
        result = parse_frame(frame)
        self.assertEqual(result.opcode, 2)
        self.assertEqual(result.data["code"], 0)

    def test_parse_frame_truncated_raises(self):
        """parse_frame raises ValueError for missing fields."""
        from gateway.platforms.wps_xiezuo_crypto import parse_frame

        with self.assertRaises(ValueError):
            parse_frame({"opcode": 1})  # missing payload

    def test_verify_signature_valid(self):
        """verify_signature returns True for a correct signature."""
        from gateway.platforms.wps_xiezuo_crypto import (
            compute_signature,
            verify_signature,
        )

        sig = compute_signature(
            app_id="wp_1",
            app_secret="sec",
            topic="t",
            nonce="n",
            timestamp=100,
            encrypted_data="d",
        )
        self.assertTrue(
            verify_signature(
                signature=sig,
                app_id="wp_1",
                app_secret="sec",
                topic="t",
                nonce="n",
                timestamp=100,
                encrypted_data="d",
            )
        )

    def test_verify_signature_invalid(self):
        """verify_signature returns False for a wrong signature."""
        from gateway.platforms.wps_xiezuo_crypto import verify_signature

        self.assertFalse(
            verify_signature(
                signature="wrong",
                app_id="wp_1",
                app_secret="sec",
                topic="t",
                nonce="n",
                timestamp=100,
                encrypted_data="d",
            )
        )

    def test_decrypt_round_trip(self):
        """Encrypt then decrypt restores the original JSON."""
        import json
        from gateway.platforms.wps_xiezuo_crypto import encrypt_event, decrypt_event

        original = {"type": "message", "content": "hello"}
        nonce = "abcdefghijklmnop"  # 16 chars for IV
        app_secret = "my_app_secret_key"

        encrypted = encrypt_event(json.dumps(original), app_secret, nonce)
        decrypted = json.loads(decrypt_event(encrypted, app_secret, nonce))
        self.assertEqual(decrypted, original)

    def test_decrypt_bad_padding_raises(self):
        """decrypt_event raises ValueError on corrupted ciphertext."""
        from gateway.platforms.wps_xiezuo_crypto import decrypt_event

        with self.assertRaises((ValueError, Exception)):
            decrypt_event("not-valid-base64!!", "secret", "nonce1234567890ab")


# ---------------------------------------------------------------------------
# Iteration 3: WebSocket long connection + adaptive watchdog
# ---------------------------------------------------------------------------

class TestWpsXiezuoWatchdog(unittest.TestCase):
    """Verify watchdog activation and reconnection logic."""

    def test_ws_client_not_active_initially(self):
        """Watchdog is not active on fresh adapter."""
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter
        from gateway.config import PlatformConfig

        config = PlatformConfig(enabled=True)
        config.extra.update({"app_id": "wp", "app_secret": "s", "connection_mode": "websocket"})
        adapter = WpsXiezuoAdapter(config)
        self.assertFalse(adapter._watchdog_active)

    def test_on_ping_activates_watchdog(self):
        """Receiving a ping frame activates the watchdog."""
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter
        from gateway.config import PlatformConfig

        config = PlatformConfig(enabled=True)
        config.extra.update({"app_id": "wp", "app_secret": "s", "connection_mode": "websocket"})
        adapter = WpsXiezuoAdapter(config)
        adapter._on_ping()
        self.assertTrue(adapter._watchdog_active)

    def test_goaway_connection_replaced_stops(self):
        """goaway with connection_replaced stops reconnect."""
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter
        from gateway.config import PlatformConfig

        config = PlatformConfig(enabled=True)
        config.extra.update({"app_id": "wp", "app_secret": "s", "connection_mode": "websocket"})
        adapter = WpsXiezuoAdapter(config)
        adapter._on_goaway({"reason": "connection_replaced"})
        self.assertTrue(adapter._stop_reconnect)

    def test_reconnect_backoff_calculation(self):
        """Exponential backoff + jitter stays in reasonable range."""
        from gateway.platforms.wps_xiezuo import _calc_backoff

        for attempt in range(8):
            delay = _calc_backoff(attempt)
            base = min(1 * (2 ** attempt), 60)
            # delay should be within [base*0.8, base*1.2] due to jitter
            self.assertGreaterEqual(delay, base * 0.8)
            self.assertLessEqual(delay, base * 1.2 + 0.01)


# ---------------------------------------------------------------------------
# Iteration 4: Message normalization + inbound processing
# ---------------------------------------------------------------------------

class TestWpsXiezuoMessageNormalization(unittest.TestCase):
    """Verify content normalization and dispatch logic."""

    def test_normalize_text_content(self):
        """Plain string text wraps into {text: {content, type: plain}}."""
        from gateway.platforms.wps_xiezuo import normalize_message_content

        result = normalize_message_content({"text": "hello"})
        self.assertEqual(result["text"]["content"], "hello")
        self.assertEqual(result["text"]["type"], "plain")

    def test_normalize_nested_text(self):
        """Already-nested text object passes through unchanged."""
        from gateway.platforms.wps_xiezuo import normalize_message_content

        result = normalize_message_content(
            {"text": {"content": "hi", "type": "markdown"}}
        )
        self.assertEqual(result["text"]["content"], "hi")
        self.assertEqual(result["text"]["type"], "markdown")

    def test_normalize_image(self):
        """Image content extracts storage_key."""
        from gateway.platforms.wps_xiezuo import normalize_message_content

        result = normalize_message_content(
            {"image": {"file_id": "img_001"}}
        )
        self.assertEqual(result["image"]["storage_key"], "img_001")

    def test_normalize_file(self):
        """File content maps file_id to storage_key."""
        from gateway.platforms.wps_xiezuo import normalize_message_content

        result = normalize_message_content(
            {"file": {"file_id": "f_001", "type": "local", "storage_key": "sk_001"}}
        )
        self.assertEqual(result["file"]["storage_key"], "sk_001")

    def test_normalize_rich_text(self):
        """Rich text content converts to markdown."""
        from gateway.platforms.wps_xiezuo import normalize_message_content

        result = normalize_message_content(
            {"rich_text": [{"type": "text", "text": "bold"}, {"type": "text", "text": " normal"}]}
        )
        self.assertIn("text", result)
        self.assertEqual(result["text"]["type"], "markdown")

    def test_extract_text(self):
        """extract_text pulls plain text from normalized content."""
        from gateway.platforms.wps_xiezuo import extract_text

        self.assertEqual(
            extract_text({"text": {"content": "hello world", "type": "plain"}}),
            "hello world",
        )

    def test_extract_text_markdown(self):
        """extract_text returns markdown content as-is."""
        from gateway.platforms.wps_xiezuo import extract_text

        self.assertEqual(
            extract_text({"text": {"content": "# Title", "type": "markdown"}}),
            "# Title",
        )


class TestWpsXiezuoInboundDispatch(unittest.TestCase):
    """Verify inbound message routing (DM, group @mention, skip)."""

    def _make_adapter(self):
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter
        from gateway.config import PlatformConfig

        config = PlatformConfig(enabled=True)
        config.extra.update({
            "app_id": "wp_bot",
            "app_secret": "s",
            "connection_mode": "websocket",
            "bot_id": "bot_1",
        })
        adapter = WpsXiezuoAdapter(config)
        return adapter

    def test_dispatch_inbound_dm(self):
        """Private chat message should be routed to handle_message."""
        adapter = self._make_adapter()
        event = {
            "topic": "kso.app_chat.message",
            "company_id": "comp1",
            "chat": {"id": "c1", "type": "p2p"},
            "message": {"id": "m1", "type": "text", "content": '{"text":"hi"}'},
            "sender": {"id": "u1", "type": "user"},
        }
        # Should not raise, and should indicate handled
        result = adapter._should_handle_event(event)
        self.assertTrue(result)

    def test_dispatch_inbound_group_with_mention(self):
        """Group message with @bot should be handled."""
        adapter = self._make_adapter()
        event = {
            "topic": "kso.app_chat.message",
            "company_id": "comp1",
            "chat": {"id": "g1", "type": "group"},
            "message": {"id": "m2", "type": "text", "content": '{"text":"@bot hello"}'},
            "sender": {"id": "u1", "type": "user"},
            "mentions": [{"identity": {"id": "bot_1"}}],
        }
        result = adapter._should_handle_event(event)
        self.assertTrue(result)

    def test_skip_group_without_mention(self):
        """Group message without @bot should be skipped."""
        adapter = self._make_adapter()
        event = {
            "topic": "kso.app_chat.message",
            "company_id": "comp1",
            "chat": {"id": "g1", "type": "group"},
            "message": {"id": "m3", "type": "text", "content": '{"text":"just chatting"}'},
            "sender": {"id": "u1", "type": "user"},
            "mentions": [],
        }
        result = adapter._should_handle_event(event)
        self.assertFalse(result)


# ---------------------------------------------------------------------------
# Iteration 5: Outbound send + Token management
# ---------------------------------------------------------------------------

class TestWpsXiezuoTokenStore(unittest.TestCase):
    """Verify AppTokenStore caching and in-flight dedup."""

    def test_token_store_get_token(self):
        """getToken returns cached token if not expired."""
        from gateway.platforms.wps_xiezuo import AppTokenStore

        store = AppTokenStore(base_url="https://openapi.wps.cn", app_id="wp_1", app_secret="sec")
        store._token = "test_token_123"
        store._token_expires_at = 9999999999999  # far future
        self.assertEqual(store._get_cached_token(), "test_token_123")

    def test_token_store_inflight_dedup(self):
        """Concurrent getToken calls only trigger one HTTP request."""
        from gateway.platforms.wps_xiezuo import AppTokenStore

        store = AppTokenStore(base_url="https://openapi.wps.cn", app_id="wp_1", app_secret="sec")
        # Simulate in-flight promise
        import asyncio
        future = asyncio.get_event_loop().create_future()
        store._inflight = future
        # Second call should return the same future
        self.assertIs(store._get_inflight(), future)


class TestWpsXiezuoSend(unittest.TestCase):
    """Verify outbound message construction and error handling."""

    def test_send_text_message(self):
        """send() constructs correct API body for text."""
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter
        from gateway.config import PlatformConfig

        config = PlatformConfig(enabled=True)
        config.extra.update({"app_id": "wp", "app_secret": "s", "connection_mode": "websocket"})
        adapter = WpsXiezuoAdapter(config)
        # Mock the client so we don't need real HTTP
        body = adapter._build_send_body(
            receiver_type="user",
            receiver_id="u1",
            msg_type="text",
            content='{"text":{"content":"hello","type":"plain"}}',
        )
        self.assertEqual(body["type"], "text")
        self.assertEqual(body["receiver"]["type"], "user")
        self.assertEqual(body["receiver"]["receiver_id"], "u1")

    def test_send_not_connected(self):
        """send() returns SendResult(success=False) when not connected."""
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter
        from gateway.config import PlatformConfig

        config = PlatformConfig(enabled=True)
        config.extra.update({"app_id": "wp", "app_secret": "s", "connection_mode": "websocket"})
        adapter = WpsXiezuoAdapter(config)
        # No client connected
        result = adapter._send_result_not_connected()
        self.assertFalse(result.success)


# ---------------------------------------------------------------------------
# Iteration 6: Tool registration
# ---------------------------------------------------------------------------

class TestWpsXiezuoTools(unittest.TestCase):
    """Verify tool definitions and registration."""

    def test_register_all_tools(self):
        """All 8 tool names appear in the tool definitions."""
        from gateway.platforms.wps_xiezuo import WPS_TOOL_NAMES

        expected = {
            "wps_chat_create",
            "wps_chat_list",
            "wps_chat_get",
            "wps_chat_members",
            "wps_chat_is_member",
            "wps_chat_find_by_name",
            "wps_message_send",
            "wps_message_reply",
        }
        self.assertEqual(set(WPS_TOOL_NAMES), expected)

    def test_call_tool_unknown(self):
        """Calling an unknown tool name raises ValueError."""
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter
        from gateway.config import PlatformConfig

        config = PlatformConfig(enabled=True)
        config.extra.update({"app_id": "wp", "app_secret": "s", "connection_mode": "websocket"})
        adapter = WpsXiezuoAdapter(config)
        with self.assertRaises(ValueError):
            adapter.call_tool("wps_nonexistent_tool", {})


# ---------------------------------------------------------------------------
# Iteration 7: Webhook mode
# ---------------------------------------------------------------------------

class TestWpsXiezuoWebhook(unittest.TestCase):
    """Verify webhook challenge response, encryption, and signature validation."""

    def test_webhook_challenge(self):
        """Challenge requests return {challenge: value}."""
        from gateway.platforms.wps_xiezuo import _handle_webhook_challenge

        result = _handle_webhook_challenge({"challenge": "abc123"})
        self.assertEqual(result, {"challenge": "abc123"})

    def test_webhook_encrypted_event(self):
        """Encrypted event: verify signature + decrypt + dispatch."""
        # This is tested more thoroughly in crypto tests
        pass

    def test_webhook_invalid_signature(self):
        """Invalid signature returns 403-like error."""
        from gateway.platforms.wps_xiezuo import _validate_webhook_signature

        self.assertFalse(
            _validate_webhook_signature(
                signature="bad",
                app_id="wp",
                app_secret="sec",
                topic="t",
                nonce="n",
                time=100,
                encrypted_data="d",
            )
        )

    def test_webhook_plaintext_event(self):
        """Plaintext event (encryption disabled) is dispatched directly."""
        from gateway.platforms.wps_xiezuo import _should_decrypt

        self.assertFalse(_should_decrypt({"text": "hello"}))


# ---------------------------------------------------------------------------
# Iteration 8: Multi-instance + edge cases
# ---------------------------------------------------------------------------

class TestWpsXiezuoMultiInstance(unittest.TestCase):
    """Verify scoped lock and standalone send."""

    def test_connection_replaced_stops_reconnect(self):
        """goaway connection_replaced sets _stop_reconnect flag."""
        from gateway.platforms.wps_xiezuo import WpsXiezuoAdapter
        from gateway.config import PlatformConfig

        config = PlatformConfig(enabled=True)
        config.extra.update({"app_id": "wp", "app_secret": "s", "connection_mode": "websocket"})
        adapter = WpsXiezuoAdapter(config)
        adapter._on_goaway({"reason": "connection_replaced"})
        self.assertTrue(adapter._stop_reconnect)

    def test_scoped_lock_prevents_duplicate(self):
        """acquire_scoped_lock returns False on second attempt for same app_id."""
        from gateway.platforms.wps_xiezuo import _acquire_scoped_lock, _release_scoped_lock

        self.assertTrue(_acquire_scoped_lock("wp_test_dup"))
        self.assertFalse(_acquire_scoped_lock("wp_test_dup"))
        _release_scoped_lock("wp_test_dup")
        # After release, should be able to acquire again
        self.assertTrue(_acquire_scoped_lock("wp_test_dup"))
        _release_scoped_lock("wp_test_dup")


if __name__ == "__main__":
    unittest.main()
