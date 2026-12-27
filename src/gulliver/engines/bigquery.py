"""Google BigQuery via google-cloud-bigquery.

Connection params:
  project            GCP project that runs (and pays for) the queries
  location           e.g. "EU" or "US" (optional)
  dataset            default dataset for `inspect` without a table (optional)
  price_per_tib_usd  on-demand price per TiB scanned (default 6.25)

Credentials: Google Application Default Credentials (gcloud auth application-default login,
or GOOGLE_APPLICATION_CREDENTIALS). Nothing is stored by Gulliver.
"""

from __future__ import annotations

import re
import time
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from ..config import Connection
from ..identifiers import parse_table_ref
from .base import EXACT, LOWER_BOUND, UNKNOWN, UPPER_BOUND, Engine, EngineError, Estimate, ExecResult, MissingDriver, TableInfo

TIB = 1024**4
MIN_BILLED_PER_TABLE = 10 * 1024**2  # BigQuery bills at least 10 MiB per referenced table


class BigQueryEngine(Engine):
    name = "bigquery"
    dialect = "bigquery"
    billed = True

    def __init__(self, connection: Connection, read_only: bool = True, _client: Any = None):
        super().__init__(connection, read_only)
        self._job: Any = None            # the job that runs now
        self._stop = False               # cancelled before the job had an id
        self.price_per_tib = float(self.params.get("price_per_tib_usd", 6.25))
        if _client is not None:
            self.client = _client
            self._bq = None
            return
        try:
            from google.cloud import bigquery
        except ImportError as exc:
            raise MissingDriver("BigQuery needs google-cloud-bigquery: pip install 'gulliver-mcp[bigquery]'") from exc
        self._bq = bigquery
        try:
            self.client = bigquery.Client(project=self.params.get("project"), location=self.params.get("location"))
        except Exception as exc:
            raise EngineError(f"Could not create a BigQuery client: {str(exc).splitlines()[0]}") from exc

    def _job_config(self, **kwargs: Any) -> Any:
        if self._bq is None:  # tests: plain dict stands in for QueryJobConfig
            return dict(kwargs)
        return self._bq.QueryJobConfig(**kwargs)

    # -- metadata ------------------------------------------------------------------
    def _info(self, table: Any, ref: str) -> TableInfo:
        part = None
        tp = getattr(table, "time_partitioning", None)
        if tp is not None:
            part = getattr(tp, "field", None) or "_PARTITIONTIME"
        rp = getattr(table, "range_partitioning", None)
        if rp is not None and getattr(rp, "field", None):
            part = rp.field
        clustering = getattr(table, "clustering_fields", None)
        info = TableInfo(
            name=ref,
            rows=getattr(table, "num_rows", None),
            bytes=getattr(table, "num_bytes", None),
            columns=[{"name": f.name, "type": f.field_type} for f in (getattr(table, "schema", None) or [])],
            partitioned_by=part,
            clustered_by=", ".join(clustering) if clustering else None,
            kind=str(getattr(table, "table_type", "TABLE")).lower(),
        )
        if getattr(table, "require_partition_filter", False):
            info.notes.append("BigQuery requires a partition filter on this table")
        return info

    def list_tables(self, limit: int = 50) -> list[TableInfo]:
        dataset = self.params.get("dataset")
        if not dataset:
            raise EngineError("Set 'dataset' on the BigQuery connection, or inspect one table by name.")
        try:
            items = list(self.client.list_tables(dataset, max_results=500))
            tables = [self._info(self.client.get_table(item.reference), f"{item.dataset_id}.{item.table_id}")
                      for item in items[: max(limit, 1) * 2]]
        except Exception as exc:
            raise EngineError(str(exc).splitlines()[0]) from exc
        tables.sort(key=lambda t: t.bytes or 0, reverse=True)
        return tables[:limit]

    def table_info(self, ref: str) -> TableInfo | None:
        parsed = parse_table_ref(ref, "bigquery")
        if parsed is None or parsed.is_function:
            return None
        clean = ".".join(p for p in parsed.parts() if p)   # project.dataset.table, without the backticks
        try:
            table = self.client.get_table(clean)
        except Exception:
            return None
        return self._info(table, ref)

    # -- estimation ----------------------------------------------------------------
    def estimate(self, sql: str) -> Estimate:
        try:
            job = self.client.query(sql, job_config=self._job_config(dry_run=True, use_query_cache=False))
        except Exception as exc:
            raise EngineError(_bq_error(exc)) from exc
        processed = int(getattr(job, "total_bytes_processed", 0) or 0)
        referenced = len(getattr(job, "referenced_tables", None) or [])
        billed = max(processed, MIN_BILLED_PER_TABLE * referenced) if referenced else processed
        notes = [f"on-demand price {self.price_per_tib} USD/TiB; with capacity (slot) pricing the money cost differs"]
        if billed != processed:
            notes.append("BigQuery bills at least 10 MiB per referenced table")
        accuracy, why = self._dry_run_accuracy(job)
        if why:
            notes.append(why)
        return Estimate(bytes=processed, rows=None, cost_usd=self.cost_for(billed, None), accuracy=accuracy,
                        source="bigquery dry run", notes=notes)

    def _dry_run_accuracy(self, job: Any) -> tuple[str, str | None]:
        """How far to trust the bytes of a dry run. BigQuery says so itself (totalBytesProcessedAccuracy); on
        clustered tables it only knows which blocks it can skip while it runs, so the bytes are an upper bound.
        When the answer has no such field, look at the tables: `exact` needs all of them to be plain and
        unclustered."""
        stats = (getattr(job, "_properties", None) or {}).get("statistics") or {}
        said = str((stats.get("query") or {}).get("totalBytesProcessedAccuracy") or "").upper()
        if said == "PRECISE":
            return EXACT, None
        if said == "UPPER_BOUND":
            return UPPER_BOUND, "BigQuery reports these bytes as an upper bound (clustered tables): the run can cost less"
        if said == "LOWER_BOUND":
            return LOWER_BOUND, ("BigQuery reports these bytes as a lower bound: the run can cost more, up to the "
                                 "maximum_bytes_billed cap of your budget")
        if said:
            return UNKNOWN, "BigQuery does not say how accurate these bytes are"
        clustered, unsure = [], False
        for ref in getattr(job, "referenced_tables", None) or []:
            try:
                table = self.client.get_table(ref)
            except Exception:
                unsure = True
                continue
            if getattr(table, "clustering_fields", None):
                clustered.append(str(getattr(ref, "table_id", ref)))
            elif str(getattr(table, "table_type", None) or "TABLE").upper() != "TABLE":
                unsure = True
        if clustered:
            return UPPER_BOUND, f"clustered ({', '.join(clustered)}): the run can skip blocks and cost less"
        if unsure:
            return UNKNOWN, "BigQuery did not say how accurate these bytes are, and not every table could be checked"
        return EXACT, None

    def cost_for(self, bytes_processed: int | None, runtime_s: float | None) -> float | None:
        if bytes_processed is None:
            return None
        return bytes_processed / TIB * self.price_per_tib

    def max_bytes_for_cost(self, usd: float) -> int | None:
        return int(usd / self.price_per_tib * TIB)

    # -- execution -----------------------------------------------------------------
    def interrupt(self) -> str:
        """jobs.cancel, then wait for the job to be DONE. BigQuery may bill a cancelled job up to its full cost."""
        self._stop = True
        job = self._job
        return "nothing_running" if job is None else self._cancel(job)

    @staticmethod
    def _cancel(job: Any) -> str:
        job.cancel()
        for _ in range(50):
            job.reload()
            if str(getattr(job, "state", "")).upper() == "DONE":
                return "stopped"
            time.sleep(0.2)
        return "unknown"

    def execute(self, sql: str, preview_rows: int, timeout_s: float | None = None,
                max_bytes_billed: int | None = None) -> ExecResult:
        cfg: dict[str, Any] = {"use_query_cache": False}
        if max_bytes_billed:
            cfg["maximum_bytes_billed"] = int(max(max_bytes_billed, MIN_BILLED_PER_TABLE))
        if timeout_s:      # without it a job runs on after the client has given up waiting
            cfg["job_timeout_ms"] = int(timeout_s * 1000)
        if self.tags:  # job labels show up in INFORMATION_SCHEMA.JOBS and the billing export
            cfg["labels"] = job_labels(self.tags)
        start = time.perf_counter()
        try:
            self._stop = False
            job = self._job = self.client.query(sql, job_config=self._job_config(**cfg))
            if self._stop:
                self._cancel(job)
                raise EngineError("Cancelled before the query started.")
            try:
                result = job.result(timeout=timeout_s, page_size=10_000)
            except FutureTimeout as exc:
                raise EngineError(f"Stopped after {timeout_s:.0f}s (time limit). The job in BigQuery: "
                                  f"{self._cancel(job)}.") from exc
            columns = [f.name for f in (getattr(result, "schema", None) or [])]
            preview: list[dict[str, Any]] = []
            total = 0
            for row in result:
                if len(preview) < preview_rows:
                    values = list(row.values()) if hasattr(row, "values") else list(row)
                    preview.append({c: _jsonable(v) for c, v in zip(columns, values, strict=False)})
                total += 1
        except EngineError:
            raise
        except Exception as exc:
            raise EngineError(_bq_error(exc)) from exc
        finally:
            self._job = None
        billed = getattr(job, "total_bytes_billed", None)
        processed = getattr(job, "total_bytes_processed", None)
        return ExecResult(columns=columns, preview=preview, rows=total, elapsed_s=time.perf_counter() - start,
                          bytes_processed=int(processed) if processed is not None else None,
                          cost_usd=self.cost_for(int(billed), None) if billed is not None else None,
                          truncated=total > len(preview))

    def data_version(self, tables: list[str]) -> str | None:
        """lastModifiedTime + rows + bytes of each base table. None for views, external tables, wildcard
        tables and tables with a streaming buffer (streamed rows do not move lastModifiedTime reliably)."""
        if not tables:
            return None
        parts = []
        for ref in tables:
            try:
                table = self.client.get_table(ref.strip("`"))
            except Exception:
                return None
            kind = str(getattr(table, "table_type", "TABLE") or "TABLE").upper()
            modified = getattr(table, "modified", None)
            if kind != "TABLE" or modified is None or getattr(table, "streaming_buffer", None) is not None:
                return None
            parts.append(f"{ref}:{modified}:{getattr(table, 'num_rows', None)}:{getattr(table, 'num_bytes', None)}")
        return "bigquery:" + "|".join(parts)

    def baseline_latency(self, tries: int = 1) -> float:
        return super().baseline_latency(tries=1)

    def supported_methods(self) -> tuple[str, ...]:
        return ("system",)

    text_type = "STRING"

    def md5_int(self, text_expr: str) -> str:
        return f"CAST(CONCAT('0x', SUBSTR(TO_HEX(MD5({text_expr})), 1, 7)) AS INT64)"
    def regexp_matches(self, expr: str, pattern: str) -> str:
        """SQL predicate: true when expr contains a match for the dialect regex."""
        return f"REGEXP_CONTAINS({expr}, {pattern})"


    def query_columns(self, sql: str) -> list[str]:
        try:
            job = self.client.query(sql, job_config=self._job_config(dry_run=True, use_query_cache=False))
        except Exception as exc:
            raise EngineError(_bq_error(exc)) from exc
        return [f.name for f in (getattr(job, "schema", None) or [])]

    def sample_clause(self, fraction: float, seed: int, method: str) -> str:
        from ..sampling import percent_text

        return f"TABLESAMPLE SYSTEM ({percent_text(fraction)} PERCENT)"


def job_labels(tags: dict[str, str]) -> dict[str, str]:
    """BigQuery label rules: lowercase letters, digits, '_' and '-', at most 63 characters."""
    def norm(text: str) -> str:
        return re.sub(r"[^a-z0-9_-]+", "-", str(text).lower()).strip("-")[:63]

    labels = {"gulliver": norm(tags.get("kind") or "query")}
    for key in ("agent", "session", "task", "receipt"):
        if tags.get(key):
            labels[f"gulliver_{key}"] = norm(tags[key])
    return labels


def _bq_error(exc: Exception) -> str:
    message = getattr(exc, "message", None) or str(exc)
    text = str(message).splitlines()[0]
    if "bytes billed" in text.lower() and "limit" in text.lower():
        return "Stopped by BigQuery: the query would bill more bytes than the budget allows. " + text
    return text


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)
