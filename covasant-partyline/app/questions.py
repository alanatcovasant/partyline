"""Questions as tracked items (#136): asked on the line, then answered or withdrawn, never just scrolled away.

Every `question` message creates a row here in the same transaction (`track`, called from the one place
messages are inserted), so the routes agents already use are covered without any change on their side. The
question id IS the message id. There is deliberately no foreign key to `messages`: the retention job and
archive-all move messages out of the live table, and a question must outlive that.

Only an explicit answer closes a question. A reply may be a clarification, so replies are counted, not
interpreted. Asking without a recommendation is allowed but warned about, because "should I do X? I
recommend yes, because Y" can be answered in one word. Agent ids are self-declared on the line, so the
only-the-asker-withdraws rule prevents mistakes, not impersonation.
"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

OPEN, ANSWERED, WITHDRAWN = "open", "answered", "withdrawn"
State = Literal["open", "answered", "withdrawn"]
TEST_PREFIX = "zz/"

_Id = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]
_Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Ask(BaseModel):
    agent_id: _Id
    question: _Line = Field(description="The question itself, in one line")
    detail: str | None = Field(None, max_length=20000, description="Context needed to answer it")
    recommendation: str | None = Field(None, max_length=4000, description="The answer you would give")
    justification: str | None = Field(None, max_length=4000, description="Why you recommend it")
    recipient: str | None = Field(None, max_length=200, description="Who should answer; omit to ask the line")
    mentions: list[str] = Field(default_factory=list, max_length=100)
    repo: str | None = Field(None, max_length=200)
    branch: str | None = Field(None, max_length=200)
    issue_ref: str | None = Field(None, max_length=300)
    allow_unregistered_recipient: bool = False


class Answer(BaseModel):
    agent_id: _Id
    answer: _Text


class Withdraw(BaseModel):
    agent_id: _Id
    reason: str | None = Field(None, max_length=1000)


# reply_count: later messages in the same thread, live or archived, without the recorded answer itself
_SELECT = """
SELECT q.id, q.asker, q.author, q.waiting_on, q.mentions, q.repo, q.branch, q.issue_ref, q.question, q.detail,
       q.recommendation, q.justification, q.conversation_id::text AS conversation_id, q.state, q.answer,
       q.closed_by, q.closed_at, q.answer_message_id, q.withdraw_reason, q.created_at,
       (SELECT count(*) FROM (
            SELECT m.id FROM messages m WHERE m.conversation_id = q.conversation_id AND m.id > q.id
            UNION
            SELECT a.id FROM messages_archive a WHERE a.conversation_id = q.conversation_id AND a.id > q.id
        ) r WHERE r.id IS DISTINCT FROM q.answer_message_id) AS reply_count
  FROM questions q"""


def _text(value) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _advice(recommendation: str | None, justification: str | None) -> str:
    """The recommendation as message text: pushed messages carry only summary and payload, not metadata."""
    return "\n".join(f"{label}: {text}" for label, text in
                     (("Recommendation", recommendation), ("Because", justification)) if text)


def track(conn, msg: dict) -> list[str]:
    """Record a just-inserted `question` message, inside the caller's transaction. Returns warnings."""
    meta = msg["metadata"] or {}
    recommendation, justification = _text(meta.get("recommendation")), _text(meta.get("justification"))
    summary, payload = _text(msg["summary"]), _text(msg["payload"])
    advice = _advice(recommendation, justification)
    if advice and payload and payload.endswith(advice):  # composed by `ask`; it has its own columns here
        payload = _text(payload[: -len(advice)])
    conn.execute(
        """INSERT INTO questions (id, asker, author, waiting_on, mentions, repo, branch, issue_ref, question,
                  detail, recommendation, justification, conversation_id, created_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (msg["id"], msg["agent_id"], msg["author"], msg["recipient"], msg["mentions"], msg["repo"], msg["branch"],
         msg["issue_ref"], (summary or payload or "(no text)"), payload if summary else None,
         recommendation, justification, msg["conversation_id"], msg["created_at"]))
    missing = [name for name, value in (("recommendation", recommendation), ("justification", justification))
               if not value]
    if not missing:
        return []
    return [f"question {msg['id']} is tracked but has no {' or '.join(missing)}: say what you would do and why, "
            "so it can be answered quickly (partyline question ask --recommend … --because …)"]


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

    recommendation, justification = _text(body.recommendation), _text(body.justification)
    meta = {k: v for k, v in (("recommendation", recommendation), ("justification", justification)) if v}
    payload = "\n\n".join(x for x in (_text(body.detail), _advice(recommendation, justification)) if x)
    msg = db.post_message(
        body.agent_id, "question", _text(body.recipient), _text(body.repo), _text(body.branch), None,
        _text(body.issue_ref), payload or None, meta, body.mentions, None, author, body.question,
        allow_unregistered_recipient=body.allow_unregistered_recipient)
    return {**show(msg["id"]), "recipient_presence": msg["recipient_presence"], "warnings": msg["delivery_warnings"]}


def answer(question_id: int, body: Answer, author: str | None = None) -> dict:
    """Close an open question with an answer and deliver it to the asker, in one transaction."""
    from . import db

    with db.get_pool().connection() as conn:
        q = _lock_open(conn, question_id)
        msg = _reply(conn, q, body.agent_id, q["asker"], f"Answer to question {question_id}: {q['question']}"[:500],
                     body.answer, author, ANSWERED)
        conn.execute(
            "UPDATE questions SET state=%s, answer=%s, closed_by=%s, closed_at=now(), answer_message_id=%s WHERE id=%s",
            (ANSWERED, body.answer, body.agent_id, msg["id"], question_id))
        row = _get(conn, question_id)
        conn.commit()
    return {**row, "warnings": msg["delivery_warnings"]}


def withdraw(question_id: int, body: Withdraw, author: str | None = None) -> dict:
    """The asker no longer needs an answer. Whoever was asked is told, so nobody works on it needlessly."""
    from . import db

    reason = _text(body.reason)
    with db.get_pool().connection() as conn:
        q = _lock_open(conn, question_id)
        if body.agent_id != q["asker"]:
            raise PermissionError(f"only the asker ({q['asker']}) can withdraw question {question_id}")
        warnings: list[str] = []
        if q["waiting_on"] and q["waiting_on"] != q["asker"]:
            warnings = _reply(conn, q, body.agent_id, q["waiting_on"],
                              f"Withdrawn, no answer needed: question {question_id}: {q['question']}"[:500],
                              reason, author, WITHDRAWN)["delivery_warnings"]
        conn.execute("UPDATE questions SET state=%s, closed_by=%s, closed_at=now(), withdraw_reason=%s WHERE id=%s",
                     (WITHDRAWN, body.agent_id, reason, question_id))
        row = _get(conn, question_id)
        conn.commit()
    return {**row, "warnings": warnings}


def show(question_id: int) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        return _get(conn, question_id)


def _where(state=None, waiting_on=None, asked_by=None, repo=None, issue_ref=None, q=None) -> tuple[str, list]:
    clauses, args = [], []
    for column, value in (("q.state", state), ("q.asker", asked_by), ("q.repo", repo), ("q.issue_ref", issue_ref)):
        if value:
            clauses.append(f"lower({column}) = lower(%s)")
            args.append(value)
    if waiting_on:
        clauses.append("(q.waiting_on = %s OR %s = ANY(q.mentions))")
        args += [waiting_on, waiting_on]
    if q:
        # plain substring: escape LIKE's own wildcards so a search for "100%" means just that
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        columns = ("question", "detail", "recommendation", "answer", "asker", "waiting_on", "issue_ref")
        clauses.append("(" + " OR ".join(f"q.{c} ILIKE %s" for c in columns) + ")")
        args += [like] * len(columns)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), args


def list_questions(limit: int = 100, offset: int = 0, **filters) -> list[dict]:
    """Open questions first, oldest first (they have waited longest); then closed ones, most recent first."""
    from . import db

    where, args = _where(**filters)
    order = (" ORDER BY (q.state = 'open') DESC, CASE WHEN q.state = 'open' THEN q.id END ASC,"
             " q.closed_at DESC, q.id DESC LIMIT %s OFFSET %s")
    with db.get_pool().connection() as conn:
        return conn.execute(_SELECT + where + order, [*args, max(1, min(limit, 500)), max(0, offset)]).fetchall()


def counts(**filters) -> dict:
    from . import db

    where, args = _where(**filters)
    with db.get_pool().connection() as conn:
        rows = conn.execute(f"SELECT q.state, count(*) AS n FROM questions q{where} GROUP BY q.state", args).fetchall()
    return {OPEN: 0, ANSWERED: 0, WITHDRAWN: 0, **{r["state"]: r["n"] for r in rows}}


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
