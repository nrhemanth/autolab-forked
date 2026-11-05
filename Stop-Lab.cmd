@echo off
rem Double-click to run scripts\Stop-Lab.ps1: stops the dashboard, the Mara worker and Temporal.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Stop-Lab.ps1" %*
