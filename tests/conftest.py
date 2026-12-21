import os
import sys
import tempfile

from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

# Importing myhttp opens fetch.log for writing, which would wipe out the log
# from the last real crawl, so run the tests somewhere else.
os.chdir(tempfile.mkdtemp())
