@echo off
cd /d D:\zhuomian\420
echo 正在启动 LabManagement 服务...
.venv\Scripts\uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
pause
