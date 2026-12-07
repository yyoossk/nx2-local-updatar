# NX2LocalUpdatar

NX2LocalUpdatar is a prototype tool for Windows.

It works together with an ESP32 board.

It updates an unmodified Nintendo Switch 2 to exactly version 23.0.1 over a local connection.

## How it works

The ESP32 acts as an LDN access point.

The Windows PC serves the update data to the console.

The user interface is an HTML page.

The page is served by a small local server and opens in your browser.

You work through four pages in order: connect the ESP32, install the radio firmware, select and verify the files, and start the delivery.

## Supported chips

The original ESP32 is supported.

The ESP32-S2 is supported.

The ESP32-S3 is supported.

The ESP32-C3 is supported.

The ESP32-C6 is supported.

The ESP32-S3 is recommended.

The ESP32-C2 cannot be used.

The ESP32-C5 cannot be used.

The ESP32-H2 cannot be used.

The ESP32-P4 cannot be used.

## What you need to prepare yourself

You need your own prod.keys file.

You need a firmware dump from a Nintendo Switch (Switch 1).

You need a 23.0.1 firmware dump for the Nintendo Switch 2.

You need an ESP32 radio firmware file (.bin).

None of these files are included in this repository.

The carrier game values are not built into the tool.

They are read from the extracted folder of your own game backup.

## Base library

This tool uses the pokeldn library as its base.

The library is not bundled with this tool.

On first launch, the tool downloads it automatically from the upstream repository (Decryptu/pokeldn).

The library follows its upstream licenses, AGPL-3.0 and GPL-3.0.

## Auto update

On launch, the tool checks the latest release on GitHub.

If a newer version is available, you can update from the screen.

## Guides

How to get the keys: https://yyoossk.blogspot.com/2019/03/lockpicklockpickrcm.html

How to back up a game: https://yyoossk.blogspot.com/2020/08/nspdb-installer.html

How to extract game files: https://yyoossk.blogspot.com/2021/02/xcixcznspnszidfwnxfileviewer.html

## Status

This tool has not been tested on real hardware yet.

Use it at your own risk.

---

# NX2LocalUpdatar

NX2LocalUpdatar は Windows 用の試作ソフトです。

ESP32 ボードと組み合わせて使います。

無改造の Switch 2 を、ローカル通信で 23.0.1 ちょうどへ更新するためのソフトです。

## 仕組み

ESP32 が LDN のアクセスポイントになります。

Windows 側が本体へ更新データを配信します。

画面は HTML ページです。

ページは小さなローカルサーバーが配信し、ブラウザで開きます。

ESP32 の接続、radio ファームウェアの書き込み、ファイルの指定と検証、配信の開始という4ページを順に進める形です。

## 対応チップ

初代 ESP32 に対応しています。

ESP32-S2 に対応しています。

ESP32-S3 に対応しています。

ESP32-C3 に対応しています。

ESP32-C6 に対応しています。

おすすめは ESP32-S3 です。

ESP32-C2 は使えません。

ESP32-C5 は使えません。

ESP32-H2 は使えません。

ESP32-P4 は使えません。

## 利用者が自分で用意するもの

prod.keys が必要です。

Switch 1 のファームウェアダンプが必要です。

Switch 2 の 23.0.1 ダンプが必要です。

ESP32 radio ファームウェア (.bin) が必要です。

これらのファイルはこのリポジトリには含まれていません。

キャリアのゲームの値はソフトには組み込まれていません。

ご自身のゲームのバックアップを展開したフォルダから読み取ります。

## 土台ライブラリ

このソフトは土台ライブラリとして pokeldn を使います。

ライブラリはこのソフトには同梱されていません。

初回起動時に、上流リポジトリ (Decryptu/pokeldn) から自動でダウンロードされます。

ライセンスは上流の AGPL-3.0 と GPL-3.0 に従います。

## 自動アップデート

起動時に GitHub の最新リリースを確認します。

新しい版があれば、画面から更新できます。

## 案内リンク

キーの取得方法: https://yyoossk.blogspot.com/2019/03/lockpicklockpickrcm.html

ゲームのバックアップ方法: https://yyoossk.blogspot.com/2020/08/nspdb-installer.html

展開方法: https://yyoossk.blogspot.com/2021/02/xcixcznspnszidfwnxfileviewer.html

## 状態

実機での動作確認はまだです。

ご利用は自己責任でお願いします。
