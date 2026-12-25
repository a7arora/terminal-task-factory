"""Optional authored history for self-contained or repository-backed tasks."""


def validate_history_plan(plan, repository_selection=None):
    if plan is None:
        return
    if not isinstance(plan, dict) or set(plan) != {"commits"}:
        raise ValueError("history_plan must contain commits")
    commits = plan["commits"]
    minimum = 1 if repository_selection is not None else 2
    if not isinstance(commits, list) or len(commits) < minimum:
        raise ValueError(f"history_plan needs at least {minimum} ordered commits")
    subjects = []
    for commit in commits:
        if not isinstance(commit, dict) or set(commit) != {"subject", "changes"}:
            raise ValueError("each history commit needs subject and changes")
        if any(not isinstance(v, str) or not v.strip() for v in commit.values()):
            raise ValueError("history commit fields must be nonempty strings")
        subject = commit["subject"]
        if "\n" in subject or subject != subject.strip():
            raise ValueError("history commit subject must be a single trimmed line")
        subjects.append(subject)
    if len(set(subjects)) != len(subjects):
        raise ValueError("history commit subjects must be unique")
