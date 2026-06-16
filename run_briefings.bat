@echo off
chcp 65001 >nul 2>&1
title 法說重點報告
SET PYTHON=c:/Python314/python.exe
SET ENGINE=deepseek
cls

:MENU
echo.
echo   ============================================
echo          法說重點報告 AI 分析系統
echo   ============================================
echo   目前 AI 引擎^: %ENGINE%
echo   ============================================
echo.
echo     1. 全部執行  (投組所有股票)
echo     2. 選股分析  (指定代碼)
echo     3. 列出股票清單
echo     4. Demo 測試
echo     5. 切換 AI 引擎
echo     6. 單股深度模式  (指定代碼 + 深度分析)
echo     7. Deep Research (多步驟深度研究報告)
echo     0. 離開
echo.
choice /C 12345670 /N /M "  請選擇 [1-7 / 0]: "

if errorlevel 8 goto END
if errorlevel 7 goto DEEP_RESEARCH
if errorlevel 6 goto SINGLE
if errorlevel 5 goto ENGINE_MENU
if errorlevel 4 goto DEMO
if errorlevel 3 goto LIST
if errorlevel 2 goto SELECT
if errorlevel 1 goto FULL

rem ─────────────────────────────────────────
:ENGINE_MENU
cls
echo.
echo   ============================================
echo            選擇 AI 分析引擎
echo   ============================================
echo   目前^: %ENGINE%
echo   ============================================
echo.
echo     1. Groq        (免費/線上，速度極快)
echo     2. Gemini      (Google，費用低)
echo     3. Claude      (Anthropic)
echo     4. DeepSeek    (中文極強，費用極低)
echo     5. Ollama      (本機離線，需先啟動)
echo     6. TextRank    (本機純萃取，無 AI)
echo     0. 返回主選單
echo.
choice /C 1234560 /N /M "  請選擇引擎 [1-6 / 0]: "

if errorlevel 7 goto MENU
if errorlevel 6 goto SET_TEXTRANK
if errorlevel 5 goto SET_OLLAMA
if errorlevel 4 goto SET_DEEPSEEK
if errorlevel 3 goto SET_CLAUDE
if errorlevel 2 goto SET_GEMINI
if errorlevel 1 goto SET_GROQ

:SET_GROQ
SET ENGINE=groq
echo.
echo   [OK] 引擎已切換為^: Groq
timeout /t 1 /nobreak >nul
goto MENU

:SET_GEMINI
SET ENGINE=gemini
echo.
echo   [OK] 引擎已切換為^: Gemini
timeout /t 1 /nobreak >nul
goto MENU

:SET_CLAUDE
SET ENGINE=claude
echo.
echo   [OK] 引擎已切換為^: Claude
timeout /t 1 /nobreak >nul
goto MENU

:SET_DEEPSEEK
SET ENGINE=deepseek
echo.
echo   [OK] 引擎已切換為^: DeepSeek (中文極強，費用極低)
timeout /t 1 /nobreak >nul
goto MENU

:SET_OLLAMA
SET ENGINE=ollama
echo.
echo   [OK] 引擎已切換為^: Ollama (本機)
echo.
echo   請確認 Ollama 已啟動：在另一個視窗執行  ollama serve
echo   模型未下載請先執行：ollama pull qwen2.5:14b
timeout /t 3 /nobreak >nul
goto MENU

:SET_TEXTRANK
SET ENGINE=textrank
echo.
echo   [OK] 引擎已切換為^: TextRank (本機純萃取)
timeout /t 1 /nobreak >nul
goto MENU

rem ─────────────────────────────────────────
:FULL
echo.
echo   全部執行中... [引擎^: %ENGINE%]
echo.
%PYTHON% "%~dp0briefings_mini.py" --engine %ENGINE% --open
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo   執行失敗，請查看 briefings.log
)
echo.
pause
goto MENU

rem ─────────────────────────────────────────
:SELECT
echo.
echo   請輸入股票代碼 (逗號分隔)
echo   範例^: 2330,3661,2454
echo.
set /p "STOCKS=  代碼: "
if "%STOCKS%"=="" (
    echo   未輸入代碼
    pause
    goto MENU
)
echo.
echo   分析中^: %STOCKS%  [引擎^: %ENGINE%]
echo.
%PYTHON% "%~dp0briefings_mini.py" --stocks %STOCKS% --engine %ENGINE% --open
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo   執行失敗，請查看 briefings.log
)
echo.
pause
goto MENU

rem ─────────────────────────────────────────
:SINGLE
echo.
echo   單股深度模式（需指定單一代碼）
echo   範例^: 2330
echo.
set /p "SINGLECODE=  代碼: "
if "%SINGLECODE%"=="" (
    echo   未輸入代碼
    pause
    goto MENU
)
echo.
echo   單股深度分析^: %SINGLECODE%  [引擎^: %ENGINE%]
echo.
%PYTHON% "%~dp0briefings_mini.py" --stocks %SINGLECODE% --engine %ENGINE% --single-stock --deep-analysis --deep-web-search --open
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo   執行失敗，請查看 briefings.log
)
echo.
pause
goto MENU

rem ─────────────────────────────────────────
:DEEP_RESEARCH
echo.
echo   Deep Research 多步驟深度研究（需指定單一代碼）
echo   流程^: 研究規劃 → 多輪搜尋 → 綜合分析
echo   範例^: 3661
echo.
set /p "DRCODE=  代碼: "
if "%DRCODE%"=="" (
    echo   未輸入代碼
    pause
    goto MENU
)
echo.
echo   Deep Research^: %DRCODE%  [引擎^: %ENGINE%]
echo.
%PYTHON% "%~dp0briefings_mini.py" --stocks %DRCODE% --engine %ENGINE% --single-stock --deep-research --open
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo   執行失敗，請查看 briefings.log
)
echo.
pause
goto MENU

rem ─────────────────────────────────────────
:LIST
echo.
%PYTHON% "%~dp0briefings_mini.py" --list
echo.
pause
goto MENU

rem ─────────────────────────────────────────
:DEMO
echo.
echo   Demo 測試中... [引擎^: %ENGINE%]
echo.
%PYTHON% "%~dp0briefings_mini.py" --demo --engine %ENGINE% --open
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo   執行失敗，請查看 briefings.log
)
echo.
pause
goto MENU

rem ─────────────────────────────────────────
:END
exit /b 0
