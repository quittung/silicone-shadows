"""Pre-picked product photos uploaded beside the work directory.

An external helper writes ``photo-candidates/<item_id>/picks.json`` and the
image files it lists into the server's state directory. Only listed files with
plain image names are ever served; anything malformed counts as no candidates.
"""

import json
import logging
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

logger = logging.getLogger(__name__)

FILE_NAME = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(jpg|jpeg|png|webp)$"


class CandidatePick(BaseModel):
    rank: int = Field(ge=1)
    file: str = Field(pattern=FILE_NAME)
    url: str | None = None


class CandidateOutline(BaseModel):
    sizes: list[str] = Field(min_length=1, max_length=40)
    file: str = Field(pattern=FILE_NAME)


class CandidateSet(BaseModel):
    item_id: str
    link: str | None = None
    picks: list[CandidatePick] = Field(min_length=1, max_length=20)
    outlines: list[CandidateOutline] | None = Field(default=None, max_length=40)
    generated_at: str | None = None

    def files(self) -> set[str]:
        return {pick.file for pick in self.picks} | {
            outline.file for outline in self.outlines or []
        }


def directory(workspace, item_id: str) -> Path | None:
    root = workspace.work_dir.parent / "photo-candidates"
    # Item IDs are catalog-derived names; refuse anything that is not one path part.
    if item_id in {"", ".", ".."} or Path(item_id).name != item_id:
        return None
    return root / item_id


def load(workspace, item_id: str) -> CandidateSet | None:
    folder = directory(workspace, item_id)
    path = folder / "picks.json" if folder else None
    if not path or not path.is_file():
        return None
    try:
        candidates = CandidateSet.model_validate(json.loads(path.read_text()))
    except (OSError, ValueError, ValidationError) as error:
        logger.warning("Ignoring invalid photo candidates for %s: %s", item_id, error)
        return None
    missing = sorted(
        name for name in candidates.files() if not (folder / name).is_file()
    )
    if candidates.item_id != item_id or missing:
        logger.warning(
            "Ignoring photo candidates for %s: mismatched ID or missing %s",
            item_id,
            missing,
        )
        return None
    candidates.picks.sort(key=lambda pick: pick.rank)
    return candidates


def describe(workspace, item_id: str, file_url) -> dict | None:
    """Candidate metadata for the editor; ``file_url`` maps a file name to a URL."""
    candidates = load(workspace, item_id)
    if not candidates:
        return None
    return {
        "link": candidates.link,
        "generated_at": candidates.generated_at,
        "picks": [
            {
                "rank": pick.rank,
                "file": pick.file,
                "url": file_url(pick.file),
                "source_url": pick.url,
            }
            for pick in candidates.picks
        ],
        "outlines": [
            {
                "sizes": outline.sizes,
                "file": outline.file,
                "url": file_url(outline.file),
            }
            for outline in candidates.outlines or []
        ],
    }


def file(workspace, item_id: str, name: str) -> Path | None:
    candidates = load(workspace, item_id)
    if not candidates or name not in candidates.files():
        return None
    return directory(workspace, item_id) / name
