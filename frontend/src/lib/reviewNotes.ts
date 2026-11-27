/** reviewNotes - the Review notes column: what still waits on someone, and the
 * history of closed items kept out of the way.
 *
 * The backend returns `review_notes` as `{ visible, archived, counts }`. A note is
 * `open` (its item is still in backlog/), `closed` (item in done/) or `orphan`
 * (neither); `decision_pending` keeps a closed note visible. These helpers are
 * pure so the counter and the toggle are tested without a DOM.
 */

export type NoteStatus = "open" | "closed" | "orphan"

export interface ReviewNotesSplit<T> {
  visible: T[]
  archived: T[]
}

/** Accept the split object, and the bare array older backends returned
 *  (everything visible, nothing archived) so a mixed install never blanks out. */
export function splitReviewNotes<T>(raw: unknown): ReviewNotesSplit<T> {
  if (Array.isArray(raw)) return { visible: raw as T[], archived: [] }
  const o = (raw ?? {}) as Partial<ReviewNotesSplit<T>>
  return {
    visible: Array.isArray(o.visible) ? o.visible : [],
    archived: Array.isArray(o.archived) ? o.archived : [],
  }
}

/** Header counter: the visible count, with the archived total beside it - never
 *  only the grand total, which is what made 98 cards read as a queue. */
export function reviewNotesCounter(visible: number, archived: number): string {
  return archived > 0 ? `${visible} · ${archived} archived` : `${visible}`
}

/** Label of the toggle chip. */
export function archivedChipLabel(archived: number): string {
  return `Archived (${archived})`
}

/** Cards the column renders: visible first, then the archived ones only while
 *  the chip is expanded. The item reader navigates over exactly this list. */
export function shownReviewNotes<T>(split: ReviewNotesSplit<T>, expanded: boolean): T[] {
  return expanded ? [...split.visible, ...split.archived] : split.visible
}

/** Text label of a note's state. Paired with an icon in the card, never colour only. */
export function noteStatusLabel(status: string | undefined, decisionPending: boolean | undefined): string {
  if (decisionPending) return "decision pending"
  if (status === "open" || status === "closed" || status === "orphan") return status
  return ""
}
