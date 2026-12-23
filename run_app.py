"""Container entry point: runs the code from /data/code (installed by the panel's Update page) when it exists and
works, otherwise the code inside the image."""
import os
import runpy
import sys

CODE = os.path.join(os.environ.get("DATA_DIR", "/data"), "code")

if os.path.isfile(os.path.join(CODE, "app", "main.py")):
    sys.path.insert(0, CODE)
    try:
        import app.main  # noqa: F401  (does the updated code at least import?)
    except Exception as e:  # broken update: fall back to the code of the image
        print("Updated code does not start (%s) - using the original version" % e, flush=True)
        for m in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
            del sys.modules[m]
        sys.path.remove(CODE)
runpy.run_module("app.main", run_name="__main__")
