"""HTTP surface.

M0 exposes health and readiness only. There is no public API for campaigns,
clips or publication: the control plane is Telegram (SPEC 4), and adding a
second, unauthenticated way to command the system would be a second way to
bypass the human gates.
"""
