"""Published files for an authorized session, independent of transcript paging."""

from django.core import signing
from django.db.models import Q
from django.utils.dateparse import parse_datetime

from .models import Artifact, Session


PAGE_SIZE = 5
CURSOR_SALT = "workspace.session-outputs.v1"


def published_artifacts(session: Session):
    return Artifact.objects.filter(
        session=session, status="published", deletedAt__isnull=True,
    ).only("id", "agent_run_id", "publishedAt", "safeFilename")


def published_artifact_fields(artifact: Artifact) -> dict:
    return {
        "artifactRef": f"artifact:{artifact.id}",
        "filename": artifact.safeFilename,
        "downloadUrl": f"/api/artifacts/{artifact.id}/download",
    }


def _after_cursor(session_id: str, cursor: str) -> Q:
    value = signing.loads(cursor, salt=CURSOR_SALT, fallback_keys=[])
    if (
        not isinstance(value, dict)
        or set(value) != {"sessionId", "publishedAt", "artifactId"}
        or value["sessionId"] != session_id
        or not isinstance(value["artifactId"], str)
        or not value["artifactId"]
        or not isinstance(value["publishedAt"], str)
    ):
        raise signing.BadSignature
    published_at = parse_datetime(value["publishedAt"])
    if published_at is None or published_at.utcoffset() is None:
        raise signing.BadSignature
    return Q(publishedAt__lt=published_at) | Q(publishedAt=published_at, id__lt=value["artifactId"])


def session_output_page(session: Session, cursor: str | None) -> dict:
    artifacts = published_artifacts(session)
    if cursor is not None:
        artifacts = artifacts.filter(_after_cursor(session.id, cursor))
    rows = list(artifacts.order_by("-publishedAt", "-id")[:PAGE_SIZE + 1])
    next_cursor = None
    if len(rows) > PAGE_SIZE:
        rows = rows[:PAGE_SIZE]
        last = rows[-1]
        next_cursor = signing.dumps({
            "sessionId": session.id, "publishedAt": last.publishedAt.isoformat(), "artifactId": last.id,
        }, salt=CURSOR_SALT)
    return {
        "sessionId": session.id,
        "outputs": [
            {**published_artifact_fields(row), "publishedAt": row.publishedAt.isoformat()}
            for row in rows
        ],
        "nextCursor": next_cursor,
    }
