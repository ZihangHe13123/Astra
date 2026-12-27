import { randomUUID } from "node:crypto";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { existsSync, mkdirSync, readFileSync, realpathSync, statSync, writeFileSync } from "node:fs";
import { basename, extname, join, resolve, sep } from "node:path";
import type { DesktopEvent } from "../bridge.js";
import { PHONE_INVOKE_METHODS, type PhoneInvokeMethod, type PhoneStreamControl } from "../phone-protocol.js";
import { PhoneAuthError, type PhoneDevices } from "./phone-devices.js";

const AUTH_BODY_LIMIT = 16 * 1024;
const INVOKE_BODY_LIMIT = 2 * 1024 * 1024;
/** One photo or file a phone hands over for a conversation. */
export const UPLOAD_LIMIT = 25 * 1024 * 1024;
const STREAM_BACKLOG_LIMIT = 8 * 1024 * 1024;
/** What is kept for a phone to catch up: a count, and bytes, since one `history` event can be several MiB. */
const REPLAY_EVENTS = 4000;
const REPLAY_BYTES = STREAM_BACKLOG_LIMIT;
/** How long answers already under way get to finish when the gateway stops. */
const STOP_GRACE_MS = 1000;
const HEARTBEAT_MS = 20_000;
const STREAM_FLUSH_DELAYS_MS = [40, 350];
const WIPING = "正在清除数据，请稍后再试。";
const WIPED = "数据刚清除过，这一步没有执行。请在重新载入后再试。";
/** How long a wipe waits for phones' calls already running before it gives up. */
const HOLD_WAIT_MS = 30_000;
const TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8", ".json": "application/json", ".webmanifest": "application/manifest+json",
  ".png": "image/png", ".svg": "image/svg+xml", ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
  ".ico": "image/x-icon", ".wasm": "application/wasm", ".bcmap": "application/octet-stream", ".pfb": "application/octet-stream",
};
// The renderer's own policy, without frames: model-written cards would share the app's origin here.
const PAGE_POLICY = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
  + "img-src 'self' data: blob: https:; connect-src 'self'; worker-src 'self' blob:; manifest-src 'self'; frame-src 'none'; "
  + "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
// An app, not a page: no zooming, edge to edge, the status bar in the app's colours.
const PHONE_HEAD = '<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover"/>'
  + '<meta name="theme-color" content="#ffffff" media="(prefers-color-scheme: light)"/><meta name="theme-color" content="#18181b" media="(prefers-color-scheme: dark)"/>'
  + '<meta name="apple-mobile-web-app-capable" content="yes"/><meta name="mobile-web-app-capable" content="yes"/><meta name="apple-mobile-web-app-status-bar-style" content="default"/>'
  + '<meta name="apple-mobile-web-app-title" content="Astra"/><link rel="manifest" href="./manifest.webmanifest"/>'
  + '<link rel="apple-touch-icon" href="./phone/icon-180.png"/><script src="./phone/bridge.js"></script>';

type Stream = { deviceId: string; response: ServerResponse; flushes?: ReturnType<typeof setTimeout>[] };
export type PhoneInvoke = (deviceId: string, method: PhoneInvokeMethod, args: unknown[]) => Promise<unknown> | unknown;
export type PhoneGatewayOptions = {
  /** The phone's own files (dist/phone): the bridge script, manifest, service worker and icons. */
  staticRoot: string;
  /** The desktop renderer (dist/renderer), which the phone runs as its interface. */
  rendererRoot: string;
  /** Speech handed to a phone, one WAV file per unit (agent/speech/player.py PhonePlayer). */
  audioRoot: string;
  /** Answers a paired phone's calls; the desktop process owns sessions and their rules. */
  invoke: PhoneInvoke;
  port: number;
  /** Where photos and files a phone sends are kept, one folder a day; none: the phone cannot send files. */
  uploadRoot?: string;
  /** Told of each file a phone sent, for the audit log. */
  uploaded?: (deviceId: string, path: string, bytes: number) => void;
};

/**
 * Serves paired phones from the desktop process, so a phone runs the same interface on the same
 * live sessions as the window. It listens on loopback only; `tailscale serve` puts HTTPS on the
 * tailnet in front of it.
 */
export class PhoneGateway {
  private server?: Server;
  private streams = new Set<Stream>();
  private heartbeat?: ReturnType<typeof setInterval>;
  private boundPort = 0;
  private seq = 0;
  /** Names this run of the gateway: after the desktop restarts or the gateway stops, numbers from before mean nothing. */
  private instance = randomUUID();
  private recent: { seq: number; text: string; bytes: number }[] = [];
  private recentBytes = 0;
  /** A wipe is running: phones' uploads and calls are refused until it ends. */
  private held = false;
  /** Changed when a wipe starts or ends: an upload or call begun before then is not carried out. */
  private epoch = 0;
  /** Phones' calls handed to the desktop and not yet answered: a wipe waits for them. */
  private calls = new Set<Promise<unknown>>();
  private stopRevoked: () => void;

  constructor(private readonly devices: PhoneDevices, private readonly options: PhoneGatewayOptions) {
    this.stopRevoked = devices.onRevoked(deviceId => {
      for (const stream of [...this.streams]) if (stream.deviceId === deviceId) this.close(stream);
    });
  }

  get running() { return !!this.server?.listening; }
  get port() { return this.boundPort || this.options.port; }

  async start(): Promise<number> {
    if (this.server?.listening) return this.boundPort;
    const server = createServer((request, response) => { void this.handle(request, response); });
    await new Promise<void>((done, fail) => {
      server.once("error", fail);
      server.listen(this.options.port, "127.0.0.1", () => { server.off("error", fail); done(); });
    });
    this.server = server;
    const address = server.address();
    this.boundPort = typeof address === "object" && address ? address.port : this.options.port;
    this.heartbeat = setInterval(() => { for (const stream of this.streams) this.write(stream, ": ping\n\n"); }, HEARTBEAT_MS);
    return this.boundPort;
  }

  async stop() {
    clearInterval(this.heartbeat); this.heartbeat = undefined;
    for (const stream of [...this.streams]) this.close(stream);
    const server = this.server; this.server = undefined; this.boundPort = 0;
    // Nothing is kept for a phone while none can connect; one resuming from before reloads.
    this.forget();
    if (!server) return;
    // A browser opens connections ahead of use, and closing alone waits for them for as long as it keeps them.
    const rest = setTimeout(() => server.closeAllConnections(), STOP_GRACE_MS);
    await new Promise<void>(done => server.close(() => done()));
    clearTimeout(rest);
  }

  dispose() { this.stopRevoked(); return this.stop(); }

  /** Called with every event the window gets. Appshot state is the window's own and is not sent. */
  publish(event: DesktopEvent) {
    if ("appshot" in event || !this.running) return;
    const seq = ++this.seq;
    const text = `id: ${seq}\ndata: ${JSON.stringify(event)}\n\n`;
    const bytes = Buffer.byteLength(text);
    // Kept so a phone that briefly lost its connection gets what it missed instead of starting over.
    this.recent.push({ seq, text, bytes });
    this.recentBytes += bytes;
    let drop = 0;
    while (this.recent.length - drop > REPLAY_EVENTS || this.recentBytes > REPLAY_BYTES) this.recentBytes -= this.recent[drop++].bytes;
    if (drop) this.recent.splice(0, drop);
    for (const stream of this.streams) this.write(stream, text);
  }

  /**
   * The person's data was wiped (`astra data wipe`): nothing from before is replayed, and every phone,
   * connected now or resuming later, reloads.
   */
  reset() {
    for (const stream of [...this.streams]) { stream.response.write(control({ reload: true })); this.close(stream); }
    this.forget();
    this.epoch++;
  }

  /**
   * A wipe is starting: until `release()`, phones' uploads and calls are refused, and an upload still arriving
   * is not kept, so nothing lands in (or is read from) the folders being deleted. Resolves once the calls
   * already handed to the desktop have finished; rejects if they take longer than `wait`.
   */
  async hold(wait = HOLD_WAIT_MS) {
    this.held = true; this.epoch++;
    const running = Promise.all([...this.calls].map(call => call.then(() => undefined, () => undefined)));
    let timer: ReturnType<typeof setTimeout> | undefined;
    const late = new Promise<boolean>(done => { timer = setTimeout(() => done(true), wait); });
    try { if (await Promise.race([running.then(() => false), late])) throw new Error("手机上的操作还没做完，请稍后再清除。"); }
    finally { clearTimeout(timer); }
  }

  release() { this.held = false; }

  /** Drops what was kept for replay and names a new run, so no phone resumes from a position before it. */
  private forget() {
    this.recent = []; this.recentBytes = 0; this.seq = 0;
    this.instance = randomUUID();
  }

  private async handle(request: IncomingMessage, response: ServerResponse) {
    try {
      response.setHeader("X-Content-Type-Options", "nosniff");
      response.setHeader("Referrer-Policy", "no-referrer");
      // A browser page on another site could resolve a name to 127.0.0.1; only these hosts are ours.
      if (!allowedHost(request.headers.host)) return send(response, 421, { error: "Unknown host" });
      const url = new URL(request.url || "/", "http://phone.invalid");
      if (url.pathname.startsWith("/api/")) {
        if (!sameOrigin(request)) return send(response, 403, { error: "Cross-origin request" });
        return await this.api(url, request, response);
      }
      if (request.method !== "GET" && request.method !== "HEAD") return send(response, 405, { error: "Method not allowed" });
      return this.file(url.pathname, response);
    } catch (error) {
      if (!response.headersSent) send(response, error instanceof PhoneAuthError ? 403 : 400, { error: error instanceof Error ? error.message : String(error) });
      else response.destroy();
    }
  }

  private async api(url: URL, request: IncomingMessage, response: ServerResponse) {
    const path = url.pathname;
    if (path === "/api/events" && request.method === "GET") return this.events(url, request, response);
    if (path.startsWith("/api/voice/") && request.method === "GET") return this.voice(path.slice("/api/voice/".length), request, response);
    if (request.method !== "POST") return send(response, 405, { error: "Method not allowed" });
    if (path === "/api/upload") {
      const deviceId = this.bearer(request);
      if (!deviceId) return send(response, 401, { error: "Sign in again" });
      if (!this.options.uploadRoot) return send(response, 404, { error: "Not found" });
      if (this.held) { request.resume(); return send(response, 503, { error: WIPING }); }
      const saved = await this.saveUpload(request, uploadName(request.headers["x-astra-file-name"]));
      if (!saved) return this.wipedMeanwhile(response);
      this.options.uploaded?.(deviceId, saved.path, saved.bytes);
      return send(response, 200, { path: saved.path });
    }
    if (path === "/api/invoke") {
      const deviceId = this.bearer(request);
      if (!deviceId) return send(response, 401, { error: "Sign in again" });
      if (this.held) { request.resume(); return send(response, 503, { error: WIPING }); }
      const epoch = this.epoch;
      const body = await readJson(request, INVOKE_BODY_LIMIT);
      const method = body.method as PhoneInvokeMethod;
      if (!PHONE_INVOKE_METHODS.includes(method)) return send(response, 400, { error: "Unsupported call" });
      const args = Array.isArray(body.args) ? body.args : [];
      // Asked again once the body is in: a wipe may have started, or even run to its end, while it arrived.
      if (this.held || epoch !== this.epoch) return this.wipedMeanwhile(response);
      const call = (async () => this.options.invoke(deviceId, method, args))();
      this.calls.add(call);
      try { return send(response, 200, { result: (await call) ?? null }); }
      catch (error) { return send(response, 400, { error: error instanceof Error ? error.message : String(error) }); }
      finally { this.calls.delete(call); }
    }
    const body = await readJson(request, AUTH_BODY_LIMIT);
    if (path === "/api/pair") {
      const device = this.devices.pair(body.code, body.name, body.publicKey);
      return send(response, 200, { deviceId: device.id, name: device.name });
    }
    if (path === "/api/challenge") return send(response, 200, { nonce: this.devices.challenge(body.deviceId) });
    if (path === "/api/session") return send(response, 200, this.devices.signIn(body.deviceId, body.nonce, body.signature));
    return send(response, 404, { error: "Not found" });
  }

  /**
   * Keeps what a phone sent under the day's folder, readable by this user alone, and says where; nothing
   * when a wipe started or ended while it arrived.
   */
  private async saveUpload(request: IncomingMessage, name: string): Promise<{ path: string; bytes: number } | undefined> {
    const epoch = this.epoch;
    let size = 0; const chunks: Buffer[] = [];
    for await (const chunk of request) {
      size += chunk.length;
      if (size > UPLOAD_LIMIT) throw new Error(`文件太大：一次最多 ${UPLOAD_LIMIT / 1024 / 1024} MB。`);
      chunks.push(chunk);
    }
    // Checked right before the write, which runs to its end before anything else can.
    if (this.held || epoch !== this.epoch) return undefined;
    const now = new Date(), pad = (value: number) => String(value).padStart(2, "0");
    const folder = join(this.options.uploadRoot!, `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`);
    mkdirSync(folder, { recursive: true, mode: 0o700 });
    const path = join(folder, `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}-${randomUUID().slice(0, 6)}-${name}`);
    writeFileSync(path, Buffer.concat(chunks), { mode: 0o600, flag: "wx" });
    return { path, bytes: size };
  }

  /** A request that arrived across a wipe: refused while it runs (503), and as stale once it has ended (409). */
  private wipedMeanwhile(response: ServerResponse) {
    return this.held ? send(response, 503, { error: WIPING }) : send(response, 409, { error: WIPED });
  }

  /** Whether this phone has the app open: its event stream is connected, so it needs no push. */
  isLive(deviceId: string): boolean {
    for (const stream of this.streams) if (stream.deviceId === deviceId) return true;
    return false;
  }

  private bearer(request: IncomingMessage): string | undefined {
    const token = /^Bearer ([A-Za-z0-9_-]{20,})$/.exec(request.headers.authorization || "")?.[1];
    return token ? this.devices.deviceForToken(token) : undefined;
  }

  private events(url: URL, request: IncomingMessage, response: ServerResponse) {
    const deviceId = this.bearer(request);
    if (!deviceId) return send(response, 401, { error: "Sign in again" });
    response.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-store",
      Connection: "keep-alive", "X-Accel-Buffering": "no" });
    const stream: Stream = { deviceId, response };
    // The response's close is the connection ending; a request's close can come as soon as its (empty) body is read.
    response.on("close", () => this.detach(stream));
    const after = url.searchParams.has("after") ? Number(url.searchParams.get("after")) : undefined;
    if (after !== undefined && Number.isSafeInteger(after)) {
      const missed = this.recent.filter(item => item.seq > after);
      // A position from another run (or a page from before positions named one) cannot be resumed here.
      const complete = url.searchParams.get("instance") === this.instance
        && (after === this.seq || (missed.length > 0 && missed[0].seq === after + 1));
      if (!complete) { this.write(stream, control({ reload: true })); response.end(); return; }
      for (const item of missed) this.write(stream, item.text);
    }
    this.streams.add(stream);
    this.write(stream, control({ ready: true, seq: this.seq, instance: this.instance }));
  }

  private voice(id: string, request: IncomingMessage, response: ServerResponse) {
    if (!this.bearer(request)) return send(response, 401, { error: "Sign in again" });
    const path = resolve(this.options.audioRoot, `${id}.wav`);
    if (!/^[a-f0-9]{32}$/.test(id) || !existsSync(path)) return send(response, 404, { error: "Not found" });
    response.writeHead(200, { "Content-Type": "audio/wav", "Cache-Control": "no-store" });
    response.end(readFileSync(path));
  }

  private write(stream: Stream, text: string) {
    // A phone that stopped reading is dropped; it reconnects and catches up or reloads.
    if (stream.response.writableLength > STREAM_BACKLOG_LIMIT) { this.close(stream); return; }
    stream.response.write(text);
    // WebKit can buffer the last packet. The first idle comment usually releases it,
    // but may travel in that same packet. Send one more after a longer quiet period.
    // Comments never increment seq or start more timers. refresh() also rearms a fired timer.
    if (text.startsWith(":")) return;
    if (stream.flushes) {
      for (const timer of stream.flushes) timer.refresh();
    } else {
      stream.flushes = STREAM_FLUSH_DELAYS_MS.map(delay => setTimeout(() => {
        if (this.streams.has(stream)) this.write(stream, ":\n\n");
      }, delay));
    }
  }

  private detach(stream: Stream) {
    for (const timer of stream.flushes ?? []) clearTimeout(timer);
    this.streams.delete(stream);
  }

  private close(stream: Stream) {
    this.detach(stream);
    stream.response.end();
  }

  private file(pathname: string, response: ServerResponse) {
    if (pathname === "/" || pathname === "/index.html") return this.page(response);
    // The phone's own files live under /phone; the manifest and service worker are served at the root for their scope.
    const own = pathname === "/sw.js" || pathname === "/manifest.webmanifest";
    const root = realpathSync(own || pathname.startsWith("/phone/") ? this.options.staticRoot : this.options.rendererRoot);
    const relative = decodeURIComponent(own ? pathname : pathname.startsWith("/phone/") ? pathname.slice("/phone".length) : pathname).replace(/^\/+/, "");
    const path = resolve(root, relative);
    if (!path.startsWith(root + sep) || !existsSync(path) || !statSync(path).isFile() || !realpathSync(path).startsWith(root + sep)) {
      return send(response, 404, { error: "Not found" });
    }
    const type = TYPES[extname(path)] || "application/octet-stream";
    response.writeHead(200, { "Content-Type": type,
      "Cache-Control": relative.startsWith("assets/") ? "public, max-age=31536000, immutable" : "no-cache" });
    response.end(readFileSync(path));
  }

  /** The renderer's page with the phone's bridge loaded first, so `window.astra` exists before the app starts. */
  private page(response: ServerResponse) {
    const html = readFileSync(resolve(this.options.rendererRoot, "index.html"), "utf8")
      .replace(/<meta name="viewport"[^>]*>/, "")
      .replace("<head>", `<head>${PHONE_HEAD}`);
    response.writeHead(200, { "Content-Type": TYPES[".html"], "Cache-Control": "no-cache", "Content-Security-Policy": PAGE_POLICY });
    response.end(html);
  }
}

function control(message: PhoneStreamControl) { return `data: ${JSON.stringify(message)}\n\n`; }

function allowedHost(header: string | undefined): boolean {
  if (!header) return false;
  const host = header.replace(/:\d+$/, "").toLowerCase();
  return host === "127.0.0.1" || host === "localhost" || host === "[::1]" || /^[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net$/.test(host);
}

/** Same-origin fetches may omit Origin; one that is sent must be this host. */
function sameOrigin(request: IncomingMessage): boolean {
  const origin = request.headers.origin;
  if (!origin) return true;
  try { return new URL(origin).host === request.headers.host; } catch { return false; }
}

/** A file name a phone sent, made safe to keep: no folders, no control characters, a bounded length. */
export function uploadName(header: string | string[] | undefined): string {
  let name = Array.isArray(header) ? header[0] : header || "";
  try { name = decodeURIComponent(name); } catch { /* sent unencoded */ }
  name = basename(name.replace(/\\/g, "/")).replace(/[\u0000-\u001f\u007f"]/g, "").trim();
  if (!name || name === "." || name === "..") return "file";
  const extension = extname(name).slice(0, 16);
  return name.length > 120 ? `${name.slice(0, 120 - extension.length)}${extension}` : name;
}

function send(response: ServerResponse, status: number, body: unknown) {
  response.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
  response.end(JSON.stringify(body));
}

async function readJson(request: IncomingMessage, limit: number): Promise<Record<string, unknown>> {
  let size = 0; const chunks: Buffer[] = [];
  for await (const chunk of request) {
    size += chunk.length;
    if (size > limit) throw new Error("Request too large");
    chunks.push(chunk);
  }
  const value = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Expected a JSON object");
  return value;
}
