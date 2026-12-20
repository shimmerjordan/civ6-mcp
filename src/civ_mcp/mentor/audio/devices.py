"""Sound device lookup by (partial) name."""

from __future__ import annotations

from typing import Any


def resolve_device(name: str, kind: str) -> int | None:
    """Return the PortAudio device index whose name contains ``name``.

    ``kind`` is ``"input"`` or ``"output"``. An empty name means the system
    default (``None``). Raises ``ValueError`` when nothing matches.
    """
    if not name:
        return None
    import sounddevice as sd

    wanted = name.lower()
    channels_key = "max_input_channels" if kind == "input" else "max_output_channels"
    matches: list[tuple[int, dict[str, Any]]] = [
        (i, d)
        for i, d in enumerate(sd.query_devices())
        if d.get(channels_key, 0) > 0 and wanted in str(d.get("name", "")).lower()
    ]
    if not matches:
        raise ValueError(f"No {kind} device matching {name!r}")
    # Prefer the MME entry (index order), which resamples for us.
    return matches[0][0]


def list_devices() -> list[dict[str, Any]]:
    import sounddevice as sd

    hostapis = sd.query_hostapis()
    out = []
    for i, d in enumerate(sd.query_devices()):
        out.append(
            {
                "index": i,
                "name": d.get("name"),
                "hostapi": hostapis[d["hostapi"]]["name"] if "hostapi" in d else "",
                "inputs": d.get("max_input_channels", 0),
                "outputs": d.get("max_output_channels", 0),
                "default_samplerate": d.get("default_samplerate"),
            }
        )
    return out
