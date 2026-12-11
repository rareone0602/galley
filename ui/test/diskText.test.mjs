// Regression tests for ui/src/components/editor/diskText.ts, run by Node's
// own test runner against real CodeMirror EditorState transactions:
//   npm test        (from ui/)
// Node 22.18+ loads the TypeScript module directly by stripping its types.
import assert from 'node:assert/strict'
import { describe, test } from 'node:test'
import { EditorSelection, EditorState } from '@codemirror/state'
import { asDiskText, asEditorText, diskChanges, sameText } from '../src/components/editor/diskText.ts'

/** The editor showing `doc` with `selection` on it, refreshed to `disk`. */
function refresh(doc, selection, disk) {
  const state = EditorState.create({ doc, selection })
  const changes = diskChanges(state.doc.toString(), disk)
  const next = state.update({ changes }).state
  assert.equal(next.doc.toString(), asEditorText(disk), 'refresh must land exactly on the disk text')
  return { next, changes }
}

/** The selection's text before and after a refresh. */
function keeps(doc, from, to, disk) {
  const { next } = refresh(doc, EditorSelection.single(from, to), disk)
  const range = next.selection.main
  return { before: doc.slice(from, to), after: next.sliceDoc(range.from, range.to), range }
}

describe('diskChanges keeps a selection on the words it was on', () => {
  test('edits before and after the selection on the same line', () => {
    const doc = 'alpha beta gamma\nline two\n'
    const at = doc.indexOf('beta')
    const { before, after } = keeps(doc, at, at + 4, 'ALPHA beta GAMMA\nline two\n')
    assert.equal(after, before)
  })

  test('a cursor inside an unchanged word between same-line edits stays inside it', () => {
    const doc = 'We show a strong effect here.\n'
    const at = doc.indexOf('strong') + 3
    const { next } = refresh(doc, EditorSelection.single(at), 'We prove a strong effect there.\n')
    const head = next.selection.main.head
    assert.equal(next.sliceDoc(head - 3, head + 3), 'strong')
  })

  test('same-line edits in a CRLF file', () => {
    const doc = 'first line\nalpha beta gamma\nlast line\n'
    const at = doc.indexOf('beta')
    const { before, after } = keeps(doc, at, at + 4, 'first line\r\nALPHA beta GAMMA\r\nlast line\r\n')
    assert.equal(after, before)
  })

  test('a selection across a line break, with both lines edited around it', () => {
    const doc = 'one two\nthree four\nfive\n'
    const from = doc.indexOf('two')
    const to = doc.indexOf('three') + 5
    const { before, after } = keeps(doc, from, to, 'ONE two\nthree FOUR\nfive\n')
    assert.equal(after, before)
  })

  test('LaTeX commands rewritten on both sides of the selection', () => {
    const doc = '\\cite{smith} shows that \\emph{x} holds.\n'
    const at = doc.indexOf('shows that')
    const { before, after } = keeps(doc, at, at + 10, '\\citep{smith} shows that \\emph{y} holds.\n')
    assert.equal(after, before)
  })

  test('a word changed in part is replaced only where it differs', () => {
    const { changes } = refresh('the colour of it\n', EditorSelection.single(0), 'the color of them\n')
    assert.deepEqual(changes, [
      { from: 8, to: 9, insert: '' },
      { from: 14, to: 16, insert: 'them' },
    ])
  })

  test('a word shared inside a rewritten command stays selected', () => {
    const doc = 'see \\oldtemperatureavg here\n'
    const at = doc.indexOf('temperature')
    const disk = 'see \\newtemperaturemax here\n'
    const { before, after } = keeps(doc, at, at + 'temperature'.length, disk)
    assert.equal(before, 'temperature')
    assert.equal(after, 'temperature')
    const { changes } = refresh(doc, EditorSelection.single(0), disk)
    assert.deepEqual(changes, [
      { from: 5, to: 8, insert: 'new' },
      { from: 19, to: 22, insert: 'max' },
    ])
  })

  test('a word shared inside one rewritten word with no boundary stays selected', () => {
    const doc = 'pretemperatureraw\n'
    const at = doc.indexOf('temperature')
    assert.equal(keeps(doc, at, at + 'temperature'.length, 'posttemperaturefit\n').after, 'temperature')
  })

  test('no stray one- or two-character match inside a rewritten word', () => {
    // "it" -> "them" shares only "t": one replacement, and a cursor after
    // "it" ends after "them", not inside it.
    const doc = 'of it\n'
    const { next, changes } = refresh(doc, EditorSelection.single(5), 'of them\n')
    assert.deepEqual(changes, [{ from: 3, to: 5, insert: 'them' }])
    assert.equal(next.selection.main.head, 7)
    assert.deepEqual(refresh('a cat\n', EditorSelection.single(0), 'a bath\n').changes, [
      { from: 2, to: 5, insert: 'bath' },
    ])
  })

  test('how long a shared middle must be: three letters, or four of anything', () => {
    const keptIn = (doc, word, disk) => {
      const at = doc.indexOf(word)
      return keeps(doc, at, at + word.length, disk).after === word
    }
    assert.ok(keptIn('oldtheavg\n', 'the', 'newthemax\n'))
    assert.ok(!keptIn('oldtoavg\n', 'to', 'newtomax\n'))
    assert.ok(keptIn('123456\n', '2345', '923450\n'))
    assert.ok(!keptIn('12345\n', '234', '92340\n'))
  })

  test('the unchanged middle of an identifier stays selected', () => {
    const doc = 'pre_temperature_raw\n'
    const at = doc.indexOf('temperature')
    const { before, after } = keeps(doc, at, at + 'temperature'.length, 'post_temperature_fit\n')
    assert.equal(before, 'temperature')
    assert.equal(after, 'temperature')
  })

  test('identifier parts: underscores, camelCase humps, digits, LaTeX labels', () => {
    const cases = [
      ['\\label{fig:pre_temperature_raw} and $x_1$\n', 'temperature', '\\label{fig:post_temperature_fit} and $x_2$\n'],
      ['preTemperatureRaw = 1\n', 'Temperature', 'postTemperatureFit = 1\n'],
      ['parseHTTPHeader()\n', 'HTTP', 'readHTTPBody()\n'],
      ['run2temperature3\n', 'temperature', 'run5temperature9\n'],
    ]
    for (const [doc, word, disk] of cases) {
      const at = doc.indexOf(word)
      assert.equal(keeps(doc, at, at + word.length, disk).after, word, `${doc.trim()} -> ${disk.trim()}`)
    }
  })

  test('a cursor inside an identifier whose ends changed stays inside it', () => {
    const doc = 'pre_temperature_raw\n'
    const at = doc.indexOf('temperature') + 4
    const { next } = refresh(doc, EditorSelection.single(at), 'post_temperature_fit\n')
    const head = next.selection.main.head
    assert.equal(next.sliceDoc(head - 4, head + 7), 'temperature')
  })

  test('Han and kana text, which has no spaces, keeps an unchanged middle', () => {
    const doc = '我們觀察到溫度上升。\n'
    const word = '觀察到溫度'
    const at = doc.indexOf(word)
    assert.equal(keeps(doc, at, at + word.length, '他們觀察到溫度下降。\n').after, word)
  })

  test('lines added or removed at the end of a file without a last newline', () => {
    const cases = [
      ['a', 'ab\nc'],
      ['a\nb', 'a'],
      ['a\nb\n', 'a'],
      ['a', 'a\n\n'],
      ['', 'x\ny'],
      ['x\ny', ''],
      ['p q r', 'P q R\ns'],
    ]
    for (const [doc, disk] of cases) refresh(doc, EditorSelection.single(0), disk)
  })
})

/** `saved` with the character at editor offset `at` replaced by `ch`, made on
 *  the raw disk text: the one write a one-character edit should make. */
function rawEdit(saved, at, ch) {
  let editor = 0
  for (let raw = 0; raw < saved.length; raw++) {
    if (saved[raw] === '\r' && saved[raw + 1] === '\n') continue
    if (editor === at) return saved.slice(0, raw) + ch + saved.slice(raw + 1)
    editor++
  }
  throw new Error(`offset ${at} is past the end`)
}

const FILES = {
  'CR only': 'first\rsecond line\rthird\r',
  'CR only, no last break': 'first\rsecond line\rthird',
  'LF and CRLF mixed': 'alpha\nbeta\r\ngamma\ndelta\r\n',
  'LF, CRLF and CR mixed': 'one\r\ntwo\rthree\nfour\r\n\r\nfive',
  'mostly LF, one CRLF': 'a\nb\nc\r\nd\ne\n',
  'repeated lines, mixed breaks': 'x\r\nx\nx\r\n\n\r\nx\n',
  CRLF: 'p\r\nq\r\nr\r\n',
  LF: 'p\nq\nr\n',
}

describe('asDiskText keeps every untouched line break', () => {
  for (const [name, saved] of Object.entries(FILES)) {
    test(`${name}: an unedited buffer writes the same bytes`, () => {
      assert.equal(asDiskText(asEditorText(saved), saved), saved)
    })

    test(`${name}: every one-character edit changes only that character`, () => {
      const text = asEditorText(saved)
      for (let at = 0; at < text.length; at++) {
        if (text[at] === '\n') continue
        const edited = text.slice(0, at) + '#' + text.slice(at + 1)
        assert.equal(asDiskText(edited, saved), rawEdit(saved, at, '#'), `edit at ${at}`)
      }
    })
  }

  test('a keystroke dispatched through an EditorState, CR-only file', () => {
    const saved = 'title\rbody text\rend\r'
    const state = EditorState.create({ doc: asEditorText(saved) })
    const at = state.doc.line(2).from + 4
    const next = state.update({ changes: { from: at, to: at + 1, insert: '-' } }).state
    assert.equal(next.doc.line(2).text, 'body-text')
    assert.equal(asDiskText(next.doc.toString(), saved), 'title\rbody-text\rend\r')
  })

  test('a keystroke dispatched through an EditorState, mixed LF/CRLF file', () => {
    const saved = '\\section{A}\r\nsome words\nmore words\r\n\\end\n'
    const state = EditorState.create({ doc: asEditorText(saved) })
    const at = state.doc.line(3).from
    const next = state.update({ changes: { from: at, insert: 'x' } }).state
    assert.equal(asDiskText(next.doc.toString(), saved), '\\section{A}\r\nsome words\nxmore words\r\n\\end\n')
  })

  test('a new line takes the break of the line it was opened from', () => {
    const saved = 'a\r\nb\nc\r\n'
    // Enter at the end of "b" (an LF line), then at the end of "c" (CRLF).
    assert.equal(asDiskText('a\nb\nnew\nc\n', saved), 'a\r\nb\nnew\nc\r\n')
    assert.equal(asDiskText('a\nb\nc\nnew\n', saved), 'a\r\nb\nc\r\nnew\r\n')
    // A line split in two: both halves keep the break the line had.
    assert.equal(asDiskText('a\nb\nc1\nc2\n', 'a\r\nb\nc1c2\r\n'), 'a\r\nb\nc1\r\nc2\r\n')
  })

  test('deleting a line leaves the others as they were', () => {
    assert.equal(asDiskText('one\nthree\nfour', 'one\rtwo\r\nthree\nfour'), 'one\rthree\nfour')
  })

  test('a CR line and an empty LF line brought together are not read back as one CRLF', () => {
    // Deleting "x" puts "a\r" next to the empty "\n" line: "a\r\n" would be one break.
    const out = asDiskText('a\n\nend', 'a\rx\n\nend')
    assert.equal(asEditorText(out), 'a\n\nend')
    assert.equal(out, 'a\r\rend')
  })

  test('a file with one kind of break is written with it throughout', () => {
    assert.equal(asDiskText('a\nb\nc', 'a\r\nb'), 'a\r\nb\r\nc')
    assert.equal(asDiskText('a\nb\nc\n', 'a\rb\r'), 'a\rb\rc\r')
    assert.equal(asDiskText('a\nb', 'a\n'), 'a\nb')
  })

  test('opening a CR-only or mixed file is not a change', () => {
    for (const saved of Object.values(FILES)) assert.ok(sameText(asEditorText(saved), saved))
  })
})

/** A small deterministic generator (mulberry32). */
function random(seed) {
  let s = seed >>> 0
  return () => {
    s = (s + 0x6d2b79f5) >>> 0
    let t = s
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

describe('seeded fuzz', () => {
  const PIECES = ['the', 'cat', 'sat', ' ', ' ', ',', '.', '\\cite{a}', '\n', '\n', '\r\n', '\r', 'é', '😀']
  PIECES.push('_', 'Temp', 'HTTP', '2', '溫度')
  const pick = (rnd, list) => list[Math.floor(rnd() * list.length)]
  const text = (rnd, n) => Array.from({ length: n }, () => pick(rnd, PIECES)).join('')
  const mutate = (rnd, s) => {
    let out = s
    for (let k = Math.floor(rnd() * 4); k >= 0; k--) {
      const at = Math.floor(rnd() * (out.length + 1))
      const cut = Math.floor(rnd() * 4)
      out = out.slice(0, at) + (rnd() < 0.7 ? text(rnd, Math.floor(rnd() * 3)) : '') + out.slice(at + cut)
    }
    return out
  }

  test('diskChanges always lands on the disk text', () => {
    const rnd = random(1)
    for (let n = 0; n < 3000; n++) {
      const doc = asEditorText(text(rnd, Math.floor(rnd() * 30)))
      const disk = mutate(rnd, rnd() < 0.5 ? doc : doc.replace(/\n/g, '\r\n'))
      const at = Math.floor(rnd() * (doc.length + 1))
      refresh(doc, EditorSelection.single(at, Math.min(doc.length, at + Math.floor(rnd() * 5))), disk)
    }
  })

  test('a one-character edit to a file with mixed breaks writes one character', () => {
    const rnd = random(3)
    const BREAKS = ['\n', '\r\n', '\r']
    for (let n = 0; n < 500; n++) {
      const line = () => text(rnd, 1 + Math.floor(rnd() * 3)).replace(/[\r\n]/g, '') + pick(rnd, BREAKS)
      const saved = Array.from({ length: 1 + Math.floor(rnd() * 8) }, line).join('')
      const editor = asEditorText(saved)
      // UTF-16 offsets, as the editor counts; never a break or half a pair.
      const spots = Array.from({ length: editor.length }, (_, k) => k)
        .filter((k) => !/[\n\uD800-\uDFFF]/.test(editor[k]))
      if (spots.length === 0) continue
      const at = pick(rnd, spots)
      assert.equal(asDiskText(editor.slice(0, at) + '#' + editor.slice(at + 1), saved), rawEdit(saved, at, '#'))
    }
  })

  test('asDiskText says what the editor says, and writes an unedited file back as it was', () => {
    const rnd = random(2)
    for (let n = 0; n < 3000; n++) {
      const saved = text(rnd, Math.floor(rnd() * 30))
      const edited = asEditorText(mutate(rnd, asEditorText(saved)))
      assert.equal(asEditorText(asDiskText(edited, saved)), edited)
      assert.equal(asDiskText(asEditorText(saved), saved), saved)
    }
  })
})
