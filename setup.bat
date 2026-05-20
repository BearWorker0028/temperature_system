@echo off
chcp 65001 > nul
title 溫度監控系統 - 環境安裝程式
color 0A

echo =========================================
echo       溫度監控系統 - 自動安裝程式
echo =========================================
echo.

:: 1. 檢查是否安裝 Python
echo [1/3] 正在檢查 Python 環境...
python --version >nul 2>&1
if %errorlevel% neq 0 (
    color 0C
    echo 找不到 Python！
    echo 請先安裝 Python 3.8 以上版本，並在安裝時勾選「Add Python to PATH」。
    echo.
    echo 正在為您開啟 Python 下載頁面...
    start https://www.python.org/downloads/
    pause
    exit
)
echo Python 已經安裝，繼續執行...
echo.

:: 2. 更新 pip
echo [2/3] 正在更新 pip 套件管理工具...
python -m pip install --upgrade pip
echo.

:: 3. 安裝依賴套件
echo [3/3] 正在安裝必備套件 (Flask, pymodbus, requests, openpyxl)...
python -m pip install Flask pymodbus requests openpyxl

echo.
echo =========================================
echo    安裝完成！您可以關閉此視窗。
echo    後續只要雙擊 start.bat 即可啟動系統！
echo =========================================
pause
