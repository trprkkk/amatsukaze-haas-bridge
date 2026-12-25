#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
haas-whisper-bridge: faster-whisper-xxl 互換のコマンドラインを装い、
内部で speech.cpp の Haas-ja-v1.5 / Kanaria v1.0 を使って日本語字幕を生成するブリッジ。

Amatsukaze (rigaya 改造版) の「Whisper のパス」には、このスクリプトではなく
同じフォルダにある haas-whisper.exe を指定する。
(Amatsukaze は CreateProcess で直接起動するため、.bat は指定できない)

Amatsukaze からの呼び出し例:
  faster-whisper-xxl.exe "in.aac" --output_dir "out" -f srt vtt \
      --model large-v3-turbo --language ja

処理の流れ:
  1. ffmpeg で入力音声を 16kHz mono WAV に変換
  2. (任意) 音量正規化
       - speech vad で発話区間を検出 (低しきい値)
       - 区間ごとの RMS を目標値まで持ち上げる (ピーク制限つき)
       - 区間外の無音・暗騒音は増幅しない
     これにより「Haas で極端に小さい発話が丸ごと抜ける」のを防ぐ。
  3. speech asr <model> --vad silero-vad --timestamps で TSV 取得
     (TSV形式: ファイル名 \t 開始秒 \t 終了秒 \t テキスト)
     Haas-ja-v1.5 の表記は --transcript-mode verbatim (逐語) / intended (意図)
     で切り替える (transcript_mode 設定)。
     keywords 使用時は --timestamps が使えないため、VAD 区間ごとに
     speech asr --format json で認識し、区間時刻を割り当てる
  4. (任意) 話者ラベル: speech diarize <model> --format json で話者区間を取得し、
     各キューに最も長く重なる話者を付ける (speaker_labels 設定)
  5. 同じ話者の近接キューを軽くマージして SRT / VTT / TXT を --output_dir に
     書き出す (長い字幕は読みやすい位置で自動改行する。話者ラベルは「話者1: ...」)
  6. 成功時は終了コード 0 (Amatsukaze は終了コードを厳密にチェックする)

設定は haas-whisper.ini、環境変数、コマンドラインの順で上書きできる。
  HAAS_BRIDGE_NORMALIZE=off|weak|medium|strong|max
  HAAS_BRIDGE_SPEECH, HAAS_BRIDGE_FFMPEG, HAAS_BRIDGE_MODEL,
  HAAS_BRIDGE_VAD, HAAS_BRIDGE_MAX_SEG, HAAS_BRIDGE_VAD_THRESHOLD,
  HAAS_BRIDGE_DECODING=greedy|beam, HAAS_BRIDGE_TRANSCRIPT_MODE=verbatim|intended,
  HAAS_BRIDGE_SPEAKER_LABELS, HAAS_BRIDGE_DIARIZATION_MODEL,
  HAAS_BRIDGE_KEYWORDS,
  HAAS_BRIDGE_KEYWORDS_FILE, HAAS_BRIDGE_KEYWORDS_ALPHA,
  HAAS_BRIDGE_KEYWORDS_GUARD,
  HAAS_BRIDGE_WRAP, HAAS_BRIDGE_MAX_LINE_CHARS,
  HAAS_BRIDGE_CONFIG, HAAS_BRIDGE_KEEP_TEMP
"""

from __future__ import annotations

import configparser
import ctypes
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
import unicodedata
import wave
from array import array
from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Union

APP_NAME = "haas-whisper-bridge"
APP_VERSION = "1.5.0"

# Amatsukaze と同じく、子プロセスのコンソールを出さない
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# Windows のプロセス優先度クラス
PRIORITY_CLASSES = {
    "normal":       0x00000020,  # NORMAL_PRIORITY_CLASS
    "below_normal": 0x00004000,  # BELOW_NORMAL_PRIORITY_CLASS
    "idle":         0x00000040,  # IDLE_PRIORITY_CLASS
}
PRIORITY_ALIASES = {
    "inherit": "inherit", "auto": "inherit", "": "inherit",
    "引き継ぎ": "inherit", "既定": "inherit",
    "normal": "normal", "通常": "normal",
    "below_normal": "below_normal", "below-normal": "below_normal",
    "belownormal": "below_normal", "below": "below_normal",
    "low": "below_normal", "lower": "below_normal", "低": "below_normal",
    "低め": "below_normal",
    "idle": "idle", "アイドル": "idle", "最低": "idle",
}

# 正規化レベル: (発話区間の目標 RMS [dBFS], 最大持ち上げ量 [dB])
# target を下回る区間だけを持ち上げ、大きい区間は減衰させない。
LEVELS = {
    "weak":   (-26.0, 12.0),
    "medium": (-22.0, 18.0),
    "strong": (-18.0, 24.0),
    "max":    (-14.0, 36.0),
}
LEVEL_ALIASES = {
    "off": "off", "none": "off", "0": "off", "なし": "off", "無効": "off",
    "weak": "weak", "1": "weak", "弱": "weak", "弱め": "weak",
    "medium": "medium", "2": "medium", "中": "medium", "標準": "medium",
    "strong": "strong", "3": "strong", "強": "strong", "強め": "strong",
    "max": "max", "4": "max", "最強": "max", "最大": "max",
}

KNOWN_FORMATS = {"srt", "vtt", "txt"}

# keywords 経路で speech asr に渡す区間 WAV のバッチ上限。
# Windows のコマンドライン長 (約 32767 文字) を超えないように分割する。
KEYWORD_BATCH_MAX_FILES = 200
KEYWORD_BATCH_MAX_CHARS = 24000

AUDIO_VIDEO_EXTS = {
    ".wav", ".aac", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wma",
    ".ts", ".m2ts", ".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v",
}

# faster-whisper-xxl 側の「値を1つ取る」オプション。
# これらは読み捨てる。Amatsukaze は入力を先頭に置くので、
# 未知オプションの値が入力ファイルと誤認されることは実質ない。
VALUE_OPTIONS = {
    "--model", "-m", "--language", "-l", "--device", "--compute_type",
    "--compute-type", "--beam_size", "--beam-size", "--best_of",
    "--patience", "--length_penalty", "--temperature", "--task",
    "--threads", "--batch_size", "--batch-size", "--chunk_length",
    "--chunk-length", "--initial_prompt", "--prefix", "--suppress_tokens",
    "--max_initial_timestamp", "--prepend_punctuations",
    "--append_punctuations", "--vad_parameters", "--vad-parameters",
    "--output_format", "--output-format",
}

# audioop は Python 3.13 で削除されたため、無い場合は純 Python で代用する。
try:
    import audioop as _audioop  # type: ignore
except Exception:  # pragma: no cover - Python 3.13+
    _audioop = None


class BridgeError(Exception):
    pass


# ---------------------------------------------------------------------------
# 基本ユーティリティ
# ---------------------------------------------------------------------------

def base_dir() -> str:
    if getattr(sys, "frozen", False):  # PyInstaller など
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def setup_stdio() -> None:
    """Amatsukaze 側が UTF-8 ログを期待するので、標準出力を UTF-8 にする。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore
        except Exception:
            pass


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print("warning: " + msg, file=sys.stderr, flush=True)


def eprint(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def fmt_num(x: float) -> str:
    return ("%.3f" % x).rstrip("0").rstrip(".")


def _parse_int_arg(value: str, option: str) -> int:
    try:
        return int(float(value))
    except ValueError:
        raise BridgeError("%s が整数ではありません: %r" % (option, value))


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    v = value.strip().lower()
    if v in ("1", "true", "yes", "on", "y", "有効", "はい"):
        return True
    if v in ("0", "false", "no", "off", "n", "無効", "いいえ"):
        return False
    return default


def normalize_level_name(value: Optional[str]) -> str:
    v = (value or "").strip().strip("\"'").lower()
    if v in LEVEL_ALIASES:
        return LEVEL_ALIASES[v]
    raise BridgeError(
        "正規化レベルが不正です: %r (off / weak / medium / strong / max)" % value)


def normalize_priority(value: Optional[str], default: str = "inherit") -> str:
    v = (value or "").strip().strip("\"'").lower()
    if not v:
        return default
    key = v.replace("-", "_").replace(" ", "")
    if key in PRIORITY_ALIASES:
        return PRIORITY_ALIASES[key]
    raise BridgeError(
        "優先度が不正です: %r (inherit / normal / below_normal / idle)" % value)


def normalize_decoding(value: Optional[str]) -> str:
    """Kanaria のデコード方式。空/auto は speech.cpp の既定 (greedy)。"""
    v = (value or "").strip().strip("\"'").lower()
    if v in ("", "auto", "default", "自動", "既定"):
        return ""
    if v in ("greedy", "beam"):
        return v
    raise BridgeError("decoding が不正です: %r (auto / greedy / beam)" % value)


TRANSCRIPT_MODE_ALIASES = {
    "verbatim": "verbatim", "逐語": "verbatim", "逐語表記": "verbatim",
    "intended": "intended", "意図": "intended", "意図表記": "intended",
}


def normalize_transcript_mode(value: Optional[str]) -> str:
    """Haas-ja-v1.5 の表記モード。空/auto は speech.cpp の既定 (verbatim)。

    speech.cpp のオプション名 transcript_mode の値をそのまま渡す。
    verbatim = 逐語表記 (フィラー・言い直しを含む)
    intended = 意図表記 (フィラー・言い直しを除く)
    """
    v = (value or "").strip().strip("\"'").lower()
    if v in ("", "auto", "default", "自動", "既定"):
        return ""
    if v in TRANSCRIPT_MODE_ALIASES:
        return TRANSCRIPT_MODE_ALIASES[v]
    raise BridgeError(
        "transcript_mode が不正です: %r (auto / verbatim / intended)" % value)


Cue = Union[Tuple[float, float, str],
            Tuple[float, float, str, Optional[int]]]

DEFAULT_DIARIZATION_MODEL = "nemotron-3-diarization"


def speaker_label(speaker: Optional[int]) -> str:
    """話者番号 (speech.cpp は 0 始まり) を字幕用のラベルにする。"""
    if isinstance(speaker, int) and speaker >= 0:
        return "話者%d" % (speaker + 1)
    return "話者不明"


def parse_optional_bool(value: Optional[str]) -> Optional[bool]:
    """auto/空欄 -> None (speech.cpp の既定に任せる)、true/false -> bool。"""
    if value is None:
        return None
    v = value.strip().strip("\"'").lower()
    if v in ("", "auto", "default", "自動", "既定"):
        return None
    if v in ("1", "true", "yes", "on", "y", "有効", "はい"):
        return True
    if v in ("0", "false", "no", "off", "n", "無効", "いいえ"):
        return False
    raise BridgeError("真偽値が不正です: %r (auto / true / false)" % value)


def _parse_float_arg(value: str, option: str) -> float:
    try:
        return float(value)
    except ValueError:
        raise BridgeError("%s が数値ではありません: %r" % (option, value))


def split_keyword_text(value: Optional[str]) -> List[str]:
    """カスタム語彙を1行1語のリストにする。

    INI/環境変数では改行の代わりに ``\\n`` と書ける。
    空行と # / ; で始まるコメント行は無視する。
    """
    if not value:
        return []
    text = (value.replace("\\r\\n", "\n")
                 .replace("\\n", "\n")
                 .replace("\\r", "\n"))
    out: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        out.append(line)
    return out


def dedupe_keywords(keywords: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for keyword in keywords:
        k = keyword.strip()
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(k)
    return out


def read_keywords_file(path: str) -> List[str]:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return split_keyword_text(f.read())
    except OSError as e:
        raise BridgeError("keywords_file を読めません: %s (%s)" % (path, e))


def parse_affinity(value: Optional[str]) -> int:
    """CPU affinity 指定をビットマスクに変換する。

    "" / auto / all  -> 0 (制限なし)
    "5"              -> CPU 5 のみ
    "0-3"            -> CPU 0,1,2,3
    "0,2,4"          -> CPU 0,2,4
    "0x3F"           -> ビットマスク 0x3F
    """
    v = (value or "").strip().strip("\"'").lower()
    if not v or v in ("auto", "all", "none"):
        return 0
    try:
        if v.startswith("0x"):
            mask = int(v, 16)
        elif "," in v or "-" in v:
            mask = 0
            for part in v.split(","):
                part = part.strip()
                if not part:
                    continue
                if "-" in part:
                    a, b = part.split("-", 1)
                    start, end = int(a), int(b)
                    if start > end:
                        start, end = end, start
                    if start < 0:
                        raise ValueError(part)
                    for i in range(start, end + 1):
                        mask |= 1 << i
                else:
                    i = int(part)
                    if i < 0:
                        raise ValueError(part)
                    mask |= 1 << i
        else:
            i = int(v)
            if i < 0:
                raise ValueError(v)
            mask = 1 << i
    except ValueError:
        raise BridgeError(
            "affinity の指定が不正です: %r (例: 5, 0-3, 0,2,4, 0x3F)" % value)

    cpu_count = os.cpu_count() or 1
    if mask == 0:
        raise BridgeError("affinity に有効な CPU がありません: %r" % value)
    if mask >= (1 << cpu_count):
        raise BridgeError(
            "affinity がこの PC の CPU 数を超えています: %r (CPU 数 %d)"
            % (value, cpu_count))
    return mask


def format_affinity(mask: int) -> str:
    if not mask:
        return "auto"
    cpus = [str(i) for i in range(mask.bit_length()) if mask & (1 << i)]
    return ",".join(cpus)


def set_process_affinity(pid: int, mask: int) -> bool:
    """子プロセスの CPU affinity を設定する (Windows のみ)。"""
    if os.name != "nt" or not mask:
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    kernel32.SetProcessAffinityMask.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(0x0200 | 0x0400, False, pid)
    if not handle:
        return False
    try:
        return bool(kernel32.SetProcessAffinityMask(handle, mask))
    finally:
        kernel32.CloseHandle(handle)


def clean_path(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
        v = v[1:-1]
    return v or None


def resolve_tool_path(value: Optional[str], base: str) -> Optional[str]:
    """設定ファイル内の相対パスを、設定ファイルのあるフォルダ基準で解決する。"""
    p = clean_path(value)
    if not p:
        return None
    if os.path.isabs(p):
        return p
    candidate = os.path.join(base, p)
    if os.path.isfile(candidate):
        return os.path.abspath(candidate)
    if os.sep in p or (os.altsep and os.altsep in p):
        return os.path.abspath(candidate)
    # "speech.exe" のようなコマンド名は PATH 検索に任せる
    return p


def percentile(sorted_values: List[float], p: float) -> float:
    if not sorted_values:
        return -120.0
    idx = int(len(sorted_values) * p)
    idx = max(0, min(len(sorted_values) - 1, idx))
    return sorted_values[idx]


# ---------------------------------------------------------------------------
# PCM 操作 (16bit mono)
# ---------------------------------------------------------------------------

def _pcm_array(fragment: bytes) -> array:
    a = array("h")
    a.frombytes(fragment)
    if sys.byteorder != "little":
        a.byteswap()
    return a


def _array_bytes(a: array) -> bytes:
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def pcm_rms(fragment: bytes) -> int:
    if not fragment:
        return 0
    if _audioop is not None:
        return _audioop.rms(fragment, 2)
    a = _pcm_array(fragment)
    if not a:
        return 0
    return int(math.sqrt(sum(x * x for x in a) / len(a)))


def pcm_peak(fragment: bytes) -> int:
    if not fragment:
        return 0
    if _audioop is not None:
        return _audioop.max(fragment, 2)
    a = _pcm_array(fragment)
    return max((abs(x) for x in a), default=0)


def pcm_mul(fragment: bytes, factor: float) -> bytes:
    if not fragment:
        return fragment
    if _audioop is not None:
        return _audioop.mul(fragment, 2, factor)
    a = _pcm_array(fragment)
    for i, x in enumerate(a):
        y = int(x * factor)
        if y > 32767:
            y = 32767
        elif y < -32768:
            y = -32768
        a[i] = y
    return _array_bytes(a)


def pcm_fade(fragment: bytes, sample_rate: int, ms: float = 15.0) -> bytes:
    """区間の継ぎ目でクリックが出ないように、前後を短くフェードする。"""
    if not fragment:
        return fragment
    a = _pcm_array(fragment)
    k = min(len(a) // 2, int(sample_rate * ms / 1000.0))
    if k <= 0:
        return fragment
    for i in range(k):
        g = i / float(k)
        a[i] = int(a[i] * g)
        a[-1 - i] = int(a[-1 - i] * g)
    return _array_bytes(a)


def db_from_rms(rms: int) -> float:
    if rms <= 0:
        return -120.0
    return 20.0 * math.log10(rms / 32768.0)


def frame_db_list(fragment: bytes, sample_rate: int,
                  frame_ms: float = 20.0, hop_ms: float = 10.0) -> List[float]:
    """20ms フレームの RMS を dBFS で返す。"""
    frame = max(1, int(sample_rate * frame_ms / 1000.0))
    hop = max(1, int(sample_rate * hop_ms / 1000.0))
    frame_bytes = frame * 2
    hop_bytes = hop * 2
    out: List[float] = []
    for i in range(0, max(0, len(fragment) - frame_bytes + 1), hop_bytes):
        out.append(db_from_rms(pcm_rms(bytes(fragment[i:i + frame_bytes]))))
    return out


def active_rms_db(fragment: bytes, sample_rate: int) -> float:
    """無音を除いた「発話らしい部分」の RMS。"""
    vals = frame_db_list(fragment, sample_rate, 20.0, 20.0)
    vals = [v for v in vals if v > -110.0]
    if not vals:
        return -120.0
    # クリックなどに引っ張られないよう、90 パーセンタイルを基準にする
    ref = percentile(sorted(vals), 0.90)
    keep = [v for v in vals if v >= ref - 20.0]
    if not keep:
        keep = vals
    power = sum(10.0 ** (v / 10.0) for v in keep) / len(keep)
    return 10.0 * math.log10(power) if power > 0 else -120.0


# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------

@dataclass
class Config:
    speech: Optional[str] = None
    ffmpeg: Optional[str] = None
    model: str = "haas-ja-v1.5:q8_0"
    vad_model: str = "silero-vad"
    max_speech_duration: float = 10.0
    vad_threshold: float = 0.5
    device: str = ""
    threads: int = 0
    decoding: str = ""                    # Kanaria: "" (既定) / greedy / beam
    transcript_mode: str = ""             # Haas-ja-v1.5: "" (既定) / verbatim / intended
    speaker_labels: bool = False          # 話者ラベル (speech diarize) を付ける
    diarization_model: str = DEFAULT_DIARIZATION_MODEL
    keywords: List[str] = field(default_factory=list)  # Haas: カスタム語彙
    keywords_file: Optional[str] = None
    keywords_alpha: Optional[float] = None
    keywords_guard: Optional[bool] = None
    process_priority: str = "inherit"
    process_affinity: int = 0
    process_affinity_spec: str = ""
    ffmpeg_priority: str = "inherit"

    merge: bool = True
    merge_gap: float = 0.30
    merge_max_chars: int = 40
    wrap: bool = True
    wrap_max_chars: int = 20

    normalize: str = "off"
    normalize_engine: str = "auto"       # auto / vad / energy / none
    normalize_vad_threshold: float = 0.15
    normalize_min_speech_ms: int = 100
    normalize_min_silence_ms: int = 250
    normalize_pad_ms: int = 150
    highpass_hz: int = 60
    global_fallback: bool = True
    energy_floor_db: float = -95.0

    formats: List[str] = field(default_factory=list)
    keep_temp: bool = False
    config_path: Optional[str] = None


@dataclass
class CliOptions:
    inputs: List[str] = field(default_factory=list)
    output_dir: Optional[str] = None
    formats: List[str] = field(default_factory=list)
    normalize: Optional[str] = None
    config: Optional[str] = None
    threads: Optional[int] = None
    priority: Optional[str] = None
    affinity: Optional[str] = None
    ffmpeg_priority: Optional[str] = None
    decoding: Optional[str] = None
    transcript_mode: Optional[str] = None
    speaker_labels: Optional[str] = None
    diarization_model: Optional[str] = None
    keywords: List[str] = field(default_factory=list)
    keywords_file: Optional[str] = None
    keywords_alpha: Optional[float] = None
    keywords_guard: Optional[str] = None
    wrap: Optional[bool] = None
    wrap_max_chars: Optional[int] = None
    show_help: bool = False
    show_version: bool = False


def default_config_path() -> str:
    here = base_dir()
    for p in (os.path.join(here, "haas-whisper.ini"),
              os.path.join(os.getcwd(), "haas-whisper.ini")):
        if os.path.isfile(p):
            return p
    return os.path.join(here, "haas-whisper.ini")


def parse_args(argv: List[str]) -> CliOptions:
    cli = CliOptions()
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            cli.show_help = True
        elif a in ("--version", "-V"):
            cli.show_version = True
        elif a == "--config":
            i += 1
            if i < len(argv):
                cli.config = argv[i]
        elif a.startswith("--config="):
            cli.config = a.split("=", 1)[1]
        elif a in ("--normalize", "--haas-normalize", "--normalize-level"):
            i += 1
            if i < len(argv):
                cli.normalize = argv[i]
        elif (a.startswith("--normalize=") or a.startswith("--haas-normalize=")
              or a.startswith("--normalize-level=")):
            cli.normalize = a.split("=", 1)[1]
        elif a == "--threads":
            i += 1
            if i < len(argv):
                cli.threads = _parse_int_arg(argv[i], "--threads")
        elif a.startswith("--threads="):
            cli.threads = _parse_int_arg(a.split("=", 1)[1], "--threads")
        elif a in ("--priority", "--process-priority"):
            i += 1
            if i < len(argv):
                cli.priority = argv[i]
        elif a.startswith("--priority=") or a.startswith("--process-priority="):
            cli.priority = a.split("=", 1)[1]
        elif a in ("--affinity", "--cpu-affinity"):
            i += 1
            if i < len(argv):
                cli.affinity = argv[i]
        elif a.startswith("--affinity=") or a.startswith("--cpu-affinity="):
            cli.affinity = a.split("=", 1)[1]
        elif a in ("--ffmpeg-priority", "--ffmpeg_priority"):
            i += 1
            if i < len(argv):
                cli.ffmpeg_priority = argv[i]
        elif a.startswith("--ffmpeg-priority=") or a.startswith("--ffmpeg_priority="):
            cli.ffmpeg_priority = a.split("=", 1)[1]
        elif a == "--decoding":
            i += 1
            if i < len(argv):
                cli.decoding = argv[i]
        elif a.startswith("--decoding="):
            cli.decoding = a.split("=", 1)[1]
        elif a in ("--transcript-mode", "--transcript_mode"):
            i += 1
            if i < len(argv):
                cli.transcript_mode = argv[i]
        elif a.startswith("--transcript-mode=") or a.startswith("--transcript_mode="):
            cli.transcript_mode = a.split("=", 1)[1]
        elif a in ("--speaker-labels", "--speaker_labels", "--speakers"):
            if i + 1 < len(argv) and argv[i + 1].strip().strip("\"'").lower() in (
                    "auto", "default", "true", "false", "1", "0",
                    "yes", "no", "on", "off", "有効", "無効"):
                i += 1
                cli.speaker_labels = argv[i]
            else:
                cli.speaker_labels = "true"
        elif a in ("--no-speaker-labels", "--no-speaker_labels", "--no-speakers"):
            cli.speaker_labels = "false"
        elif (a.startswith("--speaker-labels=") or a.startswith("--speaker_labels=")
              or a.startswith("--speakers=")):
            cli.speaker_labels = a.split("=", 1)[1]
        elif a in ("--diarization-model", "--diarization_model", "--speaker-model"):
            i += 1
            if i < len(argv):
                cli.diarization_model = argv[i]
        elif (a.startswith("--diarization-model=") or a.startswith("--diarization_model=")
              or a.startswith("--speaker-model=")):
            cli.diarization_model = a.split("=", 1)[1]
        elif a in ("--keywords", "--keyword"):
            i += 1
            if i < len(argv):
                cli.keywords.append(argv[i])
        elif a.startswith("--keywords="):
            cli.keywords.append(a.split("=", 1)[1])
        elif a in ("--keywords-file", "--keywords_file"):
            i += 1
            if i < len(argv):
                cli.keywords_file = argv[i]
        elif a.startswith("--keywords-file=") or a.startswith("--keywords_file="):
            cli.keywords_file = a.split("=", 1)[1]
        elif a in ("--keywords-alpha", "--keywords_alpha"):
            i += 1
            if i < len(argv):
                cli.keywords_alpha = _parse_float_arg(argv[i], a)
        elif a.startswith("--keywords-alpha=") or a.startswith("--keywords_alpha="):
            cli.keywords_alpha = _parse_float_arg(
                a.split("=", 1)[1], "--keywords-alpha")
        elif a in ("--no-keywords-guard", "--no-keywords_guard"):
            cli.keywords_guard = "false"
        elif a in ("--keywords-guard", "--keywords_guard"):
            if i + 1 < len(argv) and argv[i + 1].strip().lower() in (
                    "auto", "default", "true", "false", "1", "0",
                    "yes", "no", "on", "off"):
                i += 1
                cli.keywords_guard = argv[i]
            else:
                cli.keywords_guard = "true"
        elif a.startswith("--keywords-guard=") or a.startswith("--keywords_guard="):
            cli.keywords_guard = a.split("=", 1)[1]
        elif a in ("--no-wrap", "--no-wrap-lines"):
            cli.wrap = False
        elif a == "--wrap":
            cli.wrap = True
        elif a in ("--wrap-chars", "--max-line-chars"):
            i += 1
            if i < len(argv):
                cli.wrap_max_chars = _parse_int_arg(argv[i], a)
        elif a.startswith("--wrap-chars=") or a.startswith("--max-line-chars="):
            cli.wrap_max_chars = _parse_int_arg(a.split("=", 1)[1], "--wrap-chars")
        elif a in ("--output_dir", "--output-dir", "-o", "--output"):
            i += 1
            if i < len(argv):
                cli.output_dir = argv[i]
        elif (a.startswith("--output_dir=") or a.startswith("--output-dir=")
              or a.startswith("--output=")):
            cli.output_dir = a.split("=", 1)[1]
        elif a in ("-f", "--output_format", "--output-format"):
            i += 1
            while i < len(argv) and not argv[i].startswith("-"):
                token = argv[i].lower()
                pieces = [x.strip() for x in token.split(",") if x.strip()]
                if not pieces or any(x not in KNOWN_FORMATS and x not in ("json", "ass", "lrc", "tsv")
                                     for x in pieces):
                    break
                cli.formats.extend(pieces)
                i += 1
            i -= 1
        elif a.startswith("-f=") or a.startswith("--output_format=") or a.startswith("--output-format="):
            value = a.split("=", 1)[1]
            cli.formats.extend(x.strip().lower() for x in value.split(",") if x.strip())
        elif a == "--":
            cli.inputs.extend(argv[i + 1:])
            break
        elif a in VALUE_OPTIONS:
            i += 1  # 値を読み捨てる
        elif a.startswith("--") and "=" in a:
            pass  # 未知の --opt=value
        elif a.startswith("-"):
            pass  # 未知のフラグ
        else:
            cli.inputs.append(a)
        i += 1

    # 重複を除きつつ順序を保つ
    seen = set()
    cli.formats = [f for f in cli.formats if not (f in seen or seen.add(f))]

    # 未知オプションの値を入力ファイルと誤認しないようにする。
    # 先頭の位置引数は常に入力として残し、2個目以降は実在ファイルか
    # 音声/動画拡張子を持つものだけを追加入力として扱う。
    if cli.inputs:
        kept = [cli.inputs[0]]
        for value in cli.inputs[1:]:
            ext = os.path.splitext(value)[1].lower()
            if os.path.isfile(value) or ext in AUDIO_VIDEO_EXTS:
                kept.append(value)
        cli.inputs = kept
    return cli


def _cp_get(cp: configparser.ConfigParser, section: str, key: str,
            default: Optional[str] = None) -> Optional[str]:
    if cp.has_option(section, key):
        return cp.get(section, key).strip()
    return default


def _cp_float(cp: configparser.ConfigParser, section: str, key: str,
              default: float) -> float:
    value = _cp_get(cp, section, key)
    if value is None or value == "":
        return default
    try:
        return float(value)
    except ValueError:
        raise BridgeError("%s.%s が数値ではありません: %r" % (section, key, value))


def _cp_int(cp: configparser.ConfigParser, section: str, key: str,
            default: int) -> int:
    value = _cp_get(cp, section, key)
    if value is None or value == "":
        return default
    try:
        return int(float(value))
    except ValueError:
        raise BridgeError("%s.%s が整数ではありません: %r" % (section, key, value))


def _cp_optional_float(cp: configparser.ConfigParser, section: str,
                       key: str) -> Optional[float]:
    value = _cp_get(cp, section, key)
    if value is None or value == "":
        return None
    try:
        return float(value)
    except ValueError:
        raise BridgeError("%s.%s が数値ではありません: %r" % (section, key, value))


def load_config(cli: CliOptions) -> Config:
    cfg = Config()
    path = clean_path(cli.config) or clean_path(os.environ.get("HAAS_BRIDGE_CONFIG"))
    if not path:
        path = default_config_path()

    if path and os.path.isfile(path):
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read(path, encoding="utf-8-sig")
        except Exception as e:
            raise BridgeError("設定ファイルを読めません: %s (%s)" % (path, e))
        cfg.config_path = os.path.abspath(path)

        cfg.speech = clean_path(_cp_get(cp, "haas", "speech"))
        cfg.ffmpeg = clean_path(_cp_get(cp, "haas", "ffmpeg"))
        cfg.model = _cp_get(cp, "haas", "model", cfg.model) or cfg.model
        cfg.vad_model = _cp_get(cp, "haas", "vad", cfg.vad_model) or cfg.vad_model
        cfg.max_speech_duration = _cp_float(cp, "haas", "max_speech_duration", cfg.max_speech_duration)
        cfg.vad_threshold = _cp_float(cp, "haas", "vad_threshold", cfg.vad_threshold)
        cfg.device = _cp_get(cp, "haas", "device", cfg.device) or ""
        cfg.threads = _cp_int(cp, "haas", "threads", cfg.threads)
        cfg.decoding = normalize_decoding(
            _cp_get(cp, "haas", "decoding", cfg.decoding))
        cfg.transcript_mode = normalize_transcript_mode(
            _cp_get(cp, "haas", "transcript_mode", cfg.transcript_mode))
        speaker_labels = parse_optional_bool(
            _cp_get(cp, "haas", "speaker_labels"))
        if speaker_labels is not None:
            cfg.speaker_labels = speaker_labels
        cfg.diarization_model = (_cp_get(cp, "haas", "diarization_model")
                                 or cfg.diarization_model)
        cfg.keywords = split_keyword_text(_cp_get(cp, "haas", "keywords"))
        cfg.keywords_file = clean_path(_cp_get(cp, "haas", "keywords_file"))
        cfg.keywords_alpha = _cp_optional_float(cp, "haas", "keywords_alpha")
        cfg.keywords_guard = parse_optional_bool(
            _cp_get(cp, "haas", "keywords_guard"))
        cfg.merge = parse_bool(_cp_get(cp, "haas", "merge"), cfg.merge)
        cfg.merge_gap = _cp_float(cp, "haas", "merge_gap", cfg.merge_gap)
        cfg.merge_max_chars = _cp_int(cp, "haas", "merge_max_chars", cfg.merge_max_chars)
        cfg.wrap = parse_bool(_cp_get(cp, "output", "wrap"), cfg.wrap)
        cfg.wrap_max_chars = _cp_int(cp, "output", "max_line_chars", cfg.wrap_max_chars)

        cfg.process_priority = normalize_priority(
            _cp_get(cp, "process", "priority", cfg.process_priority),
            cfg.process_priority)
        cfg.process_affinity_spec = _cp_get(cp, "process", "affinity", "") or ""
        cfg.process_affinity = parse_affinity(cfg.process_affinity_spec)
        cfg.ffmpeg_priority = normalize_priority(
            _cp_get(cp, "process", "ffmpeg_priority", cfg.ffmpeg_priority),
            cfg.ffmpeg_priority)

        cfg.normalize = normalize_level_name(
            _cp_get(cp, "normalize", "level", cfg.normalize) or cfg.normalize)
        cfg.normalize_engine = (_cp_get(cp, "normalize", "engine", cfg.normalize_engine) or "auto").lower()
        cfg.normalize_vad_threshold = _cp_float(
            cp, "normalize", "vad_threshold", cfg.normalize_vad_threshold)
        cfg.normalize_min_speech_ms = _cp_int(
            cp, "normalize", "min_speech_duration_ms", cfg.normalize_min_speech_ms)
        cfg.normalize_min_silence_ms = _cp_int(
            cp, "normalize", "min_silence_duration_ms", cfg.normalize_min_silence_ms)
        cfg.normalize_pad_ms = _cp_int(
            cp, "normalize", "speech_pad_ms", cfg.normalize_pad_ms)
        cfg.highpass_hz = _cp_int(cp, "normalize", "highpass_hz", cfg.highpass_hz)
        cfg.global_fallback = parse_bool(
            _cp_get(cp, "normalize", "global_fallback"), cfg.global_fallback)
        cfg.energy_floor_db = _cp_float(
            cp, "normalize", "energy_floor_db", cfg.energy_floor_db)

        value = _cp_get(cp, "output", "formats")
        if value:
            cfg.formats = [x.strip().lower() for x in value.replace(",", " ").split()
                           if x.strip()]

    # 環境変数 (設定ファイルより優先)
    env = os.environ
    cfg.speech = clean_path(env.get("HAAS_BRIDGE_SPEECH")) or cfg.speech
    cfg.ffmpeg = clean_path(env.get("HAAS_BRIDGE_FFMPEG")) or cfg.ffmpeg
    cfg.model = env.get("HAAS_BRIDGE_MODEL") or cfg.model
    cfg.vad_model = env.get("HAAS_BRIDGE_VAD") or cfg.vad_model
    if env.get("HAAS_BRIDGE_MAX_SEG"):
        try:
            cfg.max_speech_duration = float(env["HAAS_BRIDGE_MAX_SEG"])
        except ValueError:
            warn("HAAS_BRIDGE_MAX_SEG が数値ではありません: %r" % env["HAAS_BRIDGE_MAX_SEG"])
    if env.get("HAAS_BRIDGE_VAD_THRESHOLD"):
        try:
            cfg.vad_threshold = float(env["HAAS_BRIDGE_VAD_THRESHOLD"])
        except ValueError:
            warn("HAAS_BRIDGE_VAD_THRESHOLD が数値ではありません")
    if env.get("HAAS_BRIDGE_NORMALIZE"):
        cfg.normalize = normalize_level_name(env["HAAS_BRIDGE_NORMALIZE"])
    if env.get("HAAS_BRIDGE_NORMALIZE_ENGINE"):
        cfg.normalize_engine = env["HAAS_BRIDGE_NORMALIZE_ENGINE"].strip().lower()
    if env.get("HAAS_BRIDGE_NORMALIZE_VAD_THRESHOLD"):
        try:
            cfg.normalize_vad_threshold = float(env["HAAS_BRIDGE_NORMALIZE_VAD_THRESHOLD"])
        except ValueError:
            warn("HAAS_BRIDGE_NORMALIZE_VAD_THRESHOLD が数値ではありません")
    if env.get("HAAS_BRIDGE_HIGHPASS"):
        try:
            cfg.highpass_hz = int(float(env["HAAS_BRIDGE_HIGHPASS"]))
        except ValueError:
            warn("HAAS_BRIDGE_HIGHPASS が整数ではありません")
    if env.get("HAAS_BRIDGE_DEVICE"):
        cfg.device = env["HAAS_BRIDGE_DEVICE"].strip()
    if env.get("HAAS_BRIDGE_THREADS"):
        try:
            cfg.threads = int(float(env["HAAS_BRIDGE_THREADS"]))
        except ValueError:
            warn("HAAS_BRIDGE_THREADS が整数ではありません")
    if env.get("HAAS_BRIDGE_PRIORITY") is not None:
        cfg.process_priority = normalize_priority(env["HAAS_BRIDGE_PRIORITY"])
    if env.get("HAAS_BRIDGE_AFFINITY") is not None:
        cfg.process_affinity_spec = env["HAAS_BRIDGE_AFFINITY"]
        cfg.process_affinity = parse_affinity(cfg.process_affinity_spec)
    if env.get("HAAS_BRIDGE_FFMPEG_PRIORITY") is not None:
        cfg.ffmpeg_priority = normalize_priority(env["HAAS_BRIDGE_FFMPEG_PRIORITY"])
    if env.get("HAAS_BRIDGE_DECODING") is not None:
        cfg.decoding = normalize_decoding(env["HAAS_BRIDGE_DECODING"])
    if env.get("HAAS_BRIDGE_TRANSCRIPT_MODE") is not None:
        cfg.transcript_mode = normalize_transcript_mode(
            env["HAAS_BRIDGE_TRANSCRIPT_MODE"])
    if env.get("HAAS_BRIDGE_SPEAKER_LABELS") is not None:
        speaker_labels = parse_optional_bool(env["HAAS_BRIDGE_SPEAKER_LABELS"])
        cfg.speaker_labels = bool(speaker_labels) if speaker_labels is not None else False
    if env.get("HAAS_BRIDGE_DIARIZATION_MODEL") is not None:
        cfg.diarization_model = (env["HAAS_BRIDGE_DIARIZATION_MODEL"].strip()
                                 or cfg.diarization_model)
    if env.get("HAAS_BRIDGE_KEYWORDS") is not None:
        cfg.keywords = split_keyword_text(env["HAAS_BRIDGE_KEYWORDS"])
    if env.get("HAAS_BRIDGE_KEYWORDS_FILE") is not None:
        cfg.keywords_file = clean_path(env["HAAS_BRIDGE_KEYWORDS_FILE"])
    if env.get("HAAS_BRIDGE_KEYWORDS_ALPHA"):
        try:
            cfg.keywords_alpha = float(env["HAAS_BRIDGE_KEYWORDS_ALPHA"])
        except ValueError:
            warn("HAAS_BRIDGE_KEYWORDS_ALPHA が数値ではありません")
    if env.get("HAAS_BRIDGE_KEYWORDS_GUARD") is not None:
        cfg.keywords_guard = parse_optional_bool(env["HAAS_BRIDGE_KEYWORDS_GUARD"])
    if env.get("HAAS_BRIDGE_NO_MERGE") == "1":
        cfg.merge = False
    if env.get("HAAS_BRIDGE_WRAP") is not None:
        cfg.wrap = parse_bool(env.get("HAAS_BRIDGE_WRAP"), cfg.wrap)
    if env.get("HAAS_BRIDGE_MAX_LINE_CHARS"):
        try:
            cfg.wrap_max_chars = int(float(env["HAAS_BRIDGE_MAX_LINE_CHARS"]))
        except ValueError:
            warn("HAAS_BRIDGE_MAX_LINE_CHARS が整数ではありません")
    if env.get("HAAS_BRIDGE_KEEP_TEMP") == "1":
        cfg.keep_temp = True
    if env.get("HAAS_BRIDGE_FORMATS"):
        cfg.formats = [x.strip().lower() for x in env["HAAS_BRIDGE_FORMATS"].replace(",", " ").split()
                       if x.strip()]

    # コマンドライン (最優先)
    if cli.normalize is not None:
        cfg.normalize = normalize_level_name(cli.normalize)
    if cli.threads is not None:
        cfg.threads = cli.threads
    if cli.priority is not None:
        cfg.process_priority = normalize_priority(cli.priority)
    if cli.affinity is not None:
        cfg.process_affinity_spec = cli.affinity
        cfg.process_affinity = parse_affinity(cli.affinity)
    if cli.ffmpeg_priority is not None:
        cfg.ffmpeg_priority = normalize_priority(cli.ffmpeg_priority)
    if cli.decoding is not None:
        cfg.decoding = normalize_decoding(cli.decoding)
    if cli.transcript_mode is not None:
        cfg.transcript_mode = normalize_transcript_mode(cli.transcript_mode)
    if cli.speaker_labels is not None:
        speaker_labels = parse_optional_bool(cli.speaker_labels)
        cfg.speaker_labels = bool(speaker_labels) if speaker_labels is not None else False
    if cli.diarization_model is not None:
        cfg.diarization_model = (clean_path(cli.diarization_model)
                                 or cfg.diarization_model)
    if cli.keywords:
        parsed_keywords: List[str] = []
        for item in cli.keywords:
            parsed_keywords.extend(split_keyword_text(item))
        cfg.keywords = parsed_keywords
    if cli.keywords_file is not None:
        cfg.keywords_file = clean_path(cli.keywords_file)
    if cli.keywords_alpha is not None:
        cfg.keywords_alpha = cli.keywords_alpha
    if cli.keywords_guard is not None:
        cfg.keywords_guard = parse_optional_bool(cli.keywords_guard)
    if cli.formats:
        cfg.formats = cli.formats
    if cli.wrap is not None:
        cfg.wrap = cli.wrap
    if cli.wrap_max_chars is not None:
        cfg.wrap_max_chars = cli.wrap_max_chars
    if not cfg.formats:
        cfg.formats = ["srt"]

    # 検証
    if cfg.normalize not in ("off",) and cfg.normalize not in LEVELS:
        raise BridgeError("正規化レベルが不正です: %r" % cfg.normalize)
    if cfg.normalize_engine not in ("auto", "vad", "energy", "none"):
        raise BridgeError("normalize.engine は auto / vad / energy / none のいずれかです")
    if cfg.max_speech_duration <= 0:
        raise BridgeError("max_speech_duration は正の値にしてください")
    if cfg.threads < 0:
        raise BridgeError("threads は 0 以上にしてください")
    if not (0.0 <= cfg.vad_threshold <= 1.0):
        raise BridgeError("vad_threshold は 0.0-1.0 にしてください")
    if not (0.0 <= cfg.normalize_vad_threshold <= 1.0):
        raise BridgeError("normalize.vad_threshold は 0.0-1.0 にしてください")
    if cfg.highpass_hz < 0:
        cfg.highpass_hz = 0
    if cfg.merge_max_chars < 1:
        cfg.merge_max_chars = 1
    if cfg.wrap_max_chars < 1:
        raise BridgeError("max_line_chars は 1 以上にしてください")
    if cfg.keywords_alpha is not None and (
            not math.isfinite(cfg.keywords_alpha) or cfg.keywords_alpha <= 0):
        raise BridgeError("keywords_alpha は 0 より大きい有限の数にしてください")
    if cfg.speaker_labels and not cfg.diarization_model:
        raise BridgeError(
            "speaker_labels を有効にするには diarization_model を指定してください")

    tool_base = os.path.dirname(cfg.config_path) if cfg.config_path else base_dir()
    cfg.speech = resolve_tool_path(cfg.speech, tool_base)
    cfg.ffmpeg = resolve_tool_path(cfg.ffmpeg, tool_base)

    if cfg.keywords_file:
        path = cfg.keywords_file
        if not os.path.isabs(path):
            path = os.path.join(tool_base, path)
        if not os.path.isfile(path):
            raise BridgeError("keywords_file が見つかりません: %s" % path)
        cfg.keywords_file = os.path.abspath(path)
        cfg.keywords.extend(read_keywords_file(cfg.keywords_file))
    cfg.keywords = dedupe_keywords(cfg.keywords)

    return cfg


# ---------------------------------------------------------------------------
# 外部ツール
# ---------------------------------------------------------------------------

def find_tool(label: str, explicit: Optional[str], env_name: str,
              names: List[str]) -> str:
    candidates: List[str] = []
    if explicit:
        candidates.append(clean_path(explicit) or explicit)
    env_value = clean_path(os.environ.get(env_name))
    if env_value:
        candidates.append(env_value)

    here = base_dir()
    for sub in ("", "speech", "bin", "tools", "ffmpeg", "exe_files"):
        for name in names:
            candidates.append(os.path.join(here, sub, name))
            candidates.append(os.path.join(os.getcwd(), sub, name))

    for cand in candidates:
        if cand and os.path.isfile(cand):
            return os.path.abspath(cand)

    for name in names + ([explicit] if explicit else []):
        if not name:
            continue
        found = shutil.which(name)
        if found:
            return found

    raise BridgeError(
        "%s が見つかりません。%s を同じフォルダに置くか、"
        "haas-whisper.ini の該当項目 / 環境変数 %s で指定してください。"
        % (label, " / ".join(names), env_name))


def run_process(cmd: List[str], cwd: Optional[str] = None,
                cfg: Optional[Config] = None,
                priority: Optional[str] = None,
                apply_affinity: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.setdefault("SPEECH_NO_UPDATE_CHECK", "1")
    env.setdefault("NO_COLOR", "1")
    kwargs = dict(
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=cwd,
    )
    if os.name == "nt":
        creationflags = CREATE_NO_WINDOW
        prio = priority
        if prio is None and cfg is not None:
            prio = cfg.process_priority
        # inherit = Amatsukaze から引き継いだ優先度のまま (既定)
        if prio and prio != "inherit":
            creationflags |= PRIORITY_CLASSES[prio]
        kwargs["creationflags"] = creationflags

    proc = subprocess.Popen(cmd, **kwargs)  # type: ignore
    if (os.name == "nt" and cfg is not None and apply_affinity
            and cfg.process_affinity and proc.poll() is None):
        if not set_process_affinity(proc.pid, cfg.process_affinity):
            warn("CPU affinity を設定できませんでした: pid=%d mask=%s"
                 % (proc.pid, cfg.process_affinity_spec or hex(cfg.process_affinity)))
    out, err = proc.communicate()
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def tail(text: Optional[str], limit: int = 1200) -> str:
    if not text:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return "..." + text[-limit:]


def convert_to_wav(input_path: str, wav_path: str, ffmpeg: str,
                   highpass_hz: int, cfg: Optional[Config] = None) -> None:
    cmd = [
        ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
        "-i", input_path,
        "-map", "0:a:0", "-vn",
        "-ac", "1", "-ar", "16000", "-sample_fmt", "s16",
        "-c:a", "pcm_s16le",
    ]
    filters = []
    if highpass_hz > 0:
        filters.append("highpass=f=%d" % highpass_hz)
    if filters:
        cmd += ["-af", ",".join(filters)]
    cmd.append(wav_path)

    r = run_process(cmd, cfg=cfg,
                    priority=(cfg.ffmpeg_priority if cfg else None),
                    apply_affinity=False)
    if r.returncode != 0:
        raise BridgeError("ffmpeg での音声変換に失敗しました:\n%s" % tail(r.stderr))


# ---------------------------------------------------------------------------
# WAV 読み書き
# ---------------------------------------------------------------------------

def read_wav(path: str) -> Tuple[wave._wave_params, int, int, bytearray]:
    with wave.open(path, "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise BridgeError("内部 WAV が 16bit mono ではありません: %s" % path)
        params = w.getparams()
        sr = w.getframerate()
        n = w.getnframes()
        data = bytearray(w.readframes(n))
    return params, sr, n, data


def write_wav(path: str, params: wave._wave_params, data: bytearray) -> None:
    with wave.open(path, "wb") as w:
        w.setparams(params)
        w.writeframes(bytes(data))


# ---------------------------------------------------------------------------
# 発話区間の検出と音量正規化
# ---------------------------------------------------------------------------

def run_vad(wav_path: str, speech: str, cfg: Config) -> List[Tuple[float, float]]:
    """正規化用の下調べ。ASR 用 VAD より低いしきい値で発話を拾う。"""
    base = [
        speech, "vad", cfg.vad_model,
        "--threshold", fmt_num(cfg.normalize_vad_threshold),
        "--min-speech-duration-ms", str(cfg.normalize_min_speech_ms),
        "--min-silence-duration-ms", str(cfg.normalize_min_silence_ms),
        "--speech-pad-ms", str(cfg.normalize_pad_ms),
        "--max-speech-duration-s", fmt_num(cfg.max_speech_duration),
        # 正規化用の下調べは 1 スレッドで十分速い (120 秒の音声で約 0.4 秒)。
        # ASR の --threads とは分け、CPU 使用を増やさない。
        "--device", "cpu",
        "--threads", "1",
    ]
    r = run_process(base + ["--format", "text", wav_path], cfg=cfg)
    if r.returncode not in (0, 3):
        # 古い speech.cpp には --format が無いことがあるので、外して再試行
        r = run_process(base + [wav_path], cfg=cfg)
    if r.returncode not in (0, 3):
        raise BridgeError("speech vad に失敗しました:\n%s" % tail(r.stderr))
    return parse_vad_stdout(r.stdout)


def parse_vad_stdout(stdout: str) -> List[Tuple[float, float]]:
    regions: List[Tuple[float, float]] = []
    for raw in (stdout or "").splitlines():
        line = raw.strip("\ufeff\r\n")
        if not line:
            continue
        parts = line.rsplit("\t", 2)
        if len(parts) < 3:
            continue
        try:
            start = float(parts[-2])
            end = float(parts[-1])
        except ValueError:
            continue
        if end > start:
            regions.append((start, end))
    return regions


def detect_energy_regions(data: bytearray, sr: int, total_sec: float,
                          cfg: Config) -> List[Tuple[float, float]]:
    """VAD が拾い切れない極小音量の発話を、フレームエネルギーでも拾う。"""
    vals = frame_db_list(bytes(data), sr, 20.0, 10.0)
    if not vals:
        return []
    noise = percentile(sorted(vals), 0.10)
    threshold = max(noise + 6.0, cfg.energy_floor_db)

    frame_sec = 0.020
    hop_sec = 0.010
    raw: List[Tuple[float, float]] = []
    start_idx: Optional[int] = None
    for idx, value in enumerate(vals):
        if value > threshold:
            if start_idx is None:
                start_idx = idx
        elif start_idx is not None:
            raw.append((start_idx * hop_sec, (idx - 1) * hop_sec + frame_sec))
            start_idx = None
    if start_idx is not None:
        raw.append((start_idx * hop_sec, (len(vals) - 1) * hop_sec + frame_sec))

    merged = merge_regions(raw, max_gap=0.35)
    pad = cfg.normalize_pad_ms / 1000.0
    out: List[Tuple[float, float]] = []
    for start, end in merged:
        if end - start < 0.12:
            continue
        out.append((max(0.0, start - pad), min(total_sec, end + pad)))
    return out


def merge_regions(regions: List[Tuple[float, float]],
                  max_gap: float = 0.05) -> List[Tuple[float, float]]:
    if not regions:
        return []
    regions = sorted(regions)
    merged: List[Tuple[float, float]] = []
    for start, end in regions:
        if end <= start:
            continue
        if merged and start <= merged[-1][1] + max_gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def trim_region(data: bytearray, sr: int, total_sec: float,
                start: float, end: float, cfg: Config) -> Optional[Tuple[float, float]]:
    """候補区間の前後にある無音・暗騒音を削る。"""
    s = max(0, int(start * sr))
    e = min(int(end * sr), int(total_sec * sr))
    if e - s < int(0.05 * sr):
        return None
    fragment = bytes(data[s * 2:e * 2])
    vals = frame_db_list(fragment, sr, 20.0, 10.0)
    if not vals:
        return None

    peak = percentile(sorted(vals), 0.95)
    noise = percentile(sorted(vals), 0.10)
    # 区間の大半が発話で、暗騒音がほとんど無い場合は noise+3 を使わない。
    # 使うと「発話そのもの」をノイズとみなして区間を落としてしまう。
    if peak - noise >= 12.0:
        threshold = max(peak - 30.0, noise + 3.0, cfg.energy_floor_db)
    else:
        threshold = max(peak - 30.0, cfg.energy_floor_db)

    active = [i for i, v in enumerate(vals) if v > threshold]
    if not active:
        return None
    a = active[0] * 0.010
    b = active[-1] * 0.010 + 0.020
    pad = cfg.normalize_pad_ms / 1000.0
    a = max(0.0, a - pad)
    b = min((e - s) / float(sr), b + pad)
    if b - a < 0.08:
        return None
    return (s / float(sr) + a, s / float(sr) + b)


def vad_enabled(cfg: Config) -> bool:
    value = (cfg.vad_model or "").strip().lower()
    return bool(value) and value not in ("none", "off", "なし")


def collect_regions(wav_path: str, data: bytearray, sr: int, total_sec: float,
                    speech: str, cfg: Config) -> List[Tuple[float, float]]:
    candidates: List[Tuple[float, float]] = []

    if cfg.normalize_engine in ("auto", "vad") and vad_enabled(cfg):
        try:
            candidates.extend(run_vad(wav_path, speech, cfg))
        except BridgeError as e:
            if cfg.normalize_engine == "vad":
                warn(str(e))
            else:
                warn("VAD 下調べをスキップします: %s" % e)

    if cfg.normalize_engine in ("auto", "energy"):
        candidates.extend(detect_energy_regions(data, sr, total_sec, cfg))

    # 重要: 先に候補ごとに無音を削ってから結合する。
    # 結合後に削ると、大きな音声と小さな音声が同じ候補に入ったとき、
    # 小さな発話まで「無音」とみなして落としてしまう。
    trimmed: List[Tuple[float, float]] = []
    for start, end in candidates:
        t = trim_region(data, sr, total_sec, start, end, cfg)
        if t:
            trimmed.append(t)
    return merge_regions(trimmed, max_gap=0.05)


def normalize_wav(wav_path: str, speech: str, cfg: Config) -> None:
    if cfg.normalize == "off":
        return

    params, sr, nframes, data = read_wav(wav_path)
    total_sec = nframes / float(sr)
    target_db, max_gain_db = LEVELS[cfg.normalize]

    regions = collect_regions(wav_path, data, sr, total_sec, speech, cfg)

    if not regions and cfg.global_fallback:
        # 発話区間が取れないほど全体が小さい場合は、全体を一律に持ち上げる
        fragment = bytes(data)
        rms = active_rms_db(fragment, sr)
        peak = pcm_peak(fragment) / 32768.0
        if rms > -110.0 and peak > 0.0:
            gain = min(target_db - rms, max_gain_db,
                       20.0 * math.log10(0.89 / peak))
            if gain >= 0.5:
                data[:] = pcm_mul(fragment, 10.0 ** (gain / 20.0))
                write_wav(wav_path, params, data)
                log("normalize: global +%.1f dB (no speech regions found)" % gain)
                return
        log("normalize: no speech regions found; skipped")
        return

    if not regions:
        log("normalize: no speech regions found; skipped")
        return

    boosted = 0
    skipped = 0
    gains: List[float] = []
    for start, end in regions:
        s = max(0, int(start * sr))
        e = min(nframes, int(end * sr))
        if e - s < int(0.05 * sr):
            continue
        fragment = bytes(data[s * 2:e * 2])
        rms = active_rms_db(fragment, sr)
        peak = pcm_peak(fragment) / 32768.0
        if rms <= -110.0 or peak <= 0.0:
            skipped += 1
            continue
        gain = min(target_db - rms, max_gain_db,
                   20.0 * math.log10(0.89 / peak))
        if gain < 0.5:
            skipped += 1
            continue
        factor = 10.0 ** (gain / 20.0)
        data[s * 2:e * 2] = pcm_fade(pcm_mul(fragment, factor), sr)
        boosted += 1
        gains.append(gain)

    write_wav(wav_path, params, data)
    if gains:
        log("normalize: %s, %d regions boosted (%+.1f to %+.1f dB), %d skipped"
            % (cfg.normalize, boosted, min(gains), max(gains), skipped))
    else:
        log("normalize: %s, no region needed a boost" % cfg.normalize)


# ---------------------------------------------------------------------------
# 文字起こし
# ---------------------------------------------------------------------------

def wav_duration(wav_path: str) -> float:
    try:
        with wave.open(wav_path, "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return 0.0


def _log_loaded_stderr(stderr: Optional[str]) -> None:
    # speech.cpp は「Loaded ... on Vulkan0 / CPU」を stderr に出す。
    # 成功時にも実行デバイスが分かるよう、その行だけログへ流す。
    for line in (stderr or "").splitlines():
        if "Loaded " in line:
            log(line.strip())
            break


def keywords_enabled(cfg: Config) -> bool:
    return bool(cfg.keywords)


def run_asr(wav_path: str, speech: str, cfg: Config) -> Tuple[str, float]:
    cmd = [speech, "asr", cfg.model]
    if vad_enabled(cfg):
        cmd += [
            "--vad", cfg.vad_model,
            "--threshold", fmt_num(cfg.vad_threshold),
            "--max-speech-duration-s", fmt_num(cfg.max_speech_duration),
        ]
    if cfg.decoding:
        cmd += ["--decoding", cfg.decoding]
    if cfg.transcript_mode:
        cmd += ["--transcript-mode", cfg.transcript_mode]
    if cfg.device:
        cmd += ["--device", cfg.device]
    if cfg.threads > 0:
        cmd += ["--threads", str(cfg.threads)]
    cmd += ["--timestamps", wav_path]

    r = run_process(cmd, cfg=cfg)
    if r.returncode == 3:
        warn("speech がモデル上限に達しました (exit 3)。出力できた範囲を使います")
    elif r.returncode != 0:
        raise BridgeError("speech asr に失敗しました:\n%s" % tail(r.stderr))
    _log_loaded_stderr(r.stderr)
    return r.stdout, wav_duration(wav_path)


def parse_asr_json_lines(stdout: str) -> List[dict]:
    entries: List[dict] = []
    for raw in (stdout or "").splitlines():
        line = raw.strip("\ufeff\r\n")
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def detect_speech_regions(wav_path: str, speech: str,
                          cfg: Config) -> List[Tuple[float, float]]:
    """keywords 用に発話区間だけを検出する (パディングなしの時刻)。

    speech asr --vad と同じ検出設定を使う。ただし字幕の時刻に前後 300ms の
    パディングが入らないよう、ここでは --speech-pad-ms 0 で区間だけを取り、
    実際に ASR へ渡す区間 WAV を作るときだけパディングを付ける。
    """
    cmd = [
        speech, "vad", cfg.vad_model,
        "--threshold", fmt_num(cfg.vad_threshold),
        "--min-speech-duration-ms", "250",
        "--min-silence-duration-ms", "500",
        "--speech-pad-ms", "0",
        "--max-speech-duration-s", fmt_num(cfg.max_speech_duration),
        "--device", "cpu",
        "--threads", "1",
        "--format", "text",
        wav_path,
    ]
    r = run_process(cmd, cfg=cfg)
    if r.returncode not in (0, 3):
        raise BridgeError("speech vad に失敗しました:\n%s" % tail(r.stderr))
    return parse_vad_stdout(r.stdout)


def split_wav_regions(wav_path: str, regions: List[Tuple[float, float]],
                      split_dir: str,
                      pad_ms: int = 300) -> Tuple[List[Tuple[float, float]], List[str]]:
    """VAD 区間を前後パディング付きの WAV に切り出す。

    字幕の時刻には元の region (パディングなし) をそのまま使う。
    """
    os.makedirs(split_dir, exist_ok=True)
    _params, sr, nframes, data = read_wav(wav_path)
    pad_frames = int(round(max(0, pad_ms) * sr / 1000.0))
    width = max(4, len(str(max(1, len(regions)))))
    kept: List[Tuple[float, float]] = []
    files: List[str] = []
    for start, end in regions:
        s = max(0, int(round(start * sr)) - pad_frames)
        e = min(nframes, int(round(end * sr)) + pad_frames)
        if e <= s:
            continue
        path = os.path.join(split_dir, "region-%0*d.wav" % (width, len(files) + 1))
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(bytes(data[s * 2:e * 2]))
        kept.append((start, end))
        files.append(path)
    return kept, files


def run_vad_split(wav_path: str, speech: str, cfg: Config,
                  split_dir: str) -> Tuple[List[Tuple[float, float]], List[str]]:
    """keywords 用の発話区間と、その区間を切り出した WAV を返す。"""
    regions = detect_speech_regions(wav_path, speech, cfg)
    if not regions:
        return [], []
    return split_wav_regions(wav_path, regions, split_dir, pad_ms=300)


def run_asr_with_keywords(wav_path: str, speech: str, cfg: Config
                          ) -> List[Tuple[float, float, str]]:
    """keywords 使用時は --timestamps が使えないため、VAD 区間ごとに認識する。

    speech vad で検出した区間を前後パディング付きで切り出し、
    speech asr --format json でまとめて認識する。字幕の開始・終了時刻には
    パディングを含まない VAD 区間の時刻を使う。区間が多い場合は
    コマンドライン長を抑えるため複数回に分けて実行する。
    """
    duration = wav_duration(wav_path)
    if vad_enabled(cfg):
        split_dir = os.path.join(
            os.path.dirname(os.path.abspath(wav_path)), "regions")
        os.makedirs(split_dir, exist_ok=True)
        regions, files = run_vad_split(wav_path, speech, cfg, split_dir)
    else:
        regions = [(0.0, duration if duration > 0 else 0.1)]
        files = [wav_path]
    if not files:
        return []

    base_cmd = [speech, "asr", cfg.model, "--keywords", "\n".join(cfg.keywords)]
    if cfg.keywords_alpha is not None:
        base_cmd += ["--keywords-alpha", fmt_num(cfg.keywords_alpha)]
    if cfg.keywords_guard is not None:
        base_cmd += ["--keywords-guard=" + ("true" if cfg.keywords_guard else "false")]
    if cfg.decoding:
        base_cmd += ["--decoding", cfg.decoding]
    if cfg.transcript_mode:
        base_cmd += ["--transcript-mode", cfg.transcript_mode]
    if cfg.device:
        base_cmd += ["--device", cfg.device]
    if cfg.threads > 0:
        base_cmd += ["--threads", str(cfg.threads)]
    base_cmd += ["--format", "json"]

    cues: List[Tuple[float, float, str]] = []
    pos = 0
    base_len = sum(len(x) + 1 for x in base_cmd)
    while pos < len(files):
        batch_start = pos
        batch: List[str] = []
        cmd_len = base_len
        while pos < len(files) and len(batch) < KEYWORD_BATCH_MAX_FILES:
            path = files[pos]
            add = len(path) + 3  # 引用符と空白
            if batch and cmd_len + add > KEYWORD_BATCH_MAX_CHARS:
                break
            batch.append(path)
            cmd_len += add
            pos += 1

        r = run_process(base_cmd + batch, cfg=cfg)
        if r.returncode == 3:
            warn("speech がモデル上限に達しました (exit 3)。出力できた範囲を使います")
        elif r.returncode != 0:
            raise BridgeError(
                "speech asr (keywords) に失敗しました:\n%s" % tail(r.stderr))
        _log_loaded_stderr(r.stderr)

        entries = parse_asr_json_lines(r.stdout)
        if len(entries) != len(batch):
            warn("speech asr の JSON 行数がファイル数と一致しません (%d != %d)"
                 % (len(entries), len(batch)))
        for offset, entry in enumerate(entries[:len(batch)]):
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            start, end = regions[batch_start + offset]
            if end <= start:
                end = start + 0.1
            cues.append((max(0.0, start), end, text))
    return cues


def parse_diarization_segments(stdout: str) -> List[Tuple[float, float, int]]:
    """speech diarize --format json の出力から (開始, 終了, 話者番号) を取り出す。"""
    entries: List[dict] = []
    text = (stdout or "").lstrip("\ufeff")
    try:
        # 複数行に整形された JSON でも読めるように、まず全体を読む
        obj = json.loads(text)
    except (TypeError, ValueError):
        obj = None
    if isinstance(obj, dict):
        entries = [obj]
    elif isinstance(obj, list):
        entries = [x for x in obj if isinstance(x, dict)]
    if not entries:
        entries = parse_asr_json_lines(text)
    segments: List[Tuple[float, float, int]] = []
    for entry in entries:
        raw_segments = entry.get("segments") or []
        if not isinstance(raw_segments, list):
            continue
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            try:
                start = float(seg.get("start"))
                end = float(seg.get("end"))
                speaker = int(seg.get("speaker"))
            except (TypeError, ValueError):
                continue
            if end <= start or speaker < 0:
                continue
            segments.append((max(0.0, start), end, speaker))
    segments.sort(key=lambda s: (s[0], s[1], s[2]))
    return segments


def run_diarization(wav_path: str, speech: str, cfg: Config
                    ) -> List[Tuple[float, float, int]]:
    """speech diarize で発話区間ごとの話者を取得する。"""
    cmd = [speech, "diarize", cfg.diarization_model, "--format", "json"]
    if cfg.device:
        cmd += ["--device", cfg.device]
    if cfg.threads > 0:
        cmd += ["--threads", str(cfg.threads)]
    cmd.append(wav_path)
    r = run_process(cmd, cfg=cfg)
    if r.returncode != 0:
        raise BridgeError(
            "speech diarize に失敗しました (speech.cpp の話者分離機能と話者分離"
            "モデルが必要です。speech.cpp 0.20.0 で動作確認。"
            "`speech.exe pull %s` も確認してください):\n%s"
            % (cfg.diarization_model, tail(r.stderr)))
    _log_loaded_stderr(r.stderr)
    segments = parse_diarization_segments(r.stdout)
    if not segments:
        warn("speech diarize が話者区間を返しませんでした")
    return segments


def best_speaker_for_cue(start: float, end: float,
                         segments: List[Tuple[float, float, int]]
                         ) -> Optional[int]:
    """キューと最も長く重なる話者を返す。重なりがなければ None。"""
    overlaps = {}  # speaker -> seconds
    for seg_start, seg_end, speaker in segments:
        a = max(start, seg_start)
        b = min(end, seg_end)
        if b > a:
            overlaps[speaker] = overlaps.get(speaker, 0.0) + (b - a)
    if not overlaps:
        return None
    # 重なりが最大の話者。同点なら話者番号が小さい方。
    return min(overlaps.items(), key=lambda item: (-item[1], item[0]))[0]


def attach_speakers(cues: List[Cue],
                    segments: List[Tuple[float, float, int]]
                    ) -> List[Tuple[float, float, str, Optional[int]]]:
    """各キューに話者を付与して 4 要素タプルにする。"""
    labeled: List[Tuple[float, float, str, Optional[int]]] = []
    for cue in cues:
        start, end, text = cue[0], cue[1], cue[2]
        speaker = best_speaker_for_cue(start, end, segments)
        if speaker is None and len(cue) >= 4:
            speaker = cue[3]
        labeled.append((start, end, text, speaker))
    return labeled


def parse_asr_stdout(stdout: str, duration: float) -> List[Cue]:
    cues: List[Cue] = []
    for raw in (stdout or "").splitlines():
        line = raw.strip("\ufeff\r\n")
        if not line:
            continue
        # speech.cpp の --speakers 出力: FILE<TAB>START<TAB>END<TAB>SPEAKER<TAB>TEXT
        five = line.split("\t", 4)
        if len(five) == 5:
            raw_speaker = five[3].strip()
            if raw_speaker == "-":
                speaker: Optional[int] = None
            elif raw_speaker.isdigit():
                speaker = int(raw_speaker)
            else:
                speaker = -1
            if speaker is None or speaker >= 0:
                text = five[4].strip()
                if not text:
                    continue
                try:
                    start = float(five[1])
                    end = float(five[2])
                except ValueError:
                    cues.append((0.0, duration if duration > 0 else 0.1,
                                 text, speaker))
                    continue
                if end <= start:
                    end = start + 0.1
                cues.append((max(0.0, start), end, text, speaker))
                continue
        parts = line.split("\t", 3)
        if len(parts) < 4:
            continue
        text = parts[3].strip()
        if not text:
            continue
        try:
            start = float(parts[1])
            end = float(parts[2])
        except ValueError:
            # 時刻が付かないモデル/出力向けの保険
            cues.append((0.0, duration if duration > 0 else 0.1, text))
            continue
        if end <= start:
            end = start + 0.1
        cues.append((max(0.0, start), end, text))
    return cues


def _cue_merge_key(cue: Cue) -> Tuple[bool, Optional[int]]:
    """3要素キュー (話者なし) と 4要素キュー (話者あり) を区別する。"""
    return (True, cue[3]) if len(cue) >= 4 else (False, None)


def _cue_with(cue: Cue, start: float, end: float, text: str) -> Cue:
    if len(cue) >= 4:
        return (start, end, text, cue[3])
    return (start, end, text)


def merge_cues(cues: List[Cue], cfg: Config) -> List[Cue]:
    if not cfg.merge:
        return sorted(cues, key=lambda cue: (cue[0], cue[1]))
    out: List[Cue] = []
    for cue in sorted(cues, key=lambda c: (c[0], c[1])):
        start, end, text = cue[0], cue[1], cue[2]
        start = max(0.0, start)
        end = max(end, start + 0.1)
        if out:
            prev = out[-1]
            ps, pe, ptext = prev[0], prev[1], prev[2]
            # 話者が違うキューは結合しない (ラベルが誤らないように)
            same_speaker = _cue_merge_key(prev) == _cue_merge_key(cue)
            combined_len = len(ptext) + len(text)
            if same_speaker and start < pe:
                if combined_len <= cfg.merge_max_chars:
                    out[-1] = _cue_with(prev, ps, max(pe, end), ptext + text)
                    continue
                start = pe
            if (same_speaker and start - pe <= cfg.merge_gap
                    and combined_len <= cfg.merge_max_chars
                    and end - ps <= 7.5):
                out[-1] = _cue_with(prev, ps, end, ptext + text)
                continue
        out.append(_cue_with(cue, start, end, text))
    return out


# ---------------------------------------------------------------------------
# 字幕出力
# ---------------------------------------------------------------------------

def fmt_ts(sec: float, sep: str) -> str:
    ms = int(round(max(0.0, sec) * 1000.0))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d%s%03d" % (h, m, s, sep, ms)


def _safe_text(text: str) -> str:
    return text.replace("\r", " ").replace("\n", " ").strip()


# 自動改行で行頭・行末に置かない文字 (簡易禁則処理)
WRAP_NO_LINE_START = frozenset(
    "、。，．・：；？！ゞゝヽヾー）〕］｝〉》」』】〙〗〟’”｠»,.;:!?)]}")
WRAP_NO_LINE_END = frozenset("（〔［｛〈《「『【〘〖〝‘“｟«([{")
WRAP_PUNCT_BREAK = frozenset("、。，．！？!?；;：:,")


def _char_width(ch: str) -> int:
    """字幕の表示幅。全角=2、半角=1 (max_chars=20 で全角20文字)。"""
    if ch in ("\u200b", "\ufeff") or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F", "A") else 1


def _text_width(text: str) -> int:
    return sum(_char_width(ch) for ch in text)


def _splits_ascii_word(text: str, i: int) -> bool:
    a = text[i - 1]
    b = text[i]

    def is_word(c: str) -> bool:
        return c.isascii() and (c.isalnum() or c in "_'-")

    if is_word(a) and is_word(b):
        return True
    # 1.0 や 1,000 の途中で切らない
    if a.isdigit() and b in ".," and i + 1 < len(text) and text[i + 1].isdigit():
        return True
    if b.isdigit() and a in ".," and i >= 2 and text[i - 2].isdigit():
        return True
    return False


def wrap_subtitle_text(text: str, max_chars: int = 20,
                       min_break: int = 0) -> str:
    """長い字幕を読みやすい位置で複数行に折り返す。

    max_chars は全角文字換算の1行あたり文字数 (半角は 0.5 文字)。
    句読点や空白を優先し、なければ左右の長さが揃う位置で改行する。
    min_break は先頭行で改行してはいけない最小文字位置 (話者ラベルの保護用)。
    """
    flat = _safe_text(text)
    if not flat:
        return ""
    max_units = max(1, int(max_chars)) * 2
    if _text_width(flat) <= max_units:
        return flat

    lines: List[str] = []
    remaining = flat
    first_line = True
    while remaining:
        remaining = remaining.lstrip()
        if not remaining:
            break
        if _text_width(remaining) <= max_units:
            lines.append(remaining.rstrip())
            break

        lo = max(0, int(min_break)) if first_line else 0
        first_line = False
        widths = [0]
        for ch in remaining:
            widths.append(widths[-1] + _char_width(ch))
        total_units = widths[-1]
        n_lines = (total_units + max_units - 1) // max_units
        target = total_units / float(n_lines)
        min_units = max(1, total_units - (n_lines - 1) * max_units)

        best_score: Optional[float] = None
        best_i: Optional[int] = None
        for i in range(max(1, lo), len(remaining)):
            w = widths[i]
            if w > max_units:
                break
            if w < min_units:
                continue
            prev_ch = remaining[i - 1]
            next_ch = remaining[i]
            if next_ch in WRAP_NO_LINE_START or prev_ch in WRAP_NO_LINE_END:
                continue
            score = -abs(w - target)
            if prev_ch in WRAP_PUNCT_BREAK:
                score += max_units * 0.25
            elif prev_ch in (" ", "\t"):
                score += max_units * 0.15
            if _splits_ascii_word(remaining, i):
                score -= max_units * 0.50
            if best_score is None or score > best_score:
                best_score = score
                best_i = i

        if best_i is None:
            # 禁則だけで候補がなくなった場合の保険
            best_i = None
            for i in range(max(1, lo), len(remaining)):
                if widths[i] > max_units:
                    break
                best_i = i
            if best_i is None:
                # 話者ラベルだけで幅を使い切る場合など、禁則より継続を優先
                best_i = max(1, min(lo, len(remaining) - 1))

        line = remaining[:best_i].rstrip()
        if not line:
            line = remaining[:1]
            best_i = 1
        lines.append(line)
        remaining = remaining[best_i:].lstrip()
    return "\n".join(lines)


def format_subtitle_text(text: str, cfg: Config) -> str:
    if cfg.wrap:
        return wrap_subtitle_text(text, cfg.wrap_max_chars)
    return _safe_text(text)


def format_cue_text(cue: Cue, cfg: Config) -> str:
    """字幕1キュー分のテキスト。話者付きなら「話者1: ...」を付ける。"""
    text = cue[2]
    if len(cue) < 4:
        return format_subtitle_text(text, cfg)
    prefix = speaker_label(cue[3]) + ": "
    if not cfg.wrap:
        return _safe_text(prefix + text)
    # 先頭行はラベルを含めた幅で折り返し、ラベルの途中では改行しない
    return wrap_subtitle_text(prefix + _safe_text(text),
                              cfg.wrap_max_chars, min_break=len(prefix))


def write_srt(cues: List[Cue], path: str,
              cfg: Optional[Config] = None) -> None:
    if cfg is None:
        cfg = Config()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        if not cues:
            return
        for idx, cue in enumerate(cues, 1):
            f.write("%d\n%s --> %s\n%s\n\n"
                    % (idx, fmt_ts(cue[0], ","), fmt_ts(cue[1], ","),
                       format_cue_text(cue, cfg)))


def write_vtt(cues: List[Cue], path: str,
              cfg: Optional[Config] = None) -> None:
    if cfg is None:
        cfg = Config()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        if not cues:
            return
        f.write("WEBVTT\n\n")
        for cue in cues:
            f.write("%s --> %s\n%s\n\n"
                    % (fmt_ts(cue[0], "."), fmt_ts(cue[1], "."),
                       format_cue_text(cue, cfg)))


def write_txt(cues: List[Cue], path: str,
              cfg: Optional[Config] = None) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for cue in cues:
            if len(cue) >= 4:
                f.write(speaker_label(cue[3]) + ": " + _safe_text(cue[2]) + "\n")
            else:
                f.write(_safe_text(cue[2]) + "\n")


# ---------------------------------------------------------------------------
# 1ファイル処理
# ---------------------------------------------------------------------------

def process_file(input_path: str, output_dir: Optional[str], formats: List[str],
                 speech: str, ffmpeg: str, cfg: Config) -> int:
    if not os.path.isfile(input_path):
        raise BridgeError("入力ファイルがありません: %s" % input_path)

    outdir = output_dir or os.path.dirname(os.path.abspath(input_path))
    os.makedirs(outdir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(input_path))[0]

    # 前回の残骸を消しておく (失敗時に古い字幕が使われるのを防ぐ)
    for fmt in ("srt", "vtt", "txt"):
        stale = os.path.join(outdir, stem + "." + fmt)
        try:
            if os.path.isfile(stale):
                os.remove(stale)
        except OSError:
            pass

    temp_dir = None
    cleanup = True
    if cfg.keep_temp:
        temp_dir = tempfile.mkdtemp(prefix="haasbridge_")
        cleanup = False
    else:
        temp_dir = tempfile.mkdtemp(prefix="haasbridge_")

    try:
        wav_path = os.path.join(temp_dir, "audio.wav")
        log("input: %s" % input_path)
        log("convert: 16kHz mono WAV")
        convert_to_wav(input_path, wav_path,
                       ffmpeg, cfg.highpass_hz if cfg.normalize != "off" else 0,
                       cfg)

        if cfg.normalize != "off":
            log("normalize: %s" % cfg.normalize)
            normalize_wav(wav_path, speech, cfg)

        log("asr: model=%s vad=%s device=%s threads=%s%s%s"
            % (cfg.model, cfg.vad_model or "none", cfg.device or "auto",
               cfg.threads or "auto",
               (" decoding=" + cfg.decoding) if cfg.decoding else "",
               (" transcript_mode=" + cfg.transcript_mode)
               if cfg.transcript_mode else ""))
        if cfg.speaker_labels:
            log("speakers: speaker labels on (diarization model=%s)"
                % cfg.diarization_model)
        if keywords_enabled(cfg):
            log("keywords: %d entries (VAD regions without timestamps)"
                % len(cfg.keywords))
            raw_cues = run_asr_with_keywords(wav_path, speech, cfg)
        else:
            stdout, duration = run_asr(wav_path, speech, cfg)
            raw_cues = parse_asr_stdout(stdout, duration)

        if cfg.speaker_labels and raw_cues:
            log("speakers: diarizing with %s" % cfg.diarization_model)
            segments = run_diarization(wav_path, speech, cfg)
            if segments:
                labeled = attach_speakers(raw_cues, segments)
                known = sum(1 for cue in labeled if cue[3] is not None)
                log("speakers: %d/%d cues labeled" % (known, len(labeled)))
                raw_cues = labeled
            else:
                warn("speakers: 話者区間が取れないため話者ラベルを省略します")
        cues = merge_cues(raw_cues, cfg)

        if not cues:
            warn("no speech recognized in %s" % input_path)
        for fmt in formats:
            path = os.path.join(outdir, stem + "." + fmt)
            if fmt == "srt":
                write_srt(cues, path, cfg)
            elif fmt == "vtt":
                write_vtt(cues, path, cfg)
            elif fmt == "txt":
                write_txt(cues, path, cfg)
            else:
                warn("未対応の出力形式をスキップします: %s" % fmt)
                continue
            log("subtitles written to '%s'" % path)
        return len(cues)
    finally:
        if cfg.keep_temp and temp_dir:
            log("temp kept: %s" % temp_dir)
        elif cleanup and temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# ヘルプ
# ---------------------------------------------------------------------------

def print_help() -> None:
    print("""%(name)s %(ver)s

使い方:
  haas-whisper.exe INPUT [--output_dir DIR] [-f srt [vtt]] [options]
  haas-whisper.exe --version | --help

Amatsukaze では「Whisper のパス」に haas-whisper.exe を指定してください。
(.bat は CreateProcess で直接起動できないため使えません)

主なオプション:
  --output_dir DIR       字幕の出力先 (既定: 入力ファイルと同じフォルダ)
  -f srt [vtt]           出力形式 (srt / vtt / txt)
  --normalize LEVEL      音量正規化: off / weak / medium / strong / max
  --threads N            speech.cpp の CPU スレッド数 (0 = 自動, 並列時は 1 推奨)
  --priority LEVEL       speech.cpp の優先度: inherit / normal / below_normal / idle
  --affinity CPUS        speech.cpp の CPU (例: 5, 0-3, 0,2,4, 0x3F)
  --ffmpeg-priority L    ffmpeg の優先度 (inherit / normal / below_normal / idle)
  --decoding MODE        Kanaria のデコード方式: auto / greedy / beam (既定: auto)
  --transcript-mode MODE Haas-ja-v1.5 の表記: auto / verbatim (逐語) / intended (意図)
  --speaker-labels       話者ラベルを付ける (既定: オフ, speech diarize を使用)
  --no-speaker-labels    話者ラベルを付けない
  --diarization-model M  話者分離モデル (既定: nemotron-3-diarization)
  --keywords TEXT        Haas のカスタム語彙 (1行1語, 例: "単語=読み")
  --keywords-file FILE   カスタム語彙ファイル (UTF-8, 1行1語, keywords と結合)
  --keywords-alpha N     keywords の強さ (0より大きい数)
  --no-keywords-guard    keywords のガードを無効化
  --wrap-chars N         字幕1行の最大文字数 (全角換算, 既定: 20)
  --no-wrap              字幕の自動改行を無効化 (従来と同じ1行)
  --config FILE          設定ファイル (既定: haas-whisper.ini)
  --version              バージョン表示
  --help                 このヘルプ

音量正規化の目安:
  off     正規化しない (従来と同じ)
  weak    目標 -26 dBFS / 最大 +12 dB
  medium  目標 -22 dBFS / 最大 +18 dB  (まずはこれ)
  strong  目標 -18 dBFS / 最大 +24 dB
  max     目標 -14 dBFS / 最大 +36 dB  (極端に小さい発話向け)

主な環境変数:
  HAAS_BRIDGE_NORMALIZE, HAAS_BRIDGE_SPEECH, HAAS_BRIDGE_FFMPEG,
  HAAS_BRIDGE_MODEL, HAAS_BRIDGE_VAD, HAAS_BRIDGE_MAX_SEG,
  HAAS_BRIDGE_VAD_THRESHOLD, HAAS_BRIDGE_THREADS, HAAS_BRIDGE_PRIORITY,
  HAAS_BRIDGE_AFFINITY, HAAS_BRIDGE_FFMPEG_PRIORITY,
  HAAS_BRIDGE_DECODING, HAAS_BRIDGE_TRANSCRIPT_MODE,
  HAAS_BRIDGE_SPEAKER_LABELS, HAAS_BRIDGE_DIARIZATION_MODEL,
  HAAS_BRIDGE_KEYWORDS, HAAS_BRIDGE_KEYWORDS_FILE,
  HAAS_BRIDGE_KEYWORDS_ALPHA, HAAS_BRIDGE_KEYWORDS_GUARD,
  HAAS_BRIDGE_CONFIG, HAAS_BRIDGE_WRAP, HAAS_BRIDGE_MAX_LINE_CHARS

Haas の keywords は speech.cpp の仕様で --timestamps と併用できません。
ブリッジは VAD 区間ごとに認識して区間の開始・終了時刻を字幕に使います。
Kanaria は keywords に対応していません。
transcript_mode は Haas-ja-v1.5 専用です (旧 Haas-ja-v1.0 / Kanaria は非対応)。
話者ラベルは speech.cpp 0.20.0 で動作確認済み。話者分離モデルも必要です
(初回は `speech.exe pull nemotron-3-diarization`)。
""" % {"name": APP_NAME, "ver": APP_VERSION})


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv: List[str]) -> int:
    setup_stdio()
    try:
        cli = parse_args(argv)
        if cli.show_version:
            print("%s %s" % (APP_NAME, APP_VERSION))
            return 0
        if cli.show_help:
            print_help()
            return 0

        cfg = load_config(cli)
        if not cli.inputs:
            eprint("error: 入力ファイルが指定されていません")
            eprint("使い方は --help を参照してください")
            return 2

        speech = find_tool("speech.exe (speech.cpp)", cfg.speech,
                           "HAAS_BRIDGE_SPEECH", ["speech.exe", "speech"])
        ffmpeg = find_tool("ffmpeg.exe", cfg.ffmpeg,
                           "HAAS_BRIDGE_FFMPEG", ["ffmpeg.exe", "ffmpeg"])

        log("%s %s" % (APP_NAME, APP_VERSION))
        log("model=%s vad=%s normalize=%s"
            % (cfg.model, cfg.vad_model or "none", cfg.normalize))
        if cfg.config_path:
            log("config: %s" % cfg.config_path)
        log("process: priority=%s affinity=%s ffmpeg_priority=%s threads=%s"
            % (cfg.process_priority, format_affinity(cfg.process_affinity),
               cfg.ffmpeg_priority, cfg.threads or "auto"))
        if cfg.decoding:
            log("decoding: %s" % cfg.decoding)
        if cfg.transcript_mode:
            log("transcript_mode: %s" % cfg.transcript_mode)
        if cfg.speaker_labels:
            log("speakers: on (diarization model=%s)" % cfg.diarization_model)
        if cfg.keywords:
            log("keywords: %d entries" % len(cfg.keywords))
        if cfg.wrap:
            log("wrap: on max_line_chars=%d" % cfg.wrap_max_chars)
        else:
            log("wrap: off")

        for input_path in cli.inputs:
            process_file(input_path, cli.output_dir, cfg.formats,
                         speech, ffmpeg, cfg)
        return 0

    except BridgeError as e:
        eprint("error: %s" % e)
        return 1
    except KeyboardInterrupt:
        eprint("interrupted")
        return 130
    except Exception as e:
        eprint("error: %s" % e)
        if os.environ.get("HAAS_BRIDGE_DEBUG") == "1":
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
