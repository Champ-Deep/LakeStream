/* The Collect screens: a task in, rows with their proof out. */
(() => {
  const count = (n, one, many = `${one}s`) => `${(n ?? 0).toLocaleString('en')} ${n === 1 ? one : many}`;
  const day = (value) => new Date(value).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' });
  const when = (value) => new Date(value).toLocaleString('en-GB', { day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit' });
  const host = (url) => { try { return new URL(url).hostname.replace(/^www\./, ''); } catch { return url; } };
  const isOpen = (status) => status === 'queued' || status === 'running';
  const statusWord = (status) => ({
    queued: 'Waiting', running: 'Collecting', done: 'Done', failed: 'Stopped early',
    cancelled: 'Stopped', expired: 'Erased',
  })[status] ?? '';
  const addressesIn = (text) => [...new Set((text.match(/https?:\/\/[^\s<>"]+/gi) ?? [])
    .map((url) => url.replace(/[.,;:!?)\]}']+$/, '')))].filter((url) => URL.canParse(url));
  const words = { count, day, when, host, statusWord };
  const EVERY = { day: 'every day', week: 'every week', month: 'every month' };

  const PAGE_PROBLEMS = {
    not_found: 'The page does not exist any more',
    blocked: 'The site does not let us read it',
    http_error: 'The site answered with an error',
    unreachable: 'The site could not be reached',
    no_text: 'The page has no text',
    timeout: 'The page took too long',
    not_public: 'The address is not on the public web',
    no_rows: 'Nothing on it fits your columns',
    other_page: 'It is about something else than the row that leads to it',
    needs_model: 'Reading pages like this is not available right now. Tell your admin',
    model_failed: 'We could not work out what is on it. Try again later',
    unreadable: 'The page is built in a way we cannot read',
  };

  async function ask(path, body) {
    let answer;
    try {
      answer = await fetch(`/api/collections${path}`, body === undefined ? {} : {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      });
    } catch {
      throw new Error('LakeStream could not be reached. Check your connection and try again.');
    }
    if (answer.status === 401) throw new Error('Your session ended. Sign in again.');
    const got = await answer.json().catch(() => null);
    if (answer.ok && got) return got;
    const detail = got?.detail ?? got?.error;
    throw new Error(typeof detail === 'string' ? detail : 'Something in the plan does not fit. Check it and try again.');
  }

  document.addEventListener('alpine:init', () => {
    Alpine.data('collectNew', () => ({
      ...words, every: EVERY,
      task: '', plan: null, planning: false, starting: false, error: null,
      list: [], listError: null, keys: 0, sent: { body: '', id: '' },
      examples: [
        { title: 'Compare prices', task: 'Every plan of the five biggest email marketing tools: tool, plan, monthly price and contact limit' },
        { title: 'Build a list', task: 'Private hospitals in Pune: name, address, number of beds and website' },
        { title: 'Only an address', task: 'https://books.toscrape.com' },
      ],

      async init() {
        const asked = new URLSearchParams(location.search);
        this.task = (asked.get('task') ?? '').slice(0, 2000);
        if (asked.get('again')) await this.again(asked.get('again'), asked.has('open_rows'));
        await this.load();
      },
      async load() {
        try {
          this.list = (await ask('')).collections;
          this.listError = null;
          if (this.list.some((c) => isOpen(c.status))) setTimeout(() => this.load(), 10_000);
        } catch (e) { this.listError = e.message; }
      },
      /** The plan of an earlier collection, to start once more. */
      async again(id, openRows) {
        try {
          const at = `/${encodeURIComponent(id)}`;
          const [before, pages] = await Promise.all([ask(at), ask(`${at}/pages`)]);
          this.task = before.task;
          this.edit(before, pages.data.filter((p) => p.found_by === 'given').map((p) => p.url));
          Object.assign(this.plan, { max_rows: before.max_rows, max_pages: before.max_pages, follow_pages: before.follow_pages, open_rows: before.open_rows });
          if (openRows && !this.plan.open_rows) {
            this.plan.open_rows = true;
            // Room for the lists of last time and a page for each row.
            this.plan.max_rows = Math.max(1, Math.min(before.max_rows, before.rows, 200 - before.pages));
            this.plan.max_pages = Math.min(200, before.pages + this.plan.max_rows);
          }
        } catch (e) { this.error = e.message; }
      },
      /** ``plan.looked_at`` is what was seen on the page that the question names. */
      edit(plan, urls) {
        const heading = (name) => { const plain = name.replace(/_+/g, ' ').trim(); return plain.charAt(0).toUpperCase() + plain.slice(1); };
        this.plan = {
          name: plan.name, one_row_per_page: plan.one_row_per_page, follow_pages: true, open_rows: !!plan.open_rows,
          looked: plan.looked_at,
          columns: plan.columns.map((c) => ({ key: ++this.keys, name: heading(c.name), description: c.description, example: plan.looked_at?.examples[c.name] })),
          searches: plan.searches.map((text) => ({ key: ++this.keys, text })),
          pages: urls.join('\n'), max_rows: 200, max_pages: Math.max(20, Math.min(200, urls.length)),
        };
        this.openRows();
        window.scrollTo(0, 0);
      },
      /** What the page itself said, before anything is collected. */
      looked() {
        const { url, problem, rows } = this.plan.looked ?? {};
        if (!url) return '';
        if (problem) return `We tried ${host(url)} first. ${problem === 'no_rows' ? 'We found no list on it that fits' : PAGE_PROBLEMS[problem] ?? 'It could not be read'}. The columns below are a guess.`;
        return this.plan.one_row_per_page ? `We looked at ${host(url)}. These are the facts it gives.`
          : `We looked at ${host(url)} and found a list of ${count(rows, 'row')}. The first row is shown below each column.`;
      },
      /** What the first row has in a column, under the column's name. */
      sample(column) {
        if (column.example) return column.example;
        if (!this.plan.looked || this.plan.looked.problem || column.added) return '';
        return this.plan.open_rows ? 'Not in the list. We look on the page behind each row' : 'Not seen in the first look';
      },
      byHand() {
        this.error = null;
        this.edit({ name: this.task.trim().slice(0, 80), one_row_per_page: false, columns: [{ name: '', description: '' }], searches: [] }, addressesIn(this.task));
      },
      async makePlan() {
        if (this.planning || this.task.trim().length < 3) return;
        this.planning = true;
        this.error = null;
        try {
          const made = await ask('/plan', { task: this.task.trim() });
          this.edit(made, made.urls);
        } catch (e) { this.error = e.message; }
        this.planning = false;
      },
      hasAddress() { return addressesIn(this.task).length > 0; },
      pagesNote() {
        const skipped = this.plan.pages.split(/\s+/).find((part) => part && !/^https?:\/\//i.test(part));
        if (skipped) return `Start each address with https://. This one is skipped: ${skipped.slice(0, 60)}`;
        const urls = addressesIn(this.plan.pages);
        return urls.length ? count(urls.length, 'page') : 'Optional. One address on each line.';
      },
      /** What still has to be filled in, or nothing. */
      missing() {
        const names = this.plan.columns.map((c) => c.name.trim().toLowerCase()).filter(Boolean);
        if (!names.length) return 'Name at least one column.';
        if (new Set(names).size !== names.length) return 'Two columns have the same name.';
        const urls = addressesIn(this.plan.pages);
        if (!urls.length && !this.plan.searches.some((s) => s.text.trim().length > 1)) return 'Give a page or a web search.';
        if (urls.length > this.plan.max_pages) return `Most pages is lower than the ${urls.length} addresses you gave.`;
        return '';
      },
      /** Each row costs a page of its own, so the usual limits would leave most rows with gaps. */
      openRows() {
        const { open_rows, max_rows, max_pages } = this.plan;
        if (open_rows && max_rows === 200 && max_pages === 20) Object.assign(this.plan, { max_rows: 50, max_pages: 60 });
        if (!open_rows && max_rows === 50 && max_pages === 60) Object.assign(this.plan, { max_rows: 200, max_pages: 20 });
      },
      /** What the start will do, so that nobody has to guess. */
      reads() {
        const urls = addressesIn(this.plan.pages).length;
        const searches = this.plan.searches.filter((s) => s.text.trim().length > 1).length;
        const from = [urls && count(urls, 'address', 'addresses'), searches && `what ${count(searches, 'search', 'searches')} ${searches === 1 ? 'finds' : 'find'}`].filter(Boolean).join(' and ');
        const most = this.plan.follow_pages || this.plan.open_rows || searches ? this.plan.max_pages : Math.min(urls, this.plan.max_pages);
        return `Reads up to ${count(most, 'page')}, starting with ${from}${this.plan.open_rows ? ', then the page behind each row' : ''}. No step is paid.`;
      },
      async start() {
        if (this.starting || this.missing()) return;
        this.starting = true;
        this.error = null;
        const { name, one_row_per_page, follow_pages, open_rows, max_rows, max_pages } = this.plan;
        const body = {
          task: this.task.trim(), name: name.trim(), one_row_per_page, follow_pages, open_rows, max_rows, max_pages,
          columns: this.plan.columns.filter((c) => c.name.trim()).map((c) => ({ name: c.name.trim(), description: c.description.trim() })),
          searches: this.plan.searches.map((s) => s.text.trim()).filter((text) => text.length > 1),
          urls: addressesIn(this.plan.pages),
        };
        // The same plan sent twice is one collection. A changed plan is a new one.
        const text = JSON.stringify(body);
        if (this.sent.body !== text) {
          const id = [...crypto.getRandomValues(new Uint8Array(16))].map((n) => n.toString(16).padStart(2, '0')).join('');
          this.sent = { body: text, id };
        }
        try {
          location.href = `/collect/${(await ask('', { ...body, request_id: this.sent.id })).id}`;
        } catch (e) {
          this.error = e.message;
          this.starting = false;
        }
      },
    }));

    Alpine.data('collectOne', (id) => ({
      ...words, every: EVERY, asking: false, changes: null, moreChanges: null,
      id, data: null, rows: [], pages: [], cursor: '', error: null, stopping: false,
      tab: 'rows', find: '', sort: { name: null, down: false }, room: 100, cell: null, from: null, waits: 0,

      init() {
        this.load();
        document.addEventListener('visibilitychange', () => { if (!document.hidden && this.busy()) this.load(); });
      },
      going() { return isOpen(this.data?.status); },
      total() { return this.data?.watch?.rows ?? this.data?.rows ?? 0; },
      gap() { return this.going() && this.data.open_rows ? 'Not found yet' : 'Not on the page'; },
      busy() { return this.going() || this.data?.watch?.checking; },
      async load() {
        clearTimeout(this.timer);
        if (this.loading) return;
        this.loading = true;
        try {
          const [before, wasGoing] = [this.data?.watch, this.going()];
          this.data = await ask(`/${id}`);
          // A check that ended can have changed any row.
          if (before?.checking && !this.data.watch?.checking) await this.fresh();
          // Rows that are already here get more columns while their own pages are read.
          if (this.data.open_rows && wasGoing && this.rows.length) await this.reload();
          else await this.loadRows();
          if (this.tab === 'pages' || this.going() || this.data.pages_failed) this.pages = (await ask(`/${id}/pages`)).data;
          this.error = null;
        } catch (e) { this.error = e.message; }
        this.loading = false;
        // Often at first, then more slowly. Not at all while nobody looks.
        if ((this.busy() || this.error) && !document.hidden) {
          this.timer = setTimeout(() => this.load(), Math.min(4_000 + 500 * this.waits++, 12_000));
        }
      },
      async fresh() {
        [this.rows, this.cursor, this.changes] = [[], '', null];
        if (this.tab === 'changes') await this.loadChanges();
      },
      async reload() {
        const rows = [];
        for (let cursor = ''; cursor !== null;) {
          const part = await ask(`/${id}/rows?cursor=${encodeURIComponent(cursor)}`);
          rows.push(...part.data);
          if (part.next_cursor) this.cursor = part.next_cursor;
          cursor = part.next_cursor;
        }
        this.rows = rows;
      },
      async loadRows() {
        const known = new Set(this.rows.map((row) => row.id));
        for (;;) {
          // The last part is asked for again until it is full, because rows are still added to it.
          const part = await ask(`/${id}/rows?cursor=${encodeURIComponent(this.cursor)}`);
          this.rows.push(...part.data.filter((row) => !known.has(row.id)));
          if (!part.next_cursor) return;
          this.cursor = part.next_cursor;
        }
      },
      get lastPage() { return this.pages.filter((p) => p.fetched_at).sort((a, b) => (a.fetched_at < b.fetched_at ? 1 : -1))[0]?.url; },
      progress() {
        const { pages = 0, pages_read = 0, pages_failed = 0, rows = 0, max_rows = 1 } = this.data ?? {};
        return Math.max(4, Math.min(100, 100 * Math.max(pages ? (pages_read + pages_failed) / pages : 0, rows / max_rows)));
      },
      note() {
        const c = this.data;
        if (!c) return '';
        if (c.watch && c.status === 'expired') return '';
        if (c.status === 'expired') return 'The rows were erased 30 days after it finished. Start it again to get fresh ones.';
        if (c.status === 'cancelled') return c.rows ? 'You stopped it. The rows it had found are kept.' : 'You stopped it before it found any rows.';
        if (c.problem === 'search_unavailable') return 'The web search did not answer. Give the pages yourself, or try again later.';
        if (c.problem === 'nothing_found') return 'The searches found no pages. Try other searches, or give the pages yourself.';
        if (c.problem === 'interrupted') return 'The server stopped in the middle. Start it again to get every row.';
        if (c.status === 'failed') return 'It ended early because of a problem on our side.';
        if (c.status !== 'done') return '';
        if (c.limit_reached === 'rows') return `It stopped at your limit of ${count(c.max_rows, 'row')}. There may be more to find.`;
        if (c.limit_reached === 'pages') return `It stopped at your limit of ${count(c.max_pages, 'page')}. There may be more to find.`;
        if (c.limit_reached === 'row_pages') return 'The list was read, but the limits did not leave room for every row\'s own page, so some rows have gaps.';
        if (c.limit_reached === 'time') return 'It stopped at the time limit. There may be more to find.';
        return '';
      },
      /** Rows with gaps whose own page may have the rest. */
      toOpen() {
        const { status, watch, rows_to_open = 0, pages = 0 } = this.data ?? {};
        // A collection reads at most 200 pages, the lists included.
        return status === 'done' && !watch && 200 - pages >= Math.min(rows_to_open, 10) ? rows_to_open : 0;
      },
      async stop() {
        this.stopping = true;
        try { this.data = await ask(`/${id}/stop`, {}); await this.loadRows(); } catch (e) { this.error = e.message; }
        this.stopping = false;
      },
      /** ``path``: watch, watch/check or watch/stop. */
      async setWatch(path, body = {}) {
        if (this.asking) return;
        this.asking = true;
        this.error = null;
        try {
          this.data = await ask(`/${id}/${path}`, body);
          this.waits = 0;
          await this.load();
        } catch (e) { this.error = e.message; }
        this.asking = false;
      },
      watched() { return this.data?.watch?.status === 'active'; },
      /** What the last check found, in one sentence. */
      lastCheck() {
        const { checking, last_check: last, problem } = this.data?.watch ?? {};
        if (checking) return 'Reading the pages again now.';
        if (problem === 'no_rows') return 'It stopped by itself: five checks in a row found no rows. The site may have changed or closed.';
        if (problem) return 'It stopped by itself because this server lost its access. Tell your admin.';
        if (!last) return '';
        if (last.problem) return `The check on ${when(last.at)} found no rows, so nothing was compared.`;
        const parts = [['added', 'new'], ['changed', 'changed'], ['gone', 'gone']]
          .filter(([kind]) => last[kind]).map(([kind, word]) => `${last[kind].toLocaleString('en')} ${word}`);
        const missed = last.unconfirmed ? ` ${count(last.unconfirmed, 'row')} did not show up but may still be there.` : '';
        return `Last checked on ${when(last.at)}: ${parts.join(', ') || 'nothing changed'}.${missed}`;
      },
      async loadChanges(cursor = '') {
        const got = await ask(`/${id}/changes?cursor=${encodeURIComponent(cursor)}`);
        this.changes = [...(cursor ? this.changes : []), ...got.data];
        this.moreChanges = got.next_cursor;
      },
      changeWord: (kind) => ({ added: 'New', changed: 'Changed', gone: 'Gone' })[kind],
      changeName(change) {
        const cells = change.after ?? change.before;
        const keys = this.data.watch?.key_columns ?? [];
        return (keys.length ? keys : this.names().slice(0, 1)).map((name) => cells[name]?.value).filter(Boolean).join(', ') || 'No name';
      },
      /** The columns to show under a change: the changed ones, or what else is known of the row. */
      changeColumns(change) {
        if (change.kind === 'changed') return change.columns;
        const cells = change.after ?? change.before;
        return this.names().filter((name) => cells[name] && !this.data.watch?.key_columns.includes(name)).slice(0, 4);
      },
      async show(tab) {
        this.tab = tab;
        if (tab === 'changes' && !this.changes) try { await this.loadChanges(); } catch (e) { this.error = e.message; }
        if (tab === 'pages') try { this.pages = (await ask(`/${id}/pages`)).data; } catch (e) { this.error = e.message; }
      },
      pageWord(page) {
        if (page.status === 'waiting') return 'Waiting';
        if (page.status === 'failed') return PAGE_PROBLEMS[page.problem] ?? 'The page could not be read';
        return page.found_by === 'row' ? 'Added to a row' : count(page.rows, 'row');
      },

      /** The sites with pages that gave nothing, and why, most pages first. */
      gaps() {
        const found = {};
        for (const page of this.pages.filter((p) => p.status === 'failed')) {
          const gap = found[`${host(page.url)} ${page.problem}`] ??= { host: host(page.url), why: this.pageWord(page), pages: 0 };
          gap.pages += 1;
        }
        return Object.values(found).sort((a, b) => b.pages - a.pages);
      },

      names() { return this.data?.columns.map((c) => c.name) ?? []; },
      sortBy(name) {
        this.sort = this.sort.name !== name ? { name, down: false } : this.sort.down ? { name: null, down: false } : { name, down: true };
      },
      matching() {
        const find = this.find.trim().toLowerCase();
        const rows = find ? this.rows.filter((row) => Object.values(row.cells).some((c) => c?.value.toLowerCase().includes(find))) : this.rows;
        const { name, down } = this.sort;
        if (!name) return rows;
        const value = (row) => row.cells[name]?.value ?? '';
        const number = (text) => (/^[^\d]{0,4}\d[\d,.]*/.test(text) ? parseFloat(text.replace(/[^\d.]/g, '')) : NaN);
        return [...rows].sort((a, b) => {
          const [x, y] = [value(a), value(b)];
          if (!x || !y) return x ? -1 : y ? 1 : 0;  // empty ones last, both ways
          const [m, n] = [number(x), number(y)];
          return (Number.isNaN(m) || Number.isNaN(n) ? x.localeCompare(y, 'en', { numeric: true }) : m - n) * (down ? -1 : 1);
        });
      },
      shown() { return this.matching().slice(0, this.room); },

      open(row, column, from) {
        this.from = from;
        this.cell = { row, column, ...row.cells[column] };
        document.body.style.overflow = 'hidden';
        this.$nextTick(() => this.$refs.proof.focus());
      },
      close() {
        if (!this.cell) return;
        this.cell = null;
        document.body.style.overflow = '';
        this.from?.focus();
      },
      keepInside(event) {
        const stops = [...this.$refs.proof.querySelectorAll('a, button')];
        const edge = event.shiftKey ? stops[0] : stops.at(-1);
        if (document.activeElement === edge || document.activeElement === this.$refs.proof && event.shiftKey) {
          event.preventDefault();
          (event.shiftKey ? stops.at(-1) : stops[0]).focus();
        }
      },
      /** The quote, with the value marked in it. Both are text from a web page, so they are escaped. */
      proof() {
        if (!this.cell) return '';
        const safe = (text) => { const span = document.createElement('span'); span.textContent = text; return span.innerHTML; };
        const { quote, value } = this.cell;
        const at = quote.toLowerCase().indexOf(value.toLowerCase());
        if (at < 0) return safe(quote);
        return `${safe(quote.slice(0, at))}<mark>${safe(quote.slice(at, at + value.length))}</mark>${safe(quote.slice(at + value.length))}`;
      },
    }));
  });
})();
