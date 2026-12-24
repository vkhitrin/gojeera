import asyncio
from collections.abc import Iterable
from datetime import datetime
import mimetypes
import os
from pathlib import Path
from typing import Any, cast

import httpx

from gojeera.internal.jira.factories import WorkItemFactory
from gojeera.internal.jira.search import SearchController
from gojeera.internal.jira.session import APIControllerResponse
from gojeera.internal.models.dates import parse_jira_datetime
from gojeera.internal.models.exceptions import (
    UpdateWorkItemException,
    ValidationError,
)
from gojeera.internal.models.jira import (
    Attachment,
    JiraBaseWorkItem,
    JiraField,
    JiraGlobalSettings,
    JiraMyselfInfo,
    JiraServerInfo,
    JiraSprint,
    JiraTimeTrackingConfiguration,
    JiraUserGroup,
    JiraWorkItemGenericFields,
    LinkWorkItemType,
    UpdateWorkItemResponse,
)
from gojeera.internal.models.work_items import (
    JiraWorkItem,
    PaginatedJiraWorklog,
)
from gojeera.internal.store.cache import (
    run_cache_io,
)
from gojeera.utils.atlassian_site import normalize_cloud_base_url
from gojeera.utils.data.mappings import get_nested

ATTACHMENT_MAXIMUM_FILE_SIZE_IN_BYTES = 10485760


__all__ = ['APIController', 'APIControllerResponse']


class APIController(SearchController):
    """Coordinate Jira reads, updates and application-level error handling."""

    async def get_work_item_remote_links(
        self, work_item_key_or_id: str, global_id: str | None = None
    ) -> APIControllerResponse:
        """Retrieves the web links of a work item.

        Args:
            work_item_key_or_id: the ID or case-sensitive key of a work item whose web links we want to retrieve.
            global_id: an optional global ID that identifies a Web Link.

        Returns:
            An instance of `APIControllerResponse` with the list of `IssueRemoteLink` or, `success = False` with
            an `error` key if there is an error.
        """

        return await self._execute_result_api_operation(
            self.client.get_work_item_remote_links(work_item_key_or_id, global_id),
            result_builder=self._build_work_item_remote_links,
            error_message='Unable to retrieve the web links of a work item',
            extra={
                'work_item_id_or_key': work_item_key_or_id,
                'global_id': global_id,
            },
        )

    async def create_work_item_remote_link(
        self, work_item_key_or_id: str, url: str, title: str
    ) -> APIControllerResponse:
        if 'http' not in url:
            return APIControllerResponse(
                success=False, error='The url must be a full url including the http:// schema.'
            )
        if not title:
            title = url
        return await self._execute_void_api_operation(
            self.client.create_work_item_remote_link(work_item_key_or_id, url, title),
            error_message='Unable to create the web link',
            extra={
                'work_item_key_or_id': work_item_key_or_id,
                'web_url': url,
                'title': title,
            },
        )

    async def delete_work_item_remote_link(
        self, work_item_key_or_id: str, link_id: str
    ) -> APIControllerResponse:
        """Deletes a web link associated to a work item.

        Args:
            work_item_key_or_id: the (case-sensitive) key of the work item.
            link_id: the ID of the link we want to delete.

        Returns:
           An instance of `APIControllerResponse(success=True)` if the link was
           deleted; `APIControllerResponse(success=False)` otherwise.
        """
        return await self._execute_void_api_operation(
            self.client.delete_work_item_remote_link(work_item_key_or_id, link_id),
            error_message='Unable to delete web link',
            extra={
                'work_item_key_or_id': work_item_key_or_id,
                'link_id': link_id,
            },
        )

    async def update_work_item_remote_link(
        self, work_item_key_or_id: str, link_id: str, url: str, title: str
    ) -> APIControllerResponse:
        """Updates a web link associated to a work item.

        Args:
            work_item_key_or_id: the (case-sensitive) key of the work item.
            link_id: the ID of the link we want to update.
            url: the URL of the link.
            title: the title of the link.

        Returns:
           An instance of `APIControllerResponse(success=True)` if the link was
           updated; `APIControllerResponse(success=False)` otherwise.
        """
        return await self._execute_void_api_operation(
            self.client.update_work_item_remote_link(work_item_key_or_id, link_id, url, title),
            error_message='Unable to update web link',
            extra={
                'work_item_key_or_id': work_item_key_or_id,
                'link_id': link_id,
                'url': url,
                'title': title,
            },
        )

    async def get_work_item_watchers(self, work_item_key_or_id: str) -> APIControllerResponse:
        """Retrieves the watchers of a work item."""
        return await self._execute_result_api_operation(
            self.client.get_work_item_watchers(work_item_key_or_id),
            result_builder=self._build_work_item_watchers,
            error_message='Unable to retrieve the watchers of a work item',
            extra={'work_item_key_or_id': work_item_key_or_id},
        )

    async def add_work_item_watcher(
        self, work_item_key_or_id: str, account_id: str | None = None
    ) -> APIControllerResponse:
        """Adds a watcher to a work item. Defaults to the authenticated user."""
        return await self._execute_void_api_operation(
            self.client.add_work_item_watcher(work_item_key_or_id, account_id),
            error_message='Unable to add watcher',
            extra={
                'work_item_key_or_id': work_item_key_or_id,
                'account_id': account_id,
            },
        )

    async def remove_work_item_watcher(
        self, work_item_key_or_id: str, account_id: str
    ) -> APIControllerResponse:
        """Removes a watcher from a work item."""
        return await self._execute_void_api_operation(
            self.client.remove_work_item_watcher(work_item_key_or_id, account_id),
            error_message='Unable to remove watcher',
            extra={
                'work_item_key_or_id': work_item_key_or_id,
                'account_id': account_id,
            },
        )

    async def global_settings(self, *, _coalesced: bool = False) -> APIControllerResponse:
        """Retrieves the global settings of the Jira instance.

        Returns:
            An instance of `APIControllerResponse(success=True)` with the details or,
            `APIControllerResponse(success=False)` if there is an error fetching the details.
        """
        if not _coalesced:
            return await self._fresh_cached_or_refresh(
                ('global_settings',),
                self.cache.get_global_settings,
                lambda: self.global_settings(_coalesced=True),
            )

        try:
            response: dict = await self.client.global_settings()
        except Exception as e:
            return self._server_information_error_response(e)

        time_tracking_configuration = None
        if values := response.get('timeTrackingConfiguration'):
            time_tracking_configuration = JiraTimeTrackingConfiguration(
                default_unit=values.get('defaultUnit'),
                time_format=values.get('timeFormat'),
                working_days_per_week=values.get('workingDaysPerWeek'),
                working_hours_per_day=values.get('workingHoursPerDay'),
            )

        global_settings = JiraGlobalSettings(
            attachments_enabled=bool(response.get('attachmentsEnabled', False)),
            work_item_linking_enabled=bool(response.get('issueLinkingEnabled', False)),
            subtasks_enabled=bool(response.get('subTasksEnabled', False)),
            unassigned_work_items_allowed=bool(response.get('unassignedIssuesAllowed', False)),
            voting_enabled=bool(response.get('votingEnabled', False)),
            watching_enabled=bool(response.get('watchingEnabled', False)),
            time_tracking_enabled=bool(response.get('timeTrackingEnabled', False)),
            time_tracking_configuration=time_tracking_configuration,
        )
        await run_cache_io(lambda: self.cache.set_global_settings(global_settings))
        return APIControllerResponse(result=global_settings)

    async def server_info(self, *, _coalesced: bool = False) -> APIControllerResponse:
        """Retrieves details of the Jira server instance.

        Returns:
            Server metadata in a successful response. Failures contain the Jira error details.
        """
        if not _coalesced:
            return await self._fresh_cached_or_refresh(
                ('server_info',),
                self.cache.get_server_info,
                lambda: self.server_info(_coalesced=True),
            )

        try:
            response: dict = await self.client.server_info()
        except Exception as e:
            return self._server_information_error_response(e)
        # A failed or partial response must not seed the deployment cache.
        try:
            if (
                not isinstance(response, dict)
                or response.get('errors')
                or response.get('errorMessages')
                or not isinstance(response.get('deploymentType'), (str, type(None)))
                or (
                    (response.get('deploymentType') or '').strip().casefold() == 'cloud'
                    and not normalize_cloud_base_url(response.get('baseUrl'))
                )
            ):
                raise ValueError
            build_number = int(response.get('buildNumber', 0))
        except (TypeError, ValueError, OverflowError):
            return self._server_information_error_response(
                ValueError('Invalid Jira server information.')
            )
        server_info = JiraServerInfo(
            base_url=str(response.get('baseUrl', '')),
            display_url_servicedesk_help_center=response.get('displayUrlServicedeskHelpCenter'),
            display_url_confluence=response.get('displayUrlConfluence'),
            version=str(response.get('version', '')),
            deployment_type=response.get('deploymentType'),
            build_number=build_number,
            build_date=str(response.get('buildDate', '')),
            server_time=response.get('serverTime'),
            server_title=str(response.get('serverTitle', '')),
            default_locale=get_nested(response, 'defaultLocale', 'locale'),
            server_time_zone=response.get('serverTimeZone'),
        )
        await run_cache_io(lambda: self.cache.set_server_info(server_info))
        return APIControllerResponse(result=server_info)

    async def myself(self) -> APIControllerResponse:
        """Retrieves details of the Jira user connecting to the API.

        Returns:
            An instance of `APIControllerResponse(success=True)` with the details or,
            `APIControllerResponse(success=False)` if there is an error fetching the details.
        """
        try:
            if self.config.jira.auth_type == 'oauth2' and self.identity_api is not None:
                identity_result, jira_result = await asyncio.gather(
                    self.identity_api.make_request(
                        method=httpx.AsyncClient.get,
                        url='me',
                        headers={'Accept': 'application/json'},
                    ),
                    self.client.myself(),
                )
                identity_response = cast(dict, identity_result)
                jira_response = cast(dict, jira_result)
                result = JiraMyselfInfo(
                    account_id=str(
                        identity_response.get('account_id') or jira_response.get('accountId', '')
                    ),
                    account_type=str(
                        identity_response.get('account_type')
                        or jira_response.get('accountType', '')
                    ),
                    active=str(
                        identity_response.get('account_status')
                        or ('active' if jira_response.get('active', False) else 'inactive')
                    ).lower()
                    == 'active',
                    display_name=str(
                        identity_response.get('name')
                        or identity_response.get('nickname')
                        or jira_response.get('displayName')
                        or identity_response.get('account_id')
                        or ''
                    ),
                    email=identity_response.get('email') or jira_response.get('emailAddress'),
                    groups=[
                        JiraUserGroup(id=g.get('id'), name=g.get('name'))
                        for g in get_nested(jira_response, 'groups', 'items', default=[])
                    ],
                )
            else:
                response = await self.client.myself()
                result = JiraMyselfInfo(
                    account_id=str(response.get('accountId', '')),
                    account_type=str(response.get('accountType', '')),
                    active=bool(response.get('active', False)),
                    display_name=str(response.get('displayName', '')),
                    email=response.get('emailAddress'),
                    groups=[
                        JiraUserGroup(id=g.get('id'), name=g.get('name'))
                        for g in get_nested(response, 'groups', 'items', default=[])
                    ],
                )
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            return APIControllerResponse(success=False, error=exception_details.get('message'))
        return APIControllerResponse(result=result)

    async def validate_assignment_permissions(
        self, work_item_key: str
    ) -> APIControllerResponse | None:
        """Jira may grant assignment independently of general issue editing."""
        return await self.validate_work_item_permissions(
            work_item_key, ['BROWSE_PROJECTS', 'ASSIGN_ISSUES'], action_name='assign issues'
        )

    async def assign_work_item(
        self, work_item_key: str, account_id: str | None
    ) -> APIControllerResponse:
        """Recheck the issue permission before using the standalone assignment endpoint."""
        if denied := await self.validate_assignment_permissions(work_item_key):
            return denied
        return await self._execute_void_api_operation(
            self.client.assign_work_item(work_item_key, account_id),
            error_message='Unable to assign work item',
            extra={'work_item_key': work_item_key},
        )

    async def update_work_item(
        self, work_item: JiraWorkItem, updates: dict
    ) -> APIControllerResponse:
        """Updates a work item.

        Args:
            work_item: the work item we want to update.
            updates: a dictionary with the Jira fields that we want to update and their corresponding values.

        Returns:
            An instance of `APIControllerResponse` with the result of the update, which may include a list of fields
            that were updated.

        Raises:
            UpdateWorkItemException: if the work item's edit metadata is missing.
            UpdateWorkItemException: if the work item's edit metadata does not include details of the fields that can
            be updated.
            UpdateWorkItemException: When any of the fields that we want to update do not support updates.
            ValidationError: If the summary field is empty.
        """

        if not (edit_work_item_metadata := work_item.edit_meta):
            raise UpdateWorkItemException('Missing expected metadata.')

        if not (metadata_fields := edit_work_item_metadata.get('fields', {})):
            raise UpdateWorkItemException(
                'The selected work item does not include the required fields metadata.'
            )

        if JiraWorkItemGenericFields.SUMMARY.value in updates and (
            not (summary := updates.get(JiraWorkItemGenericFields.SUMMARY.value))
            or not summary.strip()
        ):
            raise ValidationError('The summary field can not be empty.')

        fields_to_update: dict[str, list] = {}
        direct_fields_to_update: dict[str, Any] = {}

        if JiraWorkItemGenericFields.SUMMARY.value in updates:
            if meta_summary := metadata_fields.get(JiraWorkItemGenericFields.SUMMARY.value, {}):
                if 'set' not in meta_summary.get('operations', {}):
                    raise UpdateWorkItemException(
                        f'The field {JiraWorkItemGenericFields.SUMMARY.value} can not be updated for the selected work item.',
                        extra={'work_item_key': work_item.key},
                    )
                fields_to_update[JiraWorkItemGenericFields.SUMMARY.value] = [
                    {'set': updates.get(JiraWorkItemGenericFields.SUMMARY.value)}
                ]
            else:
                raise UpdateWorkItemException(
                    f'The field {JiraWorkItemGenericFields.SUMMARY.value} can not be updated for the selected work item.',
                    extra={'work_item_key': work_item.key},
                )

        if JiraWorkItemGenericFields.DUE_DATE.value in updates:
            if meta_due_date := metadata_fields.get(JiraWorkItemGenericFields.DUE_DATE.value, {}):
                if 'set' not in meta_due_date.get('operations', {}):
                    raise UpdateWorkItemException(
                        f'The field {JiraWorkItemGenericFields.DUE_DATE.value} can not be updated for the selected work item.',
                        extra={'work_item_key': work_item.key},
                    )
                fields_to_update[JiraWorkItemGenericFields.DUE_DATE.value] = [
                    {'set': updates.get(JiraWorkItemGenericFields.DUE_DATE.value) or None}
                ]
            else:
                raise UpdateWorkItemException(
                    f'The field {JiraWorkItemGenericFields.DUE_DATE.value} can not be updated for the selected work item.',
                    extra={'work_item_key': work_item.key},
                )

        if JiraWorkItemGenericFields.PRIORITY.value in updates:
            if meta_priority := metadata_fields.get(JiraWorkItemGenericFields.PRIORITY.value, {}):
                if 'set' not in meta_priority.get('operations', {}):
                    raise UpdateWorkItemException(
                        f'The field {JiraWorkItemGenericFields.PRIORITY.value} can not be updated for the selected work item.',
                        extra={'work_item_key': work_item.key},
                    )
                fields_to_update[JiraWorkItemGenericFields.PRIORITY.value] = [
                    {'set': {'id': updates.get(JiraWorkItemGenericFields.PRIORITY.value)}}
                ]
            else:
                raise UpdateWorkItemException(
                    f'The field {JiraWorkItemGenericFields.PRIORITY.value} can not be updated for the selected work item.',
                    extra={'work_item_key': work_item.key},
                )

        if JiraWorkItemGenericFields.PARENT.value in updates:
            if meta_parent := metadata_fields.get(JiraWorkItemGenericFields.PARENT.value, {}):
                if 'set' not in meta_parent.get('operations', {}):
                    raise UpdateWorkItemException(
                        f'The field {JiraWorkItemGenericFields.PARENT.value} can not be updated for the selected work item.',
                        extra={'work_item_key': work_item.key},
                    )
                parent_key = updates.get(JiraWorkItemGenericFields.PARENT.value)
                if parent_key:
                    direct_fields_to_update[JiraWorkItemGenericFields.PARENT.value] = {
                        'key': parent_key
                    }
                else:
                    fields_to_update[JiraWorkItemGenericFields.PARENT.value] = [
                        {'set': {'none': True}}
                    ]
            else:
                raise UpdateWorkItemException(
                    f'The field {JiraWorkItemGenericFields.PARENT.value} can not be updated for the selected work item.',
                    extra={'work_item_key': work_item.key},
                )

        if 'assignee_account_id' in updates:
            assignee_key = JiraWorkItemGenericFields.ASSIGNEE.value
            meta_assignee = metadata_fields.get(assignee_key) or {}
            if 'set' not in (meta_assignee.get('operations') or ()):
                raise UpdateWorkItemException(
                    'The field assignee can not be updated for the selected work item.',
                    extra={'work_item_key': work_item.key},
                )
            assignee_account_id = updates['assignee_account_id']
            fields_to_update[assignee_key] = [
                {'set': {'accountId': assignee_account_id} if assignee_account_id else None}
            ]

        if JiraWorkItemGenericFields.LABELS.value in updates:
            if meta_labels := metadata_fields.get(JiraWorkItemGenericFields.LABELS.value, {}):
                if 'set' in meta_labels.get('operations', {}):
                    fields_to_update[JiraWorkItemGenericFields.LABELS.value] = [
                        {'set': updates.get(JiraWorkItemGenericFields.LABELS.value)}
                    ]

        if JiraWorkItemGenericFields.COMPONENTS.value in updates:
            if meta_components := metadata_fields.get(
                JiraWorkItemGenericFields.COMPONENTS.value, {}
            ):
                if 'set' not in meta_components.get('operations', {}):
                    raise UpdateWorkItemException(
                        f'The field {JiraWorkItemGenericFields.COMPONENTS.value} can not be updated for the selected work item.',
                        extra={'work_item_key': work_item.key},
                    )
                fields_to_update[JiraWorkItemGenericFields.COMPONENTS.value] = [
                    {'set': updates.get(JiraWorkItemGenericFields.COMPONENTS.value)}
                ]
            else:
                raise UpdateWorkItemException(
                    f'The field {JiraWorkItemGenericFields.COMPONENTS.value} can not be updated for the selected work item.',
                    extra={'work_item_key': work_item.key},
                )

        if JiraWorkItemGenericFields.DESCRIPTION.value in updates:
            if meta_description := metadata_fields.get(
                JiraWorkItemGenericFields.DESCRIPTION.value, {}
            ):
                if 'set' not in meta_description.get('operations', {}):
                    raise UpdateWorkItemException(
                        f'The field {JiraWorkItemGenericFields.DESCRIPTION.value} can not be updated for the selected work item.',
                        extra={'work_item_key': work_item.key},
                    )

                description_value = updates.get(JiraWorkItemGenericFields.DESCRIPTION.value)
                if description_value:
                    from gojeera.utils.markdown.adf_helpers import text_to_adf

                    adf_content = text_to_adf(description_value)
                    fields_to_update[JiraWorkItemGenericFields.DESCRIPTION.value] = [
                        {'set': adf_content}
                    ]
                else:
                    fields_to_update[JiraWorkItemGenericFields.DESCRIPTION.value] = [{'set': None}]
            else:
                raise UpdateWorkItemException(
                    f'The field {JiraWorkItemGenericFields.DESCRIPTION.value} can not be updated for the selected work item.',
                    extra={'work_item_key': work_item.key},
                )

        if self.config.enable_updating_additional_fields:
            for field_id, field_value in updates.items():
                if field_id in [
                    JiraWorkItemGenericFields.SUMMARY.value,
                    JiraWorkItemGenericFields.DESCRIPTION.value,
                    JiraWorkItemGenericFields.DUE_DATE.value,
                    JiraWorkItemGenericFields.PRIORITY.value,
                    JiraWorkItemGenericFields.PARENT.value,
                    'assignee_account_id',
                    JiraWorkItemGenericFields.LABELS.value,
                    JiraWorkItemGenericFields.COMPONENTS.value,
                ]:
                    continue
                else:
                    if metadata := metadata_fields.get(field_id, {}):
                        if 'set' in metadata.get('operations', {}):
                            fields_to_update[field_id] = [{'set': field_value}]
                    else:
                        raise UpdateWorkItemException(
                            f'The field {field_id} can not be updated for the selected work item.',
                            extra={'work_item_key': work_item.key},
                        )

        if fields_to_update or direct_fields_to_update:
            response: dict = await self.client.update_work_item(
                work_item.key,
                payload=fields_to_update,
                fields=direct_fields_to_update,
            )
            self.invalidate_work_item_tooltip(work_item.key)
            if JiraWorkItemGenericFields.PARENT.value in updates:
                verification_response = await self.get_work_item(
                    work_item_id_or_key=work_item.key,
                    fields=['parent'],
                )
                if not verification_response.success or not verification_response.result:
                    return APIControllerResponse(
                        success=False,
                        error='The parent update request completed but the new parent could not be verified.',
                    )

                refreshed_items = verification_response.result.work_items or []
                if not refreshed_items:
                    return APIControllerResponse(
                        success=False,
                        error='The parent update request completed but the issue could not be reloaded.',
                    )

                refreshed_parent_key = refreshed_items[0].parent_key.strip()
                expected_parent_key = str(
                    updates.get(JiraWorkItemGenericFields.PARENT.value) or ''
                ).strip()
                if refreshed_parent_key != expected_parent_key:
                    return APIControllerResponse(
                        success=False,
                        error='Jira accepted the request but the parent work item was not changed.',
                    )
            return self._updated_fields_response(response)
        return APIControllerResponse(result=UpdateWorkItemResponse(success=True))

    async def set_work_item_flagged(
        self, work_item: JiraWorkItem, flagged: bool
    ) -> APIControllerResponse:
        """Sets or clears the Jira Software Flagged field for a work item."""

        fields_response = await self.get_fields('flagged')
        if not fields_response.success or not fields_response.result:
            return APIControllerResponse(
                success=False,
                error='Unable to flag the item. Missing fields configuration.',
            )

        fields = cast(list[JiraField], fields_response.result)
        if not fields:
            return APIControllerResponse(
                success=False,
                error='Unable to flag the item. Missing fields configuration.',
            )

        field_configuration = fields[0]
        if not field_configuration.key:
            return APIControllerResponse(
                success=False,
                error='Unable to flag the item. Missing configuration for "flagged" field.',
            )

        field_value: list[dict[str, str]]
        if flagged:
            field_value = [{'value': 'Impediment'}]
        else:
            field_value = []

        try:
            response: dict = await self.client.update_work_item(
                work_item.key,
                fields={field_configuration.key: field_value},
            )
            return self._updated_fields_response(response)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to update the Flagged field of the work item',
                extra={
                    'work_item_key': work_item.key,
                    'flagged': flagged,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

    async def transitions(self, work_item_id_or_key: str) -> APIControllerResponse:
        """Retrieves the applicable (status) transitions of a work item.

        Args:
            work_item_id_or_key: the (case-sensitive) key of the work item.

        Returns:
            An instance of `APIControllerResponse(success=True)` with the list of `IssueTransition` instances or,
            `APIControllerResponse(success=False)` if there is an error fetching the data.
        """
        return await self._execute_result_api_operation(
            self.client.transitions(work_item_id_or_key),
            result_builder=self._build_work_item_transitions,
            error_message='Unable to retrieve status transitions for the work item',
            extra={'work_item_id_or_key': work_item_id_or_key},
        )

    async def transition_work_item_status(
        self, work_item_id_or_key: str, transition_id: str
    ) -> APIControllerResponse:
        """Transitions a work item using a Jira transition ID.

        Args:
            work_item_id_or_key: the (case-sensitive) key of the work item.
            transition_id: the ID of the Jira transition to execute.

        Returns:
            An instance of `APIControllerResponse(success=True)` if the work item was transitioned;
            `APIControllerResponse(success=False)` if there is an error.
        """
        try:
            await self.client.transition_work_item(work_item_id_or_key, transition_id)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to update the status of the work item',
                extra={
                    'work_item_id_or_key': work_item_id_or_key,
                    'transition_id': transition_id,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))
        self.invalidate_work_item_tooltip(work_item_id_or_key)
        return APIControllerResponse()

    async def get_comment(self, work_item_key_or_id: str, comment_id: str) -> APIControllerResponse:
        """Retrieves the details of a comment.

        Args:
            work_item_key_or_id: the case-sensitive key or id of a work item.
            comment_id: the id of the comment.

        Returns:
            An instance of `APIControllerResponse` with the `IssueComment` instance in the `result key;
            `success=False` and the detail of the error if one occurs.
        """
        return await self._execute_result_api_operation(
            self.client.get_comment(work_item_key_or_id, comment_id),
            result_builder=self._build_work_item_comment,
            error_message='Unable to fetch the comment',
            extra={
                'work_item_key_or_id': work_item_key_or_id,
                'comment_id': comment_id,
            },
        )

    async def get_comments(
        self,
        work_item_key_or_id: str,
        offset: int | None = None,
        limit: int | None = None,
    ) -> APIControllerResponse:
        """Retrieves the comments of a work item.

        Args:
            work_item_key_or_id: the case-sensitive key or id of a work item.
            offset: the index of the first item to return in a page of results (page offset).
            limit: the maximum number of items to return per page.

        Returns:
            An instance of `APIControllerResponse` with the list of `IssueComment` instances in the `result key;
            `success=False` and the detail of the error if one occurs.
        """
        return await self._execute_result_api_operation(
            self.client.get_comments(work_item_key_or_id, offset, limit),
            result_builder=self._build_work_item_comments,
            error_message='Unable to fetch comments',
            extra={'work_item_key_or_id': work_item_key_or_id},
        )

    async def get_work_item_history(
        self,
        work_item_key_or_id: str,
        offset: int | None = None,
        limit: int | None = None,
    ) -> APIControllerResponse:
        """Retrieves the changelog history of a work item."""
        return await self._execute_result_api_operation(
            self.client.get_work_item_changelog(work_item_key_or_id, offset, limit),
            result_builder=self._build_work_item_history,
            error_message='Unable to fetch work item history',
            extra={'work_item_key_or_id': work_item_key_or_id},
        )

    async def add_comment(
        self,
        work_item_key_or_id: str,
        message: str,
        jsd_public: bool | None = None,
    ) -> APIControllerResponse:
        """Adds a comment to a work item."""
        if validation_error := self._validate_message_presence(message):
            return validation_error
        return await self._execute_result_api_operation(
            self.client.add_comment(
                work_item_key_or_id,
                message,
                jsd_public=jsd_public,
            ),
            result_builder=self._build_work_item_comment,
            error_message='Unable to create the comment',
            extra={'work_item_key_or_id': work_item_key_or_id},
        )

    async def update_comment(
        self,
        work_item_key_or_id: str,
        comment_id: str,
        message: str,
    ) -> APIControllerResponse:
        """Updates a comment on a work item."""
        if validation_error := self._validate_message_presence(message):
            return validation_error
        return await self._execute_result_api_operation(
            self.client.update_comment(
                work_item_key_or_id,
                comment_id,
                message,
            ),
            result_builder=self._build_work_item_comment,
            error_message='Unable to update the comment',
            extra={
                'work_item_key_or_id': work_item_key_or_id,
                'comment_id': comment_id,
            },
        )

    async def delete_comment(
        self, work_item_key_or_id: str, comment_id: str
    ) -> APIControllerResponse:
        """Deletes a comment from a work item.

        Args:
            work_item_key_or_id: the case-sensitive key or id of a work item.
            comment_id: the id of a comment.

        Returns:
            An instance of `APIControllerResponse` with the result of the operation.
        """
        return await self._execute_void_api_operation(
            self.client.delete_comment(work_item_key_or_id, comment_id),
            error_message='Unable to delete the comment',
            extra={
                'work_item_key_or_id': work_item_key_or_id,
                'comment_id': comment_id,
            },
        )

    async def link_work_items(
        self,
        left_work_item_key: str,
        right_work_item_key: str,
        link_type: str,
        link_type_id: str,
    ) -> APIControllerResponse:
        """Creates a link between 2 work items.

        Args:
            left_work_item_key: the (case-sensitive) key of the work item.
            right_work_item_key: the (case-sensitive) key of the work item.
            link_type: the type of link to create.
            link_type_id: the ID of the type of link.

        Returns:
            An instance of `APIControllerResponse(success=True)` if the work items were linked successfully;
            `APIControllerResponse(success=False)` if there is an error.
        """
        return await self._execute_void_api_operation(
            self.client.create_work_item_link(
                left_work_item_key=left_work_item_key,
                right_work_item_key=right_work_item_key,
                link_type=link_type,
                link_type_id=link_type_id,
            ),
            error_message='Unable to link items',
            extra={
                'left_work_item_key': left_work_item_key,
                'link_type': link_type,
                'link_type_id': link_type_id,
            },
        )

    async def delete_work_item_link(self, link_id: str) -> APIControllerResponse:
        """Deletes the link between 2 work items.

        Args:
            link_id: the ID of the link to delete.

        Returns:
            An instance of `APIControllerResponse(success=True)` if the work items were unlinked successfully;
            `APIControllerResponse(success=False)` if there is an error.
        """
        return await self._execute_void_api_operation(
            self.client.delete_work_item_link(link_id),
            error_message='Unable to delete link between items',
            extra={'link_id': link_id},
        )

    async def work_item_link_types(self) -> APIControllerResponse:
        """Retrieves the types of links that can be created between 2 work items.

        Returns:
            An instance of `APIControllerResponse(success=True)` with the list of `LinkIssueType` instances;
            `APIControllerResponse(success=False)` if there is an error.
        """
        try:
            response: dict = await self.client.work_item_link_types()
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to fetch the type of links',
                extra=exception_details.get('extra'),
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))
        link_types: list[LinkWorkItemType] = []
        for work_item_link_type in response.get('issueLinkTypes', []):
            link_types.append(
                LinkWorkItemType(
                    id=work_item_link_type.get('id'),
                    name=work_item_link_type.get('name'),
                    inward=work_item_link_type.get('inward'),
                    outward=work_item_link_type.get('outward'),
                )
            )
        return APIControllerResponse(result=link_types)

    async def clone_work_item(
        self,
        work_item: JiraWorkItem,
        link_to_original: bool = True,
        custom_summary: str | None = None,
    ) -> APIControllerResponse:
        """Clones a work item.

        Args:
            work_item: the work item to clone.
            link_to_original: if True, creates a "Cloners" link between the original and cloned items.
            custom_summary: optional custom summary for the cloned work item. If not provided,
                defaults to "CLONE - {original_summary}".

        Returns:
            An instance of `APIControllerResponse(success=True)` with the cloned work item key;
            `APIControllerResponse(success=False)` if there is an error.
        """
        try:
            # Validate required fields
            if not work_item.project or not work_item.work_item_type:
                return APIControllerResponse(
                    success=False, error='Work item must have a project and work item type'
                )

            fields_to_clone: dict[str, Any] = {}

            fields_to_clone['project'] = {'id': work_item.project.id}
            fields_to_clone['issuetype'] = {'id': work_item.work_item_type.id}
            fields_to_clone['summary'] = custom_summary or f'CLONE - {work_item.summary}'

            if work_item.description:
                fields_to_clone['description'] = work_item.description

            if work_item.priority:
                fields_to_clone['priority'] = {'id': work_item.priority.id}

            if work_item.labels:
                fields_to_clone['labels'] = work_item.labels

            if hasattr(work_item, 'components') and work_item.components:
                fields_to_clone['components'] = [{'id': c.id} for c in work_item.components]

            versions = cast(list[Any] | None, getattr(work_item, 'versions', None))
            if versions:
                fields_to_clone['versions'] = [{'id': v.id} for v in versions]

            fix_versions = cast(list[Any] | None, getattr(work_item, 'fix_versions', None))
            if fix_versions:
                fields_to_clone['fixVersions'] = [{'id': v.id} for v in fix_versions]

            if work_item.assignee and work_item.assignee.account_id:
                fields_to_clone['assignee'] = {'accountId': work_item.assignee.account_id}

            if (
                work_item.parent_key
                and work_item.work_item_type
                and work_item.work_item_type.hierarchy_level != 0
            ):
                fields_to_clone['parent'] = {'key': work_item.parent_key}

            create_meta_response = await self.client.get_work_item_create_meta(
                work_item.project.key,
                work_item.work_item_type.id,
            )

            if create_meta_response:
                raw_fields: dict = (
                    cast(dict, work_item.raw_fields) if hasattr(work_item, 'raw_fields') else {}
                )

                create_fields = create_meta_response.get('fields', {})

                if not isinstance(create_fields, dict):
                    if isinstance(create_fields, list) and len(create_fields) > 0:
                        field_list = create_fields
                    else:
                        field_list = create_meta_response.get('values', [])

                    if isinstance(field_list, list) and len(field_list) > 0:
                        create_fields = {}
                        for field_obj in field_list:
                            if field_id := field_obj.get('fieldId'):
                                create_fields[field_id] = field_obj
                    else:
                        self.logger.warning('Could not find valid field metadata in response')
                        create_fields = {}

                if create_fields and isinstance(create_fields, dict):
                    for field_id, field_meta in create_fields.items():
                        if field_id in fields_to_clone:
                            continue

                        if field_id.startswith('customfield_') or field_id not in [
                            'project',
                            'issuetype',
                            'summary',
                            'description',
                            'priority',
                            'labels',
                            'components',
                            'versions',
                            'fixVersions',
                            'assignee',
                            'parent',
                        ]:
                            field_required = field_meta.get('required', False)
                            field_schema = field_meta.get('schema', {})
                            field_type = field_schema.get('type')

                            current_value = raw_fields.get(field_id)

                            if current_value is not None:
                                if field_required or field_type in [
                                    'string',
                                    'number',
                                    'date',
                                    'datetime',
                                    'option',
                                    'array',
                                    'user',
                                    'group',
                                ]:
                                    fields_to_clone[field_id] = current_value
                            elif field_required:
                                if allowed_values := field_meta.get('allowedValues', []):
                                    if allowed_values and isinstance(allowed_values, list):
                                        first_value = allowed_values[0]
                                        if isinstance(first_value, dict) and 'id' in first_value:
                                            value = {'id': first_value['id']}

                                            if field_type == 'array':
                                                value = [value]
                                            fields_to_clone[field_id] = value
                                        elif isinstance(first_value, dict):
                                            value = first_value

                                            if field_type == 'array':
                                                value = [value]
                                            fields_to_clone[field_id] = value

            cloned_item = await self.client.clone_work_item(
                work_item_id_or_key=work_item.key,
                fields_to_clone=fields_to_clone,
                link_to_original=link_to_original,
            )

            cloned_key = cloned_item.get('key')
            return APIControllerResponse(result={'key': cloned_key, 'id': cloned_item.get('id')})

        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)

            error_message = exception_details.get('message', 'Unknown error')
            extra_info = exception_details.get('extra', {})

            if errors := extra_info.get('errors'):
                missing_fields = []

                if isinstance(errors, dict):
                    for field_id, field_error in errors.items():
                        if 'required' in str(field_error).lower():
                            missing_fields.append(f'{field_id}: {field_error}')
                elif isinstance(errors, list):
                    missing_fields = [str(err) for err in errors if 'required' in str(err).lower()]

                if missing_fields:
                    error_message = (
                        f'Clone failed due to missing required fields: {", ".join(missing_fields)}'
                    )

            self.logger.error(
                'Unable to clone work item',
                extra={
                    'work_item_key': work_item.key,
                    **extra_info,
                },
            )
            return APIControllerResponse(success=False, error=error_message)

    async def get_work_item_create_metadata(
        self,
        project_id_or_key: str,
        work_item_type_id: str,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Retrieves the metadata relevant for creating work items of a project and of a certain type.

        Args:
            project_id_or_key: the (case-sensitive) key of the project.
            work_item_type_id: the ID of the type of work item.

        Returns:
            An instance of `APIControllerResponse(success=True)` with the metadata;
            `APIControllerResponse(success=False)` if there is an error.
        """
        if not _coalesced:
            return await self._coalesce_request(
                (
                    'work-item-create-metadata',
                    project_id_or_key.casefold(),
                    work_item_type_id,
                ),
                lambda: self.get_work_item_create_metadata(
                    project_id_or_key,
                    work_item_type_id,
                    _coalesced=True,
                ),
            )

        try:
            response = await self.client.get_work_item_create_meta(
                project_id_or_key, work_item_type_id
            )
            return APIControllerResponse(result=response)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to get the metadata to create work items',
                extra={
                    'work_item_type_id': work_item_type_id,
                    'project_id_or_key': project_id_or_key,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

    async def create_work_item(
        self,
        data: dict,
        available_fields: Iterable[str] | None = None,
        **dynamic_fields,
    ) -> APIControllerResponse:
        """Creates a work item.

        Args:
            data: the data that includes the fields and values to create the work item.

        Returns:
            An instance of `APIControllerResponse` with an instance of `JiraBaseIssue` as the result. This includes the
            item id and key. If an error occurs then  `APIControllerResponse.success == False` and
            `APIControllerResponse.error` indicates the error.
        """
        fields: dict[str, Any] = {}

        project_key = data.get('project_key')
        work_item_type_id = data.get('work_item_type_id')
        resolved_available_fields: set[str] = set()
        if available_fields is not None:
            resolved_available_fields = {str(field) for field in available_fields}

        if not resolved_available_fields and project_key and work_item_type_id:
            metadata_response = await self.get_work_item_create_metadata(
                project_key, work_item_type_id
            )
            if metadata_response.success and metadata_response.result:
                metadata_fields = metadata_response.result.get('fields', [])
                resolved_available_fields = {
                    field.get('key') for field in metadata_fields if field.get('key')
                }

        if assignee_account_id := data.get('assignee_account_id'):
            fields['assignee'] = {'id': assignee_account_id}

        if reporter_account_id := data.get('reporter_account_id'):
            if not resolved_available_fields or 'reporter' in resolved_available_fields:
                fields['reporter'] = {'id': reporter_account_id}

        if work_item_type_id := data.get('work_item_type_id'):
            fields['issuetype'] = {'id': work_item_type_id}

        if parent_key := data.get('parent_key'):
            fields['parent'] = {'key': parent_key}

        if project_key := data.get('project_key'):
            fields['project'] = {'key': project_key}

        if due_date := data.get('duedate'):
            fields['duedate'] = due_date

        if summary := data.get('summary'):
            fields['summary'] = summary

        if priority_id := data.get('priority'):
            fields['priority'] = {'id': priority_id}

        description = data.get('description')
        if isinstance(description, str) and description.strip():
            from gojeera.utils.markdown.adf_helpers import text_to_adf

            fields['description'] = text_to_adf(description)

        if not fields:
            return APIControllerResponse(
                success=False,
                error='The work item was not created because there are no details to create it.',
            )

        for field_key, field_value in dynamic_fields.items():
            if field_key == 'components':
                if isinstance(field_value, list):
                    if field_value and isinstance(field_value[0], str):
                        fields['components'] = [{'id': comp_id} for comp_id in field_value]
                    else:
                        fields['components'] = field_value
                else:
                    fields['components'] = [{'id': field_value}]
            else:
                fields[field_key] = field_value

        try:
            result: dict = await self.client.create_work_item(fields)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)

            error_message = exception_details.get('message', str(e))

            if 'cannot be set' in str(e).lower() or (
                get_nested(exception_details, 'extra', 'errors')
                and any(
                    'cannot be set' in str(err).lower()
                    for err in get_nested(exception_details, 'extra', 'errors', default={}).values()
                )
            ):
                error_message = (
                    f'{error_message}. Note: Some fields may not be available based on your '
                    'project configuration. Check your project screens and field configurations.'
                )

            self.logger.error(
                'An error occurred while trying to create an item',
                extra={
                    'error_message': str(e),
                    'assignee_account_id': data.get('assignee_account_id'),
                    'work_item_type_id': data.get('work_item_type_id'),
                    'parent_key': data.get('parent_key'),
                    'project_key': data.get('project_key'),
                    'duedate': data.get('duedate'),
                    'summary': data.get('summary'),
                    'priority': data.get('priority'),
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=error_message)
        return APIControllerResponse(
            result=JiraBaseWorkItem(id=str(result.get('id', '')), key=str(result.get('key', '')))
        )

    def add_attachment(self, work_item_key_or_id: str, filename: str) -> APIControllerResponse:
        """Adds a file attachment to a work item.

        Args:
            work_item_key_or_id: the case-sensitive key or id of a work item.
            filename: the name of the file to attach.

        Returns:
            An instance of `APIControllerResponse` with the details of the attachment in the `result key; `success=False`
            and the detail of the error if the file can not be attached.
        """
        if not filename:
            return APIControllerResponse(
                success=False, error='Missing required filename parameter.'
            )

        file_path = Path(filename)
        if not file_path.exists():
            self.logger.error(
                'Add attachment: the file provided does not exist', extra={'file_path': file_path}
            )
            return APIControllerResponse(success=False, error='The file provided does not exist.')

        if not file_path.is_file():
            self.logger.error(
                'Add attachment: the resource is not a file', extra={'file_path': file_path}
            )
            return APIControllerResponse(success=False, error='The path provided is not a file.')

        if (stats := file_path.stat()) and stats.st_size > ATTACHMENT_MAXIMUM_FILE_SIZE_IN_BYTES:
            self.logger.error(
                'Add attachment: file size exceeds the maximum allowed.',
                extra={
                    'file_path': file_path,
                    'size': stats.st_size,
                    'allowed': ATTACHMENT_MAXIMUM_FILE_SIZE_IN_BYTES,
                },
            )
            return APIControllerResponse(
                success=False, error='The file provided is larger than the maximum allowed size.'
            )

        _, name = os.path.split(filename)
        mime_type, _ = mimetypes.guess_type(filename)
        try:
            response: list[dict] = self.client.add_attachment_to_work_item(
                work_item_key_or_id, filename, name, mime_type
            )
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to attach files',
                extra={
                    'work_item_key_or_id': work_item_key_or_id,
                    'attachment_filename': filename,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))
        else:
            creator = WorkItemFactory.build_jira_user(response[0].get('author'))
            attachment = Attachment(
                id=str(response[0].get('id', '')),
                filename=str(response[0].get('filename', '')),
                size=int(response[0].get('size', 0)),
                mime_type=str(response[0].get('mimeType', '')),
                created=parse_jira_datetime(response[0].get('created')),
                author=creator,
            )
        return APIControllerResponse(result=attachment)

    async def delete_attachment(self, attachment_id: str) -> APIControllerResponse:
        """Deletes an attachment.

        Args:
            attachment_id: the id of the attachment to delete.

        Returns:
            An instance of `APIControllerResponse` with the result of the operation.
        """
        try:
            await self.client.delete_attachment(attachment_id)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to delete attachment',
                extra={
                    'attachment_id': attachment_id,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))
        return APIControllerResponse()

    async def get_attachment_content(self, attachment_id: str) -> APIControllerResponse:
        """Downloads the content of an attachment.

        Args:
            attachment_id: the ID of the attachment

        Returns:
            An instance of `APIControllerResponse` with the bytes representation of the attached file or, an error if
            the file can not be downloaded.
        """
        try:
            content: bytes = await self.client.get_attachment_content(attachment_id)
            return APIControllerResponse(result=content)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'An error occurred while trying to get the contents of an attachment',
                extra={
                    'error_message': str(e),
                    'attachment_id': attachment_id,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

    async def get_work_item_worklog(
        self,
        work_item_key_or_id: str,
        offset: int | None = None,
        limit: int | None = None,
    ) -> APIControllerResponse:
        """Retrieves the work log of a work item.

        Args:
            work_item_key_or_id: the case-sensitive key or id of a work item.
            offset: the index of the first item to return in a page of results (page offset).
            limit: the maximum number of items to return per page.

        Returns:
            An instance of `APIControllerResponse(success=True)` with the `JiraWorklog` entries;
            `APIControllerResponse(success=False)` if there is an error.
        """
        try:
            response: dict = await self.client.get_work_item_work_log(
                work_item_key_or_id, offset, limit
            )
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to to retrieve the worklog', extra=exception_details.get('extra')
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

        logs = [self._build_worklog(work_log) for work_log in response.get('worklogs', [])]

        return APIControllerResponse(
            result=PaginatedJiraWorklog(
                logs=logs,
                start_at=int(response.get('startAt', 0)),
                max_results=int(response.get('maxResults', 0)),
                total=int(response.get('total', 0)),
            )
        )

    async def add_work_item_worklog(
        self,
        work_item_key_or_id: str,
        started: datetime,
        time_spent: str,
        time_remaining: str | None = None,
        comment: str | None = None,
        current_remaining_estimate: str | None = None,
    ) -> APIControllerResponse:
        """Adds a worklog to an item.

        Args:
            work_item_key_or_id: the case-sensitive key or id of a work item.
            current_remaining_estimate: the work item's current remaining time estimate, as days (#d), hours
            (#h), or minutes (#m or #). For example, 2d.
            started: the datetime on which the worklog effort was started. Required when creating a worklog. Optional
            when updating a worklog.
            time_spent: the time spent working on the work item as days (#d), hours (#h), or minutes (#m or #). E.g. `2d 1h`
            time_remaining: the value to set as the work item's remaining time estimate, as days (#d), hours
            (#h), or minutes (#m or #). For example, 2d.
            comment: a comment about the worklog.

        Returns:
            An instance of `APIControllerResponse(success=True)` with the `JiraWorklog` entries;
            `APIControllerResponse(success=False)` if there is an error.
        """

        return await self._execute_result_api_operation(
            self.client.add_work_item_work_log(**self._worklog_request_kwargs(locals())),
            result_builder=self._build_worklog,
            error_message='Unable to add worklog',
            extra=self._worklog_log_context(
                time_spent=time_spent,
                time_remaining=time_remaining,
                current_remaining_estimate=current_remaining_estimate,
                started=started,
            ),
        )

    async def update_worklog(
        self,
        work_item_key_or_id: str,
        worklog_id: str,
        started: datetime | None = None,
        time_spent: str | None = None,
        time_remaining: str | None = None,
        comment: str | None = None,
        current_remaining_estimate: str | None = None,
    ) -> APIControllerResponse:
        """Updates a worklog for an work item.

        Args:
            work_item_key_or_id: the case-sensitive key or id of a work item.
            worklog_id: the ID of the worklog to update.
            started: the datetime on which the worklog effort was started. Optional when updating a worklog.
            time_spent: the time spent working on the work item as days (#d), hours (#h), or minutes (#m or #). E.g. `2d 1h`
            time_remaining: the value to set as the work item's remaining time estimate, as days (#d), hours
            (#h), or minutes (#m or #). For example, 2d.
            comment: a comment about the worklog.
            current_remaining_estimate: the work item's current remaining time estimate, as days (#d), hours
            (#h), or minutes (#m or #). For example, 2d.

        Returns:
            An instance of `APIControllerResponse(success=True)` with the updated `JiraWorklog` entry;
            `APIControllerResponse(success=False)` if there is an error.
        """

        return await self._execute_result_api_operation(
            self.client.update_work_log(
                worklog_id=worklog_id,
                **self._worklog_request_kwargs(locals()),
            ),
            result_builder=self._build_worklog,
            error_message='Unable to update worklog',
            extra=self._worklog_log_context(
                time_spent=time_spent,
                time_remaining=time_remaining,
                current_remaining_estimate=current_remaining_estimate,
                started=started,
                worklog_id=worklog_id,
            ),
        )

    async def remove_worklog(
        self, work_item_id_or_key: str, worklog_id: str
    ) -> APIControllerResponse:
        """Deletes a worklog from an work item.

        Args:
            work_item_id_or_key: the ID or key of the work item.
            worklog_id: the ID of the worklog.

        Returns:
            `APIControllerResponse(success=True)` if the operation was successful;
            `APIControllerResponse(success=False)` if there is an error.
        """
        return await self._execute_void_api_operation(
            self.client.delete_work_log(
                work_item_id_or_key=work_item_id_or_key,
                worklog_id=worklog_id,
            ),
            error_message='Unable to delete worklog',
            extra={'worklog_id': worklog_id},
        )

    async def get_fields(
        self,
        field_name: str | None = None,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Retrieves system and custom work item fields.

        Returns:
            `APIControllerResponse(success=True, result=fields)` if the operation was successful;
            `APIControllerResponse(success=False)` if there is an error.
        """
        if not _coalesced:
            response = await self._cached_or_refresh(
                ('fields',),
                lambda allow_stale: self.cache.get_fields(allow_stale=allow_stale),
                lambda: self.get_fields(_coalesced=True),
            )
            if field_name and isinstance(response.result, list):
                response.result = [
                    field
                    for field in response.result
                    if str(field.name).lower() == field_name.lower()
                ]
            return response

        async def get_paginated_fields() -> list[dict]:
            try:
                return await self.client.get_all_fields_paginated(max_results=100)
            except Exception:
                return []

        try:
            response, paginated_fields = await asyncio.gather(
                self.client.get_fields(),
                get_paginated_fields(),
            )
        except Exception as e:
            exception_details = self._extract_exception_details(e)
            self.logger.error(
                'Unable to fetch fields',
                extra=self._build_log_extra(exception_details=exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.message)

        descriptions_by_id: dict[str, str] = {}
        for field in paginated_fields:
            field_id = field.get('id')
            description = field.get('description')
            if field_id and description:
                descriptions_by_id[str(field_id)] = str(description)

        fields: list[JiraField] = []
        for field in response:
            field_id = field.get('id', '')
            fields.append(
                JiraField(
                    id=field_id,
                    key=field.get('key', ''),
                    name=str(field.get('name', '')),
                    description=descriptions_by_id.get(str(field_id)),
                    schema=field.get('schema', {}),
                )
            )
        await run_cache_io(lambda: self.cache.set_fields(fields))
        return APIControllerResponse(result=fields)

    async def get_label_suggestions(self, query: str = '') -> APIControllerResponse:
        """Get label suggestions from Jira.

        Args:
            query: Optional query string to filter label suggestions.

        Returns:
            An instance of `APIControllerResponse` with a list of label suggestions and `success = True`.
            If an error occurs then `success = False` and the error message in the `error` key.
        """
        try:
            response: Any | None = await self.client.get_label_suggestions(query=query)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to get label suggestions',
                extra={
                    'query': query,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

        if not response or not isinstance(response, dict):
            return APIControllerResponse(
                success=False, error='Invalid response from label suggestions API'
            )

        suggestions = response.get('suggestions', [])

        return APIControllerResponse(result=suggestions)

    async def get_sprints_for_project(
        self,
        project_key: str,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Get active and future sprints for a project with caching.

        Args:
            project_key: The project key

        Returns:
            An instance of `APIControllerResponse` with a list of JiraSprint models and `success = True`.
            If an error occurs then `success = False` and the error message in the `error` key.
        """
        if not _coalesced:
            return await self._cached_or_refresh(
                ('sprints', project_key.casefold()),
                lambda allow_stale: self.cache.get_sprints_for_project(
                    project_key,
                    allow_stale=allow_stale,
                ),
                lambda: self.get_sprints_for_project(project_key, _coalesced=True),
            )

        try:
            sprints_data = await self.client.get_sprints_for_project(
                project_key, states=['active', 'future']
            )

            sprints: list[JiraSprint] = []
            for sprint_data in sprints_data:
                try:
                    sprint_id = sprint_data.get('id')
                    sprint_name = sprint_data.get('name')
                    sprint_state = sprint_data.get('state')
                    sprint_board_id = sprint_data.get('boardId')

                    if not sprint_id or not sprint_name or not sprint_state:
                        self.logger.warning(
                            f'Skipping sprint with missing required fields: {sprint_data}'
                        )
                        continue

                    sprint = JiraSprint(
                        id=sprint_id,
                        name=sprint_name,
                        state=sprint_state,
                        boardId=sprint_board_id if sprint_board_id is not None else 0,
                        goal=sprint_data.get('goal'),
                        startDate=sprint_data.get('startDate'),
                        endDate=sprint_data.get('endDate'),
                        completeDate=sprint_data.get('completeDate'),
                    )
                    sprints.append(sprint)
                except Exception as e:
                    self.logger.warning(f'Failed to parse sprint: {e}')
                    continue

            await run_cache_io(
                lambda: self.cache.set_sprints_for_project(
                    project_key,
                    sprints,
                    ttl_seconds=None if sprints else 120,
                )
            )

            return APIControllerResponse(result=sprints)

        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                f'Failed to fetch sprints for project {project_key}: {exception_details.get("message")}',
                extra=self._build_log_extra({'project_key': project_key}, exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))
