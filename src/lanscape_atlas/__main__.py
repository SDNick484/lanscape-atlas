"""``python -m lanscape_atlas``: the same commands as the ``lanscape-atlas`` script.

The init script starts the service this way (``venv/bin/python -m lanscape_atlas serve``)
because a console script's first line records the interpreter's build-time path, and a
release that ha-deploy builds in one directory runs from another (``/opt/lanscape-atlas/
current``).
"""

import sys

from lanscape_atlas.cli import main

sys.exit(main())
