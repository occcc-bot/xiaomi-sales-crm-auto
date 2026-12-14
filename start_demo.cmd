@echo off
setlocal
chcp 65001 >nul
title Xiaomi Sales CRM - Demo
python "%~dp0skills\xiaomi-crm-daily\scripts\web_server.py" --demo --port 8899 --open
if errorlevel 1 pause
