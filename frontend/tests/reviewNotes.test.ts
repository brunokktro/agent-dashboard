/** Unit tests for lib/reviewNotes, run by Node's built-in test runner (see lastRoute.test.ts). */
import { test } from "node:test"
import assert from "node:assert/strict"

import {
  archivedChipLabel, noteStatusLabel, reviewNotesCounter, shownReviewNotes, splitReviewNotes,
} from "../src/lib/reviewNotes.ts"

const split = splitReviewNotes<string>({ visible: ["a", "b"], archived: ["x", "y", "z"], counts: {} })

test("the counter shows what is visible with the archived total beside it", () => {
  assert.equal(reviewNotesCounter(2, 96), "2 · 96 archived")
  assert.equal(reviewNotesCounter(3, 0), "3", "no archived suffix when there is nothing archived")
})

test("the chip carries the archived count in text", () => {
  assert.equal(archivedChipLabel(96), "Archived (96)")
})

test("collapsed by default shows only the visible notes; the toggle appends the archived", () => {
  assert.deepEqual(shownReviewNotes(split, false), ["a", "b"])
  assert.deepEqual(shownReviewNotes(split, true), ["a", "b", "x", "y", "z"])
  assert.deepEqual(shownReviewNotes(split, false), ["a", "b"], "toggling back collapses again")
})

test("a bare array from an older backend stays fully visible", () => {
  assert.deepEqual(splitReviewNotes<string>(["a", "b"]), { visible: ["a", "b"], archived: [] })
  assert.deepEqual(splitReviewNotes<string>(undefined), { visible: [], archived: [] })
})

test("status label is text, and a pending decision wins over the item state", () => {
  assert.equal(noteStatusLabel("open", false), "open")
  assert.equal(noteStatusLabel("orphan", false), "orphan")
  assert.equal(noteStatusLabel("closed", false), "closed")
  assert.equal(noteStatusLabel("closed", true), "decision pending")
  assert.equal(noteStatusLabel(undefined, undefined), "")
})
