/**
 * WebSocket Client for Frago Web Service
 *
 * Provides real-time updates via WebSocket connection.
 * Features:
 * - Auto-reconnect with exponential backoff
 * - Ping/pong keepalive
 * - Event-based message handling
 */

// Message types matching server
export const MessageType = {
  // Connection events
  CONNECTED: 'connected',
  PING: 'ping',
  PONG: 'pong',

  // Task events
  TASK_STARTED: 'task_started',
  TASK_UPDATED: 'task_updated',
  TASK_COMPLETED: 'task_completed',
  TASK_ERROR: 'task_error',

  // Session events
  SESSION_SYNC: 'session_sync',
  SESSION_CREATED: 'session_created',
  SESSION_UPDATED: 'session_updated',

  // Workbench session streaming (replaces 5s record polling)
  SESSION_RECORDS_APPEND: 'session_records_append',
  SESSION_TURN_DONE: 'session_turn_done',
  SESSION_QUEUE_UPDATE: 'session_queue_update',
  // 新建会话准备期阶段推进（launching / submitting / claiming + 活体保活闸门）
  SESSION_LAUNCH_STAGE: 'session_launch_stage',
  // 新建会话把手认领到真编号或启动失败：毫秒级推送，消除轮询空等
  SESSION_LAUNCH_RESOLVED: 'session_launch_resolved',
  // The session page's side panel: the observer finished a pass over one session.
  SESSION_OBSERVER_UPDATE: 'session_observer_update',
  // 统一待拍板收件箱有增改：通知收件箱列表与左栏胶囊实时重拉
  DECISION_INBOX_UPDATE: 'decision_inbox_update',
  // 结对页右栏：中继那侧说对面动了，这一栏该重取一次（data.code 是哪个 team）
  TEAM_PEER_ACTIVITY: 'team_peer_activity',

  // Recipe events
  RECIPE_STARTED: 'recipe_started',
  RECIPE_COMPLETED: 'recipe_completed',
  // 服务端请界面在右侧打开某个配方的页面（配方跑完、或 frago recipe open）
  RECIPE_APP_OPEN: 'recipe_app_open',
  // 配方经总线发布或非只读模式执行完结后推送状态变更
  RECIPE_STATE_CHANGED: 'recipe_state_changed',
  // 同源配方页面轻量自动化动作桥（cursor / click / scroll / type / overlay / abort）
  RECIPE_UI_ACTION: 'recipe_ui_action',

  // Agent session events (unified streaming)
  AGENT_TEXT_DELTA: 'agent_text_delta',
  AGENT_TOOL_EXECUTING: 'agent_tool_executing',
  AGENT_TOOL_RESULT: 'agent_tool_result',
  AGENT_SESSION_STATUS: 'agent_session_status',
  AGENT_SESSION_RESOLVED: 'agent_session_resolved',
  AGENT_USER_MESSAGE: 'agent_user_message',

  // Init events
  INIT_PROGRESS: 'init_progress',
  INIT_STEP_COMPLETE: 'init_step_complete',
  INIT_ERROR: 'init_error',

  // PA events (Primary Agent lifecycle)
  PA_INGESTION: 'pa_ingestion',
  PA_DECISION: 'pa_decision',
  PA_AGENT_LAUNCHED: 'pa_agent_launched',
  PA_AGENT_EXITED: 'pa_agent_exited',
  PA_REPLY: 'pa_reply',

  // Timeline aggregated event (humanized, ready for frontend rendering)
  TIMELINE_EVENT: 'timeline_event',

  // Data push events (for cache updates)
  DATA_INITIAL: 'data_initial',
  DATA_TASKS: 'data_tasks',
  DATA_DASHBOARD: 'data_dashboard',
  DATA_RECIPES: 'data_recipes',
  DATA_SKILLS: 'data_skills',
  DATA_COMMUNITY_RECIPES: 'data_community_recipes',
  DATA_VERSION: 'data_version',
  DATA_UPDATE_STATUS: 'data_update_status',
  // 每日模型能力排名与本机 Harness 官方订阅实探更新广播
  DATA_MODEL_RANKING_UPDATED: 'data_model_ranking_updated',
  DATA_HARNESS_SUBSCRIPTIONS_UPDATED: 'data_harness_subscriptions_updated',
  // Top-1 会话索引同步健康快照与 Top-2 本地代理路径临期预警广播
  DATA_SESSION_INDEX_HEALTH_UPDATED: 'data_session_index_health_updated',
  DATA_PROXY_ADVISORY_UPDATED: 'data_proxy_advisory_updated',
} as const;

export type MessageTypeValue = (typeof MessageType)[keyof typeof MessageType];

export interface WebSocketMessage {
  type: MessageTypeValue;
  timestamp: string;
  task_id?: string;
  status?: string;
  data?: Record<string, unknown>;
  /** 对齐后端 TIMELINE_EVENT 顶层 event 载荷字段。 */
  event?: Record<string, unknown>;
}

type MessageHandler = (message: WebSocketMessage) => void;
type ConnectionHandler = () => void;

interface WebSocketClientOptions {
  /** Auto-reconnect on disconnect (default: true) */
  autoReconnect?: boolean;
  /** Initial reconnect delay in ms (default: 1000) */
  reconnectDelay?: number;
  /** Max reconnect delay in ms (default: 30000) */
  maxReconnectDelay?: number;
  /** Ping interval in ms (default: 30000) */
  pingInterval?: number;
}

export class FragoWebSocketClient {
  private ws: WebSocket | null = null;
  private url: string;
  private options: Required<WebSocketClientOptions>;
  private messageHandlers: Map<string, Set<MessageHandler>> = new Map();
  private onConnectHandlers: Set<ConnectionHandler> = new Set();
  private onDisconnectHandlers: Set<ConnectionHandler> = new Set();
  private reconnectAttempts = 0;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private pingTimer: ReturnType<typeof setInterval> | null = null;
  private isConnecting = false;

  constructor(options: WebSocketClientOptions = {}) {
    // Build WebSocket URL from current location
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const host = window.location.host;
    this.url = `${protocol}//${host}/ws`;

    this.options = {
      autoReconnect: options.autoReconnect ?? true,
      reconnectDelay: options.reconnectDelay ?? 1000,
      maxReconnectDelay: options.maxReconnectDelay ?? 30000,
      pingInterval: options.pingInterval ?? 30000,
    };
  }

  /**
   * Connect to the WebSocket server
   */
  connect(): void {
    if (this.ws?.readyState === WebSocket.OPEN || this.isConnecting) {
      return;
    }

    this.isConnecting = true;
    console.log('[WebSocket] Connecting to', this.url);

    try {
      this.ws = new WebSocket(this.url);

      this.ws.onopen = () => {
        console.log('[WebSocket] Connected');
        this.isConnecting = false;
        this.reconnectAttempts = 0;
        this.startPingTimer();
        this.onConnectHandlers.forEach((handler) => handler());
      };

      this.ws.onclose = (event) => {
        console.log('[WebSocket] Disconnected', event.code, event.reason);
        this.isConnecting = false;
        this.stopPingTimer();
        this.onDisconnectHandlers.forEach((handler) => handler());

        if (this.options.autoReconnect) {
          this.scheduleReconnect();
        }
      };

      this.ws.onerror = (error) => {
        console.error('[WebSocket] Error:', error);
        this.isConnecting = false;
      };

      this.ws.onmessage = (event) => {
        try {
          const message: WebSocketMessage = JSON.parse(event.data);
          this.handleMessage(message);
        } catch (error) {
          console.error('[WebSocket] Failed to parse message:', error);
        }
      };
    } catch (error) {
      console.error('[WebSocket] Failed to create connection:', error);
      this.isConnecting = false;
      if (this.options.autoReconnect) {
        this.scheduleReconnect();
      }
    }
  }

  /**
   * Disconnect from the WebSocket server
   */
  disconnect(): void {
    this.options.autoReconnect = false;
    this.stopPingTimer();
    this.clearReconnectTimer();

    if (this.ws) {
      this.ws.close();
      this.ws = null;
    }
  }

  /**
   * Check if connected
   */
  get isConnected(): boolean {
    return this.ws?.readyState === WebSocket.OPEN;
  }

  /**
   * Subscribe to messages of a specific type
   */
  on(type: MessageTypeValue | '*', handler: MessageHandler): () => void {
    const key = type as string;
    if (!this.messageHandlers.has(key)) {
      this.messageHandlers.set(key, new Set());
    }
    this.messageHandlers.get(key)!.add(handler);

    // Return unsubscribe function
    return () => {
      this.messageHandlers.get(key)?.delete(handler);
    };
  }

  /**
   * Subscribe to connection events
   */
  onConnect(handler: ConnectionHandler): () => void {
    this.onConnectHandlers.add(handler);
    return () => this.onConnectHandlers.delete(handler);
  }

  /**
   * Subscribe to disconnection events
   */
  onDisconnect(handler: ConnectionHandler): () => void {
    this.onDisconnectHandlers.add(handler);
    return () => this.onDisconnectHandlers.delete(handler);
  }

  /**
   * Send a message to the server
   */
  send(message: Record<string, unknown>): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(message));
    }
  }

  private handleMessage(message: WebSocketMessage): void {
    // Call type-specific handlers
    const handlers = this.messageHandlers.get(message.type);
    handlers?.forEach((handler) => {
      try {
        handler(message);
      } catch (error) {
        console.error('[WebSocket] Handler error:', error);
      }
    });

    // Call wildcard handlers
    const wildcardHandlers = this.messageHandlers.get('*');
    wildcardHandlers?.forEach((handler) => {
      try {
        handler(message);
      } catch (error) {
        console.error('[WebSocket] Wildcard handler error:', error);
      }
    });
  }

  private scheduleReconnect(): void {
    this.clearReconnectTimer();

    // Calculate delay with exponential backoff
    const delay = Math.min(
      this.options.reconnectDelay * Math.pow(2, this.reconnectAttempts),
      this.options.maxReconnectDelay
    );

    console.log(`[WebSocket] Reconnecting in ${delay}ms (attempt ${this.reconnectAttempts + 1})`);

    this.reconnectTimer = setTimeout(() => {
      this.reconnectAttempts++;
      this.connect();
    }, delay);
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private startPingTimer(): void {
    this.stopPingTimer();
    this.pingTimer = setInterval(() => {
      this.send({ type: MessageType.PING });
    }, this.options.pingInterval);
  }

  private stopPingTimer(): void {
    if (this.pingTimer) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }
}

// Global WebSocket client instance
let globalClient: FragoWebSocketClient | null = null;

/**
 * Get the global WebSocket client
 */
export function getWebSocketClient(): FragoWebSocketClient {
  if (!globalClient) {
    globalClient = new FragoWebSocketClient();
  }
  return globalClient;
}

/**
 * Connect to WebSocket if in HTTP mode
 */
export function connectWebSocket(): void {
  // Only connect in HTTP mode (not pywebview)
  if (!window.pywebview?.api) {
    getWebSocketClient().connect();
  }
}

/**
 * Disconnect from WebSocket
 */
export function disconnectWebSocket(): void {
  globalClient?.disconnect();
  globalClient = null;
}
