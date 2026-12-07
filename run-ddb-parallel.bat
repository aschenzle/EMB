@echo off
rem Parallel version of run-ddb.bat using run-wb-comparison.py (--jobs).
rem Pass extra arguments such as --runs 5 or --jobs 3 to override defaults.
python "%~dp0scripts\run-wb-comparison.py" --app gdpr-kv pn-paper-tracker pn-mandate arcane-dam-server reciter --runs 2 --jobs 3 --evomaster-jar "D:\tesis\EvoMasterDdbInsertionImprovements\core\target\evomaster.jar" --java "C:\Program Files\Amazon Corretto\jdk21.0.9_10\bin\java.exe" %*
rem python "%~dp0scripts\run-wb-comparison.py" --app pn-paper-tracker --runs 1 --jobs 2 --evomaster-jar "D:\tesis\EvoMasterDdbInsertionImprovements\core\target\evomaster.jar" --java "C:\Program Files\Amazon Corretto\jdk21.0.9_10\bin\java.exe" %*
exit /b %errorlevel%
