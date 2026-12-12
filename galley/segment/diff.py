"""Sentence-granular diffs between two versions of a LaTeX file.

The output is a flat list of *ops* covering the whole file in order. An `equal`
op aligns text both sides agree on, allowing for reflow. A `change` op carries
the old text and the new text side by side. The client decides which
changes it accepts, assembles the whole buffer, and the backend writes that
buffer to the file. There is no patch offset to get wrong.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Literal

from .tokenizer import Segment, segment

OpType = Literal["equal", "change"]
WordOp = Literal["same", "del", "ins"]

_WORDS = re.compile(r"\s+|[^\s]+")
_GAP = " \t\r\n"


@dataclass
class WordSpan:
    op: WordOp
    text: str

    def as_dict(self) -> dict[str, object]:
        return {"op": self.op, "text": self.text}


@dataclass
class DiffOp:
    """One run of the file: either agreed text, or a proposed change."""

    id: int
    type: OpType
    old: str
    new: str
    old_words: list[WordSpan] = field(default_factory=lambda: [])
    new_words: list[WordSpan] = field(default_factory=lambda: [])
    kinds: list[str] = field(default_factory=lambda: [])

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "type": self.type,
            "old": self.old,
            "new": self.new,
            "old_words": [w.as_dict() for w in self.old_words],
            "new_words": [w.as_dict() for w in self.new_words],
            "kinds": sorted(set(self.kinds)),
        }


def diff_text(old_src: str, new_src: str) -> list[DiffOp]:
    """Sentence-level ops turning `old_src` into `new_src`."""
    return diff_segments(segment(old_src), segment(new_src))


def diff_segments(old: list[Segment], new: list[Segment]) -> list[DiffOp]:
    matcher = difflib.SequenceMatcher(
        a=[s.key for s in old], b=[s.key for s in new], autojunk=False
    )
    ops: list[DiffOp] = []
    next_id = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        old_segs, new_segs = old[i1:i2], new[j1:j2]
        if tag == "equal":
            # Alignment may ignore prose reflow. Keep both byte sequences so
            # the default assembly can preserve the working copy exactly.
            ops.append(
                DiffOp(
                    id=next_id,
                    type="equal",
                    old="".join(s.text for s in old_segs),
                    new="".join(s.text for s in new_segs),
                    kinds=[s.kind for s in old_segs],
                )
            )
            next_id += 1
            continue

        # A replace of equal length is n sentences rewritten one for one, and
        # each pair gets its own accept/reject. Anything else is one op.
        if tag == "replace" and len(old_segs) == len(new_segs):
            pairs = list(zip(old_segs, new_segs))
        else:
            pairs = [(old_segs, new_segs)]

        for a, b in pairs:
            a_list = [a] if isinstance(a, Segment) else list(a)
            b_list = [b] if isinstance(b, Segment) else list(b)
            old_text = "".join(s.text for s in a_list)
            new_text = "".join(s.text for s in b_list)
            ow, nw = word_diff(old_text, new_text)
            ops.append(
                DiffOp(
                    id=next_id,
                    type="change",
                    old=old_text,
                    new=new_text,
                    old_words=ow,
                    new_words=nw,
                    kinds=[s.kind for s in a_list + b_list],
                )
            )
            next_id += 1
    return _coalesce_equal(ops)


def _coalesce_equal(ops: list[DiffOp]) -> list[DiffOp]:
    """Merge neighbouring `equal` ops so the UI shows one context block."""
    out: list[DiffOp] = []
    for op in ops:
        if out and out[-1].type == "equal" == op.type:
            prev = out[-1]
            prev.old += op.old
            prev.new += op.new
            prev.kinds += op.kinds
            continue
        out.append(op)
    for n, op in enumerate(out):
        op.id = n
    return out


def word_diff(old: str, new: str) -> tuple[list[WordSpan], list[WordSpan]]:
    """Word-level spans inside one changed sentence, for inline emphasis."""
    a, b = _WORDS.findall(old), _WORDS.findall(new)
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    old_spans: list[WordSpan] = []
    new_spans: list[WordSpan] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        at, bt = "".join(a[i1:i2]), "".join(b[j1:j2])
        if tag == "equal":
            _push(old_spans, "same", at)
            _push(new_spans, "same", bt)
        else:
            _push(old_spans, "del", at)
            _push(new_spans, "ins", bt)
    return old_spans, new_spans


def _push(spans: list[WordSpan], op: WordOp, text: str) -> None:
    if not text:
        return
    if spans and spans[-1].op == op:
        spans[-1].text += text
        return
    spans.append(WordSpan(op, text))


def _open_comment(text: str) -> bool:
    """An unescaped percent on the final line consumes whatever follows."""
    i = max(text.rfind("\r"), text.rfind("\n")) + 1
    while i < len(text):
        if text[i] == "%":
            return True
        # Skip escaped pairs, including a backslash escaping another one.
        i += 2 if text[i] == "\\" else 1
    return False


def _comment_break(left: DiffOp, right: DiffOp, before: str) -> str:
    """Prefer the comment's own terminator, then the adjacent line ending."""
    for text in (left.new, before):
        i = max(text.rfind("\r"), text.rfind("\n"))
        if i >= 0:
            return "\r\n" if text[i - 1:i + 1] == "\r\n" else text[i]
    match = re.search(r"\r\n?|\n", right.new)
    return match.group() if match else "\n"


def _takes_separator(op: DiffOp, accepted: set[int], edited: dict[int, str]) -> bool:
    """An empty rewrite cancels the insertion. Explicit whitespace wins."""
    if op.type != "change" or op.old or not op.new:
        return False
    text = edited.get(op.id)
    if text is None:
        return op.id in accepted
    # An unchanged proposal (even a blank line) saves exactly like acceptance.
    return text == op.new or (bool(text) and text[0] not in _GAP)


def apply_ops(
    ops: list[DiffOp],
    accepted: set[int],
    edited: dict[int, str] | None = None,
) -> str:
    """The buffer that results from these choices.

    Three answers per change, not two: your wording (the default), Claude's
    (`accepted`), or a sentence you wrote yourself (`edited`), which beats
    both — the draft is a suggestion, and what lands is what you decided.

    This is the client's rule, written once here so the invariant the tests
    assert is the same arithmetic the merge pane does.
    """
    edited = edited or {}
    parts: list[str] = []
    previous: DiffOp | None = None
    for i, op in enumerate(ops):
        if op.id in edited:
            text = edited[op.id]
            # A paragraph break can belong to the insertion itself.
            if text != op.new and _takes_separator(op, accepted, edited):
                text = op.new.removesuffix(op.new.lstrip(_GAP)) + text
        elif op.id in accepted:
            text = op.new
        elif op.type == "equal" and i + 1 < len(ops) and _takes_separator(ops[i + 1], accepted, edited):
            # A sentence or comment owns its trailing break. Take only that
            # separator, leaving unrelated reflow alone.
            text = op.old.rstrip(_GAP) + op.new.removeprefix(op.new.rstrip(_GAP))
        else:
            text = op.old

        if not text:
            continue
        # Check both edges of a rewrite against the text actually being saved.
        # Indentation alone cannot terminate a LaTeX comment.
        if (
            previous and (previous.id in edited or op.id in edited)
            and _open_comment(parts[-1]) and not text.lstrip(" \t").startswith(("\r", "\n"))
        ):
            if previous.type == "equal":
                parts[-1] = parts[-1].rstrip(" \t")
            parts.append(_comment_break(previous, op, parts[-2] if len(parts) > 1 else ""))
        parts.append(text)
        previous = op
    return "".join(parts)
