"""Desktop control panel for the voice mentor (``civ-mentor gui`` / ``CivMentor.exe``).

- ``controller``: everything the panel can do (engine process, settings, mod,
  downloads, checks, tests), thread-safe, no UI code
- ``server``: a loopback HTTP server (token-protected JSON API and an event
  stream) that the page talks to
- ``app``: the window (pywebview + WebView2) and single-instance handling
- ``static``: the page itself (plain HTML, CSS and JavaScript, works offline)
"""
