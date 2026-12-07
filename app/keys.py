#!/usr/bin/env python3
"""RAM-only extraction of Nintendo Switch 1 system secrets (port of nx1_keys.py).

Extracts, in memory only, every secret nx2_ldn_server.py consumes, from a
user-supplied `prod.keys` and Switch 1 firmware (`16.0.0` - `23.5.0`, folder
or .zip):

  - `ns`      (0x010000000000001f): ns_hmac_key        32B SystemDeliveryInfo HMAC-SHA256 key
  - `qlaunch` (0x0100000000001000): lcs_passphrase     16B LCS LDN passphrase
  - `ldn`     (0x0100000000000018): ldn_advertise_source / ldn_data_source (16B each)
  - `es`      (0x0100000000000033): ldn_challenge_key  32B LDN challenge HMAC-SHA256 key
  - plus master_key_00 / aes_kek_generation_source / aes_key_generation_source
    taken directly from prod.keys (used by LDN key derivation).

No Nintendo keys or firmware assets are embedded, logged, or written to disk.
Requires the `cryptography` package for AES.
"""

from __future__ import annotations

import logging
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger("keys")

LDN_PROGRAM_ID = 0x0100000000000018
NS_PROGRAM_ID = 0x010000000000001F
ES_PROGRAM_ID = 0x0100000000000033
QLAUNCH_PROGRAM_ID = 0x0100000000001000


@dataclass
class Nx1Secrets:
    """In-memory secrets extracted from user-provided prod.keys and Switch 1 firmware."""

    ns_hmac_key: bytes
    lcs_passphrase: bytes
    ldn_advertise_source: bytes
    ldn_data_source: bytes
    ldn_challenge_key: bytes
    master_key_00: bytes
    aes_kek_generation_source: bytes
    aes_key_generation_source: bytes


def load_prod_keys(prod_keys_path: str | Path) -> dict[str, bytes]:
    """Parse a standard `prod.keys` file into a lowercase name -> bytes mapping."""
    path = Path(prod_keys_path)
    if not path.is_file():
        raise FileNotFoundError(f"prod.keys not found: {path}")
    keys: dict[str, bytes] = {}
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        k, v = [x.strip() for x in line.split("=", 1)]
        try:
            keys[k.lower()] = bytes.fromhex(v)
        except ValueError:
            pass
    return keys


def _require_cryptography() -> None:
    try:
        import cryptography  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "Python package 'cryptography' is required for Switch 1 secret extraction "
            "(install python3-cryptography)."
        ) from exc


def _aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(data) + enc.finalize()


def _aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return dec.update(data) + dec.finalize()


def _aes_xts_decrypt(data: bytes, header_key: bytes) -> bytes:
    k1, k2 = header_key[:16], header_key[16:]
    out = bytearray()
    for sec in range(len(data) // 0x200):
        t = int.from_bytes(_aes_ecb_encrypt(k2, sec.to_bytes(16, "big")), "little")
        blk = data[sec * 0x200 : (sec + 1) * 0x200]
        for j in range(0, 0x200, 16):
            tb = t.to_bytes(16, "little")
            x = bytes(a ^ b for a, b in zip(blk[j : j + 16], tb))
            y = _aes_ecb_decrypt(k1, x)
            out.extend(bytes(a ^ b for a, b in zip(y, tb)))
            carry = t >> 127
            t = ((t << 1) & ((1 << 128) - 1)) ^ (0x87 if carry else 0)
    return bytes(out)


def _aes_ctr_decrypt(data: bytes, key: bytes, upper_iv: int, aligned_off: int) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    iv = upper_iv.to_bytes(8, "big") + (aligned_off >> 4).to_bytes(8, "big")
    dec = Cipher(algorithms.AES(key), modes.CTR(iv)).decryptor()
    return dec.update(data) + dec.finalize()


def _lz4_decompress(src: bytes, dst_len: int) -> bytes:
    out = bytearray()
    si = 0
    n = len(src)
    while si < n:
        tok = src[si]
        si += 1
        lit = tok >> 4
        if lit == 15:
            while si < n:
                b = src[si]
                si += 1
                lit += b
                if b != 255:
                    break
        out.extend(src[si : si + lit])
        si += lit
        if si >= n:
            break
        off = src[si] | (src[si + 1] << 8)
        si += 2
        mlen = (tok & 0xF) + 4
        if (tok & 0xF) == 15:
            while si < n:
                b = src[si]
                si += 1
                mlen += b
                if b != 255:
                    break
        for _ in range(mlen):
            out.append(out[-off])
    if len(out) != dst_len:
        raise ValueError(f"LZ4 output size mismatch: {len(out)} != {dst_len}")
    return bytes(out)


def decode_pc_rel(text: bytes, text_va: int, pos: int) -> int | None:
    """Decode ARM64 ADR or ADRP+ADD / ADRP+LDR qN into target virtual address."""
    if pos + 4 > len(text):
        return None
    i0 = struct.unpack_from("<I", text, pos)[0]
    op = i0 & 0x9F000000
    imm = (((i0 >> 5) & 0x7FFFF) << 2) | ((i0 >> 29) & 3)
    if imm & (1 << 20):
        imm -= 1 << 21
    va = text_va + pos
    if op == 0x10000000:  # ADR
        return va + imm
    if op != 0x90000000:  # ADRP
        return None
    rd = i0 & 0x1F
    page = (va & ~0xFFF) + (imm << 12)
    for k in range(1, 7):
        if pos + k * 4 + 4 > len(text):
            break
        i1 = struct.unpack_from("<I", text, pos + k * 4)[0]
        if (i1 & 0xFFC00000) == 0x91000000 and ((i1 >> 5) & 0x1F) == rd:
            return page + ((i1 >> 10) & 0xFFF)
        if (i1 & 0xFFC00000) == 0x3DC00000 and ((i1 >> 5) & 0x1F) == rd:
            return page + (((i1 >> 10) & 0xFFF) << 4)
    return None


def _derive_kaek(keys: dict[str, bytes], kaek_type: int, key_idx: int) -> bytes:
    prefixes = ("key_area_key_application_", "key_area_key_ocean_", "key_area_key_system_")
    sources = (
        "key_area_key_application_source",
        "key_area_key_ocean_source",
        "key_area_key_system_source",
    )
    direct = keys.get(f"{prefixes[kaek_type]}{key_idx:02x}")
    if direct and len(direct) == 16:
        return direct
    master = keys.get(f"master_key_{key_idx:02x}")
    kaek_src = keys.get(sources[kaek_type])
    kek_src = keys.get("aes_kek_generation_source")
    key_src = keys.get("aes_key_generation_source")
    if not (master and kaek_src and kek_src and key_src):
        raise KeyError(
            f"Missing {prefixes[kaek_type]}{key_idx:02x} (or master_key_{key_idx:02x}) in prod.keys"
        )
    kek1 = _aes_ecb_decrypt(master, kaek_src)
    kek2 = _aes_ecb_decrypt(kek1, kek_src)
    return _aes_ecb_decrypt(kek2, key_src)


def _find_program_ncas(
    nx1_fw_path: Path, header_key: bytes, target_tids: set[int]
) -> dict[int, bytes]:
    """Scan a Switch 1 firmware dir or .zip once and collect raw Program NCAs by title ID."""
    found: dict[int, bytes] = {}

    def check_header(hdr_raw: bytes) -> int | None:
        if len(hdr_raw) < 0x400:
            return None
        dec = _aes_xts_decrypt(hdr_raw[:0x400], header_key)
        if dec[0x200:0x204] != b"NCA3" or dec[0x205] != 0:
            return None
        tid = struct.unpack_from("<Q", dec, 0x210)[0]
        return tid if tid in target_tids else None

    if nx1_fw_path.is_file() and nx1_fw_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(nx1_fw_path) as zf:
            for info in zf.infolist():
                if (
                    not info.filename.endswith(".nca")
                    or info.filename.endswith(".cnmt.nca")
                    or info.file_size < 0xC00
                ):
                    continue
                with zf.open(info) as f:
                    tid = check_header(f.read(0x400))
                if tid is not None:
                    found[tid] = zf.read(info)
                    if len(found) == len(target_tids):
                        break
    elif nx1_fw_path.is_dir():
        for p in sorted(nx1_fw_path.rglob("*.nca")):
            if p.name.endswith(".cnmt.nca"):
                continue
            with p.open("rb") as f:
                tid = check_header(f.read(0x400))
            if tid is not None:
                found[tid] = p.read_bytes()
                if len(found) == len(target_tids):
                    break
    else:
        raise FileNotFoundError(f"Switch 1 firmware path must be directory or .zip: {nx1_fw_path}")

    missing = target_tids - set(found.keys())
    if missing:
        miss_str = ", ".join(f"0x{t:016x}" for t in sorted(missing))
        raise FileNotFoundError(f"Missing Switch 1 Program NCA(s) [{miss_str}] in {nx1_fw_path}")
    return found


def _load_main_nso_segments(
    nca: bytes, keys: dict[str, bytes], header_key: bytes, label: str
) -> tuple[bytes, int, bytes, int]:
    """Decrypt a Program NCA's ExeFS `main` NSO and return (text, text_va, ro, ro_va)."""
    hdr = _aes_xts_decrypt(nca[:0xC00], header_key)
    kg = max(hdr[0x206], hdr[0x220])
    key_idx = 0 if kg <= 1 else kg - 1
    kaek_type = hdr[0x207]

    sec0_start = struct.unpack_from("<I", hdr, 0x240)[0] * 0x200
    fs_hdr = hdr[0x400:0x600]
    fs_type, hash_type, crypt_type = fs_hdr[2], fs_hdr[3], fs_hdr[4]
    if fs_type != 1 or crypt_type not in (1, 3):
        raise ValueError(f"Unsupported {label} NCA section 0 (fs={fs_type} crypt={crypt_type})")

    pfs0_rel = 0
    if hash_type == 2:
        lcnt = struct.unpack_from("<I", fs_hdr, 0x2C)[0]
        pfs0_rel, _ = struct.unpack_from("<QQ", fs_hdr, 0x30 + (lcnt - 1) * 16)
    pfs0_abs = sec0_start + pfs0_rel

    if crypt_type == 3:
        kaek = _derive_kaek(keys, kaek_type, key_idx)
        ctr_key = _aes_ecb_decrypt(kaek, hdr[0x320:0x330])
        upper_iv = struct.unpack_from("<Q", fs_hdr, 0x140)[0]

        def read_pfs0(rel: int, ln: int) -> bytes:
            a = pfs0_abs + rel
            al = a & ~0xF
            ld = a - al
            sz = (ln + ld + 0xF) & ~0xF
            return _aes_ctr_decrypt(nca[al : al + sz], ctr_key, upper_iv, al)[ld : ld + ln]
    else:
        def read_pfs0(rel: int, ln: int) -> bytes:
            a = pfs0_abs + rel
            return nca[a : a + ln]

    pfs_hdr = read_pfs0(0, 16)
    if pfs_hdr[:4] != b"PFS0":
        raise ValueError(f"Failed decrypting {label} ExeFS PFS0 (prod.keys mismatch?)")
    nf, stsz = struct.unpack_from("<II", pfs_hdr, 4)
    meta = read_pfs0(16, nf * 24 + stsz)
    strtab = meta[nf * 24 :]
    dbase = 16 + nf * 24 + stsz

    main_rel = None
    for i in range(nf):
        foff, _fsz, noff = struct.unpack_from("<QQI", meta, i * 24)
        if strtab[noff:].split(b"\x00", 1)[0] == b"main":
            main_rel = dbase + foff
            break
    if main_rel is None:
        raise ValueError(f"Missing 'main' NSO in {label} ExeFS")

    nh = read_pfs0(main_rel, 0x100)
    if nh[:4] != b"NSO0":
        raise ValueError(f"Invalid NSO0 magic in {label} main")
    flags = struct.unpack_from("<I", nh, 0x0C)[0]
    t_off, t_va, t_mem = struct.unpack_from("<III", nh, 0x10)
    r_off, r_va, r_sz = struct.unpack_from("<III", nh, 0x20)
    t_cmp, r_cmp = struct.unpack_from("<II", nh, 0x60)

    t_raw = read_pfs0(main_rel + t_off, t_cmp if (flags & 1) else t_mem)
    text = _lz4_decompress(t_raw, t_mem) if (flags & 1) else t_raw
    r_raw = read_pfs0(main_rel + r_off, r_cmp if (flags & 2) else r_sz)
    ro = _lz4_decompress(r_raw, r_sz) if (flags & 2) else r_raw
    return text, t_va, ro, r_va


def _scan_ns_hmac_key(text: bytes, t_va: int, ro: bytes, r_va: int) -> bytes:
    """Locate 32-byte SystemDeliveryInfo HMAC-SHA256 key via Result 0x74610."""
    cands: list[bytes] = []
    for pos in range(0, len(text) - 4, 4):
        i0, i1 = struct.unpack_from("<II", text, pos)
        if (i0 & 0xFFFFFFE0) == 0x5288C200 and (i1 & 0xFFFFFFE0) == 0x72A000E0 and (i0 & 0x1F) == (i1 & 0x1F):
            for back in range(1, 49):
                if pos < back * 4:
                    break
                tgt = decode_pc_rel(text, t_va, pos - back * 4)
                if tgt is not None and r_va <= tgt and tgt + 32 <= r_va + len(ro):
                    val = ro[tgt - r_va : tgt - r_va + 32]
                    if val not in cands:
                        cands.append(val)
    if len(cands) != 1:
        raise RuntimeError(f"Expected 1 unique hmac_key candidate in ns .text, found {len(cands)}")
    return cands[0]


def _is_short_ascii_cstr(buf: bytes, off: int, max_len: int = 16) -> bool:
    n = 0
    while n < max_len and off + n < len(buf) and buf[off + n] != 0:
        b = buf[off + n]
        if b < 0x20 or b > 0x7E:
            return False
        n += 1
    return 3 <= n < max_len and off + n < len(buf) and buf[off + n] == 0


def _scan_lcs_passphrase(text: bytes, t_va: int, ro: bytes, r_va: int) -> bytes:
    """Port of key_extractor.c KeyExtractorGetLcsPassphrase() using LdnSecurityConfig 0x100001."""
    vals: list[bytes] = []
    for pos in range(0, len(text) - 4, 4):
        i0, i1 = struct.unpack_from("<II", text, pos)
        if (i0 & 0xFFFFFFE0) == 0x52800020 and (i1 & 0xFFFFFFE0) == 0x72A00200 and (i0 & 0x1F) == (i1 & 0x1F):
            for k in range(2, 20):
                if pos + k * 4 + 4 > len(text):
                    break
                tgt = decode_pc_rel(text, t_va, pos + k * 4)
                if tgt is not None and r_va <= tgt and tgt + 16 <= r_va + len(ro):
                    off = tgt - r_va
                    if _is_short_ascii_cstr(ro, off, 16):
                        continue
                    val = ro[off : off + 16]
                    if val not in vals:
                        vals.append(val)
                    break
    if len(vals) != 1:
        raise RuntimeError(f"Expected 1 unique lcs_passphrase candidate in qlaunch .text, found {len(vals)}")
    return vals[0]


def _scan_ldn_sources(text: bytes, t_va: int, ro: bytes, r_va: int) -> tuple[bytes, bytes]:
    """Extract (ldn_advertise_source, ldn_data_source) from ldn main NSO (HOS 17.0.0 - 23.5.0)."""
    # HOS 20.0.0+ pattern: `adr/adrp x?, src` -> `mov w2, #0x10` -> ... -> `mov w1, #0x40`
    seq: list[bytes] = []
    for pos in range(0, len(text) - 4, 4):
        if struct.unpack_from("<I", text, pos)[0] == 0x52800801:  # mov w1, #0x40
            for k in range(1, 18):
                if pos < k * 4:
                    break
                if struct.unpack_from("<I", text, pos - k * 4)[0] == 0x52800202:  # mov w2, #0x10
                    for m in range(1, 4):
                        if pos - (k + m) * 4 < 0:
                            break
                        tgt = decode_pc_rel(text, t_va, pos - (k + m) * 4)
                        if tgt is not None and r_va <= tgt and tgt + 16 <= r_va + len(ro):
                            val = ro[tgt - r_va : tgt - r_va + 16]
                            if val not in seq:
                                seq.append(val)
                            break
                    break
    if len(seq) == 2:
        return seq[0], seq[1]

    # Fallback for HOS 17.0.0 - 19.0.0 where sources are loaded into registers via `ldp xN, x8, [x8]`
    # in adjacent DeriveKey calls (advertise precedes data).
    cands: list[bytes] = []
    for pos in range(0, len(text) - 12, 4):
        tgt = decode_pc_rel(text, t_va, pos)
        if tgt is None or not (r_va <= tgt and tgt + 16 <= r_va + len(ro)):
            continue
        has_ldp_x8 = any(
            (struct.unpack_from("<I", text, pos + k * 4)[0] & 0xFFC003FF) == 0xA9400108
            or struct.unpack_from("<I", text, pos + k * 4)[0] in (0xA9402109, 0xA940210B)
            for k in range(1, 8)
            if pos + k * 4 < len(text)
        )
        has_size_20 = any(
            struct.unpack_from("<I", text, pos + k * 4)[0] in (0x52800401, 0x52800403, 0xF0000A2A, 0xB0000348)
            for k in range(1, 12)
            if pos + k * 4 < len(text)
        )
        if has_ldp_x8 and has_size_20:
            val = ro[tgt - r_va : tgt - r_va + 16]
            if val not in cands:
                cands.append(val)
    if len(cands) == 2:
        return cands[0], cands[1]

    raise RuntimeError(
        f"Failed to uniquely locate ldn advertise/data sources (found {len(seq)} / fallback {len(cands)})"
    )


def _scan_es_challenge_key(text: bytes, t_va: int, ro: bytes, r_va: int) -> bytes:
    """Extract 32-byte retail LDN Challenge HMAC-SHA256 key from es main NSO (`mov w3, #0xd0` + `mov w5, #0x20`)."""
    cands: list[bytes] = []
    for pos in range(0, len(text) - 16, 4):
        if struct.unpack_from("<I", text, pos)[0] != 0x52801A03:  # mov w3, #0xd0 (ChallengeResponse body)
            continue
        if not any(
            struct.unpack_from("<I", text, pos + k * 4)[0] == 0x52800405  # mov w5, #0x20 (32-byte key len)
            for k in range(1, 6)
            if pos + k * 4 < len(text)
        ):
            continue
        # Scan backwards: the closest 32B PC-rel load before the call is the retail key (dev key precedes it).
        for k in range(1, 40):
            if pos < k * 4:
                break
            tgt = decode_pc_rel(text, t_va, pos - k * 4)
            if tgt is not None and r_va <= tgt and tgt + 32 <= r_va + len(ro):
                val = ro[tgt - r_va : tgt - r_va + 32]
                if val not in cands:
                    cands.append(val)
                break
    if len(cands) != 1:
        raise RuntimeError(f"Expected 1 unique challenge_key candidate in es .text, found {len(cands)}")
    return cands[0]


def _validated_header_key(keys: dict[str, bytes], prod_keys_path: Path) -> bytes:
    header_key = keys.get("header_key")
    if not header_key or len(header_key) != 32:
        raise ValueError(f"Missing 32-byte header_key in {prod_keys_path}")
    return header_key


def extract_hmac_key_from_nx1(prod_keys_path: str | Path, nx1_fw_path: str | Path) -> bytes:
    """Extract only the 32-byte SystemDeliveryInfo HMAC-SHA256 key in RAM from Switch 1 ns NCA."""
    _require_cryptography()
    prod_keys_path = Path(prod_keys_path)
    nx1_fw_path = Path(nx1_fw_path)
    keys = load_prod_keys(prod_keys_path)
    header_key = _validated_header_key(keys, prod_keys_path)

    ncas = _find_program_ncas(nx1_fw_path, header_key, {NS_PROGRAM_ID})
    t, t_va, ro, r_va = _load_main_nso_segments(ncas[NS_PROGRAM_ID], keys, header_key, "ns")
    key = _scan_ns_hmac_key(t, t_va, ro, r_va)
    LOG.info("Extracted 32-byte SystemDeliveryInfo HMAC key in RAM from Switch 1 ns NCA")
    return key


def derive_secrets(prodkeys_path: str | Path, nx1_fw_folder: str | Path) -> Nx1Secrets:
    """Extract all Switch 1 LDN/LCS/ns secrets in RAM from prod.keys and NX1 firmware.

    `nx1_fw_folder` may be a firmware directory or a .zip of it, as in nx1_keys.py.
    Raises FileNotFoundError for missing inputs / missing program NCAs and
    ValueError for missing or malformed prod.keys entries.
    """
    _require_cryptography()
    prodkeys_path = Path(prodkeys_path)
    nx1_fw_path = Path(nx1_fw_folder)
    keys = load_prod_keys(prodkeys_path)
    header_key = _validated_header_key(keys, prodkeys_path)

    for req in ("master_key_00", "aes_kek_generation_source", "aes_key_generation_source"):
        val = keys.get(req)
        if not val or len(val) != 16:
            raise ValueError(f"Missing 16-byte '{req}' in {prodkeys_path}")

    ncas = _find_program_ncas(
        nx1_fw_path,
        header_key,
        {NS_PROGRAM_ID, QLAUNCH_PROGRAM_ID, LDN_PROGRAM_ID, ES_PROGRAM_ID},
    )

    t_ns, va_ns, ro_ns, rva_ns = _load_main_nso_segments(ncas[NS_PROGRAM_ID], keys, header_key, "ns")
    ns_hmac = _scan_ns_hmac_key(t_ns, va_ns, ro_ns, rva_ns)

    t_ql, va_ql, ro_ql, rva_ql = _load_main_nso_segments(
        ncas[QLAUNCH_PROGRAM_ID], keys, header_key, "qlaunch"
    )
    lcs_pass = _scan_lcs_passphrase(t_ql, va_ql, ro_ql, rva_ql)

    t_ldn, va_ldn, ro_ldn, rva_ldn = _load_main_nso_segments(ncas[LDN_PROGRAM_ID], keys, header_key, "ldn")
    adv_src, data_src = _scan_ldn_sources(t_ldn, va_ldn, ro_ldn, rva_ldn)

    t_es, va_es, ro_es, rva_es = _load_main_nso_segments(ncas[ES_PROGRAM_ID], keys, header_key, "es")
    chal_key = _scan_es_challenge_key(t_es, va_es, ro_es, rva_es)

    LOG.info(
        "Extracted NX1 secrets in RAM: ns_hmac=%dB lcs_pass=%dB ldn_src=%dB/%dB es_chal=%dB",
        len(ns_hmac), len(lcs_pass), len(adv_src), len(data_src), len(chal_key),
    )
    return Nx1Secrets(
        ns_hmac_key=ns_hmac,
        lcs_passphrase=lcs_pass,
        ldn_advertise_source=adv_src,
        ldn_data_source=data_src,
        ldn_challenge_key=chal_key,
        master_key_00=keys["master_key_00"],
        aes_kek_generation_source=keys["aes_kek_generation_source"],
        aes_key_generation_source=keys["aes_key_generation_source"],
    )


# Backwards-compatible alias matching nx1_keys.py's name.
extract_all_nx1_secrets = derive_secrets
