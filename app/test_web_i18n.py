"""Tests for app/main.py (web UI): i18n consistency, detect_language,
settings location, page rendering smoke.

Run: .venv/bin/python app/test_web_i18n.py
The browser-side checks live in test_web_page.js (node + jsdom).
"""

from __future__ import annotations

import importlib.util
import string
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("nx2_main", HERE / "main.py")
main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(main)

FAILURES = []


def check(cond: bool, label: str) -> None:
    print(("[PASS] " if cond else "[FAIL] ") + label)
    if not cond:
        FAILURES.append(label)


# ---- 1. language set and key consistency ----
check(main.LANGS == ["ja", "en", "fr", "de", "it", "es", "ru", "pt", "pl", "ko",
                     "zh-Hans", "zh-Hant"], "LANGS has the 12 expected codes")
check(sorted(main.I18N.keys()) == sorted(main.LANGS), "I18N covers exactly the 12 languages")

base_keys = set(main.I18N["ja"])
for lang in main.LANGS:
    keys = set(main.I18N[lang])
    check(keys == base_keys,
          f"key set identical for {lang} ({len(keys)} keys)"
          + ("" if keys == base_keys else f" missing={sorted(base_keys - keys)} extra={sorted(keys - base_keys)}"))
print(f"key count per language: {len(base_keys)}")

for key in ("unsupported_warning", "supported_list", "recommend_note", "step2_files",
            "page3_title", "page4_title", "nav_prev", "nav_next", "page_indicator",
            "carrier_title", "carrier_desc", "carrier_folder_label",
            "carrier_read_btn", "carrier_read_ok", "carrier_read_ng", "carrier_pending",
            "start_need_carrier",
            "extract_link_label", "backup_link_label", "keys_link_label", "channel_label", "channel_auto",
            "status_completed", "delivery_completed",
            "verify_exfat_yes", "verify_exfat_no",
            "verify_variation", "verify_variation_unknown",
            "status_missing", "nim_missing",
            "path_paste_hint_file", "path_paste_hint_dir",
            "path_found", "path_not_found", "carrier_reading",
            "pokeldn_ready", "pokeldn_downloading", "pokeldn_missing",
            "update_available", "update_btn", "update_downloading",
            "update_failed", "update_applying"):
    check(all(key in main.I18N[lang] for lang in main.LANGS), f"key '{key}' present in all languages")
warn = main.I18N["en"]["unsupported_warning"]
check(all(tok in warn for tok in ("ESP32-C2", "ESP32-C5", "ESP32-H2", "ESP32-P4", "Wi-Fi")),
      "unsupported_warning names C2/C5/H2/P4 and the H2 Wi-Fi note")

# ---- 2. name change ----
check(main.APP_NAME == "NX2LocalUpdatar", "APP_NAME is NX2LocalUpdatar")
for lang in main.LANGS:
    check(main.I18N[lang]["app_title"].startswith("NX2LocalUpdatar"),
          f"app_title renamed in {lang}")
    check("NX2 Local Updater" not in " ".join(main.I18N[lang].values()),
          f"no old name left in {lang} strings")
check("nx2-local-updatar" in str(main.settings_path()),
      "settings live under nx2-local-updatar")

# ---- 3. placeholders are consistent and formattable in every language ----
DUMMY = {
    "ports": "COM3", "chip": "ESP32-S3", "version": "1.4.0", "img": "fw.bin",
    "port": "COM3", "code": 2, "error": "boom", "raw": "0x00000000", "ver": "0.0.0",
    "count": 3, "mib": "1.5", "errors": 1, "items": "x, y", "ip": "169.254.0.1",
    "name": "PCUpdater", "tid": "0x0100000000000000", "disp": "1.0.0",
    "cur": 1, "total": 4, "value": "12", "kind": "content",
    "target": "0123456789abcdeffedcba9876543210",
}
formatter = string.Formatter()
for lang in main.LANGS:
    bad = []
    for key, text in main.I18N[lang].items():
        fields = {f for _, f, _, _ in formatter.parse(text) if f}
        try:
            text.format(**DUMMY)
        except (KeyError, IndexError, ValueError) as exc:
            bad.append(f"{key}: {exc}")
        unknown = fields - set(DUMMY)
        if unknown:
            bad.append(f"{key}: unknown placeholders {sorted(unknown)}")
    check(not bad, f"all strings formattable in {lang}" + ("" if not bad else f" -> {bad}"))

# ---- 4. detect_language ----
CASES = {
    "ja_JP": "ja", "ja-JP": "ja", "ja_JP.UTF-8": "ja", "Japanese_Japan": "ja",
    "en_US": "en", "en_GB": "en", "English_United States": "en",
    "zh_CN": "zh-Hans", "zh-Hans-CN": "zh-Hans", "Chinese_China": "zh-Hans",
    "zh_TW": "zh-Hant", "zh_HK": "zh-Hant", "zh-Hant-TW": "zh-Hant",
    "fr_FR": "fr", "de_DE": "de", "it_IT": "it", "es_ES": "es", "ru_RU": "ru",
    "pt_BR": "pt", "pl_PL": "pl", "ko_KR": "ko",
    "xx_YY": "en", "": "en", "C": "en", "POSIX": "en",
}
for given, expected in CASES.items():
    got = main.detect_language(given)
    check(got == expected, f"detect_language({given!r}) == {expected!r} (got {got!r})")
check(main.detect_language() in main.LANGS, "detect_language() (system) returns a supported code")

# ---- 5. page rendering smoke ----
app = main.WebApp()
html = main.render_page(app).decode("utf-8")
for pid in ("page-1", "page-2", "page-3", "page-4"):
    check(f'id="{pid}"' in html, f"page contains {pid}")
check("NX2LocalUpdatar" in html, "page carries the new name")
check(main.EXTRACT_GUIDE_URL in html, "page carries the extract guide link")
check(main.KEYS_GUIDE_URL in html, "page carries the keys guide link")
check(main.BACKUP_GUIDE_URL in html, "page carries the backup guide link")
check("path_paste_hint_file" in html and "path_paste_hint_dir" in html,
      "page carries the path paste hints")
state = app.state()
check(state["lang"] in main.LANGS, "state reports a supported language")
check(state["results"]["1"] == main.I18N[state["lang"]]["result_pending"],
      "state result 1 starts as result_pending")
check(state["status"] == main.I18N[state["lang"]]["status_idle"],
      "state status starts as status_idle")
check(app.carrier_text() != "", "carrier summary renders")
check(state["pokeldn"] == main.I18N[state["lang"]]["pokeldn_downloading"],
      "state starts with the pokeldn line in the fetching state")
check(state["version"] == main.VERSION == "0", "state reports the dev version")
check(state["update"] is None, "no update is offered before the release check runs")

# ---- 6. no built-in carrier preset: values come only from a folder read ----
for lang in main.LANGS:
    check("carrier_default" not in main.I18N[lang]
          and "carrier_custom" not in main.I18N[lang],
          f"no carrier preset labels left in {lang}")
check("carrier_mode" not in app.values, "settings values carry no carrier preset selection")
check(app.values["carrier_custom"] is None, "carrier starts unset")
check(app._carrier_values() is None, "no carrier values before a folder read")
check(app.carrier_text() == main.I18N[state["lang"]]["carrier_pending"],
      "carrier summary starts as carrier_pending")
check('id="carrier"' not in html, "page has no carrier preset dropdown")
app.catalog = object()  # stand-ins: verify + secrets done, carrier missing
app.secrets = object()
app.on_start()
check(app.render_status() == main.I18N[state["lang"]]["start_need_carrier"],
      "start is blocked with start_need_carrier while no carrier is set")
check(not app.running, "delivery did not start without a carrier")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S)")
    sys.exit(1)
print("ALL TESTS PASSED")
