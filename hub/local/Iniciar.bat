@echo off
chcp 65001 >nul
title Secretario local
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY goto semPython

if not exist ".venv\Scripts\python.exe" (
  echo.
  echo  Preparando o Secretario na primeira vez - leva 1 ou 2 minutos...
  %PY% -m venv .venv || goto semPython
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r app\requirements.txt || goto erroPip
)

".venv\Scripts\python.exe" app\servidor.py
echo.
echo  O Secretario foi fechado.
pause
goto :eof

:erroPip
echo.
echo  Nao consegui instalar os componentes. Confira a internet (so na primeira vez) e abra de novo.
rmdir /s /q .venv >nul 2>nul
pause
goto :eof

:semPython
echo.
echo  Python nao encontrado neste computador.
echo  Instale em https://www.python.org/downloads/  (marque "Add python.exe to PATH")
echo  e depois de instalar, abra o Iniciar.bat de novo.
pause
