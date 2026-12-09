"""Stage A: draw weighted benchmark topics from the configured distribution."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .distribution import draw_topic_batch


STAGE_SPEC = {
    "letter": "A",
    "requires": (),
    "provides": ("topic",),
}


def run_stage(context: Any) -> dict[str, Any]:
    topic = context.values.get("topic")
    if topic is None:
        topic = draw_topic_batch(1, context.distribution)[0]
    path = context.stage_dir("A") / "topic.json"
    context.write_json(path, {"topic_draw": topic.to_dict()})
    context.artifacts["topic"] = path
    return {"topic": topic}
