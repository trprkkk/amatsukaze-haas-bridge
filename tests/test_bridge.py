# -*- coding: utf-8 -*-
"""haas_whisper_bridge の純粋ロジックのテスト。

外部の speech.exe / ffmpeg.exe は使わない。
音量正規化は合成音声に対して直接 normalize_wav() を呼んで確認する。
"""

import math
import os
import sys
import tempfile
import unittest
import wave
from array import array
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import haas_whisper_bridge as bridge  # noqa: E402


def write_tone(path, segments, sr=16000):
    """segments = [(duration_sec, amplitude), ...] の 440Hz 音を作る。"""
    samples = array("h")
    for duration, amplitude in segments:
        count = int(sr * duration)
        for i in range(count):
            value = amplitude * 32767.0 * math.sin(2.0 * math.pi * 440.0 * i / sr)
            samples.append(int(max(-32768, min(32767, value))))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(samples.tobytes())


def rms_db(path, start, end):
    with wave.open(path, "rb") as w:
        sr = w.getframerate()
        data = w.readframes(w.getnframes())
    fragment = data[int(start * sr) * 2:int(end * sr) * 2]
    return bridge.db_from_rms(bridge.pcm_rms(fragment))


def peak(path):
    with wave.open(path, "rb") as w:
        data = w.readframes(w.getnframes())
    return bridge.pcm_peak(data) / 32768.0


class TestArguments(unittest.TestCase):
    def test_amatsukaze_style(self):
        cli = bridge.parse_args([
            "input.aac", "--output_dir", "out dir",
            "-f", "srt", "vtt",
            "--model", "large-v3", "--language", "ja",
            "--normalize", "strong",
            "--vad_filter", "true",
            "--threads", "4",
            "--priority", "idle",
            "--affinity", "0-1",
            "--ffmpeg-priority", "below_normal",
        ])
        self.assertEqual(cli.inputs, ["input.aac"])
        self.assertEqual(cli.output_dir, "out dir")
        self.assertEqual(cli.formats, ["srt", "vtt"])
        self.assertEqual(cli.normalize, "strong")
        self.assertEqual(cli.threads, 4)
        self.assertEqual(cli.priority, "idle")
        self.assertEqual(cli.affinity, "0-1")
        self.assertEqual(cli.ffmpeg_priority, "below_normal")

    def test_normalize_equals(self):
        cli = bridge.parse_args(["in.wav", "--normalize=max"])
        self.assertEqual(cli.normalize, "max")

    def test_wrap_options(self):
        cli = bridge.parse_args(["in.wav", "--no-wrap", "--wrap-chars", "24"])
        self.assertIs(cli.wrap, False)
        self.assertEqual(cli.wrap_max_chars, 24)
        cli = bridge.parse_args(["in.wav", "--wrap", "--max-line-chars=18"])
        self.assertIs(cli.wrap, True)
        self.assertEqual(cli.wrap_max_chars, 18)

    def test_unknown_option_value_is_not_input(self):
        cli = bridge.parse_args(["in.wav", "--foo", "bar", "--output_dir", "out"])
        self.assertEqual(cli.inputs, ["in.wav"])

    def test_multiple_real_inputs(self):
        with tempfile.TemporaryDirectory() as td:
            a = os.path.join(td, "a.wav")
            b = os.path.join(td, "b.wav")
            open(a, "wb").close()
            open(b, "wb").close()
            cli = bridge.parse_args([a, b])
            self.assertEqual(cli.inputs, [a, b])

    def test_level_aliases(self):
        self.assertEqual(bridge.normalize_level_name("off"), "off")
        self.assertEqual(bridge.normalize_level_name("中"), "medium")
        self.assertEqual(bridge.normalize_level_name("最強"), "max")
        self.assertEqual(bridge.normalize_level_name('"strong"'), "strong")
        with self.assertRaises(bridge.BridgeError):
            bridge.normalize_level_name("loud")

    def test_decoding_and_keywords_options(self):
        cli = bridge.parse_args([
            "in.wav", "--decoding", "beam",
            "--keywords", "カナリア=カナリア",
            "--keyword", "音声認識=オンセイニンシキ",
            "--keywords-file", "terms.txt",
            "--keywords-alpha", "1.5",
            "--no-keywords-guard",
        ])
        self.assertEqual(cli.inputs, ["in.wav"])
        self.assertEqual(cli.decoding, "beam")
        self.assertEqual(cli.keywords, [
            "カナリア=カナリア", "音声認識=オンセイニンシキ"])
        self.assertEqual(cli.keywords_file, "terms.txt")
        self.assertAlmostEqual(cli.keywords_alpha, 1.5)
        self.assertEqual(cli.keywords_guard, "false")

        cli = bridge.parse_args([
            "in.wav", "--decoding=auto", "--keywords=語=ゴ",
            "--keywords-guard=false", "--keywords-alpha=2",
        ])
        self.assertEqual(cli.decoding, "auto")
        self.assertEqual(cli.keywords, ["語=ゴ"])
        self.assertEqual(cli.keywords_guard, "false")
        self.assertAlmostEqual(cli.keywords_alpha, 2.0)

        self.assertEqual(bridge.normalize_decoding(""), "")
        self.assertEqual(bridge.normalize_decoding("auto"), "")
        self.assertEqual(bridge.normalize_decoding(" greedy "), "greedy")
        self.assertEqual(bridge.normalize_decoding("BEAM"), "beam")
        with self.assertRaises(bridge.BridgeError):
            bridge.normalize_decoding("nucleus")


class TestConfig(unittest.TestCase):
    def _clean_env(self):
        return {k: v for k, v in os.environ.items()
                if not k.startswith("HAAS_BRIDGE_")}

    def test_ini_values_and_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "haas-whisper.ini")
            with open(path, "w", encoding="utf-8") as f:
                f.write("""[haas]
model = haas-ja-v1.0:q4_k
vad = silero-vad
vad_threshold = 0.3
[normalize]
level = strong
engine = energy
[output]
formats = srt vtt
""")
            cli = bridge.CliOptions(config=path)
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                cfg = bridge.load_config(cli)
            self.assertEqual(cfg.normalize, "strong")
            self.assertEqual(cfg.normalize_engine, "energy")
            self.assertEqual(cfg.model, "haas-ja-v1.0:q4_k")
            self.assertAlmostEqual(cfg.vad_threshold, 0.3)
            self.assertEqual(cfg.formats, ["srt", "vtt"])

            # 環境変数が ini より優先
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                os.environ["HAAS_BRIDGE_NORMALIZE"] = "weak"
                cfg = bridge.load_config(cli)
            self.assertEqual(cfg.normalize, "weak")

            # コマンドラインが最優先
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                os.environ["HAAS_BRIDGE_NORMALIZE"] = "weak"
                cfg = bridge.load_config(bridge.CliOptions(config=path, normalize="max"))
            self.assertEqual(cfg.normalize, "max")

    def test_invalid_level(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "haas-whisper.ini")
            with open(path, "w", encoding="utf-8") as f:
                f.write("[normalize]\nlevel = loud\n")
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                with self.assertRaises(bridge.BridgeError):
                    bridge.load_config(bridge.CliOptions(config=path))

    def test_process_section(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "haas-whisper.ini")
            with open(path, "w", encoding="utf-8") as f:
                f.write("""[haas]
threads = 2
[process]
priority = idle
affinity = 0
ffmpeg_priority = below_normal
""")
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                cfg = bridge.load_config(bridge.CliOptions(config=path))
            self.assertEqual(cfg.threads, 2)
            self.assertEqual(cfg.process_priority, "idle")
            self.assertEqual(cfg.process_affinity, 1)
            self.assertEqual(cfg.ffmpeg_priority, "below_normal")
            self.assertEqual(bridge.format_affinity(cfg.process_affinity), "0")

            # [process] が無い設定では従来どおり引き継ぐ
            with open(path, "w", encoding="utf-8") as f:
                f.write("[haas]\nthreads = 0\n")
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                cfg = bridge.load_config(bridge.CliOptions(config=path))
            self.assertEqual(cfg.process_priority, "inherit")
            self.assertEqual(cfg.process_affinity, 0)
            self.assertEqual(cfg.ffmpeg_priority, "inherit")

            # コマンドラインが ini より優先
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                cfg = bridge.load_config(bridge.CliOptions(
                    config=path, threads=1, priority="below_normal",
                    affinity="0", ffmpeg_priority="idle"))
            self.assertEqual(cfg.threads, 1)
            self.assertEqual(cfg.process_priority, "below_normal")
            self.assertEqual(cfg.process_affinity, 1)
            self.assertEqual(cfg.ffmpeg_priority, "idle")

    def test_decoding_and_keywords_config(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "haas-whisper.ini")
            vocab = os.path.join(td, "terms.txt")
            with open(vocab, "w", encoding="utf-8-sig") as f:
                f.write("# comment\n"
                        "カナリア=カナリア\n"
                        "\n"
                        "; another comment\n"
                        "音声認識=オンセイニンシキ,オンセイニンシキ\n"
                        "カナリア=カナリア\n")
            with open(path, "w", encoding="utf-8") as f:
                f.write("""[haas]
model = haas-ja-v1.5:q8_0
decoding = beam
keywords = テスト=テスト\\n語=ゴ
keywords_file = terms.txt
keywords_alpha = 1.25
keywords_guard = false
""")
            cli = bridge.CliOptions(config=path)
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                cfg = bridge.load_config(cli)
            self.assertEqual(cfg.model, "haas-ja-v1.5:q8_0")
            self.assertEqual(cfg.decoding, "beam")
            self.assertEqual(cfg.keywords, [
                "テスト=テスト", "語=ゴ", "カナリア=カナリア",
                "音声認識=オンセイニンシキ,オンセイニンシキ"])
            self.assertTrue(os.path.isabs(cfg.keywords_file))
            self.assertAlmostEqual(cfg.keywords_alpha, 1.25)
            self.assertIs(cfg.keywords_guard, False)

            # 環境変数が ini より優先 (keywords は置換、file は空で無効化)
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                os.environ["HAAS_BRIDGE_DECODING"] = "greedy"
                os.environ["HAAS_BRIDGE_KEYWORDS"] = "A=B\\nC=D"
                os.environ["HAAS_BRIDGE_KEYWORDS_FILE"] = ""
                os.environ["HAAS_BRIDGE_KEYWORDS_GUARD"] = "auto"
                cfg = bridge.load_config(cli)
            self.assertEqual(cfg.decoding, "greedy")
            self.assertEqual(cfg.keywords, ["A=B", "C=D"])
            self.assertIsNone(cfg.keywords_file)
            self.assertIsNone(cfg.keywords_guard)

            # コマンドラインが最優先
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                os.environ["HAAS_BRIDGE_DECODING"] = "greedy"
                cfg = bridge.load_config(bridge.CliOptions(
                    config=path, decoding="auto",
                    keywords=["CLI=シーエルアイ\\n追加=ツイカ"],
                    keywords_file="", keywords_alpha=2.0,
                    keywords_guard="true"))
            self.assertEqual(cfg.decoding, "")
            self.assertEqual(cfg.keywords, ["CLI=シーエルアイ", "追加=ツイカ"])
            self.assertIsNone(cfg.keywords_file)
            self.assertAlmostEqual(cfg.keywords_alpha, 2.0)
            self.assertIs(cfg.keywords_guard, True)

    def test_keywords_validation(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "haas-whisper.ini")
            with open(path, "w", encoding="utf-8") as f:
                f.write("[haas]\nkeywords_file = missing.txt\n")
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                with self.assertRaises(bridge.BridgeError):
                    bridge.load_config(bridge.CliOptions(config=path))

            with open(path, "w", encoding="utf-8") as f:
                f.write("[haas]\nkeywords_alpha = -1\n")
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                with self.assertRaises(bridge.BridgeError):
                    bridge.load_config(bridge.CliOptions(config=path))

            with open(path, "w", encoding="utf-8") as f:
                f.write("[haas]\nkeywords_alpha = nan\n")
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                with self.assertRaises(bridge.BridgeError):
                    bridge.load_config(bridge.CliOptions(config=path))

            with open(path, "w", encoding="utf-8") as f:
                f.write("[haas]\ndecoding = nucleus\n")
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                with self.assertRaises(bridge.BridgeError):
                    bridge.load_config(bridge.CliOptions(config=path))

    def test_output_wrap_config(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "haas-whisper.ini")
            with open(path, "w", encoding="utf-8") as f:
                f.write("""[output]
wrap = false
max_line_chars = 24
""")
            cli = bridge.CliOptions(config=path)
            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                cfg = bridge.load_config(cli)
            self.assertIs(cfg.wrap, False)
            self.assertEqual(cfg.wrap_max_chars, 24)

            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                os.environ["HAAS_BRIDGE_WRAP"] = "1"
                os.environ["HAAS_BRIDGE_MAX_LINE_CHARS"] = "18"
                cfg = bridge.load_config(cli)
            self.assertIs(cfg.wrap, True)
            self.assertEqual(cfg.wrap_max_chars, 18)

            with mock.patch.dict(os.environ, self._clean_env(), clear=True):
                cfg = bridge.load_config(bridge.CliOptions(
                    config=path, wrap=False, wrap_max_chars=22))
            self.assertIs(cfg.wrap, False)
            self.assertEqual(cfg.wrap_max_chars, 22)


class TestProcessControl(unittest.TestCase):
    def test_priority_aliases(self):
        self.assertEqual(bridge.normalize_priority("idle"), "idle")
        self.assertEqual(bridge.normalize_priority("below-normal"), "below_normal")
        self.assertEqual(bridge.normalize_priority("低"), "below_normal")
        self.assertEqual(bridge.normalize_priority(""), "inherit")
        self.assertEqual(bridge.normalize_priority("auto"), "inherit")
        with self.assertRaises(bridge.BridgeError):
            bridge.normalize_priority("highest")

    def test_affinity(self):
        self.assertEqual(bridge.parse_affinity(""), 0)
        self.assertEqual(bridge.parse_affinity("auto"), 0)
        self.assertEqual(bridge.parse_affinity("0"), 1)
        self.assertEqual(bridge.parse_affinity("0-1"), 0b11)
        self.assertEqual(bridge.parse_affinity("0,1"), 0b11)
        self.assertEqual(bridge.parse_affinity("0x03"), 0b11)
        self.assertEqual(bridge.format_affinity(0b10101), "0,2,4")
        self.assertEqual(bridge.format_affinity(0), "auto")
        with self.assertRaises(bridge.BridgeError):
            bridge.parse_affinity("0-")
        with self.assertRaises(bridge.BridgeError):
            bridge.parse_affinity("-1")
        with self.assertRaises(bridge.BridgeError):
            bridge.parse_affinity("abc")

    def test_affinity_out_of_range(self):
        n = os.cpu_count() or 1
        with self.assertRaises(bridge.BridgeError):
            bridge.parse_affinity(str(n))


class TestParsing(unittest.TestCase):
    def test_vad_tsv(self):
        text = ("C:\\a b\\音声.wav\t1.234\t2.345\n"
                "C:\\a b\\音声.wav\t3.0\t4.5\n")
        self.assertEqual(bridge.parse_vad_stdout(text),
                         [(1.234, 2.345), (3.0, 4.5)])

    def test_asr_tsv_and_untimed_fallback(self):
        text = ("file.wav\t1.000\t2.500\tこんにちは\n"
                "file.wav\t\t\t時刻なし\n")
        cues = bridge.parse_asr_stdout(text, 10.0)
        self.assertEqual(cues[0], (1.0, 2.5, "こんにちは"))
        self.assertEqual(cues[1], (0.0, 10.0, "時刻なし"))

    def test_kanaria_tsv(self):
        # Kanaria も --timestamps で FILE<TAB>START<TAB>END<TAB>TEXT を返す。
        text = ("C:\\a b\\音声.wav\t0.080\t6.240\tこんにちは。\n"
                "C:\\a b\\音声.wav\t6.840\t10.320\t今日は金曜日です。\n"
                "\n")
        cues = bridge.parse_asr_stdout(text, 49.171)
        self.assertEqual(cues, [
            (0.08, 6.24, "こんにちは。"),
            (6.84, 10.32, "今日は金曜日です。"),
        ])

    def test_merge_cues(self):
        cfg = bridge.Config()
        cues = [(0.0, 1.0, "あ"), (1.1, 2.0, "い"), (5.0, 6.0, "う")]
        merged = bridge.merge_cues(cues, cfg)
        self.assertEqual(merged, [(0.0, 2.0, "あい"), (5.0, 6.0, "う")])

    def test_fmt_ts(self):
        self.assertEqual(bridge.fmt_ts(3661.234, ","), "01:01:01,234")
        self.assertEqual(bridge.fmt_ts(0.0, "."), "00:00:00.000")

    def test_parse_asr_json_lines(self):
        stdout = ("\ufeff{\"file\":\"a.wav\",\"text\":\"カナリア\",\"stop\":\"complete\"}\n"
                  "\nnot json\n"
                  "{\"file\":\"b.wav\",\"text\":\"\",\"stop\":\"complete\"}\r\n")
        entries = bridge.parse_asr_json_lines(stdout)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["text"], "カナリア")
        self.assertEqual(entries[1]["file"], "b.wav")

    def test_run_asr_decoding_command(self):
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "a.wav")
            write_tone(wav, [(0.2, 0.0)])
            ok = mock.Mock(returncode=0, stdout="", stderr="")
            cfg = bridge.Config(
                model="kanaria-v1.0", vad_model="silero-vad",
                decoding="beam", device="Vulkan0", threads=1)
            with mock.patch.object(bridge, "run_process", return_value=ok) as rp:
                _, duration = bridge.run_asr(wav, "speech.exe", cfg)
            self.assertAlmostEqual(duration, 0.2, places=3)
            cmd = rp.call_args[0][0]
            self.assertEqual(cmd[:3], ["speech.exe", "asr", "kanaria-v1.0"])
            self.assertIn("--decoding", cmd)
            self.assertEqual(cmd[cmd.index("--decoding") + 1], "beam")
            self.assertIn("--timestamps", cmd)
            self.assertEqual(cmd[-1], wav)

            # 未指定なら --decoding を渡さない (Haas など既定のモデルでも安全)
            cfg2 = bridge.Config(model="haas-ja-v1.5:q8_0",
                                 vad_model="silero-vad")
            with mock.patch.object(bridge, "run_process", return_value=ok) as rp2:
                bridge.run_asr(wav, "speech.exe", cfg2)
            cmd2 = rp2.call_args[0][0]
            self.assertNotIn("--decoding", cmd2)

    def test_split_wav_regions_with_padding(self):
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "a.wav")
            write_tone(wav, [(2.0, 0.1)])
            regions, files = bridge.split_wav_regions(
                wav, [(0.5, 0.8), (1.2, 1.5), (1.8, 2.0)],
                os.path.join(td, "regions"), pad_ms=300)
            self.assertEqual(regions, [(0.5, 0.8), (1.2, 1.5), (1.8, 2.0)])
            self.assertEqual(len(files), 3)
            expected = [0.9, 0.9, 0.5]
            for path, seconds in zip(files, expected):
                with wave.open(path, "rb") as w:
                    self.assertEqual(w.getnchannels(), 1)
                    self.assertEqual(w.getsampwidth(), 2)
                    self.assertEqual(w.getframerate(), 16000)
                    self.assertAlmostEqual(
                        w.getnframes() / float(w.getframerate()), seconds,
                        places=3)

    def test_vad_split_uses_raw_region_times(self):
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "a.wav")
            write_tone(wav, [(2.0, 0.1)])
            out = "a.wav\t0.500\t0.800\na.wav\t1.200\t1.500\n"
            result = mock.Mock(returncode=0, stdout=out, stderr="")
            cfg = bridge.Config(vad_model="silero-vad")
            with mock.patch.object(bridge, "run_process", return_value=result) as rp:
                regions, files = bridge.run_vad_split(
                    wav, "speech.exe", cfg, os.path.join(td, "regions"))
            cmd = rp.call_args[0][0]
            self.assertEqual(cmd[:3], ["speech.exe", "vad", "silero-vad"])
            self.assertEqual(cmd[cmd.index("--speech-pad-ms") + 1], "0")
            self.assertEqual(cmd[cmd.index("--min-silence-duration-ms") + 1], "500")
            self.assertEqual(cmd[cmd.index("--min-speech-duration-ms") + 1], "250")
            self.assertEqual(cmd[cmd.index("--max-speech-duration-s") + 1], "10")
            self.assertEqual(regions, [(0.5, 0.8), (1.2, 1.5)])
            self.assertEqual(len(files), 2)
            for path in files:
                self.assertTrue(os.path.isfile(path))

    def test_run_asr_with_keywords(self):
        cfg = bridge.Config(
            model="haas-ja-v1.5:q8_0", vad_model="silero-vad",
            keywords=["カナリア=カナリア", "音声認識=オンセイニンシキ"],
            keywords_alpha=1.5, keywords_guard=False, device="Vulkan0",
            threads=1)
        json_out = (
            "{\"file\":\"region-0001.wav\",\"text\":\"カナリアです。\",\"stop\":\"complete\"}\n"
            "{\"file\":\"region-0002.wav\",\"text\":\"音声認識。\",\"stop\":\"complete\"}\n")
        result = mock.Mock(returncode=0, stdout=json_out, stderr="")
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "audio.wav")
            write_tone(wav, [(3.5, 0.1)])
            region_files = [os.path.join(td, "r1.wav"), os.path.join(td, "r2.wav")]
            with mock.patch.object(
                    bridge, "run_vad_split",
                    return_value=([(0.5, 1.0), (2.0, 3.0)], region_files)
            ) as split, mock.patch.object(bridge, "run_process",
                                         return_value=result) as rp:
                cues = bridge.run_asr_with_keywords(wav, "speech.exe", cfg)
            self.assertTrue(split.called)
            self.assertEqual(
                os.path.basename(split.call_args[0][3]), "regions")
            cmd = rp.call_args[0][0]
            self.assertEqual(cmd[:3], ["speech.exe", "asr", "haas-ja-v1.5:q8_0"])
            self.assertEqual(cmd[cmd.index("--keywords") + 1],
                             "カナリア=カナリア\n音声認識=オンセイニンシキ")
            self.assertEqual(cmd[cmd.index("--keywords-alpha") + 1], "1.5")
            self.assertIn("--keywords-guard=false", cmd)
            self.assertEqual(cmd[cmd.index("--format") + 1], "json")
            self.assertNotIn("--timestamps", cmd)
            self.assertNotIn("--vad", cmd)
            self.assertEqual(cmd[-2:], region_files)
            self.assertEqual(cues, [
                (0.5, 1.0, "カナリアです。"),
                (2.0, 3.0, "音声認識。"),
            ])

    def test_run_asr_with_keywords_without_vad(self):
        cfg = bridge.Config(
            model="haas-ja-v1.5:q8_0", vad_model="none",
            keywords=["カナリア=カナリア"])
        json_out = "{\"file\":\"audio.wav\",\"text\":\"カナリア\",\"stop\":\"complete\"}\n"
        result = mock.Mock(returncode=0, stdout=json_out, stderr="")
        with tempfile.TemporaryDirectory() as td:
            wav = os.path.join(td, "audio.wav")
            write_tone(wav, [(1.5, 0.1)])
            with mock.patch.object(bridge, "run_vad_split") as split, \
                 mock.patch.object(bridge, "run_process", return_value=result) as rp:
                cues = bridge.run_asr_with_keywords(wav, "speech.exe", cfg)
            self.assertFalse(split.called)
            cmd = rp.call_args[0][0]
            self.assertNotIn("--keywords-alpha", cmd)
            self.assertNotIn("--keywords-guard", cmd)
            self.assertEqual(cues, [(0.0, 1.5, "カナリア")])

    def test_run_asr_with_keywords_batches(self):
        cfg = bridge.Config(
            model="haas-ja-v1.5:q8_0", vad_model="silero-vad",
            keywords=["カナリア=カナリア"])
        region_files = ["r1.wav", "r2.wav", "r3.wav"]
        regions = [(0.1, 0.5), (1.0, 1.5), (2.0, 2.5)]
        seen_calls = []

        def fake_run(cmd, cfg=None):
            files = cmd[cmd.index("--format") + 2:]
            seen_calls.append(files)
            lines = "".join(
                "{\"file\":\"%s\",\"text\":\"%s\",\"stop\":\"complete\"}\n"
                % (path, path)
                for path in files)
            return mock.Mock(returncode=0, stdout=lines, stderr="")

        with mock.patch.object(
                bridge, "run_vad_split", return_value=(regions, region_files)), \
             mock.patch.object(bridge, "run_process", side_effect=fake_run), \
             mock.patch.object(bridge, "KEYWORD_BATCH_MAX_FILES", 2):
            cues = bridge.run_asr_with_keywords("audio.wav", "speech.exe", cfg)
        self.assertEqual(seen_calls, [["r1.wav", "r2.wav"], ["r3.wav"]])
        self.assertEqual(cues, [
            (0.1, 0.5, "r1.wav"), (1.0, 1.5, "r2.wav"), (2.0, 2.5, "r3.wav")])

    def test_process_file_keywords_branch(self):
        with tempfile.TemporaryDirectory() as td:
            inp = os.path.join(td, "input.wav")
            write_tone(inp, [(0.2, 0.0)])
            outdir = os.path.join(td, "out")

            def fake_convert(input_path, wav_path, ffmpeg, highpass_hz, cfg):
                write_tone(wav_path, [(1.0, 0.0)])

            cfg = bridge.Config(
                model="haas-ja-v1.5:q8_0", normalize="off",
                keywords=["カナリア=カナリア"])
            with mock.patch.object(bridge, "convert_to_wav", side_effect=fake_convert), \
                 mock.patch.object(bridge, "run_asr_with_keywords",
                                   return_value=[(0.5, 1.0, "カナリア。")]) as kw, \
                 mock.patch.object(bridge, "run_asr",
                                   side_effect=AssertionError("run_asr called")):
                n = bridge.process_file(
                    inp, outdir, ["srt", "vtt", "txt"],
                    "speech.exe", "ffmpeg.exe", cfg)
            self.assertEqual(n, 1)
            self.assertTrue(kw.called)
            with open(os.path.join(outdir, "input.srt"), encoding="utf-8") as f:
                self.assertIn("00:00:00,500 --> 00:00:01,000", f.read())


class TestWrapping(unittest.TestCase):
    def test_short_text_unchanged(self):
        self.assertEqual(bridge.wrap_subtitle_text("こんにちは", 20),
                         "こんにちは")

    def test_wraps_long_japanese_balanced(self):
        wrapped = bridge.wrap_subtitle_text("あ" * 40, 20)
        self.assertEqual(wrapped.split("\n"), ["あ" * 20, "あ" * 20])

    def test_prefers_punctuation_and_respects_kinsoku(self):
        text = "あ" * 19 + "。" + "い" * 19
        lines = bridge.wrap_subtitle_text(text, 20)
        self.assertEqual(len(lines.split("\n")), 2)
        self.assertTrue(all(len(line) <= 20 for line in lines.split("\n")))
        self.assertFalse(lines.split("\n")[1].startswith("。"))

    def test_halfwidth_counts_as_half(self):
        self.assertEqual(bridge.wrap_subtitle_text("A" * 40, 20), "A" * 40)
        wrapped = bridge.wrap_subtitle_text("A" * 41, 20)
        lines = wrapped.split("\n")
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(len(line) <= 40 for line in lines))
        self.assertEqual("".join(lines), "A" * 41)

    def test_writers_wrap_and_can_disable(self):
        cues = [(0.0, 2.0, "あ" * 40)]
        with tempfile.TemporaryDirectory() as td:
            srt = os.path.join(td, "a.srt")
            vtt = os.path.join(td, "a.vtt")
            txt = os.path.join(td, "a.txt")
            bridge.write_srt(cues, srt)
            bridge.write_vtt(cues, vtt)
            bridge.write_txt(cues, txt)
            with open(srt, encoding="utf-8") as f:
                self.assertIn("あ" * 20 + "\n" + "あ" * 20, f.read())
            with open(vtt, encoding="utf-8") as f:
                self.assertIn("あ" * 20 + "\n" + "あ" * 20, f.read())
            with open(txt, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "あ" * 40)

            cfg = bridge.Config()
            cfg.wrap = False
            nowrap = os.path.join(td, "b.srt")
            bridge.write_srt(cues, nowrap, cfg)
            with open(nowrap, encoding="utf-8") as f:
                content = f.read()
            self.assertIn("あ" * 40, content)
            self.assertNotIn("あ" * 20 + "\n" + "あ" * 20, content)


class TestNormalization(unittest.TestCase):
    def test_region_normalization_boosts_quiet_speech(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tone.wav")
            # 0.5s silence, 1s loud, 0.5s silence, 1s very quiet, 0.5s silence
            write_tone(path, [
                (0.5, 0.0), (1.0, 0.5), (0.5, 0.0),
                (1.0, 0.001), (0.5, 0.0),
            ])
            before_loud = rms_db(path, 0.6, 1.4)
            before_quiet = rms_db(path, 2.1, 2.9)

            cfg = bridge.Config()
            cfg.normalize = "max"
            cfg.normalize_engine = "energy"
            cfg.normalize_pad_ms = 80
            cfg.energy_floor_db = -95
            cfg.global_fallback = True
            bridge.normalize_wav(path, "unused", cfg)

            after_loud = rms_db(path, 0.6, 1.4)
            after_quiet = rms_db(path, 2.1, 2.9)

            # 大きい音はほぼ変えず、小さい音だけを持ち上げる
            self.assertLess(abs(after_loud - before_loud), 1.5)
            self.assertGreater(after_quiet, before_quiet + 20.0)
            self.assertLessEqual(peak(path), 0.90)

    def test_global_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "quiet.wav")
            write_tone(path, [(1.0, 0.001)])
            before = rms_db(path, 0.0, 1.0)

            cfg = bridge.Config()
            cfg.normalize = "medium"
            cfg.normalize_engine = "none"
            cfg.global_fallback = True
            bridge.normalize_wav(path, "unused", cfg)

            after = rms_db(path, 0.0, 1.0)
            self.assertGreater(after, before + 10.0)
            self.assertLessEqual(peak(path), 0.90)

    def test_energy_detector_finds_separate_regions(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tone.wav")
            write_tone(path, [
                (0.5, 0.0), (1.0, 0.5), (0.5, 0.0),
                (1.0, 0.001), (0.5, 0.0),
            ])
            with wave.open(path, "rb") as w:
                sr = w.getframerate()
                data = bytearray(w.readframes(w.getnframes()))
                total = w.getnframes() / float(sr)
            cfg = bridge.Config()
            cfg.energy_floor_db = -95
            cfg.normalize_pad_ms = 80
            regions = bridge.detect_energy_regions(data, sr, total, cfg)
            self.assertGreaterEqual(len(regions), 2)


if __name__ == "__main__":
    unittest.main()
