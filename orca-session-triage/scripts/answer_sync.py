"""Record an answer under the inbox ids and decision keys that name the same ask."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import uuid

import ask_state
import hourly_state
import inbox_read
import lead_decisions


@dataclass(frozen=True)
class HandoffKeys:
    since: dict[str, datetime | None]
    by_ask: dict[str, list[str]]


def handoff_keys(ids: list[str], entries: list[dict], handed_off: Path, saved: Path) -> HandoffKeys:
    """Keys per ask and latest handoff time per key. An undated handoff requires an explicit answer."""
    requested = {value.partition(":")[0] for value in ids}
    reports = [item for item in entries if item.get("id") in requested and inbox_read.is_handoff(item)]
    if not reports:
        return HandoffKeys({}, {})
    known = list(lead_decisions.handed_off(handed_off))
    exact = {}
    for path in sorted(saved.glob("*.json"), reverse=True):
        item = json.loads(path.read_text(encoding="utf-8"))
        exact.setdefault(str(item.get("text") or "").strip(), item.get("decisions") or [])
    keys: dict[str, datetime | None] = {}
    by_ask = {}
    for report in reports:
        text = str(report.get("text") or "").strip()
        required = exact.get(text)
        if required is None:
            required = [item.decision for item in known if item.ask_id == report["id"] or re.search(
                r"(?<![A-Za-z0-9_/.-])" + re.escape(item.decision) + r"(?![A-Za-z0-9_/.-])", text)]
        by_ask[report["id"]] = required
        at = inbox_read.asked_at(report)
        for key in required:
            previous = keys.get(key)
            if key not in keys or at is None or previous is not None and at > previous:
                keys[key] = at
    return HandoffKeys(keys, by_ask)


def answer_parts(ref: tuple[str, frozenset[int]], records: dict[str, dict], entries: list[dict]) -> list[dict]:
    ask_id, numbers = ref
    if not numbers:
        ask = next(item for item in entries if item.get("id") == ask_id)
        numbers = frozenset(range(1, len(inbox_read.questions_of(ask)) + 1))
    return inbox_read.answer_parts(ask_id, numbers, records)


def automatic(previous: lead_decisions.Decision, ref: tuple[str, frozenset[int]] | None,
              deliveries: list[dict]) -> bool:
    if previous.from_ask is not None:
        return previous.from_ask
    if ref is None or previous.value is not None or previous.removal is not None:
        return False
    ask_id, numbers = ref
    eligible = {ask_id, *(f"{ask_id}:{number}" for number in numbers)}
    return any(item["id"] in eligible and item.get("how") == "send" and item.get("ts") == previous.decided_at
               and item.get("note") == previous.answer for item in deliveries)


def answer_text(parts: list[dict]) -> str:
    notes = []
    for part in parts:
        note = str(part.get("note") or "")
        notes.append(hourly_state.stamped_answer(note, part["ts"]) if hourly_state.ANSWERED_AT in note else note)
    return "\n".join(dict.fromkeys(notes))


@dataclass(frozen=True)
class InboxAnswer:
    ids: list[str]
    how: str
    answer: str
    at: str
    question: str
    line: int | None
    sender: Mapping[str, str | None]


def hourly_answers(items: list[tuple[int | None, dict]]) -> list[InboxAnswer]:
    entries = hourly_state.inbox_entries()
    if not entries:
        return []
    recorded = inbox_read.answer_records(inbox_read.answers_path())
    bindings = ask_state.handoff_bindings((item.decision, item.ask_id) for item in
                                          lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser()) if item.ask_id)
    planned = []
    for number, item in items:
        if item.get("withdrawn_at") or not item.get("answer"):
            continue
        ids = []
        for ask_id, parts in ask_state.references(item, entries, bindings=bindings):
            ids.extend([f"{ask_id}:{number}" for number in sorted(parts)] if parts else [ask_id])
        if not ids:
            continue
        try:
            checked = inbox_read.checked_answer_ids(",".join(dict.fromkeys(ids)), entries)
        except ValueError as error:
            if number is None:
                raise
            raise ValueError(f"nothing was recorded\nline {number}: {error}") from error
        replacement = (item.get("replaced") or [{}])[-1].get("replaced_at")
        grouped: dict[tuple[str, str], list[str]] = {}
        for key in checked:
            whole, _, part = key.partition(":")
            previous = recorded.get(key)
            if replacement and part:
                previous = next(iter(inbox_read.answer_parts(whole, (int(part),), recorded)), None)
            elif replacement and (previous is None or previous.get("how") not in inbox_read.SUBSTANTIVE_ANSWERS):
                entry = next((ask for ask in entries if ask.get("id") == whole), {})
                numbers = range(1, len(inbox_read.questions_of(entry)) + 1)
                parts = inbox_read.answer_parts(whole, numbers, recorded)
                if parts and len(parts) == len(numbers) and all(
                        item.get("how") in inbox_read.SUBSTANTIVE_ANSWERS for item in parts):
                    newest = max(parts, key=lambda item: datetime.fromisoformat(item["ts"]))
                    previous = {**newest, "note": answer_text(parts)}
            if previous is None or previous.get("how") not in inbox_read.SUBSTANTIVE_ANSWERS:
                how, at = (inbox_read.HOURLY_CORRECTION, replacement) if replacement else (
                    inbox_read.HOURLY_ANSWER, item["answered_at"])
            elif (replacement and previous.get("ts")
                  and (previous.get("how") != inbox_read.HOURLY_CORRECTION or previous["ts"] != replacement
                       or previous.get("note") != item["answer"])
                  and datetime.fromisoformat(previous["ts"]) <= datetime.fromisoformat(replacement)):
                how, at = inbox_read.HOURLY_CORRECTION, replacement
            else:
                continue
            grouped.setdefault((how, at), []).append(key)
            recorded.pop(key, None)
            recorded[key] = {"note": item["answer"], "how": how, "ts": at}
        sender = item.get("answered_by") or {"worktree": None, "session": None}
        if (handle := item.get("answered_in")) and not handle.startswith("/"):
            sender = {**sender, "handle": handle}
        planned.extend(InboxAnswer(keys, how, item["answer"], at, item["id"], number, sender)
                       for (how, at), keys in grouped.items())
    return planned


def update_corrected_keys(items: list[dict], questions: Iterable[dict]) -> None:
    corrected = [item for item in items if item.get("replaced") and not item.get("withdrawn_at")]
    if not corrected:
        return
    entries = hourly_state.inbox_entries()
    handoffs = list(lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser()))
    bound = ask_state.handoff_bindings((item.decision, item.ask_id) for item in handoffs if item.ask_id)
    handed_keys = {item.decision for item in handoffs}
    touched = [ref for item in corrected for ref in ask_state.references(item, entries, bindings=bound)]
    if not touched:
        return
    records = {key: value for key, value in inbox_read.answer_records(inbox_read.answers_path()).items()
               if value.get("how") in inbox_read.SUBSTANTIVE_ANSWERS}
    path = Path(os.environ.get("TRIAGE_LEAD_DECISIONS") or lead_decisions.DEFAULT_LOG).expanduser()
    deliveries = list(inbox_read.answer_entries(inbox_read.answers_path()))
    with lead_decisions.appending(path) as append_decisions:
        updates = []
        for key, previous in lead_decisions.latest(lead_decisions.records(path)).items():
            ask_id = bound[key].ask_id if key in bound else None
            ref = (ask_state.handoff_target(key, ask_id, entries, questions)
                   if key in handed_keys else ask_state.reference(key, entries))
            if (ref is None or not automatic(previous, ref, deliveries)
                    or not any(ask_state.overlaps(ref, given) for given in touched)
                    or not ask_state.covered(ref, list(records), entries)):
                continue
            parts = answer_parts(ref, records, entries)
            newest = max((part for part in parts if part.get("how") == inbox_read.HOURLY_CORRECTION),
                         key=lambda part: datetime.fromisoformat(part["ts"]), default=None)
            answer = answer_text(parts)
            if (newest and datetime.fromisoformat(newest["ts"]) >= datetime.fromisoformat(previous.decided_at)
                    and answer != previous.answer):
                updates.append(lead_decisions.Decision(uuid.uuid4().hex, key, answer, newest["ts"], from_ask=True,
                                                       sender=newest.get("sender")))
        if updates:
            append_decisions(*updates)


class MissingHandoffAnswers(ValueError):
    def __init__(self, keys: set[str]) -> None:
        self.keys = sorted(keys)
        super().__init__("未回答のキー: " + ", ".join(self.keys))


def record(ids: list[str], answer: str, how: str, *, at: str | None = None,
           decisions: Mapping[str, str | lead_decisions.Decision] | None = None, state_file: Path | None = None,
           decisions_file: Path | None = None, handed_off_file: Path | None = None,
           handoff: HandoffKeys | None = None,
           hold_id: str | None = None, hold_due_at: str | None = None) -> dict:
    """Validate related hourly answers first, then persist their shared text and timestamp.

    Repeating a completed delivery is safe. Each store keeps its existing lock; a failed write
    raises so the sender can report that delivery succeeded but recording needs repair.
    """
    state_file = (state_file or Path(hourly_state.DEFAULT_STATE)).expanduser()
    decisions_file = (decisions_file or Path(os.environ.get("TRIAGE_LEAD_DECISIONS") or lead_decisions.DEFAULT_LOG)).expanduser()
    handed_off_file = (handed_off_file or Path(os.environ.get("TRIAGE_HANDED_OFF") or lead_decisions.HANDED_OFF_LOG)).expanduser()
    when = at or hourly_state.stamp()
    hourly_state.recorded_at(when)
    entries = inbox_read.inbox_entries(inbox_read.paths()[0]) if ids else []
    state_file.parent.mkdir(parents=True, exist_ok=True)
    with state_file.with_name(state_file.name + ".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with lead_decisions.appending(decisions_file) as append_decisions:
            data = hourly_state.read(state_file)
            questions = data["questions"].values()
            handoffs = list(lead_decisions.handed_off(handed_off_file))
            bound = ask_state.handoff_bindings((item.decision, item.ask_id) for item in handoffs if item.ask_id)
            log = inbox_read.answers_path()
            recorded = inbox_read.answer_records(log)
            histories: dict[str, list[dict]] = {}
            last_mark = {}
            for entry in inbox_read.answer_entries(log):
                if entry.get("how") in inbox_read.DELIVERY_ANSWERS:
                    histories.setdefault(entry["id"], []).append(entry)
                elif handoff and entry.get("how") == how:
                    last_mark[entry["id"]] = entry
            records = {key: value for key, value in recorded.items() if value.get("how") in inbox_read.SUBSTANTIVE_ANSWERS}
            sender = inbox_read.answer_sender()
            touched = [ref for value in ids if (ref := ask_state.reference(value, entries))]
            is_delivery = how in inbox_read.DELIVERY_ANSWERS
            manual_records = [key for key, value in records.items() if value.get("how") in inbox_read.HOURLY_ANSWERS]
            posted = inbox_read.posted_backlog_approvals(entries, inbox_read.withdrawal_times(entries)) if is_delivery else {}
            relevant = any(ask_state.overlaps(ref, given) for item in questions
                           if not item.get("withdrawn_at") for ref in ask_state.references(item, entries, bindings=bound)
                           for given in touched)
            new_delivery: dict[str, tuple[str, str | None]] = {}
            retries = []
            obsolete = False
            for key in ids:
                if not is_delivery:
                    new_delivery[key] = (answer, None)
                    continue
                history = histories.get(key) or []
                ref = ask_state.reference(key, entries)
                parts = answer_parts(ref, records, entries) if ref else []
                manual = [part for part in parts if part.get("how") in inbox_read.HOURLY_ANSWERS]
                source_at = max((part["ts"] for part in manual), key=datetime.fromisoformat, default=None)
                previous = history[-1] if history else None
                corrected = any(item.get("how") == inbox_read.HOURLY_CORRECTION for item in manual)
                original = answer_text(parts) if manual and ref and ask_state.covered(ref, list(records), entries) else None
                prior = next((item for item in reversed(history) if item.get("sent_text", item.get("note")) == answer), None)
                if prior is not None:
                    earlier_revision = corrected and (prior is not previous or source_at != prior.get("answer_at")
                                                      or original != prior.get("note"))
                    if not earlier_revision or original != prior.get("note"):
                        retries.append(prior["ts"])
                        obsolete |= earlier_revision
                        continue
                if manual:
                    same_session = all(inbox_read.same_answer_session(item.get("sender"), sender) for item in manual)
                    if not same_session and original != answer:
                        raise ValueError(f"ask {key}: answer already recorded by another session")
                if (previous and corrected and source_at == previous.get("answer_at")
                        and original == previous.get("note")):
                    retries.append(previous["ts"])
                    continue
                if previous and not corrected:
                    raise ValueError(f"ask {key} already has a different delivered answer; inspect it before replacing it")
                text = original if original is not None else (
                    hourly_state.stamped_answer(answer, when) if relevant or hourly_state.ANSWERED_AT in answer else answer)
                new_delivery[key] = (text, source_at)
                if key not in records:
                    records[key] = {"id": key, "note": text, "ts": when, "how": how}
            if retries and not new_delivery:
                when = max(retries, key=datetime.fromisoformat)
                if obsolete:
                    return {"questions": [], "decisions": [], "at": when}
            latest = lead_decisions.latest(lead_decisions.records(decisions_file))
            required = handoff.since if handoff else {}
            expired = {key for key, since in required.items() if since and key in latest
                       and datetime.fromisoformat(latest[key].decided_at) <= since}
            if required:
                expired.update(key for question in ask_state.active(data)
                               for key in ask_state.active_keys(question, bound)
                               if key in required and key in latest and not ask_state.answer_follows_question(
                                   latest[key], question["at"]))
            explicit = {}
            supplied = {}
            for key, value in (decisions or {}).items():
                previous = latest.get(key)
                if isinstance(value, lead_decisions.Decision):
                    if previous and datetime.fromisoformat(value.decided_at) < datetime.fromisoformat(previous.decided_at):
                        raise ValueError(f"{key} has a newer lead decision")
                    supplied[key] = value
                    explicit[key] = value.answer
                    continue
                text = value
                checked_at = previous.decided_at if previous and previous.answer == text and key not in expired else when
                explicit[key] = (hourly_state.stamped_answer(text, checked_at)
                                 if not is_delivery or hourly_state.ANSWERED_AT in text else text)
            keys = dict(explicit)
            handed_keys = {item.decision for item in handoffs}
            known = set(handed_keys)
            known.update(latest)
            known.update(key for item in questions
                         for key in [item.get("decision") or "", *(item.get("covers") or [])])
            refs_by_key = {key: (ask_state.handoff_target(key, bound[key].ask_id if key in bound else None, entries, questions)
                                 if key in handed_keys else ask_state.reference(key, entries)) for key in known}
            answers_by_key = {key: answer_text(answer_parts(ref, records, entries)) for key, ref in refs_by_key.items()
                              if ref and ask_state.covered(ref, list(records), entries)}
            for key, text in answers_by_key.items():
                if (ref := refs_by_key[key]) and any(ask_state.overlaps(ref, given) for given in touched):
                    keys.setdefault(key, text)
            deliveries = [entry for history in histories.values() for entry in history]
            auto_keys = {key for key in keys.keys() | required.keys() if key in latest
                         and automatic(latest[key], refs_by_key.get(key), deliveries)}
            missing = required.keys() - explicit.keys()
            for key in sorted(missing):
                if not required[key] or key not in latest or key in expired or key in auto_keys:
                    continue
                supplied[key] = latest[key]
                keys[key] = latest[key].answer
                at_jst = datetime.fromisoformat(latest[key].decided_at).astimezone(hourly_state.JST)
                print(f"記録済み: {key}（{at_jst:%H:%M}）", file=sys.stderr)
                missing.remove(key)
            if missing:
                raise MissingHandoffAnswers(missing)
            for key in required.keys() & explicit.keys():
                previous = latest.get(key)
                if (previous and key not in expired and key not in auto_keys and previous.answer == explicit[key]
                        and (key not in supplied or (previous.removal == supplied[key].removal
                                                    and previous.value == supplied[key].value))):
                    supplied[key] = previous
            decision_times = {key: value.decided_at for key, value in supplied.items()}
            decision_times.update({key: when for key in explicit.keys() - supplied.keys()})
            for key, text in keys.items():
                if key not in latest:
                    continue
                if latest[key].answer != text and datetime.fromisoformat(latest[key].decided_at) > datetime.fromisoformat(when):
                    raise ValueError(f"{key} has a newer lead decision; the delivered answer was not replayed over it")
                if key not in explicit and key not in auto_keys:
                    keys[key] = latest[key].answer
            changed = []
            for key, item in data["questions"].items():
                if item.get("withdrawn_at"):
                    continue
                refs = ask_state.references(item, entries, bindings=bound)
                matched = any(ask_state.overlaps(ref, given) for ref in refs for given in touched)
                covered = matched and all(ask_state.covered(ref, list(records), entries) for ref in refs)
                bindings = item.get("covers") or ([item["decision"]] if item.get("decision") in keys else [])
                if any(not ask_state.same_bound_ask(item, bound.get(value), value)
                       or (target := refs_by_key.get(value)) and not any(ask_state.overlaps(target, ref) for ref in refs)
                       for value in bindings):
                    continue
                source = ask_state.reference(item.get("ask_id") or "", entries)
                if source and source[1]:
                    # Completing a whole-ask key must not replace a selected part with combined answers.
                    bindings = [value for value in bindings if (ref := refs_by_key.get(value)) is None
                                or ref[0] != source[0] or ref[1] and ref[1] <= source[1]]
                if (matched and inbox_read.same_answer_session(item.get("answered_by"), sender) and item.get("answer") is not None
                        and how in inbox_read.DELIVERY_ANSWERS):
                    continue
                answered_at = when
                prechecked = bool(refs) and (is_delivery or bool(bindings))
                if bindings:
                    if any(value in supplied and not ask_state.answer_follows_question(supplied[value], item["asked_at"])
                           for value in bindings):
                        continue
                    if required and all(value in decision_times for value in bindings):
                        answered_at = max((decision_times[value] for value in bindings), key=datetime.fromisoformat)
                        prechecked = True
                    extra_refs = [ref for ref in refs if not any(ask_state.includes(target, ref) for value in bindings
                                                                 if (target := refs_by_key.get(value)))]
                    if not all(ask_state.covered(ref, list(records), entries) for ref in extra_refs):
                        continue
                    available = {value: latest[value].answer for value in bindings if value in latest
                                 and not (value in handed_keys and latest[value].from_ask)
                                 and (datetime.fromisoformat(latest[value].decided_at)
                                      >= datetime.fromisoformat(item["asked_at"]))}
                    available.update({value: answers_by_key[value] for value in bindings if value in answers_by_key
                                      and value not in available and value in handed_keys})
                    available.update(keys)
                    if not all(value in available for value in bindings) or not (
                            matched or any(value in keys for value in bindings)):
                        continue
                    parts = list(dict.fromkeys([*(available[value] for value in bindings),
                                               *(answer_text(answer_parts(ref, records, entries)) for ref in extra_refs)]))
                elif covered:
                    parts = list(dict.fromkeys(answer_text(answer_parts(ref, records, entries)) for ref in refs))
                else:
                    continue
                text = "\n".join(parts) or answer
                after_post = frozenset(ref[0] for ref in refs if ask_state.covered(ref, manual_records, entries)
                                       and any(inbox_read.backlog_approval_for(posted, f"{ref[0]}:{part}" if part else ref[0])
                                               for part in ref[1] or (None,)))
                changed.append(hourly_state.record_answer(data, hourly_state.Answering(id=key, answer=text, answered_at=answered_at),
                                                          prechecked=prechecked,
                                                          delivered_after_post=after_post, entries=entries if is_delivery else None))
            recorded_sender = {**sender, "handle": os.environ.get("ORCA_TERMINAL_HANDLE")}
            new = []
            for key, text in keys.items():
                previous = latest.get(key)
                if entry := supplied.get(key):
                    if (not previous or key in auto_keys or key in expired and previous.decided_at != entry.decided_at
                            or previous.answer != text
                            or previous.removal != entry.removal or previous.value != entry.value):
                        new.append(entry)
                elif (not previous or (key in explicit and (previous.answer != text or key in auto_keys or key in expired))
                      or (key in auto_keys and previous.answer != text)):
                    new.append(lead_decisions.Decision(id=uuid.uuid4().hex, decision=key, answer=text, decided_at=when,
                                                       from_ask=key not in explicit, sender=recorded_sender))
            if new:
                append_decisions(*new)
            if changed:
                hourly_state.save(state_file, data)
            for key, (text, source_at) in new_delivery.items():
                related = handoff.by_ask.get(key.partition(":")[0], []) if handoff else []
                marked_at = max((decision_times[value] for value in related), key=datetime.fromisoformat, default=when)
                existing = last_mark.get(key)
                if existing and existing.get("note", "") == text and (not related or existing.get("ts") == marked_at):
                    continue
                inbox_read.record_answers(log, [key], how, text, at=marked_at, sender=recorded_sender, answer_at=source_at,
                                          sent_text=answer if answer != text else None,
                                          hold_id=hold_id, hold_due_at=hold_due_at)
    return {"questions": [item["id"] for item in changed], "decisions": list(keys), "at": when}
