// LakeStream ChampSet adapter on Cloudflare: Worker in front, Container behind.
//
// The Worker refuses calls without the right API key before a container is
// woken, then forwards to one of INSTANCE_COUNT container instances. Each
// container runs Dockerfile.adapter (uvicorn src.adapter.app:app on 8080).
import { DurableObject } from "cloudflare:workers";

interface Env {
	ADAPTER: DurableObjectNamespace<Adapter>;
	ADAPTER_API_TOKEN: string;
	BRIGHTDATA_PROXY_URL?: string;
	INSTANCE_COUNT?: string;
	INSTANCE_TYPE?: string;
}

const PORT = 8080;
const INSTANCE_TYPES = [
	"lite", "basic", "standard-1", "standard-2", "standard-3", "standard-4",
] as const;
type InstanceType = (typeof INSTANCE_TYPES)[number];

function instanceType(value: string | undefined): InstanceType {
	return (INSTANCE_TYPES as readonly string[]).includes(value ?? "")
		? (value as InstanceType)
		: "standard-1";
}
const INACTIVITY_TIMEOUT_MS = 10 * 60 * 1000; // sleep after 10 idle minutes

export class Adapter extends DurableObject<Env> {
	private starting: Promise<void> | undefined;

	constructor(ctx: DurableObjectState, env: Env) {
		super(ctx, env);
		const container = ctx.container!;
		if (container.running) {
			void ctx.blockConcurrencyWhile(() =>
				container.setInactivityTimeout(INACTIVITY_TIMEOUT_MS),
			);
		}
	}

	async fetch(request: Request): Promise<Response> {
		// Concurrent requests share one startup and readiness check.
		this.starting ??= this.startAndWaitForPort().finally(() => {
			this.starting = undefined;
		});
		await this.starting;

		const url = new URL(request.url);
		url.protocol = "http:";
		url.host = "container";
		const forwarded = new Request(url, request);
		forwarded.headers.delete("host");
		return this.ctx.container!.getTcpPort(PORT).fetch(forwarded);
	}

	private async startAndWaitForPort(): Promise<void> {
		const container = this.ctx.container!;
		if (!container.running) {
			const env: Record<string, string> = {
				SERVICE_MODE: "adapter",
				PORT: String(PORT),
				ADAPTER_API_TOKEN: this.env.ADAPTER_API_TOKEN,
			};
			if (this.env.BRIGHTDATA_PROXY_URL) {
				env.BRIGHTDATA_PROXY_URL = this.env.BRIGHTDATA_PROXY_URL;
			}
			container.start({
				image: container.images.base,
				instance: instanceType(this.env.INSTANCE_TYPE),
				enableInternet: true, // the scraper fetches public websites
				env,
			});
		}
		await container.setInactivityTimeout(INACTIVITY_TIMEOUT_MS);

		// start() returns before the server is up; Chromium images take a while.
		const port = container.getTcpPort(PORT);
		let lastError: unknown;
		for (let attempt = 0; attempt < 300; attempt++) {
			try {
				const response = await port.fetch("http://container/health", {
					signal: AbortSignal.timeout(1000),
				});
				await response.body?.cancel();
				if (response.ok) return;
				lastError = new Error(`Health check returned ${response.status}`);
			} catch (error) {
				lastError = error;
			}
			await scheduler.wait(200);
		}
		throw new Error(`Container did not become ready on port ${PORT}`, {
			cause: lastError,
		});
	}
}

function keyFrom(request: Request): string {
	const direct = request.headers.get("X-API-Key");
	if (direct) return direct;
	const auth = request.headers.get("Authorization") || "";
	return auth.startsWith("Bearer ") ? auth.slice(7) : "";
}

function sameKey(a: string, b: string): boolean {
	// Length-independent comparison so a wrong key leaks nothing by timing.
	const enc = new TextEncoder();
	const x = enc.encode(a);
	const y = enc.encode(b);
	let diff = x.length ^ y.length;
	for (let i = 0; i < Math.max(x.length, y.length); i++) {
		diff |= (x[i] ?? 0) ^ (y[i] ?? 0);
	}
	return diff === 0;
}

export default {
	async fetch(request: Request, env: Env): Promise<Response> {
		const { pathname } = new URL(request.url);
		if (pathname === "/health") {
			return Response.json({ status: "ok", service: "lakestream-adapter-worker" });
		}
		if (!env.ADAPTER_API_TOKEN) {
			return Response.json({ detail: "ADAPTER_API_TOKEN is not set" }, { status: 503 });
		}
		if (!sameKey(keyFrom(request), env.ADAPTER_API_TOKEN)) {
			return Response.json({ detail: "Invalid or missing API key" }, { status: 401 });
		}
		const count = Math.max(1, Number(env.INSTANCE_COUNT || "2"));
		const index = Math.floor(Math.random() * count);
		return env.ADAPTER.getByName(`instance-${index}`).fetch(request);
	},
} satisfies ExportedHandler<Env>;
