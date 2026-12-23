// 「复核译文」里打了、还没存上的字：按条目记着，重画、切筛选、没存上时都能放回框里。
// 同时写进 localStorage：直接关软件窗口或退出（⌘Q 拦不住）后，下次打开这个任务还在。

const PREFIX = "translator-review-draft:";

/** base 是开始打字时框里原来的译文；下次打开时译文已经变了的，旧草稿就不再放回。 */
export interface ReviewDraft {
  base: string;
  value: string;
}

export class ReviewDrafts {
  readonly #key: string;
  readonly #drafts = new Map<string, ReviewDraft>();

  constructor(taskId: string) {
    this.#key = PREFIX + taskId;
    try {
      const saved: unknown = JSON.parse(window.localStorage.getItem(this.#key) ?? "{}");
      for (const [id, draft] of Object.entries(saved as Record<string, Partial<ReviewDraft> | null>)) {
        if (typeof draft?.base === "string" && typeof draft.value === "string") {
          this.#drafts.set(id, { base: draft.base, value: draft.value });
        }
      }
    } catch {
      // 读不了或写坏了：当成没有草稿，译文本身不受影响。
    }
  }

  ids(): string[] {
    return [...this.#drafts.keys()];
  }

  get(id: string): ReviewDraft | null {
    return this.#drafts.get(id) ?? null;
  }

  set(id: string, draft: ReviewDraft): void {
    this.#drafts.set(id, draft);
    this.#store();
  }

  delete(id: string): void {
    if (this.#drafts.delete(id)) this.#store();
  }

  clear(): void {
    this.#drafts.clear();
    this.#store();
  }

  #store(): void {
    try {
      if (this.#drafts.size) window.localStorage.setItem(this.#key, JSON.stringify(Object.fromEntries(this.#drafts)));
      else window.localStorage.removeItem(this.#key);
    } catch {
      // 存不进去时内存里还有，只是关掉软件后找不回来。
    }
  }
}

/** 删任务记录、清空历史或复核数据、完整重置时一起删，不留下文件里的句子。不给 taskId 就全删。 */
export function forgetReviewDrafts(taskId?: string): void {
  try {
    if (taskId !== undefined) {
      window.localStorage.removeItem(PREFIX + taskId);
      return;
    }
    for (const key of Object.keys(window.localStorage)) {
      if (key.startsWith(PREFIX)) window.localStorage.removeItem(key);
    }
  } catch {
    // localStorage 不可用时本来就没有存过。
  }
}
