import argparse
from pathlib import Path
import subprocess
import sys
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from origin_control import OriginProcess


def main():
    parser = argparse.ArgumentParser(description="读取当前 Origin 工程的工作表。请先打开用于检查的工程。")
    parser.parse_args()
    active = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, check=True)
    if b'"origin64.exe"' not in active.stdout.lower() and b'"origin.exe"' not in active.stdout.lower():
        parser.exit(1, "Origin 未运行。请先打开用于检查的工程。\n")
    origin = OriginProcess()
    try:
        reply = origin.call({"action": "list"}, Event())
        if origin.pending or not reply.startswith("工作表有 "):
            parser.exit(1, reply + "\n")
        print(reply)
    finally:
        origin.close()


if __name__ == "__main__":
    main()
