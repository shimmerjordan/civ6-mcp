"""The agy advisor inside the control panel.

Antigravity's ``agy`` CLI runs in the panel's terminal and reads the game through
the civ6-mcp server (registered with ``agy mcp add``). This package holds what
the panel needs for it: the agy commands, the terminal session, and the local
data it keeps (match archives, conversation notes, storage).
"""
