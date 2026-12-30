"""No test of any suite in this repo may write to a real folder. pytest loads this file before a suite's own
conftest.py and before every test file; scripts/no_real_writes.py says what it refuses and what it cannot see."""

import os
import sys

_GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts")
sys.path.insert(0, _GUARD)
import no_real_writes  # noqa: E402

sys.path.remove(_GUARD)
no_real_writes.own_home()
