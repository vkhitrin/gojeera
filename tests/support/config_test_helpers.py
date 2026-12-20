from pydantic import SecretStr

from gojeera.internal.auth.profiles import BasicAuthProfile
from gojeera.internal.store.config import ApplicationConfiguration, JiraConfig


def build_test_configuration() -> ApplicationConfiguration:
    jira_config = JiraConfig(
        current_profile='default',
        profiles={
            'default': BasicAuthProfile(
                name='default',
                site='https://example.atlassian.acme.net',
                email='testuser@example.com',
                cloud_id='cloud-123',
                account_id='account-123',
            )
        },
        api_email='testuser@example.com',
        api_token=SecretStr('test-token'),
        api_base_url='https://example.atlassian.acme.net',
    )

    return ApplicationConfiguration(
        jira=jira_config,
        enable_sprint_selection=True,
        show_work_item_web_links=True,
        ignore_users_without_email=True,
        jql_filters=None,
        jql_filter_label_for_work_items_search=None,
        search_results_per_page=20,
        search_results_truncate_work_item_summary=None,
        log_file=None,
        log_level='WARNING',
        confirm_before_quit=True,
        theme=None,
        enable_advanced_full_text_search=True,
        search_on_startup=False,
        enable_updating_additional_fields=False,
        update_additional_fields_ignore_ids=None,
        enable_creating_additional_fields=False,
        create_additional_fields_ignore_ids=None,
    )


def write_config_and_set_basic_auth(monkeypatch, tmp_path, *lines: str):
    config_file = tmp_path / 'gojeera.yaml'
    config_file.write_text('\n'.join(lines))
    monkeypatch.setenv('GOJEERA_CONFIG_FILE', str(config_file))
    monkeypatch.setenv('GOJEERA_AUTH_PROFILES_FILE', str(tmp_path / 'auth_profiles.yaml'))
    monkeypatch.setenv('GOJEERA_JIRA__API_EMAIL', 'testuser@example.com')
    monkeypatch.setenv('GOJEERA_JIRA__API_BASE_URL', 'https://example.atlassian.acme.net')
    monkeypatch.setenv('GOJEERA_JIRA__API_TOKEN', 'token')
    return config_file


def write_custom_theme_config(monkeypatch, tmp_path, *theme_lines: str):
    return write_config_and_set_basic_auth(
        monkeypatch,
        tmp_path,
        'custom_themes:',
        *theme_lines,
    )
