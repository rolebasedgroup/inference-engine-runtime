"""Engine plugin entry points.

Each module here is the target of one setuptools entry point and is loaded
by the engine itself (see reference/sglang-plugin.md). A plugin module must
never import the engine that loads it.
"""
