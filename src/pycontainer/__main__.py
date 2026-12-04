"""Support ``python -m pycontainer`` and ``uv run -m pycontainer``."""
import sys

from pycontainer.cli import main


if __name__ == "__main__":
    # argparse would otherwise report the program as "__main__.py".
    sys.argv[0] = "pycontainer"
    main()
