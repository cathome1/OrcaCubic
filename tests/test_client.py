"""Unit tests for OrcaCubic client, auth, config, and OrcaSlicer plugin."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from orcacubic.auth import (
    AC_APP_ID,
    AC_APP_SECRET,
    AC_APP_VERSION_WEB,
    AnycubicAuth,
    AnycubicAuthError,
    AnycubicTokenExpiredError,
    AnycubicUploadError,
)
from orcacubic.camera import build_kvs_presigned_wss_url
from orcacubic.client import AnycubicCloudClient
from orcacubic.gcode_adapter import adapt_gcode_text
from orcacubic.config import (
    OrcaCubicConfig,
    load_config,
    mask_token,
    save_config,
    try_read_slicer_next_token,
)


class _FakeHTTPResponse:
    def __init__(self, payload: dict | str, status: int = 200) -> None:
        self._body = (
            json.dumps(payload).encode("utf-8")
            if isinstance(payload, dict)
            else payload.encode("utf-8")
        )
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class TestAuthAndConfig(unittest.TestCase):
    def test_signature_matches_expected_md5(self) -> None:
        auth = AnycubicAuth(token="test-token-1234567890")
        headers = auth.build_headers(timestamp_ms=1700000000000, nonce="fixed-nonce")
        expected_input = (
            f"{AC_APP_ID}1700000000000{AC_APP_VERSION_WEB}"
            f"{AC_APP_SECRET}fixed-nonce{AC_APP_ID}"
        )
        expected_sig = hashlib.md5(expected_input.encode("utf-8")).hexdigest()
        self.assertEqual(headers["Xx-Signature"], expected_sig)
        self.assertEqual(headers["XX-Token"], "test-token-1234567890")
        self.assertEqual(headers["Xx-Nonce"], "fixed-nonce")

    def test_missing_token_raises(self) -> None:
        auth = AnycubicAuth(token="")
        with self.assertRaises(AnycubicAuthError):
            auth.build_headers(with_token=True)

    def test_save_and_load_config_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = OrcaCubicConfig(
                token="secret_token_abcdef1234",
                printer_id=42,
                printer_name="Kobra 2 Pro",
                default_mode="upload_only",
            )
            save_config(cfg, path=cfg_path)
            mode = stat.S_IMODE(cfg_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ANYCUBIC_TOKEN", None)
                loaded = load_config(path=cfg_path)
            self.assertEqual(loaded.token, "secret_token_abcdef1234")
            self.assertEqual(loaded.printer_id, 42)
            self.assertEqual(loaded.default_mode, "upload_only")
            self.assertEqual(mask_token(loaded.token), "secr…1234")

    def test_encrypted_slicer_next_conf_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "AnycubicSlicerNext.conf"
            conf.write_text(
                json.dumps({"anycubic_cloud": {"l1qde7GcMLvhaKcXOcWRLA==": "encrypted"}}),
                encoding="utf-8",
            )
            token, msg = try_read_slicer_next_token(conf)
            self.assertIsNone(token)
            self.assertIn("encrypts", msg)


class TestAnycubicClient(unittest.TestCase):
    def test_get_printers_normalization(self) -> None:
        client = AnycubicCloudClient(token="tok_12345678901234567890")
        fake_resp = _FakeHTTPResponse(
            {
                "code": 1,
                "data": [
                    {
                        "id": 101,
                        "name": "My Kobra 2 Pro",
                        "machine_name": "Anycubic Kobra 2 Pro",
                        "device_status": 1,
                        "is_printing": 1,
                    },
                    {
                        "id": 102,
                        "name": "Busy Printer",
                        "machine_name": "Kobra 2 Pro",
                        "device_status": 1,
                        "is_printing": 2,
                        "project": {"progress": 67, "gcode_name": "benchy.gcode"},
                    },
                ],
            }
        )
        with mock.patch("urllib.request.urlopen", return_value=fake_resp):
            printers = client.get_printers()

        self.assertEqual(len(printers), 2)
        self.assertEqual(printers[0].status, "idle")
        self.assertTrue(printers[0].online)
        self.assertEqual(printers[1].status, "printing")
        self.assertEqual(printers[1].progress, 67)
        self.assertEqual(printers[1].current_file, "benchy.gcode")

    def test_printer_img_url_and_type_function_ids(self) -> None:
        client = AnycubicCloudClient(token="tok_12345678901234567890")

        def fake_urlopen(req, timeout=30, context=None):
            url = req.full_url
            if "/work/printer/getPrinters" in url:
                return _FakeHTTPResponse(
                    {
                        "code": 1,
                        "data": [
                            {
                                "id": 201,
                                "name": "Kobra S1",
                                "machine_name": "Anycubic Kobra S1",
                                "device_status": 1,
                                "is_printing": 1,
                                "img": "https://cdn.anycubic.com/printers/kobra-s1.png",
                                "type_function_ids": [1, "2", 9, None, "bad", True],
                            }
                        ],
                    }
                )
            if "/v2/printer/info" in url:
                return _FakeHTTPResponse(
                    {
                        "code": 1,
                        "data": {
                            "id": 201,
                            "name": "Kobra S1",
                            "device_status": 1,
                            "is_printing": 1,
                            "curr_nozzle_temp": 25.0,
                        },
                    }
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            printers = client.get_printers_with_live_status()

        self.assertEqual(len(printers), 1)
        p = printers[0]
        self.assertEqual(p.img_url, "https://cdn.anycubic.com/printers/kobra-s1.png")
        self.assertEqual(p.type_function_ids, [1, 2, 9])
        as_dict = p.to_dict()
        self.assertEqual(as_dict["img_url"], "https://cdn.anycubic.com/printers/kobra-s1.png")
        self.assertEqual(as_dict["type_function_ids"], [1, 2, 9])

    def test_expired_token_error(self) -> None:
        client = AnycubicCloudClient(token="expired_token_1234567890")
        fake_resp = _FakeHTTPResponse({"code": 401, "msg": "token expired"})
        with mock.patch("urllib.request.urlopen", return_value=fake_resp):
            with self.assertRaises(AnycubicTokenExpiredError):
                client.get_user_info()

    def test_upload_and_start_print_sequence(self) -> None:
        client = AnycubicCloudClient(token="valid_token_1234567890")
        calls: list[tuple[str, str, dict | None]] = []

        def fake_urlopen(req, timeout=30, context=None):
            url = req.full_url
            method = req.get_method()
            body = None
            if method == "POST" and req.data:
                body = json.loads(req.data.decode("utf-8"))
            elif method == "PUT" and req.data:
                # Drain chunked reader to verify progress callbacks
                while req.data.read():
                    pass
            calls.append((method, url, body))

            if url.endswith("/v2/cloud_storage/lockStorageSpace"):
                return _FakeHTTPResponse(
                    {
                        "code": 1,
                        "data": {
                            "id": 999,
                            "preSignUrl": "https://s3.amazonaws.com/bucket/test.gcode?sig=1",
                        },
                    }
                )
            if url.startswith("https://s3.amazonaws.com/"):
                return _FakeHTTPResponse("", status=200)
            if url.endswith("/v2/profile/newUploadFile"):
                return _FakeHTTPResponse({"code": 1, "data": {"id": 5555}})
            if url.endswith("/work/operation/sendOrder"):
                return _FakeHTTPResponse({"code": 1, "data": {"status": "ok"}})
            raise AssertionError(f"Unexpected URL: {url}")

        progress_events: list[int] = []
        with tempfile.TemporaryDirectory() as tmp:
            gcode = Path(tmp) / "cube.gcode"
            gcode.write_text("G28\nG1 X10 Y10\n", encoding="utf-8")
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = client.upload_and_print(
                    printer_id=101,
                    file_path=gcode,
                    start_print=True,
                    progress_cb=lambda pct, msg: progress_events.append(pct),
                )

        self.assertEqual(res, {"file_id": 5555, "printer_id": 101, "started": True})
        self.assertEqual([c[0] for c in calls], ["POST", "PUT", "POST", "POST"])
        send_order_body = calls[3][2]
        assert send_order_body is not None
        self.assertEqual(send_order_body["order_id"], 1)
        self.assertEqual(send_order_body["printer_id"], 101)
        self.assertEqual(send_order_body["data"]["file_id"], 5555)
        self.assertEqual(send_order_body["data"]["filetype"], 0)
        self.assertIn(100, progress_events)

    def test_upload_failure_unlocks_storage_space(self) -> None:
        client = AnycubicCloudClient(token="valid_token_1234567890")
        seen_urls: list[str] = []

        def fake_urlopen(req, timeout=30, context=None):
            url = req.full_url
            seen_urls.append(url)
            if url.endswith("/v2/cloud_storage/lockStorageSpace"):
                return _FakeHTTPResponse(
                    {"code": 1, "data": {"id": 777, "preSignUrl": "https://s3.amazonaws.com/fail"}}
                )
            if url.startswith("https://s3.amazonaws.com/"):
                return _FakeHTTPResponse("error", status=500)
            if url.endswith("/v2/cloud_storage/unlockStorageSpace"):
                return _FakeHTTPResponse({"code": 1, "data": {}})
            raise AssertionError(f"Unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            gcode = Path(tmp) / "cube.gcode"
            gcode.write_text("G28\n", encoding="utf-8")
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                with self.assertRaises(AnycubicUploadError):
                    client.upload_gcode(gcode)

        self.assertTrue(any(u.endswith("/v2/cloud_storage/unlockStorageSpace") for u in seen_urls))

    def test_print_control_orders(self) -> None:
        client = AnycubicCloudClient(token="valid_token_1234567890")
        bodies: list[dict] = []

        def fake_urlopen(req, timeout=30, context=None):
            bodies.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.pause_print(287246, project_id=77)
            client.resume_print(287246, project_id=77)
            client.stop_print(287246, project_id=77)
            client.update_print_settings(287246, project_id=77, settings={"print_speed_mode": 3})

        self.assertEqual([b["order_id"] for b in bodies], [2, 3, 4, 6])
        self.assertEqual(bodies[3]["data"], {"settings": {"print_speed_mode": 3}})

    def test_gcode_adapter_adds_anycubic_blocks(self) -> None:
        sample = (
            "; HEADER_BLOCK_START\n"
            "; generated by OrcaSlicer 2.5.1 on 2026-11-21\n"
            "; total layer number: 15\n"
            "; max_z_height: 3.04\n"
            "; HEADER_BLOCK_END\n"
            "G28\n"
            "; CONFIG_BLOCK_START\n"
            "; filament_type = PLA\n"
            "; first_layer_bed_temperature = 60\n"
            "; CONFIG_BLOCK_END\n"
            "; filament used [mm] = 3873.40\n"
            "; total layers count = 15\n"
            "; estimated printing time (normal mode) = 22m 53s\n"
        )
        adapted = adapt_gcode_text(sample, model_name="CARDKICK2punto0_v3")
        self.assertIn("; generated by AnycubicSlicerNext 2.0.0.3", adapted)
        self.assertIn("; CONFIG_BLOCK_START = begin", adapted)
        self.assertIn("; AnycubicSlicer_config = begin", adapted)
        self.assertIn("; app_full_name = AnycubicSlicerNext", adapted)
        self.assertIn("; AnycubicSlicer_config = end", adapted)
        self.assertIn("; CONFIG_BLOCK_END = end", adapted)
        self.assertIn("; statistics = begin", adapted)
        self.assertIn("; used_filament = 3.87", adapted)
        self.assertIn("; print_time = 22m 53s", adapted)
        self.assertIn("; total_layers = 15", adapted)
        self.assertIn("G28\n", adapted)

    def test_cloud_files_list_delete_and_print(self) -> None:
        client = AnycubicCloudClient(token="valid_token_1234567890")
        calls: list[tuple[str, str]] = []

        def fake_urlopen(req, timeout=30, context=None):
            calls.append((req.get_method(), req.full_url))
            if req.full_url.endswith("/work/index/files"):
                return _FakeHTTPResponse(
                    {
                        "code": 1,
                        "data": [
                            {
                                "id": 5001,
                                "gcode_id": 9001,
                                "old_filename": "benchy.gcode",
                                "size": 2 * 1024 * 1024,
                                "time": "2026-11-21 16:00:00",
                            }
                        ],
                    }
                )
            if req.full_url.endswith("/work/operation/sendOrder"):
                body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(body["data"]["file_id"], 5001)
                self.assertEqual(body["data"]["is_delete_file"], 0)
                return _FakeHTTPResponse({"code": 1, "data": {"msgid": "ok"}})
            if req.full_url.endswith("/work/index/delFiles"):
                body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(body["idArr"], [5001])
                return _FakeHTTPResponse({"code": 1, "data": True})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            files = client.get_cloud_files()
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].name, "benchy.gcode")
            client.start_print_cloud_file(287246, file_id=5001, gcode_id=9001)
            self.assertTrue(client.delete_cloud_file(5001))

    def test_kvs_presigned_wss_url_format(self) -> None:
        url = build_kvs_presigned_wss_url(
            wss_endpoint="wss://v-12345.kinesisvideo.eu-central-1.amazonaws.com",
            channel_arn="arn:aws:kinesisvideo:eu-central-1:123456789012:channel/test/1",
            client_id="orcacubic-test",
            access_key="AKIATEST",
            secret_key="SECRETTEST",
            session_token="TOKENTEST",
            region="eu-central-1",
        )
        self.assertTrue(url.startswith("wss://v-12345.kinesisvideo.eu-central-1.amazonaws.com/?"))
        self.assertIn("X-Amz-Algorithm=AWS4-HMAC-SHA256", url)
        self.assertIn("X-Amz-ClientId=orcacubic-test", url)
        self.assertIn("X-Amz-Signature=", url)


class TestOrcaPluginRegistration(unittest.TestCase):
    def test_plugin_registers_capabilities_with_mock_orca(self) -> None:
        registered_caps: list[type] = []
        requested_perms: dict = {}

        mock_orca = types.ModuleType("orca")
        mock_orca.base = type("base", (), {})
        mock_orca.plugin = lambda cls: cls
        mock_orca.register_capability = lambda cls: registered_caps.append(cls)
        def _strict_request_permissions(
            fs_read=(),
            fs_readwrite=(),
            network_http=(),
            network_socket=(),
            process=(),
            threading=False,
            network=(),
        ):
            requested_perms.update(
                {
                    "fs_read": list(fs_read),
                    "fs_readwrite": list(fs_readwrite),
                    "network_http": list(network_http),
                    "network_socket": list(network_socket),
                    "process": list(process),
                    "threading": threading,
                    "network": list(network),
                }
            )

        mock_orca.request_permissions = _strict_request_permissions

        mock_pa = types.ModuleType("orca.printer_agent")

        class _AgentInfo:
            def __init__(self, id="", name="", version="", description=""):
                self.id = id
                self.name = name
                self.version = version
                self.description = description

        mock_pa.AgentInfo = _AgentInfo
        mock_pa.PrinterAgentBase = type("PrinterAgentBase", (), {})
        mock_orca.printer_agent = mock_pa

        mock_pages = types.ModuleType("orca.pages")

        class _PagesBase:
            def __init__(self) -> None:
                self.posted: list = []

            def post_message(self, data) -> None:
                self.posted.append(data)

        mock_pages.PagesPluginCapabilityBase = _PagesBase
        mock_orca.pages = mock_pages

        plugin_path = Path(__file__).resolve().parent.parent / "plugin" / "orcacubic_plugin.py"
        with mock.patch.dict(
            sys.modules,
            {
                "orca": mock_orca,
                "orca.printer_agent": mock_pa,
                "orca.pages": mock_pages,
            },
        ):
            spec = importlib.util.spec_from_file_location("orcacubic_plugin_test", plugin_path)
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            pkg = mod.OrcaCubicPlugin()
            pkg.register_capabilities()

            self.assertEqual(len(registered_caps), 2)
            self.assertIn("https://cloud-universe.anycubic.com", requested_perms["network_http"])
            self.assertTrue(requested_perms["threading"])

            agent = mod.AnycubicPrinterAgent()
            info = agent.get_agent_info()
            self.assertEqual(info.id, "anycubic_cloud")
            self.assertEqual(info.name, "Anycubic Cloud")

            page = mod.AnycubicCloudPage()
            html_ui = page.get_ui()
            self.assertIn("OrcaCubic", html_ui)
            page._emit_state()
            self.assertEqual(page.posted[-1]["type"], "state")
            self.assertIn("has_login_helper", page.posted[-1])

            # Verify loopback Secure Context server serves _PAGE_HTML only on exact host+capability path
            import http.client
            import re
            import shutil
            import subprocess
            import urllib.parse

            url_m = re.search(r"http://127\.0\.0\.1:(\d+)(/[^\"]+)", html_ui)
            self.assertIsNotNone(url_m, "get_ui() should redirect to 127.0.0.1 Secure Context")
            lb_port = int(url_m.group(1))
            lb_path = url_m.group(2)
            try:
                conn = http.client.HTTPConnection("127.0.0.1", lb_port, timeout=3)
                conn.request("GET", lb_path, headers={"Host": f"127.0.0.1:{lb_port}"})
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Referrer-Policy"), "no-referrer")
                self.assertIn("no-store", resp.getheader("Cache-Control") or "")
                self.assertIn("OrcaCubic", body)
                conn.close()

                # Wrong path -> 404
                conn2 = http.client.HTTPConnection("127.0.0.1", lb_port, timeout=3)
                conn2.request("GET", "/wrong", headers={"Host": f"127.0.0.1:{lb_port}"})
                self.assertEqual(conn2.getresponse().status, 404)
                conn2.close()

                # Unexpected Host -> 404
                conn3 = http.client.HTTPConnection("127.0.0.1", lb_port, timeout=3)
                conn3.request("GET", lb_path, headers={"Host": "evil.example"})
                self.assertEqual(conn3.getresponse().status, 404)
                conn3.close()
            finally:
                if mod._UI_LOOPBACK_SERVER is not None:
                    mod._UI_LOOPBACK_SERVER.shutdown()
                    mod._UI_LOOPBACK_SERVER.server_close()

            # Verify embedded JS in _PAGE_HTML has zero syntax errors when jsc or node is available
            m = re.search(r"<script>(.*?)</script>", mod._PAGE_HTML, re.S)
            self.assertIsNotNone(m)
            js_code = m.group(1)
            jsc = "/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc"
            node = shutil.which("node")
            if Path(jsc).is_file():
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                    tf.write("new Function(" + json.dumps(js_code) + ");\n")
                    tmp_js = tf.name
                try:
                    proc = subprocess.run([jsc, tmp_js], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                finally:
                    Path(tmp_js).unlink(missing_ok=True)
            elif node:
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                    tf.write(js_code)
                    tmp_js = tf.name
                try:
                    proc = subprocess.run([node, "--check", tmp_js], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                finally:
                    Path(tmp_js).unlink(missing_ok=True)


class TestLoginHelperCDP(unittest.TestCase):
    def test_cdp_eval_js_roundtrip(self) -> None:
        import base64
        import hashlib
        import socket
        import threading

        from orcacubic.login_helper import _WS_GUID, _cdp_eval_js, _ws_recv_frame

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        captured_cmd: list[dict] = []

        def _serve() -> None:
            try:
                conn, _ = srv.accept()
                with conn:
                    req = b""
                    while b"\r\n\r\n" not in req:
                        req += conn.recv(4096)
                    ws_key = ""
                    for line in req.decode("ascii").splitlines():
                        if line.lower().startswith("sec-websocket-key:"):
                            ws_key = line.split(":", 1)[1].strip()
                    accept = base64.b64encode(
                        hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
                    ).decode("ascii")
                    conn.sendall(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode("ascii")
                    )
                    opcode, payload = _ws_recv_frame(conn)
                    assert opcode == 0x1
                    cmd = json.loads(payload.decode("utf-8"))
                    captured_cmd.append(cmd)
                    reply = json.dumps(
                        {
                            "id": cmd["id"],
                            "result": {"result": {"type": "string", "value": "tok_win_12345"}},
                        }
                    ).encode("utf-8")
                    # Unmasked server text frame
                    conn.sendall(bytes([0x81, len(reply)]) + reply)
            finally:
                srv.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        try:
            val = _cdp_eval_js(
                f"ws://127.0.0.1:{port}/devtools/page/TEST",
                "window.localStorage.getItem('XX-Token')",
                timeout=3.0,
            )
            self.assertEqual(val, "tok_win_12345")
            self.assertEqual(captured_cmd[0]["method"], "Runtime.evaluate")
        finally:
            t.join(timeout=2.0)


class TestMqttClient(unittest.TestCase):
    def test_mqtt_credentials_and_telemetry_parser(self) -> None:
        from orcacubic.mqtt_client import (
            _build_connect_packet,
            _build_subscribe_packet,
            build_mqtt_credentials,
            parse_mqtt_telemetry,
        )

        cid, uname, pwd = build_mqtt_credentials("test_jwt_token_123456", "user@example.com")
        self.assertTrue(cid.startswith("web_"))
        self.assertTrue(uname.startswith("user|web|user@example.com|"))
        self.assertGreater(len(pwd), 300)

        conn_pkt = _build_connect_packet(cid, uname, pwd)
        self.assertEqual(conn_pkt[0], 0x10)
        sub_pkt = _build_subscribe_packet(1, ["anycubic/anycubicCloud/v1/+/public/20021/abc/#"])
        self.assertEqual(sub_pkt[0], 0x82)

        patch = parse_mqtt_telemetry(
            {
                "type": "info",
                "action": "report",
                "state": "printing",
                "data": {
                    "temp": {
                        "curr_nozzle_temp": 220,
                        "target_nozzle_temp": 225,
                        "curr_hotbed_temp": 60,
                        "target_hotbed_temp": 70,
                    },
                    "progress": 42,
                    "curr_layer": 12,
                    "total_layers": 100,
                    "remain_time": 35,
                },
            }
        )
        self.assertEqual(patch["nozzle_temp"], 220.0)
        self.assertEqual(patch["target_nozzle_temp"], 225.0)
        self.assertEqual(patch["bed_temp"], 60.0)
        self.assertEqual(patch["target_bed_temp"], 70.0)
        self.assertEqual(patch["status"], "printing")
        self.assertEqual(patch["progress"], 42)
        self.assertEqual(patch["current_layer"], 12)
        self.assertEqual(patch["total_layers"], 100)
        self.assertEqual(patch["remaining_time_min"], 35)


class TestSSLContextAudit(unittest.TestCase):
    def test_build_ssl_context_emits_no_open_audit_events(self) -> None:
        import orcacubic.client as client_mod

        client_mod._CACHED_SSL_CONTEXT = None
        open_events: list = []

        def _hook(event: str, args: tuple) -> None:
            if event == "open":
                open_events.append(args[0])

        sys.addaudithook(_hook)
        ctx1 = client_mod.build_ssl_context()
        ctx2 = client_mod.build_ssl_context()

        self.assertIs(ctx1, ctx2)
        self.assertEqual(open_events, [])
        self.assertGreater(ctx1.cert_store_stats().get("x509_ca", 0), 0)

    def test_bundled_root_cas_load_into_bare_context_without_open(self) -> None:
        import ssl
        from orcacubic.ca_bundle import BUNDLED_ROOT_CAS_PEM

        open_events: list = []

        def _hook(event: str, args: tuple) -> None:
            if event == "open":
                open_events.append(args[0])

        sys.addaudithook(_hook)
        bare_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        bare_ctx.load_verify_locations(cadata=BUNDLED_ROOT_CAS_PEM)
        self.assertEqual(open_events, [])
        self.assertGreaterEqual(bare_ctx.cert_store_stats().get("x509_ca", 0), 2)

    def test_agora_camera_session_parsing_and_remote_disconnected(self) -> None:
        import http.client
        from orcacubic.auth import AnycubicError
        from orcacubic.camera import open_camera_session

        client = AnycubicCloudClient(token="tok_12345678901234567890")
        responses = [
            {"code": 1, "data": {"key": "printer-key-123"}},
            {
                "code": 1,
                "data": {
                    "shengwang": {
                        "appid": "app123",
                        "channel": "chan456",
                        "rtc_token": "rtc_tok_789",
                        "client_uid": 42,
                        "encryption_mode": "AES_256_GCM2",
                        "encryption_key": "secret-key",
                        "encryption_kdf_salt": "c2FsdA==",
                    },
                    "shengwang_device": {"uid": 99},
                },
            },
        ]
        with mock.patch.object(client, "_request_json", side_effect=responses):
            sess = open_camera_session(client, 12345)
        self.assertEqual(sess["protocol"], "agora")
        self.assertEqual(sess["app_id"], "app123")
        self.assertEqual(sess["channel"], "chan456")
        self.assertEqual(sess["token"], "rtc_tok_789")
        self.assertEqual(sess["uid"], 42)
        self.assertEqual(sess["device_uid"], 99)
        self.assertEqual(sess["encryption_mode"], "aes-256-gcm2")
        self.assertEqual(sess["encryption_key"], "secret-key")
        self.assertEqual(sess["encryption_kdf_salt"], "c2FsdA==")

        with mock.patch(
            "urllib.request.urlopen",
            side_effect=http.client.RemoteDisconnected("Remote end closed connection"),
        ):
            with self.assertRaises(AnycubicError) as ctx:
                client.get_printers()
        self.assertIn("interrupted", str(ctx.exception).lower())

    def test_gcode_adapter_multicolour_sparse_and_probe_fallback(self) -> None:
        from orcacubic.gcode_adapter import adapt_gcode_text

        # 1. Two-colour PLA (black & white, T1 then T0, summed usage)
        mc_gcode = (
            "; HEADER_BLOCK_START\n"
            "; generated by OrcaSlicer 2.5.3\n"
            "; HEADER_BLOCK_END\n"
            "T1\nG1 X10 Y10 E1.0\nT0\nG1 X20 Y20 E2.0\n"
            "; CONFIG_BLOCK_START\n"
            "; filament_colour = #000000;#FFFFFF\n"
            "; filament_type = PLA;PLA\n"
            "; CONFIG_BLOCK_END\n"
            "; filament used [mm] = 1935.47, 15358.78\n"
        )
        out = adapt_gcode_text(mc_gcode, model_name="two_color")
        self.assertIn("; used_filament = 17.29", out)
        self.assertIn(
            '[{"material_type":"PLA","paint_color":[0,0,0],"paint_index":0},'
            '{"material_type":"PLA","paint_color":[255,255,255],"paint_index":1}]',
            out,
        )

        # 2. Sparse slots (only T1 PETG blue & T3 ABS red used out of 4 configured slots)
        sparse_gcode = (
            "; HEADER_BLOCK_START\n; HEADER_BLOCK_END\n"
            "T1 ; comment\nG1 X5\nT3\n"
            "; filament_colour = #111111;#0000FF;#222222;#FF0000\n"
            "; filament_type = PLA;PETG;TPU;ABS\n"
            "; filament used [mm] = 0.0, 2500.0, 0.0, 1500.0\n"
        )
        out_sparse = adapt_gcode_text(sparse_gcode, model_name="sparse")
        self.assertIn("; used_filament = 4.00", out_sparse)
        self.assertIn(
            '[{"material_type":"PETG","paint_color":[0,0,255],"paint_index":1},'
            '{"material_type":"ABS","paint_color":[255,0,0],"paint_index":3}]',
            out_sparse,
        )

        # 3. Minimal verify_job.gcode probe without filament metadata -> safe fallback
        probe_out = adapt_gcode_text("G28\nM84\n", model_name="verify_job")
        self.assertIn("; used_filament = 1.00", probe_out)
        self.assertIn(
            '[{"material_type":"PLA","paint_color":[0,174,66],"paint_index":0}]',
            probe_out,
        )

    def test_mqtt_tempature_report_and_idle_temp_fan_orders(self) -> None:
        from orcacubic.mqtt_client import parse_mqtt_telemetry

        patch = parse_mqtt_telemetry(
            {
                "type": "tempature",
                "action": "auto",
                "state": "done",
                "data": {
                    "curr_nozzle_temp": 238,
                    "target_nozzle_temp": 240,
                    "curr_hotbed_temp": 75,
                    "target_hotbed_temp": 75,
                },
            }
        )
        self.assertEqual(patch["nozzle_temp"], 238.0)
        self.assertEqual(patch["target_nozzle_temp"], 240.0)
        self.assertEqual(patch["bed_temp"], 75.0)
        self.assertEqual(patch["target_bed_temp"], 75.0)
        self.assertNotIn("status", patch)

        client = AnycubicCloudClient(token="tok_12345678901234567890")
        sent: list[dict] = []

        def fake_urlopen(req, timeout=30, context=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.set_temperature(287246, target_nozzle_temp=215)
            client.set_temperature(287246, target_hotbed_temp=65)
            client.set_fan_speed(287246, fan_speed_pct=80)

        self.assertEqual(sent[0]["order_id"], "1216")
        self.assertNotIn("project_id", sent[0])
        self.assertEqual(sent[0]["data"], {"type": 0, "target_nozzle_temp": 215, "target_hotbed_temp": 0})
        self.assertEqual(sent[1]["order_id"], "1216")
        self.assertEqual(sent[1]["data"], {"type": 1, "target_nozzle_temp": 0, "target_hotbed_temp": 65})
        self.assertEqual(sent[2]["order_id"], "1221")
        self.assertNotIn("project_id", sent[2])
        self.assertEqual(sent[2]["data"], {"fan_speed_pct": 80})

    def test_printer_file_manager_orders_and_mqtt_parser(self):
        from orcacubic.mqtt_client import parse_mqtt_file_list

        parsed_udisk = parse_mqtt_file_list(
            {
                "type": "file",
                "action": "listUdisk",
                "state": "done",
                "data": {
                    "records": [
                        {"is_dir": True, "filename": "tools", "size": 32768, "timestamp": 1777712066000},
                        {"is_dir": False, "filename": "benchy.gcode", "size": 123456, "timestamp": 1796146862000},
                    ]
                },
            }
        )
        self.assertIsNotNone(parsed_udisk)
        self.assertEqual(parsed_udisk[0], "udisk")
        self.assertEqual(len(parsed_udisk[1]), 2)
        self.assertTrue(parsed_udisk[1][0]["is_dir"])
        self.assertEqual(parsed_udisk[1][1]["filename"], "benchy.gcode")

        parsed_local = parse_mqtt_file_list(
            {
                "type": "file",
                "action": "listLocal",
                "state": "done",
                "data": {"records": [{"is_dir": False, "filename": "plate1.gcode", "size": 999, "timestamp": 1000}]},
            }
        )
        self.assertEqual(parsed_local[0], "local")
        self.assertEqual(parsed_local[1][0]["filename"], "plate1.gcode")

        client = AnycubicCloudClient(token="tok_12345678901234567890")
        sent: list[dict] = []

        def fake_urlopen(req, timeout=30, context=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.request_printer_files(287246, source="udisk", path="/tools")
            client.request_printer_files(287246, source="local", path="/")
            client.delete_printer_file(287246, "a.gcode", source="udisk", path="/tools")
            client.delete_printer_file(287246, "b.gcode", source="local", path="/")
            client.start_print_printer_file(287246, "b.gcode", source="local", path="/")
            client.start_print_printer_file(287246, "a.gcode", source="udisk", path="/tools")

        self.assertEqual(sent[0]["order_id"], 101)
        self.assertEqual(sent[0]["data"], {"path": "/tools"})
        self.assertEqual(sent[1]["order_id"], 103)
        self.assertEqual(sent[2]["order_id"], 102)
        self.assertEqual(sent[2]["data"], {"filename": "a.gcode", "path": "/tools"})
        self.assertEqual(sent[3]["order_id"], 104)
        self.assertEqual(sent[4]["order_id"], 1)
        self.assertEqual(sent[4]["data"]["filetype"], 1)
        self.assertEqual(sent[5]["data"]["filetype"], 2)
        self.assertEqual(sent[5]["data"]["filepath"], "/tools")

    def test_multi_printer_fields_and_kobra2_pro_safety(self) -> None:
        from orcacubic.client import _normalize_printer

        # Kobra 2 Pro: unsensored chamber (0), no light func IDs, no ACE
        k2p = _normalize_printer(
            {
                "id": 1001,
                "name": "Kobra 2 Pro",
                "device_status": 1,
                "is_printing": 1,
                "type_function_ids": [2, 22],
                "curr_chamber_temp": 0,
                "target_chamber_temp": 0,
            }
        )
        self.assertIsNone(k2p.chamber_temp)
        self.assertIsNone(k2p.target_chamber_temp)
        self.assertIsNone(k2p.light_on)
        self.assertFalse(k2p.has_light)
        self.assertIsNone(k2p.aux_fan_pct)
        self.assertIsNone(k2p.chamber_fan_pct)

        # Kobra S1 Max: chamber temp > 0, box light (41), aux/box fans
        s1 = _normalize_printer(
            {
                "id": 1002,
                "name": "Kobra S1 Max",
                "device_status": 1,
                "is_printing": 1,
                "type_function_ids": [36, 37, 38, 39, 41, 2006],
                "curr_chamber_temp": 42.5,
                "target_chamber_temp": 50,
                "lights": [{"type": 2, "status": 1, "brightness": 100}],
                "aux_fan_speed_pct": 60,
                "box_fan_level": 40,
            }
        )
        self.assertEqual(s1.chamber_temp, 42.5)
        self.assertEqual(s1.target_chamber_temp, 50.0)
        self.assertTrue(s1.light_on)
        self.assertEqual(s1.light_type, 2)
        self.assertTrue(s1.has_light)
        self.assertEqual(s1.aux_fan_pct, 60)
        self.assertEqual(s1.chamber_fan_pct, 40)
        d = s1.to_dict()
        self.assertEqual(d["chamber_temp"], 42.5)
        self.assertEqual(d["target_chamber_temp"], 50.0)
        self.assertTrue(d["light_on"])
        self.assertEqual(d["light_type"], 2)
        self.assertTrue(d["has_light"])
        self.assertEqual(d["aux_fan_pct"], 60)
        self.assertEqual(d["chamber_fan_pct"], 40)

    def test_ace_drying_light_and_aux_chamber_fan_orders(self) -> None:
        client = AnycubicCloudClient(token="tok_12345678901234567890")
        sent: list[dict] = []

        def fake_urlopen(req, timeout=30, context=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.start_ace_drying(287246, temp=65, duration_min=240, box_id=0, model_id=40001)
            client.stop_ace_drying(287246, box_id=1)
            client.query_light(287246)
            client.set_light(287246, on=True, light_type=2)
            client.set_light(287246, on=False, light_type=2)
            client.set_aux_fan_speed(287246, 75)
            client.set_chamber_fan_speed(287246, 50)

        # ACE Pro model_id 40001 clamps 65 -> 55
        self.assertEqual(sent[0]["order_id"], 1207)
        self.assertEqual(sent[0]["project_id"], 0)
        self.assertEqual(
            sent[0]["data"]["multi_color_box"][0]["drying_status"],
            {"status": 1, "target_temp": 55, "duration": 240, "remain_time": None},
        )
        # Stop drying
        self.assertEqual(sent[1]["order_id"], 1207)
        self.assertEqual(sent[1]["data"]["multi_color_box"][0]["id"], 1)
        self.assertEqual(sent[1]["data"]["multi_color_box"][0]["drying_status"]["status"], 0)
        # Query light: string order_id, no project_id, no data
        self.assertEqual(sent[2], {"order_id": "1232", "printer_id": 287246})
        # Set light ON / OFF: string order_id, no project_id
        self.assertEqual(sent[3]["order_id"], "1233")
        self.assertNotIn("project_id", sent[3])
        self.assertEqual(sent[3]["data"], {"type": 2, "status": 1, "brightness": 100})
        self.assertEqual(sent[4]["data"], {"type": 2, "status": 0, "brightness": 0})
        # Aux & chamber fans: string order_id "1221", no project_id
        self.assertEqual(sent[5], {"order_id": "1221", "printer_id": 287246, "data": {"aux_fan_speed_pct": 75}})
        self.assertEqual(sent[6], {"order_id": "1221", "printer_id": 287246, "data": {"box_fan_level": 50}})

    def test_start_print_task_settings_and_ams_box_mapping(self) -> None:
        from orcacubic.client import build_ams_box_mapping

        paint_info = [
            {"paint_index": 0, "material_type": "PLA", "paint_color": [250, 10, 10]},
            {"paint_index": 1, "material_type": "PETG", "paint_color": [0, 0, 255]},
        ]
        mcb = [
            {
                "id": 0,
                "slots": [
                    {"index": 0, "type": "", "color": [0, 0, 0], "status": 0},
                    {"index": 1, "type": "PLA", "color": [255, 0, 0], "status": 5},
                    {"index": 2, "type": "PLA", "color": [0, 255, 0], "status": 5},
                ],
            },
            {
                "id": 1,
                "slots": [
                    {"index": 0, "type": "PETG", "color": [10, 10, 240], "status": 5},
                ],
            },
        ]
        mapping = build_ams_box_mapping(paint_info, mcb)
        self.assertEqual(len(mapping), 2)
        self.assertEqual(mapping[0]["paint_index"], 0)
        self.assertEqual(mapping[0]["ams_index"], 1)
        self.assertEqual(mapping[0]["ams_color"], [255, 0, 0])
        self.assertEqual(mapping[1]["paint_index"], 1)
        self.assertEqual(mapping[1]["ams_index"], 4)  # box_id=1 * 4 + slot 0
        self.assertEqual(build_ams_box_mapping(paint_info, []), [])

        client = AnycubicCloudClient(token="tok_12345678901234567890")
        sent: list[dict] = []

        def fake_urlopen(req, timeout=30, context=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.start_print(
                printer_id=287246,
                file_id=555,
                ams_box_mapping=mapping,
                task_settings={
                    "auto_leveling": True,
                    "ai_detect": True,
                    "flow_calibration": False,
                    "vibration_compensation": True,
                    "camera_timelapse": True,
                },
            )

        self.assertEqual(
            sent[0]["data"]["task_settings"],
            {
                "ai_detect": 1,
                "camera_timelapse": 1,
                "auto_leveling": 1,
                "vibration_compensation": 1,
                "flow_calibration": 0,
            },
        )
        self.assertEqual(sent[0]["ams_info"], {"use_ams": True, "ams_box_mapping": mapping})

    def test_config_persists_task_settings_and_ace_auto_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = OrcaCubicConfig(
                token="secret_token_abcdef1234",
                task_auto_leveling=True,
                task_ai_detect=True,
                task_flow_calibration=True,
                task_vibration_comp=True,
                task_camera_timelapse=True,
                ace_auto_map=False,
            )
            save_config(cfg, path=cfg_path)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ANYCUBIC_TOKEN", None)
                loaded = load_config(path=cfg_path)

            self.assertTrue(loaded.task_auto_leveling)
            self.assertTrue(loaded.task_ai_detect)
            self.assertTrue(loaded.task_flow_calibration)
            self.assertTrue(loaded.task_vibration_comp)
            self.assertTrue(loaded.task_camera_timelapse)
            self.assertFalse(loaded.ace_auto_map)
            san = loaded.sanitized_dict()
            self.assertTrue(san["task_auto_leveling"])
            self.assertTrue(san["task_ai_detect"])
            self.assertTrue(san["task_flow_calibration"])
            self.assertTrue(san["task_vibration_comp"])
            self.assertTrue(san["task_camera_timelapse"])
            self.assertFalse(san["ace_auto_map"])

    def test_print_history_preheat_sound_config_and_mqtt_layer_preservation(self) -> None:
        from orcacubic.mqtt_client import parse_mqtt_telemetry

        client = AnycubicCloudClient(token="tok_12345678901234567890")
        seen_urls: list[str] = []
        sent_bodies: list[dict] = []

        def fake_urlopen(req, timeout=30, context=None):
            seen_urls.append(req.full_url)
            if req.data:
                sent_bodies.append(json.loads(req.data.decode("utf-8")))
            if "/work/project/getProjects" in req.full_url:
                return _FakeHTTPResponse(
                    {
                        "code": 1,
                        "data": [
                            {
                                "id": 9001,
                                "printer_id": 287246,
                                "printer_name": "Kobra 2 Pro",
                                "gcode_name": "benchy",
                                "print_status": 2,
                                "progress": 100,
                                "print_time": 42,
                                "material": "12.5g",
                                "create_time": 1700000000,
                                "file_id": 5001,
                                "gcode_id": 8001,
                                "img": "https://cdn.anycubic.com/thumb.png",
                            },
                            {
                                "id": 9002,
                                "printer_id": 287246,
                                "printer_name": "Kobra 2 Pro",
                                "gcode_name": "failed_part.gcode",
                                "print_status": 4,
                                "progress": 15,
                                "start_time": 1700000000,
                                "end_time": 1700000600,
                                "material_used": "3.1g",
                            },
                        ],
                    }
                )
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            history = client.get_print_history(limit=20, printer_id=287246)
            client.preheat_printer(287246, nozzle_temp=350, bed_temp=150)
            client.preheat_printer(287246, nozzle_temp=210, bed_temp=60, active_project_id=77)

        self.assertIn("limit=20", seen_urls[0])
        self.assertIn("printer_id=287246", seen_urls[0])
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["project_id"], 9001)
        self.assertEqual(history[0]["gcode_name"], "benchy.gcode")
        self.assertEqual(history[0]["status"], "finished")
        self.assertEqual(history[0]["print_time_min"], 42)
        self.assertEqual(history[0]["material_used"], "12.5g")
        self.assertEqual(history[0]["file_id"], 5001)
        self.assertEqual(history[0]["gcode_id"], 8001)
        self.assertEqual(history[0]["img_url"], "https://cdn.anycubic.com/thumb.png")
        self.assertRegex(history[0]["created_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        self.assertEqual(history[1]["status"], "failed")
        self.assertEqual(history[1]["print_time_min"], 10)

        # Idle preheat: clamped to 300/120, order_id="1216", type=2, no project_id
        self.assertEqual(sent_bodies[0]["order_id"], "1216")
        self.assertNotIn("project_id", sent_bodies[0])
        self.assertEqual(
            sent_bodies[0]["data"],
            {"type": 2, "target_nozzle_temp": 300, "target_hotbed_temp": 120},
        )
        # Active job preheat: order_id=6 with project_id=77
        self.assertEqual(sent_bodies[1]["order_id"], 6)
        self.assertEqual(sent_bodies[1]["project_id"], 77)
        self.assertEqual(
            sent_bodies[1]["data"],
            {"settings": {"target_nozzle_temp": 210, "target_hotbed_temp": 60}},
        )

        # sound_on_finish config persistence
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            default_cfg = load_config(path=cfg_path)
            self.assertTrue(default_cfg.sound_on_finish)
            default_cfg.sound_on_finish = False
            save_config(default_cfg, path=cfg_path)
            reloaded = load_config(path=cfg_path)
            self.assertFalse(reloaded.sound_on_finish)
            self.assertFalse(reloaded.sanitized_dict()["sound_on_finish"])

        # MQTT non-zero current_layer preservation during printing
        patch_zero = parse_mqtt_telemetry(
            {
                "type": "info",
                "state": "printing",
                "data": {"curr_layer": 0, "total_layers": 0, "progress": 50},
            }
        )
        self.assertEqual(patch_zero["status"], "printing")
        self.assertNotIn("current_layer", patch_zero)
        self.assertNotIn("total_layers", patch_zero)
        patch_nonzero = parse_mqtt_telemetry(
            {
                "type": "info",
                "state": "printing",
                "data": {"curr_layer": 14, "total_layers": 120},
            }
        )
        self.assertEqual(patch_nonzero["current_layer"], 14)
        self.assertEqual(patch_nonzero["total_layers"], 120)

    def test_v130_config_preheat_maintenance_and_masked_notifications(self) -> None:
        import orcacubic

        self.assertEqual(orcacubic.__version__, "1.4.5")
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = OrcaCubicConfig(
                token="secret_token_abcdef1234",
                preheat_presets=[
                    {"name": "  A_Very_Long_Preset_Name_12345  ", "nozzle": 400, "bed": 150},
                    {"name": "", "nozzle": 200, "bed": 60},  # dropped
                    {"name": "TPU", "nozzle": -5, "bed": -10},
                ],
                maintenance_items=[
                    {"id": "lubricate", "name": "Axis Lubrication", "interval_h": 0, "last_reset_h": -5.0},
                    {"id": "custom_1", "name": "Belt Tension", "interval_h": 200, "last_reset_h": 42.5},
                ],
                notify_telegram_token="123456:ABC-SECRET-TELEGRAM-TOKEN",
                notify_telegram_chat_id="987654321",
                notify_discord_webhook="https://discord.com/api/webhooks/111/SUPERSECRETWEBHOOK",
                notify_browser=True,
                notify_on_finish=True,
                notify_on_pause=False,
                notify_on_error=True,
            )
            save_config(cfg, path=cfg_path)
            loaded = load_config(path=cfg_path)

            self.assertEqual(len(loaded.preheat_presets), 2)
            self.assertEqual(len(loaded.preheat_presets[0]["name"]), 20)
            self.assertEqual(loaded.preheat_presets[0]["nozzle"], 320)
            self.assertEqual(loaded.preheat_presets[0]["bed"], 120)
            self.assertEqual(loaded.preheat_presets[1]["nozzle"], 0)
            self.assertEqual(loaded.preheat_presets[1]["bed"], 0)

            self.assertEqual(len(loaded.maintenance_items), 2)
            self.assertGreaterEqual(loaded.maintenance_items[0]["interval_h"], 1)
            self.assertEqual(loaded.maintenance_items[0]["last_reset_h"], 0.0)
            self.assertEqual(loaded.maintenance_items[1]["last_reset_h"], 42.5)

            san = loaded.sanitized_dict()
            self.assertTrue(san["has_telegram_token"])
            self.assertTrue(san["has_discord_webhook"])
            self.assertEqual(san["notify_telegram_chat_id"], "987654321")
            self.assertTrue(san["notify_browser"])
            self.assertFalse(san["notify_on_pause"])
            san_json = json.dumps(san)
            self.assertNotIn("ABC-SECRET-TELEGRAM-TOKEN", san_json)
            self.assertNotIn("SUPERSECRETWEBHOOK", san_json)

    def test_v130_notifications_dispatch_and_validation(self) -> None:
        from orcacubic.notifications import (
            dispatch_print_notification,
            send_discord,
            send_telegram,
        )

        # Reject non-Discord webhook URLs without making any network call
        ok, msg = send_discord("https://evil.example/api/webhooks/1/2", "hello")
        self.assertFalse(ok)
        self.assertIn("Invalid Discord webhook URL", msg)

        seen_requests: list[tuple[str, dict]] = []

        def fake_urlopen(req, timeout=8.0, context=None):
            seen_requests.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return _FakeHTTPResponse({"ok": True}, status=200)

        cfg = OrcaCubicConfig(
            notify_telegram_token="111:TG_TOK",
            notify_telegram_chat_id="222",
            notify_discord_webhook="https://discord.com/api/webhooks/111/abc",
            notify_on_finish=True,
            notify_on_pause=False,
            notify_on_error=True,
        )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            # Paused disabled -> no dispatches
            self.assertEqual(dispatch_print_notification(cfg, "pause", "Kobra S1"), [])
            self.assertEqual(len(seen_requests), 0)

            # Finish enabled -> sends both Telegram and Discord
            results = dispatch_print_notification(
                cfg, "finish", "Kobra S1", filename="benchy.gcode", duration_str="42m"
            )
            self.assertEqual(len(results), 2)
            self.assertTrue(all(r[1] for r in results))
            self.assertIn("api.telegram.org/bot111:TG_TOK/sendMessage", seen_requests[0][0])
            self.assertEqual(seen_requests[0][1]["chat_id"], "222")
            self.assertIn("benchy.gcode", seen_requests[0][1]["text"])
            self.assertEqual(seen_requests[1][0], "https://discord.com/api/webhooks/111/abc")
            self.assertIn("Kobra S1", seen_requests[1][1]["content"])

            # Direct Telegram call
            ok_tg, _ = send_telegram("111:TG_TOK", "222", "direct test")
            self.assertTrue(ok_tg)

    def test_v130_ace_set_slot_and_multi_printer_mqtt_targets(self) -> None:
        from orcacubic.mqtt_client import AnycubicMqttClient

        client = AnycubicCloudClient(token="tok_12345678901234567890")
        sent: list[dict] = []

        def fake_urlopen(req, timeout=30, context=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.set_ace_slot(287246, box_id=0, slot_id=2, material_type="PETG", color_rgb=[300, -5, 128])

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["order_id"], 1211)
        self.assertEqual(sent[0]["printer_id"], 287246)
        self.assertEqual(sent[0]["project_id"], 0)
        self.assertEqual(
            sent[0]["data"],
            {
                "multi_color_box": [
                    {
                        "id": 0,
                        "slots": [{"index": 2, "type": "PETG", "color": [255, 0, 128]}],
                    }
                ]
            },
        )

        # Multi-printer MQTT target deduplication & dynamic set_printers()
        watcher = AnycubicMqttClient(on_telemetry=lambda pid, patch: None)
        watcher.set_printers([(101, "20021", "key1"), (101, "20021", "key1"), (102, "20025", "key2")])
        self.assertEqual(watcher.subscribed_printer_ids, [101, 102])
        watcher.set_printers([(102, "20025", "key2"), (103, "20026", "key3")])
        self.assertEqual(watcher.subscribed_printer_ids, [102, 103])

    def test_v140_telegram_bot_whitelist_lang_screens_and_photo_multipart(self) -> None:
        from orcacubic.notifications import build_telegram_photo_multipart
        from orcacubic.telegram_bot import OrcaCubicTelegramBot, TG_I18N

        # EN/RU I18N parity inside Telegram bot
        self.assertEqual(set(TG_I18N["en"].keys()), set(TG_I18N["ru"].keys()))

        # Multipart PNG validation
        with self.assertRaises(ValueError):
            build_telegram_photo_multipart("12345", b"not-a-png")
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        body, ctype = build_telegram_photo_multipart("12345", fake_png, caption="<b>Test</b>")
        self.assertIn("multipart/form-data; boundary=", ctype)
        self.assertIn(b"image/png", body)
        self.assertIn(fake_png, body)

        # Config persistence for telegram bot fields
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = OrcaCubicConfig(
                token="tok_12345678901234567890",
                notify_telegram_token="123:ABC",
                notify_telegram_chat_id="555777",
                telegram_bot_enabled=True,
                telegram_bot_lang="",
                telegram_snap_auto_open=False,
            )
            save_config(cfg, path=cfg_path)
            loaded = load_config(path=cfg_path)
            self.assertTrue(loaded.telegram_bot_enabled)
            self.assertEqual(loaded.telegram_bot_lang, "")
            self.assertFalse(loaded.telegram_snap_auto_open)

            printers = [
                {
                    "printer_id": 101,
                    "name": "Kobra 2 Pro",
                    "model": "Anycubic Kobra 2 Pro",
                    "machine_type": "20021",
                    "online": True,
                    "status": "idle",
                    "nozzle_temp": 25,
                    "target_nozzle_temp": 0,
                    "bed_temp": 24,
                    "target_bed_temp": 0,
                    "total_print_time": "120h 30m",
                }
            ]
            bot = OrcaCubicTelegramBot(
                load_cfg=lambda: load_config(path=cfg_path),
                save_cfg=lambda c: save_config(c, path=cfg_path),
                get_printers_snapshot=lambda: printers,
                refresh_printers=lambda: printers,
                request_snapshot=lambda auto_open: (fake_png, "") if auto_open else (None, "camera_closed"),
            )

            sent_calls: list[tuple] = []

            def fake_tg_call(token, method, payload=None, timeout=10.0):
                sent_calls.append((method, payload or {}))
                return True, {"message_id": 42}, ""

            with mock.patch("orcacubic.notifications.tg_api_call", side_effect=fake_tg_call):
                # Unauthorized chat_id must be rejected silently
                ok_unauth = bot.handle_update(
                    {"message": {"chat": {"id": 999999}, "text": "/start"}}
                )
                self.assertFalse(ok_unauth)
                self.assertEqual(len(sent_calls), 0)

                # First /start prompts language selection
                ok_start = bot.handle_update(
                    {"message": {"chat": {"id": 555777}, "text": "/start"}}
                )
                self.assertTrue(ok_start)
                self.assertEqual(sent_calls[-1][0], "sendMessage")
                self.assertIn("lang:ru", json.dumps(sent_calls[-1][1]))

                # Selecting Russian saves language and sends persistent ReplyKeyboard
                bot.handle_update(
                    {
                        "callback_query": {
                            "id": "cb1",
                            "data": "lang:ru",
                            "message": {"message_id": 42, "chat": {"id": 555777}},
                        }
                    }
                )
                self.assertEqual(load_config(path=cfg_path).telegram_bot_lang, "ru")
                self.assertTrue(any("keyboard" in (p.get("reply_markup") or {}) for _, p in sent_calls))

                # Kobra 2 idle controls show firmware hint
                txt_ctrl, _ = bot._screen_controls(load_config(path=cfg_path))
                self.assertIn("Kobra 2", txt_ctrl)

                # Two-step confirmation for Stop print
                printers[0]["status"] = "printing"
                sent_calls.clear()
                bot.handle_update(
                    {
                        "callback_query": {
                            "id": "cb2",
                            "data": "ask:stop",
                            "message": {"message_id": 42, "chat": {"id": 555777}},
                        }
                    }
                )
                self.assertTrue(any("do:stop" in json.dumps(p) for m, p in sent_calls if m == "editMessageText"))

    def test_kobra_x_rack_ams_box_mapping_and_set_slot(self) -> None:
        from orcacubic.client import build_ams_box_mapping
        from orcacubic.telegram_bot import OrcaCubicTelegramBot

        rack_box = {
            "id": -1,
            "slots": [
                {"index": 0, "type": "PLA", "color": [255, 0, 0], "status": 5},
                {"index": 1, "type": "PETG", "color": [0, 255, 0], "status": 5},
                {"index": 2, "type": "ABS", "color": [0, 0, 255], "status": 5},
                {"index": 3, "type": "TPU", "color": [255, 255, 0], "status": 5},
            ],
        }
        ace_0 = {
            "id": 0,
            "slots": [
                {"index": 0, "type": "PLA", "color": [10, 10, 10], "status": 5},
                {"index": 1, "type": "PETG", "color": [20, 20, 20], "status": 5},
                {"index": 2, "type": "ASA", "color": [30, 30, 30], "status": 5},
                {"index": 3, "type": "PLA", "color": [40, 40, 40], "status": 5},
            ],
        }
        ace_1 = {
            "id": 1,
            "slots": [
                {"index": 0, "type": "PA", "color": [50, 50, 50], "status": 5},
            ],
        }

        # 1. Rack-only Kobra X (no external ACE): slots 0..3 -> wire ams_index 0..3
        paint_rack = [
            {"paint_index": 0, "material_type": "TPU", "paint_color": [250, 250, 5]},
            {"paint_index": 1, "material_type": "PLA", "paint_color": [250, 5, 5]},
        ]
        m_rack = build_ams_box_mapping(paint_rack, [rack_box])
        self.assertEqual([m["ams_index"] for m in m_rack], [3, 0])
        self.assertEqual([m["ams_color"] for m in m_rack], [[255, 255, 0], [255, 0, 0]])
        self.assertTrue(all(0 <= m["ams_index"] <= 3 for m in m_rack))

        # 2. Kobra X + 1 external ACE: internal rack slot index 3 is reserved feed & skipped;
        #    internal slots 0..2 -> -4..-2, ACE 0 slots 0..3 -> 0..3
        paint_with_ace = [
            {"paint_index": 0, "material_type": "TPU", "paint_color": [255, 255, 0]},  # rack slot 3 skipped -> fallback match
            {"paint_index": 1, "material_type": "ABS", "paint_color": [0, 0, 255]},    # rack slot 2 -> -2
            {"paint_index": 2, "material_type": "ASA", "paint_color": [30, 30, 30]},   # ACE 0 slot 2 -> 2
        ]
        m_ace = build_ams_box_mapping(paint_with_ace, [rack_box, ace_0])
        self.assertNotIn(-1, [m["ams_index"] for m in m_ace])
        self.assertEqual(m_ace[1]["ams_index"], -2)
        self.assertEqual(m_ace[2]["ams_index"], 2)

        # 3. Kobra X + 2 external ACEs: ACE #2 slot 0 -> 4
        m_ace2 = build_ams_box_mapping(
            [{"paint_index": 0, "material_type": "PA", "paint_color": [50, 50, 50]}],
            [rack_box, ace_0, ace_1],
        )
        self.assertEqual(m_ace2[0]["ams_index"], 4)

        # 4. set_ace_slot preserves box_id=-1 and clamps < -1 to 0
        client = AnycubicCloudClient(token="tok_12345678901234567890")
        sent: list[dict] = []

        def fake_urlopen(req, timeout=30, context=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.set_ace_slot(287246, box_id=-1, slot_id=2, material_type="PETG", color_rgb=[1, 2, 3])
            client.set_ace_slot(287246, box_id=-5, slot_id=0, material_type="PLA", color_rgb=[4, 5, 6])

        self.assertEqual(sent[0]["data"]["multi_color_box"][0]["id"], -1)
        self.assertEqual(sent[1]["data"]["multi_color_box"][0]["id"], 0)

        # 5. Telegram bot _screen_ace hides drying button for rack (id=-1) and shows it for ACE (id=0)
        cfg = OrcaCubicConfig(token="tok_12345678901234567890", telegram_bot_lang="en")
        printers_rack = [{"printer_id": 1, "name": "Kobra X", "multi_color_box": [rack_box]}]
        bot_rack = OrcaCubicTelegramBot(
            load_cfg=lambda: cfg,
            save_cfg=lambda c: None,
            get_printers_snapshot=lambda: printers_rack,
            refresh_printers=lambda: printers_rack,
            request_snapshot=lambda auto_open: (None, "no_camera"),
        )
        txt_rack, kb_rack = bot_rack._screen_ace(cfg)
        kb_rack_json = json.dumps(kb_rack)
        self.assertIn("ace:sl:-1:0", kb_rack_json)
        self.assertNotIn("ace:dry:", kb_rack_json)
        self.assertNotIn("Drying", txt_rack)

        printers_ace = [{"printer_id": 1, "name": "Kobra X", "multi_color_box": [rack_box, ace_0]}]
        bot_ace = OrcaCubicTelegramBot(
            load_cfg=lambda: cfg,
            save_cfg=lambda c: None,
            get_printers_snapshot=lambda: printers_ace,
            refresh_printers=lambda: printers_ace,
            request_snapshot=lambda auto_open: (None, "no_camera"),
        )
        txt_ace, kb_ace = bot_ace._screen_ace(cfg)
        kb_ace_json = json.dumps(kb_ace)
        self.assertIn("ace:dry:0", kb_ace_json)
        self.assertNotIn("ace:dry:-1", kb_ace_json)
        self.assertIn("Drying", txt_ace)

    def test_kobra_x_empty_slot_filtering_status_and_edit_status(self) -> None:
        from orcacubic.client import build_ams_box_mapping
        from orcacubic.telegram_bot import OrcaCubicTelegramBot

        # 1. Kobra X rack: slots 0..2 empty (status=4, edit_status=2, stale material+exact color match),
        #    ONLY slot 3 loaded (status=5, edit_status=1) -> must pick ams_index=3
        rack_only_s4 = [
            {
                "id": -1,
                "slots": [
                    {"index": 0, "type": "PLA", "color": [255, 0, 0], "status": 4, "edit_status": 2},
                    {"index": 1, "type": "PLA", "color": [255, 0, 0], "status": 4, "edit_status": 2},
                    {"index": 2, "type": "PLA", "color": [255, 0, 0], "status": 4, "edit_status": 2},
                    {"index": 3, "type": "PLA", "color": [10, 10, 10], "status": 5, "edit_status": 1},
                ],
            }
        ]
        m1 = build_ams_box_mapping(
            [{"paint_index": 0, "material_type": "PLA", "paint_color": [255, 0, 0]}],
            rack_only_s4,
        )
        self.assertEqual(len(m1), 1)
        self.assertEqual(m1[0]["ams_index"], 3)

        # 2. Kobra X rack: ONLY slot 0 loaded (status=5, edit_status=1), empty slot 2 has closer color -> must pick 0
        rack_only_s1 = [
            {
                "id": -1,
                "slots": [
                    {"index": 0, "type": "PLA", "color": [200, 200, 200], "status": 5, "edit_status": 1},
                    {"index": 1, "type": "PLA", "color": [0, 0, 255], "status": 4, "edit_status": 2},
                    {"index": 2, "type": "PLA", "color": [255, 0, 0], "status": 4, "edit_status": 2},
                    {"index": 3, "type": "PLA", "color": [0, 255, 0], "status": 4, "edit_status": 2},
                ],
            }
        ]
        m2 = build_ams_box_mapping(
            [{"paint_index": 0, "material_type": "PLA", "paint_color": [255, 0, 0]}],
            rack_only_s1,
        )
        self.assertEqual([m["ams_index"] for m in m2], [0])

        # 3. Multicolor print with 2 loaded and 2 empty slots -> strictly maps to loaded slots
        ace_mixed = [
            {
                "id": 0,
                "slots": [
                    {"index": 0, "type": "PLA", "color": [255, 0, 0], "status": 4, "edit_status": 2},
                    {"index": 1, "type": "PLA", "color": [0, 0, 0], "status": 5, "edit_status": 0},
                    {"index": 2, "type": "PETG", "color": [0, 255, 0], "status": 5, "edit_status": 2},  # edit_status=2 -> empty
                    {"index": 3, "type": "PLA", "color": [255, 255, 255], "status": 5, "edit_status": 1},
                ],
            }
        ]
        m3 = build_ams_box_mapping(
            [
                {"paint_index": 0, "material_type": "PLA", "paint_color": [255, 0, 0]},
                {"paint_index": 1, "material_type": "PETG", "paint_color": [0, 255, 0]},
            ],
            ace_mixed,
        )
        self.assertEqual(set(m["ams_index"] for m in m3), {1, 3})

        # 4. All slots empty (status=4) -> returns []
        all_empty = [
            {
                "id": -1,
                "slots": [
                    {"index": i, "type": "PLA", "color": [0, 0, 0], "status": 4, "edit_status": 2}
                    for i in range(4)
                ],
            }
        ]
        self.assertEqual(
            build_ams_box_mapping([{"paint_index": 0, "material_type": "PLA", "paint_color": [0, 0, 0]}], all_empty),
            [],
        )

        # 5. Telegram bot _screen_ace displays "—" for empty slots and material for loaded slots
        cfg = OrcaCubicConfig(token="tok_12345678901234567890", telegram_bot_lang="en")
        printers = [{"printer_id": 1, "name": "Kobra X", "multi_color_box": rack_only_s1}]
        bot = OrcaCubicTelegramBot(
            load_cfg=lambda: cfg,
            save_cfg=lambda c: None,
            get_printers_snapshot=lambda: printers,
            refresh_printers=lambda: printers,
            request_snapshot=lambda auto_open: (None, "no_camera"),
        )
        _, kb = bot._screen_ace(cfg)
        btn_texts = [btn["text"] for row in kb["inline_keyboard"] for btn in row]
        self.assertIn("#1 PLA", btn_texts)
        self.assertIn("#2 —", btn_texts)
        self.assertIn("#3 —", btn_texts)
        self.assertIn("#4 —", btn_texts)

    def test_v145_dual_ace2_pro_merge_and_mapping(self) -> None:
        from orcacubic.client import build_ams_box_mapping, merge_multi_color_box
        from orcacubic.mqtt_client import merge_multi_color_box as mqtt_merge
        from orcacubic.telegram_bot import OrcaCubicTelegramBot

        self.assertIs(merge_multi_color_box, mqtt_merge)

        ace1_list = {
            "id": 0,
            "model_id": 40002,
            "temp": 24,
            "humidity": 32,
            "slots": [
                {"index": 0, "type": "PLA", "color": [255, 255, 0], "status": 5, "edit_status": 1},
                {"index": 1, "type": "PLA", "color": [255, 255, 255], "status": 4, "edit_status": 2},
                {"index": 2, "type": "PLA", "color": [0, 0, 255], "status": 4, "edit_status": 2},
                {"index": 3, "type": "PLA", "color": [0, 0, 0], "status": 5, "edit_status": 1},
            ],
        }
        ace2_list = {
            "id": 1,
            "model_id": 40002,
            "temp": 25,
            "humidity": 35,
            "slots": [
                {"index": 0, "type": "PLA", "color": [0, 255, 0], "status": 5, "edit_status": 0},
                {"index": 1, "type": "PLA", "color": [255, 0, 0], "status": 5, "edit_status": 1},
                {"index": 2, "type": "PLA", "color": [128, 128, 128], "status": 4, "edit_status": 2},
                {"index": 3, "type": "PLA", "color": [0, 255, 255], "status": 4, "edit_status": 2},
            ],
        }
        # /v2/printer/info returns ONLY box 0 (real Anycubic Cloud behavior on dual ACE 2 Pro)
        ace1_info = {
            "id": 0,
            "model_id": 40002,
            "temp": 26,
            "drying_status": {"status": 1, "target_temp": 65, "remain_time": 180},
            "slots": ace1_list["slots"],
        }

        # 1. merge_multi_color_box preserves box 1 while updating box 0, protects non-empty slots, sorts by id
        merged = merge_multi_color_box([ace2_list, ace1_list], [ace1_info])
        self.assertEqual([b["id"] for b in merged], [0, 1])
        self.assertEqual(merged[0]["temp"], 26)
        self.assertEqual(merged[0]["humidity"], 32)
        self.assertEqual(merged[0]["drying_status"]["target_temp"], 65)
        self.assertEqual(len(merged[1]["slots"]), 4)

        # Partial update with empty slots=[] must NOT wipe populated slots; temp=None must NOT wipe temp
        merged_partial = merge_multi_color_box(
            merged,
            [{"id": 0, "temp": None, "slots": [], "drying_status": {"remain_time": 175}}],
        )
        self.assertEqual(len(merged_partial[0]["slots"]), 4)
        self.assertEqual(merged_partial[0]["temp"], 26)
        self.assertEqual(merged_partial[0]["drying_status"]["remain_time"], 175)
        self.assertEqual(merged_partial[0]["drying_status"]["target_temp"], 65)

        # 2. get_printers_with_live_status merges /work/printer/getPrinters (2 ACEs) + /v2/printer/info (1 ACE)
        client = AnycubicCloudClient(token="tok_12345678901234567890")

        def fake_urlopen(req, timeout=30, context=None):
            url = req.full_url
            if "/work/printer/getPrinters" in url:
                return _FakeHTTPResponse(
                    {
                        "code": 1,
                        "data": [
                            {
                                "id": 9001,
                                "name": "Kobra 3 Max V2",
                                "machine_name": "Anycubic Kobra 3 Max V2",
                                "machine_type": 20028,
                                "device_status": 1,
                                "multi_color_box": [ace1_list, ace2_list],
                            }
                        ],
                    }
                )
            if "/v2/printer/info" in url:
                return _FakeHTTPResponse(
                    {
                        "code": 1,
                        "data": {
                            "id": 9001,
                            "name": "Kobra 3 Max V2",
                            "device_status": 1,
                            "multi_color_box": [ace1_info],
                        },
                    }
                )
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            printers = client.get_printers_with_live_status()

        self.assertEqual(len(printers), 1)
        self.assertEqual([b["id"] for b in printers[0].multi_color_box], [0, 1])
        self.assertEqual(printers[0].multi_color_box[0]["temp"], 26)
        self.assertEqual(printers[0].multi_color_box[1]["humidity"], 35)

        # 3. Issue #5 exact scenario: Yellow (ACE#1 slot#1 -> 0), Black (ACE#1 slot#4 -> 3), Red (ACE#2 slot#2 -> 5)
        paint_info = [
            {"paint_index": 0, "material_type": "PLA", "paint_color": [255, 255, 0]},
            {"paint_index": 1, "material_type": "PLA", "paint_color": [0, 0, 0]},
            {"paint_index": 2, "material_type": "PLA", "paint_color": [255, 0, 0]},
        ]
        mapping = build_ams_box_mapping(paint_info, printers[0].multi_color_box)
        self.assertEqual([m["ams_index"] for m in mapping], [0, 3, 5])

        # 4. ACE 2 Pro drying allows 65C (model_id != 40001)
        sent: list[dict] = []

        def fake_dry_urlopen(req, timeout=30, context=None):
            sent.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse({"code": 1, "data": {}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_dry_urlopen):
            client.start_ace_drying(9001, temp=65, duration_min=240, box_id=1, model_id=40002)
        self.assertEqual(sent[0]["data"]["multi_color_box"][0]["id"], 1)
        self.assertEqual(sent[0]["data"]["multi_color_box"][0]["drying_status"]["target_temp"], 65)

        # 5. Telegram bot _screen_ace shows both ACE #1 (#1..#4) and ACE #2 (#5..#8) with distinct buttons
        cfg = OrcaCubicConfig(token="tok_12345678901234567890", telegram_bot_lang="en")
        dual_printers = [{"printer_id": 9001, "name": "Kobra 3 Max V2", "multi_color_box": merged}]
        bot = OrcaCubicTelegramBot(
            load_cfg=lambda: cfg,
            save_cfg=lambda c: None,
            get_printers_snapshot=lambda: dual_printers,
            refresh_printers=lambda: dual_printers,
            request_snapshot=lambda auto_open: (None, "no_camera"),
        )
        txt, kb = bot._screen_ace(cfg)
        self.assertIn("ACE #1", txt)
        self.assertIn("ACE #2", txt)
        kb_json = json.dumps(kb)
        self.assertIn("ace:sl:1:1", kb_json)
        self.assertIn("#6 PLA", kb_json)
        self.assertIn("ace:dry:0", kb_json)
        self.assertIn("ace:dry:1", kb_json)


if __name__ == "__main__":
    unittest.main()
