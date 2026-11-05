@echo off
rem Double-click to run scripts\Start-Lab.ps1: Temporal, the Mara worker and the dashboard, no Docker.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Start-Lab.ps1" %*
