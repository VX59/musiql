"""Per-job context shared by the NL search agent, tools, and validator."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import sessionmaker


@dataclass
class JobContext:
    job_id: str
    user_id: str
    access_level: int
    query: str
    trigger: str
    session_maker: sessionmaker
    emit: Callable[[str, dict], None]  # sync; emit(event_name, data_dict)
    seen_uris: set[str] = field(default_factory=set)
    trace: list[dict] = field(default_factory=list)
    step: int = 0
    started_at: float = field(default_factory=time.monotonic)
