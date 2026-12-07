"""Unit test for ldn_host channel handling (auto cycling + fixed channel).

pokeldn is replaced with fakes (ldn_host._import_pokeldn is patched), so
the test needs no ESP32 and no pokeldn checkout. It verifies:
- auto mode creates the network on 1, then recreates on 6, 11, 1...
  while nobody joins (short channel_timeout),
- notify_participant_joined() stops the cycling,
- fixed mode creates the network exactly once, with that channel.

Run: .venv/bin/python app/test_ldn_channel.py
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ldn_host  # noqa: E402

FAILURES = []


def check(cond: bool, label: str) -> None:
    print(("[PASS] " if cond else "[FAIL] ") + label)
    if not cond:
        FAILURES.append(label)


CREATED: list[int | None] = []


class FakeLink:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.host_ip = "169.254.7.1"
        CREATED.append(kwargs.get("channel"))

    def start(self, timeout=None, preflight=None):
        pass


class FakeNet:
    def __init__(self, link, log):
        self.host_ip = link.host_ip
        self.broadcast = "169.254.255.255"
        self.ssid = b"\x00" * 16
        self.ip = link.host_ip
        self.error = None

    def set_application_data(self, data):
        pass

    def close(self):
        pass


def fake_import(log):
    transport = SimpleNamespace(
        find_ap_phy=lambda log=None: "phy0",
        HostTransport=FakeLink,
    )
    network = SimpleNamespace(Network=FakeNet)
    radios = SimpleNamespace(selected=lambda: "esp32")
    return SimpleNamespace(), network, radios, transport


ldn_host._import_pokeldn = fake_import

with tempfile.TemporaryDirectory() as td:
    keys = Path(td) / "prod.keys"
    keys.write_bytes(b"dummy")

    def make_host(**kw):
        return ldn_host.LdnHost(
            serial_port=None,
            prodkeys_path=str(keys),
            passphrase=b"\x00" * 16,
            nickname="PCUpdater",
            advertise_provider=lambda: bytes(256),
            log=lambda _msg: None,
            **kw,
        )

    # ---- auto cycling: 1 -> 6 -> 11 -> 1 ... until joined ----
    CREATED.clear()
    host = make_host(auto_channels=(1, 6, 11), channel_timeout=0.3)
    stop = threading.Event()
    ready_ips: list[str] = []
    t = threading.Thread(
        target=host.run, args=(stop, lambda stack, ip: ready_ips.append(ip)),
        daemon=True)
    t.start()
    deadline = time.monotonic() + 5
    while len(CREATED) < 4 and time.monotonic() < deadline:
        time.sleep(0.05)
    check(CREATED[:4] == [1, 6, 11, 1],
          f"auto mode cycles channels 1,6,11,1 (got {CREATED[:4]})")
    check(len(ready_ips) >= 4, "on_ready fired for every recreation")
    host.notify_participant_joined()
    count_after_join = len(CREATED)
    time.sleep(1.0)
    check(len(CREATED) == count_after_join,
          "cycling stops once a participant joined")
    stop.set()
    t.join(timeout=5)
    check(not t.is_alive(), "run() returns after stop (auto)")

    # ---- fixed channel: exactly one creation, with channel=6 ----
    CREATED.clear()
    host = make_host(channel=6)
    stop = threading.Event()
    t = threading.Thread(
        target=host.run, args=(stop, lambda stack, ip: None), daemon=True)
    t.start()
    time.sleep(0.8)
    check(CREATED == [6], f"fixed mode creates once on channel 6 (got {CREATED})")
    stop.set()
    t.join(timeout=5)
    check(not t.is_alive(), "run() returns after stop (fixed)")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S)")
    sys.exit(1)
print("ALL TESTS PASSED")
