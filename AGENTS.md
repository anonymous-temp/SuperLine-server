# Working on SuperLine

Read `docs/LESSONS.md` before changing code, releasing or recording video. It lists every mistake this project has made and how to avoid repeating it. Add new ones there.

- The product name is **SuperLine**. Internal identifiers stay lowercase `superline` (package, user agent, MCP server id).
- Language judgement belongs to the model; code does exact operations only. No per-patient data or demo literals in code.
- Reuse upstream Mika screens and components; change the least possible and mark it `// superline:`.
