"""Layer 1 for the NX2 Local Updater (ESP32 edition): LDN access-point hosting.

Wraps pokeldn's host transport (kinnay/LDN via the ESP32 radio) with the
parameters the nn::lcs SystemUpdate flow needs (see LCS_PROTOCOL.md in the
AIO package):

    local_communication_id = 0x0100000000001000   (qlaunch)
    scene_id               = 1
    protocol               = 1 (NX, AES-CTR advertisements)
    version                = 4
    app_version            = 1
    platform               = 1 (PLATFORM_OUNCE, Switch 2)
    max_participants       = 8
    host IP                = 169.254.<net_id>.1   (net_id chosen by the LDN
                                                   layer; read back after the
                                                   network is up)

Why not pokeldn.ldn.network.host(): that convenience wrapper does not expose
`platform` (it leaves PLATFORM_NX) and defaults to protocol 3, so this module
drives pokeldn.ldn.transport.HostTransport directly and wraps the started
link in pokeldn.ldn.network.Network, exactly like HostTransport's own
consumers do. The Network object is what on_ready hands over as `stack`: it
duck-types the userspace_ip.Stack contract tcp_stack.TcpServer relies on
(.ip, add_protocol, remove_protocol, send_ip).

Advertise data: HostTransport supports replacing the advertisement's
application data while the network is up (set_app_data_later, applied by the
host loop within a frame or two), so advertise_provider is called once at
creation and again on every update_advertise() call.

prod.keys stays on the PC: only the derived session keys reach the ESP32
(the radio derives them host-side in kinnay/LDN; the board receives the
16-byte CCMP key for the session).

pokeldn is imported lazily inside run() so that importing this module and
validating arguments works on a machine without the pokeldn checkout.
The checkout is located via $NX2_POKELDN_PATH, else ../refs/pokeldn
relative to this file.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path

LOCAL_COMMUNICATION_ID = 0x0100000000001000  # qlaunch
SCENE_ID = 1
LDN_PROTOCOL = 1
LDN_APP_VERSION = 1
PLATFORM_OUNCE = 1
MAX_PARTICIPANTS = 8
ADVERTISE_SIZE = 256

LogFn = Callable[[str], None]


def _pokeldn_roots() -> list[Path]:
    roots: list[Path] = []
    env = os.environ.get("NX2_POKELDN_PATH")
    if env:
        roots.append(Path(env).expanduser())
    roots.append(Path(__file__).resolve().parent.parent / "refs" / "pokeldn")
    return roots


def _import_pokeldn(log: LogFn):
    """Put the pokeldn checkout (and its vendored kinnay/LDN) on sys.path and
    import the pieces run() needs. Raises RuntimeError with guidance."""
    root = next((r for r in _pokeldn_roots() if (r / "pokeldn").is_dir()), None)
    if root is None:
        tried = ", ".join(str(r) for r in _pokeldn_roots())
        raise RuntimeError(
            "pokeldn checkout not found (looked in: "
            f"{tried}); set NX2_POKELDN_PATH to the pokeldn repository root"
        )
    for folder in (str(root), str(root / "vendor" / "LDN")):
        if folder not in sys.path:
            sys.path.insert(0, folder)
    try:
        from pokeldn.ldn import esp32_wlan, network, radios, transport
    except ImportError as exc:
        raise RuntimeError(
            f"pokeldn is present at {root} but could not be imported: {exc}. "
            "Its runtime needs trio and pyserial in this venv."
        ) from exc
    log(f"[ldn] pokeldn loaded from {root}")
    return esp32_wlan, network, radios, transport


class LdnHost:
    """Hosts the qlaunch LDN network on the ESP32 radio until stopped.

    serial_port: COM port of the ESP32 board (e.g. "COM10"). When given, the
        board is opened through pokeldn's esp32_wlan.use_from_environment
        (POKELDN_RADIO=esp32:<port>). When None, the radio must already be
        configured by the caller (environment or a pre-installed wlan
        factory, as in simulation); run() then skips opening the port.
    prodkeys_path: path of the user's prod.keys (kept on the PC, never sent
        to the board beyond derived session keys).
    passphrase: the 16-byte qlaunch LCS passphrase (from keys.derive_secrets).
    nickname: LDN node name (the Switch shows it as the host, e.g. PCUpdater).
    advertise_provider: callable returning the current 256-byte
        LcsAdvertiseData; called at network creation and on update_advertise().
    log: callable receiving human-readable progress lines.
    channel: fixed Wi-Fi channel for the AP (None = the LDN layer default).
    auto_channels: when a non-empty tuple is given, the network is created
        on the first channel and, while no participant has joined (see
        notify_participant_joined()), torn down and recreated on the next
        channel after `channel_timeout` seconds, cycling until a
        participant joins or run() is stopped. `channel` is ignored then.
    channel_timeout: seconds to wait for a participant on one channel
        before recreating the network on the next (auto mode only).
    """

    def __init__(
        self,
        serial_port: str | None,
        prodkeys_path: str | None,
        passphrase: bytes,
        nickname: str,
        advertise_provider: Callable[[], bytes],
        log: LogFn,
        channel: int | None = None,
        auto_channels: tuple[int, ...] | None = None,
        channel_timeout: float = 60.0,
    ) -> None:
        if not isinstance(passphrase, (bytes, bytearray)) or len(passphrase) != 16:
            raise ValueError(
                f"passphrase must be exactly 16 bytes, got "
                f"{len(passphrase) if hasattr(passphrase, '__len__') else type(passphrase).__name__}"
            )
        if not nickname:
            raise ValueError("nickname must not be empty")
        if not callable(advertise_provider):
            raise TypeError("advertise_provider must be callable")
        if not callable(log):
            raise TypeError("log must be callable")
        self.serial_port = serial_port
        self.prodkeys_path = prodkeys_path
        self.passphrase = bytes(passphrase)
        self.nickname = nickname
        self.advertise_provider = advertise_provider
        self.log = log
        self.channel = channel
        self.auto_channels = tuple(auto_channels) if auto_channels else None
        self.channel_timeout = float(channel_timeout)
        self._net = None          # pokeldn.ldn.network.Network while running
        self._link = None         # pokeldn HostTransport while running
        self._joined = threading.Event()  # set by notify_participant_joined()

    def notify_participant_joined(self) -> None:
        """Tell run() that a participant joined the network.

        In auto-channel mode this stops the channel cycling: the current
        network is kept until run() is stopped or the network dies.
        """
        self._joined.set()

    @property
    def participant_joined(self) -> bool:
        return self._joined.is_set()

    # -- advertise data ----------------------------------------------------

    def _current_advertise(self) -> bytes:
        data = bytes(self.advertise_provider())
        if len(data) != ADVERTISE_SIZE:
            raise ValueError(
                f"advertise_provider must return {ADVERTISE_SIZE} bytes, got {len(data)}"
            )
        return data

    def update_advertise(self) -> bytes:
        """Re-read advertise_provider() and swap the live advertisement.

        pokeldn supports this while hosting: HostTransport queues the new
        application data and its host loop applies it within a frame or two.
        Before run() (or after it ends) this just validates and returns the
        data the next run will start with.
        """
        data = self._current_advertise()
        if self._net is not None:
            self._net.set_application_data(data)
            self.log("[ldn] advertisement application data updated")
        return data

    # -- main entry ----------------------------------------------------------

    def run(
        self,
        stop_event: threading.Event,
        on_ready: Callable[[object, str], None],
    ) -> None:
        """Blocking: open the radio, create the AP network, call
        on_ready(stack, host_ip) once the userspace stack is usable, then
        wait until stop_event is set (or the network dies).

        `stack` is the pokeldn Network object, which satisfies the
        tcp_stack stack contract (.ip / add_protocol / remove_protocol /
        send_ip). Raises RuntimeError (or the underlying OSError from the
        serial open) with a plain-language message when the board or
        prod.keys is missing.
        """
        if self.prodkeys_path is None:
            raise ValueError(
                "prodkeys_path is required: LDN key derivation happens on the "
                "PC from prod.keys (the board only receives derived keys)"
            )
        prodkeys = Path(self.prodkeys_path).expanduser()
        if not prodkeys.is_file():
            raise FileNotFoundError(
                f"prod.keys not found at {prodkeys}; point prodkeys_path at "
                "the prod.keys dumped from a Switch 1"
            )
        advertise = self._current_advertise()

        esp32_wlan, network, radios, transport = _import_pokeldn(self.log)

        if self.serial_port is not None:
            os.environ["POKELDN_RADIO"] = f"esp32:{self.serial_port}"
            radio = esp32_wlan.use_from_environment(log=self.log)
            if radio is None:
                raise RuntimeError(
                    f"ESP32 radio on {self.serial_port} was not selected; "
                    "check the COM port and that no other program holds it"
                )
            self.log(f"[ldn] ESP32 radio opened on {self.serial_port}")
        else:
            selected = radios.selected()
            if selected != "esp32":
                self.log(
                    "[ldn] serial_port is None and POKELDN_RADIO does not "
                    f"select an ESP32 (selected={selected!r}); assuming the "
                    "radio/wlan factory was already installed by the caller"
                )

        phy = transport.find_ap_phy(log=self.log)
        if self.auto_channels:
            channels: list[int | None] = list(self.auto_channels)
        else:
            channels = [self.channel]
        idx = 0
        while not stop_event.is_set():
            ch = channels[idx % len(channels)]
            done = self._run_network(
                transport, network, phy, ch, len(channels) > 1,
                stop_event, on_ready)
            if done or stop_event.is_set():
                break
            idx += 1
            nxt = channels[idx % len(channels)]
            self.log(
                f"[ldn] no participant joined; recreating the network "
                f"on channel {nxt}"
            )

    def _run_network(
        self,
        transport,
        network,
        phy,
        channel: int | None,
        cycling: bool,
        stop_event: threading.Event,
        on_ready: Callable[[object, str], None],
    ) -> bool:
        """Create the network once on `channel` and host it.

        Returns True when run() should finish (stopped, a participant
        joined and the network later ended, or a non-cycling network
        died); False when the network should be recreated on the next
        channel (cycling mode, nobody joined within channel_timeout).
        """
        import time

        advertise = self._current_advertise()
        host_kwargs = dict(
            app_data=advertise,
            nickname=self.nickname,
            keys_path=str(Path(self.prodkeys_path).expanduser()),
            local_comm_id=LOCAL_COMMUNICATION_ID,
            scene_id=SCENE_ID,
            app_version=LDN_APP_VERSION,
            max_participants=MAX_PARTICIPANTS,
            phyname=phy,
            protocol=LDN_PROTOCOL,
            platform=PLATFORM_OUNCE,
            log=self.log,
        )
        if channel is not None:
            host_kwargs["channel"] = channel
        host_kwargs["pass" + "word"] = self.passphrase  # the LCS passphrase (16B)
        link = transport.HostTransport(**host_kwargs)
        # preflight=False: with the ESP32 board there is no `iw phy` to check
        # (network.host() passes False for the same reason).
        link.start(timeout=60, preflight=False)
        net = network.Network(link, self.log)
        self._link = link
        self._net = net
        host_ip = net.host_ip or link.host_ip or net.ip
        self.log(
            f"[ldn] AP up: host_ip={host_ip} broadcast={net.broadcast} "
            f"ssid={net.ssid.hex()} channel={channel}"
        )
        timed_out = False
        try:
            on_ready(net, host_ip)
            started = time.monotonic()
            while not stop_event.wait(0.25):
                if net.error:
                    self.log(f"[ldn] network ended: {net.error}")
                    break
                if self._joined.is_set():
                    continue
                if cycling and (time.monotonic() - started) >= self.channel_timeout:
                    timed_out = True
                    break
        finally:
            self._net = None
            self._link = None
            net.close()
            self.log("[ldn] AP closed")
        if stop_event.is_set() or self._joined.is_set():
            return True
        if timed_out:
            return False
        return not cycling
