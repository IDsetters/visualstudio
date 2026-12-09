@echo off
REM Launch Chrome with remote debugging enabled for Midjourney automation
REM Run this FIRST, then run the Midjourney script with --use-cdp

set CHROME_PATH="C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist %CHROME_PATH% set CHROME_PATH="C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"

echo Starting Chrome with remote debugging on port 9222...
echo Please log into Midjourney at https://www.midjourney.com in the opened window
echo Keep this window open while running the generation script!

%CHROME_PATH% --remote-debugging-port=9222 --user-data-dir="E:\IDstudio\OpenMontage\browser_profiles\midjourney_cdp" https://www.midjourney.com

pause