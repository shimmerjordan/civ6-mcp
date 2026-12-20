"""Real-time voice mentor for Civilization VI (``civ-mentor``).

Layers:

- ``audio``: push-to-talk hotkey, microphone with pre-roll, interruptible player
- ``stt`` / ``tts``: speech recognition and synthesis engines with fallbacks
- ``llm``: streaming chat backends (OpenAI, OpenAI-compatible, Qoder CN CLI,
  Antigravity CLI) behind per-role fallback chains
- ``game``: incremental log tailing, the multiplayer turn clock, the observer
  mod protocol, screen capture and the briefing that feeds the model
- ``brain``: prompts, conversation memory and the orchestrator that turns a
  key press into a spoken answer
- ``hud``: click-through subtitle overlay
- ``engine`` / ``gui``: the mentor as a child process of a desktop control
  panel (``CivMentor.exe`` or ``civ-mentor gui``)

See ``docs/voice-mentor-plan.md`` for the design.
"""

__version__ = "0.2.0"
