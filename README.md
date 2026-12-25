# amatsukaze-haas-bridge

[![tests](https://github.com/trprkkk/amatsukaze-haas-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/trprkkk/amatsukaze-haas-bridge/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Amatsukaze（rigaya 改造版）を**改造せずに**、Whisper の代わりに
[speech.cpp](https://github.com/nyosegawa/speech.cpp) の
**Haas-ja-v1.5**（旧 Haas-ja-v1.0 も対応）/ **Kanaria v1.0** で
日本語字幕を生成するためのブリッジです。
実行ファイル名は `haas-whisper.exe`、内部名は haas-whisper-bridge です。

> **English**: A drop-in `faster-whisper-xxl` compatible bridge that lets
> Amatsukaze generate Japanese subtitles with speech.cpp's Haas-ja-v1.5
> (or earlier Haas-ja-v1.0) and Kanaria v1.0. It also provides optional
> per-utterance volume normalization for very quiet speech, Kanaria `beam`
> decoding, Haas `keywords` custom vocabulary, Haas-ja-v1.5's
> `transcript_mode` (verbatim / intended), and optional speaker-labeled
> transcripts via speech.cpp's diarization.

faster-whisper-xxl と同じコマンドラインを受け取り、内部で speech.cpp の
ASR モデルを呼び出して SRT / VTT を書き出します。さらに、Haas が苦手とする
**「音量の極端に小さい発話が丸ごと抜ける」** 問題への対策として、
**段階を選べる音量正規化**を実装しています。

- リポジトリ: <https://github.com/trprkkk/amatsukaze-haas-bridge>
- ライセンス: MIT

---

## 1. できること

- Amatsukaze の「Whisper で字幕生成」から Haas-ja-v1.5 / Haas-ja-v1.0 / Kanaria v1.0 を使用
- Amatsukaze 側の改造・再ビルドは不要
- faster-whisper-xxl 互換の引数
  (`入力 --output_dir DIR -f srt vtt --model ...`) を解釈
- ASR の出力（セグメント＋時刻）を SRT / VTT に変換
- Kanaria v1.0 の `decoding`（greedy / beam）を設定・CLI から指定可能
- Haas の `keywords`（カスタム語彙）、`keywords_alpha`、`keywords_guard` に対応
  - `keywords_file` で語彙ファイルを読み込み可能
  - speech.cpp の仕様で `keywords` と `--timestamps` は併用できないため、
    VAD 区間ごとに認識して区間時刻を字幕に割り当てる
- Haas-ja-v1.5 の表記モード `transcript_mode` を切り替え可能
  - `verbatim` = 逐語表記（フィラーや言い直しを含む。speech.cpp の既定）
  - `intended` = 意図表記（フィラーや言い直しを除く）
  - 設定ファイル / 環境変数 / コマンドライン（Amatsukaze の whisper-option）から指定
- **話者ラベル付きの文字起こし**（任意）
  - `speaker_labels = true` で `speech diarize` による話者分離を実行
  - SRT / VTT / TXT に `話者1: テキスト` の形式で出力
  - 話者が異なる字幕キューは結合しない
  - Haas / Kanaria のモデル、keywords 経路のどちらでも使用可能
- 長い字幕を画面上で見切れないよう自動改行
  - 全角20文字相当を目安に、句読点や空白を優先して折り返し
  - `[output] wrap = false` / `--no-wrap` で無効化可能
- **音量正規化 off / weak / medium / strong / max**
  - 発話区間ごとに RMS を持ち上げる方式
  - 大きい音声はそのまま、小さい発話だけを増幅
  - 区間外の無音・暗騒音は増幅しない
  - ピーク制限つきでクリップしない
- 設定ファイル / 環境変数 / Amatsukaze の whisper-option から変更可能

### 実際に確認した効果

普通の音量の音声、-40 dB 程度の小さい音声、-60 dB 程度の極小音声を
並べたテスト音声で確認しました。

| 設定 | 認識できた発話 |
|---|---|
| 正規化 off | 6 区間（-60 dB の 2 発話が丸ごと欠落） |
| 正規化 medium | 8 区間（極小音声も認識） |

「小さい発話だけが消える」現象は、正規化を入れることで改善できます。

### 動作確認環境

- Windows 10 / 11 (x64)
- AmatsukazeCLI 1.1.1.9
- speech.cpp 0.20.0（Windows x64 Vulkan 版）
- Haas-ja-v1.5 Q8_0 / Haas-ja-v1.0 Q4_K / Kanaria v1.0 Q8_0
- Haas keywords による VAD 区間ごとの認識、Kanaria の beam デコード
- Haas-ja-v1.5 の `transcript_mode`（verbatim / intended）、
  話者ラベル（`speech diarize` + `nemotron-3-diarization`）

---

## 2. 仕組み

```
Amatsukaze
  └─ haas-whisper.exe                  ← 「Whisper のパス」に指定
       └─ haas_whisper_bridge.py
            ├─ ffmpeg: 入力.aac → 16kHz mono WAV
            ├─ (任意) 音量正規化
            │    ├─ speech vad silero-vad (低しきい値) で発話候補
            │    ├─ フレームエネルギーでも極小発話を補完
            │    ├─ 候補ごとに無音を削る
            │    └─ 区間 RMS を目標値まで増幅（ピーク制限つき）
            ├─ speech asr <model> --vad silero-vad --timestamps
            │    [--transcript-mode verbatim|intended]
            │    → TSV (開始秒 / 終了秒 / テキスト)
            │  ※ Haas keywords 使用時は VAD 区間ごとに
            │    speech asr --keywords --format json で認識し、
            │    パディングなしの VAD 区間時刻を割り当て
            ├─ (任意) speaker_labels 有効時:
            │    speech diarize <model> --format json
            │    → 各キューに最も長く重なる話者を割り当て
            └─ 近接キューをマージし (話者が違うキューは結合しない)、
               長い行を自動改行して SRT / VTT / TXT を --output_dir へ出力
```

Amatsukaze から渡される `--model large-v3-turbo` などは読み捨てます。
出力ファイル名は入力音声のベース名に合わせるため、Amatsukaze が期待する
`whisper/a<...>.srt` にそのまま一致します。

### なぜ .bat ではなく .exe なのか

Amatsukaze は Whisper のパスを `CreateProcess` で直接起動します。
Windows の `CreateProcess` は `.bat` / `.cmd` を直接実行できないため、
**Whisper のパスに .bat を指定しても動きません。**

そこで、同じフォルダの Python スクリプトを起動する小さな
`haas-whisper.exe` を同梱しています。Amatsukaze には必ずこちらを指定してください。
`haas-whisper.bat` は手動テスト用です。

---

## 3. セットアップ（Windows）

### 3-1. 必要なもの

- Windows 10 / 11 (x64)
- Python 3.8 以上（3.9.4 で動作確認）
  - `py` ランチャまたは `python` が PATH にあること
- [speech.cpp](https://github.com/nyosegawa/speech.cpp/releases/latest)
  - Windows x64 Vulkan 版 (`speech-<版>-windows-x64-vulkan.zip`)
  - **Haas-ja-v1.5 / keywords を使う場合は 0.20.0 以降**
  - Kanaria v1.0 を使う場合は 0.18.0 以降（beam は 0.19.0 以降で確認）
  - Haas-ja-v1.0 は 0.19.0 でも動作します
- ffmpeg.exe
- Haas-ja-v1.5 モデル（Q8_0 約 0.68 GB / Q4_K 約 0.38 GB）、
  Haas-ja-v1.0、または Kanaria v1.0 モデル（約 0.28 GB）
- silero-vad モデル（約 1.2 MB）
- 話者ラベル付き文字起こしを使う場合は話者分離モデル
  `nemotron-3-diarization`（約 106 MB）

### 3-2. ファイルを配置

リポジトリを clone するか、ZIP を展開します。

```bat
git clone https://github.com/trprkkk/amatsukaze-haas-bridge
```

このフォルダ（`haas-whisper.exe` と同じ場所）に次を置きます。

```
amatsukaze-haas-bridge\
  haas-whisper.exe              ← 同梱済み（ビルドも可能）
  haas_whisper_bridge.py
  haas-whisper.ini
  haas-whisper.bat              ← 手動テスト用
  speech.exe                    ← speech.cpp の Windows 版
  speech.dll
  ggml*.dll                     ← speech.cpp の Windows 版に同梱
  ffmpeg.exe                    ← 別の場所でも可（設定で指定）
  launcher\haas-whisper-launcher.cs
  build-launcher.bat
  tests\test_bridge.py
```

`speech.exe` / `ffmpeg.exe` は同じフォルダになくても、
`haas-whisper.ini` の `speech` / `ffmpeg`、または環境変数
`HAAS_BRIDGE_SPEECH` / `HAAS_BRIDGE_FFMPEG` で指定できます。
PATH 上にあれば自動で見つけます。

### 3-3. モデルを取得

初回だけ実行します。

```bat
speech.exe pull haas-ja-v1.5:q8_0
speech.exe pull silero-vad
```

話者ラベル付き文字起こし（3-7）を使う場合だけ、話者分離モデルも取得します。

```bat
speech.exe pull nemotron-3-diarization
```

`haas-whisper.ini` の同梱既定は `model = haas-ja-v1.5:q8_0` です。
容量を抑えたい場合は次を取得して `model = haas-ja-v1.5:q4_k` に変更します
（Q8_0 と精度はほぼ同等で、約 0.38 GB）。

```bat
speech.exe pull haas-ja-v1.5:q4_k
```

公式ベンチマーク（asr-ja-bench）の CER は Haas-ja-v1.5 が 5.19%（表記ゆれ許容時
3.10%）で、旧 Haas-ja-v1.0 の 6.13%（3.85%）より改善しています。Q8_0 と Q4_K の
CER は 5.19% / 5.22% とほぼ同等です。

旧モデルを使う場合は `speech.exe pull haas-ja-v1.0`（または
`haas-ja-v1.0:q4_k`）を実行し、`model` を該当する名前に変更してください。
Kanaria v1.0 を使う場合は、Haas の代わりに（または追加で）次を実行します。

```bat
speech.exe pull kanaria-v1.0
```

### 3-4. Kanaria v1.0 を使う（beam デコード）

Kanaria v1.0 は speech.cpp 0.18.0 以降で使えます。モデルは約 0.28 GB の
Q8_0 を既定で取得します。

```ini
[haas]
model = kanaria-v1.0
; 既定は greedy。beam にするとわずかに精度が上がるが遅くなる
decoding = beam
```

または環境変数 `HAAS_BRIDGE_MODEL=kanaria-v1.0`、
`HAAS_BRIDGE_DECODING=beam`、コマンドライン `--decoding beam` で指定します。
`decoding =` が空欄または `auto` のときは speech.cpp の既定（greedy）を使います。
Haas に戻すときは `model = haas-ja-v1.5:q8_0` にし、`decoding` は空欄にします
（`decoding` は Kanaria 用のオプションです）。

- Kanaria の公式ベンチマークでは Q8_0 の CER は greedy 6.28% / beam 6.21% で、
  beam の改善はわずかです。速度を優先するなら既定の greedy のままで構いません。
  この PC の 10 秒クリップを直接 ASR した条件（Vulkan0 / threads=1）では、
  beam は約 2.3 秒で、テキストは greedy とほぼ同じでした。
- `threads = 1` / `priority = idle` / `device = Vulkan0` など、
  CPU を抑える設定は Haas と同じです。
- Kanaria は句読点付きの日本語を出力します。数字の表記などは Haas と
  変わるため、出力を見比べて選んでください。
- `kanaria-v1.0:q4_k`（約 0.17 GB）は、この PC では長い区間が結合されて
  時刻が崩れる例がありました。Q8_0 を推奨します。
- 既定ではデコードを CPU で行います（`decode_on_cpu = true`）。
  この PC（iGPU）では既定が最速でした。dGPU を使う場合は
  `speech asr kanaria-v1.0 --decode-on-cpu=false ...` を直接実行して
  比較してから設定を選んでください。

### 3-5. Haas の keywords（カスタム語彙）を使う

Haas-ja-v1.5 / Haas-ja-v1.0 は、固有名詞や専門用語を `keywords` で
補正できます（speech.cpp 0.20.0 以降で Haas-ja-v1.5 と併用可能）。
Kanaria v1.0 は keywords に対応していません。

`keywords` は `表記=読み1,読み2` の形式で、1 行に 1 語を書きます
（`＝` / `、` / `，` も区切りとして使えます。詳細は speech.cpp の
[Haas ドキュメント](https://github.com/nyosegawa/speech.cpp/blob/main/docs/models/haas.md) を参照）。
読みは通常カナで指定します。表記どおりに書ける語は読みを省略できます
（例: `AIモデル`）。

```ini
[haas]
keywords = カナリア=カナリア\n音声認識=オンセイニンシキ
; keywords_alpha = 2.0   ; 空欄 = 語彙数に応じた既定 (20語まで 2.0)
; keywords_guard = true  ; 空欄 = true
```

- INI では改行の代わりに `\n` と書けます。実際の改行で複数行にしたい場合は、
  続きの行を空白でインデントしてください。
- 長い語彙は `keywords_file = keywords.txt` に分けられます
  （UTF-8、1 行 1 語、`#` / `;` で始まる行は無視）。
  `keywords` と `keywords_file` の内容は結合され、重複は除去されます。
- `keywords_alpha` は空欄で speech.cpp の既定値（20 語まで 2.0、500 語で
  1.25）を使います。大きくするほど語彙を優先します。
- `keywords_guard` は空欄/`true` が既定で、語彙が誤って発動するのを抑えます。
  無効化する場合は `false` または `--no-keywords-guard` を指定します。
- コマンドラインからも指定できます:
  ```bat
  haas-whisper.exe input.wav --keywords "カナリア=カナリア" --keywords-file keywords.txt
  ```
- **時刻について**: speech.cpp は `keywords` と `--timestamps` の併用を
  拒否します。そのためブリッジは VAD で検出した発話区間ごとに
  `speech asr --keywords --format json` を実行し、区間の開始・終了時刻を
  字幕の時刻に使います。区間の前後パディングは認識音声には付けますが、
  字幕時刻には含めません。そのため通常の `--timestamps` 経路より
  時刻の粒度は VAD 区間単位（発話単位）になります。
- 語彙は固有名詞・専門用語向けです。一般的な同音異義語を大量に追加すると
  誤発動の原因になります。まずは番組で繰り返し誤変換される語だけに
  絞ってください。
- `transcript_mode`（3-6）と `speaker_labels`（3-7）は keywords 使用時も
  併用できます。

### 3-6. Haas-ja-v1.5 の表記モード（逐語 / 意図）を切り替える

Haas-ja-v1.5 は、話したとおりに書き起こす **逐語表記（`verbatim`）** と、
フィラーや言い直しを除いて話し手の意図を書く **意図表記（`intended`）** を
切り替えられます。speech.cpp のオプション名は `transcript_mode` です。

| モード | 内容 |
|---|---|
| `verbatim` | 逐語表記。フィラー（「えー」「あの」など）や言い直しも含む。speech.cpp の既定 |
| `intended` | 意図表記。フィラーや言い直しを除く |

```ini
[haas]
; 空欄 / auto = speech.cpp の既定 (verbatim)
transcript_mode = intended
```

- 環境変数 `HAAS_BRIDGE_TRANSCRIPT_MODE=intended`、コマンドライン
  `--transcript-mode intended`、Amatsukaze の whisper-option
  `--transcript-mode intended` でも指定できます。
- `逐語` / `逐語表記` / `意図` / `意図表記` もそれぞれ `verbatim` / `intended`
  として受け付けます。
- 空欄 / `auto` のときは `--transcript-mode` を speech.cpp に渡さず、
  speech.cpp の既定（`verbatim`）に任せます。
- **Haas-ja-v1.5 専用**です。旧 Haas-ja-v1.0（dialogue 含む）と Kanaria v1.0 は
  このオプションに対応していないため、空欄にしてください（指定すると
  speech asr がエラーになります）。
- keywords 使用時（3-5）も同じように指定できます。

### 3-7. 話者ラベル付きで文字起こしする（話者分離）

`speaker_labels = true` にすると、speech.cpp の話者分離モデル
（`nemotron-3-diarization`）で「誰がいつ話しているか」を推定し、
各字幕キューに最も長く重なる話者を付けて出力します。

```ini
[haas]
speaker_labels = true
; 話者分離モデル (既定: nemotron-3-diarization)
diarization_model = nemotron-3-diarization
```

初回のみ話者分離モデルを取得します（3-3 参照）。

```bat
speech.exe pull nemotron-3-diarization
```

出力例（SRT / VTT / TXT 共通のラベル形式）:

```text
話者1: こんにちは。
話者2: 今日はいい天気ですね。
```

- 話者番号は speech.cpp の仕様どおり、ファイル内で最初に話した順に
  `話者1` から振られます。人物の名前ではなく、ファイルをまたいで同じ人物に
  同じ番号が付くとは限りません。
- 話者区間と字幕キューが重ならない場合は `話者不明: ...` になります。
- 話者が異なる字幕キューは、近接していても結合しません
  （結合対象は同じ話者のキューだけ）。
- SRT / VTT では自動改行の幅計算にラベルも含め、ラベルの途中では改行しません。
  TXT は自動改行せず、1キュー1行のままラベルを付けます。
- コマンドライン: `--speaker-labels` / `--no-speaker-labels`
  （`--speakers` / `--no-speakers` も同じ意味）、`--diarization-model MODEL`。
- 環境変数: `HAAS_BRIDGE_SPEAKER_LABELS=true|false`、
  `HAAS_BRIDGE_DIARIZATION_MODEL`。
- ブリッジは ASR の後に、ファイル全体を `speech diarize <model> --format json` で
  1回処理し、各キューと最も長く重なる話者を割り当てます。
  そのため Haas / Kanaria のモデルや keywords 使用時の VAD 区間経路でも
  同じように使えます（`speech asr --diarize` は `--vad` 必須で、keywords
  経路の区間分割 WAV とは話者番号が揃わないため使いません）。
- 話者分離には追加の処理時間がかかります（実測: 30 秒音声・Vulkan0 /
  threads=1 で約 3 秒）。
- 既定は `false`（オフ）です。
- speech.cpp 0.20.0 で動作確認しています。話者分離機能のない古い speech.cpp
  ではエラーになります。

### 3-8. 単体で動作確認

```bat
haas-whisper.exe "input.wav" --output_dir "out" -f srt --normalize medium
haas-whisper.exe "input.wav" --output_dir "out" -f srt --transcript-mode intended --speaker-labels
```

`out\input.srt` ができれば成功です。
`input.aac` / `.mp4` / `.ts` なども ffmpeg が読める形式なら直接渡せます。

### 3-9. Amatsukaze の設定

1. **基本設定タブ → Whisper のパス**
   - `...\haas-whisper.exe` を指定
   - `.bat` は指定しないでください
2. **プロファイル → 字幕モード**
   - 「Whisper で生成」（または「ts に字幕がない場合 Whisper で生成」）
3. **Whisper モデル**
   - 「未指定」推奨
   - 何を選んでもブリッジ側では無視されます
4. **whisper-option（任意）**
   - 例: `--normalize medium`
   - プロファイルごとに正規化の強さを変えたいときに便利です

> 注意: 実行ファイル名に `whisper-cli` を含めると、Amatsukaze は
> whisper.cpp 用の引数で起動します。`haas-whisper.exe` のままにしてください。

---

## 4. 音量正規化

### 4-1. なぜ必要か

ASR（Haas / Kanaria）や前段の Silero VAD は、極端に音量が小さい発話を
「無音」または「認識対象外」と判断して、丸ごと落とすことがあります。
ファイル全体を一律に大きくするだけでは、大きい発話と小さい発話が
混在する番組では解決しません。

このブリッジでは、**発話区間ごと**に音量を測り、
小さい区間だけを目標レベルまで持ち上げます。

### 4-2. 強さの段階

`haas-whisper.ini` の `[normalize] level`、環境変数
`HAAS_BRIDGE_NORMALIZE`、または `--normalize` で指定します。

| level | 目標 RMS | 最大持ち上げ | 用途 |
|---|---|---|---|
| `off` | - | - | 従来と同じ。まずはこれで比較 |
| `weak` | -26 dBFS | +12 dB | 少し小さい発話がある |
| `medium` | -22 dBFS | +18 dB | **まずはこれ。多くの場合は十分** |
| `strong` | -18 dBFS | +24 dB | 小さい発話がまだ抜ける |
| `max` | -14 dBFS | +36 dB | 極端に小さい発話。ノイズも目立つ |

- 目標 RMS より**大きい**区間は減衰しません。
- ピークが -1 dBFS を超えないようにゲインを制限します。
- `max` は +36 dB まで増幅するため、暗騒音・息遣いも目立ちます。
  まず `medium` → `strong` の順で試してください。

同梱の `haas-whisper.ini` は **`level = medium`** で出荷しています。
従来と同じ（正規化なし）動作にしたい場合は `level = off` にしてください。

### 4-3. 設定方法（優先順位が高い順）

1. **Amatsukaze の whisper-option**
   ```
   --normalize medium
   ```
2. **環境変数**
   ```
   set HAAS_BRIDGE_NORMALIZE=medium
   ```
3. **haas-whisper.ini**
   ```ini
   [normalize]
   level = medium
   ```
4. コマンドライン
   ```
   haas-whisper.exe input.wav --normalize medium ...
   ```

### 4-4. 発話区間の検出方法

`[normalize] engine` で選べます。

| engine | 内容 |
|---|---|
| `auto` | VAD（低しきい値）＋フレームエネルギー（推奨） |
| `vad` | VAD のみ |
| `energy` | フレームエネルギーのみ |
| `none` | 区間検出せず、全体を一律に持ち上げる |

`auto` では、Silero VAD が拾い切れない極小発話を
フレームエネルギーで補完します。候補区間は個別に無音を削ってから
結合するため、大きい発話と小さい発話が同じ区間に入っても、
小さい方を落とさずに正規化できます。

### 4-5. それでも小さい発話が抜ける場合

次の順に試してください。

1. `level` を `strong` / `max` に上げる
2. `[haas] vad_threshold` を `0.5` → `0.35` → `0.25` に下げる
   （ASR 側の VAD が小さい音を拾いやすくなる）
3. `[normalize] vad_threshold` を `0.15` → `0.10` に下げる
4. `[normalize] energy_floor_db` を `-95` → `-100` に下げる
5. `[normalize] engine = auto` のまま、`min_speech_duration_ms` を
   `100` → `60` に下げる

下げすぎると暗騒音や音楽を発話と誤認し、Haas が余計な文字を出すことがあります。
`vad_threshold` は 0.2 以下にしすぎない方が安全です。

---

## 5. 設定ファイル

`haas-whisper.ini`（UTF-8）を同じフォルダに置きます。
環境変数とコマンドラインはこのファイルより優先されます。

### 5-1. CPU 使用を抑える（x264/x265 と同時に動かす）

speech.cpp は ASR 本体を GPU (Vulkan) で動かしますが、次の部分は CPU を使います。

- Silero VAD（ASR 前後の発話区間検出）
- Vulkan ドライバ・トークナイザなどの付随処理
- ffmpeg の音声変換
- ブリッジの音量正規化（Python）

このため、x264/x265 と同時に動かすと CPU を奪ってエンコードが遅くなることがあります。
もっとも効果が大きいのは `[haas] threads = 1` です。次の設定を推奨します。

```ini
[haas]
threads = 1

[process]
priority = idle
affinity =
ffmpeg_priority = below_normal
```

| 設定 | 効果 |
|---|---|
| `[haas] threads = 1` | speech.cpp の CPU スレッドを 1 本に制限。CPU 使用が約 1/10 になり、処理時間はむしろ少し速くなる |
| `[process] priority = idle` | speech.cpp を Windows の Idle 優先度で起動。x264/x265 より常に下にする |
| `[process] affinity =` | 空欄のまま（全 CPU）。1 CPU に固定すると、x265 がその CPU を使ったとき speech.cpp が極端に遅くなる |
| `[process] ffmpeg_priority = below_normal` | ffmpeg の音声変換を Below Normal 優先度にする |

Haas-ja-v1.5:q8_0 は Haas-ja-v1.0:q4_k よりモデルが大きいため、モデル読み込みと
推論に少し時間がかかりますが、`threads = 1` / `priority` の考え方は同じです。

#### 実測値（この PC: i5-8500 / UHD630 / haas-ja-v1.0:q4_k / Vulkan0）

2 分の音声を ASR したときの CPU 時間と処理時間です。

| `threads` | CPU 時間 | 処理時間 |
|---|---|---|
| `0`（自動） | 39.1 秒 | 18.7 秒 |
| `1` | **4.0 秒** | **16.6 秒** |
| `2` | 4.6 秒 | 15.9 秒 |
| `4` | 16.2 秒 | 16.3 秒 |

自動（`0`）は 6 コア分のスレッドを作り、GPU 推論の裏で CPU を大きく使います。
`threads = 1` にすると CPU 時間が約 90% 減り、処理時間は逆に短くなりました。

x265（1080p / `--preset slow` / Below Normal）を全コアで動かしながら、
`threads = 1` で同じ 2 分の音声を処理した結果:

| `priority` | 処理時間 |
|---|---|
| `below_normal` | 18.4 秒 |
| `idle` | 19.5 秒 |

負荷なしの 16.6 秒と比べて、`idle` でも 2 割程度の低下で済みます。

同じ PC（i5-8500 / UHD630）で 49 秒の音声を VAD なし・`threads = 1`・
`Vulkan0`・通常優先度で直接 ASR した比較では、Kanaria v1.0（Q8_0）は
Haas-ja-v1.0:q4_k より速く、CPU 時間も少なくなりました
（Kanaria: 6.3 秒 / CPU 2.0 秒 / RTFx 8.8、Haas: 11.9 秒 / CPU 3.0 秒 / RTFx 4.8。
どちらもモデル読み込み込み）。Kanaria は既定の `decode_on_cpu = true` が
この iGPU では最速で、`--decode-on-cpu=false` は 9.5 秒 / CPU 5.3 秒、
`Vulkan1`（GTX 750 Ti）は 13.9 秒と遅くなりました。

**重要:** Amatsukaze は x265 自体を `Below Normal` で起動します（実測）。
そのため speech を `below_normal` にすると x265 と**同列**になり、CPU を奪い合います。
x265 を優先したい場合は `idle` にしてください。`idle` なら speech は x265 より常に下になり、
x265 のスレッドが I/O やメモリ待ちで空いた時間だけを使います。

文字起こしがなかなか終わらない場合だけ `below_normal` にしてください。
その場合は x265 と対等に CPU を分け合うため、エンコード時間が少し延びます。

`affinity` の書き方（通常は空欄のままで構いません）:

- `5` → CPU 5 のみ
- `0-3` → CPU 0〜3
- `0,2,4` → CPU 0,2,4
- `0x3F` → ビットマスク
- 空欄 → 全 CPU（推奨）

CPU 番号は Windows の「タスク マネージャー → パフォーマンス → CPU」で
確認できます（0 始まり）。

さらに CPU を減らしたい場合:

- `[normalize] engine = energy` にすると、正規化前の VAD をもう 1 回
  回さずに済みます（`auto` は VAD とエネルギー検出を併用）。
  ただし正規化用 VAD は 1 スレッドで 2 分の音声を約 0.4 秒で処理するため、
  節約できる CPU はわずかです。
- `[normalize] level = off` にすると正規化自体を止められます。
- `[haas] vad = none` にすると ASR 側の VAD も止まりますが、
  長い音声の分割ができなくなるため推奨しません。

エンコードしていないときは `threads = 0`、`priority = inherit`、
`affinity =`（空欄）に戻すと最速になります。

#### Amatsukaze の「Whisper 並列実行」を切る

Amatsukaze のプロファイルに「Whisper を並列実行」(`WhisperParallel`) が
ある場合、これをオフにすると文字起こしはエンコード完了後に実行されます。
エンコード中の CPU 競合は完全になくなりますが、全体の完了時間は
「エンコード時間 + 文字起こし時間」になります。
並列実行を維持したまま影響を小さくしたい場合は、上記の
`threads` / `priority` / `affinity` を設定してください。

x265 側でコアを空けたい場合は、プロファイルの x265 オプションに
`--pools 5` などを追加する方法もあります。ただし Windows の
スケジューラはコアを固定しないため、`affinity` と併用しても
完全な予約にはなりません。

### 5-2. 字幕の自動改行

MPC-BE などで長い字幕が画面の端で切れるのを防ぐため、SRT / VTT の
長い行を自動で折り返します。既定では有効で、全角20文字相当を
1行の上限にします。

```ini
[output]
wrap = true
max_line_chars = 20
```

- 句読点や空白を優先し、なるべく左右の行の長さを揃えて改行します。
- 行頭に `、` `。` などの句読点が来ないよう、簡易的な禁則処理をします。
- 半角文字は 0.5 文字として数えます（`max_line_chars = 20` なら半角40文字）。
- 無効化する場合は `wrap = false`、または `--no-wrap` を指定します。
- 1行の長さは `--wrap-chars 24` のようにコマンドラインでも変更できます。
- 話者ラベル付きの場合も「話者1: 」を含めて折り返し、ラベルの途中では
  改行しません。
- TXT 出力は改行せず、1発話1行のままです（話者ラベルは行頭に付きます）。

### `[haas]`

| キー | 既定 | 説明 |
|---|---|---|
| `speech` | 空 | `speech.exe` のパス。空なら同じフォルダ→PATH |
| `ffmpeg` | 空 | `ffmpeg.exe` のパス。空なら同じフォルダ→PATH |
| `model` | `haas-ja-v1.5:q8_0` | モデル名または `.gguf` パス。旧 Haas は `haas-ja-v1.0`、Kanaria は `kanaria-v1.0`（speech.cpp 0.18.0 以降） |
| `vad` | `silero-vad` | 発話区間検出モデル。`none` で無効（keywords 使用時は全体を1字幕として扱う） |
| `vad_threshold` | `0.5` | ASR 側 VAD のしきい値（0.0–1.0） |
| `max_speech_duration` | `10` | VAD の最大発話長[秒] |
| `device` | 空 | `Vulkan0` / `cpu` / `gpu` など。空は自動 |
| `threads` | `0` | speech.cpp の CPU スレッド数。0 は自動（CPU を大きく使う）。x264/x265 同時なら 1 |
| `decoding` | 空 | Kanaria 用: `auto`（空）/ `greedy` / `beam`。Haas では空欄 |
| `transcript_mode` | 空 | Haas-ja-v1.5 の表記: `auto`（空）/ `verbatim`（逐語）/ `intended`（意図）。空は speech.cpp の既定（`verbatim`）。旧 Haas / Kanaria では空欄 |
| `keywords` | 空 | Haas 用のカスタム語彙。1行1語 `表記=読み`。改行は `\n` でも可 |
| `keywords_file` | 空 | 語彙ファイル（UTF-8、1行1語）。`keywords` と結合 |
| `keywords_alpha` | 空 | keywords の強さ（0より大きい数）。空は speech.cpp の既定 |
| `keywords_guard` | 空 | `auto`（空）/ `true` / `false`。空は speech.cpp の既定（true） |
| `speaker_labels` | `false` | `true` で話者ラベル（`話者1: ...`）を付ける。`speech diarize` を使用 |
| `diarization_model` | `nemotron-3-diarization` | 話者分離モデル |
| `merge` | `true` | 同じ話者の近接キューを結合する（話者が違うキューは結合しない） |
| `merge_gap` | `0.30` | 結合する最大間隔[秒] |
| `merge_max_chars` | `40` | 結合後の最大文字数 |

### `[process]`

| キー | 既定 | 説明 |
|---|---|---|
| `priority` | `inherit` | speech.cpp の優先度: `inherit` / `normal` / `below_normal` / `idle`。`inherit` は Amatsukaze から引き継ぐ |
| `affinity` | 空 | speech.cpp の CPU。`5` / `0-3` / `0,2,4` / `0x3F`。空は全 CPU（推奨） |
| `ffmpeg_priority` | `inherit` | ffmpeg の優先度: `inherit` / `normal` / `below_normal` / `idle` |

### `[normalize]`

| キー | 既定 | 説明 |
|---|---|---|
| `level` | `off` | `off` / `weak` / `medium` / `strong` / `max` |
| `engine` | `auto` | `auto` / `vad` / `energy` / `none` |
| `vad_threshold` | `0.15` | 正規化用 VAD のしきい値 |
| `min_speech_duration_ms` | `100` | 正規化用 VAD の最小発話長 |
| `min_silence_duration_ms` | `250` | 正規化用 VAD の最小無音長 |
| `speech_pad_ms` | `150` | 区間の前後パディング |
| `highpass_hz` | `60` | 変換時のハイパス。0 で無効 |
| `global_fallback` | `true` | 区間が取れないとき全体を増幅。無音ファイルで暗騒音を増幅したくない場合は `false` |
| `energy_floor_db` | `-95` | エネルギー検出の絶対下限 |

### `[output]`

| キー | 既定 | 説明 |
|---|---|---|
| `wrap` | `true` | 長い字幕を自動改行（SRT / VTT） |
| `max_line_chars` | `20` | 1行の最大文字数（全角換算、半角は 0.5 文字） |
| `formats` | `srt` | `-f` が無いときの出力形式 |

---

## 6. 環境変数

| 変数 | 説明 |
|---|---|
| `HAAS_BRIDGE_NORMALIZE` | `off` / `weak` / `medium` / `strong` / `max` |
| `HAAS_BRIDGE_NORMALIZE_ENGINE` | `auto` / `vad` / `energy` / `none` |
| `HAAS_BRIDGE_NORMALIZE_VAD_THRESHOLD` | 正規化用 VAD しきい値 |
| `HAAS_BRIDGE_SPEECH` | `speech.exe` のパス |
| `HAAS_BRIDGE_FFMPEG` | `ffmpeg.exe` のパス |
| `HAAS_BRIDGE_MODEL` | モデル名 |
| `HAAS_BRIDGE_VAD` | VAD モデル名 |
| `HAAS_BRIDGE_MAX_SEG` | VAD 最大発話長[秒] |
| `HAAS_BRIDGE_VAD_THRESHOLD` | ASR 側 VAD しきい値 |
| `HAAS_BRIDGE_DEVICE` | 実行デバイス |
| `HAAS_BRIDGE_THREADS` | speech.cpp の CPU スレッド数 |
| `HAAS_BRIDGE_PRIORITY` | speech.cpp の優先度（`inherit` / `normal` / `below_normal` / `idle`） |
| `HAAS_BRIDGE_AFFINITY` | speech.cpp の CPU（`5` / `0-3` / `0x3F` など） |
| `HAAS_BRIDGE_FFMPEG_PRIORITY` | ffmpeg の優先度 |
| `HAAS_BRIDGE_DECODING` | Kanaria のデコード方式（`auto` / `greedy` / `beam`） |
| `HAAS_BRIDGE_TRANSCRIPT_MODE` | Haas-ja-v1.5 の表記（`auto` / `verbatim` / `intended`） |
| `HAAS_BRIDGE_SPEAKER_LABELS` | 話者ラベル（`true` / `false`）。既定は無効 |
| `HAAS_BRIDGE_DIARIZATION_MODEL` | 話者分離モデル（既定: `nemotron-3-diarization`） |
| `HAAS_BRIDGE_KEYWORDS` | Haas のカスタム語彙（`\n` 区切り可） |
| `HAAS_BRIDGE_KEYWORDS_FILE` | カスタム語彙ファイルのパス |
| `HAAS_BRIDGE_KEYWORDS_ALPHA` | keywords の強さ（0より大きい数） |
| `HAAS_BRIDGE_KEYWORDS_GUARD` | keywords ガード（`auto` / `true` / `false`） |
| `HAAS_BRIDGE_HIGHPASS` | ハイパス周波数[Hz] |
| `HAAS_BRIDGE_NO_MERGE` | `1` でキュー結合を無効化 |
| `HAAS_BRIDGE_WRAP` | `0` で字幕の自動改行を無効化 |
| `HAAS_BRIDGE_MAX_LINE_CHARS` | 1行の最大文字数（全角換算） |
| `HAAS_BRIDGE_KEEP_TEMP` | `1` で中間 WAV を残す |
| `HAAS_BRIDGE_FORMATS` | `-f` が無いときの出力形式 |
| `HAAS_BRIDGE_CONFIG` | 設定ファイルのパス |
| `HAAS_BRIDGE_PYTHON` | ランチャが使う Python のパス |
| `HAAS_BRIDGE_DEBUG` | `1` で例外のスタックトレースを表示 |

---

## 7. トラブルシューティング

### `speech.exe が見つかりません`

- `speech.exe` を `haas-whisper.exe` と同じフォルダに置く
- または `haas-whisper.ini` の `[haas] speech` を設定
- または `HAAS_BRIDGE_SPEECH` を設定

### `ffmpeg.exe が見つかりません`

- `ffmpeg.exe` を同じフォルダに置く
- または `[haas] ffmpeg` / `HAAS_BRIDGE_FFMPEG` を設定

### `Whisper終了コード: 0x1` になる

Amatsukaze のログにブリッジのエラーが出ます。まず手動で同じ入力を実行してください。

```bat
haas-whisper.exe "input.aac" --output_dir "out" -f srt --normalize medium
```

`HAAS_BRIDGE_DEBUG=1` を付けるとスタックトレースが出ます。

### Python が見つからない

- Python 3 をインストールし、`py` または `python` を PATH に通す
- または `HAAS_BRIDGE_PYTHON` に `python.exe` のフルパスを設定
- それでもだめなら `build-launcher.bat` で exe を再ビルド

### 字幕が出ない / 0 バイトになる

- 音声に発話が含まれているか確認
- `speech asr` を単体で実行して TSV が出るか確認
   ```bat
   speech.exe asr haas-ja-v1.5:q8_0 --vad silero-vad --timestamps input.wav
   ```
   Kanaria の場合は `haas-ja-v1.5:q8_0` を `kanaria-v1.0` に置き換えます。
- Haas-ja-v1.5 / keywords でエラーになる場合は speech.cpp が 0.20.0 以降か
  確認してください（`speech.exe --version`）。古い場合は
  `speech.exe pull haas-ja-v1.5:q8_0` と speech.cpp の更新が必要です。
- Amatsukaze は 0 バイトの SRT を削除します。発話なしの場合は正常です

### 小さい発話がまだ抜ける

「4-5. それでも小さい発話が抜ける場合」を参照してください。
まず `--normalize strong` を試し、それでもだめなら `max` にします。

### 逆にノイズや音楽を文字起こしする

- `level` を下げる（`max` → `strong` → `medium`）
- `vad_threshold` を上げる（`0.5` → `0.6`）
- `energy_floor_db` を上げる（`-95` → `-85`）
- `engine = vad` にする

### GPU が使われない

```bat
speech.exe devices
```

でデバイス名を確認し、`[haas] device` に設定します。
Vulkan 版 `speech.exe` と GPU ドライバの組み合わせによっては CPU になります。

### `transcript_mode` でエラーになる / 意図表記にならない

- `transcript_mode` は Haas-ja-v1.5 専用です。旧 Haas-ja-v1.0 や Kanaria では
  `transcript_mode` を空欄にしてください（指定すると speech asr がエラーに
  なります）。
- speech.cpp が古いと Haas-ja-v1.5 や `--transcript-mode` に対応していません。
  `speech.exe --version` で 0.20.0 以降（0.20.0 で確認）か確認し、更新と
  `speech.exe pull haas-ja-v1.5:q8_0` を行ってください。
- 意図表記にしたいのに逐語のままの場合は、`transcript_mode = intended`
  （または `--transcript-mode intended` / `HAAS_BRIDGE_TRANSCRIPT_MODE=intended`）
  が、設定ファイル・環境変数・コマンドラインの優先順位で上書きされていないか
  確認してください。

### 話者ラベルが付かない / `speech diarize に失敗しました`

- `speech.exe pull nemotron-3-diarization` で話者分離モデルを取得する
- `speaker_labels = true`（または `--speaker-labels`）になっているか確認する
- `speech.exe --version` で話者分離機能のある版（0.20.0 で確認）か確認する
- 全キューが `話者不明` になる、またはラベルが付かない場合は、音声が
  話者分離モデルで検出できない短さ・音量・重なりになっている可能性があります。
  話者分離は字幕キュー単位の推定なので、1つのキューに複数話者が含まれると
  最も長く重なった1人だけが付きます（話者区間が1つも取れなければラベルを
  省略します）。

---

## 8. 既知の制限

- **日本語専用**です。Haas-ja / Kanaria はどちらも日本語モデルです。
- Haas の `keywords` は使えますが、speech.cpp の仕様上 `--timestamps` と
  併用できません。そのため keywords 使用時の字幕時刻は VAD 区間単位になり、
  通常の `--timestamps` 経路より粒度が粗くなります（音声は区間前後を
  パディングして認識しますが、字幕時刻にはパディングを含めません）。
- Kanaria v1.0 は `keywords` / hotwords に対応していません。
- `decoding` は Kanaria 用、`transcript_mode` は Haas-ja-v1.5 用です。
  Haas では `decoding` を空欄のままにしてください。旧 Haas-ja-v1.0 と Kanaria
  では `transcript_mode` を空欄にしてください。
- 話者ラベルは speech.cpp の話者分離（`speech diarize` +
  `nemotron-3-diarization`）による推定です。話者番号はファイル内の初出順で、
  人物の名前ではありません。複数話者の重なりや BGM・笑い声などでは誤ることが
  あります。また字幕キュー単位で最も長く重なる話者を1人だけ付けるため、
  1キュー内の話者交代には対応しません。
- 話者ラベルを有効にすると `speech diarize` の分だけ処理時間が増えます
  （30 秒音声・Vulkan0 / threads=1 で約 3 秒）。既定は無効です。
- Haas-ja-v1.5 と speech.cpp の keywords には speech.cpp 0.20.0 以降が必要です。
- 出力は SRT / VTT / TXT です。ASS や JSON は書きません。
- Amatsukaze の「Whisper モデル」選択は無視されます。
  モデルは `haas-whisper.ini` の `[haas] model` で指定してください。
- 正規化は発話区間ごとの RMS を目標にします。音量の大小だけでなく、
  声質やマイク特性によっては聞こえ方が完全に揃わないことがあります。
- `max` は +36 dB まで増幅するため、16bit 音源では量子化ノイズも
  一緒に大きくなります。通常は `medium` / `strong` を推奨します。
- AmatsukazeCLI 1.1.1.9 + speech.cpp 0.11.3 + Haas-ja-v1.0 Q4_K で、
  実際の Amatsukaze 処理経路（Whisper 起動 → SRT/VTT 出力 → MKV mux）を
  確認済みです。speech.cpp 0.20.0 では、Haas-ja-v1.5 Q8_0（通常経路と
  keywords 経路）、Haas-ja-v1.0 Q4_K、Kanaria v1.0 Q8_0（greedy / beam）の
  SRT/VTT 出力（無音時の空出力を含む）をブリッジ経由で確認しました。
  新機能の `transcript_mode`（verbatim / intended）と話者ラベル
  （`speaker_labels` + `nemotron-3-diarization`）は、speech.cpp 0.20.0 の
  `speech.exe` に対してブリッジ単体（通常経路 / keywords 経路）で確認しました。
  ただし、すべての Amatsukaze バージョン・プロファイルでの動作を
  保証するものではありません。

---

## 9. 開発メモ

### テスト

```bat
python -m unittest discover -s tests -v
```

外部の `speech.exe` / `ffmpeg.exe` を使わない純粋ロジックのテストです。
合成音声に対して、小さい区間だけが持ち上がり、大きい区間が変わらないこと、
Kanaria の `decoding` 指定、Haas の `keywords` / `keywords_file` の設定、
VAD 区間の切り出しと JSON 認識結果からの字幕時刻割り当てのほか、
Haas-ja-v1.5 の `transcript_mode`、話者ラベルの設定・`speech diarize` の
コマンド生成・話者区間とキューの対応付け・話者ごとの結合抑止・
ラベル付き SRT/VTT/TXT 出力を確認します。

### ランチャの再ビルド

```bat
build-launcher.bat
```

Windows 同梱の `csc.exe`（.NET Framework 4.x）で
`launcher\haas-whisper-launcher.cs` から `haas-whisper.exe` を作ります。

### 主なファイル

| ファイル | 内容 |
|---|---|
| `haas_whisper_bridge.py` | ブリッジ本体 |
| `haas-whisper.exe` | Amatsukaze から起動するランチャ |
| `haas-whisper.ini` | 設定ファイル |
| `haas-whisper.bat` | 手動テスト用ラッパ |
| `launcher/haas-whisper-launcher.cs` | ランチャのソース |
| `build-launcher.bat` | ランチャのビルド |
| `tests/test_bridge.py` | ユニットテスト |

---

## 10. ライセンス・注意

このブリッジ（Python スクリプト、ランチャ、設定ファイル、テスト）は
**MIT ライセンス**で公開します。詳細は [LICENSE](LICENSE) を参照してください。

speech.cpp、Haas-ja-v1.5 / Haas-ja-v1.0、Kanaria v1.0（Apache-2.0）、
Silero VAD、ffmpeg、Amatsukaze はそれぞれの配布元のライセンスに従ってください。
本リポジトリには、これらのバイナリやモデルファイルは含まれません。
