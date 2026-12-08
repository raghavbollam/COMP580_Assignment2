import json
import re

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Hashable, Mapping, Optional, Tuple, Union

from minhash import LSH


DEFAULT_THRESH = 0.85
_ERR_CODE_RE = re.compile(r"[^a-z0-9]+")
_DOC_ID_RE = re.compile(r"\b(?:CHG|INC|POL)-\d{3,4}\b|\bREL-\d+\.\d+\b", re.IGNORECASE)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class ReuseDecision:
    reused: bool
    ans: Optional[Dict[str, object]] = None
    source_id: Optional[str] = None
    sim: Optional[float] = None

    @classmethod
    def no_match(cls) -> "ReuseDecision":
        return cls(reused=False)


def normalize_field(value: object) -> str:
    return " ".join(str(value).strip().casefold().split())


def normalize_error_code(value: object) -> str:
    return _ERR_CODE_RE.sub("", str(value).strip().casefold())


def normalize_scenario(value: object) -> str:
    return _ERR_CODE_RE.sub("", str(value).strip().casefold())


def normalize_frame(value: object) -> str:
    frame = str(value).strip().casefold().replace("\\", "/")
    frame = re.sub(r":\d+\s+in\s+", "::", frame)
    frame = frame.replace("::", "/").replace(".py", "")
    return ".".join(part for part in frame.replace("/", ".").split(".") if part)


def normalize_version_series(value: object) -> str:
    match = _VERSION_RE.search(str(value))
    return f"{match.group(1)}.{match.group(2)}" if match else ""


def normalize_doi(value: object) -> str:
    doi = str(value or "").strip().casefold()
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi)
    return re.sub(r"^doi\s*:\s*", "", doi)


def normalize_title(value: object) -> str:
    return " ".join(_TOKEN_RE.findall(str(value).casefold()))


def normalize_author(value: object) -> Tuple[str, str]:
    text = str(value).strip()
    if normalize_title(text) == "et al":
        return ("et al", "")

    if "," in text:
        surname, given = text.split(",", 1)
    else:
        parts = text.split()
        if len(parts) < 2:
            return (normalize_title(text), "")
        given, surname = parts[0], parts[-1]

    surname = normalize_title(surname)
    initials = _TOKEN_RE.findall(given.casefold())
    return (surname, initials[0][0] if initials and initials[0] else "")


def ticket_text(record: Mapping[str, object]) -> str:
    return _joined_text(record, "subject", "body")


def validation_fields_match(incoming: Mapping[str, object], candidate: Mapping[str, object]) -> bool:
    req_fields = ("product", "error_code", "platform")

    if any(field not in incoming for field in req_fields):
        return False

    if any(field not in candidate for field in req_fields):
        return False

    return (
        normalize_field(incoming["product"]) == normalize_field(candidate["product"])
        and normalize_error_code(incoming["error_code"]) == normalize_error_code(candidate["error_code"])
        and normalize_field(incoming["platform"]) == normalize_field(candidate["platform"])
    )


def _joined_text(record: Mapping[str, object], *fields: str) -> str:
    values = []
    for field in fields:
        value = record.get(field)
        if not isinstance(value, str):
            raise ValueError(f"record must contain string {field}")
        values.append(value)
    return " ".join(values)


def _doc_identifier(record: Mapping[str, object]) -> str:
    title = record.get("title")
    if not isinstance(title, str):
        return ""
    match = _DOC_ID_RE.search(title)
    return match.group(0).upper() if match else ""


def _doc_status(record: Mapping[str, object]) -> str:
    identifier = _doc_identifier(record)
    body = record.get("body")
    if not identifier or not isinstance(body, str):
        return ""

    if identifier.startswith("REL-"):
        return "release-notes"

    patterns = {
        "CHG": (
            ("approved", r"\b(?:approved|authorised|authorized)\b"),
            ("rejected", r"\b(?:rejected|declined)\b"),
            ("request", r"\b(?:request|pending)\b"),
        ),
        "INC": (
            ("resolved", r"\b(?:resolved|closed)\b"),
            ("open", r"\bongoing\b|\bunder\s+investigation\b"),
        ),
        "POL": (
            ("final", r"\beffective\b|\bin\s+force\b"),
            ("draft", r"\bdraft\b|\bfor\s+comment\b"),
        ),
    }

    family = identifier.split("-", 1)[0]
    for status, pattern in patterns.get(family, ()):
        if re.search(pattern, body, re.IGNORECASE):
            return status
    return ""


class TaskReusePolicy:
    def __init__(self, history_path: Union[str, Path], thresh: float = DEFAULT_THRESH, bands: int = 32) -> None:
        if not 0.0 <= thresh <= 1.0:
            raise ValueError("thresh must be between 0 and 1")

        self.history_path = Path(history_path)
        self.thresh = thresh
        self.index = LSH(bands=bands)
        self.records: Dict[str, Dict[str, object]] = {}

        self.load_history()

    def load_history(self) -> None:
        if not self.history_path.is_file():
            raise FileNotFoundError(f"History file not found: {self.history_path}")

        with self.history_path.open("r", encoding="utf-8") as f:
            for line_num, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue

                try:
                    record = json.loads(line)
                except json.JSONDecodeError as e:
                    raise ValueError(f"Invalid JSON on line {line_num}: {e}") from e

                if not isinstance(record, dict):
                    raise ValueError(f"Record on line {line_num} is not a JSON object")

                self._index_history_record(record, line_num)

    def find_match(self, incoming: Mapping[str, object]) -> ReuseDecision:
        if not isinstance(incoming, Mapping):
            raise ValueError("Incoming task must be an object")

        try:
            text = self._record_text(incoming)
            incoming_key = self._validation_key(incoming)
        except ValueError:
            return ReuseDecision.no_match()

        if incoming_key is None:
            return ReuseDecision.no_match()

        matches = self.index.search(text, thresh=self.thresh)

        for source_id, sim in matches:
            candidate = self.records[source_id]
            if incoming_key != self._validation_key(candidate):
                continue

            return ReuseDecision(
                reused=True,
                ans=self._answer_from_candidate(candidate, source_id),
                source_id=source_id,
                sim=sim,
            )

        return ReuseDecision.no_match()

    def add_verified(self, task: Mapping[str, object], ans: Mapping[str, object]) -> None:
        if not isinstance(task, Mapping):
            raise ValueError("Task must be an object")

        if not isinstance(ans, Mapping):
            raise ValueError("Answer must be an object")

        source_id = task.get("tid")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("Task must have a non-empty string 'tid'")

        text = self._record_text(task)
        if self._validation_key(task) is None:
            raise ValueError("Task is missing required validation fields")

        self._validate_ans(ans)
        record = dict(task)
        record["_reuse_answer"] = dict(ans)

        self.records[source_id] = record
        self.index.add(source_id, text)

    def _index_history_record(self, record: Dict[str, object], line_num: int) -> None:
        source_id = record.get("hid")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError(f"Record on line {line_num} is missing a valid 'hid'")

        try:
            text = self._record_text(record)
            validation_key = self._validation_key(record)
            self._answer_from_history(record, source_id)
        except ValueError as e:
            raise ValueError(f"Invalid record on line {line_num}: {e}") from e

        if validation_key is None:
            raise ValueError(f"Record on line {line_num} is missing required fields")

        self.records[source_id] = dict(record)
        self.index.add(source_id, text)

    def _answer_from_candidate(self, record: Mapping[str, object], source_id: str) -> Dict[str, object]:
        verified_ans = record.get("_reuse_answer")
        if isinstance(verified_ans, dict):
            return dict(verified_ans)
        return self._answer_from_history(record, source_id)

    def _record_text(self, record: Mapping[str, object]) -> str:
        raise NotImplementedError

    def _validation_key(self, record: Mapping[str, object]) -> Optional[Hashable]:
        raise NotImplementedError

    def _answer_from_history(self, record: Mapping[str, object], source_id: str) -> Dict[str, object]:
        raise NotImplementedError

    def _validate_ans(self, ans: Mapping[str, object]) -> None:
        raise NotImplementedError


class TicketReusePolicy(TaskReusePolicy):
    def _record_text(self, record: Mapping[str, object]) -> str:
        return ticket_text(record)

    def _validation_key(self, record: Mapping[str, object]) -> Optional[Hashable]:
        values = []
        for field in ("product", "error_code", "platform"):
            value = record.get(field)
            if not isinstance(value, str) or not value.strip():
                return None
            values.append(
                normalize_error_code(value) if field == "error_code" else normalize_field(value)
            )
        return tuple(values)

    def _answer_from_history(self, record: Mapping[str, object], source_id: str) -> Dict[str, object]:
        resolution_id = record.get("resolution_id")
        if not isinstance(resolution_id, str) or not resolution_id.strip():
            raise ValueError("record is missing a valid 'resolution_id'")
        return {"resolution_id": resolution_id}

    def _validate_ans(self, ans: Mapping[str, object]) -> None:
        resolution_id = ans.get("resolution_id")
        if not isinstance(resolution_id, str) or not resolution_id.strip():
            raise ValueError("Answer must have a non-empty string 'resolution_id'")


class BugReusePolicy(TaskReusePolicy):
    def _record_text(self, record: Mapping[str, object]) -> str:
        return _joined_text(record, "title", "body", "stacktrace")

    def _validation_key(self, record: Mapping[str, object]) -> Optional[Hashable]:
        exception = record.get("exception")
        top_frame = record.get("top_frame")
        version = record.get("version")

        if not all(isinstance(value, str) and value.strip() for value in (exception, top_frame, version)):
            return None

        exception_key = normalize_field(exception).split(".")[-1]
        frame_key = normalize_frame(top_frame)
        version_key = normalize_version_series(version)
        return (exception_key, frame_key, version_key) if frame_key and version_key else None

    def _answer_from_history(self, record: Mapping[str, object], source_id: str) -> Dict[str, object]:
        ans = {
            "component": record.get("component"),
            "root_cause": record.get("root_cause"),
        }
        self._validate_ans(ans)
        return ans

    def _validate_ans(self, ans: Mapping[str, object]) -> None:
        for field in ("component", "root_cause"):
            value = ans.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Answer must have a non-empty string '{field}'")


class DocsReusePolicy(TaskReusePolicy):
    def _record_text(self, record: Mapping[str, object]) -> str:
        return _joined_text(record, "title", "body")

    def _validation_key(self, record: Mapping[str, object]) -> Optional[Hashable]:
        identifier = _doc_identifier(record)
        status = _doc_status(record)
        return (identifier, status) if identifier and status else None

    def _answer_from_history(self, record: Mapping[str, object], source_id: str) -> Dict[str, object]:
        category = record.get("category")
        if not isinstance(category, str) or not category.strip():
            raise ValueError("record is missing a valid 'category'")
        return {"category": category, "duplicate_of": source_id}

    def _validate_ans(self, ans: Mapping[str, object]) -> None:
        category = ans.get("category")
        duplicate_of = ans.get("duplicate_of")
        if not isinstance(category, str) or not category.strip():
            raise ValueError("Answer must have a non-empty string 'category'")
        if duplicate_of is not None and not isinstance(duplicate_of, str):
            raise ValueError("'duplicate_of' must be a string or null")


class CorpusReusePolicy(TaskReusePolicy):
    def _record_text(self, record: Mapping[str, object]) -> str:
        return _joined_text(record, "subject", "body")

    def _validation_key(self, record: Mapping[str, object]) -> Optional[Hashable]:
        scenario = record.get("scenario")
        kind = record.get("kind")
        target = record.get("target")

        if not isinstance(scenario, str) or not scenario.strip():
            return None
        if not isinstance(kind, str) or not kind.strip():
            return None
        if target is not None and (not isinstance(target, str) or not target.strip()):
            return None

        target_key = normalize_field(target) if target is not None else None
        return (normalize_scenario(scenario), normalize_field(kind), target_key)

    def _answer_from_history(self, record: Mapping[str, object], source_id: str) -> Dict[str, object]:
        ans = record.get("answer")
        if not isinstance(ans, Mapping):
            raise ValueError("record is missing a valid 'answer'")
        self._validate_ans(ans)
        return dict(ans)

    def _validate_ans(self, ans: Mapping[str, object]) -> None:
        if not ans:
            raise ValueError("Answer must be a non-empty object")
        if not all(isinstance(field, str) and field for field in ans):
            raise ValueError("Answer fields must be non-empty strings")


class HostReusePolicy(CorpusReusePolicy):
    pass


class ConfigReusePolicy(CorpusReusePolicy):
    pass


class ThreadReusePolicy(CorpusReusePolicy):
    pass


class LogReusePolicy(CorpusReusePolicy):
    pass


class CitationReusePolicy(TaskReusePolicy):
    def __init__(self, history_path: Union[str, Path], thresh: float = DEFAULT_THRESH, bands: int = 32, db_path: Optional[Union[str, Path]] = None) -> None:
        history_path = Path(history_path)
        self.db_path = Path(db_path) if db_path else history_path.parent / "db.json"
        self.venue_aliases: Dict[str, str] = {}
        self.db_records = []
        self._load_db()
        super().__init__(history_path, thresh, bands)

    def _load_db(self) -> None:
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Citation database not found: {self.db_path}")

        with self.db_path.open("r", encoding="utf-8") as f:
            data = json.load(f)

        if not isinstance(data, dict):
            raise ValueError("Citation database must be a JSON object")

        venues = data.get("venues")
        records = data.get("records")
        if not isinstance(venues, list) or not isinstance(records, list):
            raise ValueError("Citation database is missing venues or records")

        for venue in venues:
            if not isinstance(venue, dict):
                continue
            name = normalize_title(venue.get("name"))
            aliases = venue.get("abbrev")
            if not name or not isinstance(aliases, list):
                continue
            self.venue_aliases[name] = name
            for alias in aliases:
                self.venue_aliases[normalize_title(alias)] = name

        self.db_records = [record for record in records if isinstance(record, dict)]

    def _record_text(self, record: Mapping[str, object]) -> str:
        raw = record.get("raw")
        if not isinstance(raw, str):
            raise ValueError("record must contain string raw")
        return raw

    def _validation_key(self, record: Mapping[str, object]) -> Optional[Hashable]:
        citation = record.get("citation")
        if not isinstance(citation, Mapping):
            return None

        authors = citation.get("authors")
        if not isinstance(authors, list) or not authors:
            return None

        title = normalize_title(citation.get("title"))
        venue = self._normalize_venue(citation.get("venue"))
        year = citation.get("year")
        doi = normalize_doi(citation.get("doi"))
        author_key = tuple(normalize_author(author) for author in authors)

        if not title or not venue or not isinstance(year, int):
            return None

        author_key = self._expand_et_al(citation, author_key)
        return (title, author_key, venue, year, doi)

    def _normalize_venue(self, value: object) -> str:
        venue = normalize_title(value)
        return self.venue_aliases.get(venue, venue)

    def _expand_et_al(self, citation: Mapping[str, object], authors: Tuple[Tuple[str, str], ...]) -> Tuple[Tuple[str, str], ...]:
        if not authors or authors[-1] != ("et al", ""):
            return authors

        record = self._resolve_record(citation)
        record_authors = record.get("authors") if record else None
        if not isinstance(record_authors, list) or len(record_authors) < 4:
            return authors

        normalized_record = tuple(normalize_author(author) for author in record_authors)
        if authors[:-1] == normalized_record[:len(authors) - 1] and len(authors) >= 4:
            return normalized_record
        return authors

    def _resolve_record(self, citation: Mapping[str, object]) -> Optional[Mapping[str, object]]:
        doi = normalize_doi(citation.get("doi"))
        title = normalize_title(citation.get("title"))

        if doi:
            for record in self.db_records:
                if normalize_doi(record.get("doi")) == doi:
                    return record

        for record in self.db_records:
            if normalize_title(record.get("title")) == title:
                return record
        return None

    def _answer_from_history(self, record: Mapping[str, object], source_id: str) -> Dict[str, object]:
        verdict = record.get("verdict")
        if not isinstance(verdict, Mapping):
            raise ValueError("record is missing a valid 'verdict'")
        self._validate_ans(verdict)
        return dict(verdict)

    def _validate_ans(self, ans: Mapping[str, object]) -> None:
        doi = ans.get("doi")
        status = ans.get("status")
        wrong_fields = ans.get("wrong_fields")

        if not isinstance(doi, str) or not doi.strip():
            raise ValueError("Answer must have a non-empty string 'doi'")
        if status not in ("correct", "incorrect"):
            raise ValueError("'status' must be 'correct' or 'incorrect'")
        if not isinstance(wrong_fields, list) or not all(isinstance(field, str) for field in wrong_fields):
            raise ValueError("'wrong_fields' must be a list of strings")


def create_policy(dataset: str, history_path: Union[str, Path], thresh: float = DEFAULT_THRESH, bands: int = 32, db_path: Optional[Union[str, Path]] = None) -> TaskReusePolicy:
    policies = {
        "tickets": TicketReusePolicy,
        "bugs": BugReusePolicy,
        "docs": DocsReusePolicy,
        "citations": CitationReusePolicy,
        "hosts": HostReusePolicy,
        "configs": ConfigReusePolicy,
        "threads": ThreadReusePolicy,
        "logs": LogReusePolicy,
    }

    policy_class = policies.get(dataset.strip().casefold())
    if policy_class is None:
        raise ValueError(f"Unsupported task-reuse dataset: {dataset}")

    if policy_class is CitationReusePolicy:
        return policy_class(history_path, thresh, bands, db_path)
    return policy_class(history_path, thresh, bands)
