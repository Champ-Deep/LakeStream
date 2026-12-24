"""Bulk CSV upload service — parse, validate, deduplicate, and enqueue domains.

Responsible only for CSV handling and staggered job creation.
The actual scraping is handled by the existing process_scrape_job pipeline.
"""

import csv
import io
import re
from dataclasses import dataclass, field
from uuid import UUID

import structlog

log = structlog.get_logger()

MAX_URLS_PER_UPLOAD = 100
MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB
STAGGER_DELAY_SECONDS = 30  # seconds between each job start


@dataclass
class ParsedURL:
    raw: str
    domain: str
    valid: bool
    skip_reason: str = ""


@dataclass
class BulkParseResult:
    valid: list[ParsedURL] = field(default_factory=list)
    invalid: list[ParsedURL] = field(default_factory=list)
    duplicates_in_file: int = 0
    already_queued: list[str] = field(default_factory=list)
    error: str = ""


def _normalize_domain(raw: str) -> str:
    """Extract a clean domain from user input (URL, domain, or garbage)."""
    raw = raw.strip().strip('"').strip("'")
    if not raw:
        return ""

    # Remove protocol
    raw = re.sub(r"^https?://", "", raw)
    # Remove trailing slash and path
    domain = raw.split("/")[0].strip()
    # Remove www. prefix for dedup (but keep it for the actual scrape)
    return domain


def _is_valid_domain(domain: str) -> bool:
    """Basic domain validation."""
    if not domain or len(domain) < 3:
        return False
    if "." not in domain:
        return False
    if " " in domain:
        return False
    # Must have at least one letter
    if not re.search(r"[a-zA-Z]", domain):
        return False
    return True


def parse_bulk_csv(file_content: bytes, filename: str = "") -> BulkParseResult:
    """Parse a CSV file and extract valid domains.

    Handles:
    - Single column CSV (just URLs)
    - Multi-column CSV (looks for 'url', 'domain', 'website' column)
    - With or without header row
    - Deduplication within the file
    """
    result = BulkParseResult()

    if len(file_content) > MAX_FILE_SIZE_BYTES:
        result.error = f"File too large ({len(file_content) // 1024}KB). Maximum is {MAX_FILE_SIZE_BYTES // 1024}KB."
        return result

    try:
        text = file_content.decode("utf-8-sig")  # Handle BOM
    except UnicodeDecodeError:
        try:
            text = file_content.decode("latin-1")
        except Exception:
            result.error = "Could not decode file. Please use UTF-8 encoding."
            return result

    if not text.strip():
        result.error = "File is empty."
        return result

    # Parse CSV
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)

    if not rows:
        result.error = "No rows found in CSV."
        return result

    # Detect which column has the URLs
    url_col_idx = 0
    header = rows[0]
    has_header = False

    # Check if first row looks like a header
    url_header_names = {"url", "domain", "website", "site", "link", "urls", "domains"}
    for i, cell in enumerate(header):
        if cell.strip().lower() in url_header_names:
            url_col_idx = i
            has_header = True
            break

    # If no header detected but first row doesn't look like a domain, assume header
    if not has_header and header:
        first_val = _normalize_domain(header[url_col_idx] if url_col_idx < len(header) else "")
        if not _is_valid_domain(first_val):
            has_header = True

    data_rows = rows[1:] if has_header else rows

    # Extract and validate domains
    seen_domains: set[str] = set()

    for row in data_rows:
        if not row or url_col_idx >= len(row):
            continue

        raw = row[url_col_idx].strip()
        if not raw:
            continue

        domain = _normalize_domain(raw)

        if not _is_valid_domain(domain):
            result.invalid.append(ParsedURL(raw=raw, domain=domain, valid=False, skip_reason="Invalid domain"))
            continue

        # Dedup within file (case-insensitive)
        domain_lower = domain.lower().removeprefix("www.")
        if domain_lower in seen_domains:
            result.duplicates_in_file += 1
            continue
        seen_domains.add(domain_lower)

        result.valid.append(ParsedURL(raw=raw, domain=domain, valid=True))

    # Enforce max URLs limit
    if len(result.valid) > MAX_URLS_PER_UPLOAD:
        excess = len(result.valid) - MAX_URLS_PER_UPLOAD
        result.valid = result.valid[:MAX_URLS_PER_UPLOAD]
        result.error = f"CSV contained {len(result.valid) + excess} valid URLs. Trimmed to {MAX_URLS_PER_UPLOAD} (max per upload)."

    return result


def _normalize_url(raw: str) -> str:
    """Clean user input into a fetchable URL, preserving any path or query.

    Unlike `_normalize_domain` this keeps the path, because Tech Detect can
    legitimately be pointed at a specific page rather than a site root.
    """
    value = raw.strip().strip('"').strip("'")
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        return value
    if "://" in value:
        return ""
    return f"https://{value}"


def _url_dedup_key(url: str) -> str:
    value = url.lower()
    for scheme in ("https://", "http://"):
        value = value.removeprefix(scheme)
    value = value.removeprefix("www.")
    return value.rstrip("/")


def _url_host(url: str) -> str:
    host = url
    for scheme in ("https://", "http://"):
        host = host.removeprefix(scheme)
    return host.split("/")[0].split("?")[0].split(":")[0]


def parse_url_csv(file_content: bytes, filename: str = "") -> BulkParseResult:
    """Parse a CSV of URLs for Tech Detect, preserving full paths.

    Same size/limit/column-sniffing behaviour as `parse_bulk_csv`, but keeps
    `example.com/pricing` intact instead of collapsing it to `example.com`, and
    dedupes on the whole URL so several pages of one host all survive.
    `ParsedURL.domain` carries the fetchable URL.
    """
    result = BulkParseResult()

    if len(file_content) > MAX_FILE_SIZE_BYTES:
        result.error = (
            f"File too large ({len(file_content) // 1024}KB). "
            f"Maximum is {MAX_FILE_SIZE_BYTES // 1024}KB."
        )
        return result

    try:
        text = file_content.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = file_content.decode("latin-1")
        except Exception:
            result.error = "Could not decode file. Please use UTF-8 encoding."
            return result

    if not text.strip():
        result.error = "File is empty."
        return result

    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        result.error = "No rows found in CSV."
        return result

    url_col_idx = 0
    header = rows[0]
    has_header = False
    url_header_names = {"url", "domain", "website", "site", "link", "urls", "domains"}
    for i, cell in enumerate(header):
        if cell.strip().lower() in url_header_names:
            url_col_idx = i
            has_header = True
            break

    if not has_header and header:
        probe = header[url_col_idx] if url_col_idx < len(header) else ""
        if not _is_valid_domain(_normalize_domain(probe)):
            has_header = True

    data_rows = rows[1:] if has_header else rows
    seen: set[str] = set()

    for row in data_rows:
        if not row or url_col_idx >= len(row):
            continue
        raw = row[url_col_idx].strip()
        if not raw:
            continue

        url = _normalize_url(raw)
        if not url or not _is_valid_domain(_normalize_domain(_url_host(url))):
            result.invalid.append(
                ParsedURL(raw=raw, domain="", valid=False, skip_reason="Invalid URL")
            )
            continue

        key = _url_dedup_key(url)
        if key in seen:
            result.duplicates_in_file += 1
            continue
        seen.add(key)
        result.valid.append(ParsedURL(raw=raw, domain=url, valid=True))

    if len(result.valid) > MAX_URLS_PER_UPLOAD:
        total_found = len(result.valid)
        result.valid = result.valid[:MAX_URLS_PER_UPLOAD]
        result.error = (
            f"CSV contained {total_found} valid URLs. "
            f"Trimmed to {MAX_URLS_PER_UPLOAD} (max per upload)."
        )

    return result


async def check_already_queued(pool, domains: list[str], *, org_id: UUID) -> set[str]:
    """Which domains an organisation already has a job waiting or running for (last hour)."""
    if not domains:
        return set()

    rows = await pool.fetch(
        """
        SELECT DISTINCT domain FROM scrape_jobs
        WHERE status IN ('pending', 'running')
          AND created_at > NOW() - INTERVAL '1 hour'
          AND domain = ANY($1::text[])
          AND org_id = $2
        """,
        domains,
        org_id,
    )
    return {row["domain"] for row in rows}


async def enqueue_bulk_jobs(
    pool,
    domains: list[str],
    *,
    org_id: UUID,
    user_id: UUID,
    max_pages: int = 100,
    data_types: list[str] | None = None,
    stagger_seconds: int = STAGGER_DELAY_SECONDS,
) -> list[dict]:
    """Create job records and enqueue them with staggered delays.

    Args:
        stagger_seconds: Seconds between each job's deferred start time.
            Passed explicitly (rather than mutating the module-level
            STAGGER_DELAY_SECONDS default) so concurrent calls with different
            values never interfere with each other.

    Returns list of {job_id, domain, status} for each enqueued job.
    """
    from arq.connections import RedisSettings
    from arq.connections import create_pool as create_arq_pool

    from src.config.settings import get_settings
    from src.db.queries.jobs import create_job
    from src.models.job import ScrapeJobInput

    if data_types is None:
        data_types = ["blog_url", "article", "contact", "tech_stack", "resource", "pricing"]

    settings = get_settings()
    results = []

    try:
        redis = await create_arq_pool(RedisSettings.from_dsn(settings.redis_url))
    except Exception as e:
        log.error("bulk_upload_redis_connect_failed", error=str(e))
        return [
            {"domain": d, "status": "error", "error": "Redis connection failed"}
            for d in domains
        ]

    try:
        for i, domain in enumerate(domains):
            job_input = ScrapeJobInput(
                domain=domain,
                max_pages=max_pages,
                data_types=data_types,
            )

            # Two-phase: create the DB row, then enqueue. If the enqueue
            # half fails (Redis blip, arq serializer error, etc.) we have
            # to clean up the orphan row — otherwise the dashboard shows
            # a permanently-PENDING job no worker will ever pick up.
            try:
                job = await create_job(
                    pool, job_input, org_id=org_id, user_id=user_id
                )
            except Exception as e:
                log.error("bulk_job_create_failed", domain=domain, error=str(e))
                results.append({"domain": domain, "status": "error", "error": str(e)})
                continue

            # Stagger: each job starts N*stagger_seconds after the previous one.
            # Uses the parameter, not the module constant, so a caller passing a
            # custom stagger is actually honoured.
            defer_seconds = i * stagger_seconds

            try:
                await redis.enqueue_job(
                    "process_scrape_job",
                    job_id=str(job.id),
                    domain=domain,
                    template_id="auto",
                    max_pages=max_pages,
                    data_types=data_types,
                    _defer_by=defer_seconds,
                )
            except Exception as e:
                # Roll back the orphan row. We mark it FAILED rather than
                # delete so the user sees the error in the dashboard
                # instead of silent disappearance.
                log.error("bulk_job_enqueue_failed", domain=domain, error=str(e))
                try:
                    await pool.execute(
                        "UPDATE scrape_jobs SET status = 'failed', "
                        "error_message = $2, completed_at = NOW() WHERE id = $1",
                        job.id,
                        f"Bulk enqueue failed: {e}",
                    )
                except Exception as rollback_exc:
                    log.error(
                        "bulk_job_rollback_failed",
                        domain=domain,
                        job_id=str(job.id),
                        error=str(rollback_exc),
                    )
                results.append(
                    {
                        "domain": domain,
                        "job_id": str(job.id),
                        "status": "error",
                        "error": str(e),
                    }
                )
                continue

            results.append({
                "job_id": str(job.id),
                "domain": domain,
                "status": "queued",
                "defer_seconds": defer_seconds,
            })
            log.info(
                "bulk_job_enqueued",
                domain=domain,
                job_id=str(job.id),
                defer_seconds=defer_seconds,
            )
    finally:
        await redis.aclose()

    log.info(
        "bulk_upload_complete",
        total=len(domains),
        queued=sum(1 for r in results if r["status"] == "queued"),
        failed=sum(1 for r in results if r["status"] == "error"),
    )
    return results
