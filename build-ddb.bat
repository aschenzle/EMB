@echo off
setlocal
set "ROOT=%~dp0"

if defined EMB_JAVA_HOME (
    set "JAVA_HOME=%EMB_JAVA_HOME%"
) else (
    set "JAVA_HOME=C:\Program Files\Amazon Corretto\jdk21.0.9_10"
)
if not exist "%JAVA_HOME%\bin\java.exe" (
    echo JDK 21 not found at "%JAVA_HOME%". Set EMB_JAVA_HOME to its installation directory. 1>&2
    exit /b 1
)
set "JAVA_HOME_21=%JAVA_HOME%"
set "PATH=%JAVA_HOME%\bin;%PATH%"

python "%ROOT%scripts\dist-wb-selected.py" gdpr-kv pn-paper-tracker pn-mandate reciter arcane-dam-server
exit /b %errorlevel%
