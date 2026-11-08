#!/bin/bash
# Double-click this file in Finder to start the autocut service for the Premiere panel.
# Equivalent to: cd <this folder> && .venv/bin/python -m autocut serve
cd "$(dirname "$0")"
.venv/bin/python -m autocut serve
echo
read -p "Press Return to close this window..."
