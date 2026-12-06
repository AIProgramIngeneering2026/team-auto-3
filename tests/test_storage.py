"""Хранилище в памяти: гонка сохранения устаревшей копии отклоняется."""
import pytest

from verdict.errors import DomainError
from verdict.job import Job, JobStatus
from verdict.storage import InMemoryStore


def test_in_memory_store_when_roundtrip_then_job_kept():
    store = InMemoryStore()
    job = Job(organization_id="htl_0001")
    store.save(job)

    loaded = store.get(job.id)

    assert loaded is not None
    assert loaded.id == job.id
    assert loaded.status is JobStatus.CREATED


def test_in_memory_store_when_stale_copy_saved_then_rejected():
    store = InMemoryStore()
    job = Job(organization_id="htl_0001")
    store.save(job)

    fresh = store.get(job.id)
    fresh.cancel()
    store.save(fresh)

    stale = Job(organization_id="htl_0001", id=job.id)
    stale.status = JobStatus.CREATED
    with pytest.raises(DomainError):
        store.save(stale, expected_status=JobStatus.CREATED)
