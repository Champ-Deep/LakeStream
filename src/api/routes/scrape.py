import asyncio
import json
from uuid import UUID

import asyncpg
import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from src.api.middleware.auth import authorize_resource, require_org
from src.config.settings import get_settings
from src.db.pool import get_pool
from src.db.queries import jobs as job_queries
from src.db.queries import scraped_data as data_queries
from src.models.api import ExecuteScrapeResponse, ScrapeStatusResponse
from src.models.job import ScrapeJobInput

logger = structlog.get_logger()

router = APIRouter(prefix="/scrape")


@router.post("/execute", status_code=202, response_model=ExecuteScrapeResponse)
async def execute_scrape(input: ScrapeJobInput, request: Request) -> ExecuteScrapeResponse:
    org_id_str, user_id_str, _ = require_org(request)
    pool = await get_pool()

    org_id = UUID(org_id_str)
    user_id = UUID(user_id_str) if user_id_str else None

    # Create job record
    job = await job_queries.create_job(pool, input, org_id=org_id, user_id=user_id)

    # Enqueue arq job
    try:
        from arq.connections import RedisSettings
        from arq.connections import create_pool as create_arq_pool

        from src.config.settings import get_settings

        settings = get_settings()
        redis = await create_arq_pool(RedisSettings.from_dsn(settings.redis_url))
        await redis.enqueue_job(
            "process_scrape_job",
            job_id=str(job.id),
            domain=input.domain,
            template_id=input.template_id or "auto",
            max_pages=input.max_pages,
            data_types=input.data_types,
            tier=input.tier,
            region=input.region,
            llm_mode=input.llm_mode,
            raw_only=input.raw_only,
            extraction_schema=input.extraction_schema,
            extraction_mode=input.extraction_mode,
            force_refresh=input.force_refresh,
            capture_screenshot=input.capture_screenshot,
            tech_stack_wappalyzer=input.tech_stack_wappalyzer,
            tech_stack_llm_fallback=input.tech_stack_llm_fallback,
        )
        await redis.aclose()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to enqueue job: {e}")

    return ExecuteScrapeResponse(
        job_id=job.id,
        status=job.status,
        message=f"Scrape job queued for {input.domain}",
    )


@router.post("/cancel/{job_id}")
async def cancel_scrape_job(job_id: UUID, request: Request):
    """Cancel a pending or running scrape job."""
    org_id, user_id, is_admin = require_org(request)
    pool = await get_pool()

    job = await job_queries.get_job(pool, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Not found")
    authorize_resource(
        resource_org_id=getattr(job, "org_id", None),
        resource_user_id=getattr(job, "user_id", None),
        caller_org_id=org_id,
        caller_user_id=user_id,
        caller_is_admin=is_admin,
    )

    cancelled = await job_queries.cancel_job(pool, job_id)
    if not cancelled:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot cancel job in '{job.status}' state",
        )
    return {"success": True, "job_id": str(job_id), "status": "cancelled"}


@router.get("/status/{job_id}", response_model=ScrapeStatusResponse)
async def get_status(job_id: UUID, request: Request) -> ScrapeStatusResponse:
    org_id, user_id, is_admin = require_org(request)
    pool = await get_pool()
    job = await job_queries.get_job(pool, job_id)

    if job is None:
        raise HTTPException(status_code=404, detail="Not found")
    authorize_resource(
        resource_org_id=getattr(job, "org_id", None),
        resource_user_id=getattr(job, "user_id", None),
        caller_org_id=org_id,
        caller_user_id=user_id,
        caller_is_admin=is_admin,
    )

    data_count = await data_queries.count_scraped_data_by_job(pool, job_id)

    return ScrapeStatusResponse(
        job_id=job.id,
        domain=job.domain,
        status=job.status,
        strategy_used=job.strategy_used,
        pages_scraped=job.pages_scraped,
        cost_usd=job.cost_usd,
        duration_ms=job.duration_ms,
        created_at=job.created_at.isoformat(),
        completed_at=job.completed_at.isoformat() if job.completed_at else None,
        error_message=job.error_message,
        data_count=data_count,
        retry_count=getattr(job, "retry_count", 0),
    )


@router.get("/stream/{job_id}")
async def stream_job_status(job_id: UUID, request: Request) -> StreamingResponse:
    """Server-Sent Events stream for real-time job status updates.

    Listens to the Postgres 'job_status_changed' channel (fired by a DB trigger
    on scrape_jobs UPDATE) and pushes status change events to the caller.

    Connect via:
        const es = new EventSource(`/scrape/stream/${jobId}`);
        es.onmessage = (e) => console.log(JSON.parse(e.data));

    Events emitted:
        - 'status': job status changed (pending/running/completed/failed/cancelled)
        - 'heartbeat': keep-alive ping every 20 s
        - 'done': terminal state reached — caller should close the EventSource
    """
    org_id, user_id, is_admin = require_org(request)
    pool = await get_pool()
    settings = get_settings()

    # Confirm the job exists and the caller can see it before opening the stream
    job = await job_queries.get_job(pool, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Not found")
    authorize_resource(
        resource_org_id=getattr(job, "org_id", None),
        resource_user_id=getattr(job, "user_id", None),
        caller_org_id=org_id,
        caller_user_id=user_id,
        caller_is_admin=is_admin,
    )

    async def event_generator():
        # Send the current state immediately so the client isn't waiting blind
        current = await job_queries.get_job(pool, job_id)
        if current:
            yield _sse_event("status", {
                "job_id": str(current.id),
                "status": current.status,
                "retry_count": getattr(current, "retry_count", 0),
                "error_message": current.error_message,
                "pages_scraped": current.pages_scraped,
            })
            if current.status in ("completed", "failed", "cancelled"):
                yield _sse_event("done", {"job_id": str(job_id)})
                return

        # Open a dedicated connection for LISTEN (pool connections can't LISTEN)
        listen_conn: asyncpg.Connection = await asyncpg.connect(settings.database_url)
        queue: asyncio.Queue = asyncio.Queue()

        def _on_notify(conn, pid, channel, payload):
            try:
                data = json.loads(payload)
                if str(data.get("job_id")) == str(job_id):
                    queue.put_nowait(data)
            except Exception:
                pass

        await listen_conn.add_listener("job_status_changed", _on_notify)

        try:
            while True:
                try:
                    event_data = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield _sse_event("status", event_data)

                    # Close the stream when we hit a terminal state
                    if event_data.get("status") in ("completed", "failed", "cancelled"):
                        yield _sse_event("done", {"job_id": str(job_id)})
                        break

                except asyncio.TimeoutError:
                    # Keep-alive heartbeat — prevents proxies from closing the connection
                    yield _sse_event("heartbeat", {"ts": asyncio.get_event_loop().time()})
        finally:
            try:
                await listen_conn.remove_listener("job_status_changed", _on_notify)
                await listen_conn.close()
            except Exception:
                pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


def _sse_event(event_type: str, data: dict) -> str:
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"


@router.post("/linkedin", status_code=202, response_model=ExecuteScrapeResponse)
async def scrape_linkedin(request: Request) -> ExecuteScrapeResponse:
    """Scrape LinkedIn Sales Navigator search results. Async job-based.

    Body: {search_url: str, max_pages: int = 5, session_cookies: list[dict] | None}
    """
    pool = await get_pool()
    body = await request.json()
    search_url = body.get("search_url", "").strip()
    max_pages = body.get("max_pages", 5)
    session_cookies = body.get("session_cookies")

    if not search_url:
        raise HTTPException(status_code=400, detail="search_url is required")

    org_id_str, user_id_str, _ = require_org(request)
    org_id = UUID(org_id_str)
    user_id = UUID(user_id_str) if user_id_str else None

    from src.models.job import ScrapeJobInput

    input_data = ScrapeJobInput(
        domain="linkedin.com",
        data_types=["contact"],
        max_pages=max_pages,
    )
    job = await job_queries.create_job(pool, input_data, org_id=org_id, user_id=user_id)

    try:
        from arq.connections import RedisSettings
        from arq.connections import create_pool as create_arq_pool

        from src.config.settings import get_settings

        settings = get_settings()
        redis = await create_arq_pool(RedisSettings.from_dsn(settings.redis_url))
        await redis.enqueue_job(
            "process_linkedin_scrape_job",
            job_id=str(job.id),
            search_url=search_url,
            max_pages=max_pages,
            session_cookies=session_cookies,
        )
        await redis.aclose()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to enqueue job: {e}")

    return ExecuteScrapeResponse(
        job_id=job.id,
        status=job.status,
        message=f"LinkedIn scrape job queued ({max_pages} pages)",
    )


@router.post("/apollo", status_code=202, response_model=ExecuteScrapeResponse)
async def scrape_apollo(request: Request) -> ExecuteScrapeResponse:
    """Scrape Apollo.io people search results. Async job-based.

    Body: {search_url: str, max_pages: int = 10, session_cookies: list[dict] | None}
    """
    pool = await get_pool()
    body = await request.json()
    search_url = body.get("search_url", "").strip()
    max_pages = body.get("max_pages", 10)
    session_cookies = body.get("session_cookies")

    if not search_url:
        raise HTTPException(status_code=400, detail="search_url is required")

    org_id_str, user_id_str, _ = require_org(request)
    org_id = UUID(org_id_str)
    user_id = UUID(user_id_str) if user_id_str else None

    from src.models.job import ScrapeJobInput

    input_data = ScrapeJobInput(
        domain="apollo.io",
        data_types=["contact"],
        max_pages=max_pages,
    )
    job = await job_queries.create_job(pool, input_data, org_id=org_id, user_id=user_id)

    try:
        from arq.connections import RedisSettings
        from arq.connections import create_pool as create_arq_pool

        from src.config.settings import get_settings

        settings = get_settings()
        redis = await create_arq_pool(RedisSettings.from_dsn(settings.redis_url))
        await redis.enqueue_job(
            "process_apollo_scrape_job",
            job_id=str(job.id),
            search_url=search_url,
            max_pages=max_pages,
            session_cookies=session_cookies,
        )
        await redis.aclose()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to enqueue job: {e}")

    return ExecuteScrapeResponse(
        job_id=job.id,
        status=job.status,
        message=f"Apollo scrape job queued ({max_pages} pages)",
    )


@router.post("/extract")
async def extract_structured(request: Request):
    """Extract structured data from a URL.

    Body: {
      url: str,
      prompt?: str,       # Natural language — what to extract (no schema needed)
      schema?: {...},     # CSS-selector schema (optional if prompt provided)
      region?: str,
      mode?: "css"|"ai"|"auto"|"prompt",
      instructions?: str  # Extra hints for AI modes
    }

    Modes:
    - prompt: LLM extracts freeform from a natural language description (no schema required)
    - css: CSS selector-based, fast, deterministic (requires schema)
    - ai: LLM-powered via OpenRouter (requires schema)
    - auto: try CSS first, fallback to AI if <50% fields found (requires schema)
    """
    require_org(request)
    body = await request.json()
    url = body.get("url", "").strip()
    schema_data = body.get("schema")
    prompt = body.get("prompt", "").strip()
    region = body.get("region")
    mode = body.get("mode", "prompt" if not body.get("schema") else "css")
    instructions = body.get("instructions", "")

    if not url:
        return {"success": False, "error": "url is required"}
    if not schema_data and not prompt:
        return {"success": False, "error": "Either 'schema' or 'prompt' is required"}

    # Fetch the page.
    # * Previously hard-wired to ScrapingTier.PLAYWRIGHT with no escalation, so
    # * /extract could never use the residential-proxy tier no matter how the
    # * proxies were configured — any anti-bot site just returned "blocked".
    # * Now: honour an explicit `tier`, else start on PLAYWRIGHT and escalate to
    # * PLAYWRIGHT_PROXY once if the page comes back blocked or captcha'd.
    from src.models.scraping import FetchOptions, ScrapingTier
    from src.scraping.fetcher.factory import create_fetcher

    options = FetchOptions(region=region)
    requested_tier = (body.get("tier") or "").strip().lower()

    if requested_tier:
        try:
            start_tier = ScrapingTier(requested_tier)
        except ValueError:
            return {
                "success": False,
                "error": f"Invalid tier '{requested_tier}'. "
                f"Valid: {', '.join(t.value for t in ScrapingTier)}",
            }
        tier_chain = [start_tier]
    else:
        tier_chain = [ScrapingTier.PLAYWRIGHT, ScrapingTier.PLAYWRIGHT_PROXY]

    fetch_result = None
    tier_used = None
    for tier in tier_chain:
        fetch_result = await create_fetcher(tier).fetch(url, options)
        tier_used = tier
        if not fetch_result.blocked and not fetch_result.captcha_detected:
            break

    if fetch_result is None:
        # Unreachable: tier_chain always holds at least one tier. Guarded so the
        # type checker sees the None case and a future edit can't slip past it.
        return {"success": False, "error": "No fetch tier was attempted"}

    if fetch_result.blocked:
        return {
            "success": False,
            "error": f"Page blocked (HTTP {fetch_result.status_code})",
            "tier_used": tier_used.value if tier_used else None,
            "captcha_detected": fetch_result.captcha_detected,
            "hint": (
                "Blocked even on the residential-proxy tier — check BRIGHTDATA/CUSTOM "
                "proxy credentials, or the target may require login."
                if tier_used == ScrapingTier.PLAYWRIGHT_PROXY
                else "Retry with tier='playwright_proxy' once a residential proxy is configured."
            ),
        }
    if not fetch_result.html or len(fetch_result.html) < 100:
        return {"success": False, "error": "No content retrieved"}

    # Prompt-only mode: freeform LLM extraction (no schema needed)
    if mode == "prompt" or (prompt and not schema_data):
        from src.services.llm_extractor import LLMExtractor, _strip_html_to_text, get_openrouter_config

        org_id = getattr(request.state, "org_id", None)
        try:
            await get_openrouter_config(org_id)
        except ValueError:
            return {"success": False, "error": "AI extraction disabled — configure an API key in Settings → AI Extraction"}

        text = _strip_html_to_text(fetch_result.html)
        llm = LLMExtractor(org_id=org_id)
        data = await llm.extract_freeform(text, prompt or instructions)
        return {
            "success": True,
            "data": data,
            "mode": "prompt",
            "url": url,
            "tier_used": tier_used.value if tier_used else None,
            "cost_usd": fetch_result.cost_usd,
        }

    # Schema-based extraction path (css / ai / auto)
    from src.models.extraction import ExtractionSchema

    try:
        schema = ExtractionSchema(**schema_data)
    except Exception as e:
        return {"success": False, "error": f"Invalid schema: {e}"}

    from src.services.structured_extract import AIUnavailableError, extract_with_fallback

    org_id = getattr(request.state, "org_id", None)
    try:
        result = await extract_with_fallback(
            fetch_result.html, url, schema, mode, org_id=org_id, instructions=instructions
        )
    except AIUnavailableError:
        return {"success": False, "error": "AI extraction disabled — configure an API key in Settings → AI Extraction"}

    if result is None:
        return {"success": False, "error": "No extraction result"}

    return {
        "success": True,
        "data": result.data,
        "schema_name": result.schema_name,
        "fields_found": result.fields_found,
        "fields_missing": result.fields_missing,
        "mode": result.mode,
        "url": result.url,
        "tier_used": tier_used.value if tier_used else None,
        "cost_usd": fetch_result.cost_usd,
    }


@router.post("/browse")
async def browse_with_agent(request: Request):
    """Run an AI browser agent for a multi-step autonomous web task.

    Body: {task: str, start_url?: str, max_steps?: int}
    Returns: {success: bool, result: str, steps_taken: int, urls_visited: list[str]}

    The agent can navigate, click buttons, fill forms, paginate, and extract data
    across multiple pages. Requires OPENROUTER_API_KEY to be set.
    """
    require_org(request)
    from src.services.llm_extractor import get_openrouter_config

    body = await request.json()
    task = body.get("task", "").strip()
    start_url = body.get("start_url", "").strip() or None
    max_steps = min(int(body.get("max_steps", 20)), 50)

    if not task:
        return {"success": False, "error": "task is required"}

    org_id = getattr(request.state, "org_id", None)
    try:
        await get_openrouter_config(org_id)
    except ValueError:
        return {"success": False, "error": "AI browser disabled — configure an API key in Settings → AI Extraction"}

    from src.services.browser_agent import run_browser_task

    try:
        return await run_browser_task(task, start_url=start_url, max_steps=max_steps, org_id=org_id)
    except Exception as e:
        logger.error("browser_agent_failed", task=task[:100], error=str(e))
        return {"success": False, "error": f"Browser agent failed: {e}"}


@router.post("/pdf")
async def extract_pdf(request: Request):
    """Extract text, tables, and metadata from a PDF URL. Returns immediately (no job queue)."""
    require_org(request)
    body = await request.json()
    url = body.get("url", "").strip()

    if not url:
        return {"success": False, "error": "URL is required"}

    import httpx

    from src.scraping.parser.pdf_parser import parse_pdf, pdf_to_markdown
    from src.utils.aside import in_document_thread
    from src.utils.egress import ensure_safe_url, guard_proxy_url

    try:
        await ensure_safe_url(url)
        async with httpx.AsyncClient(
            timeout=30, follow_redirects=True, proxy=guard_proxy_url(),
        ) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return {"success": False, "error": f"HTTP {resp.status_code}"}

            content_type = resp.headers.get("content-type", "")
            if "pdf" not in content_type and not url.lower().endswith(".pdf"):
                return {"success": False, "error": f"Not a PDF (content-type: {content_type})"}

            result = await in_document_thread(parse_pdf, resp.content)
            markdown = pdf_to_markdown(result)

            return {
                "success": True,
                "url": url,
                "text": result.text,
                "markdown": markdown,
                "tables": result.tables,
                "metadata": result.metadata,
                "word_count": result.word_count,
                "page_count": result.page_count,
                "table_count": len(result.tables),
                "complete": result.complete,
            }
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error("pdf_extraction_failed", url=url, error=str(e))
        return {"success": False, "error": f"Failed to extract PDF: {e}"}


@router.post("/session-cookies")
async def store_session_cookies(request: Request):
    """Store authenticated session cookies from Chrome extension for server-side scraping.

    Body: {domain: str, cookies: list[dict]}
    """
    org_id, _, _ = require_org(request)
    body = await request.json()
    domain = body.get("domain", "").strip()
    cookies = body.get("cookies", [])

    if not domain or not cookies:
        raise HTTPException(status_code=400, detail="domain and cookies are required")

    from src.services.session_manager import AuthenticatedSessionManager

    mgr = AuthenticatedSessionManager(org_id)
    await mgr.create_session(domain, cookies)

    return {
        "success": True,
        "domain": domain,
        "cookie_count": len(cookies),
        "message": f"Session stored for {domain} — server-side scraping ready",
    }


@router.post("/url")
async def scrape_url_sync(request: Request):
    """Scrape a single URL synchronously and return clean markdown.

    Body: {url: str, tier?: str, only_main_content?: bool, max_chars?: int}

    This is the hosted-API twin of the in-repo ScraperService used by the
    enrichment pipeline: same tier escalation, same markdown conversion.
    Use /scrape/execute for multi-page crawls; this is one page, right now.
    """
    # Fetches any URL it is given, so it must not be open to the internet.
    require_org(request)
    body = await request.json()
    url = (body.get("url") or "").strip()
    if not url:
        return {"success": False, "error": "url is required"}
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"

    from src.models.scraping import ScrapingTier
    from src.scraping.parser.markdown import content_hash
    from src.services.scraper import ScraperService

    tier = None
    tier_raw = (body.get("tier") or "").strip().lower()
    if tier_raw:
        try:
            tier = ScrapingTier(tier_raw)
        except ValueError:
            return {
                "success": False,
                "error": f"Unknown tier '{tier_raw}' (valid: {', '.join(t.value for t in ScrapingTier)})",
            }
    only_main = bool(body.get("only_main_content", True))
    max_chars = body.get("max_chars")

    try:
        result = await ScraperService().scrape(url, tier=tier, only_main_content=only_main)
    except Exception as e:
        logger.error("scrape_url_failed", url=url, error=str(e))
        return {"success": False, "error": f"Scrape failed: {e}"}

    markdown = result.get("markdown", "")
    if max_chars and markdown:
        markdown = markdown[: int(max_chars)]

    response = {
        "success": result.get("success", False),
        "url": url,
        "markdown": markdown,
        "metadata": result.get("metadata", {}),
        "tier_used": result.get("tier_used"),
        "status_code": result.get("status_code"),
        "content_hash": content_hash(markdown) if markdown else None,
        "error": result.get("error"),
    }
    if result.get("facts"):  # visual tier: cited facts + explicit status
        response["facts"] = result["facts"]
    return response


@router.post("/youtube-transcript")
async def youtube_transcript(request: Request):
    """Extract transcript from a YouTube video URL. Returns immediately (no job queue)."""
    require_org(request)
    from src.db.pool import get_pool
    from src.services.youtube import (
        NoTranscriptFound,
        TranscriptsDisabled,
        VideoUnavailable,
        extract_video_id,
        fetch_transcript,
        fetch_video_metadata,
    )

    body = await request.json()
    url = body.get("url", "").strip()
    include_timestamps = body.get("include_timestamps", True)
    languages = body.get("languages")

    if not url:
        return {"success": False, "error": "URL is required"}

    video_id = extract_video_id(url)
    if not video_id:
        return {"success": False, "error": "Invalid YouTube URL"}

    # Get proxy URL from org settings (needed on cloud hosts where YouTube blocks IPs)
    proxy_url = None
    try:
        pool = await get_pool()
        org_id = getattr(request.state, "org_id", None)
        if not org_id:
            org_id = await pool.fetchval("SELECT id FROM organizations WHERE slug = 'default'")
        raw_proxy = await pool.fetchval(
            "SELECT proxy_url FROM organizations WHERE id = $1", org_id
        )
        proxy_url = raw_proxy or None
        if not proxy_url:
            logger.warning("youtube_no_proxy_configured", video_id=video_id, org_id=str(org_id))
    except Exception as e:
        logger.warning("youtube_proxy_lookup_failed", video_id=video_id, error=str(e))

    # Fetch metadata (best-effort)
    metadata = {"title": "", "channel": "", "channel_url": "", "thumbnail_url": ""}
    try:
        metadata = await fetch_video_metadata(video_id, proxy_url=proxy_url)
    except Exception as e:
        logger.warning("youtube_metadata_failed", video_id=video_id, error=str(e))

    # Fetch transcript
    _IP_BLOCK_MARKERS = ("blocking requests from your ip", "ipblocked", "requestblocked")
    try:
        transcript_data = fetch_transcript(video_id, languages=languages, proxy_url=proxy_url)
    except TranscriptsDisabled:
        return {
            "success": False,
            "error": "No transcript available — captions are disabled for this video",
            "metadata": metadata,
            "video_id": video_id,
        }
    except (NoTranscriptFound, VideoUnavailable) as e:
        return {"success": False, "error": str(e), "video_id": video_id}
    except Exception as e:
        err_lower = str(e).lower()
        if any(marker in err_lower for marker in _IP_BLOCK_MARKERS):
            logger.warning("youtube_ip_blocked", video_id=video_id, proxy_configured=bool(proxy_url))
            msg = (
                "YouTube is blocking this server's IP address. "
                "To fix this, set a proxy URL in Settings → Proxy Configuration."
            )
            return {"success": False, "error": msg, "video_id": video_id, "metadata": metadata}
        logger.error("youtube_transcript_failed", video_id=video_id, error=str(e))
        return {"success": False, "error": f"Failed to fetch transcript: {e}"}

    result = {
        "success": True,
        "video_id": video_id,
        "metadata": metadata,
        "transcript_text": transcript_data["transcript_text"],
        "segment_count": transcript_data["segment_count"],
        "language": transcript_data["language"],
        "language_code": transcript_data["language_code"],
        "is_generated": transcript_data["is_generated"],
        "duration_seconds": transcript_data["duration_seconds"],
    }

    if include_timestamps:
        result["segments"] = transcript_data["segments"]

    return result
