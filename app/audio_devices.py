"""Select desktop audio endpoints from the active Windows devices."""
import re
import sys


def endpoint_kind(device, direction):
    label = device.description()
    family = label.partition(" (")[2].rstrip(")") or label
    form, bus = None, ""
    endpoint = re.search(rb"\{[0-9a-fA-F-]{36}\}$", bytes(device.id()))
    if sys.platform == "win32" and endpoint:
        import winreg

        root = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                f"{root}\\{direction}\\{endpoint[0].decode()}\\Properties") as key:
                form = winreg.QueryValueEx(key, "{1da5d803-d492-4edd-8c23-e0c0ffee7f0e},0")[0]
                bus = winreg.QueryValueEx(key, "{a45c254e-df1c-4efd-8020-67d146a850e0},24")[0]
        except OSError:
            pass
    # Windows EndpointFormFactor 的 Headphones / Headset，以及部分驱动的友好名称。
    headset = form in {3, 5} or bool(re.search(r"耳[机麥麦]|headphones?|headset|hands[- ]?free", label, re.I))
    internal = bus in {"HDAUDIO", "INTELAUDIO", "ACPI"} and form in {1, 4, None}
    family = re.sub(r"\s+(?:hands[- ]?free(?: ag audio)?|stereo)$", "", family, flags=re.I)
    return headset, internal, family.casefold()


def preferred_audio_devices(inputs, outputs, default_input, default_output):
    captures = [(d, *endpoint_kind(d, "Capture")) for d in inputs]
    renders = [(d, *endpoint_kind(d, "Render")) for d in outputs]
    headsets = [row for row in renders if row[1]]
    speakers = [row for row in renders if row[2] and not row[1]]
    candidates = headsets or speakers
    selected = next((row for row in candidates if row[0].id() == default_output.id()),
                    candidates[0] if candidates else None)
    if selected and selected[1]:
        paired = [row[0] for row in captures if row[1] and row[3] == selected[3]]
        if paired:
            mic = next((d for d in paired if d.id() == default_input.id()), paired[0])
            return mic, selected[0]
    built_in = [row[0] for row in captures if row[2] and not row[1]]
    mic = next((d for d in built_in if d.id() == default_input.id()), built_in[0] if built_in else default_input)
    return mic, selected[0] if selected else default_output
