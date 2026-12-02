@echo off
rem Build haas-whisper.exe with the C# compiler bundled with .NET Framework 4.x.
rem No .NET SDK is required; Windows 10/11 normally has this compiler.
setlocal
set "DIR=%~dp0"
set "CSC=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC%" set "CSC=%WINDIR%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
if not exist "%CSC%" (
    echo csc.exe not found. Install .NET Framework 4.x.
    exit /b 1
)

"%CSC%" /nologo /target:exe /platform:anycpu /optimize+ /out:"%DIR%haas-whisper.exe" "%DIR%launcher\haas-whisper-launcher.cs"
if errorlevel 1 exit /b %ERRORLEVEL%
echo Built: %DIR%haas-whisper.exe
exit /b 0
