import argparse
import multiprocessing
import statistics
import time


def cpu_work(start, end):
    """Perform CPU-bound work using pure Python."""
    result = 0

    for i in range(start, end):
        result += (i % 97) ** 2

    return result


def run_benchmark(workers, total_work, repeats):
    chunk_size = total_work // workers
    ranges = [
        (i * chunk_size, (i + 1) * chunk_size)
        for i in range(workers)
    ]

    if total_work % workers:
        ranges[-1] = (
            ranges[-1][0],
            ranges[-1][1] + total_work % workers
        )

    timings = []

    for run in range(1, repeats + 1):
        start_time = time.perf_counter()

        with multiprocessing.Pool(processes=workers) as pool:
            results = pool.starmap(cpu_work, ranges)

        elapsed = time.perf_counter() - start_time

        assert len(results) == workers
        timings.append(elapsed)

        print(f"Run {run}: {elapsed:.3f} seconds")

    median_time = statistics.median(timings)

    print("\nBenchmark results")
    print("-----------------")
    print(f"Workers:       {workers}")
    print(f"Total work:    {total_work:,}")
    print(f"Median time:   {median_time:.3f} seconds")
    print(f"Throughput:    {total_work / median_time:,.0f} iterations/second")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--work", type=int, default=40_000_000)
    parser.add_argument("--repeats", type=int, default=3)

    args = parser.parse_args()

    run_benchmark(args.workers, args.work, args.repeats)
