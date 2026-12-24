"""The wider fingerprint pass that runs beside TechParser.

It uses LakeStream's own engine (`tech_engine`) with LakeStream's own
signatures. An operator can add a catalog in the Wappalyzer format with
`TECH_CATALOG_PATH`. No such catalog and no Wappalyzer code is part of
LakeStream: see docs/TECH_CATALOG.md.
"""

import structlog

from src.scraping.parser.tech_engine import (
    CATEGORY_TO_FIELD,
    detect,
    extract_page_signals,
    get_catalog,
)

log = structlog.get_logger()

# Fields that the CSV exports and TechParser call by another name.
_COLUMN_NAMES = {"server_os": "os"}


def detect_wappalyzer_full(
    url: str, html: str, headers: dict | None = None
) -> dict[str, list[str]]:
    """Return {technology: [category]} for everything the engine asserts.

    Never raises: on any failure returns {} so the pipeline is unaffected.
    """
    if not html:
        return {}
    try:
        found = detect(extract_page_signals(html, url=url or "", headers=headers))
    except Exception as e:  # noqa: BLE001 - enrichment must not crash the pipeline
        log.warning("fingerprint_pass_failed", url=url, error=str(e))
        return {}
    return {d.name: [d.category] for d in found if d.confidence != "low"}


def wapp_by_column(full: dict[str, list[str]]) -> dict[str, list[str]]:
    """Sort the technologies found into our CSV columns."""
    cols: dict[str, list[str]] = {}
    for name, categories in full.items():
        for category in categories:
            field = CATEGORY_TO_FIELD.get(category)
            if field:
                names = cols.setdefault(_COLUMN_NAMES.get(field, field), [])
                if name not in names:
                    names.append(name)
    return cols


def wapp_init() -> None:
    """ProcessPoolExecutor initializer: compile the catalog once per worker."""
    get_catalog()


def wapp_worker(task: tuple[str, str, dict]) -> dict[str, list[str]]:
    """Pool worker: (url, html, headers) -> {technology: [category]}."""
    url, html, headers = task
    return detect_wappalyzer_full(url, html, headers)
