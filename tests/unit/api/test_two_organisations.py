"""Two organisations on one real database: neither sees, changes or uses what is the other's."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest

from src.db.queries import domains as domain_queries
from src.db.queries.jobs import create_job, get_job, update_job_status
from src.db.queries.scraped_data import batch_insert_scraped_data
from src.models.job import JobStatus, ScrapeJobInput
from src.services.auth import create_access_token

SEARCH = {"query": "crm vendors", "data_types": ["article"]}
PAGE = "https://shared.example/pricing"


class Queue:
    """Redis as these routes use it: a job queue and a store of saved logins."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, dict]] = []
        self.values: dict[str, str] = {}

    async def enqueue_job(self, name, **kwargs):
        self.jobs.append((name, kwargs))

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self.values[key] = value

    async def setex(self, key, ttl, value):
        self.values[key] = value

    async def delete(self, key):
        self.values.pop(key, None)

    async def aclose(self):
        pass


@pytest.fixture
def queue(monkeypatch):
    queue = Queue()

    async def connect(*_args, **_kwargs):
        return queue

    monkeypatch.setattr("arq.connections.create_pool", connect)
    monkeypatch.setattr("redis.asyncio.from_url", lambda *_a, **_k: _Awaitable(queue))
    return queue


class _Awaitable:
    """``redis.from_url`` is awaited in some places and not in others."""

    def __init__(self, queue):
        self._queue = queue

    def __await__(self):
        yield from ()
        return self._queue

    def __getattr__(self, name):
        return getattr(self._queue, name)


class Member:
    """One signed-in user of an organisation, with the app in front of them."""

    def __init__(self, pool, org_id: UUID, user_id: UUID, *, is_admin: bool = False) -> None:
        from src.server import app

        self.pool, self.org_id, self.user_id = pool, org_id, user_id
        token = create_access_token(user_id, org_id, "member", is_admin=is_admin)
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:3000",
            headers={"Authorization": f"Bearer {token}"},
        )

    async def job(self, domain: str = "shared.example") -> UUID:
        return (await create_job(
            self.pool, ScrapeJobInput(domain=domain), org_id=self.org_id, user_id=self.user_id,
        )).id

    async def save(self, title: str, job_id: UUID | None = None) -> None:
        await batch_insert_scraped_data(self.pool, [{
            "job_id": job_id or await self.job(), "domain": "shared.example",
            "data_type": "article", "url": PAGE, "title": title, "metadata": {},
            "org_id": self.org_id, "user_id": self.user_id,
        }])

    async def titles(self) -> list[str]:
        return [r["title"] for r in await self.pool.fetch(
            "SELECT title FROM scraped_data WHERE org_id = $1 AND user_id = $2 ORDER BY title",
            self.org_id, self.user_id)]


async def _member(pool, org_id: UUID | None = None, *, is_admin: bool = False) -> Member:
    mark = uuid4().hex
    org_id = org_id or await pool.fetchval(
        "INSERT INTO organizations (name, slug) VALUES ($1, $1) RETURNING id", mark)
    user_id = await pool.fetchval(
        "INSERT INTO users (org_id, email, password_hash, is_admin) "
        "VALUES ($1, $2, 'x', $3) RETURNING id", org_id, f"{mark}@example.com", is_admin)
    return Member(pool, org_id, user_id, is_admin=is_admin)


@pytest.fixture
async def ann(pool, queue):
    member = await _member(pool)
    yield member
    await member.http.aclose()


@pytest.fixture
async def ben(pool, queue):
    member = await _member(pool)
    yield member
    await member.http.aclose()


@pytest.fixture
async def admin(pool, queue):
    member = await _member(pool, is_admin=True)
    yield member
    await member.http.aclose()


# --- saved pages


async def test_the_same_page_is_kept_once_for_each_owner(pool, ann, ben):
    colleague = await _member(pool, ann.org_id)
    await ann.save("Ann's")
    await ben.save("Ben's")
    await colleague.save("Colleague's")

    assert await ann.titles() == ["Ann's"]
    assert await ben.titles() == ["Ben's"]
    assert await colleague.titles() == ["Colleague's"]


async def test_scraping_a_page_again_still_updates_your_own_record(ann):
    await ann.save("Before")
    await ann.save("After")

    assert await ann.titles() == ["After"]


# --- jobs


@pytest.mark.parametrize("action", ["cancel", "retry"])
async def test_a_job_page_action_works_for_its_owner_only(pool, queue, ann, ben, action):
    job_id = await ann.job()

    refused = await ben.http.post(f"/jobs/{job_id}/{action}")
    assert refused.status_code == 404
    assert (await get_job(pool, job_id)).status == JobStatus.PENDING
    assert not await pool.fetch("SELECT 1 FROM scrape_jobs WHERE org_id = $1", ben.org_id)
    assert queue.jobs == []

    done = await ann.http.post(f"/jobs/{job_id}/{action}")
    assert done.status_code in (200, 302, 303)
    if action == "cancel":
        assert (await get_job(pool, job_id)).status == JobStatus.CANCELLED
    else:
        new = await get_job(pool, UUID(queue.jobs[0][1]["job_id"]))
        assert (new.org_id, new.user_id) == (ann.org_id, ann.user_id)


async def test_a_job_that_an_admin_retries_is_the_admins(pool, queue, ann, admin):
    await admin.http.post(f"/jobs/{await ann.job()}/retry")

    new = await get_job(pool, UUID(queue.jobs[0][1]["job_id"]))
    assert (new.org_id, new.user_id) == (admin.org_id, admin.user_id)


async def test_a_worker_cannot_bring_a_cancelled_job_back(pool, ann):
    job_id = await ann.job()
    assert (await ann.http.post(f"/api/scrape/cancel/{job_id}")).status_code == 200

    await update_job_status(pool, job_id, JobStatus.COMPLETED)

    assert (await get_job(pool, job_id)).status == JobStatus.CANCELLED


@pytest.mark.parametrize("path", [
    "/jobs/{}", "/partials/job/{}/graph", "/api/scrape/status/{}", "/api/screenshots/{}/a.png",
    "/api/export/json/{}",
])
async def test_a_job_of_another_organisation_reads_as_missing(ann, ben, path):
    assert (await ben.http.get(path.format(await ann.job()))).status_code == 404


async def test_the_status_part_of_a_job_page_shows_nothing_of_anothers(ann, ben):
    path = f"/partials/job/{await ann.job()}/status"

    own = await ann.http.get(path)
    theirs = await ben.http.get(path)
    missing = await ben.http.get(f"/partials/job/{uuid4()}/status")
    assert own.status_code == 200 and own.text != missing.text
    assert (theirs.status_code, theirs.text) == (missing.status_code, missing.text)


async def test_a_triggered_job_belongs_to_the_caller(pool, queue, ann):
    answer = await ann.http.post("/api/webhook/trigger", json={"domain": "trigger.example"})

    assert answer.status_code == 200, answer.text
    job = await get_job(pool, UUID(answer.json()["job_id"]))
    assert (job.org_id, job.user_id) == (ann.org_id, ann.user_id)


# --- saved logins


async def test_a_saved_login_is_used_for_its_own_organisation_only(queue, ann, ben):
    from src.services.escalation import EscalationService
    from src.services.session_manager import AuthenticatedSessionManager

    answer = await ann.http.post("/api/scrape/session-cookies", json={
        "domain": "linkedin.com",
        "cookies": [{"name": "li_at", "value": "test-value", "domain": ".linkedin.com"}],
    })
    assert answer.status_code == 200, answer.text

    for member, found in ((ann, True), (ben, False)):
        saved = await AuthenticatedSessionManager(str(member.org_id)).get_session("linkedin.com")
        health = await EscalationService(None)._check_session_health(
            "linkedin.com", str(member.org_id))
        assert (saved is not None, health is not None) == (found, found)
    assert await EscalationService(None)._check_session_health("linkedin.com", None) is None


async def test_browser_cookies_are_kept_per_organisation_or_not_at_all(queue):
    from src.scraping.fetcher.lake_playwright_fetcher import LakePlaywrightFetcher

    fetcher = LakePlaywrightFetcher()
    await fetcher._save_session(queue, "shop.example", {"cookies": []}, {}, None)
    assert queue.values == {}

    await fetcher._save_session(queue, "shop.example", {"cookies": []}, {}, "ann")
    assert await fetcher._load_session(queue, "shop.example", "ann")
    assert await fetcher._load_session(queue, "shop.example", "ben") is None
    assert await fetcher._load_session(queue, "shop.example", None) is None


# --- schedules and searches


async def test_each_organisation_has_its_own_schedule_for_a_site(ann, ben):
    for member, frequency in ((ann, "daily"), (ben, "weekly")):
        answer = await member.http.post(
            "/api/tracked/add", json={"domain": "site.example", "scrape_frequency": frequency})
        assert answer.status_code == 200, answer.text

    assert (await ben.http.delete("/api/tracked/site.example")).status_code == 200

    assert (await ben.http.get("/api/tracked/")).json() == []
    [kept] = (await ann.http.get("/api/tracked/")).json()
    assert (kept["domain"], kept["scrape_frequency"]) == ("site.example", "daily")


async def test_a_search_is_its_owners(ann, ben):
    started = await ann.http.post("/api/discover/search", json=SEARCH)
    assert started.status_code == 202, started.text
    path = f"/api/discover/status/{started.json()['discovery_id']}"
    assert (await ann.http.get(path)).status_code == 200
    assert (await ben.http.get(path)).status_code == 404

    tracked = await ann.http.post("/api/discover/tracked", json=SEARCH)
    assert tracked.status_code == 201, tracked.text
    assert (await ben.http.get("/api/discover/tracked")).json() == []
    path = f"/api/discover/tracked/{tracked.json()['tracked_search_id']}"
    assert (await ben.http.delete(path)).status_code == 404
    assert len((await ann.http.get("/api/discover/tracked")).json()) == 1
    assert (await ann.http.delete(path)).status_code == 200


# --- domains


async def test_domain_lists_show_only_what_you_scraped(pool, ann, ben, admin):
    mark = uuid4().hex[:8]
    mine, theirs = f"ann-{mark}.example", f"ben-{mark}.example"
    for domain in (mine, theirs, f"evil{mine}"):
        await domain_queries.upsert_domain_metadata(pool, domain)
    await ann.job(f"https://www.{mine}/about")
    await ben.job(theirs)

    async def seen(member, path):
        text = (await member.http.get(path)).text
        return [d for d in (mine, theirs) if d in text]

    for path in ("/api/domains", "/domains"):
        assert await seen(ann, path) == [mine]
        assert await seen(ben, path) == [theirs]
        assert await seen(admin, path) == [mine, theirs]
    assert f"evil{mine}" not in (await ann.http.get("/api/domains")).text
    assert theirs not in (await ann.http.get("/")).text
    assert theirs not in (await ann.http.get("/partials/top-domains")).text
    assert (await ann.http.get(f"/api/domains/{mine}/stats")).status_code == 200
    assert (await ann.http.get(f"/api/domains/{theirs}/stats")).status_code == 404


async def test_asking_for_a_suffix_shows_nobody_elses_sites(pool, ann, ben):
    mark = uuid4().hex[:8]
    site, shop = f"ann-{mark}.com", f"ann-{mark}.github.io"
    for domain in (site, shop):
        await domain_queries.upsert_domain_metadata(pool, domain)
        await ann.job(domain)
    for suffix in ("com", "github.io", "https://com/"):
        await ben.job(suffix)

    assert (await ben.http.get("/api/domains")).json() == []
    assert (await ben.http.get(f"/api/domains/{site}/stats")).status_code == 404
    assert "ann-" not in (await ben.http.get("/domains")).text


async def test_a_host_that_a_scrape_led_to_is_listed(pool, ann, ben):
    host = f"blog.{uuid4().hex[:8]}.example"
    await domain_queries.upsert_domain_metadata(pool, host)
    await batch_insert_scraped_data(pool, [{
        "job_id": await ann.job(host.removeprefix("blog.")), "domain": host,
        "data_type": "article", "url": f"https://{host}/post", "title": "Post", "metadata": {},
        "org_id": ann.org_id, "user_id": ann.user_id}])

    assert [d["domain"] for d in (await ann.http.get("/api/domains")).json()] == [host]
    assert (await ben.http.get("/api/domains")).json() == []


# --- job boards


async def test_postings_are_saved_for_the_caller_whatever_the_body_says(
        monkeypatch, pool, ann, ben):
    from src.services.job_boards import BoardResult, JobPosting

    async def board(_provider, token):
        return BoardResult(provider="lever", board_token=token, postings=[JobPosting(
            provider="lever", board_token=token, external_id="1", title="Engineer",
            url="https://jobs.example/1")])

    monkeypatch.setattr("src.api.routes.jobs_boards.fetch_board", board)
    answer = await ben.http.post("/api/jobs/board", json={
        "provider": "lever", "token": "acme", "persist": True, "org_id": str(ann.org_id)})

    assert answer.json()["persisted"] == 1, answer.text
    assert await ann.titles() == []
    assert len(await ben.titles()) == 1


# --- small things


async def test_signal_types_and_proxy_health(ann, admin, monkeypatch):
    from src.server import app

    types = await ann.http.get("/api/signals/types")
    assert types.status_code == 200
    assert isinstance(types.json()[0]["config_schema"], dict)
    async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:3000") as nobody:
        assert (await nobody.get("/api/signals/types")).status_code == 401
        assert (await nobody.get("/api/health/proxies")).status_code == 401
    assert (await ann.http.get("/api/health/proxies")).status_code == 403


# --- MCP


def _call(request) -> SimpleNamespace:
    """The part of a tool call's context that says who is asking."""
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def _signed_in(member) -> SimpleNamespace:
    """A call that went through the API key check, with a key of this member."""
    from src.mcp_server import _ApiKeyGate

    key = f"ls_{uuid4().hex}"
    await member.pool.execute(
        "INSERT INTO api_keys (org_id, user_id, name, key_hash) VALUES ($1, $2, 'test', $3)",
        member.org_id, member.user_id, hashlib.sha256(key.encode()).hexdigest())
    seen = []

    async def app(scope, _receive, _send):
        seen.append(scope)

    await _ApiKeyGate(app)(
        {"type": "http", "headers": [(b"x-api-key", key.encode())]}, None, None)
    return _call(SimpleNamespace(scope=seen[0], headers={"x-api-key": key}))


async def test_mcp_tools_work_on_the_key_owners_jobs(pool, queue, ann, ben):
    from src import mcp_server as mcp

    as_ann, as_ben = await _signed_in(ann), await _signed_in(ben)
    job_id = json.loads(await mcp.submit_scrape_job(as_ann, "mcp.example"))["job_id"]
    job = await get_job(pool, UUID(job_id))
    assert (job.org_id, job.user_id) == (ann.org_id, ann.user_id)
    await ann.save("Ann's", job.id)

    assert json.loads(await mcp.get_job_status(as_ann, job_id))["data_count"] == 1
    assert json.loads(await mcp.get_scrape_results(as_ann, job_id))["total_records"] == 1
    assert json.loads(await mcp.get_job_status(as_ben, job_id)) == {"error": "Job not found"}
    assert json.loads(await mcp.get_scrape_results(as_ben, job_id)) == {"error": "Job not found"}

    found = json.loads(await mcp.discover_and_scrape(as_ann, "crm"))["discovery_id"]
    assert json.loads(await mcp.get_discovery_status(as_ann, found))["query"] == "crm"
    assert "error" in json.loads(await mcp.get_discovery_status(as_ben, found))

    await domain_queries.upsert_domain_metadata(pool, "mcp.example")
    assert "mcp.example" in await mcp.list_scraped_domains(as_ann)
    assert json.loads(await mcp.list_scraped_domains(as_ben))["domains"] == []


async def test_a_transcript_uses_the_callers_own_proxy(pool, ann, ben, monkeypatch):
    from src import mcp_server as mcp

    used = []

    async def metadata(_video, proxy_url=None):
        return {}

    def transcript(_video, languages=None, proxy_url=None):
        used.append(proxy_url)
        return {"transcript_text": "", "language": "", "language_code": "", "is_generated": False,
                "duration_seconds": 0, "segment_count": 0, "segments": []}

    monkeypatch.setattr("src.services.youtube.fetch_video_metadata", metadata)
    monkeypatch.setattr("src.services.youtube.fetch_transcript", transcript)
    await pool.execute("UPDATE organizations SET proxy_url = 'http://default.example' "
                       "WHERE slug = 'default'")
    await pool.execute(
        "UPDATE organizations SET proxy_url = 'http://ann.example' WHERE id = $1", ann.org_id)
    for call in (await _signed_in(ann), await _signed_in(ben), _call(None),
                 _call(SimpleNamespace(scope={}, headers={}))):
        await mcp.extract_youtube_transcript(call, "https://youtu.be/abc12345678")
    assert used == ["http://ann.example", None, "http://default.example", None]


async def test_old_schedules_get_their_person(pool, ann):
    """Migration 038: the last to scrape the site, or the only person there is."""
    colleague = await _member(pool, ann.org_id)
    alone = await _member(pool)
    gone = await _member(pool, alone.org_id)
    await pool.execute("UPDATE users SET is_active = FALSE WHERE id = $1", gone.user_id)
    await ann.job("scraped.example")
    await colleague.job("scraped.example")
    await gone.job("alone.example")
    for org, domain in ((ann.org_id, "scraped.example"), (ann.org_id, "unclear.example"),
                        (alone.org_id, "alone.example")):
        await pool.execute(
            "INSERT INTO tracked_domains (org_id, domain) VALUES ($1, $2)", org, domain)
    for org in (ann.org_id, alone.org_id):
        await pool.execute(
            "INSERT INTO tracked_searches (id, org_id, query, data_types) "
            "VALUES ($1, $2, 'crm', '{article}')",
            uuid4(), org)

    sql = (Path(__file__).parents[3]
           / "src/db/migrations/038_owners_of_old_schedules.sql").read_text()
    await pool.execute(sql)

    owners = dict(await pool.fetch(
        "SELECT domain, user_id FROM tracked_domains WHERE domain = ANY($1)",
        ["scraped.example", "unclear.example", "alone.example"]))
    assert owners == {"scraped.example": colleague.user_id, "unclear.example": None,
                      "alone.example": alone.user_id}
    searches = dict(await pool.fetch(
        "SELECT org_id, user_id FROM tracked_searches WHERE org_id = ANY($1)",
        [ann.org_id, alone.org_id]))
    assert searches == {ann.org_id: None, alone.org_id: alone.user_id}


async def test_mcp_without_a_key_refuses_jobs_and_stdio_is_the_operator(pool, queue, ann):
    from src import mcp_server as mcp

    open_http = _call(SimpleNamespace(scope={}, headers={}))
    for tool, args in ((mcp.submit_scrape_job, ("a.example",)),
                       (mcp.list_scraped_domains, ()),
                       (mcp.scrape_linkedin_search, ("https://www.linkedin.com/sales/x",))):
        with pytest.raises(mcp.NotSignedInError):
            await tool(open_http, *args)

    stdio = _call(None)
    job_id = json.loads(await mcp.submit_scrape_job(stdio, "operator.example"))["job_id"]
    default = await pool.fetchval("SELECT id FROM organizations WHERE slug = 'default'")
    assert (await get_job(pool, UUID(job_id))).org_id == default
    assert json.loads(await mcp.get_job_status(stdio, str(await ann.job())))["status"] == "pending"
