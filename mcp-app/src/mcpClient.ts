/**
 * Zero-dependency MCP Apps (SEP-1865 / 2026-01-26) postMessage JSON-RPC 2.0 client.
 * Replaces the ~600 KB `@modelcontextprotocol/ext-apps/app-with-deps` bundle with ~3 KB
 * of strictly-typed native protocol code while maintaining full host compatibility.
 */

export type McpUiDisplayMode = "inline" | "fullscreen" | "pip";

export interface McpUiHostCapabilities {
  openLinks?: Record<string, unknown>;
  serverTools?: Record<string, unknown>;
  serverResources?: Record<string, unknown>;
  logging?: Record<string, unknown>;
  message?: Record<string, unknown>;
  updateModelContext?: Record<string, unknown>;
}

export interface McpUiHostContext {
  theme?: "light" | "dark" | string;
  styles?: {
    variables?: Record<string, string | undefined>;
  };
  displayMode?: McpUiDisplayMode;
  availableDisplayModes?: McpUiDisplayMode[];
  safeAreaInsets?: {
    top?: number;
    right?: number;
    bottom?: number;
    left?: number;
  };
  locale?: string;
}

interface JsonRpcRequest {
  jsonrpc: "2.0";
  id: number | string;
  method: string;
  params?: Record<string, unknown>;
}

interface JsonRpcResponse {
  jsonrpc: "2.0";
  id: number | string;
  result?: unknown;
  error?: { code: number; message: string; data?: unknown };
}

interface PendingCall {
  resolve: (val: unknown) => void;
  reject: (err: Error) => void;
  timer: number;
}

export function applyDocumentTheme(theme: string): void {
  const normalized = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", normalized);
  document.documentElement.style.colorScheme = normalized;
}

export function applyHostStyleVariables(vars: Record<string, string | undefined>): void {
  const rootStyle = document.documentElement.style;
  for (const [k, v] of Object.entries(vars)) {
    if (typeof k === "string" && k.startsWith("--") && typeof v === "string" && v.trim()) {
      rootStyle.setProperty(k, v);
    }
  }
}

export class App {
  private readonly appInfo: { name: string; version: string };
  private readonly appCapabilities: Record<string, unknown>;
  private nextId = 1;
  private pending = new Map<number, PendingCall>();
  private hostCapabilities?: McpUiHostCapabilities;
  private hostContext?: McpUiHostContext;
  private resizeObserver: ResizeObserver | null = null;
  private lastReportedW = 0;
  private lastReportedH = 0;
  private listening = false;

  public ontoolinput?: (params: { arguments?: Record<string, unknown> }) => void;
  public ontoolresult?: (result: Record<string, unknown>) => void;
  public onhostcontextchanged?: (ctx: McpUiHostContext) => void;

  constructor(
    appInfo: { name: string; version: string },
    appCapabilities: Record<string, unknown> = {},
  ) {
    this.appInfo = appInfo;
    this.appCapabilities = appCapabilities;
  }

  public getHostCapabilities(): McpUiHostCapabilities | undefined {
    return this.hostCapabilities;
  }

  public getHostContext(): McpUiHostContext | undefined {
    return this.hostContext;
  }

  private ensureListener(): void {
    if (this.listening) return;
    this.listening = true;
    window.addEventListener("message", this.handleMessage);
  }

  private handleMessage = (ev: MessageEvent): void => {
    if (ev.source !== window.parent) return;
    const msg = ev.data;
    if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;

    // 1. Response to one of our outgoing JSON-RPC requests
    if ("id" in msg && !("method" in msg)) {
      const resp = msg as JsonRpcResponse;
      const key = Number(resp.id);
      const entry = this.pending.get(key);
      if (!entry) return;
      this.pending.delete(key);
      window.clearTimeout(entry.timer);
      if (resp.error) {
        entry.reject(new Error(resp.error.message || `JSON-RPC error ${resp.error.code}`));
      } else {
        entry.resolve(resp.result);
      }
      return;
    }

    // 2. Host -> App Request or Notification
    const method = String((msg as JsonRpcRequest).method || "");
    const params = ((msg as JsonRpcRequest).params || {}) as Record<string, unknown>;
    const hasId = "id" in msg && (msg as JsonRpcRequest).id !== undefined;

    if (method === "ui/notifications/tool-input") {
      this.ontoolinput?.(params as { arguments?: Record<string, unknown> });
      return;
    }
    if (method === "ui/notifications/tool-result") {
      this.ontoolresult?.(params);
      return;
    }
    if (method === "ui/notifications/host-context-changed") {
      const nextCtx = params as McpUiHostContext;
      this.hostContext = { ...(this.hostContext || {}), ...nextCtx };
      this.onhostcontextchanged?.(this.hostContext);
      return;
    }
    if (method === "ui/resource-teardown") {
      this.resizeObserver?.disconnect();
      this.resizeObserver = null;
      if (hasId) {
        window.parent.postMessage({ jsonrpc: "2.0", id: (msg as JsonRpcRequest).id, result: {} }, "*");
      }
      return;
    }
    if (hasId && method === "ping") {
      window.parent.postMessage({ jsonrpc: "2.0", id: (msg as JsonRpcRequest).id, result: {} }, "*");
      return;
    }
    if (hasId) {
      window.parent.postMessage(
        {
          jsonrpc: "2.0",
          id: (msg as JsonRpcRequest).id,
          error: { code: -32601, message: `Method not found: ${method}` },
        },
        "*",
      );
    }
  };

  private sendNotification(method: string, params: Record<string, unknown> = {}): void {
    window.parent.postMessage({ jsonrpc: "2.0", method, params }, "*");
  }

  private sendRequest<T = Record<string, unknown>>(
    method: string,
    params: Record<string, unknown>,
    timeoutMs = 30_000,
  ): Promise<T> {
    this.ensureListener();
    const id = this.nextId++;
    return new Promise<T>((resolve, reject) => {
      const timer = window.setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`MCP Host request timed out (${method})`));
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (v) => resolve(v as T),
        reject,
        timer,
      });
      window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
    });
  }

  private startAutoResize(): void {
    if (typeof ResizeObserver === "undefined" || this.resizeObserver) return;
    let rafId = 0;
    const report = () => {
      rafId = 0;
      const el = document.documentElement;
      const w = Math.ceil(el.scrollWidth || el.clientWidth || 0);
      const h = Math.ceil(document.body?.scrollHeight || el.scrollHeight || 0);
      if (w > 0 && h > 0 && (Math.abs(w - this.lastReportedW) >= 2 || Math.abs(h - this.lastReportedH) >= 2)) {
        this.lastReportedW = w;
        this.lastReportedH = h;
        this.sendNotification("ui/notifications/size-changed", { width: w, height: h });
      }
    };
    this.resizeObserver = new ResizeObserver(() => {
      if (!rafId) rafId = window.requestAnimationFrame(report);
    });
    this.resizeObserver.observe(document.documentElement);
    if (document.body) this.resizeObserver.observe(document.body);
    report();
  }

  public async connect(): Promise<void> {
    this.ensureListener();
    const res = await this.sendRequest<{
      hostCapabilities?: McpUiHostCapabilities;
      hostContext?: McpUiHostContext;
    }>(
      "ui/initialize",
      {
        protocolVersion: "2026-01-26",
        appInfo: this.appInfo,
        appCapabilities: this.appCapabilities,
      },
      10_000,
    );
    this.hostCapabilities = res?.hostCapabilities;
    this.hostContext = res?.hostContext;
    this.sendNotification("ui/notifications/initialized", {});
    this.startAutoResize();
  }

  public callServerTool(params: {
    name: string;
    arguments?: Record<string, unknown>;
  }): Promise<{ isError?: boolean; content?: unknown[]; structuredContent?: unknown }> {
    return this.sendRequest("tools/call", {
      name: params.name,
      arguments: params.arguments || {},
    }, 45_000);
  }

  public openLink(params: { url: string }): Promise<{ isError?: boolean }> {
    return this.sendRequest("ui/open-link", { url: params.url }, 10_000);
  }

  public requestDisplayMode(params: { mode: McpUiDisplayMode }): Promise<{ mode: McpUiDisplayMode }> {
    return this.sendRequest("ui/request-display-mode", { mode: params.mode }, 10_000);
  }

  public sendMessage(params: {
    role: "user" | "assistant";
    content: Array<{ type: "text"; text: string }>;
  }): Promise<{ isError?: boolean }> {
    return this.sendRequest("ui/message", params, 15_000);
  }
}
