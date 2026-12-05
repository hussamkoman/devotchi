// Pending request cards. Cards are keyed by id and updated in place, so the
// countdown can tick without resetting focus, a half-filled question or an
// armed confirmation.

import { placeAt } from "../dom.js";
import { isPresentable, type RequestCard, type State } from "../store.js";
import type { CardActions, CardView } from "./card.js";
import { PermissionCardView } from "./permission-card.js";
import { PlanCardView } from "./plan-card.js";
import { QuestionCardView } from "./question-card.js";

export type { CardActions } from "./card.js";

function build(card: RequestCard, actions: CardActions): CardView {
  switch (card.kind) {
    case "permission":
      return new PermissionCardView(card, actions);
    case "question":
      return new QuestionCardView(card, actions);
    case "plan":
      return new PlanCardView(card, actions);
  }
}

/** A new card ignores presses this long, the way the device arms a card (ux-flows 3.4 rule 2). */
export const ARM_MS = 500;
/** Longer when a card moves into the place of another one, so a press aimed at that one does not land on it. */
export const ARM_MOVED_MS = 1000;

export class RequestList {
  private readonly cards = new Map<string, CardView>();
  private readonly placed = new Map<string, { index: number; armedUntil: number }>();
  private first: CardView | null = null;
  private firstId: string | null = null;

  constructor(
    private readonly list: HTMLElement,
    private readonly empty: HTMLElement,
    private readonly actions: CardActions,
  ) {
    // Capture phase, so a press on a card that is still arming never reaches its buttons.
    list.addEventListener(
      "click",
      (e) => {
        const target = e.target instanceof Element ? e.target : null;
        const id = target?.closest("button")?.closest<HTMLElement>(".card")?.dataset.id;
        if (id === undefined || !this.arming(id)) return;
        e.preventDefault();
        e.stopImmediatePropagation();
      },
      true,
    );
  }

  private arming(id: string): boolean {
    return Date.now() < (this.placed.get(id)?.armedUntil ?? 0);
  }

  update(state: State, now: number): void {
    const ctx = { now, connected: state.connection.phase === "open" };
    const shown = state.requests.filter(isPresentable);
    const ids = new Set(shown.map((r) => r.id));
    for (const [id, view] of this.cards) {
      if (ids.has(id)) continue;
      view.dispose?.();
      view.root.remove();
      this.cards.delete(id);
      this.placed.delete(id);
    }
    for (const [index, req] of shown.entries()) {
      let view = this.cards.get(req.id);
      if (view === undefined) {
        view = build(req, this.actions);
        this.cards.set(req.id, view);
      }
      placeAt(this.list, view.root, index);
      const placed = this.placed.get(req.id);
      if (placed === undefined) this.placed.set(req.id, { index, armedUntil: now + ARM_MS });
      else if (placed.index !== index) this.placed.set(req.id, { index, armedUntil: now + ARM_MOVED_MS });
      view.update(req, ctx);
    }
    this.firstId = shown[0]?.id ?? null;
    this.first = this.firstId !== null ? (this.cards.get(this.firstId) ?? null) : null;
    this.empty.hidden = shown.length > 0;
  }

  /** Global keys A / R / T act on the first request when it is a permission. Returns true when handled. */
  keydown(e: KeyboardEvent): boolean {
    const key = e.key.toLowerCase();
    if (this.first?.shortcut === undefined || (key !== "a" && key !== "r" && key !== "t")) return false;
    // Auto-repeat of a handled key must not reach the page either.
    if (e.repeat) return true;
    // A key meant for a card that just went away must not decide the one that took its place.
    if (this.firstId !== null && this.arming(this.firstId)) return true;
    return this.first.shortcut(key);
  }
}
