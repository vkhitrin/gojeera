from collections.abc import Container
from enum import Enum
from typing import Any

from gojeera.utils.data.mappings import get_nested


class CustomFieldType(Enum):
    """Known Jira custom field types that map to specific widgets."""

    USER_PICKER = 'com.atlassian.jira.plugin.system.customfieldtypes:userpicker'
    FLOAT = 'com.atlassian.jira.plugin.system.customfieldtypes:float'
    SELECT = 'com.atlassian.jira.plugin.system.customfieldtypes:select'
    DATE_PICKER = 'com.atlassian.jira.plugin.system.customfieldtypes:datepicker'
    DATETIME = 'com.atlassian.jira.plugin.system.customfieldtypes:datetime'
    TEXT_FIELD = 'com.atlassian.jira.plugin.system.customfieldtypes:textfield'
    TEXTAREA = 'com.atlassian.jira.plugin.system.customfieldtypes:textarea'
    LABELS = 'com.atlassian.jira.plugin.system.customfieldtypes:labels'
    URL = 'com.atlassian.jira.plugin.system.customfieldtypes:url'
    MULTI_CHECKBOXES = 'com.atlassian.jira.plugin.system.customfieldtypes:multicheckboxes'
    MULTI_SELECT = 'com.atlassian.jira.plugin.system.customfieldtypes:multiselect'
    SD_CUSTOMER_ORGANIZATIONS = 'com.atlassian.servicedesk:sd-customer-organizations'
    SD_REQUEST_LANGUAGE = (
        'com.atlassian.servicedesk.servicedesk-lingo-integration-plugin:sd-request-language'
    )
    GH_EPIC_LINK = 'com.pyxis.greenhopper.jira:gh-epic-link'
    GH_SPRINT = 'com.pyxis.greenhopper.jira:gh-sprint'
    ATLASSIAN_TEAM = 'com.atlassian.jira.plugin.system.customfieldtypes:atlassian-team'
    RM_TEAM = 'com.atlassian.teams:rm-teams-custom-field-team'


def get_custom_fields_values(fields_values: dict, edit_metadata_fields: dict) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for field_id, field_data in edit_metadata_fields.items():
        schema = field_data.get('schema', {})
        if schema.get('customId') or schema.get('custom'):
            values[field_id] = fields_values.get(field_id)

    for field_id, field_value in fields_values.items():
        if not field_id.lower().startswith('customfield_'):
            continue
        if field_id not in values:
            values[field_id] = field_value
    return values


def get_additional_fields_values(
    fields_values: dict[str, Any], ignored_fields: Container[str]
) -> dict[str, Any]:
    additional_fields: dict[str, Any] = {}
    for field_id, field_value in fields_values.items():
        if field_id in ignored_fields:
            continue
        if field_id.lower().startswith('customfield_'):
            continue
        additional_fields[field_id] = field_value
    return additional_fields


def get_sprint_field_id_from_fields_data(fields_data: list[dict[str, Any]]) -> str | None:
    for field in fields_data:
        field_id = field.get('fieldId')
        schema_custom = get_nested(field, 'schema', 'custom')
        if field_id and schema_custom == CustomFieldType.GH_SPRINT.value:
            return field_id
    return None


def get_sprint_field_id_from_editmeta(edit_metadata_fields: dict[str, Any]) -> str | None:
    for field_id, field_meta in edit_metadata_fields.items():
        schema_custom = get_nested(field_meta, 'schema', 'custom')
        if schema_custom == CustomFieldType.GH_SPRINT.value:
            return field_id
    return None


def is_parent_relation_field_name(field_name: str | None) -> bool:
    normalized_field_name = (field_name or '').strip().casefold()
    return normalized_field_name in {'epic', 'epic link', 'epic name', 'parent link'}


def _is_parent_relation_field(
    field_id: str | None,
    field_name: str | None,
    field_key: str | None,
    schema_custom: str | None,
) -> bool:
    normalized_field_id = (field_id or '').strip().casefold()
    normalized_field_key = (field_key or '').strip().casefold()

    if normalized_field_id == 'parent' or normalized_field_key == 'parent':
        return True

    if schema_custom == CustomFieldType.GH_EPIC_LINK.value:
        return True

    return is_parent_relation_field_name(field_name)


def get_parent_relation_field_ids_from_fields_data(fields_data: list[dict[str, Any]]) -> set[str]:
    field_ids: set[str] = set()
    for field in fields_data:
        field_id = field.get('fieldId')
        field_name = field.get('name')
        field_key = field.get('key')
        schema_custom = get_nested(field, 'schema', 'custom')
        if _is_parent_relation_field(field_id, field_name, field_key, schema_custom) and field_id:
            field_ids.add(field_id)
    return field_ids


def get_parent_relation_field_ids_from_editmeta(edit_metadata_fields: dict[str, Any]) -> set[str]:
    field_ids: set[str] = set()
    for field_id, field_meta in edit_metadata_fields.items():
        field_name = field_meta.get('name')
        field_key = field_meta.get('key')
        schema_custom = get_nested(field_meta, 'schema', 'custom')
        if _is_parent_relation_field(field_id, field_name, field_key, schema_custom):
            field_ids.add(field_id)
    return field_ids


def is_epic_work_item_type(work_item_type_name: str | None) -> bool:
    """Return whether the Jira work item type represents an epic."""

    return (work_item_type_name or '').strip().casefold() == 'epic'


def supports_parent_work_item(work_item: Any) -> bool:
    """Return whether the work item supports editing its parent relationship."""

    if work_item is None:
        return False

    work_item_type = getattr(work_item, 'work_item_type', None)
    if work_item_type and getattr(work_item_type, 'hierarchy_level', None) == 1:
        return False

    fields = work_item.get_edit_metadata() if hasattr(work_item, 'get_edit_metadata') else None
    if not fields:
        return False

    parent_field = fields.get('parent', {})
    if not parent_field:
        return False

    return 'set' in parent_field.get('operations', {})
