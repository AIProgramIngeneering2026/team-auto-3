"""Контракт docs/api/openapi.yaml совпадает с кодом: маршруты и методы.

Тела ошибок и их коды описаны в yaml и реализованы обработчиком
api/errors.py; здесь сверяется, что API не разошлся с контрактом
по маршрутам (чек-лист p4, пункт 1).
"""
import hashlib
from pathlib import Path

import yaml

from verdict.api.app import build_dispatcher, create_app
from verdict.job import Job
from verdict.source import seed_organizations
from verdict.storage import InMemoryStore

CONTRACT = Path(__file__).resolve().parent.parent / "docs" / "api" / "openapi.yaml"
EXPECTED_PATHS = {
    "reports",
    "reports/{report_id}",
    "reports/{report_id}/cancel",
    "organizations",
}


class _MemoryApiStore(InMemoryStore):
    """In-memory хранилище с API-методами SqlStore."""

    def organization_exists(self, organization_id: str) -> bool:
        return any(row["id"] == organization_id for row in seed_organizations())

    def key_info(self, key: str) -> tuple[str, str] | None:
        return self.get_key(key)

    def create_with_key(self, job: Job, key: str) -> str | None:
        digest = hashlib.sha256(job.organization_id.encode()).hexdigest()
        existing = self.get_key(key)
        if existing is not None:
            return existing[0]
        self.bind(key, job.id, digest)
        self.save(job)
        return None

    def reports_count(self, organization_id: str) -> int:
        return sum(
            1 for job in self._jobs.values()
            if job.organization_id == organization_id
        )

    def find_organizations(self, name: str | None, city: str | None, limit: int):
        rows = [
            row for row in seed_organizations()
            if (name is None or name.lower() in row["name"].lower())
            and (city is None or city.lower() in row["city"].lower())
        ]
        return rows[:limit]


def test_routes_match_contract():
    with CONTRACT.open(encoding="utf-8") as fh:
        contract = yaml.safe_load(fh)

    app = create_app(_MemoryApiStore(), dispatcher=build_dispatcher())
    schema = app.openapi()

    def routes(spec):
        return {
            (path.lstrip("/"), method.upper())
            for path, item in spec["paths"].items()
            for method in item
            if method in ("get", "post", "put", "patch", "delete")
        }

    contract_routes, app_routes = routes(contract), routes(schema)
    assert contract_routes == app_routes, f"разошлись: {contract_routes ^ app_routes}"
    assert {path for path, _ in contract_routes} == EXPECTED_PATHS
