#!/usr/bin/env python3
"""MCP server that finds Android devices running the app and passes their tools on.

The app announces itself on the local network and serves only computers its user has approved. This
server adds two tools of its own: `list_devices` looks for devices, `pair_device` asks one for
approval or switches to one that already gave it. Every other tool comes from the chosen device.

Standard library only. Messages are newline-delimited JSON-RPC over stdio.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import pathlib
import re
import secrets
import socket
import ssl
import struct
import sys
import threading
import time
import uuid

SERVICE = ("_android-mcp", "_tcp", "local")
MULTICAST_ADDRESS = ("224.0.0.251", 5353)
SCAN_SECONDS = 3
CONNECT_TIMEOUT_SECONDS = 5
REQUEST_TIMEOUT_SECONDS = 10
CALL_TIMEOUT_SECONDS = 1800
MAX_ADDRESSES = 4  # remembered per device
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
FAILURES = (OSError, http.client.HTTPException)

OWN_TOOLS = [
    {
        "name": "list_devices",
        "description": (
            "Look for Android devices on the network and list them with those approved earlier. "
            "Shows which one the other tools use."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "pair_device",
        "description": (
            "Choose the Android device whose tools to use. The first time, the device asks its user for "
            "approval: tell the user the code this returns, so they can compare it with the one on the "
            "device before they tap Approve there. Call it again only when the user says the codes matched "
            "and they approved: that call connects. A device approved earlier is used at once."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {
                    "type": "string",
                    "description": "Name or ID from list_devices. Not needed when there is only one device.",
                }
            },
        },
    },
]
OWN_TOOL_NAMES = {tool["name"] for tool in OWN_TOOLS}


class DeviceError(Exception):
    """Something the caller should read, such as a device that is not reachable."""


def log(text: str) -> None:
    print(f"[android-mcp] {text}", file=sys.stderr, flush=True)


# --- What is remembered: this computer's ID, the approved devices and their tools ---


class Store:
    """The approved devices, shared by every session on this computer."""

    def __init__(self, folder: pathlib.Path):
        self.folder = folder
        self.file = folder / "devices.json"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    def read(self) -> dict:
        try:
            return json.loads(self.file.read_text())
        except FileNotFoundError:
            return {"computerId": None, "last": None, "devices": {}}

    @contextlib.contextmanager
    def change(self):
        """Gives the state to change and saves it; other sessions wait meanwhile."""
        with open(self.folder / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.read()
            yield state
            self._write(self.file, state)

    def computer_id(self) -> str:
        with self.change() as state:
            state["computerId"] = state["computerId"] or secrets.token_hex(16)
            return state["computerId"]

    def tools(self, device_id: str) -> list:
        try:
            return json.loads(self._tools_file(device_id).read_text())
        except (FileNotFoundError, ValueError):
            return []

    def save_tools(self, device_id: str, tools: list) -> None:
        self._write(self._tools_file(device_id), tools)

    def _tools_file(self, device_id: str) -> pathlib.Path:
        return self.folder / f"tools-{device_id}.json"

    def _write(self, file: pathlib.Path, content) -> None:
        # Holds tokens: readable by this user only, and never half-written
        temporary = file.with_name(f"{file.name}.{uuid.uuid4().hex}")
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(content, output)
        os.replace(temporary, file)


# --- Finding devices (multicast DNS) ---


def dns_name(labels) -> bytes:
    return b"".join(bytes([len(label.encode())]) + label.encode() for label in labels) + b"\0"


def read_name(packet: bytes, offset: int):
    """The labels of the name at [offset], and the offset after it."""
    labels, after = [], None
    for _ in range(128):  # a name that points at itself must not loop forever
        length = packet[offset]
        if length >= 0xC0:
            after = after or offset + 2
            offset = struct.unpack_from("!H", packet, offset)[0] & 0x3FFF
        elif length == 0:
            return tuple(labels), after or offset + 1
        else:
            labels.append(packet[offset + 1 : offset + 1 + length].decode("utf-8", "replace"))
            offset += 1 + length
    raise ValueError("DNS name too long")


def parse_answer(packet: bytes) -> list:
    """The devices in an mDNS answer: `{"id", "name", "port"}` each."""
    _, _, questions, *counts = struct.unpack_from("!6H", packet)
    offset = 12
    for _ in range(questions):
        offset = read_name(packet, offset)[1] + 4
    ports, ids = {}, {}
    for _ in range(sum(counts)):
        name, offset = read_name(packet, offset)
        kind, _, _, length = struct.unpack_from("!2HIH", packet, offset)
        offset += 10
        if name[1:] == SERVICE and kind == 33:  # SRV
            ports[name[0]] = struct.unpack_from("!H", packet, offset + 4)[0]
        elif name[1:] == SERVICE and kind == 16:  # TXT
            position = offset
            while position < offset + length:
                entry = packet[position + 1 : position + 1 + packet[position]]
                if re.fullmatch(rb"id=[0-9a-f]{32}", entry):
                    ids[name[0]] = entry[3:].decode()
                position += 1 + packet[position]
        offset += length
    return [{"id": ids[name], "name": name, "port": ports[name]} for name in ids if name in ports]


def local_addresses() -> list:
    """This computer's IPv4 address on every network it is on, without loopback."""
    get_address = 0xC0206921 if sys.platform == "darwin" else 0x8915  # SIOCGIFADDR
    addresses = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        for _, interface in socket.if_nameindex():
            try:
                answer = fcntl.ioctl(probe, get_address, struct.pack("256s", interface.encode()[:15]))
            except OSError:
                continue  # no IPv4 address
            address = socket.inet_ntoa(answer[20:24])
            if not ipaddress.ip_address(address).is_loopback:
                addresses.append(address)
    return addresses


def scan(seconds: float = SCAN_SECONDS) -> list:
    """The devices that answer within [seconds]: `{"id", "name", "address": [host, port]}`.

    Never ends early: the first to answer with an ID may only pretend to be that device."""
    question = struct.pack("!6H", 0, 0, 1, 0, 0, 0) + dns_name(SERVICE)
    question += struct.pack("!2H", 12, 0x8001)  # PTR, answered to this socket alone
    probes = []
    for address in local_addresses():
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
            probe.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            probe.bind((address, 0))
            probe.settimeout(0.05)
            probes.append((address, probe))
        except OSError:
            probe.close()

    found = {}
    started = time.monotonic()
    rounds = 0
    try:
        while probes and time.monotonic() - started < seconds:
            if time.monotonic() - started >= rounds:  # once a second
                for address, probe in probes:
                    ask(probe, address, question, everyone=rounds > 0)
                rounds += 1
            for _, probe in probes:
                try:
                    packet, sender = probe.recvfrom(9000)
                    devices = parse_answer(packet)
                except (OSError, ValueError, IndexError, struct.error):
                    continue  # nothing yet, or not an answer to this question
                for device in devices:
                    address = [sender[0], device["port"]]
                    found[(device["id"], *address)] = {"id": device["id"], "name": device["name"], "address": address}
    finally:
        for _, probe in probes:
            probe.close()
    return list(found.values())


def ask(probe: socket.socket, address: str, question: bytes, everyone: bool) -> None:
    """Asks the network at [address]. A sleeping phone can miss what goes to all devices at once, so
    after the first second [everyone] on a home or office network is also asked one by one.
    shortcut: only the 254 addresses next to this one, read the netmask when a larger network needs it."""
    targets = [MULTICAST_ADDRESS]
    if everyone and ipaddress.ip_address(address).is_private:
        neighbours = ipaddress.ip_network(f"{address}/24", strict=False).hosts()
        targets += [(str(host), 5353) for host in neighbours if str(host) != address]
    for target in targets:
        with contextlib.suppress(OSError):  # a network that is going away
            probe.sendto(question, target)


# --- Talking to a device ---


class WrongCertificate(ConnectionError):
    """Another device answers at this address."""


class Connection(http.client.HTTPSConnection):
    """HTTPS to a device. Its certificate is its own, so the exact one is compared, before anything is sent."""

    def __init__(self, address, certificate=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        context.set_alpn_protocols(["http/1.1"])  # the app closes a connection that does not name one
        super().__init__(address[0], address[1], timeout=CONNECT_TIMEOUT_SECONDS, context=context)
        self.certificate = certificate

    def connect(self) -> None:
        super().connect()
        actual = hashlib.sha256(self.sock.getpeercert(True)).hexdigest()
        if self.certificate not in (None, actual):
            self.close()
            raise WrongCertificate("Another device answers at this address")
        self.certificate = actual
        # Notice a phone that left the network during a long call
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        idle = getattr(socket, "TCP_KEEPIDLE", 0x10)  # macOS calls it TCP_KEEPALIVE, new in Python 3.10
        for option, value in ((idle, 15), (getattr(socket, "TCP_KEEPINTVL", 0x101), 5)):
            with contextlib.suppress(OSError):
                self.sock.setsockopt(socket.IPPROTO_TCP, option, value)

    def send_json(self, method: str, path: str, body=None, token=None, timeout: float = REQUEST_TIMEOUT_SECONDS):
        """Returns the status and the parsed answer, None when that is empty."""
        if self.sock is None:
            self.connect()
        self.sock.settimeout(timeout)
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.request(method, path, None if body is None else json.dumps(body).encode(), headers)
        response = self.getresponse()
        content = response.read()
        try:
            return response.status, json.loads(content) if content else None
        except ValueError:
            raise DeviceError(f"The device gave an answer that is not JSON (HTTP {response.status})") from None


def pairing_code(certificate: str, computer_nonce: str, device_nonce: str) -> str:
    """The code both sides show. Someone between them has another certificate, so the codes differ."""
    digest = hashlib.sha256(bytes.fromhex(certificate + computer_nonce + device_nonce)).digest()
    return f"{int.from_bytes(digest[:8], 'big') % 1_000_000:06d}"


class Devices:
    """The devices this computer is approved on, and the one in use by this session."""

    def __init__(self, store: Store, on_tools_changed):
        self.store = store
        self.on_tools_changed = on_tools_changed
        self.current_id = store.read()["last"]
        self.pending = {}  # device ID -> what was asked: "code", "pairingId" and the "device" to save once approved
        self.lock = threading.Lock()

    def current(self):
        """The device in use as saved, with its ID, or None."""
        saved = self.store.read()["devices"].get(self.current_id)
        return saved and {"id": self.current_id, **saved}

    def open(self, device: dict) -> Connection:
        """A checked connection to [device]: at a known address, else wherever a scan finds it."""
        known = [tuple(address) for address in device["addresses"]]
        connection = self._open_first(device, known)
        if connection is None:
            found = [tuple(entry["address"]) for entry in scan() if entry["id"] == device["id"]]
            connection = self._open_first(device, found)
        if connection is None:
            raise DeviceError(
                f"{device['name']} is not reachable. Check that its server is running and that it is on a "
                "network this computer reaches, then try again."
            )
        return connection

    def _open_first(self, device: dict, addresses: list):
        for address in addresses:
            connection = Connection(address, device["certificate"])
            try:
                connection.connect()
            except OSError:
                continue
            if [list(address)] != device["addresses"][:1]:
                self._remember_addresses(device["id"], [address])
            return connection
        return None

    def _remember_addresses(self, device_id: str, first: list) -> None:
        with self.store.change() as state:
            saved = state["devices"].get(device_id)
            if saved:
                merged = dict.fromkeys([tuple(address) for address in [*first, *saved["addresses"]]])
                saved["addresses"] = [list(address) for address in merged][:MAX_ADDRESSES]

    def request(self, device: dict, method: str, path: str, body=None, timeout: float = REQUEST_TIMEOUT_SECONDS):
        connection = self.open(device)
        try:
            status, answer = connection.send_json(method, path, body, device["token"], timeout)
        except FAILURES as failure:
            # Not sent again: the device may have done it already
            raise DeviceError(f"Lost the connection to {device['name']}: {failure}") from None
        finally:
            connection.close()
        if status == 401:
            self._forget(device)
            raise DeviceError(f"{device['name']} no longer accepts this computer. Call pair_device to ask again.")
        if status >= 400:
            raise DeviceError(f"{device['name']} answered with HTTP {status}: {answer}")
        return answer

    def _forget(self, device: dict) -> None:
        with self.store.change() as state:
            saved = state["devices"].get(device["id"])
            if saved and saved["token"] == device["token"]:  # another session may have been approved meanwhile
                del state["devices"][device["id"]]

    def refresh(self, device: dict) -> None:
        """Reads the device's name, addresses and tools, and tells the client when the tools changed."""
        about = self.request(device, "GET", "/device")
        port = self.store.read()["devices"][device["id"]]["addresses"][0][1]
        with self.store.change() as state:
            saved = state["devices"].get(device["id"])
            if saved:
                saved["name"] = about["name"]
                known = [tuple(address) for address in saved["addresses"]]
                # The one that just worked first, then those it has now, such as its Tailscale address
                merged = dict.fromkeys(known[:1] + [(host, port) for host in about["addresses"]] + known[1:])
                saved["addresses"] = [list(address) for address in merged][:MAX_ADDRESSES]
        listing = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "tools/list"}
        tools = self.request(device, "POST", "/mcp", listing, timeout=30)["result"]["tools"]
        if tools != self.store.tools(device["id"]):
            self.store.save_tools(device["id"], tools)
            self.on_tools_changed()

    def list(self) -> str:
        found = scan()
        saved = self.store.read()["devices"]
        names = {device_id: device["name"] for device_id, device in saved.items()}
        names.update({entry["id"]: entry["name"] for entry in found})
        if not names:
            return (
                "No device found. Its server must be running with Auto-discovery, on the same network as this computer."
            )
        lines = []
        for device_id, name in names.items():
            addresses = sorted({entry["address"][0] for entry in found if entry["id"] == device_id})
            facts = [
                "approved" if device_id in saved else "not approved yet",
                f"at {', '.join(addresses)}" if addresses else "did not answer now",
            ]
            if device_id == self.current_id and device_id in saved:
                facts.append("in use")
            # Quoted: anyone on the network can choose the name their device shows here
            lines.append(f"{json.dumps(name, ensure_ascii=False)} (ID {device_id}): {', '.join(facts)}")
        return "\n".join(lines)

    def pair(self, wanted: str = "") -> str:
        with self.lock:
            return self._pair(wanted)

    def _pair(self, wanted: str) -> str:
        saved = self.store.read()["devices"]
        asked = [{"id": key, "name": request["device"]["name"]} for key, request in self.pending.items()]
        chosen = self._match(wanted, asked)
        if chosen:
            return self._finish(chosen)
        chosen = self._match(wanted, [{"id": key, "name": value["name"]} for key, value in saved.items()])
        found = None
        if chosen:
            try:
                return self._use(chosen)
            except DeviceError:
                # An app that was installed again has another ID under the same name, and has to be asked
                found = scan()
                others = [entry for entry in found if entry["id"] not in saved]
                chosen = None if wanted == chosen else self._match(saved[chosen]["name"], others)
                if chosen is None:
                    raise
        found = scan() if found is None else found
        chosen = chosen or self._match(wanted, found)
        if chosen is None:
            raise DeviceError(f"Say which device. {self.list()}" if found else f"Not found. {self.list()}")
        if chosen in saved:
            return self._use(chosen)
        self._ask(chosen, [entry for entry in found if entry["id"] == chosen])
        return self._asking(chosen)

    def _asking(self, device_id: str) -> str:
        request = self.pending[device_id]
        return (
            f"{json.dumps(request['device']['name'], ensure_ascii=False)} is asking its user for approval. The code "
            f"is {request['code']}. Tell the user to check that the device shows the same code and to tap Approve only "
            "then. The request ends after 5 minutes. Call pair_device again only when the user says that the codes "
            "matched and they approved. If their device shows no request, another device is pretending to be it."
        )

    def _finish(self, device_id: str) -> str:
        """What came of the request. Only here, on a new call, is an approved device used: a fake one can approve
        itself, and only the user knows whether their own device asked them."""
        request = self.pending[device_id]
        device = request["device"]
        connection = Connection(device["addresses"][0], device["certificate"])
        try:
            answer = self._step(connection, "status", {"pairingId": request["pairingId"]})
        except FAILURES as failure:
            raise DeviceError(f"{device['name']} does not answer: {failure}. Try again.") from None
        finally:
            connection.close()
        if answer["state"] == "pending":
            return f"Not approved yet. {self._asking(device_id)}"
        del self.pending[device_id]
        if answer["state"] != "approved":
            outcome = "denied" if answer["state"] == "denied" else "not answered in time"
            raise DeviceError(f"The request was {outcome}. Call pair_device again only if the user wants to.")
        with self.store.change() as state:
            state["devices"][device_id] = {**device, "token": answer["token"]}
        return self._use(device_id)

    @staticmethod
    def _match(wanted: str, devices: list):
        """The ID of the one device [wanted] names, or of the only one when it is empty; None when not clear."""
        matches = {
            device["id"]
            for device in devices
            if not wanted or wanted == device["id"] or wanted.casefold() == device["name"].casefold()
        }
        return matches.pop() if len(matches) == 1 else None

    def _use(self, device_id: str) -> str:
        self.current_id = device_id
        with self.store.change() as state:
            state["last"] = device_id
        self.on_tools_changed()
        device = self.current()
        self.refresh(device)
        return f"Connected to {json.dumps(device['name'], ensure_ascii=False)}. Its tools are available now."

    def _ask(self, device_id: str, found: list) -> None:
        nonce = secrets.token_hex(32)
        ask = {
            "computerId": self.store.computer_id(),
            "name": socket.gethostname().split(".")[0][:64] or "Computer",
            "commitment": hashlib.sha256(bytes.fromhex(nonce)).hexdigest(),
        }
        for entry in found:
            connection = Connection(entry["address"])
            try:
                connection.connect()
                # The ID is the start of the certificate's hash: another device that only announces it is skipped
                if not connection.certificate.startswith(device_id):
                    continue
                started = self._step(connection, "start", ask)
                self._step(connection, "confirm", {"pairingId": started["pairingId"], "computerNonce": nonce})
            except FAILURES:
                continue
            finally:
                connection.close()
            code = pairing_code(connection.certificate, nonce, started["deviceNonce"])
            self.pending[device_id] = {
                "code": f"{code[:3]} {code[3:]}",
                "pairingId": started["pairingId"],
                "device": {
                    "name": started["deviceName"],
                    "certificate": connection.certificate,
                    "addresses": [entry["address"]],
                },
            }
            return
        raise DeviceError("The device was found but does not answer. Try again.")

    @staticmethod
    def _step(connection: Connection, step: str, body: dict) -> dict:
        status, answer = connection.send_json("POST", f"/pair/{step}", body)
        if status != 200:
            raise DeviceError(f"The device refused: {(answer or {}).get('error', f'HTTP {status}')}")
        return answer


# --- The MCP server on stdin and stdout ---


class Server:
    def __init__(self, store: Store, output=sys.stdout):
        self.output = output
        self.write_lock = threading.Lock()
        self.refreshing = threading.Lock()
        self.devices = Devices(store, lambda: self.send({"method": "notifications/tools/list_changed"}))
        self.session = uuid.uuid4().hex

    def send(self, message: dict) -> None:
        with self.write_lock:
            self.output.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            self.output.flush()

    def device_request_id(self, request_id) -> str:
        """Sessions on this computer share a token, so equal request IDs of two sessions must differ on the
        device: cancelling one would otherwise stop the other's call."""
        return f"{self.session}:{json.dumps(request_id)}"

    def handle(self, message: dict) -> None:
        method, request_id, params = message.get("method"), message.get("id"), message.get("params") or {}
        if method == "notifications/cancelled":
            self.in_background(self.cancel, params)
        elif request_id is None or method is None:
            return
        elif method == "initialize":
            wanted = params.get("protocolVersion")
            result = {
                "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "android-mcp", "version": "2.0.0"},
                "instructions": (
                    "Controls Android devices on the network. When only list_devices and pair_device are "
                    "available, no device is approved yet: call pair_device."
                ),
            }
            self.send({"id": request_id, "result": result})
        elif method == "ping":
            self.send({"id": request_id, "result": {}})
        elif method == "tools/list":
            # The remembered tools at once: the device may be asleep or away when a session starts
            device = self.devices.current()
            tools = self.devices.store.tools(device["id"]) if device else []
            self.send({"id": request_id, "result": {"tools": OWN_TOOLS + tools}})
            if device:
                self.in_background(self.refresh, device)
        elif method == "tools/call":
            self.in_background(self.call, request_id, params)
        else:
            self.send({"id": request_id, "error": {"code": -32601, "message": f"Unknown method {method}"}})

    @staticmethod
    def in_background(work, *arguments) -> None:
        threading.Thread(target=work, args=arguments, daemon=True).start()

    def refresh(self, device: dict) -> None:
        if not self.refreshing.acquire(blocking=False):
            return  # one at a time, or they pile up while the device is slow
        try:
            self.devices.refresh(device)
        except Exception as failure:  # noqa: BLE001 - the remembered tools stay, a call tells what is wrong
            log(f"Cannot read the tools: {failure}")
        finally:
            self.refreshing.release()

    def cancel(self, params: dict) -> None:
        device = self.devices.current()
        if device is None:
            return
        forwarded = {**params, "requestId": self.device_request_id(params.get("requestId"))}
        try:
            message = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": forwarded}
            self.devices.request(device, "POST", "/mcp", message)
        except DeviceError as failure:
            log(f"Cannot cancel: {failure}")

    def call(self, request_id, params: dict) -> None:
        try:
            answer = self.answer(request_id, params)
        except DeviceError as failure:
            answer = {"result": text_result(str(failure), is_error=True)}
        except Exception as failure:  # noqa: BLE001 - a call without an answer would leave the client waiting
            log(f"{type(failure).__name__}: {failure}")
            answer = {"result": text_result(f"Failed: {type(failure).__name__}: {failure}", is_error=True)}
        self.send({"id": request_id, **answer})

    def answer(self, request_id, params: dict) -> dict:
        name, arguments = params.get("name"), params.get("arguments") or {}
        if name == "list_devices":
            return {"result": text_result(self.devices.list())}
        if name == "pair_device":
            return {"result": text_result(self.devices.pair(arguments.get("device", "").strip()))}
        device = self.devices.current()
        if device is None:
            raise DeviceError("No device is approved yet. Call pair_device.")
        forwarded = {
            "jsonrpc": "2.0",
            "id": self.device_request_id(request_id),
            "method": "tools/call",
            "params": params,
        }
        answer = self.devices.request(device, "POST", "/mcp", forwarded, CALL_TIMEOUT_SECONDS)
        return {key: answer[key] for key in ("result", "error") if key in answer}


def text_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def main() -> None:
    data = os.environ.get("CLAUDE_PLUGIN_DATA") or pathlib.Path.home() / ".local" / "state" / "android-mcp"
    server = Server(Store(pathlib.Path(data)))
    for line in sys.stdin:
        if line.strip():
            server.handle(json.loads(line))


if __name__ == "__main__":
    main()
