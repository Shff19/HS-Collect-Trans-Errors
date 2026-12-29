@echo off
chcp 65001 >nul
pushd "%~dp0"
python run.py --stop
if errorlevel 1 pause
popd
