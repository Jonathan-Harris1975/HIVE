"""Default-off outbound owner ciphertext relay, no listener or byte retention."""

from contextlib import contextmanager, suppress
from dataclasses import dataclass
import hashlib
import http.client
import logging
import math
import re
import socket
import ssl
import threading
import time

from ingestion_claims import json_bytes
from owner_delivery import MAX_CIPHERTEXT, OUTBOUND_CLIENT, PrivateOwnerDelivery, settings
from owner_delivery_evidence import ACCESS_ID, ACCESS_SECRET, ID, TOKEN, valid
from vault import Denied, strict_json
from work_custody import OWNER_FLAG

HOST = "hive-vault-release-relay.jonathan-harris.online"
CONTROL = "/v1/runtime-control"
UPLOAD = "/v1/runtime-ciphertext"
ROOTS = "/etc/ssl/certs/ca-certificates.crt"
RELAY_HOST = "HIVE_VAULT_OUTBOUND_RELEASE_RELAY_HOST"
RELAY_ACCESS_ID = "HIVE_VAULT_OUTBOUND_RELEASE_RELAY_ACCESS_ID"
RELAY_ACCESS_SECRET = "HIVE_VAULT_OUTBOUND_RELEASE_RELAY_ACCESS_SECRET"
FRAME_MAX = 512
ACK = b'{"status":"verified-ciphertext-handed-off"}'
TTL = 25
RECONNECT_START = 2
SESSION_MAX = 300
TICKET = re.compile(r"[0-9a-f]{64}")
QUIET = logging.Logger("hive-vault-outbound", logging.CRITICAL + 1)
QUIET.addHandler(logging.NullHandler())


class RelayDenied(Exception):
    def __init__(self):
        super().__init__("private ciphertext relay unavailable")


@dataclass(frozen=True, repr=False)
class RelayConfig:
    instance: str
    access_id: str
    access_secret: str
    bearer: str
    owner_receipts: bool = False

    def headers(self):
        return ({"X-Vault-Owner-Protocol": "offer-v1"} if self.owner_receipts else {}) | {
            "CF-Access-Client-Id": self.access_id,
            "CF-Access-Client-Secret": self.access_secret,
            "Authorization": "Bearer " + self.bearer,
        }


@dataclass(frozen=True, repr=False)
class Work:
    delivery_id: str
    epoch: str
    expires_at: int
    ticket: str


def parse_frame(frame, instance, now):
    if type(frame) is not str or len(frame) > FRAME_MAX or not frame.isascii():
        raise RelayDenied()
    raw = frame.encode("ascii")
    try:
        value = strict_json(raw)
        if (type(value) is not dict or set(value) != {"delivery_id", "epoch", "expires_at", "instance", "ticket"}
                or json_bytes(value) != raw or value["instance"] != instance
                or not valid(ID, value["delivery_id"]) or not valid(ID, value["epoch"])
                or not valid(TICKET, value["ticket"]) or type(value["expires_at"]) is not int
                or not now < value["expires_at"] <= now + TTL):
            raise RelayDenied()
        return Work(value["delivery_id"], value["epoch"], value["expires_at"], value["ticket"])
    except (Denied, TypeError, ValueError, RecursionError):
        raise RelayDenied() from None


def parse_offer(frame, instance, now):
    if type(frame) is not str or len(frame) > FRAME_MAX or not frame.isascii():
        raise RelayDenied()
    try:
        raw = frame.encode("ascii")
        value = strict_json(raw)
        if (set(value) != {"type", "delivery_id", "epoch", "expires_at", "instance", "offer_id"}
                or json_bytes(value) != raw or value["type"] != "offer"
                or value["instance"] != instance or not valid(ID, value["delivery_id"])
                or not valid(ID, value["epoch"]) or not valid(ID, value["offer_id"])
                or type(value["expires_at"]) is not int or not now < value["expires_at"] <= now + TTL):
            raise RelayDenied()
        return value
    except (Denied, ValueError, TypeError, RecursionError):
        raise RelayDenied() from None


def tls_context():
    # Deliberately do not use create_default_context() here because it may
    # consult SSLKEYLOGFILE. Pin the base image trust store, with host checking.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_verify_locations(cafile=ROOTS)
    return context


class ControlStop:
    """Own at most the one raw/TLS control socket until its context exits."""

    def __init__(self, event):
        self.event = event
        self.lock = threading.Lock()
        self.active = None

    def check(self):
        if self.event.is_set():
            raise RelayDenied()

    def attach(self, active):
        with self.lock:
            self.check()
            self.active = active

    def detach(self, active):
        with self.lock:
            if self.active is active:
                self.active = None

    def stop(self):
        with self.lock:
            active, self.active = self.active, None
            try:
                if active is not None:
                    # Close the live transport before publishing cancellation.
                    # An attaching replacement is fenced by this same lock.
                    with suppress(OSError):
                        active.shutdown(socket.SHUT_RDWR)
                    with suppress(OSError):
                        active.close()
            finally:
                self.event.set()


def direct_control_socket(cancel):
    cancel.check()
    deadline = time.monotonic() + 4
    # DNS can block in the host resolver. Its return must not start a socket
    # (or credential-bearing handshake) after ASGI shutdown.
    addresses = socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)
    cancel.check()
    for family, kind, protocol, _, address in addresses:
        cancel.check()
        left = deadline - time.monotonic()
        if left <= 0:
            break
        raw = socket.socket(family, kind, protocol)
        tls = None
        connected = False
        tcp_ready = False
        try:
            cancel.attach(raw)
            raw.settimeout(left)
            raw.connect(address)
            tcp_ready = True
            cancel.check()
            # Register the active TLS socket before any TLS I/O. Wrap may
            # transfer fd ownership while cancellation closes the raw socket.
            tls = tls_context().wrap_socket(raw, server_hostname=HOST, do_handshake_on_connect=False)
            cancel.attach(tls)
            left = deadline - time.monotonic()
            if left <= 0:
                raise RelayDenied()
            tls.settimeout(left)
            cancel.check()
            tls.do_handshake()
            cancel.check()
            connected = True
            return tls
        except OSError:
            cancel.check()
            if tcp_ready:
                # Do not try another endpoint after TLS/identity failed.
                raise
        finally:
            if not connected:
                cancel.detach(raw)
                raw.close()
                if tls is not None:
                    cancel.detach(tls)
                    tls.close()
    raise RelayDenied()


class Control:
    def __init__(self, ws, open_state):
        self.ws = ws
        self.open_state = open_state

    def live(self):
        return self.ws.protocol.state is self.open_state

    def read(self, timeout):
        return self.ws.recv(timeout=timeout)

    def send(self, frame):
        self.ws.send(frame)


@contextmanager
def control_link(config, *, cancel=None):
    # Explicit socket + established protocol handshake prevents the library's
    # redirect/reconnect/proxy convenience APIs from forwarding credentials.
    from websockets.client import ClientProtocol
    from websockets.protocol import State
    from websockets.sync.client import ClientConnection
    from websockets.uri import parse_uri

    cancel = cancel if cancel is not None else ControlStop(threading.Event())
    tls = direct_control_socket(cancel)
    try:
        cancel.check()
        tls.settimeout(None)
        ws = ClientConnection(tls, ClientProtocol(parse_uri("wss://" + HOST + CONTROL),
                                                  origin=None, extensions=None, subprotocols=None,
                                                  max_size=FRAME_MAX, logger=QUIET),
                              ping_interval=15, ping_timeout=8, close_timeout=1, max_queue=1)
        with ws:
            cancel.check()
            ws.handshake(additional_headers=config.headers(), user_agent_header=None, timeout=4)
            cancel.check()
            ws.start_keepalive()
            yield Control(ws, State.OPEN)
    finally:
        cancel.detach(tls)
        tls.close()


def read_ack(reply):
    def one(key, value):
        return reply.headers.get_all(key, []) == [value]
    if (reply.status != 200 or not one("Content-Type", "application/json") or not one("Cache-Control", "no-store")
            or not one("Content-Length", str(len(ACK)))
            or any(reply.headers.get_all(name) for name in ("Transfer-Encoding", "Content-Encoding", "Content-Range"))):
        raise RelayDenied()
    if reply.read(len(ACK) + 1) != ACK:
        raise RelayDenied()


def post_bytes(config, work, blob, guard, deadline):
    if type(blob) is not bytes or not 1 <= len(blob) <= MAX_CIPHERTEXT or not guard():
        raise RelayDenied()
    headers = config.headers() | {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(blob)),
        "Accept-Encoding": "identity",
        "X-Vault-Ticket": work.ticket,
        "X-Vault-Epoch": work.epoch,
        "X-Vault-Sha256": hashlib.sha256(blob).hexdigest(),
        "X-Vault-Release-State": "claim-consumed",
    }

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0 or not guard():
            raise RelayDenied()
        return min(seconds, 4)

    conn = http.client.HTTPSConnection(HOST, 443, timeout=remaining(), context=tls_context())
    stopped = threading.Event()
    watcher = None
    try:
        conn.connect()
        active_socket = conn.sock
        if active_socket is None:
            raise RelayDenied()

        def abort_on_close():
            while not stopped.wait(0.05):
                if time.monotonic() >= deadline or not guard():
                    with suppress(OSError):
                        active_socket.shutdown(socket.SHUT_RDWR)
                    return

        watcher = threading.Thread(target=abort_on_close, daemon=True)
        watcher.start()
        active_socket.settimeout(remaining())
        # http.client does not follow redirects or inherit proxy environment.
        # One POST only; no retry even on an uncertain write/response.
        conn.request("POST", UPLOAD, body=blob, headers=headers)
        active_socket.settimeout(remaining())
        with conn.getresponse() as reply:
            read_ack(reply)
        remaining()
    finally:
        stopped.set()
        conn.close()
        if watcher is not None:
            watcher.join(timeout=0.15)


class Runtime:
    def __init__(self, config, release, *, control=control_link, upload=post_bytes,
                 clock=time.time, monotonic=time.monotonic, fence=None):
        self.config = config
        self.release = release
        self.fence = fence
        self.control = control
        self.upload = upload
        self.clock = clock
        self.monotonic = monotonic
        self.stop_event = threading.Event()
        self.control_stop = ControlStop(self.stop_event)
        self.thread = None
        self.seen = {}

    def reserve(self, work):
        now = int(self.clock())
        expired = [key for key, until in self.seen.items() if until <= now]
        for key in expired:
            del self.seen[key]
        keys = (hashlib.sha256(work.ticket.encode("ascii")).digest(),
                hashlib.sha256(work.delivery_id.encode("ascii")).digest())
        if len(self.seen) >= 128 or any(key in self.seen for key in keys):
            raise RelayDenied()
        # Fold duplicate traffic before calling evidence. The durable evidence
        # lease and signed claim are authoritative across runtimes/restarts.
        for key in keys:
            self.seen[key] = now + 120

    def one(self):
        if self.stop_event.is_set():
            raise RelayDenied()
        # In selected offer-v1, an idle socket carries NO work authority.
        # A relay must not create a dispatch/ticket until the runtime has
        # independently admitted the precise offered delivery. The local gate
        # and durable begin are checked together when the offer arrives.
        selected = self.config.owner_receipts
        if selected and (self.fence is None or not self.fence.owner_ready()):
            raise RelayDenied()
        if not selected and self.fence is not None and self.fence.owner_receipts:
            raise RelayDenied()
        admission = self.fence.admit("owner-outbound") if self.fence is not None and not selected else None
        if not selected and self.fence is not None and admission is None:
            raise RelayDenied()
        try:
            with self.control(self.config, cancel=self.control_stop) as channel:
                end_control = self.monotonic() + SESSION_MAX
                while not self.stop_event.is_set() and self.monotonic() < end_control and channel.live():
                    if selected and not self.fence.owner_ready():
                        return
                    try:
                        frame = channel.read(timeout=1)
                        break
                    except TimeoutError:
                        continue
                else:
                    return
                if selected:
                    offer = parse_offer(frame, self.config.instance, int(self.clock()))
                    admission = self.fence.admit("owner-outbound", offer["delivery_id"])
                    if admission is None or not channel.live() or self.clock() >= offer["expires_at"]:
                        raise RelayDenied()
                    accept = {"type": "accept", "offer_id": offer["offer_id"], **admission.document()}
                    channel.send(json_bytes(accept).decode("ascii"))
                    # No claim/provider effect before a committed dispatch
                    # from the independent trusted relay. A lost, duplicate,
                    # malformed or mismatched response remains durably held.
                    accepted = None
                    while channel.live() and not self.stop_event.is_set() and self.clock() < offer["expires_at"] and self.monotonic() < end_control:
                        try:
                            accepted = channel.read(timeout=1)
                            break
                        except TimeoutError:
                            continue
                    if accepted is None:
                        raise RelayDenied()
                    work = parse_frame(accepted, self.config.instance, int(self.clock()))
                    if (work.delivery_id != offer["delivery_id"] or work.epoch != offer["epoch"]
                            or work.expires_at > offer["expires_at"]):
                        raise RelayDenied()
                else:
                    work = parse_frame(frame, self.config.instance, int(self.clock()))
                deadline = self.monotonic() + (work.expires_at - self.clock())

                def command_live():
                    return (not self.stop_event.is_set() and channel.live() and self.monotonic() < deadline
                            and self.clock() < work.expires_at and self.monotonic() < end_control)

                if not command_live():
                    raise RelayDenied()
                self.reserve(work)
                blob, window = self.release(work.delivery_id)

                def transfer_live():
                    return command_live() and window.live(int(self.clock()))

                if not transfer_live() or type(blob) is not bytes or not 1 <= len(blob) <= MAX_CIPHERTEXT:
                    raise RelayDenied()
                end_transfer = min(deadline, self.monotonic() + window.ends_at - self.clock(), end_control)
                if not math.isfinite(end_transfer) or end_transfer <= self.monotonic():
                    raise RelayDenied()
                self.upload(self.config, work, blob, transfer_live, end_transfer)
                # End the connection after each attempt, never retaining bytes.
                return True
        finally:
            if self.fence is not None and admission is not None:
                # A post-admission disconnect/timeout or handoff ACK is not proof
                # that the remote lease/browser operation is terminal. Hold
                # durable work until an independent exact reconciliation.
                self.fence.settle(admission)

    def service_loop(self):
        delay = RECONNECT_START
        while not self.stop_event.is_set():
            started = self.monotonic()
            success = False
            try:
                success = self.one() is True
            except Exception:
                # No library exception contents: they may include TLS headers
                # or opaque IDs. A failed item is not ever retried here.
                pass
            if success or self.monotonic() - started > 20:
                delay = RECONNECT_START
            if self.stop_event.wait(delay):
                return
            delay = min(60, delay * 2)

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self.service_loop, daemon=True, name="private-vault-relay")
            self.thread.start()

    def stop(self):
        self.control_stop.stop()
        if self.thread is not None:
            self.thread.join(timeout=2)


def configured(env):
    if env.get(RELAY_HOST) != HOST or env.get(OWNER_FLAG, "0") not in {"0", "1"}:
        return None
    core = settings(env, mode="outbound")
    if core is None:
        return None
    access_id, access_secret, bearer = env.get(RELAY_ACCESS_ID), env.get(RELAY_ACCESS_SECRET), env.get(OUTBOUND_CLIENT)
    if (not valid(ACCESS_ID, access_id) or not valid(ACCESS_SECRET, access_secret) or not valid(TOKEN, bearer)
            or access_id in {env.get(k) for k in (
                "HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_ID", "HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_ID",
                "HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID", "HIVE_VAULT_INGESTION_CF_ACCESS_ID",
            )}
            or access_secret in {env.get(k) for k in (
                "HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_SECRET", "HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_SECRET",
                "HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET", "HIVE_VAULT_INGESTION_CF_ACCESS_SECRET",
            )}):
        return None
    return Runtime(RelayConfig(core.config.instance, access_id, access_secret, bearer, env.get(OWNER_FLAG) == "1"),
                   PrivateOwnerDelivery(core).process)
