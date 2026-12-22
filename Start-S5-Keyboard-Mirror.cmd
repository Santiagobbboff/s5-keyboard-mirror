@echo off
title S5 Keyboard & Mouse Mirror
cd /d "%~dp0"
python "%~dp0s5_keyboard_mirror.py"
if errorlevel 1 pause
