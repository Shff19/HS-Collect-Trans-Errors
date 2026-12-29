@echo off
chcp 65001 >nul
pushd "%~dp0"
python run.py
if errorlevel 1 pause
popd
