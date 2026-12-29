from collections.abc import Iterator
import re

KEY_SUFFIX = re.compile(
    r"([・、〜～~]|[ \t　]+/[ \t　]+|[ \t　]*／[ \t　]*)([0-9]{1,10})(?:[〜～~]([0-9]{1,10}))?"
    r"(?=[ \t　]*(?:$|[\r\nをはがとのにもでへ→⇒※_・、。！？!?\x60*|()（）「」【】\[\]<>]|[:：/／.,](?![0-9])|／[ \t　]*[0-9]))")
KEY = r"(?<![\w-])[A-Z][A-Z0-9_]*-\d+"
BACKLOG_KEY = re.compile(KEY + r"(?![\w-])", re.ASCII)
ALERT_KEY = re.compile(KEY + r"(?!\w)", re.ASCII)
ALERT_SUFFIX = re.compile(r"[ \t　]*([・、〜～~/／と])[ \t　]*([0-9]+)(?:[〜～~]([0-9]+))?(?!\w)", re.ASCII)


def reported_ranges(report: str, *, for_alert: bool = False) -> Iterator[tuple[str, str, str]]:
    pattern = ALERT_KEY if for_alert else BACKLOG_KEY
    suffix = ALERT_SUFFIX if for_alert else KEY_SUFFIX
    for match in pattern.finditer(report):
        prefix, _, number = match.group().rpartition("-")
        yield prefix, number, number
        offset = match.end()
        while part := suffix.match(report, offset):
            offset = part.end()
            end = part[3] or part[2]
            yield prefix, number if part[1] in "〜～~" else part[2], end
            number = end
