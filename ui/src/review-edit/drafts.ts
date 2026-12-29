// 「复核译文」里打了、还没存上的字：按条目记着，重画、切筛选、没存上时都能放回框里。
// 同时写进 localStorage：直接关软件窗口或退出（⌘Q 拦不住）后，下次打开这个任务还在。

const PREFIX = "translator-review-draft:";

/** shown：开始打字时框里原来的字；saved：那时存着的译文（重译结果待确定时，两者不同）。
 *  stored：这些字已经存过、没有没存的了，再打字才清掉。要直接记：清空存的是撤销，存着的译文和框里的字对不上。 */
export interface ReviewDraft {
  shown: string;
  saved: string;
  value: string;
  stored: boolean;
}

export class ReviewDrafts {
  readonly #key: string;
  readonly #drafts = new Map<string, ReviewDraft>();

  constructor(taskId: string) {
    this.#key = PREFIX + taskId;
    try {
      const saved: unknown = JSON.parse(window.localStorage.getItem(this.#key) ?? "{}");
      for (const [id, draft] of Object.entries(saved as Record<string, Partial<ReviewDraft> | null>)) {
        if (typeof draft?.shown === "string" && typeof draft.saved === "string" && typeof draft.value === "string") {
          this.#drafts.set(id, { shown: draft.shown, saved: draft.saved, value: draft.value, stored: draft.stored === true });
        }
      }
    } catch {
      // 读不了或写坏了：当成没有草稿，译文本身不受影响。
    }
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

/** PDF 逐页复核里写了还没重画的改正（pdf-review.ts）：只在内存里，按任务记，去了别的页面再回来还在。 */
export const pageCorrectionDrafts = new Map<string, unknown>();

/** 删任务记录、清空历史或复核数据、完整重置时一起删，不留下文件里的句子。不给 taskId 就全删。 */
export function forgetReviewDrafts(taskId?: string): void {
  if (taskId === undefined) pageCorrectionDrafts.clear();
  else pageCorrectionDrafts.delete(taskId);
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
