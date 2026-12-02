#!/bin/sh
cd "$(dirname "$0")"
python3 vgc_agg.py sync --days 30 && python3 vgc_agg.py report
