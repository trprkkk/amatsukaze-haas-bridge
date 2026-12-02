// haas-whisper.exe ランチャ
//
// Amatsukaze は CreateProcess で Whisper のパスを直接起動するため、
// .bat を指定することはできない。この小さな exe が同じフォルダの
// haas_whisper_bridge.py を Python 3 で起動し、終了コードをそのまま返す。
//
// ビルド: build-launcher.bat を実行 (Windows 同梱の csc.exe を使用)

using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;

internal static class Program
{
    private static int Main(string[] args)
    {
        try { Console.OutputEncoding = Encoding.UTF8; }
        catch { }

        string baseDir = AppDomain.CurrentDomain.BaseDirectory;
        string script = Path.Combine(baseDir, "haas_whisper_bridge.py");
        if (!File.Exists(script))
        {
            Console.Error.WriteLine(
                "haas-whisper: haas_whisper_bridge.py が見つかりません: " + script);
            return 1;
        }

        string scriptAndArgs = Quote(script);
        if (args != null && args.Length > 0)
        {
            scriptAndArgs += " " + Join(args);
        }

        string explicitPython = Environment.GetEnvironmentVariable("HAAS_BRIDGE_PYTHON");
        if (!String.IsNullOrEmpty(explicitPython))
        {
            string python = ResolveExecutable(explicitPython);
            if (python == null)
            {
                Console.Error.WriteLine(
                    "haas-whisper: HAAS_BRIDGE_PYTHON が見つかりません: " + explicitPython);
                return 1;
            }
            return Run(python, scriptAndArgs);
        }

        // まず py ランチャ (複数バージョン対応) を試す
        string py = FindOnPath("py.exe");
        if (py == null)
        {
            string windows = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
            string candidate = Path.Combine(windows, "py.exe");
            if (File.Exists(candidate)) py = candidate;
        }
        if (py != null)
        {
            int code = Run(py, "-3 " + scriptAndArgs);
            // 103: py が Python 3 を見つけられない / 9009: 実行できない
            if (code != 103 && code != 9009)
            {
                return code;
            }
        }

        string pythonExe = FindOnPath("python.exe");
        if (pythonExe == null) pythonExe = FindOnPath("python3.exe");
        if (pythonExe != null)
        {
            return Run(pythonExe, scriptAndArgs);
        }

        Console.Error.WriteLine(
            "haas-whisper: Python 3 が見つかりません。Python 3 をインストールするか、" +
            "HAAS_BRIDGE_PYTHON に python.exe のパスを設定してください。");
        return 9009;
    }

    private static int Run(string fileName, string arguments)
    {
        ProcessStartInfo psi = new ProcessStartInfo();
        psi.FileName = fileName;
        psi.Arguments = arguments;
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.WorkingDirectory = Environment.CurrentDirectory;
        // 子の UTF-8 出力をそのまま親 (Amatsukaze のパイプ) へ流す。
        // Process.Start の標準出力をそのまま継承させると、CreateProcess の
        // ハンドル継承の都合で出力が消えることがあるため、明示的に中継する。
        psi.RedirectStandardOutput = true;
        psi.RedirectStandardError = true;
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        psi.EnvironmentVariables["PYTHONUTF8"] = "1";
        psi.EnvironmentVariables["SPEECH_NO_UPDATE_CHECK"] = "1";
        psi.EnvironmentVariables["NO_COLOR"] = "1";

        try
        {
            using (Process process = Process.Start(psi))
            {
                if (process == null) return 1;

                Stream parentOut = Stream.Null;
                Stream parentErr = Stream.Null;
                try { parentOut = Console.OpenStandardOutput(); } catch { }
                try { parentErr = Console.OpenStandardError(); } catch { }
                Thread outThread = new Thread(delegate() {
                    CopyStream(process.StandardOutput.BaseStream, parentOut);
                });
                Thread errThread = new Thread(delegate() {
                    CopyStream(process.StandardError.BaseStream, parentErr);
                });
                outThread.IsBackground = true;
                errThread.IsBackground = true;
                outThread.Start();
                errThread.Start();

                process.WaitForExit();
                outThread.Join();
                errThread.Join();
                return process.ExitCode;
            }
        }
        catch (Exception e)
        {
            Console.Error.WriteLine(
                "haas-whisper: 起動に失敗しました (" + fileName + "): " + e.Message);
            return 1;
        }
    }

    private static void CopyStream(Stream input, Stream output)
    {
        try
        {
            byte[] buffer = new byte[8192];
            int read;
            while ((read = input.Read(buffer, 0, buffer.Length)) > 0)
            {
                output.Write(buffer, 0, read);
                output.Flush();
            }
        }
        catch
        {
            // 親が先に閉じた場合など。終了コードには影響させない。
        }
    }

    private static string ResolveExecutable(string name)
    {
        if (File.Exists(name)) return Path.GetFullPath(name);
        return FindOnPath(name);
    }

    private static string FindOnPath(string exe)
    {
        string path = Environment.GetEnvironmentVariable("PATH");
        if (String.IsNullOrEmpty(path)) return null;
        string[] dirs = path.Split(';');
        foreach (string dir in dirs)
        {
            if (String.IsNullOrEmpty(dir)) continue;
            try
            {
                string candidate = Path.Combine(dir.Trim('"'), exe);
                if (File.Exists(candidate)) return candidate;
            }
            catch { }
        }
        return null;
    }

    // Windows のコマンドライン引数クォート (CommandLineToArgvW 互換)
    private static string Quote(string value)
    {
        if (value == null || value.Length == 0) return "\"\"";
        if (value.IndexOfAny(new char[] { ' ', '\t', '\n', '\v', '"' }) < 0)
        {
            return value;
        }

        StringBuilder sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        foreach (char c in value)
        {
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                sb.Append('\\', backslashes);
                sb.Append(c);
                backslashes = 0;
            }
        }
        sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }

    private static string Join(string[] args)
    {
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < args.Length; i++)
        {
            if (i > 0) sb.Append(' ');
            sb.Append(Quote(args[i]));
        }
        return sb.ToString();
    }
}
