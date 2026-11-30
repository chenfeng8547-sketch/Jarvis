import argparse
from io import BytesIO
from pathlib import Path
import sys
from time import perf_counter
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


def main():
    parser = argparse.ArgumentParser(description="用 Jarvis 本机播报引擎合成一段 WAV。")
    parser.add_argument("text")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mood", choices=("自然", "温和", "简洁"), default="自然")
    args = parser.parse_args()
    if not args.text.strip() or args.output.suffix.lower() != ".wav":
        parser.error("请输入非空文本和 .wav 输出路径")
    if args.output.exists():
        parser.error("输出文件已存在，请指定新文件名")

    from voice import speech_wav

    try:
        start = perf_counter()
        audio = speech_wav(args.text, args.mood)
        with wave.open(BytesIO(audio)) as wav:
            duration = wav.getnframes() / wav.getframerate()
        with args.output.open("xb") as out:
            out.write(audio)
    except (OSError, RuntimeError, ValueError, EOFError, wave.Error) as error:
        parser.exit(1, f"本机合成失败：{error}\n")
    print(f"合成耗时 {(perf_counter() - start) * 1000:.0f} 毫秒，音频 {duration:.2f} 秒")


if __name__ == "__main__":
    main()
