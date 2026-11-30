import argparse
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


def main():
    parser = argparse.ArgumentParser(description="用 Jarvis 本机模型转写一段音频。")
    parser.add_argument("wav", type=Path)
    args = parser.parse_args()

    import soundfile
    from voice import recognize_utterance

    try:
        samples, rate = soundfile.read(args.wav, dtype="float32", always_2d=True)
        if not len(samples):
            raise ValueError("音频为空")
        start = perf_counter()
        text = recognize_utterance(samples.mean(axis=1), rate)
        if not text:
            raise ValueError("没有识别到文字")
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"本机转写失败：{error}\n")
    print(f"转写 {len(samples) / rate:.2f} 秒音频耗时 {(perf_counter() - start) * 1000:.0f} 毫秒")
    print(text)


if __name__ == "__main__":
    main()
