"""Sound devices: Windows' defaults, PortAudio restarts, lookup by (partial) name.

The mentor uses Windows' default microphone and speaker unless the settings
name a device. PortAudio reads the device list and the defaults only when
it starts, so a change in Windows' Sound settings (or a headset plugged in)
reaches it only through :func:`restart_portaudio`. Windows itself is asked
through Core Audio (:func:`default_endpoints`), cheap enough to poll.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import uuid
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# Held while PortAudio is restarted or used from several threads (the
# panel's tests, its device list and the checks run on different threads).
PORTAUDIO_LOCK = threading.RLock()
_started_with: tuple[str, str] | None = (
    None  # default_ids() when PortAudio last started
)


@dataclass(frozen=True)
class Endpoint:
    """A Windows audio device: its Core Audio id and the name Windows shows."""

    id: str = ""
    name: str = ""


# ---------------------------------------------------------------------------
# Windows Core Audio (IMMDeviceEnumerator) through ctypes
# ---------------------------------------------------------------------------

_CLSID_MMDEVICE_ENUMERATOR = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IID_IMMDEVICE_ENUMERATOR = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
_PKEY_DEVICE_FRIENDLY_NAME = ("{A45C254E-DF1C-4EFD-8020-67D146A850E0}", 14)
_E_RENDER, _E_CAPTURE = 0, 1
_E_CONSOLE = 0  # the role Windows' Sound settings call "default device"
_CLSCTX_ALL = 0x17
_COINIT_MULTITHREADED = 0
_STGM_READ = 0
_VT_LPWSTR = 31


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def parse(cls, text: str) -> _GUID:
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_ulong)]


class _PROPVARIANT(ctypes.Structure):
    # vt, three reserved words, then a union of 8 (32-bit) or 16 (64-bit) bytes
    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("reserved1", ctypes.c_ushort),
        ("reserved2", ctypes.c_ushort),
        ("reserved3", ctypes.c_ushort),
        ("value", ctypes.c_void_p),
        ("extra", ctypes.c_void_p),
    ]


def _method(obj: ctypes.c_void_p, index: int, *argtypes: Any) -> Any:
    """Entry ``index`` of a COM object's vtable, callable as ``fn(obj, *args)``."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)  # type: ignore[attr-defined]
    return prototype(vtable[index])


def _release(obj: ctypes.c_void_p) -> None:
    if obj.value:
        _method(obj, 2)(obj)  # IUnknown::Release


def _friendly_name(device: ctypes.c_void_p) -> str:
    store = ctypes.c_void_p()
    # IMMDevice::OpenPropertyStore
    hr = _method(device, 4, ctypes.c_ulong, ctypes.POINTER(ctypes.c_void_p))(
        device, _STGM_READ, ctypes.byref(store)
    )
    if hr < 0 or not store.value:
        return ""
    try:
        fmtid, pid = _PKEY_DEVICE_FRIENDLY_NAME
        key = _PROPERTYKEY(_GUID.parse(fmtid), pid)
        value = _PROPVARIANT()
        # IPropertyStore::GetValue
        hr = _method(
            store, 5, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)
        )(store, ctypes.byref(key), ctypes.byref(value))
        if hr < 0:
            return ""
        try:
            if value.vt == _VT_LPWSTR and value.value:
                return ctypes.wstring_at(value.value)
            return ""
        finally:
            ctypes.windll.ole32.PropVariantClear(ctypes.byref(value))  # type: ignore[attr-defined]
    finally:
        _release(store)


def _default_endpoint(
    enumerator: ctypes.c_void_p, flow: int, *, names: bool
) -> Endpoint:
    device = ctypes.c_void_p()
    # IMMDeviceEnumerator::GetDefaultAudioEndpoint
    hr = _method(
        enumerator, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
    )(enumerator, flow, _E_CONSOLE, ctypes.byref(device))
    if hr < 0 or not device.value:
        return Endpoint()  # E_NOTFOUND: no device of this kind
    try:
        text = ctypes.c_void_p()
        # IMMDevice::GetId
        hr = _method(device, 5, ctypes.POINTER(ctypes.c_void_p))(
            device, ctypes.byref(text)
        )
        device_id = ""
        if hr >= 0 and text.value:
            device_id = ctypes.wstring_at(text.value)
            ctypes.windll.ole32.CoTaskMemFree(text)  # type: ignore[attr-defined]
        return Endpoint(device_id, _friendly_name(device) if names else "")
    finally:
        _release(device)


def _query_windows(*, names: bool) -> dict[str, Endpoint]:
    ole32 = ctypes.windll.ole32  # type: ignore[attr-defined]
    # Balanced per call, so any thread may ask; a thread that is already in
    # another apartment gets RPC_E_CHANGED_MODE and simply keeps it.
    initialized = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED) >= 0
    try:
        enumerator = ctypes.c_void_p()
        clsid = _GUID.parse(_CLSID_MMDEVICE_ENUMERATOR)
        iid = _GUID.parse(_IID_IMMDEVICE_ENUMERATOR)
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid),
            None,
            _CLSCTX_ALL,
            ctypes.byref(iid),
            ctypes.byref(enumerator),
        )
        if hr < 0 or not enumerator.value:
            raise OSError(f"MMDeviceEnumerator: 0x{hr & 0xFFFFFFFF:08X}")
        try:
            return {
                "input": _default_endpoint(enumerator, _E_CAPTURE, names=names),
                "output": _default_endpoint(enumerator, _E_RENDER, names=names),
            }
        finally:
            _release(enumerator)
    finally:
        if initialized:
            ole32.CoUninitialize()


def default_endpoints(*, names: bool = True) -> dict[str, Endpoint] | None:
    """Windows' default recording ("input") and playback ("output") devices now.

    None where Windows cannot be asked; an empty :class:`Endpoint` when there
    is no device of that kind.
    """
    if sys.platform != "win32":
        return None
    try:
        return _query_windows(names=names)
    except Exception:
        log.debug("Core Audio query failed", exc_info=True)
        return None


def default_ids() -> tuple[str, str] | None:
    """(input id, output id) of Windows' default devices: cheap enough to poll."""
    found = default_endpoints(names=False)
    return None if found is None else (found["input"].id, found["output"].id)


# ---------------------------------------------------------------------------
# PortAudio
# ---------------------------------------------------------------------------


def restart_portaudio() -> None:
    """Restart PortAudio so that it reads the devices and Windows' defaults again.

    Close every stream of this process first.
    """
    global _started_with
    import sounddevice as sd

    seen = default_ids()
    with PORTAUDIO_LOCK:
        if getattr(sd, "_initialized", 1):  # 0 after a restart that failed half-way
            sd._terminate()
        sd._initialize()
        _started_with = seen


def sync_portaudio() -> bool:
    """Restart PortAudio if Windows' default devices changed since it last started.

    For code that opens short-lived streams (the panel's tests, the checks):
    call it while holding :data:`PORTAUDIO_LOCK`, with no stream open.
    Returns True if PortAudio was restarted.
    """
    global _started_with
    seen = default_ids()
    fresh = "sounddevice" not in sys.modules
    import sounddevice  # noqa: F401  (the first import starts PortAudio)

    if fresh or seen is None:
        _started_with = seen
        return False
    if seen == _started_with:
        return False
    restart_portaudio()
    return True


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


def pick_device(name: str, kind: str) -> tuple[int | None, str]:
    """(PortAudio index, note) for a device setting.

    An empty name means Windows' default (index None). A named device that
    is not there falls back to the default, and the note says so.
    """
    if not name:
        return None, ""
    try:
        return resolve_device(name, kind), ""
    except ValueError:
        label = "麦克风" if kind == "input" else "扬声器"
        return None, f"设置里的{label}“{name}”找不到，改用系统默认设备"


def device_name(index: int | None, kind: str) -> str:
    """The name of a PortAudio device; for None, the name of Windows' default."""
    if index is None:
        found = default_endpoints()
        if found and found[kind].name:
            return found[kind].name
    try:
        import sounddevice as sd

        info = (
            sd.query_devices(index)
            if index is not None
            else sd.query_devices(kind=kind)
        )
        return str(info.get("name", ""))
    except Exception:
        return ""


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
