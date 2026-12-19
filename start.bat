@echo off
title AdCombiner Local Server
echo Starting AdCombiner on http://127.0.0.1:8765 ...
start "" http://127.0.0.1:8765
python "%~dp0server.py"
pause
