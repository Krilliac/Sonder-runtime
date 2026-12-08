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
rem Resolve and drop our stash entry while holding the lock every Sonder
rem updater of this repository shares (sibling worktrees and
rem runtime/safe_update.py): the directory sonder-safe-update-stash.lock.d in
rem the Git common dir, created with mkdir, which is atomic. Without the lock
rem the backup stash is kept rather than risk dropping another entry.
set "COMMON_DIR="
for /f "delims=" %%D in ('git rev-parse --git-common-dir 2^>nul') do set "COMMON_DIR=%%D"
if not defined COMMON_DIR goto stash_lock_unavailable
set "STASH_LOCK_DIR=%COMMON_DIR:/=\%\sonder-safe-update-stash.lock.d"
set "STASH_LOCK_WAIT=30"
if defined SONDER_SAFE_UPDATE_STASH_LOCK_WAIT set /a STASH_LOCK_WAIT=SONDER_SAFE_UPDATE_STASH_LOCK_WAIT
mkdir "%STASH_LOCK_DIR%" >nul 2>nul && goto stash_lock_held
call :clear_stale_stash_lock
set "STASH_LOCK_TRIES=0"
:stash_lock_wait
mkdir "%STASH_LOCK_DIR%" >nul 2>nul && goto stash_lock_held
if %STASH_LOCK_TRIES% GEQ %STASH_LOCK_WAIT% goto stash_lock_unavailable
set /a STASH_LOCK_TRIES+=1
rem About one second per try.
ping -n 2 127.0.0.1 >nul
goto stash_lock_wait

:stash_lock_unavailable
echo NOTICE: could not take the stash lock, so your backup stash %STASH_SHA% was kept.
echo When no other update is running, drop it by hand. Run: git stash list
exit /b 0

:stash_lock_held
rem Parse "Dropped stash@{n} (sha)" in a fixed locale.
set "LC_ALL=C"
set "STASH_DROP_TRIES=0"
:drop_stash_retry
set /a STASH_DROP_TRIES+=1
set "STASH_INDEX=0"
set "STASH_DROPPED=0"
set "STASH_SHIFTED=0"
set "DROPPED_SHA="
for /f "delims=" %%S in ('git stash list --format^=%%H') do call :drop_if_ours %%S
rem The substring test lives in a subroutine: %VAR:~n,m% on an undefined
rem variable breaks the parse of the whole line.
if defined DROPPED_SHA call :check_dropped_sha
if "%STASH_SHIFTED%"=="1" if %STASH_DROP_TRIES% LSS 5 goto drop_stash_retry
if "%STASH_SHIFTED%"=="1" echo NOTICE: the stash list kept changing, so your backup stash %STASH_SHA% may have been kept. Run: git stash list
rmdir "%STASH_LOCK_DIR%" >nul 2>nul
exit /b 0

:clear_stale_stash_lock
rem A lock directory older than 300 seconds was left by a crashed updater
rem (runtime/safe_update.py uses the same age).
powershell -NoProfile -Command "$p = $env:STASH_LOCK_DIR; try { $d = Get-Item -LiteralPath $p -Force -ErrorAction Stop; if (((Get-Date) - $d.LastWriteTime).TotalSeconds -gt 300) { [IO.Directory]::Delete($d.FullName) } } catch { }" >nul 2>nul
exit /b 0

:check_dropped_sha
rem Only a full object id (40+ characters) other than ours is an entry to restore.
if "%DROPPED_SHA:~39,1%"=="" exit /b 0
if /I "%DROPPED_SHA%"=="%STASH_SHA%" exit /b 0
goto restore_foreign_stash

:restore_foreign_stash
rem A process outside the lock changed the stack between resolve and drop, so
rem the drop removed another entry. Put it back, then retry our own drop.
set "STASH_SHIFTED=1"
git stash store -m "sonder safe-update restored stash %DROPPED_SHA%" %DROPPED_SHA% >nul 2>nul
if errorlevel 1 (
  echo WARNING: a concurrent stash entry %DROPPED_SHA% was dropped and could not be restored. Recover it with: git stash store %DROPPED_SHA%
  exit /b 0
)
echo NOTICE: restored stash entry %DROPPED_SHA%, which a concurrent stash change made this update drop.
exit /b 0

:drop_if_ours
if "%STASH_DROPPED%"=="1" exit /b 0
if "%STASH_SHIFTED%"=="1" exit /b 0
if not "%~1"=="%STASH_SHA%" (
  set /a STASH_INDEX+=1
  exit /b 0
)
set "VERIFY_SHA="
for /f "delims=" %%V in ('git rev-parse -q --verify "stash@{%STASH_INDEX%}" 2^>nul') do set "VERIFY_SHA=%%V"
if defined VERIFY_SHA if not "%VERIFY_SHA%"=="%STASH_SHA%" (
  set "STASH_SHIFTED=1"
  exit /b 0
)
for /f "tokens=3 delims=() " %%D in ('git stash drop "stash@{%STASH_INDEX%}" 2^>nul') do set "DROPPED_SHA=%%D"
set "STASH_DROPPED=1"
exit /b 0

:fail
echo ERROR: update failed.
if "%STASHED%"=="1" echo Your local edits are saved in git stash. Run: git stash list
popd >nul
exit /b 1
