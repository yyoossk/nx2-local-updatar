"""NX2LocalUpdatar - Windows + ESP32 (prototype, web UI, 12 languages).

Server + orchestration. Radio/LDN is handled by pokeldn on an ESP32
board; this process hosts the LCS lobby (TCP 55555) and the nim content
delivery (TCP 55556) on the pokeldn userspace IP stack.

The UI is a single HTML page served by a small local HTTP server
(Python standard library only), in the same style as the kaiHEN
Installer page: the page is split into four page-* sections that are
shown one at a time with the Back / Next-step buttons at the bottom
(page number shown between them): page 1 connects the ESP32, page 2
installs the radio firmware, page 3 selects and verifies the files,
page 4 delivers (with the carrier and channel choices). A log with a
copy button stays visible under the navigation row on every page, fed
live over Server-Sent Events. All UI text is keyed in the I18N table
below (12 languages); the default language is the system language
(see detect_language()). Descriptive texts keep one sentence per line
in every language.

Because the UI runs in a browser, files and folders are chosen by
pasting their paths into text fields; the server checks each path and
reports back whether it exists.

Settings (file paths, nickname, COM port, carrier, channel, language)
are stored as JSON in settings.json under %APPDATA%\\nx2-local-updatar
on Windows, or ~/.config/nx2-local-updatar elsewhere. Only paths are
stored, never key material.
"""

from __future__ import annotations

import json
import locale
import os
import queue
import re
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pokeldn_fetch  # noqa: E402
import updater  # noqa: E402
from version import VERSION  # noqa: E402
from catalog import FirmwareCatalog, _parse_cnmt # noqa: E402
from delivery_info import build_delivery_info # noqa: E402
from keys import derive_secrets # noqa: E402
from lcs_host import LcsHostServer, build_lcs_advertise_data # noqa: E402
from nim_server import NimServer # noqa: E402
from tcp_stack import TcpServer # noqa: E402

APP_NAME = "NX2LocalUpdatar"
WEB_PORT_FIRST = 47931
WEB_PORT_TRIES = 20
LCS_PORT = 55555
NIM_PORT = 55556
AUTO_CHANNELS = (1, 6, 11)
CHANNEL_TIMEOUT = 60.0
EXTRACT_GUIDE_URL = "https://yyoossk.blogspot.com/2021/02/xcixcznspnszidfwnxfileviewer.html"
KEYS_GUIDE_URL = "https://yyoossk.blogspot.com/2019/03/lockpicklockpickrcm.html"
BACKUP_GUIDE_URL = "https://yyoossk.blogspot.com/2020/08/nspdb-installer.html"
NACP_DISPLAY_VERSION_OFFSET = 0x3060
NACP_DISPLAY_VERSION_SIZE = 16
ESPRESSIF_VID = 0x303A   # native USB of ESP32-S2/S3/C3/C6
UART_BRIDGE_VID = 0x1A86 # common USB-serial bridge chips (CH340/CH9102...)


def _esptool_cmd() -> list[str]:
    """Command prefix for esptool: the bundled esptool.exe when frozen,
    otherwise the current interpreter's esptool module."""
    if getattr(sys, "frozen", False):
        return [os.path.join(sys._MEIPASS, "esptool.exe")]
    return [sys.executable, "-m", "esptool"]


def settings_path() -> Path:
    """Where settings.json lives (per-user app data, paths only)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "nx2-local-updatar" / "settings.json"
    return Path.home() / ".config" / "nx2-local-updatar" / "settings.json"


def load_settings() -> dict:
    try:
        return json.loads(settings_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(data: dict) -> None:
    path = settings_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def read_carrier_folder(folder: str | Path) -> dict:
    """Read carrier values from an already-extracted game folder.

    Recursively searches `folder` for a plain-text .cnmt and a
    control.nacp. The .cnmt is parsed with catalog._parse_cnmt (the
    firmware catalog's own parser); the display version comes from the
    NACP display-version field (offset 0x3060, 16 bytes). Returns
    {title_id, version, display_version, size} where size is the sum of
    the CNMT content entries. Raises ValueError with a plain reason
    when something needed is missing or unparsable. No XCI/NSP
    extraction is done here.
    """
    root = Path(folder)
    if not root.is_dir():
        raise ValueError(f"folder not found: {root}")
    cnmt_paths = sorted(
        p for p in root.rglob("*") if p.is_file() and p.name.lower().endswith(".cnmt")
    )
    if not cnmt_paths:
        raise ValueError("no .cnmt file found in the folder")
    parsed = None
    last_error: Exception | None = None
    for path in cnmt_paths:
        try:
            parsed = _parse_cnmt(path.read_bytes(), path.name)
            break
        except ValueError as exc:
            last_error = exc
    if parsed is None:
        raise ValueError(f"could not parse any .cnmt: {last_error}")
    title_id, version, _mtype, _attr, _mcnt, _ext, content_entries, _meta = parsed
    total_size = sum(ce.size for ce in content_entries)
    nacp_paths = sorted(
        p for p in root.rglob("*") if p.is_file() and p.name.lower() == "control.nacp"
    )
    if not nacp_paths:
        raise ValueError("control.nacp not found in the folder")
    raw = nacp_paths[0].read_bytes()
    field = raw[NACP_DISPLAY_VERSION_OFFSET:
                NACP_DISPLAY_VERSION_OFFSET + NACP_DISPLAY_VERSION_SIZE]
    if len(field) < NACP_DISPLAY_VERSION_SIZE:
        raise ValueError("control.nacp is too small to hold a display version")
    display_version = field.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    return {
        "title_id": title_id,
        "version": version,
        "display_version": display_version,
        "size": total_size,
    }


LANGS = ["ja", "en", "fr", "de", "it", "es", "ru", "pt", "pl", "ko", "zh-Hans", "zh-Hant"]
LANG_NAMES = {
"ja": "日本語", "en": "English", "fr": "Français", "de": "Deutsch",
"it": "Italiano", "es": "Español", "ru": "Русский", "pt": "Português",
"pl": "Polski", "ko": "한국어", "zh-Hans": "简体中文", "zh-Hant": "繁體中文",
}

I18N: dict[str, dict[str, str]] = {
'ja': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (試作)',
'language': '言語',
'step1_title': 'ステップ1: ESP32 の接続',
'step1_desc': 'ESP32 ボードを USB ケーブルで PC に接続し、COM ポートを選んで「接続確認」を押してください。\nチップの種類と、pokeldn radio ファームウェアが書き込み済みかどうかを確認します。',
'port_label': 'COM ポート',
'rescan_btn': '再検出',
'check_btn': '接続確認',
'ports_found': '検出した COM ポート: {ports}',
'ports_none': 'COM ポートが見つかりません',
'check_running': '接続を確認しています…',
'check_no_port': '先に COM ポートを選んでください。',
'check_chip_ok': 'チップを検出しました: {chip}',
'check_chip_ng': 'チップを検出できませんでした。\n接続と COM ポートを確認してください。',
'check_radio_ok': 'pokeldn radio ファームウェアが応答しました (バージョン {version})。',
'check_radio_ng': 'チップは検出できましたが、pokeldn radio ファームウェアが応答しません。\n未書き込みの可能性があります。\nステップ2へ進んでください。',
'result_pending': '未確認',
'unsupported_warning': 'ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 は使えません。\nESP32-H2 には Wi-Fi 自体が搭載されていません。',
'supported_list': '使えるチップ: 初代 ESP32 (USBシリアル変換経由)、ESP32-S2 (ネイティブUSBのみ)、ESP32-S3 (ネイティブUSB／シリアル変換)、ESP32-C3 (ネイティブUSB／シリアル変換)、ESP32-C6 (ネイティブUSB／シリアル変換)',
'recommend_note': 'おすすめ: 第一のおすすめは ESP32-S3 です (ネイティブUSBで約880KB/s、この用途では最速クラス)。\nESP32-C3 / C6 も実用できます (約880KB/s級)。\n初代 ESP32 はシリアル変換経由では非常に遅く、771MB の配信には不向きです (使えますが非推奨)。\nESP32-S2 はネイティブUSB のみ対応です。',
'step2_title': 'ステップ2: ESP32 へインストール',
'step2_desc': 'お使いのチップに対応する radio ファームウェア (.bin) を選び、「ESP32へ書き込み」を押してください。\n書き込みには数十秒かかります。',
'step2_files': 'チップ別のファイル: 初代 ESP32 = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'ファームウェア (.bin)',
'browse_btn': '参照',
'flash_btn': 'ESP32へ書き込み',
'flash_need': 'COM ポートと.bin ファイルを指定してください。',
'flash_running': 'esptool で {img} を {port} へ書き込んでいます (オフセット 0x0)…',
'flash_done': '書き込みが完了しました。\nステップ1の接続確認で radio の応答を確認してください。',
'flash_ng': '書き込みに失敗しました (終了コード {code})。\nログを確認してください。',
'flash_error': '書き込みに失敗しました: {error}',
'step3_desc': '配信に使うファイルを指定してください。\n検証はステップ3で行います。',
'keys_label': 'prod.keys',
'nx1_label': 'Switch 1 FW フォルダ',
'nx2_label': 'Switch 2 FW フォルダ (23.0.1)',
'step3_note': 'ファームウェアと鍵はこのソフトには同梱されません。\n各自で用意したダンプを使ってください。\nSwitch 2 側は 23.0.1 ちょうどのダンプを使ってください。\nそれ以外のバージョンは使わないでください。',
'step4_desc': '「検証」を押すと、Switch 2 ファームウェアの索引化とハッシュ確認、Switch 1 側からの秘密抽出を行い、配信の準備が整ったかどうかを表示します。',
'verify_btn': '検証',
'verify_need_nx2': 'Switch 2 FW フォルダが未指定です。',
'verify_index_error': '索引化に失敗しました: {error}',
'verify_su_missing': 'SystemUpdate メタ (0100000000000816) が見つかりません。',
'verify_su_found': 'SystemUpdate を検出: 要求バージョン {raw} (参考表示 {ver})',
'verify_stats': 'コンテンツ {count} 件 / 合計 {mib} MiB / ハッシュ不一致で除外 {errors} 件',
'verify_secrets_ok': '秘密抽出に成功しました (HMAC鍵・LCSパスフレーズ)。',
'verify_secrets_ng': '秘密抽出に失敗しました: {error}',
'verify_secrets_skip': 'prod.keys / Switch 1 FW が未指定のため秘密抽出を省略しました (配信には必要です)。',
'ready_ok': '配信の準備ができました。\nステップ4へ進んでください。',
'ready_missing': 'まだ準備ができていません。\n不足: {items}',
'miss_verify': 'ファームウェアの検証',
'miss_su': 'SystemUpdate メタ',
'miss_secrets': '秘密抽出',
'step5_note': 'Switch 2 本体で「ローカル通信」を使う更新を選び、本体を ESP32 の近くに置いてください。\n配信は約771MBで、15分以上かかります。\n配信中は本体の電源を切らないでください。',
'nick_label': 'ニックネーム',
'start_btn': '配信開始',
'stop_btn': '停止',
'status_idle': '待機中',
'status_creating': 'LDN ネットワークを作成しています…',
'status_waiting': '参加待ち (ホスト {ip}) — Switch 2 の「ローカル通信で更新」から接続してください',
'status_lobby': 'LCS ロビー処理中…',
'status_sending': 'ファームウェア配信中…',
'status_progress': 'ファームウェア配信中… 本体報告 {mib} MiB',
'start_need_verify': '先にステップ3で検証を行ってください。',
'start_need_secrets': '秘密抽出が済んでいません (prod.keys と Switch 1 FW が必要です)。',
'start_need_carrier': 'キャリアが未設定です (展開済みフォルダから読み取ってください)。',
'sdi_error': 'SystemDeliveryInfo の構築に失敗しました: {error}',
'ldn_ready': '[配信] LDN ネットワーク作成完了。\nホストIP {ip}',
'ldn_ended': '[配信] LDN ホストが終了しました: {error}',
'lcs_connected': '[LCS] Switch 2 が接続しました ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] 切断しました',
'lcs_error': '[LCS] エラー: {error}',
'nim_connected': '[nim] 配信接続 ({ip})',
'nim_done': '[nim] 配信セッションが終了しました',
'nim_error': '[nim] エラー: {error}',
'stopped_msg': '[配信] 停止しました',
'log_title': 'ログ',
'copy_log': 'ログをコピー',
'log_copied': 'ログをクリップボードにコピーしました',
'boot_note_files': '※ prod.keys・ファームウェアは同梱されません。\n各自で用意してください。',
'boot_note_radio': '※ ESP32 の radio ファームウェアは pokeldn のリリース済みイメージ (.bin) を使います。',
'page3_title': 'ステップ3: ファイルの指定と検証',
'page4_title': 'ステップ4: 配信',
'nav_prev': '前へ',
'nav_next': '次のステップへ',
'page_indicator': '{cur} / {total}',
'carrier_title': 'キャリア',
'carrier_desc': 'キャリアとは、ローカル通信のセッションに使うゲームのことです。\nSwitch 2 はそのゲームとしてセッションに参加します。\nそのため、タイトルIDとバージョンが、本体に入っているゲームと一致する必要があります。\nそのゲームの展開済みフォルダを指定して「読み取る」を押すと、値が読み込まれます。\nこのソフトは XCI/NSP の展開は行いません。\n展開済みのファイルだけを読み込みます。',
'carrier_folder_label': '展開済みフォルダ',
'carrier_read_btn': '読み取る',
'carrier_read_ok': 'タイトルID {tid} / バージョン {ver} / 表示バージョン {disp} / 合計 {mib} MiB',
'carrier_read_ng': 'キャリアの読み取りに失敗しました: {error}',
'carrier_pending': '未読み取り',
'extract_link_label': '展開方法はこちら',
'backup_link_label': 'ゲームのバックアップ方法はこちら',
'keys_link_label': 'キーの取得方法はこちら',
'channel_label': 'チャンネル',
'channel_auto': '自動',
'status_completed': '配信が完了しました',
'delivery_completed': '[配信] 配信が完了しました',
'verify_exfat_yes': 'exFAT: 対応あり',
'verify_exfat_no': 'exFAT: 対応なし',
},
'en': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (Prototype)',
'language': 'Language',
'step1_title': 'Step 1: Connect the ESP32',
'step1_desc': 'Connect the ESP32 board to the PC with a USB cable, select its COM port, and press "Check connection".\nThis detects the chip type and whether the pokeldn radio firmware is already flashed.',
'port_label': 'COM port',
'rescan_btn': 'Rescan',
'check_btn': 'Check connection',
'ports_found': 'COM ports found: {ports}',
'ports_none': 'No COM ports found',
'check_running': 'Checking the connection...',
'check_no_port': 'Select a COM port first.',
'check_chip_ok': 'Chip detected: {chip}',
'check_chip_ng': 'Could not detect a chip.\nCheck the cable and the COM port.',
'check_radio_ok': 'The pokeldn radio firmware responded (version {version}).',
'check_radio_ng': 'A chip was detected, but the pokeldn radio firmware did not respond.\nIt may not be flashed yet - continue to Step 2.',
'result_pending': 'Not checked yet',
'unsupported_warning': 'Warning: The ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 cannot be used.\nThe ESP32-H2 has no Wi-Fi at all.',
'supported_list': 'Supported chips: original ESP32 (via a USB-to-serial adapter), ESP32-S2 (native USB only), ESP32-S3 (native USB / serial adapter), ESP32-C3 (native USB / serial adapter), ESP32-C6 (native USB / serial adapter)',
'recommend_note': 'Recommended: The ESP32-S3 is the first choice (about 880 KB/s over native USB, the fastest class for this use).\nThe ESP32-C3 / C6 are also practical (about 880 KB/s class).\nThe original ESP32 over a serial adapter is very slow and is not suited to the 771 MB transfer (usable, but not recommended).\nThe ESP32-S2 works with native USB only.',
'step2_title': 'Step 2: Install to the ESP32',
'step2_desc': 'Select the radio firmware (.bin) that matches your chip and press "Flash to ESP32".\nFlashing takes a few dozen seconds.',
'step2_files': 'File for each chip: original ESP32 = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'Firmware (.bin)',
'browse_btn': 'Browse',
'flash_btn': 'Flash to ESP32',
'flash_need': 'Select a COM port and a.bin file first.',
'flash_running': 'Writing {img} to {port} with esptool (offset 0x0)...',
'flash_done': 'Flash completed.\nRun the connection check in Step 1 to confirm the radio responds.',
'flash_ng': 'Flash failed (exit code {code}).\nSee the log.',
'flash_error': 'Flash failed: {error}',
'step3_desc': 'Select the files used for delivery.\nThey are checked in Step 3.',
'keys_label': 'prod.keys',
'nx1_label': 'Switch 1 firmware folder',
'nx2_label': 'Switch 2 firmware folder (23.0.1)',
'step3_note': 'Note: Firmware and keys are not included with this software.\nUse dumps you prepared yourself.\nFor the Switch 2, use a dump of exactly version 23.0.1 - do not use any other version.',
'step4_desc': 'Press "Verify" to index and hash-check the Switch 2 firmware and to extract the secrets from the Switch 1 side.\nThe result shows whether everything is ready for delivery.',
'verify_btn': 'Verify',
'verify_need_nx2': 'The Switch 2 firmware folder is not set.',
'verify_index_error': 'Indexing failed: {error}',
'verify_su_missing': 'SystemUpdate metadata (0100000000000816) was not found.',
'verify_su_found': 'SystemUpdate found: required version {raw} (shown as {ver})',
'verify_stats': 'Contents: {count} items / total {mib} MiB / excluded for hash mismatch: {errors}',
'verify_secrets_ok': 'Secret extraction succeeded (HMAC key, LCS passphrase).',
'verify_secrets_ng': 'Secret extraction failed: {error}',
'verify_secrets_skip': 'prod.keys / Switch 1 firmware not set; secret extraction skipped (required for delivery).',
'ready_ok': 'Ready to deliver.\nContinue to Step 4.',
'ready_missing': 'Not ready yet.\nMissing: {items}',
'miss_verify': 'firmware verification',
'miss_su': 'SystemUpdate metadata',
'miss_secrets': 'secret extraction',
'step5_note': 'Note: On the Switch 2, choose the update that uses local communication, and keep the console near the ESP32.\nThe transfer is about 771 MB and takes at least about 15 minutes.\nDo not turn off the power during the transfer.',
'nick_label': 'Nickname',
'start_btn': 'Start delivery',
'stop_btn': 'Stop',
'status_idle': 'Idle',
'status_creating': 'Creating the LDN network...',
'status_waiting': 'Waiting for the Switch 2 (host {ip}) - connect from the Switch 2 update via local communication.',
'status_lobby': 'LCS lobby in progress...',
'status_sending': 'Delivering firmware...',
'status_progress': 'Delivering firmware... console reported {mib} MiB',
'start_need_verify': 'Run the verification in Step 3 first.',
'start_need_secrets': 'Secret extraction has not completed (prod.keys and Switch 1 firmware are required).',
'start_need_carrier': 'No carrier is set (load one from an extracted folder first).',
'sdi_error': 'Failed to build SystemDeliveryInfo: {error}',
'ldn_ready': '[Delivery] LDN network created.\nHost IP {ip}',
'ldn_ended': '[Delivery] LDN host ended: {error}',
'lcs_connected': '[LCS] Switch 2 connected ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] Disconnected',
'lcs_error': '[LCS] Error: {error}',
'nim_connected': '[nim] Delivery connection ({ip})',
'nim_done': '[nim] Delivery session finished',
'nim_error': '[nim] Error: {error}',
'stopped_msg': '[Delivery] Stopped',
'log_title': 'Log',
'copy_log': 'Copy log',
'log_copied': 'Log copied to the clipboard',
'boot_note_files': 'Note: prod.keys and firmware are not included.\nPrepare your own.',
'boot_note_radio': 'Note: For the ESP32 radio firmware, use a released pokeldn image (.bin).',
'page3_title': 'Step 3: Select files and verify',
'page4_title': 'Step 4: Deliver',
'nav_prev': 'Back',
'nav_next': 'Next step',
'page_indicator': '{cur} / {total}',
'carrier_title': 'Carrier',
'carrier_desc': 'The carrier is the game used for the local communication session.\nThe Switch 2 joins the session as that game.\nSo its title ID and version must match the game installed on the console.\nPoint to that game\'s extracted folder and press "Load" to read the values.\nThis software does not extract XCI/NSP files.\nIt only reads files that are already extracted.',
'carrier_folder_label': 'Extracted folder',
'carrier_read_btn': 'Load',
'carrier_read_ok': 'Title ID {tid} / version {ver} / display version {disp} / total {mib} MiB',
'carrier_read_ng': 'Failed to read the carrier: {error}',
'carrier_pending': 'Not loaded yet',
'extract_link_label': 'How to extract',
'backup_link_label': 'How to back up a game',
'keys_link_label': 'How to get the keys',
'channel_label': 'Channel',
'channel_auto': 'Auto',
'status_completed': 'Delivery completed',
'delivery_completed': '[Delivery] Delivery completed',
'verify_exfat_yes': 'exFAT: supported',
'verify_exfat_no': 'exFAT: not supported',
},
'fr': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (Prototype)',
'language': 'Langue',
'step1_title': "Étape 1 : Connecter l'ESP32",
'step1_desc': 'Connectez la carte ESP32 au PC avec un câble USB, sélectionnez son port COM, puis appuyez sur « Vérifier la connexion ».\nCela détecte le type de puce et si le firmware radio pokeldn est déjà installé.',
'port_label': 'Port COM',
'rescan_btn': 'Réanalyser',
'check_btn': 'Vérifier la connexion',
'ports_found': 'Ports COM détectés : {ports}',
'ports_none': 'Aucun port COM trouvé',
'check_running': 'Vérification de la connexion...',
'check_no_port': "Sélectionnez d'abord un port COM.",
'check_chip_ok': 'Puce détectée : {chip}',
'check_chip_ng': 'Impossible de détecter une puce.\nVérifiez le câble et le port COM.',
'check_radio_ok': 'Le firmware radio pokeldn a répondu (version {version}).',
'check_radio_ng': "Une puce a été détectée, mais le firmware radio pokeldn n'a pas répondu.\nIl n'est peut-être pas encore installé - passez à l'étape 2.",
'result_pending': 'Pas encore vérifié',
'unsupported_warning': "Attention : Les ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 ne peuvent pas être utilisés.\nL'ESP32-H2 n'a pas de Wi-Fi du tout.",
'supported_list': 'Puces compatibles : ESP32 original (via un adaptateur USB-série), ESP32-S2 (USB natif uniquement), ESP32-S3 (USB natif / adaptateur série), ESP32-C3 (USB natif / adaptateur série), ESP32-C6 (USB natif / adaptateur série)',
'recommend_note': "Recommandé : L'ESP32-S3 est le premier choix (environ 880 Ko/s en USB natif, la classe la plus rapide pour cet usage).\nLes ESP32-C3 / C6 sont aussi pratiques (classe environ 880 Ko/s).\nL'ESP32 original via un adaptateur série est très lent et ne convient pas au transfert de 771 Mo (utilisable, mais non recommandé).\nL'ESP32-S2 ne fonctionne qu'en USB natif.",
'step2_title': "Étape 2 : Installer sur l'ESP32",
'step2_desc': "Sélectionnez le firmware radio (.bin) correspondant à votre puce et appuyez sur « Écrire sur l'ESP32 ».\nL'écriture prend quelques dizaines de secondes.",
'step2_files': 'Fichier par puce : ESP32 original = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'Firmware (.bin)',
'browse_btn': 'Parcourir',
'flash_btn': "Écrire sur l'ESP32",
'flash_need': "Sélectionnez d'abord un port COM et un fichier .bin.",
'flash_running': 'Écriture de {img} vers {port} avec esptool (décalage 0x0)...',
'flash_done': "Écriture terminée.\nLancez la vérification de connexion à l'étape 1 pour confirmer que la radio répond.",
'flash_ng': "Échec de l'écriture (code de sortie {code}).\nVoir le journal.",
'flash_error': "Échec de l'écriture : {error}",
'step3_desc': "Sélectionnez les fichiers utilisés pour la livraison.\nIls sont vérifiés à l'étape 3.",
'keys_label': 'prod.keys',
'nx1_label': 'Dossier du firmware Switch 1',
'nx2_label': 'Dossier du firmware Switch 2 (23.0.1)',
'step3_note': "Remarque : Le firmware et les clés ne sont pas inclus dans ce logiciel.\nUtilisez des dumps que vous avez préparés vous-même.\nPour la Switch 2, utilisez un dump de la version 23.0.1 exactement - n'utilisez aucune autre version.",
'step4_desc': 'Appuyez sur « Vérifier » pour indexer et contrôler les hachages du firmware Switch 2 et extraire les secrets du côté Switch 1.\nLe résultat indique si tout est prêt pour la livraison.',
'verify_btn': 'Vérifier',
'verify_need_nx2': "Le dossier du firmware Switch 2 n'est pas défini.",
'verify_index_error': "Échec de l'indexation : {error}",
'verify_su_missing': 'Métadonnées SystemUpdate (0100000000000816) introuvables.',
'verify_su_found': 'SystemUpdate trouvé : version requise {raw} (affichée {ver})',
'verify_stats': 'Contenus : {count} éléments / total {mib} Mio / exclus pour hachage non concordant : {errors}',
'verify_secrets_ok': 'Extraction des secrets réussie (clé HMAC, phrase de passe LCS).',
'verify_secrets_ng': "Échec de l'extraction des secrets : {error}",
'verify_secrets_skip': 'prod.keys / firmware Switch 1 non définis ; extraction des secrets ignorée (requise pour la livraison).',
'ready_ok': "Prêt pour la livraison.\nPassez à l'étape 4.",
'ready_missing': 'Pas encore prêt.\nManquant : {items}',
'miss_verify': 'vérification du firmware',
'miss_su': 'métadonnées SystemUpdate',
'miss_secrets': 'extraction des secrets',
'step5_note': "Remarque : Sur la Switch 2, choisissez la mise à jour utilisant la communication locale et gardez la console près de l'ESP32.\nLe transfert fait environ 771 Mo et prend au moins environ 15 minutes.\nN'éteignez pas la console pendant le transfert.",
'nick_label': 'Pseudonyme',
'start_btn': 'Commencer la livraison',
'stop_btn': 'Arrêter',
'status_idle': 'En attente',
'status_creating': 'Création du réseau LDN...',
'status_waiting': 'En attente de la Switch 2 (hôte {ip}) - connectez-vous depuis la mise à jour par communication locale de la Switch 2.',
'status_lobby': 'Salon LCS en cours...',
'status_sending': 'Livraison du firmware...',
'status_progress': 'Livraison du firmware... la console a signalé {mib} Mio',
'start_need_verify': "Lancez d'abord la vérification à l'étape 3.",
'start_need_secrets': "L'extraction des secrets n'est pas terminée (prod.keys et le firmware Switch 1 sont requis).",
'start_need_carrier': "Aucun porteur n'est défini (lisez-en un depuis un dossier extrait).",
'sdi_error': 'Échec de la construction de SystemDeliveryInfo : {error}',
'ldn_ready': "[Livraison] Réseau LDN créé.\nIP de l'hôte {ip}",
'ldn_ended': "[Livraison] L'hôte LDN s'est arrêté : {error}",
'lcs_connected': '[LCS] Switch 2 connectée ({ip})',
'lcs_join': '[LCS] JOIN : {name}',
'lcs_left': '[LCS] Déconnectée',
'lcs_error': '[LCS] Erreur : {error}',
'nim_connected': '[nim] Connexion de livraison ({ip})',
'nim_done': '[nim] Session de livraison terminée',
'nim_error': '[nim] Erreur : {error}',
'stopped_msg': '[Livraison] Arrêtée',
'log_title': 'Journal',
'copy_log': 'Copier le journal',
'log_copied': 'Journal copié dans le presse-papiers',
'boot_note_files': 'Remarque : prod.keys et le firmware ne sont pas inclus.\nPréparez les vôtres.',
'boot_note_radio': "Remarque : Pour le firmware radio de l'ESP32, utilisez une image pokeldn publiée (.bin).",
'page3_title': 'Étape 3 : Sélectionner les fichiers et vérifier',
'page4_title': 'Étape 4 : Livrer',
'nav_prev': 'Retour',
'nav_next': 'Étape suivante',
'page_indicator': '{cur} / {total}',
'carrier_title': 'Porteur',
'carrier_desc': "Le porteur est le jeu utilisé pour la session de communication locale.\nLa Switch 2 rejoint la session en tant que ce jeu.\nSon ID de titre et sa version doivent donc correspondre au jeu installé sur la console.\nIndiquez le dossier extrait de ce jeu et appuyez sur « Lire » pour lire les valeurs.\nCe logiciel n'extrait pas les fichiers XCI/NSP.\nIl lit uniquement des fichiers déjà extraits.",
'carrier_folder_label': 'Dossier extrait',
'carrier_read_btn': 'Lire',
'carrier_read_ok': 'ID de titre {tid} / version {ver} / version affichée {disp} / total {mib} Mio',
'carrier_read_ng': 'Échec de la lecture du porteur : {error}',
'carrier_pending': 'Pas encore lu',
'extract_link_label': 'Comment extraire',
'backup_link_label': 'Comment sauvegarder un jeu',
'keys_link_label': 'Comment obtenir les clés',
'channel_label': 'Canal',
'channel_auto': 'Auto',
'status_completed': 'Livraison terminée',
'delivery_completed': '[Livraison] Livraison terminée',
'verify_exfat_yes': 'exFAT : pris en charge',
'verify_exfat_no': 'exFAT : non pris en charge',
},
'de': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (Prototyp)',
'language': 'Sprache',
'step1_title': 'Schritt 1: ESP32 verbinden',
'step1_desc': 'Verbinden Sie das ESP32-Board per USB-Kabel mit dem PC, wählen Sie seinen COM-Port und drücken Sie „Verbindung prüfen“.\nDabei werden der Chiptyp und erkannt, ob die pokeldn-Radio-Firmware bereits geschrieben ist.',
'port_label': 'COM-Port',
'rescan_btn': 'Erneut suchen',
'check_btn': 'Verbindung prüfen',
'ports_found': 'Gefundene COM-Ports: {ports}',
'ports_none': 'Keine COM-Ports gefunden',
'check_running': 'Verbindung wird geprüft...',
'check_no_port': 'Wählen Sie zuerst einen COM-Port.',
'check_chip_ok': 'Chip erkannt: {chip}',
'check_chip_ng': 'Kein Chip erkannt.\nPrüfen Sie Kabel und COM-Port.',
'check_radio_ok': 'Die pokeldn-Radio-Firmware hat geantwortet (Version {version}).',
'check_radio_ng': 'Ein Chip wurde erkannt, aber die pokeldn-Radio-Firmware hat nicht geantwortet.\nSie ist möglicherweise noch nicht geschrieben - fahren Sie mit Schritt 2 fort.',
'result_pending': 'Noch nicht geprüft',
'unsupported_warning': 'Achtung: ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 können nicht verwendet werden.\nDer ESP32-H2 hat überhaupt kein Wi-Fi.',
'supported_list': 'Unterstützte Chips: originaler ESP32 (über einen USB-Seriell-Adapter), ESP32-S2 (nur natives USB), ESP32-S3 (natives USB / Seriell-Adapter), ESP32-C3 (natives USB / Seriell-Adapter), ESP32-C6 (natives USB / Seriell-Adapter)',
'recommend_note': 'Empfehlung: Der ESP32-S3 ist die erste Wahl (etwa 880 KB/s über natives USB, die schnellste Klasse für diesen Zweck).\nESP32-C3 / C6 sind ebenfalls praktikabel (Klasse etwa 880 KB/s).\nDer originale ESP32 über einen Seriell-Adapter ist sehr langsam und für die 771-MB-Übertragung nicht geeignet (verwendbar, aber nicht empfohlen).\nDer ESP32-S2 funktioniert nur mit nativem USB.',
'step2_title': 'Schritt 2: Auf den ESP32 installieren',
'step2_desc': 'Wählen Sie die zu Ihrem Chip passende Radio-Firmware (.bin) und drücken Sie „Auf ESP32 schreiben“.\nDas Schreiben dauert einige zehn Sekunden.',
'step2_files': 'Datei je Chip: originaler ESP32 = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'Firmware (.bin)',
'browse_btn': 'Durchsuchen',
'flash_btn': 'Auf ESP32 schreiben',
'flash_need': 'Wählen Sie zuerst einen COM-Port und eine .bin-Datei.',
'flash_running': 'Schreibe {img} mit esptool auf {port} (Offset 0x0)...',
'flash_done': 'Schreiben abgeschlossen.\nPrüfen Sie mit der Verbindungsprüfung in Schritt 1, ob die Radio-Firmware antwortet.',
'flash_ng': 'Schreiben fehlgeschlagen (Exit-Code {code}).\nSiehe Protokoll.',
'flash_error': 'Schreiben fehlgeschlagen: {error}',
'step3_desc': 'Wählen Sie die für die Übertragung verwendeten Dateien.\nSie werden in Schritt 3 geprüft.',
'keys_label': 'prod.keys',
'nx1_label': 'Switch-1-Firmware-Ordner',
'nx2_label': 'Switch-2-Firmware-Ordner (23.0.1)',
'step3_note': 'Hinweis: Firmware und Schlüssel sind in dieser Software nicht enthalten.\nVerwenden Sie eigene Dumps.\nVerwenden Sie für die Switch 2 einen Dump von genau Version 23.0.1 - keine andere Version.',
'step4_desc': 'Drücken Sie „Prüfen“, um die Switch-2-Firmware zu indexieren und per Hash zu prüfen und die Geheimnisse von der Switch-1-Seite zu extrahieren.\nDas Ergebnis zeigt, ob alles für die Übertragung bereit ist.',
'verify_btn': 'Prüfen',
'verify_need_nx2': 'Der Switch-2-Firmware-Ordner ist nicht gesetzt.',
'verify_index_error': 'Indexierung fehlgeschlagen: {error}',
'verify_su_missing': 'SystemUpdate-Metadaten (0100000000000816) nicht gefunden.',
'verify_su_found': 'SystemUpdate gefunden: erforderliche Version {raw} (angezeigt als {ver})',
'verify_stats': 'Inhalte: {count} Einträge / gesamt {mib} MiB / wegen Hash-Abweichung ausgeschlossen: {errors}',
'verify_secrets_ok': 'Geheimnisse erfolgreich extrahiert (HMAC-Schlüssel, LCS-Passphrase).',
'verify_secrets_ng': 'Extraktion der Geheimnisse fehlgeschlagen: {error}',
'verify_secrets_skip': 'prod.keys / Switch-1-Firmware nicht gesetzt; Extraktion übersprungen (für die Übertragung erforderlich).',
'ready_ok': 'Bereit für die Übertragung.\nWeiter zu Schritt 4.',
'ready_missing': 'Noch nicht bereit.\nFehlend: {items}',
'miss_verify': 'Firmware-Prüfung',
'miss_su': 'SystemUpdate-Metadaten',
'miss_secrets': 'Geheimnis-Extraktion',
'step5_note': 'Hinweis: Wählen Sie auf der Switch 2 das Update über lokale Kommunikation und halten Sie die Konsole nahe am ESP32.\nDie Übertragung umfasst etwa 771 MB und dauert mindestens etwa 15 Minuten.\nSchalten Sie die Konsole während der Übertragung nicht aus.',
'nick_label': 'Nickname',
'start_btn': 'Übertragung starten',
'stop_btn': 'Stopp',
'status_idle': 'Bereit',
'status_creating': 'LDN-Netzwerk wird erstellt...',
'status_waiting': 'Warte auf die Switch 2 (Host {ip}) - verbinden Sie sich über das Update per lokaler Kommunikation der Switch 2.',
'status_lobby': 'LCS-Lobby läuft...',
'status_sending': 'Firmware wird übertragen...',
'status_progress': 'Firmware wird übertragen... Konsole meldet {mib} MiB',
'start_need_verify': 'Führen Sie zuerst die Prüfung in Schritt 3 aus.',
'start_need_secrets': 'Die Geheimnis-Extraktion ist nicht abgeschlossen (prod.keys und Switch-1-Firmware sind erforderlich).',
'start_need_carrier': 'Kein Carrier gesetzt (lesen Sie zuerst einen aus einem entpackten Ordner ein).',
'sdi_error': 'SystemDeliveryInfo konnte nicht erstellt werden: {error}',
'ldn_ready': '[Übertragung] LDN-Netzwerk erstellt.\nHost-IP {ip}',
'ldn_ended': '[Übertragung] LDN-Host beendet: {error}',
'lcs_connected': '[LCS] Switch 2 verbunden ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] Getrennt',
'lcs_error': '[LCS] Fehler: {error}',
'nim_connected': '[nim] Übertragungsverbindung ({ip})',
'nim_done': '[nim] Übertragungssitzung beendet',
'nim_error': '[nim] Fehler: {error}',
'stopped_msg': '[Übertragung] Gestoppt',
'log_title': 'Protokoll',
'copy_log': 'Protokoll kopieren',
'log_copied': 'Protokoll in die Zwischenablage kopiert',
'boot_note_files': 'Hinweis: prod.keys und Firmware sind nicht enthalten.\nBereiten Sie eigene vor.',
'boot_note_radio': 'Hinweis: Verwenden Sie für die ESP32-Radio-Firmware ein veröffentlichtes pokeldn-Image (.bin).',
'page3_title': 'Schritt 3: Dateien auswählen und prüfen',
'page4_title': 'Schritt 4: Übertragen',
'nav_prev': 'Zurück',
'nav_next': 'Nächster Schritt',
'page_indicator': '{cur} / {total}',
'carrier_title': 'Carrier',
'carrier_desc': 'Der Carrier ist das Spiel, das für die lokale Kommunikationssitzung verwendet wird.\nDie Switch 2 nimmt als dieses Spiel an der Sitzung teil.\nDaher müssen Titel-ID und Version mit dem auf der Konsole installierten Spiel übereinstimmen.\nGeben Sie den entpackten Ordner dieses Spiels an und drücken Sie auf „Einlesen“, um die Werte zu lesen.\nDiese Software entpackt keine XCI/NSP-Dateien.\nSie liest nur bereits entpackte Dateien.',
'carrier_folder_label': 'Entpackter Ordner',
'carrier_read_btn': 'Einlesen',
'carrier_read_ok': 'Titel-ID {tid} / Version {ver} / Anzeigeversion {disp} / gesamt {mib} MiB',
'carrier_read_ng': 'Carrier konnte nicht gelesen werden: {error}',
'carrier_pending': 'Noch nicht eingelesen',
'extract_link_label': 'So entpacken Sie',
'backup_link_label': 'So sichern Sie ein Spiel',
'keys_link_label': 'So erhalten Sie die Schlüssel',
'channel_label': 'Kanal',
'channel_auto': 'Automatisch',
'status_completed': 'Übertragung abgeschlossen',
'delivery_completed': '[Übertragung] Übertragung abgeschlossen',
'verify_exfat_yes': 'exFAT: unterstützt',
'verify_exfat_no': 'exFAT: nicht unterstützt',
},
'it': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (Prototipo)',
'language': 'Lingua',
'step1_title': "Passaggio 1: Collegare l'ESP32",
'step1_desc': 'Collega la scheda ESP32 al PC con un cavo USB, seleziona la sua porta COM e premi "Verifica connessione".\nVengono rilevati il tipo di chip e se il firmware radio pokeldn è già stato scritto.',
'port_label': 'Porta COM',
'rescan_btn': 'Nuova scansione',
'check_btn': 'Verifica connessione',
'ports_found': 'Porte COM trovate: {ports}',
'ports_none': 'Nessuna porta COM trovata',
'check_running': 'Verifica della connessione...',
'check_no_port': 'Seleziona prima una porta COM.',
'check_chip_ok': 'Chip rilevato: {chip}',
'check_chip_ng': 'Impossibile rilevare un chip.\nControlla il cavo e la porta COM.',
'check_radio_ok': 'Il firmware radio pokeldn ha risposto (versione {version}).',
'check_radio_ng': 'È stato rilevato un chip, ma il firmware radio pokeldn non ha risposto.\nPotrebbe non essere ancora stato scritto - vai al passaggio 2.',
'result_pending': 'Non ancora verificato',
'unsupported_warning': "Attenzione: ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 non possono essere usati.\nL'ESP32-H2 non ha affatto il Wi-Fi.",
'supported_list': 'Chip supportati: ESP32 originale (tramite adattatore USB-seriale), ESP32-S2 (solo USB nativo), ESP32-S3 (USB nativo / adattatore seriale), ESP32-C3 (USB nativo / adattatore seriale), ESP32-C6 (USB nativo / adattatore seriale)',
'recommend_note': "Consigliato: L'ESP32-S3 è la prima scelta (circa 880 KB/s via USB nativo, la classe più veloce per questo uso).\nAnche ESP32-C3 / C6 sono pratici (classe circa 880 KB/s).\nL'ESP32 originale tramite adattatore seriale è molto lento e non è adatto al trasferimento di 771 MB (utilizzabile, ma non consigliato).\nL'ESP32-S2 funziona solo con USB nativo.",
'step2_title': "Passaggio 2: Installare sull'ESP32",
'step2_desc': 'Seleziona il firmware radio (.bin) adatto al tuo chip e premi "Scrivi su ESP32".\nLa scrittura richiede alcune decine di secondi.',
'step2_files': 'File per chip: ESP32 originale = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'Firmware (.bin)',
'browse_btn': 'Sfoglia',
'flash_btn': 'Scrivi su ESP32',
'flash_need': 'Seleziona prima una porta COM e un file .bin.',
'flash_running': 'Scrittura di {img} su {port} con esptool (offset 0x0)...',
'flash_done': 'Scrittura completata.\nEsegui la verifica della connessione al passaggio 1 per confermare che la radio risponda.',
'flash_ng': 'Scrittura non riuscita (codice di uscita {code}).\nVedi il registro.',
'flash_error': 'Scrittura non riuscita: {error}',
'step3_desc': 'Seleziona i file usati per la consegna.\nVerranno verificati al passaggio 3.',
'keys_label': 'prod.keys',
'nx1_label': 'Cartella firmware Switch 1',
'nx2_label': 'Cartella firmware Switch 2 (23.0.1)',
'step3_note': 'Nota: Firmware e chiavi non sono inclusi in questo software.\nUsa dump preparati da te.\nPer la Switch 2 usa un dump esattamente della versione 23.0.1 - non usare altre versioni.',
'step4_desc': 'Premi "Verifica" per indicizzare e controllare gli hash del firmware Switch 2 ed estrarre i segreti dal lato Switch 1.\nIl risultato mostra se tutto è pronto per la consegna.',
'verify_btn': 'Verifica',
'verify_need_nx2': 'La cartella del firmware Switch 2 non è impostata.',
'verify_index_error': 'Indicizzazione non riuscita: {error}',
'verify_su_missing': 'Metadati SystemUpdate (0100000000000816) non trovati.',
'verify_su_found': 'SystemUpdate trovato: versione richiesta {raw} (mostrata come {ver})',
'verify_stats': 'Contenuti: {count} elementi / totale {mib} MiB / esclusi per hash non corrispondente: {errors}',
'verify_secrets_ok': 'Estrazione dei segreti riuscita (chiave HMAC, passphrase LCS).',
'verify_secrets_ng': 'Estrazione dei segreti non riuscita: {error}',
'verify_secrets_skip': 'prod.keys / firmware Switch 1 non impostati; estrazione saltata (necessaria per la consegna).',
'ready_ok': 'Pronto per la consegna.\nVai al passaggio 4.',
'ready_missing': 'Non ancora pronto.\nMancante: {items}',
'miss_verify': 'verifica del firmware',
'miss_su': 'metadati SystemUpdate',
'miss_secrets': 'estrazione dei segreti',
'step5_note': "Nota: Sulla Switch 2 scegli l'aggiornamento che usa la comunicazione locale e tieni la console vicino all'ESP32.\nIl trasferimento è di circa 771 MB e richiede almeno circa 15 minuti.\nNon spegnere la console durante il trasferimento.",
'nick_label': 'Nickname',
'start_btn': 'Avvia consegna',
'stop_btn': 'Ferma',
'status_idle': 'In attesa',
'status_creating': 'Creazione della rete LDN...',
'status_waiting': "In attesa della Switch 2 (host {ip}) - collegati dall'aggiornamento tramite comunicazione locale della Switch 2.",
'status_lobby': 'Lobby LCS in corso...',
'status_sending': 'Consegna del firmware...',
'status_progress': 'Consegna del firmware... la console ha segnalato {mib} MiB',
'start_need_verify': 'Esegui prima la verifica al passaggio 3.',
'start_need_secrets': "L'estrazione dei segreti non è completa (servono prod.keys e il firmware Switch 1).",
'start_need_carrier': 'Nessun carrier impostato (leggine uno da una cartella estratta).',
'sdi_error': 'Impossibile creare SystemDeliveryInfo: {error}',
'ldn_ready': '[Consegna] Rete LDN creata.\nIP host {ip}',
'ldn_ended': '[Consegna] Host LDN terminato: {error}',
'lcs_connected': '[LCS] Switch 2 collegata ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] Disconnessa',
'lcs_error': '[LCS] Errore: {error}',
'nim_connected': '[nim] Connessione di consegna ({ip})',
'nim_done': '[nim] Sessione di consegna terminata',
'nim_error': '[nim] Errore: {error}',
'stopped_msg': '[Consegna] Fermata',
'log_title': 'Registro',
'copy_log': 'Copia registro',
'log_copied': 'Registro copiato negli appunti',
'boot_note_files': 'Nota: prod.keys e il firmware non sono inclusi.\nPrepara i tuoi.',
'boot_note_radio': "Nota: Per il firmware radio dell'ESP32 usa un'immagine pokeldn rilasciata (.bin).",
'page3_title': 'Passaggio 3: Selezionare i file e verificare',
'page4_title': 'Passaggio 4: Consegnare',
'nav_prev': 'Indietro',
'nav_next': 'Passaggio successivo',
'page_indicator': '{cur} / {total}',
'carrier_title': 'Carrier',
'carrier_desc': 'Il carrier è il gioco usato per la sessione di comunicazione locale.\nLa Switch 2 partecipa alla sessione come quel gioco.\nPer questo, ID titolo e versione devono coincidere con il gioco installato sulla console.\nIndica la cartella estratta di quel gioco e premi « Leggi » per leggere i valori.\nQuesto software non estrae i file XCI/NSP.\nLegge solo file già estratti.',
'carrier_folder_label': 'Cartella estratta',
'carrier_read_btn': 'Leggi',
'carrier_read_ok': 'ID titolo {tid} / versione {ver} / versione visualizzata {disp} / totale {mib} MiB',
'carrier_read_ng': 'Impossibile leggere il carrier: {error}',
'carrier_pending': 'Non ancora letto',
'extract_link_label': 'Come estrarre',
'backup_link_label': 'Come eseguire il backup di un gioco',
'keys_link_label': 'Come ottenere le chiavi',
'channel_label': 'Canale',
'channel_auto': 'Automatico',
'status_completed': 'Consegna completata',
'delivery_completed': '[Consegna] Consegna completata',
'verify_exfat_yes': 'exFAT: supportato',
'verify_exfat_no': 'exFAT: non supportato',
},
'es': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (Prototipo)',
'language': 'Idioma',
'step1_title': 'Paso 1: Conectar el ESP32',
'step1_desc': 'Conecta la placa ESP32 al PC con un cable USB, selecciona su puerto COM y pulsa «Comprobar conexión».\nSe detecta el tipo de chip y si el firmware de radio pokeldn ya está grabado.',
'port_label': 'Puerto COM',
'rescan_btn': 'Volver a buscar',
'check_btn': 'Comprobar conexión',
'ports_found': 'Puertos COM encontrados: {ports}',
'ports_none': 'No se encontraron puertos COM',
'check_running': 'Comprobando la conexión...',
'check_no_port': 'Selecciona primero un puerto COM.',
'check_chip_ok': 'Chip detectado: {chip}',
'check_chip_ng': 'No se pudo detectar un chip.\nRevisa el cable y el puerto COM.',
'check_radio_ok': 'El firmware de radio pokeldn respondió (versión {version}).',
'check_radio_ng': 'Se detectó un chip, pero el firmware de radio pokeldn no respondió.\nPuede que aún no esté grabado: continúa al paso 2.',
'result_pending': 'Aún no comprobado',
'unsupported_warning': 'Advertencia: ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 no se pueden usar.\nEl ESP32-H2 no tiene Wi-Fi en absoluto.',
'supported_list': 'Chips compatibles: ESP32 original (mediante un adaptador USB-serie), ESP32-S2 (solo USB nativo), ESP32-S3 (USB nativo / adaptador serie), ESP32-C3 (USB nativo / adaptador serie), ESP32-C6 (USB nativo / adaptador serie)',
'recommend_note': 'Recomendado: El ESP32-S3 es la primera opción (unos 880 KB/s por USB nativo, la clase más rápida para este uso).\nEl ESP32-C3 / C6 también son prácticos (clase de unos 880 KB/s).\nEl ESP32 original mediante un adaptador serie es muy lento y no es adecuado para la transferencia de 771 MB (utilizable, pero no recomendado).\nEl ESP32-S2 solo funciona con USB nativo.',
'step2_title': 'Paso 2: Instalar en el ESP32',
'step2_desc': 'Selecciona el firmware de radio (.bin) que corresponde a tu chip y pulsa «Grabar en el ESP32».\nLa grabación tarda unas decenas de segundos.',
'step2_files': 'Archivo por chip: ESP32 original = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'Firmware (.bin)',
'browse_btn': 'Examinar',
'flash_btn': 'Grabar en el ESP32',
'flash_need': 'Selecciona primero un puerto COM y un archivo .bin.',
'flash_running': 'Grabando {img} en {port} con esptool (desplazamiento 0x0)...',
'flash_done': 'Grabación completada.\nEjecuta la comprobación de conexión del paso 1 para confirmar que la radio responde.',
'flash_ng': 'La grabación falló (código de salida {code}).\nConsulta el registro.',
'flash_error': 'La grabación falló: {error}',
'step3_desc': 'Selecciona los archivos usados para la entrega.\nSe comprobarán en el paso 3.',
'keys_label': 'prod.keys',
'nx1_label': 'Carpeta del firmware de Switch 1',
'nx2_label': 'Carpeta del firmware de Switch 2 (23.0.1)',
'step3_note': 'Nota: El firmware y las claves no se incluyen con este software.\nUsa volcados preparados por ti.\nPara la Switch 2 usa un volcado exactamente de la versión 23.0.1; no uses ninguna otra versión.',
'step4_desc': 'Pulsa «Verificar» para indexar y comprobar los hashes del firmware de Switch 2 y extraer los secretos del lado de Switch 1.\nEl resultado muestra si todo está listo para la entrega.',
'verify_btn': 'Verificar',
'verify_need_nx2': 'La carpeta del firmware de Switch 2 no está definida.',
'verify_index_error': 'La indexación falló: {error}',
'verify_su_missing': 'No se encontraron los metadatos SystemUpdate (0100000000000816).',
'verify_su_found': 'SystemUpdate encontrado: versión requerida {raw} (mostrada como {ver})',
'verify_stats': 'Contenidos: {count} elementos / total {mib} MiB / excluidos por hash no coincidente: {errors}',
'verify_secrets_ok': 'Extracción de secretos correcta (clave HMAC, frase de paso LCS).',
'verify_secrets_ng': 'La extracción de secretos falló: {error}',
'verify_secrets_skip': 'prod.keys / firmware de Switch 1 no definidos; extracción omitida (necesaria para la entrega).',
'ready_ok': 'Listo para entregar.\nContinúa al paso 4.',
'ready_missing': 'Aún no está listo.\nFalta: {items}',
'miss_verify': 'verificación del firmware',
'miss_su': 'metadatos SystemUpdate',
'miss_secrets': 'extracción de secretos',
'step5_note': 'Nota: En la Switch 2 elige la actualización que usa comunicación local y mantén la consola cerca del ESP32.\nLa transferencia es de unos 771 MB y tarda al menos unos 15 minutos.\nNo apagues la consola durante la transferencia.',
'nick_label': 'Apodo',
'start_btn': 'Iniciar entrega',
'stop_btn': 'Detener',
'status_idle': 'En espera',
'status_creating': 'Creando la red LDN...',
'status_waiting': 'Esperando a la Switch 2 (host {ip}): conéctate desde la actualización por comunicación local de la Switch 2.',
'status_lobby': 'Sala LCS en curso...',
'status_sending': 'Entregando el firmware...',
'status_progress': 'Entregando el firmware... la consola informó {mib} MiB',
'start_need_verify': 'Ejecuta primero la verificación del paso 3.',
'start_need_secrets': 'La extracción de secretos no se ha completado (se necesitan prod.keys y el firmware de Switch 1).',
'start_need_carrier': 'No hay ningún portador definido (lee uno desde una carpeta extraída).',
'sdi_error': 'No se pudo crear SystemDeliveryInfo: {error}',
'ldn_ready': '[Entrega] Red LDN creada.\nIP del host {ip}',
'ldn_ended': '[Entrega] El host LDN terminó: {error}',
'lcs_connected': '[LCS] Switch 2 conectada ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] Desconectada',
'lcs_error': '[LCS] Error: {error}',
'nim_connected': '[nim] Conexión de entrega ({ip})',
'nim_done': '[nim] Sesión de entrega finalizada',
'nim_error': '[nim] Error: {error}',
'stopped_msg': '[Entrega] Detenida',
'log_title': 'Registro',
'copy_log': 'Copiar registro',
'log_copied': 'Registro copiado al portapapeles',
'boot_note_files': 'Nota: prod.keys y el firmware no se incluyen.\nPrepara los tuyos.',
'boot_note_radio': 'Nota: Para el firmware de radio del ESP32 usa una imagen pokeldn publicada (.bin).',
'page3_title': 'Paso 3: Seleccionar los archivos y verificar',
'page4_title': 'Paso 4: Entregar',
'nav_prev': 'Atrás',
'nav_next': 'Paso siguiente',
'page_indicator': '{cur} / {total}',
'carrier_title': 'Portador',
'carrier_desc': 'El portador es el juego que se usa para la sesión de comunicación local.\nLa Switch 2 se une a la sesión como ese juego.\nPor eso, el ID de título y la versión deben coincidir con el juego instalado en la consola.\nIndica la carpeta extraída de ese juego y pulsa « Leer » para leer los valores.\nEste software no extrae archivos XCI/NSP.\nSolo lee archivos ya extraídos.',
'carrier_folder_label': 'Carpeta extraída',
'carrier_read_btn': 'Leer',
'carrier_read_ok': 'ID de título {tid} / versión {ver} / versión mostrada {disp} / total {mib} MiB',
'carrier_read_ng': 'No se pudo leer el portador: {error}',
'carrier_pending': 'Aún no leído',
'extract_link_label': 'Cómo extraer',
'backup_link_label': 'Cómo hacer una copia de seguridad de un juego',
'keys_link_label': 'Cómo obtener las claves',
'channel_label': 'Canal',
'channel_auto': 'Automático',
'status_completed': 'Entrega completada',
'delivery_completed': '[Entrega] Entrega completada',
'verify_exfat_yes': 'exFAT: compatible',
'verify_exfat_no': 'exFAT: no compatible',
},
'ru': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (прототип)',
'language': 'Язык',
'step1_title': 'Шаг 1: Подключение ESP32',
'step1_desc': 'Подключите плату ESP32 к ПК кабелем USB, выберите её COM-порт и нажмите «Проверить подключение».\nБудут определены тип чипа и то, прошита ли уже радиопрошивка pokeldn.',
'port_label': 'COM-порт',
'rescan_btn': 'Повторный поиск',
'check_btn': 'Проверить подключение',
'ports_found': 'Найденные COM-порты: {ports}',
'ports_none': 'COM-порты не найдены',
'check_running': 'Проверка подключения...',
'check_no_port': 'Сначала выберите COM-порт.',
'check_chip_ok': 'Чип обнаружен: {chip}',
'check_chip_ng': 'Не удалось обнаружить чип.\nПроверьте кабель и COM-порт.',
'check_radio_ok': 'Радиопрошивка pokeldn ответила (версия {version}).',
'check_radio_ng': 'Чип обнаружен, но радиопрошивка pokeldn не ответила.\nВозможно, она ещё не прошита — перейдите к шагу 2.',
'result_pending': 'Ещё не проверено',
'unsupported_warning': 'Внимание: ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 использовать нельзя.\nУ ESP32-H2 вообще нет Wi-Fi.',
'supported_list': 'Поддерживаемые чипы: оригинальный ESP32 (через преобразователь USB–последовательный порт), ESP32-S2 (только встроенный USB), ESP32-S3 (встроенный USB / последовательный преобразователь), ESP32-C3 (встроенный USB / последовательный преобразователь), ESP32-C6 (встроенный USB / последовательный преобразователь)',
'recommend_note': 'Рекомендация: ESP32-S3 — первый выбор (около 880 КБ/с через встроенный USB, самый быстрый класс для этой задачи).\nESP32-C3 / C6 также практичны (класс около 880 КБ/с).\nОригинальный ESP32 через последовательный преобразователь очень медленный и не подходит для передачи 771 МБ (использовать можно, но не рекомендуется).\nESP32-S2 работает только со встроенным USB.',
'step2_title': 'Шаг 2: Установка на ESP32',
'step2_desc': 'Выберите радиопрошивку (.bin), соответствующую вашему чипу, и нажмите «Записать на ESP32».\nЗапись занимает несколько десятков секунд.',
'step2_files': 'Файл для каждого чипа: оригинальный ESP32 = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'Прошивка (.bin)',
'browse_btn': 'Обзор',
'flash_btn': 'Записать на ESP32',
'flash_need': 'Сначала выберите COM-порт и файл.bin.',
'flash_running': 'Запись {img} на {port} через esptool (смещение 0x0)...',
'flash_done': 'Запись завершена.\nЗапустите проверку подключения на шаге 1, чтобы убедиться, что радио отвечает.',
'flash_ng': 'Запись не удалась (код выхода {code}).\nСм. журнал.',
'flash_error': 'Запись не удалась: {error}',
'step3_desc': 'Выберите файлы, используемые для передачи.\nОни будут проверены на шаге 3.',
'keys_label': 'prod.keys',
'nx1_label': 'Папка прошивки Switch 1',
'nx2_label': 'Папка прошивки Switch 2 (23.0.1)',
'step3_note': 'Примечание: Прошивка и ключи не входят в комплект этого ПО.\nИспользуйте дампы, подготовленные вами.\nДля Switch 2 используйте дамп строго версии 23.0.1 — не используйте никакую другую версию.',
'step4_desc': 'Нажмите «Проверить», чтобы проиндексировать и проверить хэши прошивки Switch 2 и извлечь секреты со стороны Switch 1.\nРезультат покажет, всё ли готово к передаче.',
'verify_btn': 'Проверить',
'verify_need_nx2': 'Папка прошивки Switch 2 не задана.',
'verify_index_error': 'Индексация не удалась: {error}',
'verify_su_missing': 'Метаданные SystemUpdate (0100000000000816) не найдены.',
'verify_su_found': 'SystemUpdate найден: требуемая версия {raw} (отображается как {ver})',
'verify_stats': 'Содержимое: {count} элементов / всего {mib} МиБ / исключено из-за несовпадения хэша: {errors}',
'verify_secrets_ok': 'Секреты успешно извлечены (ключ HMAC, парольная фраза LCS).',
'verify_secrets_ng': 'Извлечение секретов не удалось: {error}',
'verify_secrets_skip': 'prod.keys / прошивка Switch 1 не заданы; извлечение пропущено (нужно для передачи).',
'ready_ok': 'Готово к передаче.\nПерейдите к шагу 4.',
'ready_missing': 'Пока не готово.\nНе хватает: {items}',
'miss_verify': 'проверка прошивки',
'miss_su': 'метаданные SystemUpdate',
'miss_secrets': 'извлечение секретов',
'step5_note': 'Примечание: На Switch 2 выберите обновление через локальную связь и держите консоль рядом с ESP32.\nПередача составляет около 771 МБ и занимает не менее примерно 15 минут.\nНе выключайте консоль во время передачи.',
'nick_label': 'Псевдоним',
'start_btn': 'Начать передачу',
'stop_btn': 'Стоп',
'status_idle': 'Ожидание',
'status_creating': 'Создание сети LDN...',
'status_waiting': 'Ожидание Switch 2 (хост {ip}) — подключитесь из обновления Switch 2 через локальную связь.',
'status_lobby': 'Лобби LCS в процессе...',
'status_sending': 'Передача прошивки...',
'status_progress': 'Передача прошивки... консоль сообщила {mib} МиБ',
'start_need_verify': 'Сначала выполните проверку на шаге 3.',
'start_need_secrets': 'Извлечение секретов не завершено (нужны prod.keys и прошивка Switch 1).',
'start_need_carrier': 'Носитель не задан (прочитайте его из распакованной папки).',
'sdi_error': 'Не удалось создать SystemDeliveryInfo: {error}',
'ldn_ready': '[Передача] Сеть LDN создана.\nIP хоста {ip}',
'ldn_ended': '[Передача] Хост LDN завершил работу: {error}',
'lcs_connected': '[LCS] Switch 2 подключена ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] Отключена',
'lcs_error': '[LCS] Ошибка: {error}',
'nim_connected': '[nim] Подключение передачи ({ip})',
'nim_done': '[nim] Сеанс передачи завершён',
'nim_error': '[nim] Ошибка: {error}',
'stopped_msg': '[Передача] Остановлено',
'log_title': 'Журнал',
'copy_log': 'Копировать журнал',
'log_copied': 'Журнал скопирован в буфер обмена',
'boot_note_files': 'Примечание: prod.keys и прошивка не входят в комплект.\nПодготовьте свои.',
'boot_note_radio': 'Примечание: Для радиопрошивки ESP32 используйте опубликованный образ pokeldn (.bin).',
'page3_title': 'Шаг 3: Выбор файлов и проверка',
'page4_title': 'Шаг 4: Передача',
'nav_prev': 'Назад',
'nav_next': 'Следующий шаг',
'page_indicator': '{cur} / {total}',
'carrier_title': 'Носитель',
'carrier_desc': 'Носитель — это игра, используемая для сеанса локальной связи.\nSwitch 2 присоединяется к сеансу как эта игра.\nПоэтому ID названия и версия должны совпадать с игрой, установленной на консоли.\nУкажите распакованную папку этой игры и нажмите «Прочитать», чтобы прочитать значения.\nЭта программа не распаковывает файлы XCI/NSP.\nОна читает только уже распакованные файлы.',
'carrier_folder_label': 'Распакованная папка',
'carrier_read_btn': 'Прочитать',
'carrier_read_ok': 'ID названия {tid} / версия {ver} / отображаемая версия {disp} / всего {mib} МиБ',
'carrier_read_ng': 'Не удалось прочитать носитель: {error}',
'carrier_pending': 'Ещё не прочитано',
'extract_link_label': 'Как распаковать',
'backup_link_label': 'Как сделать резервную копию игры',
'keys_link_label': 'Как получить ключи',
'channel_label': 'Канал',
'channel_auto': 'Авто',
'status_completed': 'Передача завершена',
'delivery_completed': '[Передача] Передача завершена',
'verify_exfat_yes': 'exFAT: поддерживается',
'verify_exfat_no': 'exFAT: не поддерживается',
},
'pt': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (Protótipo)',
'language': 'Idioma',
'step1_title': 'Passo 1: Ligar o ESP32',
'step1_desc': 'Ligue a placa ESP32 ao PC com um cabo USB, selecione a porta COM e prima "Verificar ligação".\nIsto deteta o tipo de chip e se o firmware de rádio pokeldn já está gravado.',
'port_label': 'Porta COM',
'rescan_btn': 'Procurar de novo',
'check_btn': 'Verificar ligação',
'ports_found': 'Portas COM encontradas: {ports}',
'ports_none': 'Nenhuma porta COM encontrada',
'check_running': 'A verificar a ligação...',
'check_no_port': 'Selecione primeiro uma porta COM.',
'check_chip_ok': 'Chip detetado: {chip}',
'check_chip_ng': 'Não foi possível detetar um chip.\nVerifique o cabo e a porta COM.',
'check_radio_ok': 'O firmware de rádio pokeldn respondeu (versão {version}).',
'check_radio_ng': 'Foi detetado um chip, mas o firmware de rádio pokeldn não respondeu.\nPode ainda não estar gravado - continue para o passo 2.',
'result_pending': 'Ainda não verificado',
'unsupported_warning': 'Aviso: O ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 não podem ser usados.\nO ESP32-H2 não tem Wi-Fi de todo.',
'supported_list': 'Chips suportados: ESP32 original (através de um adaptador USB-série), ESP32-S2 (apenas USB nativo), ESP32-S3 (USB nativo / adaptador série), ESP32-C3 (USB nativo / adaptador série), ESP32-C6 (USB nativo / adaptador série)',
'recommend_note': 'Recomendado: O ESP32-S3 é a primeira escolha (cerca de 880 KB/s por USB nativo, a classe mais rápida para este uso).\nO ESP32-C3 / C6 também são práticos (classe de cerca de 880 KB/s).\nO ESP32 original através de um adaptador série é muito lento e não é adequado para a transferência de 771 MB (utilizável, mas não recomendado).\nO ESP32-S2 só funciona com USB nativo.',
'step2_title': 'Passo 2: Instalar no ESP32',
'step2_desc': 'Selecione o firmware de rádio (.bin) correspondente ao seu chip e prima "Gravar no ESP32".\nA gravação demora algumas dezenas de segundos.',
'step2_files': 'Ficheiro por chip: ESP32 original = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'Firmware (.bin)',
'browse_btn': 'Procurar',
'flash_btn': 'Gravar no ESP32',
'flash_need': 'Selecione primeiro uma porta COM e um ficheiro.bin.',
'flash_running': 'A gravar {img} em {port} com esptool (deslocamento 0x0)...',
'flash_done': 'Gravação concluída.\nExecute a verificação de ligação no passo 1 para confirmar que o rádio responde.',
'flash_ng': 'A gravação falhou (código de saída {code}).\nVeja o registo.',
'flash_error': 'A gravação falhou: {error}',
'step3_desc': 'Selecione os ficheiros usados para a entrega.\nSerão verificados no passo 3.',
'keys_label': 'prod.keys',
'nx1_label': 'Pasta do firmware da Switch 1',
'nx2_label': 'Pasta do firmware da Switch 2 (23.0.1)',
'step3_note': 'Nota: O firmware e as chaves não estão incluídos neste software.\nUse cópias preparadas por si.\nPara a Switch 2, use uma cópia exatamente da versão 23.0.1 - não use nenhuma outra versão.',
'step4_desc': 'Prima "Verificar" para indexar e verificar os hashes do firmware da Switch 2 e extrair os segredos do lado da Switch 1.\nO resultado mostra se está tudo pronto para a entrega.',
'verify_btn': 'Verificar',
'verify_need_nx2': 'A pasta do firmware da Switch 2 não está definida.',
'verify_index_error': 'A indexação falhou: {error}',
'verify_su_missing': 'Metadados SystemUpdate (0100000000000816) não encontrados.',
'verify_su_found': 'SystemUpdate encontrado: versão necessária {raw} (mostrada como {ver})',
'verify_stats': 'Conteúdos: {count} itens / total {mib} MiB / excluídos por hash não correspondente: {errors}',
'verify_secrets_ok': 'Extração de segredos com êxito (chave HMAC, frase-passe LCS).',
'verify_secrets_ng': 'A extração de segredos falhou: {error}',
'verify_secrets_skip': 'prod.keys / firmware da Switch 1 não definidos; extração ignorada (necessária para a entrega).',
'ready_ok': 'Pronto para entregar.\nContinue para o passo 4.',
'ready_missing': 'Ainda não está pronto.\nEm falta: {items}',
'miss_verify': 'verificação do firmware',
'miss_su': 'metadados SystemUpdate',
'miss_secrets': 'extração de segredos',
'step5_note': 'Nota: Na Switch 2, escolha a atualização que usa comunicação local e mantenha a consola perto do ESP32.\nA transferência é de cerca de 771 MB e demora pelo menos cerca de 15 minutos.\nNão desligue a consola durante a transferência.',
'nick_label': 'Alcunha',
'start_btn': 'Iniciar entrega',
'stop_btn': 'Parar',
'status_idle': 'Em espera',
'status_creating': 'A criar a rede LDN...',
'status_waiting': 'À espera da Switch 2 (anfitrião {ip}) - ligue a partir da atualização por comunicação local da Switch 2.',
'status_lobby': 'Sala LCS em curso...',
'status_sending': 'A entregar o firmware...',
'status_progress': 'A entregar o firmware... a consola informou {mib} MiB',
'start_need_verify': 'Execute primeiro a verificação no passo 3.',
'start_need_secrets': 'A extração de segredos não está concluída (são necessários prod.keys e o firmware da Switch 1).',
'start_need_carrier': 'Nenhum portador definido (leia um a partir de uma pasta extraída).',
'sdi_error': 'Falha ao criar SystemDeliveryInfo: {error}',
'ldn_ready': '[Entrega] Rede LDN criada.\nIP do anfitrião {ip}',
'ldn_ended': '[Entrega] O anfitrião LDN terminou: {error}',
'lcs_connected': '[LCS] Switch 2 ligada ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] Desligada',
'lcs_error': '[LCS] Erro: {error}',
'nim_connected': '[nim] Ligação de entrega ({ip})',
'nim_done': '[nim] Sessão de entrega terminada',
'nim_error': '[nim] Erro: {error}',
'stopped_msg': '[Entrega] Parada',
'log_title': 'Registo',
'copy_log': 'Copiar registo',
'log_copied': 'Registo copiado para a área de transferência',
'boot_note_files': 'Nota: prod.keys e o firmware não estão incluídos.\nPrepare os seus.',
'boot_note_radio': 'Nota: Para o firmware de rádio do ESP32, use uma imagem pokeldn publicada (.bin).',
'page3_title': 'Passo 3: Selecionar os ficheiros e verificar',
'page4_title': 'Passo 4: Entregar',
'nav_prev': 'Voltar',
'nav_next': 'Passo seguinte',
'page_indicator': '{cur} / {total}',
'carrier_title': 'Portador',
'carrier_desc': 'O portador é o jogo usado para a sessão de comunicação local.\nA Switch 2 entra na sessão como esse jogo.\nPor isso, o ID do título e a versão têm de coincidir com o jogo instalado na consola.\nIndique a pasta extraída desse jogo e prima « Ler » para ler os valores.\nEste software não extrai ficheiros XCI/NSP.\nLê apenas ficheiros já extraídos.',
'carrier_folder_label': 'Pasta extraída',
'carrier_read_btn': 'Ler',
'carrier_read_ok': 'ID do título {tid} / versão {ver} / versão de exibição {disp} / total {mib} MiB',
'carrier_read_ng': 'Falha ao ler o portador: {error}',
'carrier_pending': 'Ainda não lido',
'extract_link_label': 'Como extrair',
'backup_link_label': 'Como fazer backup de um jogo',
'keys_link_label': 'Como obter as chaves',
'channel_label': 'Canal',
'channel_auto': 'Automático',
'status_completed': 'Entrega concluída',
'delivery_completed': '[Entrega] Entrega concluída',
'verify_exfat_yes': 'exFAT: suportado',
'verify_exfat_no': 'exFAT: não suportado',
},
'pl': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (prototyp)',
'language': 'Język',
'step1_title': 'Krok 1: Podłącz ESP32',
'step1_desc': 'Podłącz płytkę ESP32 do komputera kablem USB, wybierz jej port COM i naciśnij „Sprawdź połączenie”.\nWykryje to typ układu oraz to, czy firmware radiowe pokeldn jest już wgrane.',
'port_label': 'Port COM',
'rescan_btn': 'Skanuj ponownie',
'check_btn': 'Sprawdź połączenie',
'ports_found': 'Znalezione porty COM: {ports}',
'ports_none': 'Nie znaleziono portów COM',
'check_running': 'Sprawdzanie połączenia...',
'check_no_port': 'Najpierw wybierz port COM.',
'check_chip_ok': 'Wykryto układ: {chip}',
'check_chip_ng': 'Nie udało się wykryć układu.\nSprawdź kabel i port COM.',
'check_radio_ok': 'Firmware radiowe pokeldn odpowiedziało (wersja {version}).',
'check_radio_ng': 'Wykryto układ, ale firmware radiowe pokeldn nie odpowiedziało.\nMoże nie być jeszcze wgrane — przejdź do kroku 2.',
'result_pending': 'Jeszcze nie sprawdzono',
'unsupported_warning': 'Uwaga: ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 nie mogą być używane.\nESP32-H2 w ogóle nie ma Wi-Fi.',
'supported_list': 'Obsługiwane układy: oryginalny ESP32 (przez konwerter USB–szeregowy), ESP32-S2 (tylko natywne USB), ESP32-S3 (natywne USB / konwerter szeregowy), ESP32-C3 (natywne USB / konwerter szeregowy), ESP32-C6 (natywne USB / konwerter szeregowy)',
'recommend_note': 'Zalecane: ESP32-S3 to pierwszy wybór (około 880 KB/s przez natywne USB, najszybsza klasa do tego zastosowania).\nESP32-C3 / C6 też są praktyczne (klasa około 880 KB/s).\nOryginalny ESP32 przez konwerter szeregowy jest bardzo wolny i nie nadaje się do transferu 771 MB (da się użyć, ale niezalecane).\nESP32-S2 działa tylko z natywnym USB.',
'step2_title': 'Krok 2: Instalacja na ESP32',
'step2_desc': 'Wybierz firmware radiowe (.bin) pasujące do twojego układu i naciśnij „Zapisz na ESP32”.\nZapis trwa kilkadziesiąt sekund.',
'step2_files': 'Plik dla każdego układu: oryginalny ESP32 = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': 'Firmware (.bin)',
'browse_btn': 'Przeglądaj',
'flash_btn': 'Zapisz na ESP32',
'flash_need': 'Najpierw wybierz port COM i plik.bin.',
'flash_running': 'Zapisywanie {img} do {port} przez esptool (przesunięcie 0x0)...',
'flash_done': 'Zapis zakończony.\nUruchom sprawdzenie połączenia w kroku 1, aby potwierdzić, że radio odpowiada.',
'flash_ng': 'Zapis nie powiódł się (kod wyjścia {code}).\nZobacz dziennik.',
'flash_error': 'Zapis nie powiódł się: {error}',
'step3_desc': 'Wybierz pliki używane do dostarczenia.\nZostaną sprawdzone w kroku 3.',
'keys_label': 'prod.keys',
'nx1_label': 'Folder firmware Switch 1',
'nx2_label': 'Folder firmware Switch 2 (23.0.1)',
'step3_note': 'Uwaga: Firmware i klucze nie są dołączone do tego oprogramowania.\nUżyj zrzutów przygotowanych samodzielnie.\nDla Switch 2 użyj zrzutu dokładnie w wersji 23.0.1 — nie używaj żadnej innej wersji.',
'step4_desc': 'Naciśnij „Zweryfikuj”, aby zaindeksować i sprawdzić skróty firmware Switch 2 oraz wyodrębnić sekrety ze strony Switch 1.\nWynik pokaże, czy wszystko jest gotowe do dostarczenia.',
'verify_btn': 'Zweryfikuj',
'verify_need_nx2': 'Folder firmware Switch 2 nie jest ustawiony.',
'verify_index_error': 'Indeksowanie nie powiodło się: {error}',
'verify_su_missing': 'Nie znaleziono metadanych SystemUpdate (0100000000000816).',
'verify_su_found': 'Znaleziono SystemUpdate: wymagana wersja {raw} (wyświetlana jako {ver})',
'verify_stats': 'Zawartość: {count} elementów / łącznie {mib} MiB / wykluczono z powodu niezgodności skrótu: {errors}',
'verify_secrets_ok': 'Wyodrębnianie sekretów powiodło się (klucz HMAC, hasło LCS).',
'verify_secrets_ng': 'Wyodrębnianie sekretów nie powiodło się: {error}',
'verify_secrets_skip': 'prod.keys / firmware Switch 1 nieustawione; wyodrębnianie pominięte (wymagane do dostarczenia).',
'ready_ok': 'Gotowe do dostarczenia.\nPrzejdź do kroku 4.',
'ready_missing': 'Jeszcze nie gotowe.\nBrakuje: {items}',
'miss_verify': 'weryfikacja firmware',
'miss_su': 'metadane SystemUpdate',
'miss_secrets': 'wyodrębnianie sekretów',
'step5_note': 'Uwaga: Na Switch 2 wybierz aktualizację używającą komunikacji lokalnej i trzymaj konsolę blisko ESP32.\nTransfer to około 771 MB i trwa co najmniej około 15 minut.\nNie wyłączaj konsoli podczas transferu.',
'nick_label': 'Pseudonim',
'start_btn': 'Rozpocznij dostarczanie',
'stop_btn': 'Zatrzymaj',
'status_idle': 'Bezczynne',
'status_creating': 'Tworzenie sieci LDN...',
'status_waiting': 'Oczekiwanie na Switch 2 (host {ip}) — połącz się z aktualizacji Switch 2 przez komunikację lokalną.',
'status_lobby': 'Poczekalnia LCS w toku...',
'status_sending': 'Dostarczanie firmware...',
'status_progress': 'Dostarczanie firmware... konsola zgłosiła {mib} MiB',
'start_need_verify': 'Najpierw uruchom weryfikację w kroku 3.',
'start_need_secrets': 'Wyodrębnianie sekretów nie zostało zakończone (wymagane są prod.keys i firmware Switch 1).',
'start_need_carrier': 'Nie ustawiono nośnika (wczytaj go z wypakowanego folderu).',
'sdi_error': 'Nie udało się zbudować SystemDeliveryInfo: {error}',
'ldn_ready': '[Dostarczanie] Sieć LDN utworzona.\nIP hosta {ip}',
'ldn_ended': '[Dostarczanie] Host LDN zakończył działanie: {error}',
'lcs_connected': '[LCS] Switch 2 połączona ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] Rozłączona',
'lcs_error': '[LCS] Błąd: {error}',
'nim_connected': '[nim] Połączenie dostarczania ({ip})',
'nim_done': '[nim] Sesja dostarczania zakończona',
'nim_error': '[nim] Błąd: {error}',
'stopped_msg': '[Dostarczanie] Zatrzymano',
'log_title': 'Dziennik',
'copy_log': 'Kopiuj dziennik',
'log_copied': 'Dziennik skopiowany do schowka',
'boot_note_files': 'Uwaga: prod.keys i firmware nie są dołączone.\nPrzygotuj własne.',
'boot_note_radio': 'Uwaga: Dla firmware radiowego ESP32 użyj opublikowanego obrazu pokeldn (.bin).',
'page3_title': 'Krok 3: Wybór plików i weryfikacja',
'page4_title': 'Krok 4: Dostarczanie',
'nav_prev': 'Wstecz',
'nav_next': 'Następny krok',
'page_indicator': '{cur} / {total}',
'carrier_title': 'Nośnik',
'carrier_desc': 'Nośnik to gra używana do sesji komunikacji lokalnej.\nSwitch 2 dołącza do sesji jako ta gra.\nDlatego ID tytułu i wersja muszą zgadzać się z grą zainstalowaną na konsoli.\nWskaż wypakowany folder tej gry i naciśnij „Wczytaj”, aby odczytać wartości.\nTo oprogramowanie nie wypakowuje plików XCI/NSP.\nCzyta tylko już wypakowane pliki.',
'carrier_folder_label': 'Wypakowany folder',
'carrier_read_btn': 'Wczytaj',
'carrier_read_ok': 'ID tytułu {tid} / wersja {ver} / wersja wyświetlana {disp} / łącznie {mib} MiB',
'carrier_read_ng': 'Nie udało się wczytać nośnika: {error}',
'carrier_pending': 'Jeszcze nie wczytano',
'extract_link_label': 'Jak wypakować',
'backup_link_label': 'Jak wykonać kopię zapasową gry',
'keys_link_label': 'Jak uzyskać klucze',
'channel_label': 'Kanał',
'channel_auto': 'Automatyczny',
'status_completed': 'Dostarczanie zakończone',
'delivery_completed': '[Dostarczanie] Dostarczanie zakończone',
'verify_exfat_yes': 'exFAT: obsługiwany',
'verify_exfat_no': 'exFAT: nieobsługiwany',
},
'ko': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (시험판)',
'language': '언어',
'step1_title': '1단계: ESP32 연결',
'step1_desc': 'ESP32 보드를 USB 케이블로 PC에 연결하고 COM 포트를 선택한 뒤 "연결 확인"을 누르세요.\n칩 종류와 pokeldn radio 펌웨어가 이미 기록되어 있는지 확인합니다.',
'port_label': 'COM 포트',
'rescan_btn': '다시 검색',
'check_btn': '연결 확인',
'ports_found': '검색된 COM 포트: {ports}',
'ports_none': 'COM 포트를 찾을 수 없습니다',
'check_running': '연결을 확인하고 있습니다…',
'check_no_port': '먼저 COM 포트를 선택하세요.',
'check_chip_ok': '칩을 감지했습니다: {chip}',
'check_chip_ng': '칩을 감지할 수 없습니다.\n케이블과 COM 포트를 확인하세요.',
'check_radio_ok': 'pokeldn radio 펌웨어가 응답했습니다 (버전 {version}).',
'check_radio_ng': '칩은 감지했지만 pokeldn radio 펌웨어가 응답하지 않습니다.\n아직 기록되지 않았을 수 있습니다.\n2단계로 진행하세요.',
'result_pending': '미확인',
'unsupported_warning': 'ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4는 사용할 수 없습니다.\nESP32-H2에는 Wi-Fi 자체가 탑재되어 있지 않습니다.',
'supported_list': '사용 가능한 칩: 초대 ESP32 (USB 시리얼 변환 경유), ESP32-S2 (네이티브 USB만), ESP32-S3 (네이티브 USB/시리얼 변환), ESP32-C3 (네이티브 USB/시리얼 변환), ESP32-C6 (네이티브 USB/시리얼 변환)',
'recommend_note': '추천: 첫 번째 추천은 ESP32-S3입니다 (네이티브 USB로 약 880KB/s, 이 용도에서는 가장 빠른 등급).\nESP32-C3 / C6도 실용적입니다 (약 880KB/s급).\n초대 ESP32는 시리얼 변환 경유로는 매우 느려 771MB 전송에는 적합하지 않습니다 (사용은 가능하지만 비추천).\nESP32-S2는 네이티브 USB만 지원합니다.',
'step2_title': '2단계: ESP32에 설치',
'step2_desc': '사용 중인 칩에 맞는 radio 펌웨어(.bin)를 선택하고 "ESP32에 기록"을 누르세요.\n기록에는 수십 초가 걸립니다.',
'step2_files': '칩별 파일: 초대 ESP32 = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': '펌웨어 (.bin)',
'browse_btn': '찾아보기',
'flash_btn': 'ESP32에 기록',
'flash_need': 'COM 포트와.bin 파일을 지정하세요.',
'flash_running': 'esptool로 {img}를 {port}에 기록하고 있습니다 (오프셋 0x0)…',
'flash_done': '기록이 완료되었습니다.\n1단계의 연결 확인으로 radio 응답을 확인하세요.',
'flash_ng': '기록에 실패했습니다 (종료 코드 {code}).\n로그를 확인하세요.',
'flash_error': '기록에 실패했습니다: {error}',
'step3_desc': '전송에 사용할 파일을 지정하세요.\n검증은 3단계에서 수행합니다.',
'keys_label': 'prod.keys',
'nx1_label': 'Switch 1 FW 폴더',
'nx2_label': 'Switch 2 FW 폴더 (23.0.1)',
'step3_note': '펌웨어와 키는 이 소프트웨어에 포함되어 있지 않습니다.\n직접 준비한 덤프를 사용하세요.\nSwitch 2 쪽은 정확히 23.0.1 버전의 덤프를 사용하세요.\n다른 버전은 사용하지 마세요.',
'step4_desc': '"검증"을 누르면 Switch 2 펌웨어의 인덱싱과 해시 확인, Switch 1 쪽 비밀 추출을 수행하고 전송 준비가 되었는지 표시합니다.',
'verify_btn': '검증',
'verify_need_nx2': 'Switch 2 FW 폴더가 지정되지 않았습니다.',
'verify_index_error': '인덱싱에 실패했습니다: {error}',
'verify_su_missing': 'SystemUpdate 메타데이터(0100000000000816)를 찾을 수 없습니다.',
'verify_su_found': 'SystemUpdate 감지: 요구 버전 {raw} (참고 표시 {ver})',
'verify_stats': '콘텐츠 {count}개 / 합계 {mib} MiB / 해시 불일치로 제외 {errors}개',
'verify_secrets_ok': '비밀 추출에 성공했습니다 (HMAC 키, LCS 패스프레이즈).',
'verify_secrets_ng': '비밀 추출에 실패했습니다: {error}',
'verify_secrets_skip': 'prod.keys / Switch 1 FW가 지정되지 않아 비밀 추출을 생략했습니다 (전송에 필요합니다).',
'ready_ok': '전송 준비가 되었습니다.\n4단계로 진행하세요.',
'ready_missing': '아직 준비되지 않았습니다.\n부족: {items}',
'miss_verify': '펌웨어 검증',
'miss_su': 'SystemUpdate 메타데이터',
'miss_secrets': '비밀 추출',
'step5_note': 'Switch 2 본체에서 "로컬 통신"을 사용하는 업데이트를 선택하고 본체를 ESP32 가까이에 두세요.\n전송은 약 771MB이며 15분 이상 걸립니다.\n전송 중에는 본체 전원을 끄지 마세요.',
'nick_label': '닉네임',
'start_btn': '전송 시작',
'stop_btn': '정지',
'status_idle': '대기 중',
'status_creating': 'LDN 네트워크를 만들고 있습니다…',
'status_waiting': '참가 대기 중 (호스트 {ip}) — Switch 2의 "로컬 통신으로 업데이트"에서 연결하세요',
'status_lobby': 'LCS 로비 처리 중…',
'status_sending': '펌웨어 전송 중…',
'status_progress': '펌웨어 전송 중… 본체 보고 {mib} MiB',
'start_need_verify': '먼저 3단계에서 검증을 수행하세요.',
'start_need_secrets': '비밀 추출이 완료되지 않았습니다 (prod.keys와 Switch 1 FW가 필요합니다).',
'start_need_carrier': '캐リア가 설정되지 않았습니다 (전개된 폴더에서 읽어 주세요).',
'sdi_error': 'SystemDeliveryInfo 구축에 실패했습니다: {error}',
'ldn_ready': '[전송] LDN 네트워크를 만들었습니다.\n호스트 IP {ip}',
'ldn_ended': '[전송] LDN 호스트가 종료되었습니다: {error}',
'lcs_connected': '[LCS] Switch 2가 연결되었습니다 ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] 연결이 끊겼습니다',
'lcs_error': '[LCS] 오류: {error}',
'nim_connected': '[nim] 전송 연결 ({ip})',
'nim_done': '[nim] 전송 세션이 종료되었습니다',
'nim_error': '[nim] 오류: {error}',
'stopped_msg': '[전송] 정지했습니다',
'log_title': '로그',
'copy_log': '로그 복사',
'log_copied': '로그를 클립보드에 복사했습니다',
'boot_note_files': '※ prod.keys와 펌웨어는 포함되어 있지 않습니다.\n직접 준비하세요.',
'boot_note_radio': '※ ESP32의 radio 펌웨어는 pokeldn의 공개 이미지(.bin)를 사용합니다.',
'page3_title': '3단계: 파일 지정 및 검증',
'page4_title': '4단계: 전송',
'nav_prev': '이전',
'nav_next': '다음 단계',
'page_indicator': '{cur} / {total}',
'carrier_title': '캐리어',
'carrier_desc': "캐리아는 로컬 통신 세션에 사용하는 게임입니다.\nSwitch 2는 그 게임으로서 세션에 참가합니다.\n그래서 타이틀 ID와 버전이 본체에 설치된 게임과 일치해야 합니다.\n그 게임의 전개된 폴더를 지정하고 '읽기'를 누르면 값이 읽힙니다.\n이 소프트웨어는 XCI/NSP를 전개하지 않습니다.\n전개된 파일만 읽습니다.",
'carrier_folder_label': '추출된 폴더',
'carrier_read_btn': '읽기',
'carrier_read_ok': '타이틀 ID {tid} / 버전 {ver} / 표시 버전 {disp} / 합계 {mib} MiB',
'carrier_read_ng': '캐리어를 읽지 못했습니다: {error}',
'carrier_pending': '아직 읽지 않음',
'extract_link_label': '추출 방법',
'backup_link_label': '게임 백업 방법',
'keys_link_label': '키를 구하는 방법',
'channel_label': '채널',
'channel_auto': '자동',
'status_completed': '전송이 완료되었습니다',
'delivery_completed': '[전송] 전송이 완료되었습니다',
'verify_exfat_yes': 'exFAT: 지원됨',
'verify_exfat_no': 'exFAT: 지원되지 않음',
},
'zh-Hans': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (原型)',
'language': '语言',
'step1_title': '步骤1: 连接 ESP32',
'step1_desc': '用 USB 线将 ESP32 板连接到 PC,选择其 COM 端口,然后点击“检查连接”。\n将检测芯片类型以及 pokeldn radio 固件是否已刷入。',
'port_label': 'COM 端口',
'rescan_btn': '重新扫描',
'check_btn': '检查连接',
'ports_found': '检测到的 COM 端口: {ports}',
'ports_none': '未找到 COM 端口',
'check_running': '正在检查连接…',
'check_no_port': '请先选择 COM 端口。',
'check_chip_ok': '检测到芯片: {chip}',
'check_chip_ng': '无法检测到芯片。\n请检查线缆和 COM 端口。',
'check_radio_ok': 'pokeldn radio 固件已响应 (版本 {version})。',
'check_radio_ng': '检测到了芯片,但 pokeldn radio 固件没有响应。\n可能尚未刷入,请前往步骤2。',
'result_pending': '尚未检查',
'unsupported_warning': 'ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 无法使用。\nESP32-H2 根本没有 Wi-Fi。',
'supported_list': '可用的芯片: 初代 ESP32 (通过 USB 转串口)、ESP32-S2 (仅原生 USB)、ESP32-S3 (原生 USB/串口转换)、ESP32-C3 (原生 USB/串口转换)、ESP32-C6 (原生 USB/串口转换)',
'recommend_note': '推荐: 首选 ESP32-S3 (原生 USB 约 880KB/s,是此用途中最快的等级)。\nESP32-C3 / C6 也实用 (约 880KB/s 级)。\n初代 ESP32 通过串口转换非常慢,不适合 771MB 的传输 (可以使用,但不推荐)。\nESP32-S2 仅支持原生 USB。',
'step2_title': '步骤2: 安装到 ESP32',
'step2_desc': '选择与您的芯片对应的 radio 固件 (.bin),然后点击“写入 ESP32”。\n写入需要几十秒。',
'step2_files': '各芯片对应的文件: 初代 ESP32 = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': '固件 (.bin)',
'browse_btn': '浏览',
'flash_btn': '写入 ESP32',
'flash_need': '请指定 COM 端口和.bin 文件。',
'flash_running': '正在用 esptool 将 {img} 写入 {port} (偏移 0x0)…',
'flash_done': '写入完成。\n请在步骤1运行连接检查,确认 radio 有响应。',
'flash_ng': '写入失败 (退出代码 {code})。\n请查看日志。',
'flash_error': '写入失败: {error}',
'step3_desc': '指定用于传输的文件。\n将在步骤3进行验证。',
'keys_label': 'prod.keys',
'nx1_label': 'Switch 1 FW 文件夹',
'nx2_label': 'Switch 2 FW 文件夹 (23.0.1)',
'step3_note': '固件和密钥不包含在本软件中。\n请使用您自己准备的转储。\nSwitch 2 一侧请使用恰好 23.0.1 版本的转储,不要使用其他版本。',
'step4_desc': '点击“验证”后,将对 Switch 2 固件进行索引和哈希检查,并从 Switch 1 一侧提取秘密,显示传输准备是否就绪。',
'verify_btn': '验证',
'verify_need_nx2': '未指定 Switch 2 FW 文件夹。',
'verify_index_error': '索引失败: {error}',
'verify_su_missing': '未找到 SystemUpdate 元数据 (0100000000000816)。',
'verify_su_found': '检测到 SystemUpdate: 要求版本 {raw} (参考显示 {ver})',
'verify_stats': '内容 {count} 个 / 合计 {mib} MiB / 因哈希不一致排除 {errors} 个',
'verify_secrets_ok': '秘密提取成功 (HMAC 密钥、LCS 口令)。',
'verify_secrets_ng': '秘密提取失败: {error}',
'verify_secrets_skip': '未指定 prod.keys / Switch 1 FW,已跳过秘密提取 (传输需要)。',
'ready_ok': '传输准备就绪。\n请前往步骤4。',
'ready_missing': '尚未准备就绪。\n缺少: {items}',
'miss_verify': '固件验证',
'miss_su': 'SystemUpdate 元数据',
'miss_secrets': '秘密提取',
'step5_note': '在 Switch 2 本体上选择使用“本地通信”的更新,并将本体放在 ESP32 附近。\n传输约 771MB,需要 15 分钟以上。\n传输期间请勿关闭本体电源。',
'nick_label': '昵称',
'start_btn': '开始传输',
'stop_btn': '停止',
'status_idle': '待机中',
'status_creating': '正在创建 LDN 网络…',
'status_waiting': '等待加入 (主机 {ip}) — 请从 Switch 2 的“通过本地通信更新”连接',
'status_lobby': 'LCS 大厅处理中…',
'status_sending': '正在传输固件…',
'status_progress': '正在传输固件… 本体报告 {mib} MiB',
'start_need_verify': '请先在步骤3进行验证。',
'start_need_secrets': '秘密提取尚未完成 (需要 prod.keys 和 Switch 1 FW)。',
'start_need_carrier': '尚未设置载体 (请从已解压的文件夹读取)。',
'sdi_error': '构建 SystemDeliveryInfo 失败: {error}',
'ldn_ready': '[传输] LDN 网络已创建。\n主机 IP {ip}',
'ldn_ended': '[传输] LDN 主机已结束: {error}',
'lcs_connected': '[LCS] Switch 2 已连接 ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] 已断开',
'lcs_error': '[LCS] 错误: {error}',
'nim_connected': '[nim] 传输连接 ({ip})',
'nim_done': '[nim] 传输会话已结束',
'nim_error': '[nim] 错误: {error}',
'stopped_msg': '[传输] 已停止',
'log_title': '日志',
'copy_log': '复制日志',
'log_copied': '日志已复制到剪贴板',
'boot_note_files': '※ prod.keys 和固件不包含在内。\n请自行准备。',
'boot_note_radio': '※ ESP32 的 radio 固件使用 pokeldn 发布的镜像 (.bin)。',
'page3_title': '步骤3：指定文件并验证',
'page4_title': '步骤4：传输',
'nav_prev': '上一步',
'nav_next': '下一步',
'page_indicator': '{cur} / {total}',
'carrier_title': '载体游戏',
'carrier_desc': '载体是用于本地通信会话的游戏。\nSwitch 2 会以该游戏的身份加入会话。\n因此,标题 ID 和版本必须与主机中安装的游戏一致。\n指定该游戏的已解压文件夹并点击“读取”,即可读取数值。\n本软件不解压 XCI/NSP。\n只读取已解压的文件。',
'carrier_folder_label': '已解压文件夹',
'carrier_read_btn': '读取',
'carrier_read_ok': '标题ID {tid} / 版本 {ver} / 显示版本 {disp} / 合计 {mib} MiB',
'carrier_read_ng': '读取载体失败：{error}',
'carrier_pending': '尚未读取',
'extract_link_label': '解压方法',
'backup_link_label': '如何备份游戏',
'keys_link_label': '如何获取密钥',
'channel_label': '频道',
'channel_auto': '自动',
'status_completed': '传输已完成',
'delivery_completed': '[传输] 传输已完成',
'verify_exfat_yes': 'exFAT：支持',
'verify_exfat_no': 'exFAT：不支持',
},
'zh-Hant': {
'app_title': 'NX2LocalUpdatar - Windows + ESP32 (原型)',
'language': '語言',
'step1_title': '步驟1: 連接 ESP32',
'step1_desc': '用 USB 線將 ESP32 板連接到 PC,選擇其 COM 連接埠,然後點擊「檢查連接」。\n將偵測晶片類型以及 pokeldn radio 韌體是否已刷入。',
'port_label': 'COM 連接埠',
'rescan_btn': '重新掃描',
'check_btn': '檢查連接',
'ports_found': '偵測到的 COM 連接埠: {ports}',
'ports_none': '找不到 COM 連接埠',
'check_running': '正在檢查連接…',
'check_no_port': '請先選擇 COM 連接埠。',
'check_chip_ok': '偵測到晶片: {chip}',
'check_chip_ng': '無法偵測到晶片。\n請檢查線材和 COM 連接埠。',
'check_radio_ok': 'pokeldn radio 韌體已回應 (版本 {version})。',
'check_radio_ng': '偵測到了晶片,但 pokeldn radio 韌體沒有回應。\n可能尚未刷入,請前往步驟2。',
'result_pending': '尚未檢查',
'unsupported_warning': 'ESP32-C2 / ESP32-C5 / ESP32-H2 / ESP32-P4 無法使用。\nESP32-H2 根本沒有 Wi-Fi。',
'supported_list': '可用的晶片: 初代 ESP32 (透過 USB 轉序列)、ESP32-S2 (僅原生 USB)、ESP32-S3 (原生 USB/序列轉換)、ESP32-C3 (原生 USB/序列轉換)、ESP32-C6 (原生 USB/序列轉換)',
'recommend_note': '推薦: 首選 ESP32-S3 (原生 USB 約 880KB/s,是此用途中最快的等級)。\nESP32-C3 / C6 也實用 (約 880KB/s 級)。\n初代 ESP32 透過序列轉換非常慢,不適合 771MB 的傳輸 (可以使用,但不推薦)。\nESP32-S2 僅支援原生 USB。',
'step2_title': '步驟2: 安裝到 ESP32',
'step2_desc': '選擇與您的晶片對應的 radio 韌體 (.bin),然後點擊「寫入 ESP32」。\n寫入需要數十秒。',
'step2_files': '各晶片對應的檔案: 初代 ESP32 = pokeldn-radio.bin / ESP32-S2 = pokeldn-radio-s2.bin / ESP32-S3 = pokeldn-radio-s3.bin / ESP32-C3 = pokeldn-radio-c3.bin / ESP32-C6 = pokeldn-radio-c6.bin',
'bin_label': '韌體 (.bin)',
'browse_btn': '瀏覽',
'flash_btn': '寫入 ESP32',
'flash_need': '請指定 COM 連接埠和.bin 檔案。',
'flash_running': '正在用 esptool 將 {img} 寫入 {port} (偏移 0x0)…',
'flash_done': '寫入完成。\n請在步驟1執行連接檢查,確認 radio 有回應。',
'flash_ng': '寫入失敗 (結束代碼 {code})。\n請查看日誌。',
'flash_error': '寫入失敗: {error}',
'step3_desc': '指定用於傳輸的檔案。\n將在步驟3進行驗證。',
'keys_label': 'prod.keys',
'nx1_label': 'Switch 1 FW 資料夾',
'nx2_label': 'Switch 2 FW 資料夾 (23.0.1)',
'step3_note': '韌體和金鑰不包含在本軟體中。\n請使用您自己準備的轉儲。\nSwitch 2 一側請使用恰好 23.0.1 版本的轉儲,不要使用其他版本。',
'step4_desc': '點擊「驗證」後,將對 Switch 2 韌體進行索引和雜湊檢查,並從 Switch 1 一側提取秘密,顯示傳輸準備是否就緒。',
'verify_btn': '驗證',
'verify_need_nx2': '未指定 Switch 2 FW 資料夾。',
'verify_index_error': '索引失敗: {error}',
'verify_su_missing': '找不到 SystemUpdate 中繼資料 (0100000000000816)。',
'verify_su_found': '偵測到 SystemUpdate: 要求版本 {raw} (參考顯示 {ver})',
'verify_stats': '內容 {count} 個 / 合計 {mib} MiB / 因雜湊不一致排除 {errors} 個',
'verify_secrets_ok': '秘密提取成功 (HMAC 金鑰、LCS 口令)。',
'verify_secrets_ng': '秘密提取失敗: {error}',
'verify_secrets_skip': '未指定 prod.keys / Switch 1 FW,已跳過秘密提取 (傳輸需要)。',
'ready_ok': '傳輸準備就緒。\n請前往步驟4。',
'ready_missing': '尚未準備就緒。\n缺少: {items}',
'miss_verify': '韌體驗證',
'miss_su': 'SystemUpdate 中繼資料',
'miss_secrets': '秘密提取',
'step5_note': '在 Switch 2 本體上選擇使用「本地通訊」的更新,並將本體放在 ESP32 附近。\n傳輸約 771MB,需要 15 分鐘以上。\n傳輸期間請勿關閉本體電源。',
'nick_label': '暱稱',
'start_btn': '開始傳輸',
'stop_btn': '停止',
'status_idle': '待機中',
'status_creating': '正在建立 LDN 網路…',
'status_waiting': '等待加入 (主機 {ip}) — 請從 Switch 2 的「透過本地通訊更新」連接',
'status_lobby': 'LCS 大廳處理中…',
'status_sending': '正在傳輸韌體…',
'status_progress': '正在傳輸韌體… 本體報告 {mib} MiB',
'start_need_verify': '請先在步驟3進行驗證。',
'start_need_secrets': '秘密提取尚未完成 (需要 prod.keys 和 Switch 1 FW)。',
'start_need_carrier': '尚未設定載體 (請從已解壓的資料夾讀取)。',
'sdi_error': '建立 SystemDeliveryInfo 失敗: {error}',
'ldn_ready': '[傳輸] LDN 網路已建立。\n主機 IP {ip}',
'ldn_ended': '[傳輸] LDN 主機已結束: {error}',
'lcs_connected': '[LCS] Switch 2 已連接 ({ip})',
'lcs_join': '[LCS] JOIN: {name}',
'lcs_left': '[LCS] 已斷開',
'lcs_error': '[LCS] 錯誤: {error}',
'nim_connected': '[nim] 傳輸連接 ({ip})',
'nim_done': '[nim] 傳輸會話已結束',
'nim_error': '[nim] 錯誤: {error}',
'stopped_msg': '[傳輸] 已停止',
'log_title': '日誌',
'copy_log': '複製日誌',
'log_copied': '日誌已複製到剪貼簿',
'boot_note_files': '※ prod.keys 和韌體不包含在內。\n請自行準備。',
'boot_note_radio': '※ ESP32 的 radio 韌體使用 pokeldn 發布的映像 (.bin)。',
'page3_title': '步驟3：指定檔案並驗證',
'page4_title': '步驟4：傳輸',
'nav_prev': '上一步',
'nav_next': '下一步',
'page_indicator': '{cur} / {total}',
'carrier_title': '載體遊戲',
'carrier_desc': '載體是用於本地通訊會話的遊戲。\nSwitch 2 會以該遊戲的身份加入會話。\n因此,標題 ID 和版本必須與主機中安裝的遊戲一致。\n指定該遊戲的已解壓資料夾並點擊「讀取」,即可讀取數值。\n本軟體不解壓 XCI/NSP。\n只讀取已解壓的檔案。',
'carrier_folder_label': '已解壓資料夾',
'carrier_read_btn': '讀取',
'carrier_read_ok': '標題ID {tid} / 版本 {ver} / 顯示版本 {disp} / 合計 {mib} MiB',
'carrier_read_ng': '讀取載體失敗：{error}',
'carrier_pending': '尚未讀取',
'extract_link_label': '解壓方法',
'backup_link_label': '如何備份遊戲',
'keys_link_label': '如何取得金鑰',
'channel_label': '頻道',
'channel_auto': '自動',
'status_completed': '傳輸已完成',
'delivery_completed': '[傳輸] 傳輸已完成',
'verify_exfat_yes': 'exFAT：支援',
'verify_exfat_no': 'exFAT：不支援',
},
}


# Keys for the verify-result variation line and the missing-content stop,
# merged into I18N so every language carries the same key set.
_EXTRA_I18N: dict[str, dict[str, str]] = {
"ja": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "不明", "status_missing": "ダンプに無い中身を要求されたため停止しました", "nim_missing": "[nim] ダンプに無い中身が要求されました: {kind} {target}"},
"en": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "unknown", "status_missing": "Stopped: the console requested content that is not in the dump", "nim_missing": "[nim] Requested content is not in the dump: {kind} {target}"},
"fr": {"verify_variation": "Variation : {value}", "verify_variation_unknown": "inconnu", "status_missing": "Arrêté : la console a demandé un contenu absent du dump", "nim_missing": "[nim] Le contenu demandé est absent du dump : {kind} {target}"},
"de": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "unbekannt", "status_missing": "Gestoppt: Die Konsole hat Inhalte angefordert, die nicht im Dump sind", "nim_missing": "[nim] Angeforderte Inhalte sind nicht im Dump: {kind} {target}"},
"it": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "sconosciuto", "status_missing": "Fermato: la console ha richiesto contenuti assenti nel dump", "nim_missing": "[nim] Il contenuto richiesto non è nel dump: {kind} {target}"},
"es": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "desconocido", "status_missing": "Detenido: la consola solicitó contenido que no está en el volcado", "nim_missing": "[nim] El contenido solicitado no está en el volcado: {kind} {target}"},
"ru": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "неизвестно", "status_missing": "Остановлено: консоль запросила содержимое, отсутствующее в дампе", "nim_missing": "[nim] Запрошенное содержимое отсутствует в дампе: {kind} {target}"},
"pt": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "desconhecido", "status_missing": "Parado: a consola pediu conteúdo que não está no dump", "nim_missing": "[nim] O conteúdo pedido não está no dump: {kind} {target}"},
"pl": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "nieznany", "status_missing": "Zatrzymano: konsola zażądała zawartości, której nie ma w zrzucie", "nim_missing": "[nim] Żądana zawartość nie występuje w zrzucie: {kind} {target}"},
"ko": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "알 수 없음", "status_missing": "중지됨: 본체가 덤프에 없는 콘텐츠를 요청했습니다", "nim_missing": "[nim] 요청된 콘텐츠가 덤프에 없습니다: {kind} {target}"},
"zh-Hans": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "未知", "status_missing": "已停止：主机请求了转储中没有的内容", "nim_missing": "[nim] 请求的内容不在转储中：{kind} {target}"},
"zh-Hant": {"verify_variation": "Variation: {value}", "verify_variation_unknown": "未知", "status_missing": "已停止：主機請求了轉儲中沒有的內容", "nim_missing": "[nim] 請求的內容不在轉儲中：{kind} {target}"},
}
for _lang, _entries in _EXTRA_I18N.items():
    I18N[_lang].update(_entries)


_LANG_BY_NAME = {
    "japanese": "ja", "english": "en", "french": "fr", "german": "de",
    "italian": "it", "spanish": "es", "russian": "ru", "portuguese": "pt",
    "polish": "pl", "korean": "ko",
}


def detect_language(locale_name: str | None = None) -> str:
    """Map a system locale to one of the 12 supported language codes.

    With no argument, the locale comes from locale.getlocale() and then
    the LC_ALL / LC_MESSAGES / LANG environment variables, so it works
    on both Windows (e.g. "Japanese_Japan") and Linux ("ja_JP.UTF-8").
    zh_CN -> zh-Hans, zh_TW / zh_HK -> zh-Hant, anything unknown -> en.
    """
    if locale_name is None:
        try:
            locale_name = locale.getlocale()[0]
        except Exception:
            locale_name = None
        if not locale_name:
            locale_name = (os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES")
                           or os.environ.get("LANG") or "")
    s = (locale_name or "").strip().lower().replace("-", "_")
    if not s or s in ("c", "posix"):
        return "en"
    if s.startswith("zh") or s.startswith("chinese"):
        if any(tok in s for tok in ("_tw", "_hk", "_mo", "hant", "traditional")):
            return "zh-Hant"
        return "zh-Hans"
    base = re.split(r"[_.]", s)[0]
    if base in LANGS:
        return base
    return _LANG_BY_NAME.get(base, "en")


class ConnStream:
    """Adapt a tcp_stack TcpConn to the stream contract (recv_exact)."""

    def __init__(self, conn):
        self._conn = conn
        self._buf = bytearray()
        self._eof = False

    def recv_exact(self, n: int):
        while len(self._buf) < n and not self._eof:
            chunk = self._conn.recv(min(65536, n - len(self._buf)) or 1)
            if not chunk:
                self._eof = True
                break
            self._buf += chunk
        if len(self._buf) >= n:
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out
        if not self._buf:
            return None  # clean EOF at a message boundary
        raise EOFError("connection closed mid-message")

    def sendall(self, data: bytes) -> None:
        self._conn.sendall(data)

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass


def list_serial_ports() -> list[tuple[str, int | None, int | None]]:
    """(device, vid, pid) for every serial port, ordered for the UI:
    Espressif native USB (VID 0x303A) first, other ports next, and
    USB-serial bridge chips (VID 0x1A86) last."""
    try:
        from serial.tools import list_ports
        found = [(p.device, p.vid, p.pid) for p in list_ports.comports()]
    except Exception:
        return []

    def rank(item: tuple[str, int | None, int | None]) -> tuple[int, str]:
        _dev, vid, _pid = item
        if vid == ESPRESSIF_VID:
            return (0, _dev)
        if vid == UART_BRIDGE_VID:
            return (2, _dev)
        return (1, _dev)

    return sorted(found, key=rank)


def probe_radio(port: str) -> tuple[str, str]:
    """Open the pokeldn radio on `port` and return (target, firmware_version).

    Mirrors ldn_host's pokeldn path resolution. Raises on any failure
    (no board, no radio firmware, protocol mismatch).
    """
    import ldn_host

    root = next((r for r in ldn_host._pokeldn_roots() if (r / "pokeldn").is_dir()), None)
    if root is None:
        raise RuntimeError("pokeldn checkout not found")
    for folder in (str(root), str(root / "vendor" / "LDN")):
        if folder not in sys.path:
            sys.path.insert(0, folder)
    from pokeldn.ldn.esp32 import Radio

    radio = Radio.open_serial(port)
    try:
        info = radio.info
        return info.target, info.firmware_version
    finally:
        radio.close()

# ---- keys added for the web UI (path paste fields, carrier reading) ----
_WEB_I18N: dict[str, dict[str, str]] = {
"ja": {"path_paste_hint_file": "パスを貼り付ける欄です。\nエクスプローラーでコピーしたファイルのパスを貼ってください。", "path_paste_hint_dir": "パスを貼り付ける欄です。\nエクスプローラーでコピーしたフォルダのパスを貼ってください。", "path_found": "見つかりました", "path_not_found": "見つかりません", "carrier_reading": "読み取り中です"},
"en": {"path_paste_hint_file": "Paste a path into this field.\nCopy the file's path in Explorer and paste it here.", "path_paste_hint_dir": "Paste a path into this field.\nCopy the folder's path in Explorer and paste it here.", "path_found": "Found", "path_not_found": "Not found", "carrier_reading": "Reading…"},
"fr": {"path_paste_hint_file": "Collez un chemin dans ce champ.\nCopiez le chemin du fichier dans l'Explorateur et collez-le ici.", "path_paste_hint_dir": "Collez un chemin dans ce champ.\nCopiez le chemin du dossier dans l'Explorateur et collez-le ici.", "path_found": "Trouvé", "path_not_found": "Introuvable", "carrier_reading": "Lecture…"},
"de": {"path_paste_hint_file": "Fügen Sie einen Pfad in dieses Feld ein.\nKopieren Sie den Dateipfad im Explorer und fügen Sie ihn hier ein.", "path_paste_hint_dir": "Fügen Sie einen Pfad in dieses Feld ein.\nKopieren Sie den Ordnerpfad im Explorer und fügen Sie ihn hier ein.", "path_found": "Gefunden", "path_not_found": "Nicht gefunden", "carrier_reading": "Wird gelesen…"},
"it": {"path_paste_hint_file": "Incolla un percorso in questo campo.\nCopia il percorso del file in Esplora file e incollalo qui.", "path_paste_hint_dir": "Incolla un percorso in questo campo.\nCopia il percorso della cartella in Esplora file e incollalo qui.", "path_found": "Trovato", "path_not_found": "Non trovato", "carrier_reading": "Lettura…"},
"es": {"path_paste_hint_file": "Pega una ruta en este campo.\nCopia la ruta del archivo en el Explorador y pégala aquí.", "path_paste_hint_dir": "Pega una ruta en este campo.\nCopia la ruta de la carpeta en el Explorador y pégala aquí.", "path_found": "Encontrado", "path_not_found": "No encontrado", "carrier_reading": "Leyendo…"},
"ru": {"path_paste_hint_file": "Вставьте путь в это поле.\nСкопируйте путь к файлу в Проводнике и вставьте его сюда.", "path_paste_hint_dir": "Вставьте путь в это поле.\nСкопируйте путь к папке в Проводнике и вставьте его сюда.", "path_found": "Найдено", "path_not_found": "Не найдено", "carrier_reading": "Чтение…"},
"pt": {"path_paste_hint_file": "Cole um caminho neste campo.\nCopie o caminho do ficheiro no Explorador e cole-o aqui.", "path_paste_hint_dir": "Cole um caminho neste campo.\nCopie o caminho da pasta no Explorador e cole-o aqui.", "path_found": "Encontrado", "path_not_found": "Não encontrado", "carrier_reading": "A ler…"},
"pl": {"path_paste_hint_file": "Wklej ścieżkę w to pole.\nSkopiuj ścieżkę pliku w Eksploratorze i wklej ją tutaj.", "path_paste_hint_dir": "Wklej ścieżkę w to pole.\nSkopiuj ścieżkę folderu w Eksploratorze i wklej ją tutaj.", "path_found": "Znaleziono", "path_not_found": "Nie znaleziono", "carrier_reading": "Odczytywanie…"},
"ko": {"path_paste_hint_file": "이 칸에 경로를 붙여넣으세요.\n탐색기에서 파일 경로를 복사해 붙여넣어 주세요.", "path_paste_hint_dir": "이 칸에 경로를 붙여넣으세요.\n탐색기에서 폴더 경로를 복사해 붙여넣어 주세요.", "path_found": "찾았습니다", "path_not_found": "찾을 수 없습니다", "carrier_reading": "읽는 중입니다"},
"zh-Hans": {"path_paste_hint_file": "请在此栏粘贴路径。\n在资源管理器中复制文件路径后粘贴到这里。", "path_paste_hint_dir": "请在此栏粘贴路径。\n在资源管理器中复制文件夹路径后粘贴到这里。", "path_found": "已找到", "path_not_found": "未找到", "carrier_reading": "正在读取…"},
"zh-Hant": {"path_paste_hint_file": "請在此欄貼上路徑。\n在檔案總管中複製檔案路徑後貼到這裡。", "path_paste_hint_dir": "請在此欄貼上路徑。\n在檔案總管中複製資料夾路徑後貼到這裡。", "path_found": "已找到", "path_not_found": "未找到", "carrier_reading": "正在讀取…"},
}
for _lang, _entries in _WEB_I18N.items():
    I18N[_lang].update(_entries)

# ---- keys for the pokeldn base-library state and the auto-update ----
_FETCH_I18N: dict[str, dict[str, str]] = {
"ja": {"pokeldn_ready": "土台ライブラリ (pokeldn): 準備完了", "pokeldn_downloading": "土台ライブラリ (pokeldn): 取得中…", "pokeldn_missing": "土台ライブラリ (pokeldn): 未取得", "update_available": "新しいバージョンがあります: {version}", "update_btn": "更新する", "update_downloading": "更新をダウンロードしています…", "update_failed": "更新に失敗しました: {error}", "update_applying": "更新を適用します。アプリを再起動します…"},
"en": {"pokeldn_ready": "Base library (pokeldn): ready", "pokeldn_downloading": "Base library (pokeldn): fetching…", "pokeldn_missing": "Base library (pokeldn): not fetched yet", "update_available": "A new version is available: {version}", "update_btn": "Update now", "update_downloading": "Downloading the update…", "update_failed": "Update failed: {error}", "update_applying": "Applying the update. The app will restart…"},
"fr": {"pokeldn_ready": "Bibliothèque de base (pokeldn) : prête", "pokeldn_downloading": "Bibliothèque de base (pokeldn) : récupération…", "pokeldn_missing": "Bibliothèque de base (pokeldn) : non récupérée", "update_available": "Une nouvelle version est disponible : {version}", "update_btn": "Mettre à jour", "update_downloading": "Téléchargement de la mise à jour…", "update_failed": "Échec de la mise à jour : {error}", "update_applying": "Application de la mise à jour. L'application va redémarrer…"},
"de": {"pokeldn_ready": "Basisbibliothek (pokeldn): bereit", "pokeldn_downloading": "Basisbibliothek (pokeldn): wird abgerufen…", "pokeldn_missing": "Basisbibliothek (pokeldn): nicht abgerufen", "update_available": "Eine neue Version ist verfügbar: {version}", "update_btn": "Jetzt aktualisieren", "update_downloading": "Update wird heruntergeladen…", "update_failed": "Update fehlgeschlagen: {error}", "update_applying": "Update wird angewendet. Die App startet neu…"},
"it": {"pokeldn_ready": "Libreria di base (pokeldn): pronta", "pokeldn_downloading": "Libreria di base (pokeldn): download in corso…", "pokeldn_missing": "Libreria di base (pokeldn): non scaricata", "update_available": "È disponibile una nuova versione: {version}", "update_btn": "Aggiorna ora", "update_downloading": "Download dell'aggiornamento…", "update_failed": "Aggiornamento non riuscito: {error}", "update_applying": "Applicazione dell'aggiornamento. L'app si riavvierà…"},
"es": {"pokeldn_ready": "Biblioteca base (pokeldn): lista", "pokeldn_downloading": "Biblioteca base (pokeldn): descargando…", "pokeldn_missing": "Biblioteca base (pokeldn): no descargada", "update_available": "Hay una nueva versión disponible: {version}", "update_btn": "Actualizar ahora", "update_downloading": "Descargando la actualización…", "update_failed": "La actualización falló: {error}", "update_applying": "Aplicando la actualización. La app se reiniciará…"},
"ru": {"pokeldn_ready": "Базовая библиотека (pokeldn): готова", "pokeldn_downloading": "Базовая библиотека (pokeldn): загрузка…", "pokeldn_missing": "Базовая библиотека (pokeldn): не загружена", "update_available": "Доступна новая версия: {version}", "update_btn": "Обновить", "update_downloading": "Загрузка обновления…", "update_failed": "Ошибка обновления: {error}", "update_applying": "Применение обновления. Приложение перезапустится…"},
"pt": {"pokeldn_ready": "Biblioteca base (pokeldn): pronta", "pokeldn_downloading": "Biblioteca base (pokeldn): a obter…", "pokeldn_missing": "Biblioteca base (pokeldn): não obtida", "update_available": "Está disponível uma nova versão: {version}", "update_btn": "Atualizar agora", "update_downloading": "A transferir a atualização…", "update_failed": "A atualização falhou: {error}", "update_applying": "A aplicar a atualização. A app será reiniciada…"},
"pl": {"pokeldn_ready": "Biblioteka bazowa (pokeldn): gotowa", "pokeldn_downloading": "Biblioteka bazowa (pokeldn): pobieranie…", "pokeldn_missing": "Biblioteka bazowa (pokeldn): nie pobrana", "update_available": "Dostępna jest nowa wersja: {version}", "update_btn": "Aktualizuj teraz", "update_downloading": "Pobieranie aktualizacji…", "update_failed": "Aktualizacja nie powiodła się: {error}", "update_applying": "Stosowanie aktualizacji. Aplikacja uruchomi się ponownie…"},
"ko": {"pokeldn_ready": "기본 라이브러리 (pokeldn): 준비 완료", "pokeldn_downloading": "기본 라이브러리 (pokeldn): 가져오는 중…", "pokeldn_missing": "기본 라이브러리 (pokeldn): 아직 가져오지 않음", "update_available": "새 버전이 있습니다: {version}", "update_btn": "지금 업데이트", "update_downloading": "업데이트를 다운로드하는 중입니다…", "update_failed": "업데이트에 실패했습니다: {error}", "update_applying": "업데이트를 적용합니다. 앱이 다시 시작됩니다…"},
"zh-Hans": {"pokeldn_ready": "基础库 (pokeldn):已就绪", "pokeldn_downloading": "基础库 (pokeldn):正在获取…", "pokeldn_missing": "基础库 (pokeldn):尚未获取", "update_available": "有新版本可用:{version}", "update_btn": "立即更新", "update_downloading": "正在下载更新…", "update_failed": "更新失败:{error}", "update_applying": "正在应用更新。应用将重启…"},
"zh-Hant": {"pokeldn_ready": "基礎庫 (pokeldn):已就緒", "pokeldn_downloading": "基礎庫 (pokeldn):正在取得…", "pokeldn_missing": "基礎庫 (pokeldn):尚未取得", "update_available": "有新版本可用:{version}", "update_btn": "立即更新", "update_downloading": "正在下載更新…", "update_failed": "更新失敗:{error}", "update_applying": "正在套用更新。應用將重新啟動…"},
}
for _lang, _entries in _FETCH_I18N.items():
    I18N[_lang].update(_entries)


class WebApp:
    """Server-side state and workers behind the web UI.

    One instance is shared by every browser connection (the UI is a
    local single-user page). Field values live here (mirrored to
    settings.json); results, status, the carrier summary and log lines
    are rendered server-side in the current language and pushed to the
    page over Server-Sent Events.
    """

    PAGE_COUNT = 4
    _TEXT_KEYS = ("port", "keys", "nx1", "nx2", "bin", "nickname", "carrier_folder")

    def __init__(self):
        self._settings = load_settings()
        saved_lang = self._settings.get("language")
        self.lang = saved_lang if saved_lang in LANGS else detect_language()
        self.catalog: FirmwareCatalog | None = None
        self.secrets = None
        self.stop_event = threading.Event()
        self.tcp_server: TcpServer | None = None
        self.ldn_host = None
        self.running = False
        self._completed = False
        self._missing_stopped = False
        self._nim_threshold = False
        self._lcs_ready = False
        self._delivery_total = 0
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue] = set()
        self._log_lines: list[str] = []
        self._results: dict[int, list[tuple[str, dict]]] = {
            page: [("result_pending", {})] for page in (1, 2, 3)}
        self._status_spec: tuple[str, dict] = ("status_idle", {})
        self._carrier_override: str | None = None
        self._pokeldn_state = "downloading"  # ready | downloading | missing
        self._pokeldn_path: str | None = None
        self._pokeldn_thread: threading.Thread | None = None
        self._update_info: dict | None = None
        self._update_busy = False
        self.values: dict = {
            "port": "", "keys": "", "nx1": "", "nx2": "", "bin": "",
            "nickname": "PCUpdater", "carrier_folder": "",
            "carrier_custom": None, "channel": "auto",
        }
        self._restore_settings()

    # ---------- settings ----------
    def _restore_settings(self) -> None:
        s = self._settings
        for key in self._TEXT_KEYS:
            value = s.get(key)
            if isinstance(value, str) and value:
                self.values[key] = value
        custom = s.get("carrier_custom")
        if isinstance(custom, dict) and "title_id" in custom:
            self.values["carrier_custom"] = custom
        if s.get("channel") in ("auto", "1", "6", "11"):
            self.values["channel"] = s["channel"]

    def _save(self) -> None:
        data = dict(self.values)
        data["language"] = self.lang
        save_settings(data)

    def update_settings(self, partial: dict) -> None:
        if not isinstance(partial, dict):
            return
        for key in self._TEXT_KEYS:
            value = partial.get(key)
            if isinstance(value, str):
                self.values[key] = value
        if partial.get("channel") in ("auto", "1", "6", "11"):
            self.values["channel"] = partial["channel"]
        self._save()

    # ---------- i18n ----------
    def t(self, key: str, **fmt) -> str:
        s = I18N[self.lang][key]
        return s.format(**fmt) if fmt else s

    def set_language(self, lang: str) -> None:
        if lang not in I18N:
            return
        self.lang = lang
        self._carrier_override = None
        self._save()
        self._broadcast({"type": "language", "lang": lang})
        for page in (1, 2, 3):
            self._push_result(page)
        self._push_status()
        self._push_carrier()
        self._push_pokeldn()
        self._push_update()

    # ---------- events / log ----------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self, event: dict) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            q.put(event)

    def log_line(self, msg: str) -> None:
        text = str(msg)
        with self._lock:
            self._log_lines.append(text)
            del self._log_lines[:-1000]
        self._broadcast({"type": "log", "text": text})

    def log_key(self, key: str, **fmt) -> None:
        self.log_line(self.t(key, **fmt))

    # ---------- rendered state ----------
    def render_result(self, page: int) -> str:
        return "\n".join(self.t(k, **f) for k, f in self._results.get(page, []))

    def render_status(self) -> str:
        key, fmt = self._status_spec
        return self.t(key, **fmt)

    def _carrier_values(self) -> tuple[int, int, int, str] | None:
        """(title_id, app_version, size, display_version) for the advertise
        data, or None while no carrier has been read from a folder yet.
        There is no built-in preset: only values the user loaded count."""
        c = self.values["carrier_custom"]
        if not c:
            return None
        return (int(c["title_id"]), int(c["version"]), int(c["size"]),
                str(c["display_version"]))

    def carrier_text(self) -> str:
        if self._carrier_override is not None:
            return self._carrier_override
        values = self._carrier_values()
        if values is None:
            return self.t("carrier_pending")
        title_id, version, size, disp = values
        return self.t(
            "carrier_read_ok",
            tid=f"0x{title_id:016X}",
            ver=f"0x{version:08X}",
            disp=disp or "-",
            mib=f"{size / (1 << 20):.1f}",
        )

    def _set_result(self, page: int, specs: list[tuple[str, dict]]) -> None:
        self._results[page] = specs
        self._push_result(page)

    def _push_result(self, page: int) -> None:
        self._broadcast({"type": "result", "page": page,
                         "text": self.render_result(page)})

    def _set_status(self, key: str, **fmt) -> None:
        self._status_spec = (key, fmt)
        self._push_status()

    def _push_status(self) -> None:
        self._broadcast({"type": "status", "text": self.render_status()})

    def _push_carrier(self) -> None:
        self._broadcast({"type": "carrier", "text": self.carrier_text()})

    # ---------- pokeldn base library ----------
    def pokeldn_text(self) -> str:
        return self.t(f"pokeldn_{self._pokeldn_state}")

    def _push_pokeldn(self) -> None:
        self._broadcast({"type": "pokeldn", "text": self.pokeldn_text()})

    def _set_pokeldn_state(self, state: str) -> None:
        self._pokeldn_state = state
        self._push_pokeldn()

    def _pokeldn_fetch_worker(self) -> None:
        self._set_pokeldn_state("downloading")
        path = pokeldn_fetch.ensure_pokeldn(self.log_line)
        if path is not None:
            self._pokeldn_path = str(path)
            os.environ["NX2_POKELDN_PATH"] = str(path)
            self._set_pokeldn_state("ready")
        else:
            self._set_pokeldn_state("missing")

    def start_pokeldn_fetch(self) -> None:
        """Kick off the base-library fetch in the background (once)."""
        if self._pokeldn_thread is not None and self._pokeldn_thread.is_alive():
            return
        if pokeldn_fetch.find_existing() is not None and self._pokeldn_state == "ready":
            return
        self._pokeldn_thread = threading.Thread(
            target=self._pokeldn_fetch_worker, daemon=True)
        self._pokeldn_thread.start()

    def ensure_pokeldn_sync(self) -> bool:
        """Synchronous ensure for worker threads (connection check and
        delivery start): retries the fetch when the library is missing,
        then points ldn_host at the result via the environment."""
        if self._pokeldn_state == "ready" and self._pokeldn_path:
            return True
        path = pokeldn_fetch.ensure_pokeldn(self.log_line)
        if path is None:
            self._set_pokeldn_state("missing")
            return False
        self._pokeldn_path = str(path)
        os.environ["NX2_POKELDN_PATH"] = str(path)
        self._set_pokeldn_state("ready")
        return True

    # ---------- auto-update ----------
    def _push_update(self) -> None:
        self._broadcast({"type": "update", "update": self.update_payload()})

    def update_payload(self) -> dict | None:
        if self._update_info is None:
            return None
        return {
            "tag": self._update_info["tag"],
            "html_url": self._update_info["html_url"],
            "text": self.t("update_available", version=self._update_info["tag"]),
            "can_update": bool(getattr(sys, "frozen", False)),
        }

    def start_update_check(self) -> None:
        """Background check for a newer release (silent on failure)."""
        threading.Thread(target=self._update_check_worker, daemon=True).start()

    def _update_check_worker(self) -> None:
        info = updater.fetch_latest()
        if info is not None and updater.is_newer(info["tag"], VERSION):
            self._update_info = info
            self._push_update()

    def on_update(self) -> None:
        """The banner's Update button: exe builds only. Downloads the
        new exe, verifies its size, hands the swap to a .bat script
        and exits so the script can replace this process's binary."""
        if self._update_busy or self._update_info is None:
            return
        if not getattr(sys, "frozen", False):
            return
        self._update_busy = True
        threading.Thread(target=self._update_worker, daemon=True).start()

    def _update_worker(self) -> None:
        info = self._update_info
        try:
            self.log_key("update_downloading")
            stage_dir = Path(os.environ.get("TEMP") or ".") / "nx2-local-updatar-update"
            stage_dir.mkdir(parents=True, exist_ok=True)
            staged = stage_dir / updater.ASSET_NAME
            if not updater.download_asset(info["asset_url"], staged,
                                          info["asset_size"], self.log_line):
                self.log_key("update_failed", error="download")
                return
            current = Path(sys.executable)
            if not updater.launch_swap(current, staged, self.log_line):
                self.log_key("update_failed", error="swap")
                return
            self.log_key("update_applying")
            threading.Timer(0.8, lambda: os._exit(0)).start()
        except Exception as exc:
            self.log_key("update_failed", error=exc)
        finally:
            self._update_busy = False

    def state(self) -> dict:
        ports = [dev for dev, _vid, _pid in list_serial_ports()]
        return {
            "lang": self.lang,
            "langs": LANGS,
            "lang_names": LANG_NAMES,
            "values": {k: self.values[k] for k in self._TEXT_KEYS},
            "channel": self.values["channel"],
            "ports": ports,
            "selected_port": self.values["port"] if self.values["port"] in ports
                             else (ports[0] if ports else ""),
            "status": self.render_status(),
            "results": {str(p): self.render_result(p) for p in (1, 2, 3)},
            "carrier": self.carrier_text(),
            "pokeldn": self.pokeldn_text(),
            "version": VERSION,
            "update": self.update_payload(),
            "log": list(self._log_lines),
            "extract_url": EXTRACT_GUIDE_URL,
        }

    # ---------- page 1: connection check ----------
    def refresh_ports(self) -> dict:
        ports = list_serial_ports()
        devices = [dev for dev, _vid, _pid in ports]
        if self.values["port"] not in devices and devices:
            self.values["port"] = devices[0]
            self._save()
        if devices:
            self.log_key("ports_found", ports=", ".join(devices))
        else:
            self.log_key("ports_none")
        return {"ports": devices, "selected": self.values["port"]}

    def on_check(self, port: str) -> None:
        port = (port or "").strip()
        if port:
            self.values["port"] = port
            self._save()
        if not port:
            self._set_result(1, [("check_no_port", {})])
            return
        self._set_result(1, [("check_running", {})])
        threading.Thread(target=self._check_worker, args=(port,), daemon=True).start()

    def _check_worker(self, port: str) -> None:
        lines: list[tuple[str, dict]] = []
        # (a) chip detection via esptool
        chip = None
        try:
            proc = subprocess.run(
                _esptool_cmd() + ["--port", port, "chip-id"],
                capture_output=True, text=True, timeout=120)
            out = proc.stdout + proc.stderr
            for line in out.splitlines():
                if line.strip():
                    self.log_line(f"[check] {line}")
            m = (re.search(r"Chip is ([A-Za-z0-9._\-]+)", out)
                 or re.search(r"Chip type:\s*([A-Za-z0-9._\-]+)", out)
                 or re.search(r"\b(ESP32[\w\-]*)", out))
            if m:
                chip = m.group(1)
        except Exception as exc:
            self.log_line(f"[check] esptool: {exc}")
        if chip:
            lines.append(("check_chip_ok", {"chip": chip}))
        else:
            lines.append(("check_chip_ng", {}))
            self._set_result(1, lines)
            return
        # (b) pokeldn radio response (fetch the base library first if
        # it has not been downloaded yet)
        self.ensure_pokeldn_sync()
        try:
            _target, version = probe_radio(port)
            lines.append(("check_radio_ok", {"version": version or "?"}))
        except Exception as exc:
            self.log_line(f"[check] radio: {exc}")
            lines.append(("check_radio_ng", {}))
        self._set_result(1, lines)

    # ---------- page 2: flash ----------
    def on_flash(self, port: str, img: str) -> None:
        port, img = (port or "").strip(), (img or "").strip()
        if port:
            self.values["port"] = port
        if img:
            self.values["bin"] = img
        self._save()
        if not port or not img:
            self._set_result(2, [("flash_need", {})])
            return
        self._set_result(2, [("flash_running", {"img": img, "port": port})])
        threading.Thread(target=self._flash_worker, args=(port, img), daemon=True).start()

    def _flash_worker(self, port: str, img: str) -> None:
        cmd = _esptool_cmd() + ["--port", port,
                                "write-flash", "0x0", img]
        self.log_key("flash_running", img=img, port=port)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            for line in (proc.stdout + proc.stderr).splitlines():
                self.log_line(f"[flash] {line}")
            if proc.returncode == 0:
                self._set_result(2, [("flash_done", {})])
            else:
                self._set_result(2, [("flash_ng", {"code": proc.returncode})])
        except Exception as exc:
            self._set_result(2, [("flash_error", {"error": exc})])

    # ---------- page 3: verify ----------
    def on_verify(self) -> None:
        threading.Thread(target=self._verify_worker, daemon=True).start()

    def _verify_worker(self) -> None:
        nx2 = self.values["nx2"].strip()
        if not nx2:
            self._set_result(3, [("verify_need_nx2", {})])
            return
        try:
            cat = FirmwareCatalog.from_folder(nx2)
        except Exception as exc:
            self._set_result(3, [("verify_index_error", {"error": exc})])
            return
        self.catalog = cat
        lines: list[tuple[str, dict]] = []
        su = cat.system_update
        if su is None:
            lines.append(("verify_su_missing", {}))
        else:
            raw = su.target_version_raw
            ver = f"{(raw >> 26) & 0x3F}.{(raw >> 20) & 0x3F}.{(raw >> 16) & 0xF}"
            lines.append(("verify_su_found", {"raw": f"0x{raw:08X}", "ver": ver}))
        variation = su.variation if su is not None else None
        lines.append(("verify_variation", {
            "value": str(variation) if variation is not None
                     else self.t("verify_variation_unknown"),
        }))
        lines.append(("verify_stats", {
            "count": cat.content_count,
            "mib": f"{cat.total_size / (1 << 20):.1f}",
            "errors": cat.error_count,
        }))
        lines.append(("verify_exfat_yes" if cat.has_exfat else "verify_exfat_no", {}))
        keys_path, nx1 = self.values["keys"].strip(), self.values["nx1"].strip()
        if keys_path and nx1:
            try:
                self.secrets = derive_secrets(keys_path, nx1)
                lines.append(("verify_secrets_ok", {}))
            except Exception as exc:
                self.secrets = None
                lines.append(("verify_secrets_ng", {"error": exc}))
        else:
            lines.append(("verify_secrets_skip", {}))
        missing = []
        if su is None:
            missing.append(self.t("miss_su"))
        if self.secrets is None:
            missing.append(self.t("miss_secrets"))
        if missing:
            lines.append(("ready_missing", {"items": ", ".join(missing)}))
        else:
            lines.append(("ready_ok", {}))
        self._set_result(3, lines)

    # ---------- page 4: carrier ----------
    def on_carrier_read(self, folder: str) -> None:
        folder = (folder or "").strip()
        self.values["carrier_folder"] = folder
        self._save()
        self._carrier_override = self.t("carrier_reading")
        self._push_carrier()
        threading.Thread(target=self._carrier_read_worker, args=(folder,),
                         daemon=True).start()

    def _carrier_read_worker(self, folder: str) -> None:
        try:
            values = read_carrier_folder(folder)
        except Exception as exc:
            msg = self.t("carrier_read_ng", error=exc)
            self._carrier_override = msg
            self._push_carrier()
            self.log_line(msg)
            return
        self.values["carrier_custom"] = values
        self._carrier_override = None
        self._save()
        self._push_carrier()
        self.log_line(self.t(
            "carrier_read_ok",
            tid=f"0x{values['title_id']:016X}",
            ver=f"0x{values['version']:08X}",
            disp=values["display_version"] or "-",
            mib=f"{values['size'] / (1 << 20):.1f}",
        ))

    # ---------- page 4: delivery ----------
    def on_start(self) -> None:
        if self.running:
            return
        if self.catalog is None:
            self.log_key("start_need_verify")
            return
        if self.secrets is None:
            self.log_key("start_need_secrets")
            return
        if self._carrier_values() is None:
            self._set_status("start_need_carrier")
            self.log_key("start_need_carrier")
            return
        threading.Thread(target=self._start_worker, daemon=True).start()

    def _start_worker(self) -> None:
        from ldn_host import LdnHost  # deferred: needs pokeldn importable

        self.ensure_pokeldn_sync()  # retry the base-library fetch if missing
        self.stop_event.clear()
        self.running = True
        self._completed = False
        self._missing_stopped = False
        self._nim_threshold = False
        self._lcs_ready = False
        su = self.catalog.system_update
        self._delivery_total = su.total_size if su is not None else self.catalog.total_size
        self._set_status("status_creating")
        try:
            sdi = build_delivery_info(self.catalog, self.secrets.ns_hmac_key)
        except Exception as exc:
            self.log_key("sdi_error", error=exc)
            self.running = False
            return
        nickname = self.values["nickname"].strip() or "PCUpdater"
        carrier = self._carrier_values()
        if carrier is None:  # on_start guards this; never start without one
            self.running = False
            return
        c_title, c_version, c_size, c_disp = carrier

        def advertise_provider() -> bytes:
            return build_lcs_advertise_data(
                nickname=nickname,
                carrier_title_id=c_title,
                carrier_app_version=c_version,
                carrier_size=c_size,
                carrier_display_version=c_disp,
            )

        def on_ready(stack, host_ip: str):
            self.log_key("ldn_ready", ip=host_ip)
            self._set_status("status_waiting", ip=host_ip)
            if self.tcp_server is not None:
                # channel recreation: drop the previous session's server
                try:
                    self.tcp_server.close()
                except Exception:
                    pass
                self.tcp_server = None
            server = TcpServer(stack)
            self.tcp_server = server
            lcs_listener = server.listen(LCS_PORT)
            nim_listener = server.listen(NIM_PORT)
            threading.Thread(target=self._accept_lcs, args=(lcs_listener, sdi, host_ip, nickname),
                             daemon=True).start()
            threading.Thread(target=self._accept_nim, args=(nim_listener,), daemon=True).start()

        common = dict(
            serial_port=self.values["port"].strip() or None,
            prodkeys_path=self.values["keys"].strip() or None,
            passphrase=self.secrets.lcs_passphrase,
            nickname=nickname,
            advertise_provider=advertise_provider,
            log=self.log_line,
        )
        if self.values["channel"] == "auto":
            host = LdnHost(**common, auto_channels=AUTO_CHANNELS,
                           channel_timeout=CHANNEL_TIMEOUT)
        else:
            host = LdnHost(**common, channel=int(self.values["channel"]))
        self.ldn_host = host
        try:
            host.run(self.stop_event, on_ready)
        except Exception as exc:
            self.log_key("ldn_ended", error=exc)
        finally:
            self.running = False
            self.ldn_host = None
            if self._completed:
                self._set_status("status_completed")
            elif self._missing_stopped:
                self._set_status("status_missing")
            else:
                self._set_status("status_idle")

    def _accept_lcs(self, listener, sdi: bytes, host_ip: str, nickname: str) -> None:
        while not self.stop_event.is_set():
            try:
                conn = listener.accept(timeout=1.0)
            except Exception:
                continue
            if conn is None:
                continue
            self.log_key("lcs_connected", ip=conn.peer[0])
            self._set_status("status_lobby")
            if self.ldn_host is not None:
                self.ldn_host.notify_participant_joined()
            server = LcsHostServer(
                delivery_info=sdi,
                sender_ip=host_ip,
                host_nickname=nickname,
                auto_start=True,
                on_client_joined=lambda c: self.log_key("lcs_join", name=c.nickname),
                on_transfer_started=lambda: self._set_status("status_sending"),
                on_client_left=lambda: self.log_key("lcs_left"),
                on_ready_ack=self._on_delivery_ready_ack,
            )
            threading.Thread(target=self._run_lcs, args=(server, conn), daemon=True).start()

    def _run_lcs(self, server: LcsHostServer, conn) -> None:
        try:
            server.handle_stream(ConnStream(conn))
        except Exception as exc:
            self.log_key("lcs_error", error=exc)

    def _accept_nim(self, listener) -> None:
        while not self.stop_event.is_set():
            try:
                conn = listener.accept(timeout=1.0)
            except Exception:
                continue
            if conn is None:
                continue
            self.log_key("nim_connected", ip=conn.peer[0])
            server = NimServer(self.catalog)
            threading.Thread(target=self._run_nim, args=(server, conn), daemon=True).start()

    def _run_nim(self, server: NimServer, conn) -> None:
        def on_progress(reported: int):
            self._set_status("status_progress", mib=f"{reported / (1 << 20):.1f}")
            if self._delivery_total > 0 and reported >= 0.99 * self._delivery_total:
                self._nim_threshold = True
                self._maybe_complete()
        try:
            server.handle_stream(ConnStream(conn), on_progress=on_progress,
                                 on_missing=self._on_nim_missing)
            self.log_key("nim_done")
        except Exception as exc:
            self.log_key("nim_error", error=exc)

    def _on_nim_missing(self, kind: str, target: str) -> None:
        """The console asked for a meta/content the dump does not have:
        stop the delivery and say so (status + log), instead of leaving
        only the console-side error."""
        if not self.running or self._completed or self._missing_stopped:
            return
        self._missing_stopped = True
        self.log_key("nim_missing", kind=kind, target=target)
        self._set_status("status_missing")
        self._stop_transport()

    def _on_delivery_ready_ack(self) -> None:
        self._lcs_ready = True
        self._maybe_complete()

    def _maybe_complete(self) -> None:
        """Completion: nim progress >= 99% AND the LCS Ready ACK (0x1a)."""
        if not self.running or self._completed:
            return
        if not (self._nim_threshold and self._lcs_ready):
            return
        self._completed = True
        self.log_key("delivery_completed")
        self._set_status("status_completed")
        self._stop_transport()

    def _stop_transport(self) -> None:
        self.stop_event.set()
        if self.tcp_server is not None:
            try:
                self.tcp_server.close()
            except Exception:
                pass
            self.tcp_server = None

    def on_stop(self) -> None:
        self._stop_transport()
        self._set_status("status_idle")
        self.log_key("stopped_msg")



PAGE_HTML = r"""<!DOCTYPE html>
<html lang="%%INITIAL_LANG%%">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%%TITLE%%</title>
<style>
* { box-sizing: border-box; }
body { font-family: "Segoe UI", "Yu Gothic UI", "Meiryo", sans-serif; font-size: 17px; margin: 0; padding: 14px; background: #f2f2f5; color: #1c1c22; }
header, .page, #pager, #logcard { max-width: 1020px; margin-left: auto; margin-right: auto; }
header { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
h1 { font-size: 24px; margin: 6px 0; }
h2 { font-size: 20px; margin: 2px 0 10px; }
.card { background: #ffffff; border: 1px solid #b9b9c4; border-radius: 10px; padding: 16px 18px; margin-bottom: 14px; }
.desc { white-space: pre-line; margin: 8px 0; line-height: 1.55; }
.row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin: 10px 0; }
.row label { min-width: 190px; font-weight: 600; }
input[type="text"] { font-size: 17px; padding: 10px; flex: 1; min-width: 240px; border: 1px solid #9a9aa6; border-radius: 6px; }
select { font-size: 17px; padding: 10px; border: 1px solid #9a9aa6; border-radius: 6px; background: #ffffff; }
button { font-size: 17px; padding: 11px 22px; border: 1px solid #7a7a88; border-radius: 8px; background: #eceeff; cursor: pointer; }
button:disabled { opacity: 0.45; cursor: default; }
.hint { color: #555560; font-size: 15px; white-space: pre-line; margin: 0 0 10px 0; line-height: 1.5; }
.pathstate { font-size: 15px; color: #2456a6; min-width: 110px; }
.result, #status, #carrier_result { white-space: pre-line; background: #f7f7fa; border: 1px solid #d4d4de; border-radius: 8px; padding: 12px; margin-top: 12px; min-height: 26px; line-height: 1.55; }
#pager { display: flex; justify-content: space-between; align-items: center; margin-top: 4px; margin-bottom: 12px; }
#infobar { max-width: 1020px; margin: 0 auto 10px; display: flex; justify-content: space-between; gap: 12px; font-size: 14px; color: #555560; }
#updatebar { border-color: #c8a415; background: #fffbe8; }
#pageind { font-size: 17px; }
.loghead { display: flex; justify-content: space-between; align-items: center; }
.loghead h2 { margin: 0; }
#log { height: 230px; overflow-y: auto; border: 1px solid #d4d4de; border-radius: 8px; background: #ffffff; padding: 10px; font-size: 16px; line-height: 1.45; white-space: pre-wrap; word-break: break-all; margin-top: 10px; }
a { color: #1a5fb4; word-break: break-all; }
hr { border: none; border-top: 1px solid #d4d4de; margin: 14px 0; }
</style>
</head>
<body>
<header>
  <h1 data-i18n="app_title"></h1>
  <div class="row" style="margin:0">
    <label for="langsel" data-i18n="language" style="min-width:0"></label>
    <select id="langsel"></select>
  </div>
</header>

<div id="updatebar" class="card" style="display:none">
  <div class="row" style="margin:0">
    <span id="updatetext"></span>
    <button type="button" id="updatebtn" data-i18n="update_btn"></button>
    <a id="updatelink" href="#" target="_blank" rel="noopener" data-i18n="update_btn" style="display:none"></a>
  </div>
</div>

<div id="infobar">
  <span id="pokeldn_state"></span>
  <span id="version">%%VERSION%%</span>
</div>

<div id="page-1" class="page">
  <section class="card">
    <h2 data-i18n="step1_title"></h2>
    <p class="desc" data-i18n="step1_desc"></p>
    <p class="desc" data-i18n="supported_list"></p>
    <p class="desc" data-i18n="recommend_note"></p>
    <p class="desc" data-i18n="unsupported_warning"></p>
    <div class="row">
      <label for="port" data-i18n="port_label"></label>
      <select id="port"></select>
      <button type="button" id="rescan" data-i18n="rescan_btn"></button>
      <button type="button" id="check" data-i18n="check_btn"></button>
    </div>
    <div id="result1" class="result"></div>
  </section>
</div>

<div id="page-2" class="page">
  <section class="card">
    <h2 data-i18n="step2_title"></h2>
    <p class="desc" data-i18n="step2_desc"></p>
    <p class="desc" data-i18n="step2_files"></p>
    <p class="desc" data-i18n="supported_list"></p>
    <p class="desc" data-i18n="recommend_note"></p>
    <p class="desc" data-i18n="unsupported_warning"></p>
    <div class="row">
      <label for="bin" data-i18n="bin_label"></label>
      <input type="text" id="bin" autocomplete="off">
      <span class="pathstate" id="bin_state"></span>
    </div>
    <p class="hint" data-i18n="path_paste_hint_file"></p>
    <div class="row">
      <button type="button" id="flash" data-i18n="flash_btn"></button>
    </div>
    <div id="result2" class="result"></div>
  </section>
</div>

<div id="page-3" class="page">
  <section class="card">
    <h2 data-i18n="page3_title"></h2>
    <p class="desc" data-i18n="step3_desc"></p>
    <div class="row">
      <label for="keys" data-i18n="keys_label"></label>
      <input type="text" id="keys" autocomplete="off">
      <span class="pathstate" id="keys_state"></span>
    </div>
    <p class="hint" data-i18n="path_paste_hint_file"></p>
    <div class="row">
      <span data-i18n="keys_link_label"></span>
      <a id="keyslink" href="%%KEYS_URL%%" target="_blank" rel="noopener">%%KEYS_URL%%</a>
    </div>
    <div class="row">
      <label for="nx1" data-i18n="nx1_label"></label>
      <input type="text" id="nx1" autocomplete="off">
      <span class="pathstate" id="nx1_state"></span>
    </div>
    <p class="hint" data-i18n="path_paste_hint_dir"></p>
    <div class="row">
      <label for="nx2" data-i18n="nx2_label"></label>
      <input type="text" id="nx2" autocomplete="off">
      <span class="pathstate" id="nx2_state"></span>
    </div>
    <p class="hint" data-i18n="path_paste_hint_dir"></p>
    <p class="desc" data-i18n="step3_note"></p>
    <hr>
    <p class="desc" data-i18n="step4_desc"></p>
    <div class="row">
      <button type="button" id="verify" data-i18n="verify_btn"></button>
    </div>
    <div id="result3" class="result"></div>
  </section>
</div>

<div id="page-4" class="page">
  <section class="card">
    <h2 data-i18n="carrier_title"></h2>
    <p class="desc" data-i18n="carrier_desc"></p>
    <div class="row">
      <label for="carrier_folder" data-i18n="carrier_folder_label"></label>
      <input type="text" id="carrier_folder" autocomplete="off">
      <span class="pathstate" id="carrier_folder_state"></span>
      <button type="button" id="carrier_read" data-i18n="carrier_read_btn"></button>
    </div>
    <p class="hint" data-i18n="path_paste_hint_dir"></p>
    <div class="row">
      <span data-i18n="extract_link_label"></span>
      <a id="extractlink" href="%%EXTRACT_URL%%" target="_blank" rel="noopener">%%EXTRACT_URL%%</a>
    </div>
    <div class="row">
      <span data-i18n="backup_link_label"></span>
      <a id="backuplink" href="%%BACKUP_URL%%" target="_blank" rel="noopener">%%BACKUP_URL%%</a>
    </div>
    <div id="carrier_result"></div>
  </section>
  <section class="card">
    <h2 data-i18n="page4_title"></h2>
    <p class="desc" data-i18n="step5_note"></p>
    <div class="row">
      <label for="nickname" data-i18n="nick_label"></label>
      <input type="text" id="nickname" autocomplete="off" style="flex:0 1 320px">
    </div>
    <div class="row">
      <label for="channel" data-i18n="channel_label"></label>
      <select id="channel">
        <option value="auto" data-i18n="channel_auto"></option>
        <option value="1">1</option>
        <option value="6">6</option>
        <option value="11">11</option>
      </select>
    </div>
    <div class="row">
      <button type="button" id="start" data-i18n="start_btn"></button>
      <button type="button" id="stop" data-i18n="stop_btn"></button>
    </div>
    <div id="status"></div>
  </section>
</div>

<nav id="pager">
  <button type="button" id="prev" data-i18n="nav_prev"></button>
  <span id="pageind"></span>
  <button type="button" id="next" data-i18n="nav_next"></button>
</nav>

<section id="logcard" class="card">
  <div class="loghead">
    <h2 data-i18n="log_title"></h2>
    <button type="button" id="copylog" data-i18n="copy_log"></button>
  </div>
  <div id="log"></div>
</section>

<script>
var I18N = %%I18N_JSON%%;
var LANGS = %%LANGS_JSON%%;
var LANG_NAMES = %%LANG_NAMES_JSON%%;
var LANG = %%INITIAL_LANG_JSON%%;
var PAGE_COUNT = 4;
var curPage = 0;
var saveTimer = null;

function t(key, fmt) {
  var s = (I18N[LANG] && I18N[LANG][key]) || key;
  if (fmt) {
    for (var k in fmt) { s = s.split('{' + k + '}').join(String(fmt[k])); }
  }
  return s;
}

function el(id) { return document.getElementById(id); }
function val(id) { var e = el(id); return e ? e.value : ''; }
function setText(id, text) { var e = el(id); if (e) { e.textContent = text; } }

function applyLang(lang) {
  if (!I18N[lang]) { return; }
  LANG = lang;
  document.documentElement.lang = lang;
  document.title = t('app_title');
  var els = document.querySelectorAll('[data-i18n]');
  for (var i = 0; i < els.length; i++) {
    els[i].textContent = t(els[i].getAttribute('data-i18n'));
  }
  var states = document.querySelectorAll('.pathstate');
  for (var j = 0; j < states.length; j++) { states[j].textContent = ''; }
  renderPageInd();
}

function renderPageInd() {
  setText('pageind', t('page_indicator', {cur: curPage + 1, total: PAGE_COUNT}));
}

function showPage(n) {
  if (n < 0) { n = 0; }
  if (n > PAGE_COUNT - 1) { n = PAGE_COUNT - 1; }
  curPage = n;
  for (var i = 0; i < PAGE_COUNT; i++) {
    var p = el('page-' + (i + 1));
    if (p) { p.style.display = (i === curPage) ? '' : 'none'; }
  }
  el('prev').disabled = (curPage === 0);
  el('next').disabled = (curPage === PAGE_COUNT - 1);
  renderPageInd();
  try { history.replaceState(null, '', '#page' + (curPage + 1)); } catch (e) {}
}

function nextPage() { showPage(curPage + 1); }
function prevPage() { showPage(curPage - 1); }

function appendLog(line) {
  var box = el('log');
  if (!box) { return; }
  var div = document.createElement('div');
  div.textContent = line;
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}

function copyLog() {
  var box = el('log');
  var text = box ? (box.innerText || box.textContent || '') : '';
  function done() { appendLog(t('log_copied')); }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, done);
  } else {
    var ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); } catch (e) {}
    document.body.removeChild(ta);
    done();
  }
}

function post(path, obj) {
  return fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(obj || {})
  });
}

function collectSettings() {
  return {
    port: val('port'), keys: val('keys'), nx1: val('nx1'), nx2: val('nx2'),
    bin: val('bin'), nickname: val('nickname'),
    carrier_folder: val('carrier_folder'),
    channel: val('channel')
  };
}

function queueSave() {
  if (saveTimer) { clearTimeout(saveTimer); }
  saveTimer = setTimeout(function() { post('/api/settings', collectSettings()); }, 400);
}

function checkPath(inputId) {
  var span = el(inputId + '_state');
  if (!span) { return; }
  var p = val(inputId);
  if (!p) { span.textContent = ''; return; }
  post('/api/pathcheck', {path: p}).then(function(r) { return r.json(); })
    .then(function(j) { span.textContent = j.exists ? t('path_found') : t('path_not_found'); })
    .catch(function() {});
}

function fillPorts(ports, selected) {
  var sel = el('port');
  if (!sel) { return; }
  var cur = sel.value;
  sel.innerHTML = '';
  for (var i = 0; i < ports.length; i++) {
    var o = document.createElement('option');
    o.value = ports[i];
    o.textContent = ports[i];
    sel.appendChild(o);
  }
  if (selected && ports.indexOf(selected) >= 0) { sel.value = selected; }
  else if (cur && ports.indexOf(cur) >= 0) { sel.value = cur; }
}

function showUpdate(u) {
  var bar = el('updatebar');
  if (!bar) { return; }
  if (!u) { bar.style.display = 'none'; return; }
  bar.style.display = '';
  setText('updatetext', u.text || '');
  var btn = el('updatebtn'), link = el('updatelink');
  if (u.can_update) {
    btn.style.display = '';
    link.style.display = 'none';
  } else {
    btn.style.display = 'none';
    link.style.display = '';
    link.href = u.html_url || '#';
  }
}

function fillState(j) {
  if (j.lang && j.lang !== LANG) {
    el('langsel').value = j.lang;
    applyLang(j.lang);
  }
  setText('pokeldn_state', j.pokeldn || '');
  if (typeof j.version === 'string') { setText('version', j.version); }
  showUpdate(j.update || null);
  var v = j.values || {};
  var ids = ['keys', 'nx1', 'nx2', 'bin', 'nickname', 'carrier_folder'];
  for (var i = 0; i < ids.length; i++) {
    if (typeof v[ids[i]] === 'string') { el(ids[i]).value = v[ids[i]]; }
  }
  if (j.channel) { el('channel').value = j.channel; }
  fillPorts(j.ports || [], j.selected_port || '');
  setText('status', j.status || '');
  var res = j.results || {};
  for (var p = 1; p <= 3; p++) {
    if (typeof res[String(p)] === 'string') { setText('result' + p, res[String(p)]); }
  }
  setText('carrier_result', j.carrier || '');
  var box = el('log');
  if (box) {
    box.innerHTML = '';
    var lines = j.log || [];
    for (var k = 0; k < lines.length; k++) { appendLog(lines[k]); }
  }
  var paths = ['bin', 'keys', 'nx1', 'nx2', 'carrier_folder'];
  for (var m = 0; m < paths.length; m++) { checkPath(paths[m]); }
}

function onEvent(m) {
  if (m.type === 'log') { appendLog(m.text); }
  else if (m.type === 'status') { setText('status', m.text); }
  else if (m.type === 'result') { setText('result' + m.page, m.text); }
  else if (m.type === 'carrier') { setText('carrier_result', m.text); }
  else if (m.type === 'pokeldn') { setText('pokeldn_state', m.text); }
  else if (m.type === 'update') { showUpdate(m.update); }
  else if (m.type === 'language') {
    if (m.lang !== LANG) { el('langsel').value = m.lang; applyLang(m.lang); }
  }
}

function init() {
  var sel = el('langsel');
  for (var i = 0; i < LANGS.length; i++) {
    var o = document.createElement('option');
    o.value = LANGS[i];
    o.textContent = LANG_NAMES[LANGS[i]] || LANGS[i];
    sel.appendChild(o);
  }
  sel.value = LANG;
  var h = parseInt((location.hash || '').replace('#page', ''), 10);
  if (h >= 1 && h <= PAGE_COUNT) { curPage = h - 1; }
  applyLang(LANG);
  showPage(curPage);

  sel.addEventListener('change', function() {
    applyLang(sel.value);
    post('/api/language', {lang: sel.value});
  });
  el('prev').addEventListener('click', prevPage);
  el('next').addEventListener('click', nextPage);
  el('copylog').addEventListener('click', copyLog);
  el('rescan').addEventListener('click', function() {
    fetch('/api/ports').then(function(r) { return r.json(); })
      .then(function(j) { fillPorts(j.ports || [], j.selected || ''); })
      .catch(function() {});
  });
  el('check').addEventListener('click', function() {
    post('/api/check', {port: val('port')});
  });
  el('flash').addEventListener('click', function() {
    post('/api/flash', {port: val('port'), bin: val('bin')});
  });
  el('verify').addEventListener('click', function() {
    post('/api/verify', collectSettings());
  });
  el('carrier_read').addEventListener('click', function() {
    post('/api/carrier/read', {folder: val('carrier_folder')});
  });
  el('start').addEventListener('click', function() {
    post('/api/start', collectSettings());
  });
  el('stop').addEventListener('click', function() { post('/api/stop', {}); });
  el('updatebtn').addEventListener('click', function() { post('/api/update', {}); });
  el('channel').addEventListener('change', queueSave);
  el('port').addEventListener('change', queueSave);
  var texts = ['keys', 'nx1', 'nx2', 'bin', 'nickname', 'carrier_folder'];
  for (var k = 0; k < texts.length; k++) {
    (function(id) {
      el(id).addEventListener('change', function() { queueSave(); checkPath(id); });
    })(texts[k]);
  }

  if (window.fetch) {
    fetch('/api/state').then(function(r) { return r.json(); })
      .then(fillState).catch(function() {});
  }
  if (window.EventSource) {
    var es = new EventSource('/api/events');
    es.onmessage = function(ev) {
      try { onEvent(JSON.parse(ev.data)); } catch (e) {}
    };
  }
}

document.addEventListener('DOMContentLoaded', init);
</script>
</body>
</html>
"""


def render_page(app: WebApp) -> bytes:
    """The single HTML page, with the I18N table and initial language
    injected from the server-side dictionary (one source of truth)."""
    i18n_json = json.dumps(I18N, ensure_ascii=False).replace("</", "<\\/")
    html = (PAGE_HTML
            .replace("%%TITLE%%", I18N[app.lang]["app_title"])
            .replace("%%INITIAL_LANG%%", app.lang)
            .replace("%%EXTRACT_URL%%", EXTRACT_GUIDE_URL)
            .replace("%%KEYS_URL%%", KEYS_GUIDE_URL)
            .replace("%%BACKUP_URL%%", BACKUP_GUIDE_URL)
            .replace("%%VERSION%%", VERSION)
            .replace("%%I18N_JSON%%", i18n_json)
            .replace("%%LANGS_JSON%%", json.dumps(LANGS))
            .replace("%%LANG_NAMES_JSON%%", json.dumps(LANG_NAMES, ensure_ascii=False))
            .replace("%%INITIAL_LANG_JSON%%", json.dumps(app.lang)))
    return html.encode("utf-8")


def _make_handler(app: WebApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the console quiet
            pass

        def _send_bytes(self, data: bytes, content_type: str, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, obj, code: int = 200) -> None:
            self._send_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                             "application/json; charset=utf-8", code)

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return {}
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0].split("#", 1)[0]
            if path == "/":
                self._send_bytes(render_page(app), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._send_json(app.state())
            elif path == "/api/ports":
                self._send_json(app.refresh_ports())
            elif path == "/api/events":
                self._events()
            else:
                self._send_json({"error": "not found"}, 404)

        def _events(self) -> None:
            q = app.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                while True:
                    try:
                        event = q.get(timeout=15)
                        payload = json.dumps(event, ensure_ascii=False)
                    except queue.Empty:
                        payload = None
                    try:
                        if payload is None:
                            self.wfile.write(b": ping\n\n")
                        else:
                            self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
            finally:
                app.unsubscribe(q)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0].split("#", 1)[0]
            body = self._read_json()
            if path == "/api/settings":
                app.update_settings(body)
                self._send_json({"ok": True})
            elif path == "/api/language":
                app.set_language(str(body.get("lang") or ""))
                self._send_json({"ok": True, "lang": app.lang})
            elif path == "/api/pathcheck":
                raw = str(body.get("path") or "").strip()
                p = Path(raw) if raw else None
                exists = bool(p is not None and p.exists())
                kind = None
                if exists:
                    kind = "dir" if p.is_dir() else "file"
                self._send_json({"exists": exists, "kind": kind})
            elif path == "/api/check":
                app.on_check(str(body.get("port") or ""))
                self._send_json({"ok": True})
            elif path == "/api/flash":
                app.on_flash(str(body.get("port") or ""), str(body.get("bin") or ""))
                self._send_json({"ok": True})
            elif path == "/api/verify":
                app.update_settings(body)
                app.on_verify()
                self._send_json({"ok": True})
            elif path == "/api/carrier/read":
                app.on_carrier_read(str(body.get("folder") or ""))
                self._send_json({"ok": True})
            elif path == "/api/start":
                app.update_settings(body)
                app.on_start()
                self._send_json({"ok": True})
            elif path == "/api/stop":
                app.on_stop()
                self._send_json({"ok": True})
            elif path == "/api/update":
                app.on_update()
                self._send_json({"ok": True})
            else:
                self._send_json({"error": "not found"}, 404)

    return Handler


def main() -> None:
    app = WebApp()
    handler = _make_handler(app)
    server: ThreadingHTTPServer | None = None
    port = WEB_PORT_FIRST
    for cand in range(WEB_PORT_FIRST, WEB_PORT_FIRST + WEB_PORT_TRIES):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", cand), handler)
            port = cand
            break
        except OSError:
            continue
    if server is None:
        raise RuntimeError(f"no free port for the {APP_NAME} web UI")
    server.daemon_threads = True
    url = f"http://127.0.0.1:{port}/"
    app.log_line(f"{APP_NAME}: {url}")
    app.log_line(app.t("boot_note_files"))
    app.log_line(app.t("boot_note_radio"))
    print(f"{APP_NAME} UI: {url}", flush=True)
    app.start_pokeldn_fetch()
    app.start_update_check()
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app._stop_transport()
        server.server_close()


if __name__ == "__main__":
    main()
