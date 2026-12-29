from collections.abc import Iterator
import re

KEY_SUFFIX = re.compile(
    r"([・、〜～~]|[ \t　]+/[ \t　]+|[ \t　]*／[ \t　]*)([0-9]{1,10})(?:[〜～~]([0-9]{1,10}))?"
    r"(?=[ \t　]*(?:$|[\r\nをはがとのにもでへ→⇒※_・、。！？!?\x60*|()（）「」【】\[\]<>]|[:：/／.,](?![0-9])|／[ \t　]*[0-9]))")
BACKLOG_KEY = re.compile(r"(?<![\w-])[A-Z][A-Z0-9_]*-\d+(?![\w-])", re.ASCII)


def reported_ranges(report: str) -> Iterator[tuple[str, str, str]]:
    for match in BACKLOG_KEY.finditer(report):
        prefix, _, number = match.group().rpartition("-")
        yield prefix, number, number
        offset = match.end()
        while part := KEY_SUFFIX.match(report, offset):
            offset = part.end()
            end = part[3] or part[2]
            yield prefix, number if part[1] in "〜～~" else part[2], end
            number = end
