from datetime import timedelta
from functools import lru_cache

from api.material_queue import app, BACKFILL, PROCESS, RECOVER, RECOVERY_INTERVAL

from .material_processor import MaterialWorker
from .source_index_backfill import backfill_source_indexes
from .source_material_ingestion import document_specification


@lru_cache(maxsize=1)
def worker():
    return MaterialWorker()


@app.task(name=PROCESS, acks_late=True, reject_on_worker_lost=True)
def process_material(identity):
    worker().process_one(identity)


@app.task(name=RECOVER)
def recover_material():
    # Only sweep work old enough to have missed its normal broker delivery.
    worker().recover_one(timedelta(seconds=2 * RECOVERY_INTERVAL))


@app.task(name=BACKFILL, bind=True)
def backfill_sources(self):
    digest = worker().digest
    specification = document_specification()
    if specification is None or specification.pk != digest:
        return
    self.scan_after = backfill_source_indexes(specification, getattr(self, "scan_after", ""))
