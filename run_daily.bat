@echo off
cd /d "%~dp0"
python vgc_agg.py sync --days 30 && python vgc_agg.py report
