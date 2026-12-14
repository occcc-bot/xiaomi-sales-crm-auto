@echo off
chcp 65001 >nul
title 小米汽车 · 本地微信 CRM 作战台 (127.0.0.1:8799)
echo 正在启动小米汽车客户档案与每日跟进可视化面板...
python "%~dp0skills\xiaomi-crm-daily\scripts\web_server.py" --port 8799 --open
pause
