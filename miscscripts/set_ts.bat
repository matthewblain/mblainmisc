@echo off
REM Set a timestamp env var, useful for within filenames.
REM E.g. 
REM  call set_ts.bat && uv run script --outputX x-%TS%.txt --outputY y-%TS%.csv
set TS=%time: =0%
set TS=%date:~10,4%%date:~4,2%%date:~7,2%T%TS:~0,2%%TS:~3,2%%TS:~6,2%
