"""Read question evidence from Codex rollout events."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import json
from pathlib import Path

SYNC_TOOL = "request_user_input"
ASYNC_TOOL = "request_user_input_async"
REPLY_OPEN = "<send_user_message_question_reply>"
REPLY_CLOSE = "</send_user_message_question_reply>"


@dataclass
class Question:
    id: str
    wording: str
    header: str
    options: list[dict]
    answer: str = ""
    answered_at: str = ""

    def view(self) -> dict:
        return {"id": self.id, "question": self.wording, "header": self.header, "options": self.options}


@dataclass
class Call:
    id: str
    at: str
    tool: str
    questions: list[Question]


@dataclass
class History:
    events: list[dict] = field(default_factory=list)
    calls: dict[str, Call] = field(default_factory=dict)
    active_calls: set[str] = field(default_factory=set)


def decoded(value: object) -> object:
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def question_of(raw: dict, tool: str, index: int) -> Question | None:
    wording = raw.get("title" if tool == ASYNC_TOOL else "question")
    identifier = str(index) if tool == ASYNC_TOOL else raw.get("id")
    if not isinstance(wording, str) or not wording.strip() or not isinstance(identifier, str) or not identifier:
        return None
    options = raw.get("options")
    return Question(identifier, wording, str(raw.get("header") or ""), [
        option if isinstance(option, dict) else {"label": option}
        for option in options if isinstance(option, (dict, str))] if isinstance(options, list) else [])


def build_call(payload: dict, at: str) -> Call | None:
    tool, identifier = payload.get("name"), payload.get("call_id")
    if tool not in (SYNC_TOOL, ASYNC_TOOL) or not isinstance(identifier, str) or not identifier:
        return None
    arguments = decoded(payload.get("arguments"))
    raw = arguments.get("questions") if isinstance(arguments, dict) else None
    if not isinstance(raw, list) or not raw:
        return None
    questions = [question_of(question, tool, index) if isinstance(question, dict) else None
                 for index, question in enumerate(raw)]
    valid = [question for question in questions if question is not None]
    if len(valid) != len(raw) or len({question.id for question in valid}) != len(raw):
        return None
    return Call(identifier, at, tool, valid)


def settle(question: Question, answer: str, at: str) -> None:
    if not question.answered_at and answer.strip():
        question.answer, question.answered_at = answer, at


def sync_answers(call: Call, output: object, at: str) -> None:
    result = decoded(output)
    answers = result.get("answers") if isinstance(result, dict) else None
    if not isinstance(answers, dict):
        return
    for question in call.questions:
        value = answers.get(question.id)
        selected = value.get("answers") if isinstance(value, dict) else None
        if isinstance(selected, list) and selected and all(isinstance(label, str) and label.strip() for label in selected):
            settle(question, "\n".join(selected), at)


def async_answers(calls: dict[str, Call], text: str, at: str) -> bool:
    text = text.strip()
    if not text.startswith(REPLY_OPEN) or not text.endswith(REPLY_CLOSE):
        return False
    replies = decoded(text[len(REPLY_OPEN):-len(REPLY_CLOSE)])
    if not isinstance(replies, list):
        return True
    for reply in replies:
        if not isinstance(reply, dict):
            continue
        identifier = decoded(reply.get("questionItemId"))
        answer = reply.get("answer")
        if (not isinstance(identifier, list) or len(identifier) != 3 or identifier[0] != ASYNC_TOOL
                or not isinstance(identifier[1], str) or type(identifier[2]) is not int
                or not isinstance(answer, str)):
            continue
        call = calls.get(identifier[1])
        index = identifier[2]
        if (call and call.tool == ASYNC_TOOL and 0 <= index < len(call.questions)
                and reply.get("question") == call.questions[index].wording):
            settle(call.questions[index], answer, at)
    return True


def native_user_input(payload: dict) -> Iterator[str]:
    if payload.get("type") != "message" or payload.get("role") != "user":
        return
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    items = metadata.get("content_item_metadata") if isinstance(metadata, dict) else None
    content = payload.get("content")
    if not isinstance(items, list) or not isinstance(content, list) or len(items) != len(content):
        return
    for item, provenance in zip(content, items, strict=True):
        if (isinstance(item, dict) and item.get("type") == "input_text" and isinstance(text := item.get("text"), str)
                and isinstance(provenance, dict) and isinstance(source := provenance.get("provenance"), dict)
                and source.get("type") == "user"):
            yield text


def history(path: Path) -> History:
    import scan_sessions

    found = History()
    for row in scan_sessions.iter_jsonl(path):
        payload, at = row.get("payload"), row.get("timestamp")
        if not isinstance(payload, dict) or not isinstance(at, str) or not scan_sessions.parse_time(at):
            continue
        kind = payload.get("type")
        if row.get("type") == "event_msg":
            if kind in ("task_complete", "turn_aborted", "task_started", "turn_started"):
                found.active_calls.clear()
            if (kind == "user_message" and isinstance(message := payload.get("message"), str)
                    and message and not message.lstrip().startswith(REPLY_OPEN)):
                found.events.append({"at": at, "kind": "user", "text": message})
        elif row.get("type") == "response_item":
            if kind == "function_call" and (call := build_call(payload, at)) and call.id not in found.calls:
                found.calls[call.id] = call
                found.active_calls.add(call.id)
                found.events.append({"at": at, "kind": call.tool, "id": call.id,
                                     "text": json.dumps([question.view() for question in call.questions],
                                                        ensure_ascii=False)})
            elif kind == "function_call_output" and isinstance(identifier := payload.get("call_id"), str):
                call = found.calls.get(identifier)
                if call and call.tool == SYNC_TOOL:
                    sync_answers(call, payload.get("output"), at)
                    found.active_calls.discard(identifier)
            elif kind == "message" and payload.get("role") == "assistant":
                if message := scan_sessions.message_text(payload):
                    found.events.append({"at": at, "kind": "assistant", "text": message})
            else:
                for message in native_user_input(payload):
                    if not async_answers(found.calls, message, at):
                        found.events.append({"at": at, "kind": "user", "text": message})
    return found
