import os
import sys
import tempfile

from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

# Tests can write to fetch.log, which would wipe out the log from the last real
# crawl, so run them somewhere else.
os.chdir(tempfile.mkdtemp())
