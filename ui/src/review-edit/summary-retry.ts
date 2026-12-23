import { ApiError } from "../api-client";

const FIRST_DELAY_MS = 2000;
const LONGEST_DELAY_MS = 30_000;

/** 旧版本的引擎没有这个接口：再问也没用，可以记成打不开。别的错误都可能过一会儿就好。 */
export function isSummaryUnsupported(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

/** 复核摘要没读到时隔一会儿再读：2、4、8 秒……最长 30 秒。等的时候画界面不会引出新请求。 */
export class SummaryRetry {
  readonly #failures = new Map<string, number>();
  readonly #timers = new Map<string, number>();

  waiting(taskId: string): boolean {
    return this.#timers.has(taskId);
  }

  failed(taskId: string, again: () => void): void {
    this.#failures.set(taskId, (this.#failures.get(taskId) ?? 0) + 1);
    window.clearTimeout(this.#timers.get(taskId));
    this.#timers.set(taskId, window.setTimeout(() => {
      this.#timers.delete(taskId);
      again();
    }, this.delay(taskId)));
  }

  /** 按连着没读到的次数，下一次该隔多久。 */
  delay(taskId: string): number {
    const failures = this.#failures.get(taskId) ?? 0;
    return Math.min(FIRST_DELAY_MS * 2 ** Math.max(failures - 1, 0), LONGEST_DELAY_MS);
  }

  succeeded(taskId: string): void {
    window.clearTimeout(this.#timers.get(taskId));
    this.#timers.delete(taskId);
    this.#failures.delete(taskId);
  }
}
