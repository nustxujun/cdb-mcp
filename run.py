"""
Launcher for cdb_mcp without requiring `pip install`.
Adds the local src/ directory to sys.path so `python run.py` works anywhere.
"""
import os
import sys

# Ensure src/ is importable
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from cdb_mcp.__main__ import main

if __name__ == "__main__":
    main()
