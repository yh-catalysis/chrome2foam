# chrome2foam

## General Rules

- Write clean, readable code with minimal comments (comment only when intent is non-obvious)
- Prefer explicit over implicit
- Follow the conventions already established in this codebase
- All GitHub Actions must be pinned by full commit SHA, not by tag

## Toolchain Versions

- Pin runtime and package manager versions exactly, in each ecosystem's standard file: `.node-version`, `devEngines.packageManager` (or `packageManager`) in `package.json`, `.python-version`, `global.json`
- Use `mise.toml` only for tools that have no standard version file (e.g. Terraform, or a linter that CI runs), and pin those exactly too
- Do not loosen a pin to a major or minor range. Renovate opens the update PRs and CI checks them
- In CI, read versions from these files (e.g. `node-version-file`, `global-json-file`) instead of repeating them in workflows
- Declare every tool that the build, tests, or CI run, and only those. Do not rely on tools installed globally on a developer's machine

## Security

- Never commit secrets, API keys, or credentials
- Use environment variables or secret managers for sensitive values
- Validate all external input

## Releases

- Choose the version with SemVer: a breaking change bumps the major version, `feat` the minor version, and `fix` the patch version. One release may bundle several changes since the previous release
- Keep the tag `vX.Y.Z` and the `version` in the ecosystem's manifest (`package.json`, `pyproject.toml`, etc.) the same
- Release when a change that users can see reaches `main`: the inputs and outputs of the public API, configuration, deployment steps, and so on. Dependency updates alone do not need a release
- Write release notes if the repository is public or will be made public:
  - Use the same language as the README (both languages if the README has both)
  - Group the changes under Added / Changed / Fixed, with the PR number on each line
  - Put all dependency updates on one line
- Steps: merge a PR that bumps the `version`, then run `gh release create vX.Y.Z --target main`
- In this repository, after bumping `version` in `pyproject.toml`, run `uv lock` so that `uv.lock` records the same version

## Issues and Pull Requests

- Start work from an Issue, and write `Closes #N` in the PR body. Renovate PRs are the exception
- Use Conventional Commits for PR titles and commit messages. Name branches `<type>/<lowercase-kebab-case>`, with the same types as commits
- Write titles and bodies in the language this repository already uses
- Issue body order: background → what to do (a checklist) → out of scope
- PR body order: what problem it solves → changes → how it was verified
- In a public repository, describe the problem in terms that apply to anyone, and the reasons for the design. Do not write personal circumstances, names or numbers from other repositories, or URLs that only you can open
