"""Operator command line.

Small on purpose. The control plane for CROS is Telegram (SPEC 4) and the
approval queue is M5's; what lives here is what an operator needs *before* those
exist - a way to run a decision and read the answer without a broker, a worker
or a browser.

Every command is run as ``python -m cros.cli.<name>``. There is no
``[project.scripts]`` entry point, because adding one would mean a packaging
surface to maintain for a convenience that ``python -m`` already provides.
"""
