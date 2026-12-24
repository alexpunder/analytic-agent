"""Детерминированные этапы по неизменяемому набору."""

from src.validation.coverage import coverage


def execute(run, action):
    if not run.meta.get("sealed"):
        raise ValueError("Набор не зафиксирован")
    for key in run.meta["files"]:
        run.read(key)
    if action in ("analytics", "replay"):
        from src.validation.analytics import analytics

        print("analytics", run.result("analytics", analytics(run)))
    if action in ("forecast", "replay"):
        from src.validation.experiment import experiment

        print("coverage", run.result("coverage", coverage(run)))
        print("forecast", run.result("forecast", experiment(run)))
    if action in ("production", "replay"):
        from src.validation.production import production

        print("production", run.result("production", production(run)))
    if action in ("protocol", "replay"):
        from src.validation.protocol import markdown, protocol

        value = protocol(run)
        print("protocol", run.result("protocol", value))
        (run.folder / "protocol.md").write_text(markdown(run, value), encoding="utf-8")
