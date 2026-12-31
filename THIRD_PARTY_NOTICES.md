# Third-party notices

Hosted Web builds generate `THIRD_PARTY_LICENSES.md` in the distribution root
with Vite's bundled-dependency license collector. Distribute that generated file
with the Web assets, including the Markdown, code highlighting, KaTeX, Mermaid,
and SVG sanitization dependencies and their transitive dependencies.

## Model catalog logos

The model catalog bundles provider logo SVGs under their original licenses
and attribution notices. These are not covered by the project's AGPL-3.0-only
grant. Preserve [`the logo notice`](packages/model-catalog/centaeris_model_catalog/logos/LICENSE)
when distributing the catalog or products containing it. No provider trademark
rights are granted by the software license.

## System Skills

The following built-in System Skills are adapted from `openai/skills` and are
distributed under the Apache License, Version 2.0, including Centaeris changes:

| Skill | Upstream source | License and attribution |
| --- | --- | --- |
| skill-creator | <https://github.com/openai/skills/tree/main/skills/.system/skill-creator> | [`license.txt`](system-skills/skill-creator/license.txt), [`NOTICE`](system-skills/skill-creator/NOTICE) |
| skill-installer | <https://github.com/openai/skills/tree/main/skills/.system/skill-installer> | [`LICENSE.txt`](system-skills/skill-installer/LICENSE.txt), [`NOTICE`](system-skills/skill-installer/NOTICE) |

The exact upstream revisions used for the initial adaptations were not recorded.
`runtime-recovery` and `inline-visualizations` are Centaeris-authored System Skills
covered by the project's AGPL-3.0-only license.

## shadcn/ui components

Shared foundational components in `packages/ui` (Button, Input, Textarea, Tooltip, Card, Badge,
Separator, Dialog, Popover, Select, Dropdown Menu, Switch, Checkbox, Tabs and Scroll Area) are adapted from the official Base UI + Nova
registry at https://ui.shadcn.com/r/styles/base-nova/.

MIT License

Copyright (c) 2023 shadcn

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## pg_bigm

The Workspace PostgreSQL image includes pg_bigm v1.2-20250903 from
https://github.com/pgbigm/pg_bigm, under the PostgreSQL License. Its upstream
license is included at `/usr/share/licenses/pg_bigm/LICENSE` in that image.

## Conversation summaries

The agent worker uses the original system, initial and update prompts from
[pi 1.5.2](https://github.com/earendil-works/pi/tree/827383a15262905f82e418483825a49dbb1adbf5/packages/coding-agent/src/core/compaction).
It also preserves the [summary delimiters](https://github.com/earendil-works/pi/blob/827383a15262905f82e418483825a49dbb1adbf5/packages/coding-agent/src/core/messages.ts).
The prompt text is unchanged. The worker adapts the
[output budget](https://github.com/earendil-works/pi/blob/827383a15262905f82e418483825a49dbb1adbf5/packages/ai/src/api/simple-options.ts)
to its model settings and message history.

MIT License

Copyright (c) 2025 Mario Zechner

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## CEL expression descriptors

The Workspace API uses [CEL specification v0.25.1](https://github.com/cel-expr/cel-spec/tree/v0.25.1)
descriptors from Google LLC under Apache-2.0. The API includes the
[license](packages/workspace/api/app_core/third_party/cel/LICENSE) and
[provenance and regeneration instructions](packages/workspace/api/app_core/third_party/cel/NOTICE).
