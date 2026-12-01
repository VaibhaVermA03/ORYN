"""Operator command-line tools. Run on the server with database access:

    python -m app.cli make-admin --email you@example.com
    python -m app.cli evaluate --workspace <uuid> --dataset eval.json [--judge]
    python -m app.cli reindex-embeddings [--workspace <uuid>] [--limit N] [--include-failed] [--apply]

`make-admin` is the supported way to provision the FIRST global administrator: it requires shell
access to the deployment (so it cannot be triggered remotely) and an existing, active account.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.logging import configure_logging
from app.db.models import Document, DocumentStatus, EvaluationRun, User, UserRole
from app.db.session import session_scope
from app.schemas.auth import normalize_email
from app.schemas.evaluation import EvalDataset
from app.services import evaluation_service as ev
from app.services.audit_service import record_audit
from app.services.storage_service import get_storage


def make_admin(email: str) -> int:
    email = normalize_email(email)
    with session_scope() as db:
        user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if user is None or not user.is_active:
            print(f"No active account with email {email}. Sign up first, then rerun.", file=sys.stderr)
            return 1
        if user.role == UserRole.admin:
            print(f"{email} is already an administrator.")
            return 0
        user.role = UserRole.admin
        record_audit(db, action="user.promote_admin", actor_id=None, target_type="user", target_id=user.id,
                     details={"via": "cli"})
    print(f"{email} is now a global administrator. The role applies to their next request.")
    return 0


def evaluate(workspace: str, dataset_path: str, judge: bool) -> int:
    try:
        with open(dataset_path, encoding="utf-8") as f:
            dataset = EvalDataset.model_validate(json.load(f))
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        print(f"Invalid dataset: {exc}", file=sys.stderr)
        return 2
    s = get_settings()
    if len(dataset.samples) > s.eval_max_samples:
        print(f"Dataset has more than {s.eval_max_samples} samples.", file=sys.stderr)
        return 2
    with session_scope() as db:
        run = ev.create_run(db, workspace_id=uuid.UUID(workspace), created_by=None, name=dataset.name,
                            samples=[x.model_dump() for x in dataset.samples], judge=judge)
        run_id = run.id
    ev.run_evaluation(run_id)
    with session_scope() as db:
        finished = db.get(EvaluationRun, run_id)
        if finished is None:
            return 1
        run = finished
        print(json.dumps({"id": str(run_id), "status": run.status, "metrics": run.metrics,
                          "note": run.error_summary}, indent=2, default=str))
        return 0 if run.status == "completed" else 1


def reindex_embeddings(workspace: str | None, limit: int | None, include_failed: bool, apply: bool) -> int:
    """Queue documents whose vectors do not match the active embedding model. Dry run unless `apply`.

    Nothing is deleted here. The ingestion worker re-reads each stored original, and writes the new
    vectors into the namespace of the active embedding model.
    """
    s = get_settings()
    statuses = [DocumentStatus.ready] + ([DocumentStatus.failed] if include_failed else [])
    with session_scope() as db:
        stmt = select(Document).where(Document.status.in_(statuses)).order_by(Document.created_at)
        if workspace:
            stmt = stmt.where(Document.workspace_id == uuid.UUID(workspace))
        if apply:
            stmt = stmt.with_for_update(skip_locked=True)
        pending = [d for d in db.execute(stmt).scalars() if not s.is_compatible_profile(d.embedding_profile)]

        selected: list[Document] = []
        missing = 0
        storage = get_storage()
        for doc in pending:
            if limit is not None and len(selected) >= limit:
                break
            # A failed ingestion removes the document's chunks, so never queue one that cannot succeed.
            try:
                with storage.open_local(doc.storage_key) as path:
                    exists = Path(path).is_file()
            except (OSError, AppError):
                exists = False
            if not exists:
                missing += 1
                print(f"SKIP {doc.id}: the stored original file is missing", file=sys.stderr)
                continue
            selected.append(doc)

        # chunk_count is 0 for failed documents, so their cost is not included in the estimate.
        chunks = sum(d.chunk_count for d in selected)
        print(f"Active embedding model: {s.embedding_profile}")
        print(f"Documents needing re-indexing: {len(pending)}; selected now: {len(selected)} "
              f"(about {chunks} chunks to embed); missing files: {missing}")
        if not apply:
            print("Dry run: nothing changed. Add --apply to queue the selected documents.")
            return 0
        for doc in selected:
            doc.status, doc.attempts, doc.locked_at, doc.error_summary = DocumentStatus.uploaded, 0, None, None
            record_audit(db, action="document.reindex", actor_id=None, workspace_id=doc.workspace_id,
                         target_type="document", target_id=doc.id, details={"via": "cli"})
    print(f"Queued {len(selected)} document(s). The ingestion worker will process them.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("make-admin", help="Grant the global administrator role to an existing account")
    a.add_argument("--email", required=True)
    e = sub.add_parser("evaluate", help="Run a RAG evaluation on a workspace")
    e.add_argument("--workspace", required=True)
    e.add_argument("--dataset", required=True)
    e.add_argument("--judge", action="store_true", help="Enable LLM-judged metrics (extra LLM calls: cost or free-tier quota)")
    r = sub.add_parser("reindex-embeddings", help="Re-embed documents after changing SERVICE or the embedding model")
    r.add_argument("--workspace", help="Limit to one workspace id")
    r.add_argument("--limit", type=int, help="Queue at most N documents")
    r.add_argument("--include-failed", action="store_true", help="Also queue failed documents from another model")
    r.add_argument("--apply", action="store_true", help="Actually queue them (default is a dry run)")
    args = parser.parse_args(argv)
    configure_logging(get_settings().log_level)
    if args.command == "make-admin":
        return make_admin(args.email)
    if args.command == "reindex-embeddings":
        if args.limit is not None and args.limit < 1:
            parser.error("--limit must be at least 1")
        return reindex_embeddings(args.workspace, args.limit, args.include_failed, args.apply)
    return evaluate(args.workspace, args.dataset, args.judge)


if __name__ == "__main__":
    raise SystemExit(main())
