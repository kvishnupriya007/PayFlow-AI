#!/bin/sh
cd "$(dirname "$0")" || exit 1
python3 -m pip install -q -r requirements.txt
(sleep 2; open http://127.0.0.1:8000 2>/dev/null || xdg-open http://127.0.0.1:8000 2>/dev/null) &
python3 app.py
