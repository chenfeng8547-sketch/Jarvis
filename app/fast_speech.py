import base64
import json
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path
import subprocess


class FastSpeech:
    def __init__(self):
        self.process = None

    def start(self):
        if self.process is None or self.process.poll() is not None:
            self.process = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-File", str((RESOURCE_ROOT / "assets") / "fast_speech.ps1")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW,
            )

    def wav(self, text, mood):
        self.start()
        request = {"text": text, "rate": {"温和": -1, "简洁": 2}.get(mood, 1)}
        self.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("Windows speech process exited")
        return base64.b64decode(line, validate=False)

    def close(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
