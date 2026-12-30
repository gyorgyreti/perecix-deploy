"""Exercise downstream Home stages with manually seeded synthetic runs."""

from deploy.engine import Engine


class FixtureEngine(Engine):
    def _eligible(self, run):
        return run["repo"] == "perecix-home"

    def _source_allowed(self, run):
        return self.source_api is not None
