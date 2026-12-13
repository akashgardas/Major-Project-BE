from collections import defaultdict
from dataclasses import dataclass
from typing import Mapping

from app.services.question_generation import normalize_text


@dataclass(frozen=True)
class ScoringQuestion:
    id: str
    correct_option: int
    subtopic: str


@dataclass(frozen=True)
class SubtopicScore:
    subtopic: str
    correct_count: int
    question_count: int
    accuracy: float


@dataclass(frozen=True)
class QuestionScore:
    correct_count: int
    question_count: int
    accuracy: float
    subtopic_accuracy: list[SubtopicScore]
    revision_recommendations: list[str]


def score_questions(questions: list[ScoringQuestion], answers: Mapping[str, int]) -> QuestionScore:
    question_ids = {question.id for question in questions}
    if not questions or len(question_ids) != len(questions) or question_ids != answers.keys():
        raise ValueError("Answer each question exactly once")

    groups = defaultdict(list)
    for question in questions:
        groups[normalize_text(question.subtopic)].append(question)

    subtopics = []
    for group in groups.values():
        correct = sum(answers[question.id] == question.correct_option for question in group)
        subtopics.append(SubtopicScore(group[0].subtopic, correct, len(group), round(100 * correct / len(group), 2)))

    subtopics.sort(key=lambda score: (score.accuracy, normalize_text(score.subtopic)))
    correct_count = sum(score.correct_count for score in subtopics)
    return QuestionScore(
        correct_count=correct_count,
        question_count=len(questions),
        accuracy=round(100 * correct_count / len(questions), 2),
        subtopic_accuracy=subtopics,
        revision_recommendations=[
            f"Review {score.subtopic} and retry the questions you missed."
            for score in subtopics
            if score.correct_count < score.question_count
        ],
    )
