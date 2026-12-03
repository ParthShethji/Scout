import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from pydantic import Field
from .models import Model, Request, Intent, UserContext, Seed, Candidate, GateA, GateB


class PhaseDecision(Model):
    action: Literal["seed_ready", "candidates_ready", "clarify", "no_match"]
    summary: str = Field(max_length=600, description="Brief conclusion supported by tool observations, not a private reasoning transcript.")


class DiscoveryState(Model):
    request: Request
    phase: Literal["parse", "investigate", "gate_a", "repair", "retrieve", "gate_b", "done"] = "parse"
    prepare_only: bool = False
    seed_repairs: int = 0
    repair_stopped: bool = False
    seen_seeds: list[str] = Field(default_factory=list)
    intent: Intent | None = None
    category_id: str | None = None
    context: UserContext | None = None
    seed: Seed | None = None
    seed_hash: str | None = None
    gate_a: GateA | None = None
    gate_b: GateB | None = None
    candidates: dict[str, Candidate] = Field(default_factory=dict)
    discovered_agents: list[str] = Field(default_factory=list)
    feedback: list[str] = Field(default_factory=list)
    parser_repairs: int = 0
    retrieval_round: int = 0
    tool_calls: int = 0
    empty_search_observed: bool = False
    trace: list[dict] = Field(default_factory=list)

    warnings: list[str] = Field(default_factory=list)
    log_path: str | None = None
    run_id: str = ""
    started_at: float = Field(default_factory=time.monotonic, exclude=True)

    def record(self, event):
        event = {"timestamp": datetime.now(timezone.utc).isoformat(), "run_id": self.run_id,
                 "elapsed_ms": round((time.monotonic() - self.started_at) * 1000), **event}
        self.trace.append(event)
        if self.log_path:
            path = Path(self.log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f: f.write(json.dumps(event, default=str) + "\n")
        brief = {k: v for k, v in event.items() if k not in ("observation", "intent", "checks")}
        logging.getLogger("commerce.agent").info(json.dumps(brief, default=str))

    def warn(self, message):
        if message not in self.warnings:
            self.warnings.append(message)
            self.record({"stage": "warning", "message": message})

    def enter(self, phase):
        self.phase = phase
        self.record({"stage": "state", "node": phase, "retrieval_round": self.retrieval_round})
