# Usage Guide

This guide provides an overview of how to use **gojeera**, a TUI (Textual
User Interface) application for interacting with Atlassian Jira.

For configuration options, see [configuration.md](configuration.md).

## Overview

![gojeera interface](/tests/__snapshots__/test_work_item_description/TestWorkItemDescription.test_internal_jira_link_tooltip_snapshot.svg)

gojeera's interface is navigable using mouse and keyboard.

The main view is inspired by the Jira Cloud web UI, with a
search panel on the left, work item details in the middle, and work item fields
panel on the right.

## For You

![For You — due soon and overdue work items](/tests/__snapshots__/test_for_you_snapshots/TestForYouSnapshots.test_for_you_tab%5Bpopulated-due-textual-dark%5D.svg)

Press **F10** or open **For You** from the command palette to view work items of interest.

The modal contains four tabs.

- **Due Soon & Overdue** shows open work assigned to you that is overdue or nearing its due date.
- **Recently Updated** shows assigned or watched work with recent updates.
- **Mentions** shows work items mentioning you in recently created or edited comments.
- **Backlog** shows your assignments in the To Do status category, most recently updated first, with no date cutoff.

## Authenticating With Atlassian Jira

gojeera uses profiles for authentication. Each profile stores Jira connection
metadata while secrets are stored in the operating
system keyring.

Supported authentication modes:

- **Basic**: Jira site URL + email + API token
  <https://id.atlassian.com/manage-profile/security/api-tokens>
- **OAuth2**: Atlassian 3LO app + browser login + discovered Jira site
  <https://developer.atlassian.com/cloud/jira/software/oauth-2-3lo-apps/>

### Authentication Commands

```bash
# Create or edit a profile
gojeera auth login

# Show configured profiles and validation state
gojeera auth status

# Remove a profile
gojeera auth logout
```

### Basic Authentication

When you select `Basic (email + API token)`, the wizard prompts for:

- `Profile name`
- `Jira instance URL`
- `Jira email`
- `Jira API token`

Before the profile is saved, gojeera validates the credentials against Jira.

### OAuth2 Authentication

When you select `OAuth2`, gojeera supports Atlassian 3LO login.

The wizard prompts for:

- `Profile name`
- `Atlassian client ID`
- `Atlassian client secret`

gojeera always uses the `Extended + User Identity` scope set.

The application requests the following oauth2 scopes:
`read:jira-user`, `read:jira-work`, `write:jira-work`,
`read:project:jira`, `read:board-scope:jira-software`,
`read:sprint:jira-software`, `write:sprint:jira-software`,
`manage:jira-data-provider`, `read:servicedesk-request`,
`write:servicedesk-request`, `read:servicemanagement-insight-objects`,
`offline_access`, `read:me`, `read:account`

Project repository lookup uses Atlassian GraphQL `GraphStore.projectAssociatedRepo`,
which Atlassian blocks for third-party OAuth clients. OAuth profiles can configure
an API-token fallback profile for repository lookup and other OAuth-blocked
features during `gojeera auth login`. Repository pull request browsing shows recent
project pull requests that match the selected repository.

### Choosing a Profile

If you have multiple profiles, you can either:

- Mark one profile as active in `gojeera auth login`
- Select one explicitly when launching the app

```bash
gojeera --profile "service_account"
```

## Starting gojeera

```bash
# Start with default configuration
gojeera

# Start with search on startup
gojeera --search-on-startup

# Start with specific project pre-selected
gojeera --project-key "PROJ"

# Start with specific assignee pre-selected
gojeera --assignee "john.doe@example.com"

# Start with a specific JQL filter
gojeera --jql-filter "My Work Items"

# Open a specific work item
gojeera --work-item-key "PROJ-123"

# Use a specific authentication profile
gojeera --profile "service_account"
```

## External Editing

When focus is on an editable text widget, press `Ctrl+G` to open its contents in
your external editor from `$EDITOR`.

## Unified Search

gojeera features a unified search widget that supports three modes:

### Search Modes

#### 1. BASIC Mode (Default)

![Unified search basic mode](/static/unified_search_basic_mode.svg)

Search using individual filters:

- **Work Item Key**: Search by exact key (e.g., `PROJ-123`)
- **Project**: Filter by project
- **Assignee**: Filter by assigned user
- **Status**: Filter by work item status
- **Type**: Filter by work item type (Bug, Story, Task, etc.)

#### 2. TEXT Mode

![Unified search text mode](/static/unified_search_text_mode.svg)

Full-text search across work item fields.

- If `enable_advanced_full_text_search` is enabled in config: Searches across
  all text fields including comments
- If disabled: Only searches in summary and description fields

#### 3. JQL Mode

![Unified search JQL mode](/static/unified_search_jql_mode.svg)

Advanced search using Jira Query Language (JQL).

**Default query** (when no search criteria is provided):

```sql
created >= -30d ORDER BY created DESC
```

**Features**:

- Autocomplete for JQL expressions (local or remote filters)
- Search history suggestions marked with the ⏱ symbol
- Local filters (defined in config) marked with ⌂ symbol
- Remote filters (fetched from Jira) marked with ☁ symbol
- Favorited filters marked with the ★ symbol

**Example JQL queries**:

```sql
assignee = currentUser() AND status != Done ORDER BY priority DESC
project = "MYPROJ" AND sprint in openSprints()
updated >= -7d ORDER BY updated DESC
```

## Browsing Work Items

### Search Results

![Work item search results](/static/work_item_search_results.svg)

After executing a search, gojeera shows a dedicated results pane with:

- Ordering controls:
  - Order by predefined fields, `Created`, `Key`, `Last viewed`, `Priority`,
    `Resolved`, `Status`, `Updated`
    By default `Created` is set.
  - Sort by ascending/descending value of the field.
    By default `Descending` is set.
- Work items.
- Buttons for navigating between pages and total results returned by search.
  An input field is available to quickly navigate to a specific page.

Each work item may contain:

- Work item key and type.
- Summary
- Priority, Status, and Assignee.

### Search Result Controls

The search results pane combines:

- search ordering controls
- page navigation
- rendered Jira result cards

The controls row above the results lets you:

- change the ordering field
- toggle ascending / descending direction
- rerun the active search

### Work Item Tabs

Once a result is loaded, the information panel switches to work-item tabs.

The information panel contains multiple tabs:

- Description
- Attachments
- Subtasks
- Web Links
- Comments
- History

#### Description Tab

![Work item summary tab](/static/work_item_description_tab.svg)

Displays work item summary and description with Markdown rendering.

#### Attachments Tab

![Work item attachments tab](/static/work_item_attachments_tab.svg)

Manage files attached to work items.

#### Subtasks Tab

![Work item subtasks tab](/static/work_item_subtasks_tab.svg)

Manage subtasks for the current work item.

#### Web Links Tab

![Work item web links tab](/static/work_item_web_links_tab.svg)

Manage remote links associated with work items.

#### Comments Tab

![Work item comments tab](/static/work_item_comments_tab.svg)

Manage work item comments.

**Comment Features**:

- Markdown support with ADF conversion
- User mentions via `@username` (use command palette to insert)
- Decision markers for meeting notes
- Panels/alerts (NOTE, TIP, IMPORTANT, WARNING, CAUTION)

#### History Tab

![Work item history tab](/static/work_item_history_tab.svg)

Shows work item changelog history.

## Time Tracking

![Log work screen](/static/log_work_screen.svg)

gojeera supports Jira's time tracking features:

- View time spent, remaining estimate, and original estimate
- Add work log entries with time spent and comments
- Update remaining estimate when logging work
- View and edit existing work log entries

### Fields Panel

![Fields panel](/static/fields_panel.svg)

Shows and allows editing of work item fields:

- **Basic fields**: Status, Priority, Assignee, Labels, Due Date, etc.
- **Time Tracking**: Original estimate, time spent, remaining estimate
- **Custom fields**: Configurable via `enable_updating_additional_fields`

Open **Assignee**, select a user or **Unassigned**, and press `Ctrl+S`
to save. The list comes from Jira for the current work item. If Jira
omits Assignee from the edit form, gojeera checks your **Assign Issues**
permission and saves the assignment separately when allowed.

If Jira hides users’ email addresses, set `ignore_users_without_email: false`
in your configuration to include those users in the list.

## Creating and Editing Work Items

### Creating a Work Item

![Create work item screen](/static/create_work_item_screen.svg)

Press `Ctrl+N` from the main screen to open the create work item menu.
This shortcut is contextual and applies from the main search/results view.

Choose **Create Work Item** to open an empty create work item dialog.

**Required fields**:

- **Project**: Select the target project
- **Type**: Select work item type (Bug, Story, Task, etc.)
- **Summary**: Brief description

**Optional fields** (depending on configuration):

- Description (with Markdown support)
- Priority
- Due Date
- Labels
- Custom fields (if `enable_creating_additional_fields` is enabled)

### Work Item Templates

Work item templates allow creation of work items
from a YAML file.

Template files are loaded from the gojeera templates directory:

```text
${HOME}/gojeera/templates/
```

Example template:

```yaml
template_name: Bug report # Optional field
project:
  key: ENG
issuetype:
  name: Bug
summary: "[Bug summary]"
description:
  content:
    - content:
        - text: "Placeholder text"
          type: "text"
      type: "paragraph"
  type: "doc"
  version: "1"
priority:
  name: Medium
labels:
  - needs-triage
components:
  - name: Backend
customfield_10727: [{ "id": "10727", "value": "Engineering" }]
```

Template fields are mapped to Jira metadata fields.

## Markdown and ADF Support

gojeera provides seamless conversion between Markdown and Atlassian Document
Format (ADF).

### Supported Markdown Features

**Basic formatting**:

- `**bold**`, `*italic*`, `~~strikethrough~~`
- `` `inline code` ``
- `[links](url)`
- Headers: `#` through `######`

**Lists**:

- Bulleted lists: `- item`
- Numbered lists: `1. item`
- Task lists: `- [ ]` unchecked, `- [x]` checked

**Code blocks**:

````markdown
```python
def hello():
    print("Hello, World!")
```
````

**Tables**:

```markdown
| Header 1 | Header 2 |
| -------- | -------- |
| Cell 1   | Cell 2   |
```

**Blockquotes and Alerts**:

```markdown
> Regular blockquote

> [!NOTE]
> Informational panel

> [!WARNING]
> Warning panel

> [!IMPORTANT]
> Important panel
```

**User mentions**:

```markdown
[@John Doe](https://your-instance.atlassian.net/jira/people/account-id)
```

**Special markers** (rendered with styling in gojeera):

- `[date]2024-01-15` - Date with background
- `[status:g]Done` - Status badge (g=green, r=red, b=blue, y=yellow, etc.)
- `[decision:d]We decided to...` - Decision marker

For complete conversion reference, see [markdown_to_adf_conversion.md](markdown_to_adf_conversion.md).

## Command Palette

Press `Ctrl+P` to access commands.

The command palette is contextual: it includes commands registered for the
currently focused screen, widget, or loaded work item. Commands hidden from the
footer can still appear here when they are intentionally registered.

### Available Commands

**Insertion Commands** (available in text editors only):

- **Insert User Mention**: Add a mention to a Jira user
- **Insert Decision**: Add a decision marker for meeting notes
- **Insert Panel/Alert**: Add styled panels (NOTE, TIP, IMPORTANT, WARNING, CAUTION)

**UI Commands**:

- **Show Footer / Hide Footer**: Toggle footer visibility for the current session
- **Debug Information**: Open the debug information screen
- **Quick Navigation**: Jump directly to a work item by key
- **Contextual Work Item Commands** when a work item is loaded
- **Navigate to a page** in a search result

## Jumper Mode

![Jumper mode](/tests/__snapshots__/test_jumper/TestJumper.test_main_screen_jumper_overlay.svg)

The jumper overlay (`Ctrl+\`) allows quick keyboard navigation to different parts
of the interface.

Each active widget is assigned a key. Press the corresponding key to jump
directly to that widget.

## Additional Resources

- **Configuration**: See [configuration.md](configuration.md) for all configuration options
- **Markdown/ADF**: See [markdown_to_adf_conversion.md](markdown_to_adf_conversion.md) for conversion details
- **Jira JQL**: [Jira Query Language documentation](https://support.atlassian.com/jira-service-management-cloud/docs/use-advanced-search-with-jira-query-language-jql/)
