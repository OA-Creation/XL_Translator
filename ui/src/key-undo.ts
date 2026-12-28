// 刚保存的密钥可以撤回：底部提示条带「撤回」按钮，8 秒内也可以按 ⌘Z（Windows 是 Ctrl+Z）。
// 旧密钥留在后端内存里（core/key_undo.py），这里只有凭证，不经手密钥。
import { dismissToast, showToast } from "./components";
import { t } from "./i18n";
import { ariaKeyShortcut, isModKey, shortcutLabel } from "./platform";

export const KEY_UNDO_MS = 8000;

type Offer = { connectionId: string; toast: HTMLElement; timer: number; undo: () => Promise<boolean> };

/** 还能撤回的，后保存的排在后面。 */
let offers: Offer[] = [];
/** 光标进到这个输入框以后打过字：⌘Z 先留给它撤文字。 */
let typedField: EventTarget | null = null;

function take(offer: Offer): boolean {
  if (!offers.includes(offer)) return false;
  offers = offers.filter((item) => item !== offer);
  window.clearTimeout(offer.timer);
  dismissToast(offer.toast);
  return true;
}

/** options.undo 返回有没有撤成。 */
export function offerKeyUndo(options: { connectionId: string; message: string; error?: boolean; undo: () => Promise<boolean> }): void {
  // 同一条连接几秒内存了两次：点前一条提示的「撤回」，要先退后一次，再退这一次。
  // 后一次没退成就停下：这一次还不能退，提示到时间前仍可以按 ⌘Z。
  const run = async (): Promise<boolean> => {
    const newer = offers.slice(offers.indexOf(offer) + 1).filter((item) => item.connectionId === options.connectionId);
    for (const item of newer.reverse()) if (!await item.undo()) return false;
    return take(offer) && options.undo();
  };
  const toast = showToast({
    message: options.message,
    error: options.error,
    duration: KEY_UNDO_MS,
    action: { label: t("撤回"), shortcut: shortcutLabel("Z"), ariaShortcut: ariaKeyShortcut("Z"), onClick: () => void run() },
  });
  const offer: Offer = {
    connectionId: options.connectionId,
    toast,
    timer: window.setTimeout(() => take(offer), KEY_UNDO_MS),
    undo: run,
  };
  offers.push(offer);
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
  const latest = offers[offers.length - 1];
  if (!latest || hasTypingToUndo()) return;
  event.preventDefault();
  event.stopPropagation();
  void latest.undo();
}, true);
