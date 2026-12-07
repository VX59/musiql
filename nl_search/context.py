"""Per-job context shared by the NL search agent, tools, and validator."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import sessionmaker

# Short-id prefix per URI kind (docs/nl-search-latency.md section 3).
REF_PREFIX = {"record": "t", "album": "al", "artist": "ar"}


@dataclass
class RefTable:
    """Per-job short ids for catalog URIs: the LLM sees "t7", never "record:40Op…".

    The same URI always gets the same id within a job; ids are numbered per kind in
    order of first appearance. An id is "seen" exactly when it has been issued.
    """

    to_id: dict[str, str] = field(default_factory=dict)
    to_uri: dict[str, str] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)

    def ref(self, uri: str) -> str:
        existing = self.to_id.get(uri)
        if existing is not None:
            return existing
        prefix = REF_PREFIX[uri.split(":", 1)[0]]
        n = self.counters.get(prefix, 0) + 1
        self.counters[prefix] = n
        ref = f"{prefix}{n}"
        self.to_id[uri] = ref
        self.to_uri[ref] = uri
        return ref

    def resolve(self, ref) -> str | None:
        return self.to_uri.get(ref.strip()) if isinstance(ref, str) else None


@dataclass
class JobContext:
    job_id: str
    user_id: str
    access_level: int
    query: str
    trigger: str
    session_maker: sessionmaker
    emit: Callable[[str, dict], None]  # sync; emit(event_name, data_dict)
    # "history" (from /history): every tool only returns tracks the user has
    # played, and the history tools are available. "all": no history access.
    scope: str = "all"
    refs: RefTable = field(default_factory=RefTable)
    trace: list[dict] = field(default_factory=list)
    step: int = 0
    started_at: float = field(default_factory=time.monotonic)
