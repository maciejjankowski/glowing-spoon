"""Lets the tool start without being installed: python -m recon ingest ..."""

import sys

from recon.main import main

sys.exit(main())
