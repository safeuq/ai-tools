"""Runs the android-mcp server against a fake phone on this computer."""

import hashlib
import http.server
import io
import json
import pathlib
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent / "plugins" / "android-mcp"))
import android_mcp

TOKEN = "secret-token"


class FakePhone:
    """Serves what the app serves. `state` is what its user has done with the request for approval."""

    def __init__(self, folder: pathlib.Path, name: str):
        self.name, self.state, self.token, self.tools = name, "pending", TOKEN, ["tap"]
        self.received, self.release = [], threading.Event()
        certificate, key = folder / f"{name}.pem", folder / f"{name}.key"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=android-mcp", "-days", "2",
             "-keyout", str(key), "-out", str(certificate)],
            check=True, capture_output=True,
        )
        self.certificate = hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate.read_text())).hexdigest()
        self.id = self.certificate[:32]
        phone = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.answer(None)

            def do_POST(self):
                self.answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

            def answer(self, body):
                token = (self.headers["Authorization"] or "").removeprefix("Bearer ")
                phone.received.append((self.path, body, token))
                status, answer = phone.answer(self.path, body, token)
                content = b"" if answer is None else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

        class QuietServer(http.server.ThreadingHTTPServer):
            def handle_error(self, *_):
                pass  # a client that hangs up after it saw the certificate

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.address = ["127.0.0.1", self.server.server_port]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, path, body, token):
        if path == "/pair/start":
            self.commitment = body["commitment"]
            return 200, {"pairingId": "p", "deviceNonce": "03" * 32, "deviceId": self.id, "deviceName": self.name}
        if path == "/pair/confirm":
            self.computer_nonce = body["computerNonce"]
            matches = hashlib.sha256(bytes.fromhex(self.computer_nonce)).hexdigest() == self.commitment
            return (200, {"state": "pending"}) if matches else (409, {"error": "not open"})
        if path == "/pair/status":
            return 200, {"state": self.state, **({"token": self.token} if self.state == "approved" else {})}
        if token != self.token:
            return 401, {}
        if path == "/device":
            return 200, {"id": self.id, "name": self.name, "addresses": ["127.0.0.1"]}
        if body["method"] == "notifications/cancelled":
            return 202, None
        if body["method"] == "tools/list":
            return 200, {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": n} for n in self.tools]}}
        if body["params"]["name"] == "slow":
            self.release.wait(10)
        return 200, {"jsonrpc": "2.0", "id": body["id"], "result": android_mcp.text_result(f"{self.name} did it")}

    def entry(self):
        return {"id": self.id, "name": self.name, "address": self.address}

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class Client:
    """One session: collects what the server writes."""

    def __init__(self, folder):
        self.output = io.StringIO()
        self.server = android_mcp.Server(android_mcp.Store(folder), self.output)
        self.last_id = 0

    def messages(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def send(self, method, **params):
        self.last_id += 1
        self.server.handle({"id": self.last_id, "method": method, "params": params})
        return self.last_id

    def answer(self, request_id):
        wait_for(lambda: any(m.get("id") == request_id for m in self.messages()))
        return next(m for m in self.messages() if m.get("id") == request_id)

    def call(self, name, **arguments):
        result = self.answer(self.send("tools/call", name=name, arguments=arguments))["result"]
        return result["content"][0]["text"], result["isError"]

    def tools(self):
        return [tool["name"] for tool in self.answer(self.send("tools/list"))["result"]["tools"]][2:]


def wait_for(condition):
    ends = time.monotonic() + 10
    while not condition():
        if time.monotonic() > ends:
            raise AssertionError("Waited too long")
        time.sleep(0.01)


class AndroidMcpTest(unittest.TestCase):
    def setUp(self):
        self.folder = pathlib.Path(tempfile.mkdtemp())
        # A refresh in the background may still write a file
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.phone = self.new_phone("Redmi")
        self.found = [self.phone.entry()]
        for name, value in {
            "scan": lambda *_: [dict(entry) for entry in self.found],
            "log": lambda _: None,
        }.items():
            patch = mock.patch.object(android_mcp, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.client = Client(self.folder / "data")

    def new_phone(self, name):
        phone = FakePhone(self.folder, name)
        self.addCleanup(phone.stop)
        return phone

    def pair(self, phone, client=None):
        client = client or self.client
        phone.state = "approved"
        client.call("pair_device", device=phone.name)
        self.assertIn("Connected", client.call("pair_device", device=phone.name)[0])

    def test_pairs_with_the_code_the_phone_shows_and_then_has_its_tools(self):
        self.assertEqual([], self.client.tools())
        text, failed = self.client.call("pair_device")
        code = android_mcp.pairing_code(self.phone.certificate, self.phone.computer_nonce, "03" * 32)
        self.assertFalse(failed)
        self.assertIn(f"{code[:3]} {code[3:]}", text)
        self.assertEqual(f"Not approved yet. {text}", self.client.call("pair_device")[0])  # the same request
        self.assertIn("No device is approved", self.client.call("tap")[0])

        self.phone.state = "approved"
        self.assertEqual([], self.client.tools())  # nothing before the user said that the codes matched
        self.assertIn("Connected", self.client.call("pair_device")[0])
        self.assertEqual(["tap"], self.client.tools())

        self.assertIn({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}, self.client.messages())
        self.assertEqual(("Redmi did it", False), self.client.call("tap"))
        self.assertIn("approved, at 127.0.0.1, in use", self.client.call("list_devices")[0])
        self.assertEqual(0o600, (self.folder / "data" / "devices.json").stat().st_mode & 0o777)

    def test_asking_for_the_tools_again_does_not_start_a_second_refresh(self):
        self.pair(self.phone)
        started, release = [], threading.Event()

        def refresh(device):
            started.append(device)
            release.wait(10)

        wait_for(lambda: not self.client.server.refreshing.locked())
        with mock.patch.object(self.client.server.devices, "refresh", refresh):
            self.client.tools()
            wait_for(lambda: started)
            self.client.tools()
            time.sleep(0.1)
            self.assertEqual(1, len(started))
            release.set()
            wait_for(lambda: not self.client.server.refreshing.locked())

    def test_a_denied_request_is_told_once_and_leaves_nothing(self):
        self.phone.state = "denied"
        self.client.call("pair_device")
        self.assertEqual(
            ("The request was denied. Call pair_device again only if the user wants to.", True),
            self.client.call("pair_device"),
        )
        self.assertEqual({}, self.client.server.devices.store.read()["devices"])

    def test_an_app_that_was_installed_again_is_asked_again_by_its_name(self):
        self.pair(self.phone)
        self.phone.stop()
        again = FakePhone(pathlib.Path(tempfile.mkdtemp(dir=self.folder)), "Redmi")
        self.addCleanup(again.stop)
        self.found = [again.entry()]
        self.assertIn("not reachable", self.client.call("pair_device", device=self.phone.id)[0])
        self.assertIn("asking its user", self.client.call("pair_device")[0])
        again.state = "approved"
        self.assertIn("Connected", self.client.call("pair_device")[0])

    def test_the_next_session_uses_the_last_phone_at_its_new_address(self):
        self.pair(self.phone)
        self.phone.address = ["127.0.0.1", 1]
        with self.client.server.devices.store.change() as state:
            state["devices"][self.phone.id]["addresses"] = [["127.0.0.1", 1]]

        session = Client(self.folder / "data")
        self.assertEqual(["tap"], session.tools())
        self.assertEqual(("Redmi did it", False), session.call("tap"))
        saved = session.server.devices.store.read()["devices"][self.phone.id]
        self.assertEqual(self.found[0]["address"], saved["addresses"][0])

    def test_the_token_never_goes_to_another_phone(self):
        self.pair(self.phone)
        other = self.new_phone("Other")
        self.found = [{**other.entry(), "id": self.phone.id}]
        self.phone.stop()
        with self.client.server.devices.store.change() as state:
            state["devices"][self.phone.id]["addresses"] = [other.address]

        self.assertIn("not reachable", self.client.call("tap")[0])
        self.assertEqual([], other.received)

    def test_a_phone_that_announces_another_phones_id_is_not_asked(self):
        other = self.new_phone("Other")
        self.found = [{**other.entry(), "id": self.phone.id}]
        self.assertTrue(self.client.call("pair_device")[1])
        self.assertEqual([], other.received)

    def test_a_removed_computer_asks_again(self):
        self.pair(self.phone)
        self.phone.token = "new-token"
        self.assertIn("no longer accepts", self.client.call("tap")[0])
        self.phone.state = "pending"
        self.assertIn("asking its user", self.client.call("pair_device")[0])

    def test_switches_between_phones_by_name_and_remembers_the_last(self):
        other = self.new_phone("Tablet")
        other.tools = ["swipe"]
        self.found.append(other.entry())
        self.assertIn("Say which device", self.client.call("pair_device")[0])
        self.pair(self.phone)
        self.pair(other)
        self.assertEqual(["swipe"], self.client.tools())
        self.assertIn('Connected to "Redmi"', self.client.call("pair_device", device="redmi")[0])
        self.assertEqual(["tap"], Client(self.folder / "data").tools())

    def test_calls_run_side_by_side_and_a_cancelled_one_is_named_as_the_phone_knows_it(self):
        self.pair(self.phone)
        slow = self.client.send("tools/call", name="slow")
        self.assertEqual("Redmi did it", self.client.call("tap")[0])

        self.client.server.handle({"method": "notifications/cancelled", "params": {"requestId": slow}})
        wait_for(lambda: any(body and body["method"] == "notifications/cancelled" for body in self.bodies()))
        cancelled = next(b for b in self.bodies() if b and b["method"] == "notifications/cancelled")
        call = next(b for b in self.bodies() if b and b.get("params", {}).get("name") == "slow")
        self.assertEqual(call["id"], cancelled["params"]["requestId"])
        self.phone.release.set()
        self.client.answer(slow)

    def bodies(self):
        return [body for path, body, _ in self.phone.received if path == "/mcp"]

    def test_the_code_is_the_one_the_app_computes(self):
        # The same values are in the app's PairingTest
        self.assertEqual("414213", android_mcp.pairing_code("01" * 32, "02" * 32, "03" * 32))

    def test_answers_the_protocol_version_it_knows(self):
        for wanted, expected in (("2025-06-18", "2025-06-18"), ("2099-01-01", "2025-11-25")):
            answer = self.client.answer(self.client.send("initialize", protocolVersion=wanted))
            self.assertEqual(expected, answer["result"]["protocolVersion"])


class ScanTest(unittest.TestCase):
    @staticmethod
    def packet():
        def record(name, kind, data):
            return name + struct.pack("!2HIH", kind, 1, 120, len(data)) + data

        service = android_mcp.dns_name(android_mcp.SERVICE)
        instance = bytes([8]) + "Küche".encode() + b".1" + b"\xc0\x0c"  # its end points at the service's name
        text = b"id=" + b"a" * 32
        return (
            struct.pack("!6H", 0, 0x8400, 0, 1, 0, 2)
            + record(service, 12, instance)
            + record(instance, 33, struct.pack("!3H", 0, 0, 8443) + b"\0")
            + record(instance, 16, bytes([len(text)]) + text)
        )

    def test_reads_an_answer(self):
        self.assertEqual([{"id": "a" * 32, "name": "Küche.1", "port": 8443}], android_mcp.parse_answer(self.packet()))

    def test_ends_on_a_name_that_points_at_itself(self):
        with self.assertRaises(ValueError):
            android_mcp.read_name(b"\xc0\x00", 0)

    def test_finds_a_phone_that_answers(self):
        phone = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(phone.close)
        phone.bind(("127.0.0.1", 0))

        def respond():
            _, asker = phone.recvfrom(9000)
            phone.sendto(b"noise", asker)
            phone.sendto(self.packet(), asker)

        threading.Thread(target=respond, daemon=True).start()
        with mock.patch.object(android_mcp, "local_addresses", lambda: ["127.0.0.1"]), mock.patch.object(
            android_mcp, "MULTICAST_ADDRESS", phone.getsockname()
        ):
            found = android_mcp.scan(0.5)
        self.assertEqual([{"id": "a" * 32, "name": "Küche.1", "address": ["127.0.0.1", 8443]}], found)


if __name__ == "__main__":
    unittest.main()
