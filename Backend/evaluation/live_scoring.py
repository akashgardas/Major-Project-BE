"""Prepare matched synthetic prompts and score returned outputs locally."""
import json
import re

from app.rosetta.schemas import GenerationOptions
from app.services.question_generation import normalize_text, validate_questions
from app.services.roadmap_generation import validate_roadmap

from .fixtures import prompt

ANSWER = re.compile(r"\s*Answer:\s*([-+]?[0-9]+)[ \t]*\r?\nExplanation:[ \t]*(\S.*)\s*", re.IGNORECASE | re.DOTALL)
INTEGER_OPTION = re.compile(r"[-+]?[0-9]+")


def build_request(case):
    task = case["task"]
    if task == "explanation":
        instruction = (
            f'{case["question"]}\nUse exactly these two labels: Answer (an integer without units), '
            'then Explanation (one to three sentences). Put each label at the start of its own line, '
            'followed by a colon and its content. Use no Markdown.'
        )
        max_tokens = 512
    elif task == "mcq":
        instruction = (
            f'Write one easy MCQ using this exact question stem: {case["question"]}\n'
            'Return a JSON object with one "questions" array containing one object with fields '
            '"question_text", "options", "correct_option", "explanation", "subtopic", and "difficulty". '
            'Give four distinct integer options as strings without units, an integer zero-based correct_option, '
            'a short explanation, a short subtopic label, and difficulty "easy".'
        )
        max_tokens = 768
    else:
        profile = json.dumps(case["profile"], ensure_ascii=False)
        instruction = (
            'Create a personalized curriculum graph for this fictional learner profile: ' + profile + '\n'
            'Use exactly one stage and three or four topic nodes. Return one JSON object with '
            '"nodes" and "entry_topic_ids". Every node contains "id" (unique lowercase slug), '
            '"title" (distinct), "description", "kind" ("stage" or "topic"), "parent_id" (null for the stage, '
            'stage ID for topics), "learning_objectives" (one to four short strings), "prerequisite_ids" '
            '(topic IDs only, empty for the stage), "required" (boolean), and "order" (unique positive integer). '
            'The stage must precede its topics. Required topics can only depend on required ones. '
            'Prerequisites must be earlier in the order. Include at least one required topic and either '
            'multiple entry topics or one prerequisite with multiple dependents. List all '
            'prerequisite-free topics in "entry_topic_ids"; every topic must be reachable. '
            'Prioritize the weak concept and fit the study time. Use no links or lesson content.'
        )
        max_tokens = 3000
    return prompt(
        instruction, structured=task != "explanation",
        options=GenerationOptions(temperature=0.2, max_tokens=max_tokens),
    )


def score(case, response):
    task = case["task"]
    result = {"structural_valid": False, "reference_match": None if task == "roadmap" else False}
    if response.finish_reason != "stop":
        return result
    if task == "explanation":
        match = ANSWER.fullmatch(response.text)
        if match:
            result.update(structural_valid=True, reference_match=int(match[1]) == case["reference"])
        return result
    try:
        if task == "roadmap":
            validate_roadmap(response.text)
            result["structural_valid"] = True
        else:
            question, = validate_questions(response.text, difficulty="easy", count=1)
            result["structural_valid"] = True
            options = [int(option) if INTEGER_OPTION.fullmatch(option) else None for option in question.options]
            result["reference_match"] = (
                normalize_text(question.question_text) == normalize_text(case["question"])
                and options.count(case["reference"]) == 1
                and options[question.correct_option] == case["reference"]
            )
    except ValueError:
        return result
    return result
