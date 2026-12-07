#!/usr/bin/env python3
"""NsSystemDeliveryInfo (256-byte) builder.

Layout and signing are exactly nx2_pc_server.py's build_delivery_info():
a 224-byte body (DELIVERY_BODY_STRUCT) followed by HMAC-SHA256(body) made with
the 32-byte key extracted from the Switch 1 `ns` program (see keys.py).

The system_update_version written at body offset 0x0C comes from the catalog's
SystemUpdate meta extended data (`catalog.system_update.target_version_raw`).
The original code passes the version u32 through unchanged (nx2_pc_server.py
uses the meta version as-is; the C PrepareDeliveryInfo does the same), so the
conversion here is the identity on the raw u32.
"""

from __future__ import annotations

import hmac
import struct

from catalog import FirmwareCatalog

DELIVERY_BODY_STRUCT = struct.Struct("<IIB3xIQBBBBB3xQ184x")  # 224 bytes (0xE0)

RETAIL_OLD_SYSUP_ID = 0x0100000000000816
DEFAULT_VARIATION_ID = 12
DEFAULT_FIRMWARE_GROUP_ID = 8


def system_update_version_from_raw(target_version_raw: int) -> int:
    """Convert the raw u32 from the SystemUpdate meta extended data into the
    NsSystemDeliveryInfo system_update_version. The original implementation
    uses the value unchanged."""
    return target_version_raw & 0xFFFFFFFF


def build_delivery_info(catalog: FirmwareCatalog, hmac_key: bytes) -> bytes:
    """Build and sign the 256-byte NsSystemDeliveryInfo for `catalog`."""
    if len(hmac_key) != 32:
        raise ValueError(f"HMAC key must be 32 bytes, got {len(hmac_key)}")
    su = catalog.system_update
    if su is None:
        raise ValueError("Catalog has no SystemUpdate meta to build DeliveryInfo from")

    version = system_update_version_from_raw(su.target_version_raw)
    body = DELIVERY_BODY_STRUCT.pack(
        1,  # 0x00: system_delivery_protocol_version
        1,  # 0x04: application_delivery_protocol_version
        1 if catalog.has_exfat else 0,  # 0x08: has_exfat
        version,  # 0x0C: system_update_version
        RETAIL_OLD_SYSUP_ID,  # 0x10: old_system_update_id
        DEFAULT_VARIATION_ID,  # 0x18: firmware_variation_id
        DEFAULT_FIRMWARE_GROUP_ID,  # 0x19: updatable_firmware_group_id
        0,  # 0x1A: platform_region (0=Global)
        1,  # 0x1B: system_delivery_info_platform (1=Ounce)
        1,  # 0x1C: system_update_id_flag
        su.title_id,  # 0x20: system_update_id
    )
    assert len(body) == 0xE0
    tag = hmac.digest(hmac_key, body, "sha256")
    return body + tag
