#!/bin/zsh
cd -- "${0:A:h}" || exit 1
exec /opt/homebrew/opt/python@3.14/bin/python3.14 -B register_format_bots.py
