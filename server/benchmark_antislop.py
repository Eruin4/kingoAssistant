"""Offline microbenchmark: python3 server/benchmark_antislop.py."""
import platform
import statistics
import time

from antislop import Detector


def main():
    start = time.perf_counter()
    detector = Detector()
    print(f"Python {platform.python_version()} / {platform.machine()}")
    print(f"Cold detector construction: {(time.perf_counter() - start) * 1000:.3f} ms")
    replies = {
        "short_sloppy": "I took a deep breath, gazed into the abyss, and felt a sense of profound wonder.",
        "short_clean": "Buy milk today. The shop closes at six. Your task is ready for approval.",
        "korean": "오늘 오후 세 시에 회의 일정을 추가하도록 제안했습니다. 확인 후 승인해 주세요.",
        "longer_reply": ("The task is ready for approval. Check the date and time before you accept it. " * 7).strip(),
    }
    for name, reply in replies.items():
        samples = []
        for _ in range(10000):
            start = time.perf_counter_ns()
            detector.detect(reply)
            samples.append((time.perf_counter_ns() - start) / 1000)
        samples.sort()
        print(f"{name}: {len(reply)} chars, mean={statistics.mean(samples):.3f} us, "
              f"median={statistics.median(samples):.3f} us, p95={samples[9499]:.3f} us")


if __name__ == "__main__":
    main()
