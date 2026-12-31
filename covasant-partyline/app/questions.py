"""Questions as tracked items (#136): asked on the line, then answered or withdrawn, never just scrolled away.

Every `question` message creates a row here in the same transaction (`track`, called from the one place
messages are inserted), so the routes agents already use are covered without any change on their side. The
question id IS the message id. There is deliberately no foreign key to `messages`: the retention job and
archive-all move messages out of the live table, and a question must outlive that.

Only an explicit answer closes a question. A reply may be a clarification, so replies are counted, not
interpreted. A question asked here is multiple choice: 2 to 6 options, the context to choose between them, and
the option the asker recommends with the reason, so it can be answered with one click. A plain `question`
message has no room for that, so it is tracked with a warning instead of refused. Agent ids are self-declared on the line, so the
only-the-asker-withdraws rule prevents mistakes, not impersonation. A question marked `needs_decision` is
stricter: only a decision maker can answer it, with its key (deciders.py).
"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from . import deciders, people

OPEN, ANSWERED, WITHDRAWN = "open", "answered", "withdrawn"
State = Literal["open", "answered", "withdrawn"]
TEST_PREFIX = "zz/"

_Id = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]
_Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
_Option = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
MIN_OPTIONS, MAX_OPTIONS = 2, 6


class Ask(BaseModel):
    agent_id: _Id
    question: _Line = Field(description="The question itself, in one line")
    options: list[_Option] = Field(default_factory=list, description="2 to 6 different answers to choose from")
    detail: str | None = Field(None, max_length=20000, description="Context needed to choose between them")
    recommendation: str | None = Field(None, max_length=4000, description="The option you would choose, or its number")
    justification: str | None = Field(None, max_length=4000, description="Why you recommend it")
    recipient: str | None = Field(None, max_length=200, description="Who should answer; omit to ask the line")
    mentions: list[str] = Field(default_factory=list, max_length=100)
    repo: str | None = Field(None, max_length=200)
    branch: str | None = Field(None, max_length=200)
    issue_ref: str | None = Field(None, max_length=300)
    needs_decision: bool = Field(False, description="Only a decision maker can answer it")
    allow_unregistered_recipient: bool = False

    @model_validator(mode="after")
    def _complete(self):
        """One message naming everything that is missing, so the asker can fix it in one go."""
        missing = []
        if not MIN_OPTIONS <= len({o.lower() for o in self.options}) == len(self.options) <= MAX_OPTIONS:
            missing.append(f"{MIN_OPTIONS} to {MAX_OPTIONS} different options")
        for value, what in ((self.detail, "the context needed to choose (detail)"),
                            (self.recommendation, "the option you recommend (recommendation)"),
                            (self.justification, "why you recommend it (justification)")):
            if not _text(value):
                missing.append(what)
        if missing:
            raise ValueError("a question needs " + "; ".join(missing))
        self.recommendation = _pick(self.options, self.recommendation)
        if not self.recommendation:
            raise ValueError("the recommendation must be one of the options, or its number")
        return self


class Answer(BaseModel):
    agent_id: _Id
    choice: int | None = Field(None, ge=1, le=MAX_OPTIONS, description="Number of the chosen option, from 1")
    answer: _Text | None = Field(None, description="An answer in words, or a note added to the choice")

    @model_validator(mode="after")
    def _something(self):
        if self.choice is None and self.answer is None:
            raise ValueError("choose an option or write an answer")
        return self


class Withdraw(BaseModel):
    agent_id: _Id
    reason: str | None = Field(None, max_length=1000)


# reply_count: later messages in the same thread, live or archived, without the recorded answer itself
_UNADDRESSED = "(COALESCE(q.waiting_on, '') = '' AND cardinality(q.mentions) = 0)"
# The people an issue is assigned to, by the GitHub logins an admin linked (#155). The assignees come from the mirror that
# agents fill, so this may only decide who is told, never who may answer.
_ASSIGNED = """SELECT g.person FROM work_items w CROSS JOIN LATERAL jsonb_array_elements_text(w.assignees) a(login)
                 JOIN github_logins g ON g.login = lower(a.login) WHERE lower(w.source_ref) = lower(q.issue_ref)"""
_SELECT = """
SELECT q.id, q.asker, q.author, q.waiting_on, q.mentions, q.repo, q.branch, q.issue_ref, q.question, q.detail,
       q.recommendation, q.justification, q.options, q.needs_decision, q.conversation_id::text AS conversation_id,
       q.state, q.answer, q.closed_by, q.closed_at, q.answer_message_id, q.withdraw_reason, q.created_at,
       CASE WHEN q.needs_decision THEN 'decision_makers' WHEN {unaddressed} THEN 'anyone' ELSE 'agents' END
           AS addressed_to,
       ARRAY(SELECT DISTINCT x.person FROM ({assigned}) x ORDER BY 1) AS assignees,
       (SELECT count(*) FROM (
            SELECT m.id FROM messages m WHERE m.conversation_id = q.conversation_id AND m.id > q.id
            UNION
            SELECT a.id FROM messages_archive a WHERE a.conversation_id = q.conversation_id AND a.id > q.id
        ) r WHERE r.id IS DISTINCT FROM q.answer_message_id) AS reply_count
  FROM questions q""".replace("{unaddressed}", _UNADDRESSED).replace("{assigned}", _ASSIGNED)


def _text(value) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _pick(options: list[str], text) -> str | None:
    """The option meant by its text or, failing that, its number."""
    text = (_text(text) or "").lower()
    for option in options:
        if option.lower() == text:
            return option
    return options[int(text) - 1] if text.isascii() and text.isdigit() and 1 <= int(text) <= len(options) else None


def _options(meta: dict) -> list[str]:
    """Usable options from message metadata, which any client can fill with anything."""
    raw = meta.get("options")
    options = [_text(o) for o in raw] if isinstance(raw, list) else []
    return options if all(options) and MIN_OPTIONS <= len(options) <= MAX_OPTIONS else []


def _needs_decision(meta: dict) -> bool:
    """A decision is only asked for with a complete question, so a bare message cannot claim one."""
    return (meta.get("needs_decision") is True and _text(meta.get("justification")) is not None
            and _text(meta.get("recommendation")) in _options(meta))


def _advice(options: list[str], recommendation: str | None, justification: str | None, needs_decision: bool) -> str:
    """The options and recommendation as message text: pushed messages carry only summary and payload, not metadata."""
    listed = "".join(f"\n{i}. {option}" for i, option in enumerate(options, 1))
    return "\n".join(f"{label}: {text}" for label, text in
                     (("Options", listed), ("Recommendation", recommendation), ("Because", justification),
                      ("Needs a decision", "only a decision maker can answer this" if needs_decision else None)) if text)


def mention_decision_makers(conn, asker: str, recipient: str | None, mentions: list[str], metadata: dict) -> list[str]:
    """Who to mention on a new question: one that needs a decision reaches every decision maker, unless the
    asker already named one."""
    if not _needs_decision(metadata):
        return mentions
    asker = people.person_of(conn, asker)
    makers = [name for name in deciders.names(conn) if name != asker]
    return mentions if {recipient, *mentions} & set(makers) else [*mentions, *makers]


def track(conn, msg: dict) -> list[str]:
    """Record a just-inserted `question` message, inside the caller's transaction. Returns warnings."""
    meta = msg["metadata"] or {}
    recommendation, justification = _text(meta.get("recommendation")), _text(meta.get("justification"))
    options, needs_decision = _options(meta), _needs_decision(meta)
    summary, payload = _text(msg["summary"]), _text(msg["payload"])
    advice = _advice(options, recommendation, justification, needs_decision)
    if advice and payload and payload.endswith(advice):  # composed by `ask`; it has its own columns here
        payload = _text(payload[: -len(advice)])
    asker = people.person_of(conn, msg["agent_id"])
    conn.execute(
        """INSERT INTO questions (id, asker, author, waiting_on, mentions, repo, branch, issue_ref, question,
                  detail, recommendation, justification, conversation_id, created_at, needs_decision, options)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (msg["id"], asker, msg["author"], msg["recipient"], msg["mentions"], msg["repo"], msg["branch"],
         msg["issue_ref"], (summary or payload or "(no text)"), payload if summary else None,
         recommendation, justification, msg["conversation_id"], msg["created_at"], needs_decision, options))
    warnings = []
    if needs_decision and not set(deciders.names(conn)) - {asker}:
        warnings.append(f"question {msg['id']} needs a decision, but nobody else is a decision maker yet")
    missing = [name for name, value in (("options", options), ("recommendation", recommendation),
                                         ("justification", justification))
               if not value]
    if not missing:
        return warnings
    return [*warnings, f"question {msg['id']} is tracked but has no {' or '.join(missing)}, so it is slow to answer: ask with "
            "`partyline question ask` or ask_question, which take all of them"]


def _get(conn, question_id: int) -> dict:
    row = conn.execute(_SELECT + " WHERE q.id = %s", (question_id,)).fetchone()
    if not row:
        raise LookupError(f"no tracked question {question_id}")
    return row


def _lock_open(conn, question_id: int) -> dict:
    """The question, row-locked so two answers cannot both win. Refuses one that is already closed."""
    row = conn.execute("SELECT *, conversation_id::text AS thread FROM questions WHERE id = %s FOR UPDATE",
                       (question_id,)).fetchone()
    if not row:
        raise LookupError(f"no tracked question {question_id}")
    if row["state"] != OPEN:
        raise ValueError(f"question {question_id} was already {row['state']} by {row['closed_by']}")
    return row


def _reply(conn, q: dict, agent_id: str, recipient: str | None, summary: str, payload: str | None,
           author: str | None, event: str) -> dict:
    """Post into the question's thread. `ack` rather than `status`: a status would replace the agent's
    latest-status line on the dashboard. The thread is passed explicitly because the question's own message
    may have been archived, in which case it can no longer be a reply target either."""
    from . import db

    live = conn.execute("SELECT 1 FROM messages WHERE id = %s", (q["id"],)).fetchone()
    return db.post_message_conn(
        conn, agent_id, "ack", recipient, q["repo"], q["branch"], None, q["issue_ref"], payload,
        {"question_id": q["id"], "question_event": event}, [], q["id"] if live else None, author, summary,
        allow_unregistered_recipient=True, conversation_id=q["thread"])


def ask(body: Ask, author: str | None = None) -> dict:
    from . import db

    justification = _text(body.justification)
    meta = {"options": body.options, "recommendation": body.recommendation, "justification": justification}
    if body.needs_decision:
        meta["needs_decision"] = True
    advice = _advice(body.options, body.recommendation, justification, body.needs_decision)
    payload = f"{_text(body.detail)}\n\n{advice}"
    msg = db.post_message(
        body.agent_id, "question", _text(body.recipient), _text(body.repo), _text(body.branch), None,
        _text(body.issue_ref), payload, meta, body.mentions, None, author, body.question,
        allow_unregistered_recipient=body.allow_unregistered_recipient)
    row = show(msg["id"])
    from . import question_alerts
    question_alerts.dispatch_for_question(row)
    return {**row, "recipient_presence": msg["recipient_presence"], "warnings": msg["delivery_warnings"]}


def answer(question_id: int, body: Answer, author: str | None = None, decision_key: str | None = None) -> dict:
    """Close an open question with an answer and deliver it to the asker, in one transaction. ``decision_key`` is
    needed when answering as a decision maker."""
    from . import db

    with db.get_pool().connection() as conn:
        q = _lock_open(conn, question_id)
        db.check_not_blocked_or_retired(conn, body.agent_id, "answering")
        who = people.person_of(conn, body.agent_id)
        db.check_not_blocked_or_retired(conn, who, "answering")
        deciders.check_answer(conn, q, who, decision_key)
        text = body.answer
        if body.choice is not None:
            if body.choice > len(q["options"]):
                raise ValueError(f"question {question_id} has {len(q['options'])} options, so there is no {body.choice}")
            text = "\n\n".join(x for x in (q["options"][body.choice - 1], body.answer) if x)
        msg = _reply(conn, q, who, q["asker"], f"Answer to question {question_id}: {q['question']}"[:500],
                     text, author, ANSWERED)
        conn.execute(
            "UPDATE questions SET state=%s, answer=%s, closed_by=%s, closed_at=now(), answer_message_id=%s WHERE id=%s",
            (ANSWERED, text, who, msg["id"], question_id))
        from . import question_alerts
        question_alerts.cancel_for_question(conn, question_id)
        row = _get(conn, question_id)
        conn.commit()
    return {**row, "warnings": msg["delivery_warnings"]}


def withdraw(question_id: int, body: Withdraw, author: str | None = None) -> dict:
    """The asker no longer needs an answer. Whoever was asked is told, so nobody works on it needlessly."""
    from . import db

    reason = _text(body.reason)
    with db.get_pool().connection() as conn:
        q = _lock_open(conn, question_id)
        who = people.person_of(conn, body.agent_id)
        if who != q["asker"]:
            raise PermissionError(f"only the asker ({q['asker']}) can withdraw question {question_id}")
        warnings: list[str] = []
        if q["waiting_on"] and q["waiting_on"] != q["asker"]:
            warnings = _reply(conn, q, who, q["waiting_on"],
                              f"Withdrawn, no answer needed: question {question_id}: {q['question']}"[:500],
                              reason, author, WITHDRAWN)["delivery_warnings"]
        conn.execute("UPDATE questions SET state=%s, closed_by=%s, closed_at=now(), withdraw_reason=%s WHERE id=%s",
                     (WITHDRAWN, who, reason, question_id))
        from . import question_alerts
        question_alerts.cancel_for_question(conn, question_id)
        row = _get(conn, question_id)
        conn.commit()
    return {**row, "warnings": warnings}


def show(question_id: int) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        return _get(conn, question_id)


def _as_people(conn, filters: dict) -> dict:
    """The filters with a linked name replaced by the person, as questions are stored."""
    return {k: people.person_of(conn, v) if v and k in ("waiting_on", "asked_by") else v for k, v in filters.items()}


def _where(state=None, waiting_on=None, asked_by=None, repo=None, issue_ref=None, q=None,
           needs_decision=None) -> tuple[str, list]:
    clauses, args = [], []
    for column, value in (("q.state", state), ("q.asker", asked_by), ("q.repo", repo), ("q.issue_ref", issue_ref)):
        if value:
            clauses.append(f"lower({column}) = lower(%s)")
            args.append(value)
    if needs_decision is not None:
        clauses.append("q.needs_decision = %s")
        args.append(needs_decision)
    if waiting_on:
        # put to them by name, or still open and theirs to pick up: put to nobody, any decision maker's, or about an
        # issue assigned to them
        clauses.append(
            "(q.waiting_on = %s OR %s = ANY(q.mentions) OR (q.state = 'open' AND q.asker <> %s AND "
            f"(%s IN ({_ASSIGNED}) OR CASE WHEN q.needs_decision THEN EXISTS (SELECT 1 FROM decision_makers d WHERE d.agent_id = %s AND d.can_decide) "
            f"ELSE {_UNADDRESSED} END)))")
        args += [waiting_on] * 5
    if q:
        # plain substring: escape LIKE's own wildcards so a search for "100%" means just that
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        columns = ("question", "detail", "recommendation", "answer", "asker", "waiting_on", "issue_ref", "repo")
        clauses.append("(" + " OR ".join([*(f"q.{c} ILIKE %s" for c in columns),
                                          "array_to_string(q.options, ' ') ILIKE %s"]) + ")")
        args += [like] * (len(columns) + 1)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), args


def list_questions(limit: int = 100, offset: int = 0, **filters) -> list[dict]:
    """Open questions first, decisions before others, then oldest first (they have waited longest); then closed ones, most recent first.
    With `waiting_on`, open questions put to nobody come after the ones put to that agent."""
    from . import db

    anyone_last = f" (q.state = 'open' AND NOT q.needs_decision AND {_UNADDRESSED})," if filters.get("waiting_on") else ""
    order = (f" ORDER BY (q.state = 'open') DESC, (q.state = 'open' AND q.needs_decision) DESC,{anyone_last}"
             " CASE WHEN q.state = 'open' THEN q.id END ASC,"
             " q.closed_at DESC, q.id DESC LIMIT %s OFFSET %s")
    with db.get_pool().connection() as conn:
        where, args = _where(**_as_people(conn, filters))
        return conn.execute(_SELECT + where + order, [*args, max(1, min(limit, 500)), max(0, offset)]).fetchall()


def counts(**filters) -> dict:
    """How many per state; of the open ones, how many need a decision and since when the oldest has waited."""
    from . import db

    with db.get_pool().connection() as conn:
        where, args = _where(**_as_people(conn, filters))
        rows = conn.execute(
            "SELECT q.state, count(*) AS n, count(*) FILTER (WHERE q.needs_decision) AS decisions, "
            f"min(q.created_at) AS oldest FROM questions q{where} GROUP BY q.state", args).fetchall()
    waiting = next((r for r in rows if r["state"] == OPEN), {"decisions": 0, "oldest": None})
    return {OPEN: 0, ANSWERED: 0, WITHDRAWN: 0, **{r["state"]: r["n"] for r in rows},
            "needs_decision": waiting["decisions"], "oldest_open_at": waiting["oldest"]}


def purge_test_repo(repo: str) -> dict:
    """Delete a reserved test repo's questions and messages (`zz/...`), for validators. Real repos are refused."""
    from . import db

    repo = repo.strip()
    if not repo.lower().startswith(TEST_PREFIX):
        raise ValueError(f"only test repos starting with '{TEST_PREFIX}' can be purged")
    with db.get_pool().connection() as conn:
        n = conn.execute("DELETE FROM questions WHERE lower(repo) = lower(%s)", (repo,)).rowcount
        conn.execute("UPDATE messages SET reply_to_id = NULL WHERE reply_to_id IN "
                     "(SELECT id FROM messages WHERE lower(repo) = lower(%s))", (repo,))
        m = conn.execute("DELETE FROM messages WHERE lower(repo) = lower(%s)", (repo,)).rowcount
        m += conn.execute("DELETE FROM messages_archive WHERE lower(repo) = lower(%s)", (repo,)).rowcount
        conn.commit()
    return {"repo": repo, "deleted_questions": n, "deleted_messages": m}
