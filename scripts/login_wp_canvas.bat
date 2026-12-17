@echo off
chcp 65001 >nul
set "PROFILE_DIR=%USERPROFILE%\.auto-video-remake\profile"
if exist "C:\1gemini Lj\wp_quantv_auto\profile" set "PROFILE_DIR=C:\1gemini Lj\wp_quantv_auto\profile"
if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"

echo 正在打开本机浏览器登录 wp.quantv.com（只需登录一次，登录完成后关闭该浏览器窗口即可）...
if exist "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" (
    start "" /wait "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --user-data-dir="%PROFILE_DIR%" --new-window --no-first-run "https://wp.quantv.com/dashboard"
    exit /b 0
)
if exist "C:\Program Files\Google\Chrome\Application\chrome.exe" (
    start "" /wait "C:\Program Files\Google\Chrome\Application\chrome.exe" --user-data-dir="%PROFILE_DIR%" --new-window --no-first-run "https://wp.quantv.com/dashboard"
    exit /b 0
)
echo 未检测到 Edge 或 Chrome，请先安装浏览器后重试。
pause
