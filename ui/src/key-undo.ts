// 刚保存的密钥可以撤回：底部提示条带「撤回」按钮，8 秒内也可以按 ⌘Z（Windows 是 Ctrl+Z）。
// 旧密钥留在后端内存里（core/key_undo.py），这里只有凭证，不经手密钥。
import { dismissToast, showToast } from "./components";
import { t } from "./i18n";
import { isLeaving } from "./motion";
import { ariaKeyShortcut, isModKey, shortcutLabel } from "./platform";

export const KEY_UNDO_MS = 8000;

type Options = {
  connectionId: string;
  message: string;
  error?: boolean;
  /** 返回有没有撤成。 */
  undo: () => Promise<boolean>;
};
type Offer = Options & { toast: HTMLElement; until: number };

/** 还能撤回的，后保存的排在后面。 */
let offers: Offer[] = [];
/** 正在撤的那一次；连按时排队，前一次没撤成，排在后面的就不撤，免得跳着退。 */
let running: Promise<boolean> | null = null;
/** 光标进到这个输入框以后打过字：⌘Z 先留给它撤文字。 */
let typedField: EventTarget | null = null;

const live = (offer: Offer | undefined): offer is Offer => !!offer && offers.includes(offer) && Date.now() < offer.until;

function take(offer: Offer): void {
  offers = offers.filter((item) => item !== offer);
  dismissToast(offer.toast);
}

export function offerKeyUndo(options: Options): void {
  const offer = { ...options, until: Date.now() + KEY_UNDO_MS } as Offer;
  show(offer);
  offers.push(offer);
  window.setTimeout(() => take(offer), KEY_UNDO_MS);
}

function show(offer: Offer): void {
  offer.toast = showToast({
    message: offer.message,
    error: offer.error,
    duration: offer.until - Date.now(),
    action: {
      label: t("撤回"), shortcut: shortcutLabel("Z"), ariaShortcut: ariaKeyShortcut("Z"),
      onClick: () => request(() => offer),
    },
  });
}

/** 轮到时才挑撤哪一条：前一次撤完，剩下的才算数。 */
function request(pick: () => Offer | undefined): void {
  const previous = running;
  const mine = (async () => {
    if (previous && !await previous) return false;
    const target = pick();
    return live(target) && undoDownTo(target);
  })().catch(() => false);
  running = mine;
  void mine.then((done) => {
    if (running === mine) running = null;
    // 点过的提示条已经收起；没轮到撤、又还没到时间的，放回来。
    if (!done) offers.filter((offer) => live(offer) && (!offer.toast.isConnected || isLeaving(offer.toast))).forEach(show);
  });
}

/** 同一条连接几秒内存了两次：点前一条提示的「撤回」，要先退后一次，再退这一次。 */
async function undoDownTo(target: Offer): Promise<boolean> {
  const same = offers.slice(offers.indexOf(target)).filter((item) => item.connectionId === target.connectionId);
  for (const offer of same.reverse()) {
    take(offer);
    if (!await offer.undo()) return false;
  }
  return true;
}

/** 光标所在的框里有没有刚打的字可撤。密钥框保存后会清空，空着就不算，⌘Z 用来撤回密钥。 */
function hasTypingToUndo(): boolean {
  const active = document.activeElement;
  if (!active || active !== typedField) return false;
  return !(active instanceof HTMLInputElement && active.type === "password" && !active.value);
}

document.addEventListener("focusin", (event) => { if (event.target !== typedField) typedField = null; }, true);
document.addEventListener("input", (event) => { if (event.isTrusted) typedField = event.target; }, true);
document.addEventListener("keydown", (event) => {
  if (event.key.toLowerCase() !== "z" || !isModKey(event) || event.shiftKey || event.altKey || event.isComposing) return;
  if ((!offers.length && !running) || hasTypingToUndo()) return;
  event.preventDefault();
  event.stopPropagation();
  if (!event.repeat) request(() => offers[offers.length - 1]);
}, true);
