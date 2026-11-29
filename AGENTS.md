# Metadata Engine for Calibre

For each reported issue, fix the cause and add both regression and integration
coverage for the original failure and related cases. Follow the
[metadata regression guide](docs/maintenance/metadata-regressions.md). Include
the core, all applicable providers, and every adapter on the affected path in
integration. Run the frameworks on the local Meta workers before qualifying a
release.

## Shared knowledge

Stable project identifier: `calibre-plugin-metadata-engine`. Use the Homelab SRE
`mcp__codex_apps__homelab_sre_read_only_knowledge_search`, `knowledge_get`, and
`knowledge_put` tools. Search `system="general"` and
`system="calibre-plugin-metadata-engine"` without text first, then add task
terms before substantial work; verify matches against current code and
environment. Save reusable lessons
to `general` and project facts to this project system, with `content.scope` and
`content.project_id` as appropriate. Search before writing, verify each write
by get and a system-only search, and never store secrets.
