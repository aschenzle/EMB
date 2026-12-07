@echo off
python "%~dp0scripts\run-wb-comparison.py" --app pn-mandate --runs 1 --evomaster-jar "D:\tesis\EvoMasterDdbInsertionImprovements\core\target\evomaster.jar" --java "C:\Program Files\Amazon Corretto\jdk21.0.9_10\bin\java.exe" %*
exit /b %errorlevel%
