"""People out of a file, a part at a time.

Brightbean's own import keeps the file in a storage this service cannot reach. So the panel
sends the rows. The checks and the matching are Brightbean's (``apps.contacts.imports``);
only the loop is ours, because its own refuses every value of a yes/no field.
"""

import logging
import re
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from apps.api.errors import ApiError
from apps.contacts import imports, services
from apps.contacts.errors import ContactsError
from apps.contacts.export import _FORMULA_PREFIXES
from apps.contacts.models import CustomField, CustomFieldType
from django.db import DatabaseError, transaction
from django.utils import timezone

from gateway.models import ImportPart

__all__ = ["store", "take_in"]

logger = logging.getLogger(__name__)

REMEMBERED = timedelta(days=7)

SYSTEM = ("first_name", "last_name", "email", "phone")
YES = {"true", "yes", "ja", "так", "1"}
NO = {"false", "no", "nein", "ні", "0"}
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
GERMAN_DATE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")


class _BadRowError(Exception):
    def __init__(self, column: str, code: str, message: str) -> None:
        super().__init__(message)
        self.column, self.code = column, code


def _mapping(workspace: Any, columns: dict[str, str]) -> imports.ResolvedMapping:
    if not columns:
        raise ApiError("Choose at least one column.", code="no_columns", status=422)
    if len(set(columns.values())) != len(columns):
        raise ApiError("Two columns are the same field.", code="column_twice", status=422)
    for key, target in columns.items():
        if not (key.isdecimal() and len(key) <= 3 and int(key) < imports.MAX_COLUMNS):
            raise ApiError("No such column.", code="invalid_request", status=422)
        if target not in (*SYSTEM, imports.TAGS_TARGET) and not target.startswith("field:"):
            raise ApiError("No such field.", code="unknown_field", status=422)
    wanted = {key: f"system:{target}" if target in SYSTEM else target for key, target in columns.items()}
    try:
        return imports.resolve_mapping(workspace.pk, wanted, [""] * imports.MAX_COLUMNS)
    except ContactsError as exc:
        # Every other reason is excluded above.
        raise ApiError(str(exc), code="unknown_field", status=422) from exc


def _cell(text: str) -> str:
    """Without the apostrophe an export puts before ``+49…``."""
    text = text.strip()
    return text[1:] if text.startswith("'") and text[1:].startswith(_FORMULA_PREFIXES) else text


def _typed(field: CustomField, raw: str) -> Any:
    value: Any = raw
    if field.type == CustomFieldType.BOOLEAN:
        value = True if raw.casefold() in YES else False if raw.casefold() in NO else raw
    elif field.type == CustomFieldType.DATE and (found := GERMAN_DATE.match(raw)):
        value = f"{found[3]}-{found[2]:0>2}-{found[1]:0>2}"
    try:
        services.coerce_value(field, value)
    except ContactsError as exc:
        raise _BadRowError(f"field:{field.pk}", "bad_value", str(exc)) from exc
    return value


def _row(run: Any, mapping: imports.ResolvedMapping, cells: list[str]) -> str:
    if any(UNSTORABLE.search(cell) for cell in cells):
        raise _BadRowError("", "bad_character", "The row contains a character that cannot be stored.")
    if sum(map(len, cells)) > imports.MAX_ROW_CHARS:
        raise _BadRowError("", "too_long", "That row is too long to import.")
    cells = [_cell(cell) for cell in cells]
    if imports._is_blank(cells, mapping):
        return "skipped"
    # As they are stored, so that the same person is found again.
    values = {name: " ".join(imports._cell(cells, index).split()) for index, name in mapping.system.items()}
    for name, value in values.items():
        if len(value) > (limit := services._SCALAR_LIMITS[name]):
            raise _BadRowError(name, "too_long", f"At most {limit} characters.")
    if error := imports._validate_system(values, 0):
        raise _BadRowError(error.column, "bad_email", error.message)
    typed = [
        (field, _typed(field, raw)) for index, field in mapping.fields.items() if (raw := imports._cell(cells, index))
    ]
    tags = imports._tag_names(cells, mapping)
    if any(len(tag) > imports.MAX_TAG_NAME_CHARS for tag in tags):
        raise _BadRowError("tags", "too_long", f"A tag name is at most {imports.MAX_TAG_NAME_CHARS} characters.")

    # By email, else by phone, row by row: Brightbean looks only at the first of the two columns.
    by = SimpleNamespace(match_field="email" if values.get("email") else "phone")
    contact = imports._match(run.workspace.pk, values, by)  # type: ignore[arg-type]
    known = contact is not None
    if known and not run.update:
        return "skipped"
    if contact is not None:
        # An empty cell clears nothing.
        services.update_contact(contact, **{name: value for name, value in values.items() if value})
    else:
        contact = services.create_contact(run.workspace, source="import", **values)
    for field, value in typed:
        services.set_field_value(contact, field, value)
    for tag in tags:
        services.add_tag(contact, services.get_or_create_tag(run.workspace, tag)[0])
    return "updated" if known else "created"


def take_in(
    workspace: Any, rows: list[list[str]], columns: dict[str, str], *, update: bool, write: bool
) -> dict[str, Any]:
    """Without ``write`` everything is stored and taken back, so the answer is what a write would do.

    Nothing gets out: what a new person or tag starts is a row in Brightbean's queue.
    """
    with transaction.atomic():
        answer = _take_in(workspace, rows, columns, update=update)
        if not write:
            transaction.set_rollback(True)
    return answer


def _take_in(workspace: Any, rows: list[list[str]], columns: dict[str, str], *, update: bool) -> dict[str, Any]:
    mapping = _mapping(workspace, columns)
    run = SimpleNamespace(workspace=workspace, update=update)
    counts = {"created": 0, "updated": 0, "skipped": 0}
    errors: list[dict[str, Any]] = []
    for number, cells in enumerate(rows):
        try:
            # Whole or not at all: no person with half of their values.
            with transaction.atomic():
                counts[_row(run, mapping, cells)] += 1
        except _BadRowError as exc:
            errors.append({"row": number, "column": exc.column, "code": exc.code, "message": str(exc)})
        except ContactsError as exc:
            errors.append({"row": number, "column": "", "code": "refused", "message": str(exc)})
        except DatabaseError:
            logger.exception("A row of an import could not be stored.")
            errors.append({"row": number, "column": "", "code": "refused", "message": "The row could not be stored."})
    return {**counts, "errors": errors}


def store(
    workspace: Any, token: UUID, rows: list[list[str]], columns: dict[str, str], *, update: bool
) -> dict[str, Any]:
    """The part and the memory of it are stored together, so a repeated call writes nothing."""
    parts = ImportPart.objects.for_workspace(workspace)
    with transaction.atomic():
        parts.filter(created_at__lt=timezone.now() - REMEMBERED).delete()
        # The unique token makes an overlapping repeat wait here until this one is through.
        part, first = parts.get_or_create(token=token, defaults={"workspace": workspace})
        if first:
            part.result = take_in(workspace, rows, columns, update=update, write=True)
            part.save(update_fields=["result", "updated_at"])
        return dict(part.result)
