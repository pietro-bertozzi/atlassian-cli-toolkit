"""The packaged skill must stay true to the CLI."""

import fnmatch
import json
import re

from atlassian_toolkit.jira.models import Issue, IssueSummary
from atlassian_toolkit.setup_commands import skill_text


def test_json_examples_use_real_keys() -> None:
    listing, single = (json.loads(b) for b in re.findall(r"```json\n(.*?)```", skill_text(), re.S))
    summary = IssueSummary.from_api({}, "example.atlassian.net").to_record()
    issue = Issue.from_api({}, "example.atlassian.net").to_record()
    assert set(listing[0]) <= set(summary)
    assert set(single) <= set(issue)


def test_only_read_commands_are_pre_approved() -> None:
    patterns = re.findall(r"^  - Bash\((.*)\)$", skill_text(), re.M)

    def allowed(command: str) -> bool:
        return any(fnmatch.fnmatchcase(command, pattern) for pattern in patterns)

    for fmt in ("json", "markdown", "table"):
        assert allowed(f"atl -f {fmt} jira mine --columns key")
        assert allowed(f"atl -f {fmt} jira backlog --board 7")
        assert allowed(f"atl -f {fmt} jira board show 7")
        assert allowed(f"atl -f {fmt} jira sprint list --board 7")
        for write in ("comment DEMO-1 --body x", "transition DEMO-1 --to Done", "assign DEMO-1"):
            assert not allowed(f"atl -f {fmt} jira issue {write} --yes")
