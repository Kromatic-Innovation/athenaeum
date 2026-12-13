# Glossary

One term per concept. If you read a different word for one of these things elsewhere in
the README or the guides, it is a retired synonym: use the term here. Where one word
names several things, always qualify it ("compile tier", "reasoning tier").

## Terms

| Term | Meaning |
|---|---|
| knowledge directory | The directory that holds your raw intake, wiki and configuration (default `~/knowledge`). `--path` points at it. |
| wiki | The compiled, deduplicated entity pages inside the knowledge directory. |
| nightly run | The scheduled compile, `athenaeum run`: it reads new raw intake and writes the wiki. Athenaeum never schedules it for you. A run you start by hand behaves the same, so what the guides say about a nightly run applies to it too. |
| per-turn recall | Recall that runs on every user message without a tool call, so relevant wiki pages are in context before the model answers. See [Per-turn recall via hooks](guides/sidecar.md). |
| recall hook | The hook script a client runs to do per-turn recall (for example `user-prompt-recall.sh`). It is the mechanism; per-turn recall is the feature. |

## Words that name more than one thing

Always use the qualified form.

| Qualified term | Meaning |
|---|---|
| compile tier | A stage of the librarian's compile pipeline (Tier 0 to Tier 4). |
| source tier | A rank in the source-precedence order that decides which claim wins a conflict. |
| reasoning tier | The T2 tier that can auto-apply a merge using model reasoning. |
| client tier | How much of per-turn recall a client supports (Tier 1 to Tier 3 in the client matrix). |
| sidecar file | A generated file kept beside the wiki (for example a pending-merge queue). |
| sidecar adapter | A non-Claude client adapter that follows the sidecar adapter contract. |
| store | A pages repository with its own access declaration, as in [Store declaration](reference/store-declaration.md). Use the storage and access documentation's words (store, location, surface) exactly as it does. |
| surface | In the storage and access documentation, a place pages live; elsewhere, a qualified public interface ("MCP surface"). |

## Retired terms

The lint `scripts/check_glossary_terms.py` reads this table and fails when the README or a
guide uses a retired phrase outside a code span. The third column lists qualified phrases
that stay legal because they name a different thing.

| Retired | Use instead | Still fine as |
|---|---|---|
| knowledge root | knowledge directory | |
| knowledge base | knowledge directory | |
| knowledge store | knowledge directory | |
| librarian run | nightly run | |
| compile run | nightly run | |
| scheduled run | nightly run | |
| nightly compile | nightly run | |
| nightly librarian | nightly run | |
| passive recall | per-turn recall | |
| auto-recall | per-turn recall | |
| sidecar | per-turn recall | sidecar file, sidecar adapter |
