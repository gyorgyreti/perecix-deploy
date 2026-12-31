import unittest

from deploy import progress
from deploy.worker import counted


def run(parts, end, state="success", repo="perecix-safe"):
    step = {"state": state, "end": end, "progress_parts": parts}
    return {"repo": repo, "steps": {"mac": step}}


class ProgressTests(unittest.TestCase):
    def read(self, step, *lines, runs=()):
        progress.read(step, "\n".join(lines), runs, "perecix-safe")
        return step.get("progress")

    def test_first_run_has_no_percentage(self):
        step = {"step": "mac"}
        self.assertIsNone(self.read(step, "Compiling app"))
        self.assertEqual(step, {"step": "mac"})
        self.assertEqual(self.read(step, "PROGRESS tests 12"), {"done": 12})

    def test_percentage_from_last_success(self):
        old = [
            run({"tests": [900, 0]}, 1),
            run({"build": [1, 0], "tests": [39, 40]}, 5),
            run({"tests": [500, 0]}, 9, "failed"),
            run({"tests": [700, 0]}, 9, repo="perecix-notes"),
        ]
        step = {"step": "mac"}
        shown = self.read(step, "PROGRESS tests 10", runs=old)
        self.assertEqual(shown, {"done": 10, "total": 41, "percent": 24, "estimated": True})
        # Overlapping tails never move it back, and growth never reaches 100 %.
        shown = self.read(step, "PROGRESS tests 9", "PROGRESS build 1", runs=[])
        self.assertEqual(shown["done"], 11)
        shown = self.read(step, "PROGRESS tests 50")
        self.assertEqual(shown, {"done": 51, "total": 51, "percent": 99, "estimated": True})
        progress.clear(step)
        self.assertEqual(step, {"step": "mac"})

    def test_new_part_has_no_percentage(self):
        step = {"step": "mac"}
        old = [run({"build": [1, 0]}, 1)]
        shown = self.read(step, "PROGRESS build 1", "PROGRESS tests 18", runs=old)
        self.assertEqual(shown, {"done": 19})
        shown = self.read(step, "PROGRESS tests 18 60")
        self.assertEqual(
            shown, {"done": 19, "total": 61, "percent": 31, "estimated": True}
        )
        # Every total told by the run itself: exact.
        shown = self.read(step, "PROGRESS build 1 1")
        self.assertEqual(shown, {"done": 19, "total": 61, "percent": 31})

    def test_only_exact_marks(self):
        step = {"step": "mac"}
        for line in ("x PROGRESS a 1", "PROGRESS a b", "PROGRESS A 1", "PROGRESS a -1"):
            self.assertIsNone(self.read(step, line))
        self.read(step, *(f"PROGRESS p{n} 1" for n in range(50)))
        self.assertEqual(len(step["progress_parts"]), progress.PARTS)

    def test_github_steps(self):
        self.assertIsNone(progress.from_jobs([{"status": "queued"}]))
        jobs = [
            {"status": "success", "checks": [{"status": "success"}] * 2},
            {
                "status": "in_progress",
                "checks": [{"status": s} for s in ("failure", "in_progress", "queued")],
            },
            {"status": "skipped", "checks": [{"status": "success"}]},
        ]
        self.assertEqual(
            progress.from_jobs(jobs), {"done": 3, "total": 5, "percent": 60}
        )

    def test_fixed_commands(self):
        results = iter([None, None, {"state": "failed"}])
        call = counted(lambda *args: next(results))
        lines = []
        for _ in range(3):
            last = call([], None, {}, None, lines.append)
        self.assertEqual(lines, ["PROGRESS commands 1", "PROGRESS commands 2"])
        self.assertEqual(last, {"state": "failed"})


if __name__ == "__main__":
    unittest.main()
