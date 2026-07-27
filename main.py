"""Entry point for iCloud Mover."""

import sys

if sys.platform != "win32":
    raise SystemExit("iCloud Mover targets Windows (it uses the Cloud Files API).")

from icloud_mover.gui import main

if __name__ == "__main__":
    main()
