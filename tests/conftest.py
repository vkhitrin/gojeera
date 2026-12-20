import copy
import json
from typing import Any

from httpx import Response
import pytest
import respx
from textual.widgets import Input, TextArea

from gojeera.app import JiraApp
from gojeera.internal.models.jira import (
    JiraField,
    JiraSprint,
    JiraUser,
    WorkItemStatus,
    WorkItemType,
)
from gojeera.internal.store.config import CONFIGURATION
from tests.support.config_test_helpers import build_test_configuration
from tests.support.jira_mocks import (
    build_comments_page,
    build_count_results,
    build_eng_project_setup_args,
    build_issue_response,
    build_project_metadata_args,
    build_remote_issue_link_identifies,
    build_search_results_page,
    build_standard_transitions,
    build_worklogs_fixture,
    build_worklogs_page,
    cache_fixture_projects,
    get_issue_by_key,
    get_search_results_payload,
    load_fixture,
    load_issue_fixtures,
    mock_add_comment_permissions_allowed,
    mock_agile_boards,
    mock_agile_endpoints_for_example_project,
    mock_agile_sprints,
    mock_approximate_count,
    mock_approximate_count_empty,
    mock_assignable_users,
    mock_assignable_users_single_project,
    mock_configuration_endpoint,
    mock_dynamic_approximate_count,
    mock_empty_transitions,
    mock_eng_create_work_item_setup,
    mock_eng_creation_project_setup,
    mock_eng_filtered_project_setup,
    mock_engineering_project_createmeta,
    mock_fields_endpoints,
    mock_graphql_project_repositories,
    mock_graphql_teams,
    mock_issue_creation,
    mock_issue_detail_bundle,
    mock_jql_search_with_flagged_state,
    mock_jql_validation,
    mock_myself,
    mock_project_endpoint,
    mock_project_issue_types_metadata,
    mock_search_empty,
    mock_search_results_agile_context,
    mock_search_results_base,
    mock_search_results_context,
    mock_search_results_eng_3_issue_versions,
    mock_search_results_issue_details,
    mock_search_results_project_fixture,
    mock_search_with_results,
    mock_server_info,
    mock_subtask_creation_metadata,
    mock_work_item_link_types,
    request_jql_with_flagged_response,
    setup_common_mocks,
)
from tests.support.snapshots import snap_compare

__all__ = ['snap_compare']


@pytest.fixture
def jira_app(mock_configuration, mock_jira_api_sync, mock_user_info) -> JiraApp:
    del mock_jira_api_sync
    return JiraApp(settings=mock_configuration, user_info=mock_user_info)


@pytest.fixture
def search_results_app(
    mock_configuration,
    mock_jira_api_with_search_results,
    mock_user_info,
) -> JiraApp:
    del mock_jira_api_with_search_results
    return JiraApp(settings=mock_configuration, user_info=mock_user_info)


@pytest.fixture(autouse=True)
def disable_input_cursor_blink(monkeypatch):
    """Disable Textual input cursor rendering to stabilize snapshots."""

    original_on_mount = Input._on_mount
    original_restart_blink = Input._restart_blink
    original_text_area_on_mount = TextArea._on_mount
    original_text_area_restart_blink = TextArea._restart_blink

    def patched_on_mount(self, event):
        original_on_mount(self, event)
        self.cursor_blink = False
        self._pause_blink(visible=False)

    def patched_restart_blink(self):
        if not self.cursor_blink:
            self._pause_blink(visible=False)
            return
        original_restart_blink(self)

    def patched_text_area_on_mount(self, event):
        original_text_area_on_mount(self, event)
        self.cursor_blink = False
        self._pause_blink(visible=False)

    def patched_text_area_restart_blink(self):
        if not self.cursor_blink:
            self._pause_blink(visible=False)
            return
        original_text_area_restart_blink(self)

    monkeypatch.setattr(Input, '_on_mount', patched_on_mount)
    monkeypatch.setattr(Input, '_restart_blink', patched_restart_blink)
    monkeypatch.setattr(TextArea, '_on_mount', patched_text_area_on_mount)
    monkeypatch.setattr(TextArea, '_restart_blink', patched_text_area_restart_blink)


@pytest.fixture(autouse=True)
def enable_color_snapshots(monkeypatch):
    """Ensure Textual apps are created with color support during tests."""

    monkeypatch.delenv('NO_COLOR', raising=False)


@pytest.fixture(autouse=True)
def isolate_gojeera_environment(monkeypatch, tmp_path):
    """Prevent host gojeera config from leaking into tests."""

    auth_profiles_file = tmp_path / 'auth_profiles.yaml'
    config_file = tmp_path / 'gojeera.yaml'
    auth_profiles_file.write_text('')
    config_file.write_text('')

    monkeypatch.setenv('GOJEERA_AUTH_PROFILES_FILE', str(auth_profiles_file))
    monkeypatch.setenv('GOJEERA_CONFIG_FILE', str(config_file))

    for env_name in (
        'GOJEERA_JIRA__AUTH_TYPE',
        'GOJEERA_JIRA__API_EMAIL',
        'GOJEERA_JIRA__API_BASE_URL',
        'GOJEERA_JIRA__API_TOKEN',
        'GOJEERA_JIRA__OAUTH2_ACCESS_TOKEN',
        'GOJEERA_JIRA__OAUTH2_REFRESH_TOKEN',
        'GOJEERA_JIRA__OAUTH2_CLIENT_SECRET',
        'GOJEERA_JIRA__CLOUD_ID',
        'GOJEERA_JIRA__OAUTH2_CLIENT_ID',
    ):
        monkeypatch.delenv(env_name, raising=False)


# NOTE: (vkhitrin) Clear the global application cache after each test
#       to prevent cross-test contamination.
@pytest.fixture
def application_cache(monkeypatch, tmp_path):
    import gojeera.internal.store.cache as cache_module

    if cache_module._global_cache is not None:
        cache_module._global_cache.close()
    monkeypatch.setattr(cache_module, '_global_cache', None)
    monkeypatch.setattr(cache_module.Path, 'home', lambda: tmp_path)
    test_cache = cache_module.get_cache()
    yield test_cache
    test_cache.close()


@pytest.fixture(autouse=True)
def clear_global_cache(application_cache):
    application_cache.clear()
    yield
    application_cache.clear()


@pytest.fixture(autouse=True)
def mock_configuration():
    config = build_test_configuration()
    token = CONFIGURATION.set(config)

    yield config

    CONFIGURATION.reset(token)


@pytest.fixture
def mock_configuration_with_sprints():
    """Configuration with sprint selection enabled for sprint-related tests."""
    config = build_test_configuration()
    token = CONFIGURATION.set(config)

    yield config

    CONFIGURATION.reset(token)


@pytest.fixture
def mock_jira_api_for_you(mock_jira_api_sync, mock_user_info, monkeypatch, request):
    from tests.support.for_you_test_helpers import FOR_YOU_ACCOUNT_ID, install_for_you_fixtures

    del mock_jira_api_sync
    assert mock_user_info.account_id == FOR_YOU_ACCOUNT_ID
    return install_for_you_fixtures(monkeypatch, getattr(request, 'param', 'populated'))


@pytest.fixture
def for_you_app(mock_configuration, mock_user_info, mock_jira_api_for_you, request):
    from tests.support.for_you_test_helpers import configure_for_you_test_app

    del mock_jira_api_for_you
    app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
    configure_for_you_test_app(app, getattr(request, 'param', 'textual-dark'))
    return app


@pytest.fixture
def mock_jira_graphql_project_repositories_payload():
    return load_fixture('jira_graphql_project_repositories.json')


@pytest.fixture
def mock_jira_repository_pull_requests_payload():
    return load_fixture('jira_repository_pull_requests.json')


@pytest.fixture
def mock_jira_graphql_project_repositories():
    return mock_graphql_project_repositories


@pytest.fixture
def mock_jira_graphql_teams():
    return mock_graphql_teams


@pytest.fixture
def mock_search_results_base_with_fields_args(
    mock_jira_server_info,
    mock_jira_search_with_results,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
    mock_jira_myself,
    mock_jira_fields,
    mock_jira_fields_search,
) -> dict[str, Any]:
    return {
        'mock_jira_server_info': mock_jira_server_info,
        'mock_jira_search_with_results': mock_jira_search_with_results,
        'mock_jira_engineering_agile_boards': mock_jira_engineering_agile_boards,
        'mock_jira_engineering_agile_sprints': mock_jira_engineering_agile_sprints,
        'mock_jira_myself': mock_jira_myself,
        'mock_jira_fields': mock_jira_fields,
        'mock_jira_fields_search': mock_jira_fields_search,
    }


@pytest.fixture
def mock_search_results_agile_context_args(
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_search_with_results,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
) -> dict[str, Any]:
    return {
        'mock_jira_server_info': mock_jira_server_info,
        'mock_jira_myself': mock_jira_myself,
        'mock_jira_search_with_results': mock_jira_search_with_results,
        'mock_jira_engineering_agile_boards': mock_jira_engineering_agile_boards,
        'mock_jira_engineering_agile_sprints': mock_jira_engineering_agile_sprints,
    }


@pytest.fixture
def mock_search_results_project_fixture_args(
    mock_transitions_data,
    mock_jira_projects,
    mock_project_issue_types,
    mock_jira_issue_types,
    mock_jira_statuses,
    mock_jira_users,
    mock_engineering_createmeta_fields,
    mock_jira_work_item_link_types,
    mock_search_results_base_with_fields_args,
) -> dict[str, Any]:
    return {
        **mock_search_results_base_with_fields_args,
        'mock_transitions_data': mock_transitions_data,
        **build_project_metadata_args(
            mock_jira_projects=mock_jira_projects,
            mock_project_issue_types=mock_project_issue_types,
            mock_jira_issue_types=mock_jira_issue_types,
            mock_jira_statuses=mock_jira_statuses,
            mock_jira_users=mock_jira_users,
            mock_engineering_createmeta_fields=mock_engineering_createmeta_fields,
        ),
        'mock_jira_work_item_link_types': mock_jira_work_item_link_types,
        'mock_search_results_base_with_fields_args': mock_search_results_base_with_fields_args,
    }


@pytest.fixture
def mock_support_common_mocks_args(
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_statuses,
    mock_jira_support_issue_types,
    mock_jira_support_statuses,
    mock_support_transitions_data,
    mock_support_createmeta_fields,
) -> dict[str, Any]:
    return {
        'mock_jira_server_info': mock_jira_server_info,
        'mock_jira_myself': mock_jira_myself,
        'mock_jira_projects': mock_jira_projects,
        'mock_jira_issue_types': mock_jira_issue_types,
        'mock_jira_statuses': mock_jira_statuses,
        'mock_jira_support_issue_types': mock_jira_support_issue_types,
        'mock_jira_support_statuses': mock_jira_support_statuses,
        'mock_support_transitions_data': mock_support_transitions_data,
        'mock_support_createmeta_fields': mock_support_createmeta_fields,
    }


@pytest.fixture
def mock_eng_creation_project_setup_args(
    mock_jira_projects,
    mock_project_issue_types,
    mock_jira_users,
    mock_engineering_createmeta_fields,
    mock_jira_work_item_link_types,
) -> dict[str, Any]:
    return build_eng_project_setup_args(
        mock_jira_projects=mock_jira_projects,
        issue_types_key='mock_project_issue_types',
        issue_types_value=mock_project_issue_types,
        mock_jira_users=mock_jira_users,
        mock_engineering_createmeta_fields=mock_engineering_createmeta_fields,
        mock_jira_work_item_link_types=mock_jira_work_item_link_types,
    )


@pytest.fixture
def mock_subtask_creation_metadata_args(
    mock_jira_users,
    mock_engineering_createmeta_fields,
    mock_jira_work_item_link_types,
    mock_jira_projects,
    mock_project_issue_types,
) -> dict[str, Any]:
    return {
        'mock_jira_users': mock_jira_users,
        'mock_engineering_createmeta_fields': mock_engineering_createmeta_fields,
        'mock_jira_work_item_link_types': mock_jira_work_item_link_types,
        'mock_jira_projects': mock_jira_projects,
        'mock_project_issue_types': mock_project_issue_types,
    }


@pytest.fixture
def mock_eng_filtered_project_setup_args(
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_users,
    mock_engineering_createmeta_fields,
    mock_jira_work_item_link_types,
) -> dict[str, Any]:
    return {
        **build_eng_project_setup_args(
            mock_jira_projects=mock_jira_projects,
            issue_types_key='mock_jira_issue_types',
            issue_types_value=mock_jira_issue_types,
            mock_jira_users=mock_jira_users,
            mock_engineering_createmeta_fields=mock_engineering_createmeta_fields,
            mock_jira_work_item_link_types=mock_jira_work_item_link_types,
        ),
        'issue_type_ids': {'10008', '10002'},
    }


@pytest.fixture
def work_item_adf_description(mock_jira_search_with_results):
    work_item = next(
        issue for issue in mock_jira_search_with_results['issues'] if issue['key'] == 'ENG-2'
    )
    return work_item['fields']['description']


@pytest.fixture
def work_item_markdown_description():
    """Comprehensive markdown description for testing Markdown to ADF conversion.

    This fixture contains the same content as work_item_adf_description,
    but in Markdown format (the inverse of the ADF fixture).
    """
    return """# GitHub Flavored Markdown (GFM) All-in-One Test

## 1. Alerts (Admonitions)

> [!NOTE]
> **Note:** Highlights information that users should take into account, even when skimming.

> [!TIP]
> **Tip:** Optional information to help a user be more successful.

> [!IMPORTANT]
> **Important:** Crucial information necessary for users to succeed.

> [!WARNING]
> **Warning:** Critical content demanding immediate user attention due to potential risks.

> [!CAUTION]
> **Caution:** Negative potential consequences of an action.

---

## 2. Text Formatting

**Bold Text** *Italic Text* ***Bold and Italic*** ~~Strikethrough~~ **Bold and ~~Strikethrough~~** `Inline Code`

---

## 3. Lists

### Checkboxes (Task List)

- [x] Completed task
- [ ] Incomplete task
- [ ] [Links in tasks works too](https://github.com)

### Nested Lists

1. First item
    - Unordered sub-item
    - Another sub-item
2. Second item
    1. Ordered sub-item A
    2. Ordered sub-item B

---

## 4. Code Blocks

### Syntax Highlighting (JavaScript)

```javascript
const greet = (name) => {
  console.log(`Hello, ${name}!`);
}
greet("GitHub");
```

### Syntax Highlighting (diff)

```diff
- const userStatus = "offline";
+ const userStatus = "online";
! const userStatus = "away"; // (Orange/Warning in some renderers)
# This is a comment/metadata line
```

## 5. Table

| Left Align | Center Align | Right Align |
|------------|--------------|-------------|
| Item 1     | Value        | $100        |
| Item 2     | Value        | $50         |
| Item 3     | Value        | $10         |

# Atlassian Document Format Test

## 1. User Mentions

@Test User /jira/people/123456:abcd1234-1234-1234-1234-abcdef123456

## 2. Date

[date]2026-01-28

## 3. Emojis

😀 🚀

## 4. Status

[status:n]TEST

## 5. Decisions

[decision:d]Test

---
"""


@pytest.fixture
def mock_jira_server_info():
    return load_fixture('jira_server_info.json')


@pytest.fixture
def mock_jira_myself():
    return load_fixture('jira_myself.json')


@pytest.fixture
def mock_jira_search_empty():
    return load_fixture('jira_search_empty.json')


@pytest.fixture
def mock_jira_work_items():
    return load_issue_fixtures('jira_work_items')


@pytest.fixture
def mock_jira_search_with_results(mock_jira_work_items):
    return {
        'issues': mock_jira_work_items['issues'],
        '_search_page': load_fixture('jira_search_with_results.json'),
    }


@pytest.fixture
def mock_jira_parent_candidates(mock_jira_work_items):
    eng_2 = next(issue for issue in mock_jira_work_items['issues'] if issue['key'] == 'ENG-2')
    return {
        'issues': [eng_2],
        '_search_page': load_fixture('jira_parent_candidates.json'),
    }


@pytest.fixture
def mock_jira_projects():
    return load_fixture('jira_projects.json')


@pytest.fixture
def mock_jira_software_project_releases():
    return load_fixture('jira_software_project_releases.json')


@pytest.fixture
def mock_jira_software_project_releases_empty():
    return load_fixture('jira_software_project_releases_empty.json')


@pytest.fixture
def mock_jira_issue_types():
    return load_fixture('jira_engineering_issue_types.json')


@pytest.fixture
def mock_jira_support_issue_types():
    return load_fixture('jira_support_issue_types.json')


@pytest.fixture
def mock_jira_statuses():
    return load_fixture('jira_engineering_statuses.json')


@pytest.fixture
def mock_jira_support_statuses():
    return load_fixture('jira_support_statuses.json')


@pytest.fixture
def mock_jira_users():
    return load_fixture('jira_users.json')


@pytest.fixture
def mock_jira_work_item_link_types():
    return load_fixture('jira_work_item_link_types.json')


@pytest.fixture
def mock_jira_configuration():
    return load_fixture('jira_configuration.json')


@pytest.fixture
def mock_jira_engineering_agile_boards():
    return load_fixture('jira_engineering_agile_boards.json')


@pytest.fixture
def mock_jira_engineering_agile_sprints():
    return load_fixture('jira_engineering_agile_sprints.json')


# Helper fixtures for common mock patterns
@pytest.fixture
def mock_transitions_data():
    return load_fixture('jira_engineering_transitions.json')


@pytest.fixture
def mock_support_transitions_data():
    return load_fixture('jira_support_transitions.json')


@pytest.fixture
def mock_project_issue_types():
    return load_fixture('jira_engineering_project_issue_types.json')


@pytest.fixture
def mock_support_createmeta_fields():
    return load_fixture('jira_support_createmeta_fields.json')


@pytest.fixture
def mock_engineering_createmeta_fields():
    return load_fixture('jira_engineering_createmeta_fields.json')


@pytest.fixture
def mock_jira_worklog_empty():
    return load_fixture('jira_worklog_empty.json')


@pytest.fixture
def mock_jira_priorities():
    return load_fixture('jira_priorities.json')


@pytest.fixture
def mock_jira_new_attachment():
    return load_fixture('jira_new_attachment.json')


@pytest.fixture
def mock_jira_new_worklog():
    return load_fixture('jira_new_worklog.json')


@pytest.fixture
def mock_jira_initial_comment():
    return load_fixture('jira_initial_comment.json')


@pytest.fixture
def mock_jira_new_comment():
    return load_fixture('jira_new_comment.json')


@pytest.fixture
def mock_jira_engineering_transitions():
    return load_fixture('jira_engineering_transitions.json')


@pytest.fixture
def mock_jira_fields():
    return load_fixture('jira_fields.json')


@pytest.fixture
def mock_jira_fields_search():
    return load_fixture('jira_fields_search.json')


@pytest.fixture
async def mock_jira_api_sync(
    application_cache,
    mock_configuration,
    mock_jira_search_empty,
    mock_jira_configuration,
    mock_jira_users,
    mock_support_common_mocks_args,
    mock_jira_projects,
    mock_project_issue_types,
    mock_jira_statuses,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
    mock_jira_fields,
):
    projects = cache_fixture_projects(application_cache, mock_configuration, mock_jira_projects)
    project_key = projects[0].key if projects else 'ENG'

    users = [
        JiraUser(
            account_id=str(user['accountId']),
            active=bool(user.get('active', True)),
            display_name=str(user.get('displayName', '')),
            email=user.get('emailAddress'),
        )
        for user in mock_jira_users
    ]
    application_cache.set_project_users(project_key, users)

    work_item_types = [
        WorkItemType(
            id=str(item['id']),
            name=str(item['name']),
            subtask=bool(item.get('subtask', False)),
            hierarchy_level=item.get('hierarchyLevel'),
        )
        for item in mock_project_issue_types
    ]
    application_cache.set_project_work_item_types(project_key, work_item_types)
    application_cache.set_work_item_types(work_item_types)

    statuses = [
        WorkItemStatus(
            id=str(status['id']),
            name=str(status['name']),
            description=status.get('description'),
            status_category_color=(status.get('statusCategory') or {}).get('colorName'),
        )
        for status in mock_jira_statuses
    ]
    application_cache.set_statuses(statuses)
    application_cache.set_project_statuses(
        project_key,
        {
            work_item_types[0].id if work_item_types else 'default': {
                'work_item_type_name': work_item_types[0].name if work_item_types else 'Default',
                'work_item_type_statuses': statuses,
            }
        },
    )

    application_cache.set_boards_for_project(
        project_key, mock_jira_engineering_agile_boards.get('values', [])
    )
    application_cache.set_sprints_for_project(
        project_key,
        [
            JiraSprint(
                id=int(sprint['id']),
                name=str(sprint['name']),
                state=str(sprint['state']),
                boardId=int(sprint.get('boardId') or sprint.get('originBoardId') or 0),
                goal=sprint.get('goal'),
                startDate=sprint.get('startDate'),
                endDate=sprint.get('endDate'),
                completeDate=sprint.get('completeDate'),
            )
            for sprint in mock_jira_engineering_agile_sprints.get('values', [])
        ],
    )
    application_cache.set_fields(
        [
            JiraField(
                id=str(field['id']),
                key=str(field.get('key', field['id'])),
                name=str(field.get('name', field['id'])),
                schema=field.get('schema', {}),
                description=field.get('description'),
            )
            for field in mock_jira_fields
        ]
    )

    async with respx.mock:
        setup_common_mocks(**mock_support_common_mocks_args)
        mock_graphql_teams()
        mock_search_empty(mock_jira_search_empty)
        mock_approximate_count_empty()
        mock_configuration_endpoint(mock_jira_configuration)

        mock_assignable_users(mock_jira_users)

        yield


@pytest.fixture
async def mock_jira_api_with_attachment_upload(
    mock_jira_search_with_results,
    mock_jira_new_attachment,
    mock_search_results_project_fixture_args,
    mock_support_common_mocks_args,
):
    async with respx.mock:
        setup_common_mocks(**mock_support_common_mocks_args)

        eng_3_issue = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-3')
        updated_eng_3_issue = copy.deepcopy(eng_3_issue)
        updated_eng_3_issue['fields']['attachment'].append(mock_jira_new_attachment)
        mock_search_results_eng_3_issue_versions(
            mock_search_results_project_fixture_args,
            eng_3_issue,
            updated_eng_3_issue,
        )
        respx.post('https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/attachments').mock(
            return_value=Response(200, json=[mock_jira_new_attachment])
        )

        yield


@pytest.fixture
async def mock_jira_api_with_saved_work_item_field_update(
    mock_jira_search_with_results,
    mock_jira_priorities,
    mock_search_results_project_fixture_args,
):
    async with respx.mock:
        initial_issue = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-3')
        updated_issue = copy.deepcopy(initial_issue)

        updated_priority = next(
            priority for priority in mock_jira_priorities if priority.get('id') == '2'
        )
        updated_issue['fields']['priority'] = updated_priority

        mock_search_results_eng_3_issue_versions(
            mock_search_results_project_fixture_args,
            initial_issue,
            updated_issue,
        )

        respx.put(
            url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-3\?returnIssue=true$'
        ).mock(return_value=Response(200, json=updated_issue))

        yield


@pytest.fixture
async def mock_jira_api_with_unflagged_work_item_update(
    mock_jira_search_with_results,
    mock_jira_fields_search,
    mock_search_results_project_fixture_args,
):
    async with respx.mock:
        flagged_issue = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-5')
        unflagged_issue = copy.deepcopy(flagged_issue)

        mock_search_results_base(
            **mock_search_results_project_fixture_args['mock_search_results_base_with_fields_args']
        )
        mock_search_results_issue_details(
            mock_search_results_project_fixture_args['mock_jira_search_with_results'],
            mock_search_results_project_fixture_args['mock_transitions_data'],
            overrides={
                'ENG-5': {
                    'issue_side_effect': [
                        Response(200, json=flagged_issue),
                        Response(200, json=unflagged_issue),
                    ]
                },
            },
        )
        mock_project_issue_types_metadata(
            build_project_metadata_args(
                mock_jira_projects=mock_search_results_project_fixture_args['mock_jira_projects'],
                mock_project_issue_types=mock_search_results_project_fixture_args[
                    'mock_project_issue_types'
                ],
                mock_jira_issue_types=mock_search_results_project_fixture_args[
                    'mock_jira_issue_types'
                ],
                mock_jira_statuses=mock_search_results_project_fixture_args['mock_jira_statuses'],
                mock_jira_users=mock_search_results_project_fixture_args['mock_jira_users'],
                mock_engineering_createmeta_fields=mock_search_results_project_fixture_args[
                    'mock_engineering_createmeta_fields'
                ],
            )
        )
        mock_work_item_link_types(
            mock_search_results_project_fixture_args['mock_jira_work_item_link_types']
        )

        flagged_field = {
            'id': 'customfield_10114',
            'key': 'customfield_10114',
            'name': 'Flagged',
            'schema': {
                'type': 'array',
                'items': 'option',
            },
        }
        respx.get('https://example.atlassian.acme.net/rest/api/3/field').mock(
            return_value=Response(200, json=[flagged_field])
        )
        respx.get('https://example.atlassian.acme.net/rest/api/3/field/search').mock(
            return_value=Response(200, json=mock_jira_fields_search)
        )
        respx.put(
            url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-5\?returnIssue=true$'
        ).mock(return_value=Response(200, json=unflagged_issue))

        yield


@pytest.fixture
async def mock_jira_api_with_added_work_item_watcher(
    mock_jira_search_with_results,
    mock_search_results_project_fixture_args,
):
    async with respx.mock:
        unwatched_issue = copy.deepcopy(
            get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-3')
        )
        unwatched_issue['fields']['watches'] = {
            'self': 'https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/watchers',
            'watchCount': 1,
            'isWatching': False,
        }

        mock_search_results_project_fixture(
            mock_search_results_project_fixture_args,
            eng_3_override={'issue_response': unwatched_issue},
        )
        respx.post('https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/watchers').mock(
            return_value=Response(204)
        )

        yield


@pytest.fixture
async def mock_jira_api_with_issue_link_deletion(
    mock_jira_server_info,
    mock_jira_search_with_results,
    mock_jira_projects,
    mock_jira_users,
    mock_jira_work_item_link_types,
    mock_jira_issue_types,
    mock_jira_statuses,
    mock_project_issue_types,
    mock_engineering_createmeta_fields,
    mock_jira_priorities,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
):
    async with respx.mock:
        mock_server_info(mock_jira_server_info)
        mock_search_with_results(mock_jira_search_with_results)
        mock_approximate_count(len(mock_jira_search_with_results.get('issues', [])))
        mock_agile_endpoints_for_example_project(
            mock_jira_engineering_agile_boards, mock_jira_engineering_agile_sprints
        )

        # Mock projects endpoint
        respx.get('https://example.atlassian.acme.net/rest/api/3/project').mock(
            return_value=Response(200, json=mock_jira_projects)
        )

        # Mock users endpoint
        respx.get('https://example.atlassian.acme.net/rest/api/3/users').mock(
            return_value=Response(200, json=mock_jira_users)
        )

        # Mock work item link types endpoint
        respx.get('https://example.atlassian.acme.net/rest/api/3/issueLinkType').mock(
            return_value=Response(200, json=mock_jira_work_item_link_types)
        )

        # Mock DELETE issue link endpoint (returns 204 No Content)
        respx.delete('https://example.atlassian.acme.net/rest/api/3/issueLink/10001').mock(
            return_value=Response(204)
        )

        initial_work_item = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-3')
        updated_work_item = copy.deepcopy(initial_work_item)

        updated_work_item['fields']['issuelinks'] = [
            link for link in updated_work_item['fields']['issuelinks'] if link['id'] != '10001'
        ]

        # Mock GET /issue/ENG-3 with side_effect for state changes
        respx.get(
            url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-3(?:\?|$)'
        ).mock(
            side_effect=[
                Response(200, json=initial_work_item),  # Initial state: 2 links
                Response(200, json=updated_work_item),  # After deletion: 1 link
            ]
        )

        eng_2_issue = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-2')

        # Mock GET work item endpoint for ENG-2 (related work item)
        respx.get(
            url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-2(?:\?|$)'
        ).mock(return_value=Response(200, json=eng_2_issue))

        # Mock other required endpoints
        remote_links_19539 = initial_work_item.get('fields', {}).get('remotelink', [])
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/remotelink').mock(
            return_value=Response(200, json=remote_links_19539)
        )

        eng_3_comments = initial_work_item.get('fields', {}).get('comment', {}).get('comments', [])
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/comment').mock(
            return_value=Response(200, json=build_comments_page('ENG-3', eng_3_comments))
        )

        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/worklog').mock(
            return_value=Response(200, json=build_worklogs_page([]))
        )

        # Mock transitions endpoint for ENG-3
        mock_empty_transitions('ENG-3')

        # Extract remote links for ENG-2
        remote_links_19540 = eng_2_issue.get('fields', {}).get('remotelink', [])
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-2/remotelink').mock(
            return_value=Response(200, json=remote_links_19540)
        )

        eng_2_comments = eng_2_issue.get('fields', {}).get('comment', {}).get('comments', [])
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-2/comment').mock(
            return_value=Response(200, json=build_comments_page('ENG-2', eng_2_comments))
        )

        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-2').mock(
            return_value=Response(200, json=eng_2_issue)
        )

        # Mock priority endpoint
        respx.get('https://example.atlassian.acme.net/rest/api/3/priority').mock(
            return_value=Response(200, json=mock_jira_priorities)
        )

        # Mock issue types endpoint for project
        respx.get('https://example.atlassian.acme.net/rest/api/3/project/ENG/statuses').mock(
            return_value=Response(
                200,
                json=[
                    {
                        'id': '10001',
                        'name': 'Task',
                        'self': 'https://example.atlassian.acme.net/rest/api/3/issuetype/10001',
                        'subtask': False,
                        'statuses': [],
                    },
                    {
                        'id': '10002',
                        'name': 'Sub-task',
                        'self': 'https://example.atlassian.acme.net/rest/api/3/issuetype/10002',
                        'subtask': True,
                        'statuses': [],
                    },
                ],
            )
        )

        respx.get(
            'https://example.atlassian.acme.net/rest/api/3/issuetype/project?projectId=10000'
        ).mock(
            return_value=Response(
                200,
                json=mock_project_issue_types,
            )
        )

        respx.get('https://example.atlassian.acme.net/rest/api/3/issuetype').mock(
            return_value=Response(200, json=mock_jira_issue_types)
        )
        respx.get('https://example.atlassian.acme.net/rest/api/3/status').mock(
            return_value=Response(200, json=mock_jira_statuses)
        )

        # Mock assignable users endpoint
        mock_assignable_users_single_project(mock_jira_users)
        mock_assignable_users(mock_jira_users)

        # Mock create metadata endpoint
        mock_engineering_project_createmeta(mock_engineering_createmeta_fields)

        # Mock JQL validation endpoint
        mock_jql_validation()

        yield


@pytest.fixture
async def mock_jira_api_with_attachment_deletion(
    mock_jira_search_with_results,
    mock_search_results_project_fixture_args,
):
    async with respx.mock:
        eng_3_issue = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-3')
        updated_eng_3_issue = copy.deepcopy(eng_3_issue)
        updated_eng_3_issue['fields']['attachment'] = []
        mock_search_results_eng_3_issue_versions(
            mock_search_results_project_fixture_args,
            eng_3_issue,
            updated_eng_3_issue,
        )
        respx.delete('https://example.atlassian.acme.net/rest/api/3/attachment/66811').mock(
            return_value=Response(204)
        )

        yield


@pytest.fixture
async def mock_jira_api_with_web_link_deletion(
    mock_jira_search_with_results,
    mock_search_results_project_fixture_args,
):
    async with respx.mock:
        eng_3_issue = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-3')
        initial_remote_links = copy.deepcopy(eng_3_issue.get('fields', {}).get('remotelink', []))
        updated_remote_links = [link for link in initial_remote_links if link['id'] != 10050]
        mock_search_results_project_fixture(
            mock_search_results_project_fixture_args,
            eng_3_override={
                'remote_links_side_effect': [
                    Response(200, json=initial_remote_links),
                    Response(200, json=updated_remote_links),
                ]
            },
        )
        respx.delete(
            'https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/remotelink/10050'
        ).mock(return_value=Response(204))

        yield


@pytest.fixture
async def mock_jira_api_with_comment_deletion(
    mock_jira_search_with_results,
    mock_search_results_project_fixture_args,
):
    async with respx.mock:
        # Mock DELETE comment endpoint
        respx.delete(
            'https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/comment/231668'
        ).mock(return_value=Response(204))

        eng_3_issue = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-3')
        comments_list = eng_3_issue.get('fields', {}).get('comment', {}).get('comments', [])
        mock_search_results_project_fixture(
            mock_search_results_project_fixture_args,
            eng_3_override={
                'comments_side_effect': [
                    Response(200, json=build_comments_page('ENG-3', comments_list)),
                    Response(200, json=build_comments_page('ENG-3', [])),
                    Response(200, json=build_comments_page('ENG-3', [])),
                ]
            },
        )

        yield


@pytest.fixture
async def mock_jira_api_with_worklog_deletion(
    mock_jira_worklog,
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_search_with_results,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
    mock_jira_projects,
    mock_jira_users,
    mock_jira_work_item_link_types,
    mock_transitions_data,
    mock_project_issue_types,
    mock_engineering_createmeta_fields,
    mock_eng_creation_project_setup_args,
):
    async with respx.mock:
        mock_search_results_base(
            mock_jira_server_info,
            mock_jira_search_with_results,
            mock_jira_engineering_agile_boards,
            mock_jira_engineering_agile_sprints,
            mock_jira_myself=mock_jira_myself,
        )

        # Mock DELETE worklog endpoint
        respx.delete(
            'https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/worklog/10001'
        ).mock(return_value=Response(204))

        # Initial state has 2 worklogs (from fixture)
        initial_worklogs = copy.deepcopy(mock_jira_worklog)

        # Updated state: 1 worklog (remove the first one with ID 10001)
        updated_worklogs = copy.deepcopy(mock_jira_worklog)
        updated_worklogs['worklogs'] = [
            w for w in updated_worklogs['worklogs'] if w['id'] != '10001'
        ]
        updated_worklogs['total'] = len(updated_worklogs['worklogs'])

        mock_search_results_issue_details(
            mock_jira_search_with_results,
            mock_transitions_data,
            overrides={
                'ENG-3': {
                    'worklogs_side_effect': [
                        Response(200, json=initial_worklogs),
                        Response(200, json=updated_worklogs),
                    ]
                }
            },
        )
        mock_eng_creation_project_setup(**mock_eng_creation_project_setup_args)

        yield


@pytest.fixture
async def mock_jira_api_with_worklog_creation(
    mock_jira_worklog,
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_search_with_results,
    mock_jira_new_worklog,
    mock_eng_creation_project_setup_args,
):
    async with respx.mock:
        mock_search_results_context(
            mock_jira_server_info,
            mock_jira_myself,
            mock_jira_search_with_results,
        )

        # Create updated worklog response with new worklog
        # Initial state has 2 worklogs (from fixture)
        initial_worklogs = mock_jira_worklog.copy()

        new_worklog = mock_jira_new_worklog

        updated_worklogs = {
            'maxResults': 20,
            'startAt': 0,
            'total': 3,
            'worklogs': initial_worklogs['worklogs'] + [new_worklog],
        }

        # Mock GET worklogs endpoint with side_effect for multiple calls
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/worklog').mock(
            side_effect=[
                Response(200, json=initial_worklogs),
                Response(200, json=updated_worklogs),
            ]
        )

        # Mock POST worklog endpoint
        respx.post('https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/worklog').mock(
            return_value=Response(201, json=new_worklog)
        )

        # Mock all issues in the search results with basic data
        for issue in mock_jira_search_with_results.get('issues', []):
            issue_key = issue['key']
            respx.get(
                url__regex=rf'https://example\.atlassian\.acme\.net/rest/api/3/issue/{issue_key}(?:\?.*)?$'
            ).mock(return_value=Response(200, json=issue))

            # Mock transitions endpoint for each issue
            if issue_key != 'ENG-3':
                respx.get(
                    f'https://example.atlassian.acme.net/rest/api/3/issue/{issue_key}/transitions'
                ).mock(
                    return_value=Response(
                        200,
                        json=build_standard_transitions(
                            todo_description='Work that needs to be done'
                        ),
                    )
                )

        mock_eng_creation_project_setup(**mock_eng_creation_project_setup_args)

        yield


@pytest.fixture
async def mock_jira_api_with_search_results(
    application_cache,
    mock_configuration,
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_search_with_results,
    mock_jira_parent_candidates,
    mock_jira_projects,
    mock_jira_users,
    mock_jira_work_item_link_types,
    mock_jira_engineering_transitions,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
    mock_jira_fields,
    mock_jira_fields_search,
    mock_project_issue_types,
    mock_engineering_createmeta_fields,
    mock_subtask_creation_metadata_args,
    mock_jira_graphql_project_repositories,
):
    cache_fixture_projects(application_cache, mock_configuration, mock_jira_projects)

    async with respx.mock:
        mock_server_info(mock_jira_server_info)
        mock_myself(mock_jira_myself)
        mock_add_comment_permissions_allowed()
        mock_fields_endpoints(mock_jira_fields, mock_jira_fields_search)
        mock_jira_graphql_project_repositories()

        # Mock Agile API endpoints for sprints (needed since sprint setup runs unconditionally
        # when enable_sprint_selection=True)
        mock_agile_boards(mock_jira_engineering_agile_boards, project_key='ENG')
        mock_agile_sprints(mock_jira_engineering_agile_sprints, board_id=1)
        mock_agile_sprints(mock_jira_engineering_agile_sprints, board_id=2)

        subtasks_by_parent: dict[str, list[dict]] = {}
        for issue in mock_jira_search_with_results['issues']:
            parent_key = (issue.get('fields', {}).get('parent') or {}).get('key')
            if parent_key:
                subtasks_by_parent.setdefault(parent_key, []).append(issue)

        def response_for_jql(jql: str) -> Response:
            if jql.startswith('parent='):
                parent_key = jql.removeprefix('parent=').strip()
                subtasks_for_jql = subtasks_by_parent.get(parent_key, [])
                return Response(200, json=build_search_results_page(subtasks_for_jql))

            if 'issuetype in (10000)' in jql and 'key != ENG-3' in jql:
                return Response(200, json=get_search_results_payload(mock_jira_parent_candidates))

            return Response(200, json=get_search_results_payload(mock_jira_search_with_results))

        mock_jql_search_with_flagged_state(
            mock_jira_search_with_results.get('issues', []), response_for_jql
        )

        # Mock approximate count with custom handler
        def count_for_jql(jql: str) -> int | None:
            if jql.startswith('parent='):
                parent_key = jql.removeprefix('parent=').strip()
                subtasks_for_jql = subtasks_by_parent.get(parent_key, [])
                return len(subtasks_for_jql)
            return None

        mock_dynamic_approximate_count(
            default_count=len(mock_jira_search_with_results.get('issues', [])),
            count_for_jql=count_for_jql,
        )

        mock_search_results_issue_details(
            mock_jira_search_with_results,
            mock_jira_engineering_transitions,
        )

        eng_2 = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-2')
        eng_9 = copy.deepcopy(eng_2)
        eng_9['id'] = '94279'
        eng_9['key'] = 'ENG-9'
        eng_9['self'] = 'https://example.atlassian.acme.net/rest/api/3/issue/94279'
        eng_9['fields']['summary'] = 'Second parent epic for parent picker tests'
        respx.get(
            url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-9(?:\?.*)?$'
        ).mock(return_value=Response(200, json=eng_9))

        mock_subtask_creation_metadata(**mock_subtask_creation_metadata_args)

        yield


@pytest.fixture
def mock_user_info(mock_jira_myself):
    from gojeera.internal.models.jira import JiraMyselfInfo

    return JiraMyselfInfo(
        account_type=mock_jira_myself['accountType'],
        account_id=mock_jira_myself['accountId'],
        active=mock_jira_myself['active'],
        display_name=mock_jira_myself['displayName'],
        email=mock_jira_myself.get('emailAddress'),
    )


@pytest.fixture
def mock_jira_worklog():
    return build_worklogs_fixture()


@pytest.fixture
async def mock_jira_api_with_create_work_item(
    mock_jira_server_info,
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_statuses,
    mock_engineering_createmeta_fields,
    mock_jira_myself,
    mock_jira_search_with_results,
    mock_jira_users,
    mock_jira_engineering_transitions,
    mock_jira_fields,
    mock_jira_fields_search,
):
    async with respx.mock:
        mock_eng_create_work_item_setup(
            mock_jira_server_info=mock_jira_server_info,
            mock_jira_myself=mock_jira_myself,
            mock_jira_projects=mock_jira_projects,
            mock_jira_issue_types=mock_jira_issue_types,
            mock_jira_statuses=mock_jira_statuses,
            mock_jira_users=mock_jira_users,
            mock_engineering_createmeta_fields=mock_engineering_createmeta_fields,
        )
        mock_fields_endpoints(mock_jira_fields, mock_jira_fields_search)
        mock_graphql_teams()
        respx.get(
            'https://example.atlassian.acme.net/rest/agile/1.0/board',
            params={'projectKeyOrId': 'ENG', 'type': 'scrum', 'startAt': 0, 'maxResults': 50},
        ).mock(
            return_value=Response(
                200, json={'isLast': True, 'maxResults': 50, 'startAt': 0, 'values': []}
            )
        )
        respx.get(
            'https://example.atlassian.acme.net/rest/agile/1.0/board',
            params={'type': 'scrum', 'startAt': 0, 'maxResults': 50},
        ).mock(
            return_value=Response(
                200, json={'isLast': True, 'maxResults': 50, 'startAt': 0, 'values': []}
            )
        )

        # Mock search for ENG-8 (newly created work item)
        # Use the full work item fixture so follow-up edit flows have editmeta available.
        created_work_item = load_fixture('jira_work_items/ENG-8.json')
        mock_issue_detail_bundle(
            created_work_item,
            mock_jira_engineering_transitions,
        )

        # Mock approximate count endpoint
        mock_approximate_count_empty()

        # Mock POST /issue endpoint (create work item)
        mock_issue_creation('10000', 'ENG-8')

        yield


"""Fixture for clone work item tests - to be added to conftest.py"""

# Add this fixture to conftest.py after mock_jira_api_with_create_work_item


@pytest.fixture
async def mock_jira_api_with_clone_work_item(
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_search_with_results,
    mock_jira_users,
    mock_support_common_mocks_args,
):
    async with respx.mock:
        setup_common_mocks(**mock_support_common_mocks_args)
        mock_assignable_users(mock_jira_users)
        mock_project_endpoint('ENG', mock_jira_projects, mock_jira_issue_types)

        original_work_item = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-3')
        cloned_work_item = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-8')

        original_work_item['fields']['description'] = {
            'type': 'doc',
            'version': 1,
            'content': [
                {
                    'type': 'paragraph',
                    'content': [{'type': 'text', 'text': 'Original description'}],
                }
            ],
        }
        cloned_work_item['fields']['summary'] = (
            'CLONE - Update documentation for merge approval process'
        )
        cloned_work_item['fields']['description'] = original_work_item['fields']['description']

        # Mock GET for original work item ENG-3 (for clone operation)
        respx.get(
            url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-3.*'
        ).mock(return_value=Response(200, json=original_work_item))

        cloned_work_item['key'] = 'ENG-9'
        cloned_work_item['self'] = 'https://example.atlassian.acme.net/rest/api/3/issue/10002'

        # Mock search for ENG-9 (cloned work item with correct summary)
        respx.get(
            url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-9.*'
        ).mock(return_value=Response(200, json=cloned_work_item))

        def clone_search_handler(request):
            raw_jql, flagged_response = request_jql_with_flagged_response(
                request,
                mock_jira_search_with_results.get('issues', []) + [cloned_work_item],
            )
            if flagged_response:
                return flagged_response

            jql = raw_jql.strip().lower()

            if 'key = eng-9' in jql or 'key=eng-9' in jql:
                return Response(200, json=build_search_results_page([cloned_work_item]))

            return Response(200, json=load_fixture('jira_search_empty.json'))

        respx.post('https://example.atlassian.acme.net/rest/api/3/search/jql').mock(
            side_effect=clone_search_handler
        )

        def clone_count_handler(request):
            body = json.loads(request.content)
            jql = str(body.get('jql', '')).strip().lower()
            if 'key = eng-9' in jql or 'key=eng-9' in jql:
                return Response(200, json=build_count_results(1))
            return Response(200, json=build_count_results(0))

        respx.post('https://example.atlassian.acme.net/rest/api/3/search/approximate-count').mock(
            side_effect=clone_count_handler
        )

        # Mock POST /issue endpoint (create cloned work item)
        mock_issue_creation('10002', 'ENG-9')

        yield


@pytest.fixture
async def mock_jira_api_with_related_work_item_link(
    mock_jira_work_item_link_types,
    mock_jira_engineering_transitions,
    mock_search_results_agile_context_args,
    mock_eng_filtered_project_setup_args,
):
    async with respx.mock:
        mock_search_results_agile_context(**mock_search_results_agile_context_args)
        mock_add_comment_permissions_allowed()
        search_results = mock_search_results_agile_context_args['mock_jira_search_with_results']

        # Mock the post-link refresh that requests only the updated issuelinks field.
        # Initial work-item loads also include issuelinks in a larger field list, so
        # this route must match the exact single-field query.
        eng_3_with_new_link = get_issue_by_key(search_results['issues'], 'ENG-3')
        eng_8_issue = get_issue_by_key(search_results['issues'], 'ENG-8')
        blocks_type = copy.deepcopy(mock_jira_work_item_link_types['issueLinkTypes'][0])
        eng_3_with_new_link['fields']['issuelinks'].append(
            {
                'id': '10003',
                'type': blocks_type,
                'outwardIssue': {
                    'id': eng_8_issue['id'],
                    'key': eng_8_issue['key'],
                    'self': eng_8_issue['self'],
                    'fields': {
                        'summary': copy.deepcopy(eng_8_issue['fields']['summary']),
                        'status': copy.deepcopy(eng_8_issue['fields']['status']),
                        'priority': copy.deepcopy(eng_8_issue['fields']['priority']),
                        'issuetype': copy.deepcopy(eng_8_issue['fields']['issuetype']),
                        'assignee': copy.deepcopy(eng_8_issue['fields']['assignee']),
                    },
                },
                'self': 'https://example.atlassian.acme.net/rest/api/3/issueLink/10003',
            }
        )
        respx.get(
            url__regex=(
                r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-3\?'
                r'(?:expand=editmeta&fields=issuelinks|fields=issuelinks&expand=editmeta)$'
            )
        ).mock(
            return_value=Response(
                200,
                json=build_issue_response(eng_3_with_new_link, ['issuelinks']),
            )
        )

        mock_search_results_issue_details(
            search_results,
            mock_jira_engineering_transitions,
        )

        mock_eng_filtered_project_setup(**mock_eng_filtered_project_setup_args)

        # Mock work item link creation endpoint
        # This endpoint returns nothing (201 Created with empty body)
        respx.post('https://example.atlassian.acme.net/rest/api/3/issueLink').mock(
            return_value=Response(201)
        )

        # Mock the newly linked work item details (used by follow-up refresh flows)
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-8').mock(
            return_value=Response(
                200,
                json=build_issue_response(eng_8_issue),
            )
        )
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-8/remotelink').mock(
            return_value=Response(200, json=[])
        )

        yield


@pytest.fixture
async def mock_jira_api_with_web_link_creation(
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_search_with_results,
    mock_jira_projects,
    mock_jira_users,
    mock_jira_issue_types,
    mock_jira_work_item_link_types,
    mock_jira_engineering_transitions,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
    mock_engineering_createmeta_fields,
    mock_jira_fields,
    mock_jira_fields_search,
    mock_search_results_base_with_fields_args,
    mock_eng_filtered_project_setup_args,
):
    async with respx.mock:
        mock_search_results_base(**mock_search_results_base_with_fields_args)

        # Mock GET remote links endpoint for ENG-3
        # Use side_effect to return different values on first and subsequent calls:
        # - First call (initial load): 6 links (from fixture)
        # - Second call (after creation): 7 links (6 + 1 new)

        # Get the remote links from the fixture for ENG-3
        example_issue = next(
            (
                issue
                for issue in mock_jira_search_with_results.get('issues', [])
                if issue['key'] == 'ENG-3'
            ),
            None,
        )

        if example_issue:
            import copy

            # Data for initial state (6 links from fixture)
            initial_links = copy.deepcopy(example_issue.get('fields', {}).get('remotelink', []))

            # Find the next available ID for the new link
            existing_ids = [link.get('id', 0) for link in initial_links]
            next_id = max(existing_ids) + 1 if existing_ids else 10056

            # Data for updated state (7 links = 6 from fixture + 1 new)
            updated_links = initial_links + [
                {
                    'id': next_id,
                    'self': f'https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/remotelink/{next_id}',
                    'object': {
                        'url': 'https://docs.example.com/api',
                        'title': 'API Documentation',
                    },
                },
            ]

        mock_search_results_issue_details(
            mock_jira_search_with_results,
            mock_jira_engineering_transitions,
            overrides={
                'ENG-3': {
                    'remote_links_side_effect': [
                        Response(200, json=initial_links),
                        Response(200, json=updated_links),
                    ]
                }
            },
        )

        mock_eng_filtered_project_setup(**mock_eng_filtered_project_setup_args)

        # Mock web link creation endpoint
        respx.post('https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/remotelink').mock(
            return_value=Response(200, json=build_remote_issue_link_identifies('ENG-3', '10051'))
        )

        yield


@pytest.fixture
async def mock_jira_api_with_comment_creation(
    mock_jira_initial_comment,
    mock_jira_new_comment,
    mock_search_results_agile_context_args,
    mock_eng_creation_project_setup_args,
):
    async with respx.mock:
        mock_search_results_agile_context(**mock_search_results_agile_context_args)
        mock_add_comment_permissions_allowed()
        search_results = mock_search_results_agile_context_args['mock_jira_search_with_results']

        # TODO: (vkhitrin) revisit this comment.
        # Mock GET comments endpoint for ENG-3
        # This mock must be registered BEFORE the general loop
        # Use side_effect to return different values on first and subsequent calls:
        # - First call (initial load): 1 comment (from fixture)
        # - Second call (after creation): 2 comments (1 existing + 1 new)

        # Data for initial state (1 comment from fixture)
        # This must match the actual comment from jira_search_with_results.json for ENG-3
        initial_comment = mock_jira_initial_comment

        new_comment = mock_jira_new_comment

        current_comments = [copy.deepcopy(initial_comment)]

        def get_comments_response(request):
            return Response(
                200,
                json=build_comments_page(
                    'ENG-3',
                    current_comments,
                ),
            )

        respx.get(
            'https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/comment',
        ).mock(side_effect=get_comments_response)

        # Mock POST comment creation endpoint
        def create_comment_response(request):
            created_comment = copy.deepcopy(new_comment)
            payload = json.loads(request.content.decode('utf-8'))
            if body := payload.get('body'):
                created_comment['body'] = body
            current_comments[:] = [created_comment, *current_comments]
            return Response(201, json=created_comment)

        comment_create_route = respx.post(
            'https://example.atlassian.acme.net/rest/api/3/issue/ENG-3/comment'
        ).mock(side_effect=create_comment_response)

        # Mock get specific work items for each issue in the search results
        for issue in search_results.get('issues', []):
            issue_key = issue.get('key')
            if issue_key:
                if issue_key != 'ENG-3':
                    mock_issue_detail_bundle(
                        issue,
                        build_standard_transitions(),
                    )
                else:
                    respx.get(
                        url__regex=rf'https://example\.atlassian\.acme\.net/rest/api/3/issue/{issue_key}(?:\?.*)?$'
                    ).mock(return_value=Response(200, json=issue))
                    # Mock remote links endpoint for ENG-3
                    remote_links = issue.get('fields', {}).get('remotelink', [])
                    respx.get(
                        f'https://example.atlassian.acme.net/rest/api/3/issue/{issue_key}/remotelink'
                    ).mock(return_value=Response(200, json=remote_links))
                # Mock status transitions endpoint
                respx.get(
                    f'https://example.atlassian.acme.net/rest/api/3/issue/{issue_key}/transitions'
                ).mock(return_value=Response(200, json=build_standard_transitions()))

        mock_eng_creation_project_setup(**mock_eng_creation_project_setup_args)

        yield {'comment_create_route': comment_create_route}


@pytest.fixture
async def mock_jira_api_with_subtask_creation(
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_search_with_results,
    mock_jira_projects,
    mock_jira_users,
    mock_project_issue_types,
    mock_jira_work_item_link_types,
    mock_jira_engineering_transitions,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
    mock_engineering_createmeta_fields,
    mock_subtask_creation_metadata_args,
):
    """Mock Jira API for subtask creation testing.

    Simulates creating a new subtask for ENG-4 via JQL search.
    Extracts existing subtasks from the parent issue's subtasks field.
    """
    async with respx.mock:
        mock_server_info(mock_jira_server_info)
        mock_myself(mock_jira_myself)
        mock_agile_endpoints_for_example_project(
            mock_jira_engineering_agile_boards, mock_jira_engineering_agile_sprints
        )

        # Create new subtask that will be returned after creation
        new_subtask = get_issue_by_key(mock_jira_search_with_results['issues'], 'ENG-6')
        new_subtask['id'] = '94272'
        new_subtask['key'] = 'ENG-7'
        new_subtask['self'] = 'https://example.atlassian.acme.net/rest/api/3/issue/94272'
        new_subtask['fields']['summary'] = 'Test new subtask'

        # Extract existing subtasks from parent issue (ENG-4)
        parent_issue = next(
            (issue for issue in mock_jira_search_with_results['issues'] if issue['key'] == 'ENG-4'),
            None,
        )
        if not parent_issue:
            raise ValueError('ENG-4 not found in mock_jira_search_with_results')

        new_subtask['fields']['parent'] = {
            'key': 'ENG-4',
            'fields': {'summary': parent_issue['fields']['summary']},
        }

        # Get subtasks from parent issue's subtasks field and expand them to full issue format
        parent_subtasks = parent_issue['fields'].get('subtasks', [])
        initial_subtasks = []
        for subtask_summary in parent_subtasks:
            if subtask_summary['key'] == 'ENG-7':
                continue
            # Expand the minimal subtask info to full issue format for JQL search response
            full_subtask = build_issue_response(
                {
                    'id': subtask_summary['id'],
                    'key': subtask_summary['key'],
                    'self': subtask_summary['self'],
                    'fields': {
                        'summary': subtask_summary['fields']['summary'],
                        'status': subtask_summary['fields']['status'],
                        'priority': subtask_summary['fields']['priority'],
                        'issuetype': subtask_summary['fields']['issuetype'],
                        'assignee': subtask_summary['fields'].get('assignee'),
                        'parent': {
                            'key': 'ENG-4',
                            'fields': {'summary': parent_issue['fields']['summary']},
                        },
                    },
                }
            )
            initial_subtasks.append(full_subtask)

        # Create search responses with side effect for before/after creation
        initial_subtasks_response = build_search_results_page(initial_subtasks)
        after_create_subtasks_response = build_search_results_page(initial_subtasks + [new_subtask])

        # Custom handler to check for parent=ENG-4 JQL query
        search_call_count = [0]

        def response_for_jql(jql: str) -> Response:
            if 'parent=ENG-4' in jql:
                search_call_count[0] += 1
                if search_call_count[0] == 1:
                    return Response(200, json=initial_subtasks_response)
                return Response(200, json=after_create_subtasks_response)

            return Response(200, json=get_search_results_payload(mock_jira_search_with_results))

        mock_jql_search_with_flagged_state(
            mock_jira_search_with_results.get('issues', []), response_for_jql
        )

        # Mock approximate count
        def count_for_jql(jql: str) -> int | None:
            if 'parent=ENG-4' in jql:
                if search_call_count[0] <= 1:
                    return len(initial_subtasks)
                return len(initial_subtasks) + 1
            return None

        mock_dynamic_approximate_count(
            default_count=len(mock_jira_search_with_results.get('issues', [])),
            count_for_jql=count_for_jql,
        )

        # Mock POST /issue endpoint (for creating the subtask)
        mock_issue_creation('94272', 'ENG-7')

        # Mock GET for newly created subtask
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-7').mock(
            return_value=Response(200, json=new_subtask)
        )
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-7/remotelink').mock(
            return_value=Response(200, json=[])
        )
        respx.get('https://example.atlassian.acme.net/rest/api/3/issue/ENG-7/transitions').mock(
            return_value=Response(200, json=mock_jira_engineering_transitions)
        )

        mock_search_results_issue_details(
            mock_jira_search_with_results,
            mock_jira_engineering_transitions,
        )

        # Mock get individual subtasks
        for subtask in initial_subtasks:
            mock_issue_detail_bundle(
                subtask,
                mock_jira_engineering_transitions,
                remote_links_response=[],
            )

        mock_subtask_creation_metadata(**mock_subtask_creation_metadata_args)

        yield


@pytest.fixture
async def mock_jira_api_with_sprints(
    mock_jira_server_info,
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_statuses,
    mock_jira_myself,
    mock_jira_users,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
    mock_engineering_createmeta_fields,
):
    """Mock Jira API with sprint selection enabled."""
    async with respx.mock:
        setup_args = {
            'mock_jira_server_info': mock_jira_server_info,
            'mock_jira_myself': mock_jira_myself,
            'mock_jira_projects': mock_jira_projects,
            'mock_jira_issue_types': mock_jira_issue_types,
            'mock_jira_statuses': mock_jira_statuses,
            'mock_jira_users': mock_jira_users,
            'mock_engineering_createmeta_fields': mock_engineering_createmeta_fields,
        }
        mock_eng_create_work_item_setup(
            **setup_args,
            mock_jira_engineering_agile_boards=mock_jira_engineering_agile_boards,
            mock_jira_engineering_agile_sprints=mock_jira_engineering_agile_sprints,
        )

        # Mock issue creation endpoint
        mock_issue_creation('10001', 'ENG-8')

        yield
