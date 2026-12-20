"""Entry point of CivMentor.exe: the control panel when double-clicked, any civ-mentor command otherwise."""

import multiprocessing
import sys

from civ_mcp.mentor.cli import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
