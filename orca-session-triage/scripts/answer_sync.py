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


def matches_input(item: lead_decisions.Decision, value: str | lead_decisions.Decision) -> bool:
    if item.from_ask:
        return False
    if isinstance(value, str):
        return item.answer == lead_decisions.stamped(value, item.decided_at)
    if item.removal != value.removal or item.value != value.value:
        return False
    if value.untimed_answer is None:
        return item.decided_at == value.decided_at and item.answer == value.answer
    return item.answer == lead_decisions.stamped(value.untimed_answer, item.decided_at)


def file_replay(handoff: HandoffKeys, ids: list[str], given: Mapping[str, str | lead_decisions.Decision],
                history: dict[str, list[lead_decisions.Decision]], marks: dict[str, list[dict]],
                note: str) -> tuple[set[str], bool]:
    untimed = {key for key, value in given.items() if isinstance(value, lead_decisions.Decision)
               and value.untimed_answer is not None}
    if not untimed:
        return set(), False
    matches = {key: [item for item in history.get(key, []) if matches_input(item, value)]
               for key, value in given.items()}

    def recorded(mark: dict, key: str) -> bool:
        if "decision_ids" in mark:
            return any(item.id == mark["decision_ids"].get(key) for item in matches[key])
        return any(item.decided_at == mark.get("ts") for item in matches[key])

    keys = {ident: set(handoff.by_ask.get(ident.partition(":")[0], [])) & given.keys() for ident in ids}
    replayed = set()
    for key in untimed:
        targets = [ident for ident in ids if key in keys[ident]]
        since = handoff.since[key]
        if (not marks and since and matches[key] and matches[key][-1] == history[key][-1]
                and datetime.fromisoformat(matches[key][-1].decided_at) > since):
            replayed.add(key)
        elif targets and all(any(recorded(mark, key) for mark in marks.get(ident, [])) for ident in targets):
            replayed.add(key)
    repeated = given.keys() <= handoff.since.keys() and all(
        any(mark.get("note", "") == note and all(recorded(mark, key) for key in keys[ident])
            for mark in marks.get(ident, [])) for ident in ids)
    return replayed, repeated


def explicit_decisions(given: Mapping[str, str | lead_decisions.Decision], required: Mapping[str, datetime | None],
                       latest: Mapping[str, lead_decisions.Decision], auto_keys: set[str], reasked: set[str], replayed: set[str],
                       when: str, sender: dict[str, str | None], is_delivery: bool) -> dict[str, lead_decisions.Decision]:
    reusable = {key: latest[key] for key, since in required.items()
                if since and key in latest and key not in auto_keys and datetime.fromisoformat(latest[key].decided_at) > since}
    selected = {}
    for key, value in given.items():
        previous = latest.get(key)
        if isinstance(value, lead_decisions.Decision):
            if previous:
                if key in replayed and key not in auto_keys:
                    selected[key] = previous
                    continue
                at, prior = datetime.fromisoformat(value.decided_at), datetime.fromisoformat(previous.decided_at)
                if at < prior:
                    raise ValueError(f"{key} has a newer lead decision")
                if (at == prior and key not in auto_keys and value.answer == previous.answer
                        and value.removal == previous.removal and value.value == previous.value):
                    value = previous
            selected[key] = value
            continue
        if (previous and key not in auto_keys and key not in reasked and previous.answer == value
                and (key not in required or key in reusable)):
            selected[key] = previous
            continue
        text = hourly_state.stamped_answer(value, when) if not is_delivery or hourly_state.ANSWERED_AT in value else value
        selected[key] = lead_decisions.Decision(uuid.uuid4().hex, key, text, when, sender=sender)
    for key in sorted(reusable.keys() - selected.keys()):
        selected[key] = reusable[key]
        at_jst = datetime.fromisoformat(reusable[key].decided_at).astimezone(hourly_state.JST)
        print(f"記録済み: {key}（{at_jst:%H:%M}）", file=sys.stderr)
    if missing := required.keys() - selected.keys():
        raise MissingHandoffAnswers(missing)
    return selected


def numbered_delivery(ids: list[str], answer: str, records: dict[str, dict], entries: list[dict]) -> dict[str, str]:
    ask_id = ids[0].partition(":")[0]
    ask = next((row for row in entries if row.get("id") == ask_id), None)
    if not ask:
        return {}
    count = len(inbox_read.questions_of(ask))
    expected = {}
    for number in range(1, count + 1):
        ref = f"{ask_id}:{number}"
        if ids != [ask_id] and ref not in ids:
            continue
        parts = inbox_read.answer_parts(ask_id, (number,), records)
        if not parts or parts[0].get("how") not in inbox_read.HOURLY_ANSWERS:
            return {}
        original = answer_text(parts)
        if parts[0]["id"] == ask_id and count > 1:
            parsed = hourly_state.parse_numbered_answers(original, count)
            if parsed is not None and number not in parsed:
                raise ValueError(f"ask {ref}: missing numbered answer")
            if parsed:
                original = parsed[number]
        expected[number] = original.strip()
    by_ref = {f"{ask_id}:{number}": text for number, text in expected.items()}
    if ids != [ask_id] and set(ids) != set(by_ref):
        return {}
    canonical = "\n".join(f"{number}: {text}" for number, text in expected.items())
    if answer.strip() != canonical and hourly_state.parse_numbered_answers(answer, count) != expected:
        return {}
    return {ask_id: canonical} if ids == [ask_id] else by_ref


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
            marks: dict[str, list[dict]] = {}
            for entry in inbox_read.answer_entries(log):
                if entry.get("how") in inbox_read.DELIVERY_ANSWERS:
                    histories.setdefault(entry["id"], []).append(entry)
                elif handoff and entry.get("how") == how and entry["id"] in ids:
                    marks.setdefault(entry["id"], []).append(entry)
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
            numbered = numbered_delivery(ids, answer, records, entries) if is_delivery and ids else {}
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
                original = numbered.get(key, original)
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
                    if not same_session and original != answer and key not in numbered:
                        raise ValueError(f"ask {key}: answer already recorded by another session")
                if (previous and corrected and source_at == previous.get("answer_at")
                        and original == previous.get("note")):
                    retries.append(previous["ts"])
                    continue
                if previous and not corrected and original is not None and original == previous.get("note"):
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
            decision_history = lead_decisions.history(lead_decisions.records(decisions_file))
            latest = {key: items[-1] for key, items in decision_history.items()}
            required = handoff.since if handoff else {}
            handed_keys = {item.decision for item in handoffs}
            known = set(handed_keys)
            known.update(latest)
            known.update(key for item in questions
                         for key in [item.get("decision") or "", *(item.get("covers") or [])])
            refs_by_key = {key: (ask_state.handoff_target(key, bound[key].ask_id if key in bound else None, entries, questions)
                                 if key in handed_keys else ask_state.reference(key, entries)) for key in known}
            deliveries = [entry for history in histories.values() for entry in history]
            auto_keys = {key for key in known if key in latest and automatic(latest[key], refs_by_key.get(key), deliveries)}
            reasked = {key for question in ask_state.active(data) for key in ask_state.active_keys(question, bound)
                       if key in required and key in latest
                       and not ask_state.answer_follows_question(latest[key], question["at"])} if required else set()
            recorded_sender = {**sender, "handle": os.environ.get("ORCA_TERMINAL_HANDLE")}
            replayed, repeated = (file_replay(handoff, ids, decisions or {}, decision_history, marks, answer)
                                  if handoff else (set(), False))
            selected = explicit_decisions(decisions or {}, required, latest, auto_keys, reasked, replayed,
                                          when, recorded_sender, is_delivery)
            if repeated:
                return {"questions": [], "decisions": [], "at": when}
            answers_by_key = {}
            for key, ref in refs_by_key.items():
                if not ref or not ask_state.covered(ref, list(records), entries):
                    continue
                parts = answer_parts(ref, records, entries)
                recorded_at = when if is_delivery else max((part["ts"] for part in parts if part.get("ts")),
                                                            key=datetime.fromisoformat, default=when)
                answers_by_key[key] = lead_decisions.Decision(uuid.uuid4().hex, key, answer_text(parts), recorded_at,
                                                             from_ask=True, sender=recorded_sender)
                if any(ask_state.overlaps(ref, given) for given in touched):
                    selected.setdefault(key, answers_by_key[key])
            for key, decision in selected.items():
                previous = latest.get(key)
                if (previous and previous.answer != decision.answer
                        and datetime.fromisoformat(previous.decided_at) > datetime.fromisoformat(decision.decided_at)):
                    raise ValueError(f"{key} has a newer lead decision; the delivered answer was not replayed over it")
                if previous and decision.from_ask and (key not in auto_keys or previous.answer == decision.answer):
                    selected[key] = previous
            changed = []
            for key, item in data["questions"].items():
                if item.get("withdrawn_at"):
                    continue
                refs = ask_state.references(item, entries, bindings=bound)
                matched = any(ask_state.overlaps(ref, given) for ref in refs for given in touched)
                covered = matched and all(ask_state.covered(ref, list(records), entries) for ref in refs)
                bindings = item.get("covers") or ([item["decision"]] if item.get("decision") in selected else [])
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
                    extra_refs = [ref for ref in refs if not any(ask_state.includes(target, ref) for value in bindings
                                                                 if (target := refs_by_key.get(value)))]
                    if not all(ask_state.covered(ref, list(records), entries) for ref in extra_refs):
                        continue
                    available = {value: latest[value] for value in bindings if value in latest
                                 and not (value in handed_keys and value in auto_keys)
                                 and datetime.fromisoformat(latest[value].decided_at) >= datetime.fromisoformat(item["asked_at"])}
                    available.update({value: answers_by_key[value] for value in bindings if value in answers_by_key
                                      and value not in available and value in handed_keys})
                    available.update(selected)
                    if not all(value in available for value in bindings) or not (
                            matched or any(value in selected for value in bindings)):
                        continue
                    chosen = [available[value] for value in bindings]
                    if required:
                        if not all(ask_state.answer_follows_question(decision, item["asked_at"]) for decision in chosen):
                            continue
                        answered_at = max((decision.decided_at for decision in chosen), key=datetime.fromisoformat)
                        prechecked = True
                    parts = list(dict.fromkeys([*(decision.answer for decision in chosen),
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
            new = [decision for key, decision in selected.items() if decision != latest.get(key)]
            if new:
                append_decisions(*new)
            if changed:
                hourly_state.save(state_file, data)
            for key, (text, source_at) in new_delivery.items():
                related = handoff.by_ask.get(key.partition(":")[0], []) if handoff else []
                decision_ids = {value: selected[value].id for value in related}
                marked_at = max((selected[value].decided_at for value in related), key=datetime.fromisoformat, default=when)
                if key in marks:
                    existing = marks[key][-1]
                    same = (existing["decision_ids"] == decision_ids if "decision_ids" in existing
                            else not related or existing.get("ts") == marked_at)
                    if same and existing.get("note", "") == text:
                        continue
                inbox_read.record_answers(log, [key], how, text, at=marked_at, sender=recorded_sender, answer_at=source_at,
                                          decision_ids=decision_ids,
                                          sent_text=answer if answer != text else None,
                                          hold_id=hold_id, hold_due_at=hold_due_at)
    return {"questions": [item["id"] for item in changed], "decisions": list(selected), "at": when}
