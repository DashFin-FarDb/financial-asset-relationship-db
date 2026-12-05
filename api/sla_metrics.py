"""Private SLA report metrics, isolated from the general metrics registry."""

from datetime import datetime

from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import GaugeMetricFamily

from .sla_models import SLAInventory, report_summary
from .sla_store import read_report


class SLAReportCollector:
    """Export validated owner reports without leaking them into public metrics."""

    def __init__(self, inventory: SLAInventory, directory: str, now: datetime) -> None:
        """Bind one scrape to one enrollment snapshot and clock."""
        self.inventory = inventory
        self.directory = directory
        self.now = now

    def collect(self):
        """Represent invalid/missing reports as incomplete, never compliant."""
        inventory_count = GaugeMetricFamily(
            "fardb_sla_inventory_expected_reports", "Enrolled report windows", labels=["deployment"]
        )
        inventory_count.add_metric([self.inventory.deployment], len(self.inventory.windows))
        yield inventory_count
        families = self._families()
        for window in self.inventory.windows:
            labels = [window.tenant, window.month, self.inventory.deployment]
            families["report_expected"].add_metric(labels, 1)
            try:
                report = read_report(self.directory, self.inventory, window)
                summary = report_summary(report, window, self.now)
            except (OSError, ValueError, OverflowError):
                families["report_complete"].add_metric(labels, 0)
                continue
            families["report_complete"].add_metric(labels, int(summary["coverage_complete"]))
            self._observations(families, labels, summary)
        yield from families.values()

    @staticmethod
    def _families() -> dict[str, GaugeMetricFamily]:
        """Define only the approved tenant/window numeric series."""
        return {
            name: GaugeMetricFamily("fardb_sla_" + name, description, labels=["tenant", "month", "deployment"])
            for name, description in (
                ("report_expected", "Expected enrolled report"),
                ("report_complete", "Complete coverage through observation cutoff"),
                ("availability_percent", "Eligible-minute availability percentage"),
                ("latency_p95_seconds", "Eligible standard-query p95 seconds"),
                ("latency_p99_seconds", "Eligible standard-query p99 seconds"),
            )
        }

    @staticmethod
    def _observations(families: dict, labels: list[str], summary: dict) -> None:
        """Omit unknown numeric values instead of emitting zero or NaN."""
        for name in ("availability_percent", "latency_p95_seconds", "latency_p99_seconds"):
            if summary[name] is not None:
                families[name].add_metric(labels, summary[name])


def render_sla_metrics(inventory: SLAInventory, directory: str, now: datetime) -> bytes:
    """Render a per-request registry that cannot contaminate public exports."""
    registry = CollectorRegistry(auto_describe=False)
    registry.register(SLAReportCollector(inventory, directory, now))
    return generate_latest(registry)
