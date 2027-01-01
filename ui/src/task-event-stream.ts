// 全部任务的事件共用一条连接：浏览器内核对本机后端最多同时开 6 条，每个订阅各占一条时，几类任务一起跑「停止」就发不出去。

export type SseEvent = {
  id: number;
  type: string;
  data: Record<string, unknown>;
};

type Subscription = {
  taskId: string;
  /** 已经交出去的最后一条事件；换连接时从这里接上，不漏也不重。 */
  cursor: number;
  onOpen: () => void;
  /** 返回 true 表示收完了（终态事件）。 */
  onEvent: (event: SseEvent) => boolean;
  /** 一阵子没有事件，但连接还通着。 */
  onAlive: () => void;
  settle: (error?: unknown) => void;
};

export type SubscribeOptions = Pick<Subscription, "onOpen" | "onEvent" | "onAlive"> & { signal?: AbortSignal };

export class TaskEventStream {
  #open: (path: string, signal: AbortSignal) => Promise<Response>;
  #live = new Set<Subscription>();
  #connection: AbortController | null = null;
  #scheduled = false;

  constructor(open: (path: string, signal: AbortSignal) => Promise<Response>) {
    this.#open = open;
  }

  /** 收完、后端关了这条订阅或主动中止时正常返回；连不上、断开时抛错，由调用方决定等多久再来。 */
  subscribe(taskId: string, cursor: number, options: SubscribeOptions): Promise<void> {
    const { signal, ...handlers } = options;
    if (signal?.aborted) return Promise.resolve();
    return new Promise((resolve, reject) => {
      const stop = () => subscription.settle();
      const subscription: Subscription = {
        taskId,
        cursor,
        ...handlers,
        settle: (error) => {
          if (!this.#live.delete(subscription)) return;
          signal?.removeEventListener("abort", stop);
          if (!this.#live.size) this.#disconnect();
          if (error === undefined) resolve();
          else reject(error);
        },
      };
      signal?.addEventListener("abort", stop, { once: true });
      this.#live.add(subscription);
      this.#schedule();
    });
  }

  #disconnect(): void {
    this.#connection?.abort();
    this.#connection = null;
  }

  /** 订阅多了一条就换一条连接；同一刻加进来的几条只换一次。 */
  #schedule(): void {
    if (this.#scheduled) return;
    this.#scheduled = true;
    queueMicrotask(() => {
      this.#scheduled = false;
      this.#disconnect();
      if (this.#live.size) void this.#run([...this.#live]);
    });
  }

  async #run(subscriptions: Subscription[]): Promise<void> {
    const connection = new AbortController();
    this.#connection = connection;
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    let failure: unknown = new Error("The task event stream closed.");
    try {
      const query = subscriptions.map(({ taskId, cursor }) => `sub=${encodeURIComponent(`${taskId}:${cursor}`)}`).join("&");
      const response = await this.#open(`/api/task-events?${query}`, connection.signal);
      if (!response.ok || !response.body) throw new Error("Could not open the task event stream.");
      reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let fields: Record<string, string> = {};
      while (!connection.signal.aborted) {
        const chunk = await reader.read();
        // 换了连接之后，旧连接里还没读完的都不要：新连接会从 cursor 重新发。
        if (chunk.done || connection.signal.aborted) break;
        buffer += decoder.decode(chunk.value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() ?? "";
        for (const rawLine of lines) {
          const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
          if (line === ": keepalive") {
            for (const subscription of subscriptions) if (this.#live.has(subscription)) subscription.onAlive();
          } else if (line) {
            const split = line.indexOf(": ");
            if (split > 0) fields[line.slice(0, split)] = line.slice(split + 2);
          } else {
            const subscription = subscriptions[Number(fields.sub)];
            if (subscription && this.#live.has(subscription)) this.#deliver(subscription, fields);
            fields = {};
            if (connection.signal.aborted) break;
          }
        }
      }
    } catch (error) {
      failure = error;
    } finally {
      if (reader) {
        // 中止请求后流也可能已报错，此时只需解锁。
        void reader.cancel().catch(() => undefined);
        reader.releaseLock();
      }
    }
    // 被新连接换下来的不算断开。
    if (this.#connection !== connection) return;
    this.#connection = null;
    for (const subscription of subscriptions) subscription.settle(failure);
  }

  #deliver(subscription: Subscription, fields: Record<string, string>): void {
    try {
      if (fields.event === "sub_open") subscription.onOpen();
      else if (fields.event === "sub_missing") subscription.settle(new Error("Could not open the task event stream."));
      else if (fields.event === "sub_end") subscription.settle();
      else {
        const event = { id: Number(fields.id), type: fields.event, data: JSON.parse(fields.data) as Record<string, unknown> };
        subscription.cursor = Math.max(subscription.cursor, event.id);
        if (subscription.onEvent(event)) subscription.settle();
      }
    } catch (error) {
      subscription.settle(error);
    }
  }
}
