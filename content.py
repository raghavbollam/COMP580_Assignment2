import difflib
import re
import time

from dataclasses import dataclass
from typing import Callable, Dict, Hashable, List, Optional, Set, Tuple

from minhash import LSH, MinHash, Signature


DEFAULT_THRESH = 0.75
DEFAULT_MIN_CHARS = 200
DEFAULT_MIN_CHUNK_CHARS = 160
DEFAULT_MIN_SAVINGS = 0.20
DEFAULT_CONTEXT_LINES = 2

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_DIGITS_RE = re.compile(r"\d+")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_CHUNK_RE = re.compile(r"(\n\s*\n+)")
_READ_LINE_RE = re.compile(r"^\d+\t")
_QUOTE_RE = re.compile(r"^\s*(?:>\s*)+")
_ONE_QUOTE_RE = re.compile(r"^\s*>\s?")
_REPLY_LINE_RE = re.compile(r"^On .+ wrote:$")
_UNSAFE_PREFIXES = ("ERROR:", "BLOCKED:", "(exit ")


@dataclass(frozen=True)
class ContentDecision:
    text: str
    reused: bool
    source_id: Optional[str] = None
    sim: Optional[float] = None
    original_chars: int = 0
    output_chars: int = 0
    lookup_seconds: float = 0.0


@dataclass(frozen=True)
class ContentStats:
    outputs: int
    reused_outputs: int
    original_chars: int
    output_chars: int
    lookup_seconds: float

    @property
    def saved_chars(self) -> int:
        return self.original_chars - self.output_chars

    @property
    def savings_rate(self) -> float:
        if self.original_chars == 0:
            return 0.0
        return self.saved_chars / float(self.original_chars)


@dataclass(frozen=True)
class _StoredContent:
    text: str
    source_id: str
    tool_name: str
    chunk_num: Optional[int] = None


def content_tokens(text: str, mask_numbers: bool = True) -> List[str]:
    tokens = _TOKEN_RE.findall(str(text).casefold())
    if not mask_numbers:
        return tokens

    masked = []
    for token in tokens:
        if _HEX_RE.fullmatch(token) and any(char.isdigit() for char in token):
            masked.append("0")
        else:
            masked.append(_DIGITS_RE.sub("0", token))
    return masked


def content_shingles(text: str, size: int = 3, mask_numbers: bool = True) -> Set[str]:
    if size <= 0:
        raise ValueError("Shingle size must be positive")

    tokens = content_tokens(text, mask_numbers)
    if len(tokens) < size:
        return set()

    return {" ".join(tokens[i:i + size]) for i in range(len(tokens) - size + 1)}


class ContentReuse:
    def __init__(self, thresh: float = DEFAULT_THRESH, bands: int = 32, min_chars: int = DEFAULT_MIN_CHARS, min_chunk_chars: int = DEFAULT_MIN_CHUNK_CHARS, min_savings: float = DEFAULT_MIN_SAVINGS, context_lines: int = DEFAULT_CONTEXT_LINES, mask_numbers: bool = True, on_reuse: Optional[Callable[[ContentDecision], None]] = None) -> None:
        if not 0.0 <= thresh <= 1.0:
            raise ValueError("thresh must be between 0 and 1")
        if min_chars < 0 or min_chunk_chars < 0:
            raise ValueError("minimum character counts cannot be negative")
        if not 0.0 <= min_savings <= 1.0:
            raise ValueError("min_savings must be between 0 and 1")
        if context_lines < 0:
            raise ValueError("context_lines cannot be negative")

        self.thresh = thresh
        self.min_chars = min_chars
        self.min_chunk_chars = min_chunk_chars
        self.min_savings = min_savings
        self.context_lines = context_lines
        self.mask_numbers = mask_numbers
        self.on_reuse = on_reuse
        self.minhash = MinHash()
        self.index = LSH(minhash=self.minhash, bands=bands)
        self.chunk_index = LSH(minhash=self.minhash, bands=bands)
        self.records: Dict[Hashable, _StoredContent] = {}
        self.chunks: Dict[Hashable, _StoredContent] = {}
        self._next_id = 0
        self._outputs = 0
        self._reused_outputs = 0
        self._original_chars = 0
        self._output_chars = 0
        self._lookup_seconds = 0.0

    def process(self, output: object, source_id: Optional[str] = None, tool_name: str = "") -> ContentDecision:
        text = str(output)
        source_id = source_id or f"tool-output-{self._next_id + 1}"
        tool_name = str(tool_name or "")
        started = time.perf_counter()

        replacement = None
        matched_source = None
        matched_sim = None

        if self._safe_to_compare(text):
            replacement, matched_source, matched_sim = self._fold_whole(text, tool_name)
            if replacement is None:
                replacement, matched_source, matched_sim = self._fold_email_quote(text, tool_name)
            if replacement is None:
                replacement, matched_source, matched_sim = self._fold_chunks(text, tool_name)

        lookup_seconds = time.perf_counter() - started
        final_text = replacement if replacement is not None else text
        reused = replacement is not None

        self._store(text, source_id, tool_name)
        self._outputs += 1
        self._reused_outputs += int(reused)
        self._original_chars += len(text)
        self._output_chars += len(final_text)
        self._lookup_seconds += lookup_seconds

        decision = ContentDecision(
            text=final_text,
            reused=reused,
            source_id=matched_source,
            sim=matched_sim,
            original_chars=len(text),
            output_chars=len(final_text),
            lookup_seconds=lookup_seconds,
        )
        if decision.reused and self.on_reuse is not None:
            self.on_reuse(decision)
        return decision

    def stats(self) -> ContentStats:
        return ContentStats(
            outputs=self._outputs,
            reused_outputs=self._reused_outputs,
            original_chars=self._original_chars,
            output_chars=self._output_chars,
            lookup_seconds=self._lookup_seconds,
        )

    def reset(self) -> None:
        bands = self.index.bands
        self.index = LSH(minhash=self.minhash, bands=bands)
        self.chunk_index = LSH(minhash=self.minhash, bands=bands)
        self.records.clear()
        self.chunks.clear()
        self._next_id = 0
        self._outputs = 0
        self._reused_outputs = 0
        self._original_chars = 0
        self._output_chars = 0
        self._lookup_seconds = 0.0

    def _fold_whole(self, text: str, tool_name: str) -> Tuple[Optional[str], Optional[str], Optional[float]]:
        signature = self._signature(text)
        best = self._best_fold(text, signature, self.index, self.records, tool_name)
        if best is None:
            return None, None, None
        return best

    def _fold_chunks(self, text: str, tool_name: str) -> Tuple[Optional[str], Optional[str], Optional[float]]:
        parts = _CHUNK_RE.split(text)
        changed = False
        best_source = None
        best_sim = None

        for i in range(0, len(parts), 2):
            chunk = parts[i]
            if not self._safe_to_compare(chunk, self.min_chunk_chars):
                continue

            signature = self._signature(chunk)
            folded = self._best_fold(chunk, signature, self.chunk_index, self.chunks, tool_name)
            if folded is None:
                continue

            replacement, source_id, sim = folded
            parts[i] = replacement
            changed = True
            if best_sim is None or sim > best_sim:
                best_source = source_id
                best_sim = sim

        if not changed:
            return None, None, None

        folded_text = "".join(parts)
        if not self._worth_reusing(text, folded_text):
            return None, None, None
        return folded_text, best_source, best_sim

    def _fold_email_quote(self, text: str, tool_name: str) -> Tuple[Optional[str], Optional[str], Optional[float]]:
        if tool_name != "read_file":
            return None, None, None

        lines = text.splitlines()
        reply_line = None
        for i, line in enumerate(lines):
            clean_line = _READ_LINE_RE.sub("", line)
            if _REPLY_LINE_RE.fullmatch(clean_line):
                reply_line = i
                break

        if reply_line is None or reply_line + 1 >= len(lines):
            return None, None, None

        quoted_lines = []
        for line in lines[reply_line + 1:]:
            line = _READ_LINE_RE.sub("", line)
            quoted_lines.append(_ONE_QUOTE_RE.sub("", line))
        quoted = "\n".join(quoted_lines).strip()

        if len(quoted) < self.min_chunk_chars:
            return None, None, None

        signature = self._signature(quoted)
        folded = self._best_fold(quoted, signature, self.chunk_index, self.chunks, tool_name)
        if folded is None:
            return None, None, None

        marker, source_id, sim = folded
        folded_text = "\n".join(lines[:reply_line] + [marker])
        if not self._worth_reusing(text, folded_text):
            return None, None, None
        return folded_text, source_id, sim

    def _best_fold(self, text: str, signature: Signature, index: LSH, records: Dict[Hashable, _StoredContent], tool_name: str) -> Optional[Tuple[str, str, float]]:
        best = None

        for key in index.query_signature(signature):
            record = records[key]
            if record.tool_name != tool_name:
                continue

            sim = self.minhash.similarity(signature, index.get_signature(key))
            if sim < self.thresh:
                continue

            replacement = self._replacement(record, text, sim)
            if replacement is None or not self._worth_reusing(text, replacement):
                continue

            if best is None or len(replacement) < len(best[0]) or (len(replacement) == len(best[0]) and sim > best[2]):
                best = (replacement, record.source_id, sim)

        return best

    def _replacement(self, record: _StoredContent, text: str, sim: float) -> Optional[str]:
        label = self._source_label(record)
        if record.text == text:
            return f"[CONTENT REUSE: identical to {label}]"
        if record.tool_name == "read_file" and self._normalize_read_text(record.text) == self._normalize_read_text(text):
            return f"[CONTENT REUSE: identical to {label} after removing read-file line numbers and email quote prefixes]"

        diff = "\n".join(
            difflib.unified_diff(
                record.text.splitlines(),
                text.splitlines(),
                fromfile=label,
                tofile="current output",
                n=self.context_lines,
                lineterm="",
            )
        )
        if not diff:
            return None

        return (
            f"[CONTENT REUSE: base is {label}; MinHash similarity {sim:.3f}. "
            "The exact unified diff below preserves every changed value.]\n"
            f"{diff}"
        )

    def _store(self, text: str, source_id: str, tool_name: str) -> None:
        key = self._next_id
        self._next_id += 1
        record = _StoredContent(text=text, source_id=source_id, tool_name=tool_name)
        self.records[key] = record
        self.index.add_signature(key, self._signature(text))

        parts = _CHUNK_RE.split(text)
        chunk_num = 0

        email_body = self._email_body(text) if tool_name == "read_file" else None
        if email_body and len(email_body) >= self.min_chunk_chars:
            body_key = (key, 0)
            body_record = _StoredContent(
                text=email_body,
                source_id=source_id,
                tool_name=tool_name,
                chunk_num=0,
            )
            self.chunks[body_key] = body_record
            self.chunk_index.add_signature(body_key, self._signature(email_body))

        for i in range(0, len(parts), 2):
            chunk = parts[i]
            if not self._safe_to_compare(chunk, self.min_chunk_chars):
                continue

            chunk_num += 1
            chunk_key = (key, chunk_num)
            chunk_record = _StoredContent(
                text=chunk,
                source_id=source_id,
                tool_name=tool_name,
                chunk_num=chunk_num,
            )
            self.chunks[chunk_key] = chunk_record
            self.chunk_index.add_signature(chunk_key, self._signature(chunk))

    def _signature(self, text: str) -> Signature:
        return self.minhash.signature_for_shingles(content_shingles(text, mask_numbers=self.mask_numbers))

    def _safe_to_compare(self, text: str, min_chars: Optional[int] = None) -> bool:
        stripped = text.lstrip()
        if len(text) < (self.min_chars if min_chars is None else min_chars):
            return False
        return not any(stripped.startswith(prefix) for prefix in _UNSAFE_PREFIXES)

    def _worth_reusing(self, original: str, replacement: str) -> bool:
        if len(replacement) >= len(original):
            return False
        saved = len(original) - len(replacement)
        return saved / float(len(original)) >= self.min_savings

    @staticmethod
    def _source_label(record: _StoredContent) -> str:
        if record.chunk_num is None:
            return record.source_id
        if record.chunk_num == 0:
            return f"{record.source_id} email body"
        return f"{record.source_id} chunk {record.chunk_num}"

    @staticmethod
    def _normalize_read_text(text: str) -> str:
        lines = []
        for line in text.splitlines():
            line = _READ_LINE_RE.sub("", line)
            line = _QUOTE_RE.sub("", line)
            lines.append(line.rstrip())
        return "\n".join(lines).strip()

    @staticmethod
    def _email_body(text: str) -> Optional[str]:
        lines = [_READ_LINE_RE.sub("", line) for line in text.splitlines()]
        for i, line in enumerate(lines):
            if not line.strip():
                body = "\n".join(lines[i + 1:]).strip()
                return body or None
        return None
