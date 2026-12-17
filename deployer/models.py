"""Records shared by storage and deployment coordination."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Job:
    id: int
    name: str
    kind: str
    state: str
    stage: str
    payload: dict
    error: str = ""
    created_at: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0
    summary: str = ""

    @classmethod
    def from_row(cls, row):
        import json
        keys = row.keys() if hasattr(row, "keys") else ()
        return cls(
            row["id"], row["name"], row["kind"], row["state"],
            row["stage"], json.loads(row["payload"]),
            row["error"] if "error" in keys else "",
            row["created_at"] if "created_at" in keys else 0.0,
            row["started_at"] if "started_at" in keys else 0.0,
            row["finished_at"] if "finished_at" in keys else 0.0,
            row["summary"] if "summary" in keys else "",
        )
