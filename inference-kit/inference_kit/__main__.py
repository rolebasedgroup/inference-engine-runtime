"""``python -m inference_kit`` — the interpreter-stable entry point.

Console-script shebangs point at the interpreter that installed them, which
breaks when the package is staged with ``pip install -t`` and mounted into a
different Python environment; ``python -m`` always runs the caller's own
interpreter.
"""

from inference_kit.cli import main

if __name__ == "__main__":
    main()
