@echo off
python "%~dp0scripts\run-wb-comparison.py" --app gdpr-kv --runs 1 --evomaster-jar "D:\tesis\EvomasterOriginal\core\target\evomaster.jar" --java "C:\Program Files\Amazon Corretto\jdk21.0.9_10\bin\java.exe" %*
if errorlevel 1 exit /b 1
python "%~dp0scripts\run-wb-comparison.py" --app pn-paper-tracker --runs 1 --evomaster-jar "D:\tesis\EvomasterOriginal\core\target\evomaster.jar" --java "C:\Program Files\Amazon Corretto\jdk21.0.9_10\bin\java.exe" %*
exit /b %errorlevel%
