# ci-template

A pre-configured CI template for GitHub Actions, Projects, Wiki and Pages

## What's inside

A template repository that provides configured GitHub Actions workflows to:
- Automatically sync up **labels** and **milestones** from YAML config files
    - See [**`labels.yml`**](./.github/labels.yml) for a list of default *labels*
    - See [**`milestones.yml`**](./.github/milestones.yml) for a list of default *milestones*
- Automatically create a GitHub Project board for the repository
    - Fetch **issue fields** from the organization profile
    - Create the GitHub Project board via GraphQL API
    - Automatically add available issue fields to the board
    - Synchronize the default **Status** options with the repository planning statuses

> [!NOTE]
> To make use of the GitHub Project automation, you need a `GH_PROJECTS_TOKEN` secret for the repository.
> It needs the following authorization levels:
> - `public_repo` - To allow full access for any public repository
> - `admin:org` - To allow full access (admin) for organizations and teams
> - `project` - To allow full control over GitHub Project boards

## What's next

- [ ] Better GitHub Project automations:
    - Checks preventing possible duplications and/or failsafes over board creation issues
    - Options for full sync-up of existing boards instead of creating a new one
    - YAML configuration for default views in the board
    - Automatic Project boards workflows definition (possibly via YAML)
- [ ] Automatic **GitHub Wiki** support for documentation deployment
    - Automatic deployment dependencies creation
    - Customizable workflows for documentation publishing
- [ ] Automatic **GitHub Pages** support for code docs (and/or docs website) deployment
    - Language and/or framework selection before repository creation
    - Automatic *docgen* (Javadoc, Doxygen...) dependencies creation and validation based on selected development environment
    - Customizable workflows for automatic *docgen* publishing 
