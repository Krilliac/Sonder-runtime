@echo off
rem Call this file from another launcher. It selects bundled runtimes first and
rem leaves SONDER_PYTHON / SONDER_OLLAMA_EXE in the caller environment.
set "SONDER_RUNTIME_ROOT=%~dp0"
if not defined SONDER_HOME (
  if defined LOCALAPPDATA (
    set "SONDER_HOME=%LOCALAPPDATA%\sonder"
  ) else (
    set "SONDER_HOME=%USERPROFILE%\.sonder"
  )
)

set "SONDER_ENGINE_ID=windows-x86_64"
if /I "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "SONDER_ENGINE_ID=windows-arm64"
set "SONDER_ENGINE_ROOT="
set "SONDER_ENGINE_BUNDLE_VERIFIED="
if defined SONDER_ENGINE_BUNDLE set "SONDER_ENGINE_ROOT=%SONDER_ENGINE_BUNDLE%"
if not defined SONDER_ENGINE_ROOT if exist "%SONDER_RUNTIME_ROOT%engine\%SONDER_ENGINE_ID%\ENGINE-BUNDLE.json" set "SONDER_ENGINE_ROOT=%SONDER_RUNTIME_ROOT%engine\%SONDER_ENGINE_ID%"
if not defined SONDER_ENGINE_ROOT if exist "%SONDER_RUNTIME_ROOT%engine\ENGINE-BUNDLE.json" set "SONDER_ENGINE_ROOT=%SONDER_RUNTIME_ROOT%engine"
if defined SONDER_ENGINE_ROOT for %%I in ("%SONDER_ENGINE_ROOT%") do if /I "%%~nxI"=="ENGINE-BUNDLE.json" set "SONDER_ENGINE_ROOT=%%~dpI"
if not defined SONDER_ENGINE_ROOT goto :sonder_find_host_python
if "%SONDER_ENGINE_ROOT:~-1%"=="\" set "SONDER_ENGINE_ROOT=%SONDER_ENGINE_ROOT:~0,-1%"

:sonder_find_host_python
set "SONDER_CONFIGURED_PYTHON=%SONDER_PYTHON%"
set "SONDER_HOST_PYTHON="
if defined SONDER_CONFIGURED_PYTHON set "SONDER_HOST_PYTHON=%SONDER_CONFIGURED_PYTHON%"
if not defined SONDER_HOST_PYTHON if exist "%SONDER_RUNTIME_ROOT%venv\Scripts\python.exe" set "SONDER_HOST_PYTHON=%SONDER_RUNTIME_ROOT%venv\Scripts\python.exe"
if not defined SONDER_HOST_PYTHON for %%P in (python.exe py.exe) do if not defined SONDER_HOST_PYTHON (
  where %%P >nul 2>&1
  if not errorlevel 1 set "SONDER_HOST_PYTHON=%%P"
)

if not defined SONDER_ENGINE_ROOT goto :sonder_select_python
if defined SONDER_HOST_PYTHON goto :sonder_verify_bundle
rem No trusted interpreter can verify the bundle, and the bundled Python cannot
rem vouch for itself. Refuse unless the operator opted in explicitly.
if not "%SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED%"=="1" goto :sonder_no_verifier
echo [sonder] WARNING: SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED=1: running engine bundle %SONDER_ENGINE_ROOT% WITHOUT integrity verification. 1>&2
goto :sonder_select_python

:sonder_no_verifier
echo [sonder] ERROR: engine bundle %SONDER_ENGINE_ROOT% cannot be verified: no host or venv Python was found to check it. 1>&2
echo [sonder] Install Python or set SONDER_PYTHON to a trusted interpreter. To run the bundle unverified, set SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED=1. 1>&2
goto :sonder_refuse_bundle

:sonder_verify_bundle
rem The verifier prints the bundle's verification token only after every file
rem hashed clean. Child processes reuse it instead of hashing the bundle again.
if defined SONDER_ENGINE_BUNDLE_PUBLIC_KEY (
  for /f "usebackq delims=" %%T in (`""%SONDER_HOST_PYTHON%" -I -B "%SONDER_RUNTIME_ROOT%runtime\engine_bundle.py" --verify "%SONDER_ENGINE_ROOT%" --public-key "%SONDER_ENGINE_BUNDLE_PUBLIC_KEY%" --print-token"`) do set "SONDER_ENGINE_BUNDLE_VERIFIED=%%T"
) else (
  for /f "usebackq delims=" %%T in (`""%SONDER_HOST_PYTHON%" -I -S -B "%SONDER_RUNTIME_ROOT%runtime\engine_bundle.py" --verify "%SONDER_ENGINE_ROOT%" --print-token"`) do set "SONDER_ENGINE_BUNDLE_VERIFIED=%%T"
)
rem Two lines: %VAR:~0,3% of an undefined variable is not empty in cmd.
if not defined SONDER_ENGINE_BUNDLE_VERIFIED goto :sonder_verify_failed
if "%SONDER_ENGINE_BUNDLE_VERIFIED:~0,3%"=="v1:" goto :sonder_select_python

:sonder_verify_failed
echo [sonder] ERROR: engine bundle failed integrity verification: %SONDER_ENGINE_ROOT% 1>&2

:sonder_refuse_bundle
set "SONDER_ENGINE_BUNDLE_VERIFIED="
set "SONDER_ENGINE_ROOT="
set "SONDER_PYTHON="
set "SONDER_OLLAMA_EXE="
set "SONDER_CONFIGURED_PYTHON="
set "SONDER_HOST_PYTHON="
exit /b 4

:sonder_select_python
set "SONDER_PYTHON=%SONDER_CONFIGURED_PYTHON%"
set "SONDER_BUNDLED_PYTHON_SELECTED="
if not defined SONDER_PYTHON if defined SONDER_ENGINE_ROOT if exist "%SONDER_ENGINE_ROOT%\runtime\python\python.exe" set "SONDER_BUNDLED_PYTHON_SELECTED=1"
if defined SONDER_BUNDLED_PYTHON_SELECTED set "SONDER_PYTHON=%SONDER_ENGINE_ROOT%\runtime\python\python.exe"
rem The bundle is sealed exactly. scripts/assemble_engine_bundle.py seals
rem hash-checked bytecode for every module it ships, so no interpreter,
rem including `python -I` children that ignore this variable, writes any. The
rem variable stays as a second guard for non-isolated children.
if defined SONDER_BUNDLED_PYTHON_SELECTED set "PYTHONDONTWRITEBYTECODE=1"
set "SONDER_BUNDLED_PYTHON_SELECTED="
if not defined SONDER_PYTHON if defined SONDER_HOST_PYTHON set "SONDER_PYTHON=%SONDER_HOST_PYTHON%"

if defined SONDER_ENGINE_ROOT if exist "%SONDER_ENGINE_ROOT%\runtime\ollama\ollama.exe" (
  set "SONDER_OLLAMA_EXE=%SONDER_ENGINE_ROOT%\runtime\ollama\ollama.exe"
  set "PATH=%SONDER_ENGINE_ROOT%\runtime\ollama;%PATH%"
  if not defined OLLAMA_MODELS set "OLLAMA_MODELS=%SONDER_HOME%\ollama-models"
  set "OLLAMA_NO_CLOUD=1"
)
if not defined SONDER_OLLAMA_EXE set "SONDER_OLLAMA_EXE=ollama"
set "SONDER_CONFIGURED_PYTHON="
set "SONDER_HOST_PYTHON="
exit /b 0
