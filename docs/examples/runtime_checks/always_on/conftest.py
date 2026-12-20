import os

# Check every Custodes contract while the tests run. This must happen before the
# modules with contracts are imported, so it is at the top of conftest.py.
os.environ.setdefault("CUSTODES_RUNTIME_CHECK", "1")
