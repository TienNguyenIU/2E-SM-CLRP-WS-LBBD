@echo off
setlocal EnableExtensions
set "HERE=%~dp0"
set "HERE=%HERE:~0,-1%"
set "SRC=%HERE%\CapstoneLBBDIPSP_20261129"
set "TP=%HERE%\third_party"
set "TPF=%TP:\=/%"
if not defined CAPSTONE_D2_BUILD_DIR set "CAPSTONE_D2_BUILD_DIR=%LOCALAPPDATA%\capstone_d2_native_build"
set "BLD=%CAPSTONE_D2_BUILD_DIR%"
if not defined BOOST_ROOT set "BOOST_ROOT=C:\local\boost_1_85_0"
if not exist "%BOOST_ROOT%\boost\version.hpp" (
  echo [BUILD] Boost 1.85 not found at %BOOST_ROOT%: install boost_1_85_0-msvc-14.3-64.exe or set BOOST_ROOT.
  exit /b 3
)
if not defined CAPSTONE_VSDEVCMD (
  for /f "usebackq delims=" %%i in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -prerelease -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "CAPSTONE_VSDEVCMD=%%i\Common7\Tools\VsDevCmd.bat"
)
if not exist "%CAPSTONE_VSDEVCMD%" (
  echo [BUILD] VsDevCmd.bat not found: install Visual Studio C++ build tools or set CAPSTONE_VSDEVCMD.
  exit /b 4
)
call "%CAPSTONE_VSDEVCMD%" -arch=amd64 -host_arch=amd64 >nul
if errorlevel 1 exit /b 1
if exist "C:\opt\cmake-3.31.6\bin\cmake.exe" set "PATH=C:\opt\cmake-3.31.6\bin;%PATH%"
set "PATH=%BOOST_ROOT%\lib64-msvc-14.3;%PATH%"
set "LEMON_ROOT=%TP%\lemon"
set "BAPCOD_ROOT=%TP%\bapcod"
if not exist "%BLD%\build.ninja" (
  cmake -S "%SRC%" -B "%BLD%" -G Ninja -DCMAKE_BUILD_TYPE=Release ^
    "-DBAPCOD_ROOT=%TPF%/bapcod" ^
    "-DBAPCOD_LIBRARY_RELEASE=%TPF%/bapcod/Bapcod/lib/Windows-x64/bapcod.lib" ^
    "-DBAPCOD_LIBRARY_DEBUG=%TPF%/bapcod/Bapcod/lib/Windows-x64/bapcod.lib" ^
    "-DBCP_RCSP_INCLUDE_DIR=%TPF%/bapcod/Tools/rcsp/include" ^
    "-DBCP_RCSP_LIBRARY=%TPF%/bapcod/Tools/rcsp/lib/librcspwindows.lib" ^
    "-DLEMON_INCLUDE_DIR=%TPF%/lemon/include" "-DLEMON_LIBRARY=%TPF%/lemon/lib/lemon.lib" ^
    "-DMPSB_INCLUDE_DIR=%TPF%/bapcod/Bapcod/tools/MathProgSolverBuilder/include" ^
    "-DCAPSTONE_CPLEX_IMPORT_LIB=%TPF%/cplex/cplex2220.lib"
  if errorlevel 1 exit /b 2
)
cmake --build "%BLD%" --parallel 4
if errorlevel 1 exit /b 5
copy /y "%BLD%\bin\CapstoneLBBDIPSP_20261129.exe" "%HERE%\bin\" >nul
if errorlevel 1 (
  echo [BUILD] could not copy the exe to native\bin ^(is a run using it?^)
  exit /b 6
)
echo [BUILD] native\bin\CapstoneLBBDIPSP_20261129.exe updated
certutil -hashfile "%HERE%\bin\CapstoneLBBDIPSP_20261129.exe" SHA256 | findstr /v ":"
exit /b 0
