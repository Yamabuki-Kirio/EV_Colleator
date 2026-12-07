@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ========================================
echo   EV_Colleator 本地媒体画廊
echo ========================================
echo.

if defined PYTHON_EXE (
    if exist "%PYTHON_EXE%" (
        "%PYTHON_EXE%" gallery_server.py %*
        goto :done
    )
)

where python >nul 2>&1
if %errorlevel%==0 (
    python gallery_server.py %*
    goto :done
)

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 gallery_server.py %*
    goto :done
)

echo [错误] 未检测到可用的 Python 环境。
echo 请安装 Python 3.10+ 或设置环境变量 PYTHON_EXE 指向 python.exe。
echo 依赖安装命令: pip install -r requirements.txt

:done
echo.
echo 程序已退出。
pause
