@echo off
setlocal
set "REPO=%~dp0"
set "GIT_CONFIG_COUNT=1"
set "GIT_CONFIG_KEY_0=core.hooksPath"
set "GIT_CONFIG_VALUE_0=%REPO%.sonder-disabled-git-hooks"
pushd "%REPO%" >nul 2>nul
if errorlevel 1 (
  echo ERROR: could not enter repo folder %REPO%
  exit /b 1
)
git rev-parse --is-inside-work-tree >nul 2>nul
if errorlevel 1 (
  echo ERROR: %REPO% is not a Git checkout.
  popd >nul
  exit /b 1
)
set "PRE_HEAD="
for /f "delims=" %%H in ('git rev-parse HEAD') do set "PRE_HEAD=%%H"
if not defined PRE_HEAD (
  echo ERROR: could not resolve the current revision.
  popd >nul
  exit /b 1
)
set "PRE_BRANCH="
for /f "delims=" %%B in ('git symbolic-ref --quiet --short HEAD 2^>nul') do set "PRE_BRANCH=%%B"
if not "%PRE_BRANCH%"=="main" (
  echo ERROR: safe update requires branch main.
  popd >nul
  exit /b 1
)
set "RUN_GUID="
for /f "delims=" %%G in ('powershell -NoProfile -Command "[guid]::NewGuid().ToString('N')"') do set "RUN_GUID=%%G"
set "STASH_TAG="
if defined RUN_GUID set "STASH_TAG=sonder gui update backup %RUN_GUID%"
set "STATUS_FILE=%TEMP%\sonder-git-status-%RUN_GUID%-%RANDOM%.txt"
set "STASHED=0"
set "STASH_SHA="
echo [sonder] fetching latest main...
git fetch origin main
if errorlevel 1 goto fail
git status --porcelain > "%STATUS_FILE%"
for %%A in ("%STATUS_FILE%") do set "STATUS_SIZE=%%~zA"
if not "%STATUS_SIZE%"=="0" (
  if not defined STASH_TAG (
    echo ERROR: could not create a unique stash tag. Refusing to update.
    del "%STATUS_FILE%" >nul 2>nul
    popd >nul
    exit /b 1
  )
  echo [sonder] saving local edits before update...
  git stash push --include-untracked -m "%STASH_TAG%"
  if errorlevel 1 (
    echo ERROR: could not save local edits. Commit or move them, then retry.
    del "%STATUS_FILE%" >nul 2>nul
    popd >nul
    exit /b 1
  )
  set "STASHED=1"
  for /f "tokens=1 delims=:" %%S in ('git stash list --format^=%%H:%%gs ^| findstr /C:"%STASH_TAG%"') do set "STASH_SHA=%%S"
)
del "%STATUS_FILE%" >nul 2>nul
rem Address our stash entry by SHA, never the positional stash@{0}: the stash
rem stack is shared by every worktree and concurrent session.
if "%STASHED%"=="1" if not defined STASH_SHA (
  echo ERROR: saved local edits but could not identify the stash entry. Refusing to continue; run: git stash list
  popd >nul
  exit /b 1
)
echo [sonder] rebasing local checkout...
git rebase origin/main
if errorlevel 1 goto rebase_fail
if "%STASHED%"=="1" (
  echo [sonder] restoring saved local edits...
  git stash apply %STASH_SHA%
  if errorlevel 1 (
    echo WARNING: updated to latest main, but saved local edits need manual conflict resolution.
    echo Your backup stash was kept. Run: git stash list
    popd >nul
    exit /b 2
  )
  call :drop_stash
)
echo [sonder] update complete.
popd >nul
exit /b 0

:rebase_fail
rem A conflicted rebase (for example of local selfmod commits) must not leave
rem the live runtime sources mid-rebase with conflict markers.
echo ERROR: update failed; aborting the rebase and restoring %PRE_HEAD%...
git rebase --abort >nul 2>nul
set "NOW_HEAD="
for /f "delims=" %%H in ('git rev-parse HEAD') do set "NOW_HEAD=%%H"
if not "%NOW_HEAD%"=="%PRE_HEAD%" goto restore_fail
if not defined PRE_BRANCH goto branch_ok
set "NOW_BRANCH="
for /f "delims=" %%B in ('git symbolic-ref --quiet --short HEAD 2^>nul') do set "NOW_BRANCH=%%B"
if not "%NOW_BRANCH%"=="%PRE_BRANCH%" goto restore_fail
:branch_ok
if "%STASHED%"=="1" (
  git stash apply %STASH_SHA%
  if errorlevel 1 (
    echo ERROR: checkout restored to %PRE_HEAD%, but saved local edits could not be re-applied cleanly.
    echo Your backup stash was kept. Run: git stash list
    popd >nul
    exit /b 1
  )
  call :drop_stash
)
echo ERROR: update aborted; checkout restored to %PRE_HEAD%
popd >nul
exit /b 1

:restore_fail
echo ERROR: could not restore the checkout to %PRE_HEAD% after the failed rebase. Run: git status
if "%STASHED%"=="1" echo Your local edits are saved in git stash. Run: git stash list
popd >nul
exit /b 1

:drop_stash
set "COMMON_DIR="
for /f "delims=" %%D in ('git rev-parse --git-common-dir 2^>nul') do set "COMMON_DIR=%%D"
set "STASH_LOCK_DIR="
set "STASH_LOCK_HELD=0"
if defined COMMON_DIR set "STASH_LOCK_DIR=%COMMON_DIR%\sonder-safe-update-stash.lock.d"
if defined STASH_LOCK_DIR for /l %%T in (1,1,50) do call :try_stash_lock
set "STASH_INDEX=0"
set "STASH_DROPPED=0"
for /f "delims=" %%S in ('git stash list --format^=%%H') do call :drop_if_ours %%S
if "%STASH_LOCK_HELD%"=="1" rmdir "%STASH_LOCK_DIR%" >nul 2>nul
exit /b 0

:try_stash_lock
if "%STASH_LOCK_HELD%"=="1" exit /b 0
mkdir "%STASH_LOCK_DIR%" 2>nul
if not errorlevel 1 set "STASH_LOCK_HELD=1"
exit /b 0

:drop_if_ours
if "%STASH_DROPPED%"=="1" exit /b 0
if not "%~1"=="%STASH_SHA%" (
  set /a STASH_INDEX+=1
  exit /b 0
)
set "VERIFY_SHA="
for /f "delims=" %%V in ('git rev-parse -q --verify "stash@{%STASH_INDEX%}" 2^>nul') do set "VERIFY_SHA=%%V"
if defined VERIFY_SHA if not "%VERIFY_SHA%"=="%STASH_SHA%" exit /b 0
git stash drop "stash@{%STASH_INDEX%}" >nul 2>nul
set "STASH_DROPPED=1"
exit /b 0

:fail
echo ERROR: update failed.
if "%STASHED%"=="1" echo Your local edits are saved in git stash. Run: git stash list
popd >nul
exit /b 1
