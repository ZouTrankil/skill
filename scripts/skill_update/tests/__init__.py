"""Tests of skill-update. Run them from the repository root:

    python3 -m unittest discover -s scripts/skill_update/tests

Every test builds a throwaway world in a temporary directory (see harness.py)
and runs the launcher there. Nothing touches the real repository, the real
upstreams or the real installed skills.
"""

import sys

sys.dont_write_bytecode = True  # keep the repository free of __pycache__
