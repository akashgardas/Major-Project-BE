"""Shared synthetic fixtures. This module can be imported without starting the app."""
import json
from pathlib import Path

from app.rosetta.schemas import GenerationOptions, GenerationRequest, Message

DATASET = Path(__file__).with_name("dataset.json")
GROQ_MODEL = "openai/gpt-oss-20b"


def dataset():
    return json.loads(DATASET.read_text(encoding="utf-8"))


def prompt(question, *, structured=False, history=False, options=None):
    messages = [Message(role="system", content="You are a concise educational assistant.")]
    if history:
        messages.extend([
            Message(role="user", content="I am reviewing introductory material."),
            Message(role="assistant", content="I can use a short example."),
        ])
    messages.append(Message(role="user", content=question))
    return GenerationRequest(
        messages=messages,
        generation=options or GenerationOptions(max_tokens=256),
        response_format="json_object" if structured else "text",
    )


def mcqs(data, **changes):
    return {"questions": [question | changes for question in data["mcqs"]]}


def roadmap(topics, variant="fork"):
    def node(identifier, title, order, *, stage=False, prerequisites=()):
        return {
            "id": identifier, "title": title, "description": f"Study {title.lower()}.",
            "kind": "stage" if stage else "topic", "parent_id": None if stage else "stage",
            "learning_objectives": [f"Describe {title.lower()}."],
            "prerequisite_ids": list(prerequisites), "required": True, "order": order,
        }

    first, second, third = topics
    nodes = [
        node("stage", "Core curriculum", 1, stage=True), node("first", first, 2),
        node("second", second, 3, prerequisites=("first",)),
        node("third", third, 4, prerequisites=("first",)),
    ]
    entries = ["first"]
    match variant:
        case "parallel":
            nodes[2]["prerequisite_ids"] = []
            entries.append("second")
        case "cycle":
            nodes[1]["prerequisite_ids"] = ["third"]
        case "orphan":
            nodes[2]["parent_id"] = "missing"
        case "duplicate_title":
            nodes[3]["title"] = second.upper() + "!"
        case "duplicate_order":
            nodes[3]["order"] = 3
        case "unreachable":
            nodes[2]["prerequisite_ids"] = []
        case "optional_prerequisite":
            nodes[1]["required"] = False
        case "linear":
            nodes[3]["prerequisite_ids"] = ["second"]
        case "duplicate_id":
            nodes[3]["id"] = "second"
    return {"nodes": nodes, "entry_topic_ids": entries}
