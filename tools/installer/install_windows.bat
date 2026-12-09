@echo off
setlocal enabledelayedexpansion

rem Isolate the installer from the caller's Python/pip setup and from any .condarc channel config
rem (a default-channel terms-of-service prompt or private channel would otherwise break conda create).
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
set "PIP_REQUIRE_VIRTUALENV="
rem Full channel URL bypasses channel_alias; keep in sync with CONDA_CHANNEL_ARGS in installer.py.
set "CONDA_CHANNEL_ARGS=--override-channels -c https://conda.anaconda.org/conda-forge"

echo ===============================================================================
echo ACQ4 Windows Bootstrap Installer
echo ===============================================================================
echo.

set "SCRIPT_DIR="
if exist "%~f0" (
    set "SCRIPT_DIR=%~dp0"
)
set "DOWNLOADED_INSTALLER="
set "RESULT=0"
set "INSTALLER_URL=https://raw.githubusercontent.com/acq4/acq4/main/tools/installer/installer.py"
rem An installer-owned prefix, not a named env: names resolve through the envs_dirs and
rem environments.txt that every conda on the machine shares, which can hold stale entries.
set "INSTALLER_ENV_PREFIX=%LOCALAPPDATA%\acq4-installer-env"
set "PYTHON_VERSION=3.12"
set "PY_PACKAGES=pyqt6 tomli pywin32"
set "MIN_CONDA_VERSION=4.14.0"
set "MINICONDA_URL=https://repo.anaconda.com/miniconda/Miniconda3-latest-Windows-x86_64.exe"
rem A dedicated prefix, so the fallback install never collides with an existing (possibly too old)
rem Miniconda in its default folder. Keep in sync with MINICONDA_PREFIX in install_linux.sh.
set "MINICONDA_PREFIX=%USERPROFILE%\acq4-miniconda3"
echo Searching for conda installation...
call :find_conda
if not defined CONDA_EXE (
    echo Conda not found, attempting to install Miniconda...
    call :install_miniconda
)
if not defined CONDA_EXE (
    echo ERROR: Failed to locate or install conda. Exiting.
    exit /b 1
)

echo Checking conda version...
call :check_conda_version
if errorlevel 1 (
    echo ERROR: Conda version check failed
    exit /b 1
)

call :ensure_installer_env
if errorlevel 1 (
    echo ERROR: Failed to set up installer environment
    exit /b 1
)
echo.
echo Downloading installer script...
call :download_installer
if not defined INSTALLER_SCRIPT (
    echo ERROR: Failed to prepare installer script.
    set "RESULT=1"
    goto :cleanup_exit
)

echo.
echo ===============================================================================
echo Starting the ACQ4 installation script...
echo ===============================================================================
echo.
call "%CONDA_EXE%" run -p "%INSTALLER_ENV_PREFIX%" python "%INSTALLER_SCRIPT%" %*
set "RESULT=%ERRORLEVEL%"
if "%RESULT%"=="0" call :remove_installer_env
goto :cleanup_exit

:cleanup_exit
call :cleanup_installer
exit /b %RESULT%

:find_conda
set "BEST_CONDA="
set "BEST_VERSION="
set "FALLBACK_CONDA="

rem Check if CONDA_EXE is already defined
if defined CONDA_EXE (
    call :consider_conda "%CONDA_EXE%"
)

rem Check PATH for conda
for %%P in (conda.exe conda.bat) do (
    for %%Q in ("%%~$PATH:P") do (
        if not "%%~fQ"=="" (
            call :consider_conda "%%~fQ"
        )
    )
)

rem Check most common conda installation locations
for %%C in (
    "%MINICONDA_PREFIX%\Scripts\conda.exe"
    "%USERPROFILE%\miniconda3\Scripts\conda.exe"
    "%USERPROFILE%\anaconda3\Scripts\conda.exe"
    "%LOCALAPPDATA%\miniconda3\Scripts\conda.exe"
    "%LOCALAPPDATA%\anaconda3\Scripts\conda.exe"
    "%ProgramData%\miniconda3\Scripts\conda.exe"
    "%ProgramData%\anaconda3\Scripts\conda.exe"
    "C:\miniconda3\Scripts\conda.exe"
    "C:\anaconda3\Scripts\conda.exe"
) do (
    if exist "%%~C" (
        call :consider_conda "%%~C"
    )
)

if defined BEST_CONDA (
    set "CONDA_EXE=%BEST_CONDA%"
    echo.
    echo Selected conda: !CONDA_EXE! ^(version %BEST_VERSION%^)
    echo.
) else if defined FALLBACK_CONDA (
    set "CONDA_EXE=%FALLBACK_CONDA%"
    echo.
    echo Selected conda: !CONDA_EXE! ^(version unknown^)
    echo.
) else (
    echo.
    echo No usable conda installation found
    echo.
    set "CONDA_EXE="
)

set "BEST_CONDA="
set "BEST_VERSION="
set "FALLBACK_CONDA="
goto :eof

:consider_conda
set "ACQ4_CAND_PATH=%~1"
if "%ACQ4_CAND_PATH%"=="" goto :eof
if not exist "%ACQ4_CAND_PATH%" goto :eof

rem Get version from conda --version
set "CAND_VERSION="
for /f "tokens=2" %%V in ('cmd /d /c ""%ACQ4_CAND_PATH%" --version 2^>nul"') do (
    if not defined CAND_VERSION set "CAND_VERSION=%%V"
)

if defined CAND_VERSION (
    echo Found conda: %ACQ4_CAND_PATH% ^(version %CAND_VERSION%^)
    call :compare_versions "%CAND_VERSION%" "%MIN_CONDA_VERSION%"
    if "!ACQ4_VER_CMP!"=="2" (
        echo   Skipping: older than the required %MIN_CONDA_VERSION%
        set "ACQ4_REJECTED_CONDA=%ACQ4_CAND_PATH% (version %CAND_VERSION%)"
    ) else if not defined BEST_VERSION (
        set "BEST_VERSION=%CAND_VERSION%"
        set "BEST_CONDA=%ACQ4_CAND_PATH%"
    ) else (
        call :compare_versions "%CAND_VERSION%" "%BEST_VERSION%"
        if "!ACQ4_VER_CMP!"=="1" (
            set "BEST_VERSION=%CAND_VERSION%"
            set "BEST_CONDA=%ACQ4_CAND_PATH%"
        )
    )
) else (
    echo Found conda: %ACQ4_CAND_PATH% ^(version unknown^)
    if not defined FALLBACK_CONDA (
        set "FALLBACK_CONDA=%ACQ4_CAND_PATH%"
    )
)

set "CAND_VERSION="
set "ACQ4_VER_CMP="
goto :eof

:compare_versions
set "ACQ4_VER_CMP="
powershell -NoProfile -Command "$a = '%~1'; $b = '%~2'; try { $v1 = [version]$a; $v2 = [version]$b } catch { exit 3 }; if ($v1 -gt $v2) { exit 1 } elseif ($v1 -lt $v2) { exit 2 } else { exit 0 }" >nul 2>&1
set "ACQ4_VER_CMP=%ERRORLEVEL%"
goto :eof

:install_miniconda
echo.
echo ===============================================================================
if defined ACQ4_REJECTED_CONDA (
    echo Found conda at !ACQ4_REJECTED_CONDA!, but ACQ4 needs %MIN_CONDA_VERSION% or newer.
    echo A separate Miniconda will be installed for ACQ4; your existing conda is left untouched.
) else (
    echo Conda was not found on this system.
)
echo Downloading the Miniconda installer to set up Python environments for ACQ4...
echo ===============================================================================
echo.
set "TMP_INSTALLER=%TEMP%\miniconda-%RANDOM%.exe"
echo Downloading from: %MINICONDA_URL%
curl -L -o "%TMP_INSTALLER%" "%MINICONDA_URL%" || goto :fail_install

echo.
echo ===============================================================================
echo Starting the Conda installer.
echo This is needed to set up the Python environments used by ACQ4.
echo Please complete the installation wizard and then this script will continue.
echo Keep the suggested install folder, %MINICONDA_PREFIX%, so this script can find it.
echo ===============================================================================
echo.
rem NSIS requires /D= to be last and unquoted, even when the path contains spaces.
"%TMP_INSTALLER%" /D=%MINICONDA_PREFIX%
del "%TMP_INSTALLER%" >nul 2>&1

rem Re-search for conda after installation
call :find_conda
goto :eof

:fail_install
echo Failed to download the Miniconda installer.
if exist "%TMP_INSTALLER%" del "%TMP_INSTALLER%" >nul 2>&1
set "CONDA_EXE="
goto :eof

:check_conda_version
set "CONDA_VERSION="
for /f "tokens=2 delims= " %%V in ('"%CONDA_EXE%" --version 2^>nul') do (
    if not defined CONDA_VERSION set "CONDA_VERSION=%%~V"
)
if not defined CONDA_VERSION (
    echo Unable to determine conda version via "%CONDA_EXE% --version".
    exit /b 1
)
powershell -NoProfile -Command "$req = [version]'%MIN_CONDA_VERSION%'; $raw = '%CONDA_VERSION%'; try { $cur = [version]($raw.Split()[0]) } catch { $cur = $null }; if (-not $cur) { exit 2 }; if ($cur -lt $req) { exit 1 }" >nul 2>&1
set "ACQ4_CONDA_VERSION_RESULT=%ERRORLEVEL%"
if "%ACQ4_CONDA_VERSION_RESULT%"=="1" (
    echo Conda version %CONDA_VERSION% is too old^; 'conda run' requires %MIN_CONDA_VERSION% or newer.
    exit /b 1
) else if "%ACQ4_CONDA_VERSION_RESULT%"=="2" (
    echo Unable to parse conda version "%CONDA_VERSION%".
    exit /b 1
)
set "ACQ4_CONDA_VERSION_RESULT="
exit /b 0

:ensure_installer_env
echo.
echo Checking for installer environment...
if exist "%INSTALLER_ENV_PREFIX%\conda-meta\history" (
    echo Installer environment at "%INSTALLER_ENV_PREFIX%" already exists, reusing it
) else (
    if exist "%INSTALLER_ENV_PREFIX%" (
        echo Removing incomplete installer environment at "%INSTALLER_ENV_PREFIX%"
        rmdir /s /q "%INSTALLER_ENV_PREFIX%"
    )
    echo Creating installer environment at "%INSTALLER_ENV_PREFIX%"...
    set "PYTHON_SPEC=python=%PYTHON_VERSION%"
    echo Running: "%CONDA_EXE%" create -y -p "%INSTALLER_ENV_PREFIX%" %CONDA_CHANNEL_ARGS% !PYTHON_SPEC!
    echo.
    call "%CONDA_EXE%" create -y -p "%INSTALLER_ENV_PREFIX%" %CONDA_CHANNEL_ARGS% !PYTHON_SPEC!
    if errorlevel 1 (
        set "CREATE_STATUS=!ERRORLEVEL!"
        echo.
        echo ERROR: Environment creation failed with exit code !CREATE_STATUS!
        exit /b !CREATE_STATUS!
    )
    set "PYTHON_SPEC="
    echo.
    echo Environment created successfully
)

echo Verifying Python is available in installer environment...
call "%CONDA_EXE%" run -p "%INSTALLER_ENV_PREFIX%" python --version
if errorlevel 1 (
    echo.
    echo ERROR: Python not found in installer environment at "%INSTALLER_ENV_PREFIX%"
    echo Delete that folder and re-run this script
    exit /b 1
)
echo Python verified successfully

echo Installing dependencies in installer environment...
echo Running: "%CONDA_EXE%" run -p "%INSTALLER_ENV_PREFIX%" python -m pip install --upgrade %PY_PACKAGES%
call "%CONDA_EXE%" run -p "%INSTALLER_ENV_PREFIX%" python -m pip install --upgrade %PY_PACKAGES% --index-url=https://pypi.org/simple/
if errorlevel 1 (
    echo ERROR: Failed to install dependencies in installer environment
    exit /b 1
)
echo Dependencies installed successfully
goto :eof

:download_installer
set "INSTALLER_SCRIPT="
if defined SCRIPT_DIR if exist "%SCRIPT_DIR%installer.py" (
    echo Using local installer script: %SCRIPT_DIR%installer.py
    set "INSTALLER_SCRIPT=%SCRIPT_DIR%installer.py"
    goto :eof
)
set "TMP_INSTALLER="
echo Generating temporary file path...
for /f "usebackq tokens=* delims=" %%T in (`powershell -NoProfile -Command "Join-Path ([System.IO.Path]::GetTempPath()) ('acq4-installer-' + [guid]::NewGuid().ToString() + '.py')"`) do (
    if not defined TMP_INSTALLER set "TMP_INSTALLER=%%~T"
)
if not defined TMP_INSTALLER (
    echo ERROR: Unable to create temporary file for installer download.
    goto :eof
)
echo Temporary installer path: %TMP_INSTALLER%
echo Downloading installer from %INSTALLER_URL%
curl -L -o "%TMP_INSTALLER%" "%INSTALLER_URL%"
if errorlevel 1 (
    echo.
    echo ERROR: Unable to download installer.py
    if exist "%TMP_INSTALLER%" del "%TMP_INSTALLER%" >nul 2>&1
    goto :eof
)
echo Download completed successfully
set "DOWNLOADED_INSTALLER=%TMP_INSTALLER%"
set "INSTALLER_SCRIPT=%TMP_INSTALLER%"
goto :eof

:remove_installer_env
rem Remove the installer environment, whether this run created it or reused a pre-existing one.
rem Cleanup failure is reported but does not fail the run; ACQ4 is already installed by this point.
echo.
echo Removing installer environment at "%INSTALLER_ENV_PREFIX%"...
call "%CONDA_EXE%" env remove -y -p "%INSTALLER_ENV_PREFIX%"
if errorlevel 1 (
    echo WARNING: Could not remove installer environment. Delete this folder manually:
    echo     "%INSTALLER_ENV_PREFIX%"
)
goto :eof

:cleanup_installer
if defined DOWNLOADED_INSTALLER if exist "%DOWNLOADED_INSTALLER%" del "%DOWNLOADED_INSTALLER%" >nul 2>&1
goto :eof
