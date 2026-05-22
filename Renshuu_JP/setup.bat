@echo off
echo Installing Python dependencies...
py -3.13 -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo py -3.13 not found, trying default python...
  python -m pip install -r requirements.txt
  if errorlevel 1 goto :err
)

echo.
echo Setup complete.
echo.
echo Next steps:
echo   1. Make sure Anki is open with the AnkiConnect add-on installed
echo      (Tools - Add-ons - Get Add-ons - code: 2055492159, then restart Anki).
echo   2. Add search terms to new_terms.txt (one per line).
echo   3. Double-click run.bat.
pause
exit /b 0

:err
echo.
echo Setup FAILED. Check the error above.
pause
exit /b 1
