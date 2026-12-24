import asyncio

from scripts.desktop_cases import synthetic
from src.agent.runtime import create_runtime
from src.chat.actions import archive
from src.chat.summaries import summary_cards
from src.reports.owners.coverage import coverage_notice, section_status
from src.reports.owners.hybrid import working_report_service


def test_quality_is_derived_and_old_snapshot_is_not_changed():
    async def run():
        with synthetic(fixed=True):
            app = create_runtime().settings
            store = archive(app)
            service = working_report_service(app, store)
            run = await service.resolve_owner_report(summary_cards()[0].request)
            report = await store.get(run.id)
            assert report.data_status == "partial"
            assert "14.12.2026" in coverage_notice(report)
            assert all(section_status(s) == s.data_status for s in report.sections)
            assert (await store.get(run.id)) == report

    asyncio.run(run())
