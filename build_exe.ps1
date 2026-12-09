$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m pip install -r requirements.txt pyinstaller
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

python -m PyInstaller --noconfirm --onefile --windowed --name modbus_scanner "modbus scan/app.py"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
