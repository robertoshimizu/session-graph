---
name: devkg-sparql
description: >-
  Query the Dev Knowledge Graph via SPARQL instead of grepping raw session files.
  Use for technologies, relationships, session history, and cross-platform knowledge.
  Follow the Query Ladder: broad vocabulary probe → typed-edge narrowing →
  provenance attach → concrete-URI expansion → tiny JSONL slice only when needed.
  The KG stores ideas in its own vocabulary — never assume the user's wording
  appears in the graph.
user-invocable: true
allowed-tools:
  - Bash(curl:*)
  - Bash(jq:*)
  - Bash(python3:*)
  - Bash(stat:*)
---

# DevKG SPARQL Query Skill

## CRITICAL CONTEXT-SAFETY RULE

**NEVER READ LARGE SPARQL RESULTS, SESSION FILES, JSONL, LOGS, OR GENERATED
ARTIFACTS ALL AT ONCE.** Always add `LIMIT`, select only needed variables,
inspect counts first, and summarize. Never dump huge result sets, ID lists, raw
JSON, or transcript content into chat.

Endpoint: `http://localhost:3030/devkg/sparql` (auth `admin:admin`). The graph
contains extracted knowledge triples, entities, Wikidata links, and session
metadata from **Claude Code, pi, Codex, Cursor, ChatGPT, DeepSeek, Grok, and
Warp** sessions (~4.3M triples).

**Content limit:** `sioc:content` on messages is capped at ~2000 characters at
ingest. SPARQL is enough to **locate and lightly reason**. For full quotes,
normalize `hasSourceFile` and read a tiny JSONL slice — only when needed.

---

## The Graph in One Example (read this before writing any query)

The schema is best understood through one extraction. Suppose an assistant
message says *"The vector store uses an HNSW index for search…"*. Extraction
produces three layers, all queryable (IDs and dates are illustrative):

```text
── Layer 1: the reified assertion ─────────────────────────────
data:triple/<hash>
  a devkg:KnowledgeTriple ;
  devkg:tripleSubject         data:entity/vector-store ;
  devkg:triplePredicateLabel  "uses" ;
  devkg:tripleObject          data:entity/hnsw ;
  devkg:extractedFrom         data:message/<msg-id> ;     # ← provenance hook
  devkg:extractedInSession    data:session/<session-id> .

── Layer 2: the source message ────────────────────────────────
data:message/<msg-id>
  a devkg:AssistantMessage ;
  dcterms:created      "YYYY-MM-DDThh:mm:ss"^^xsd:dateTime ;
  sioc:content         "The vector store uses an HNSW index…" ;
  devkg:hasParentMessage  data:message/<prompt-id> ;      # ← the user prompt
  devkg:mentionsTopic  data:entity/vector-store , data:entity/hnsw .

── Layer 3: the session ───────────────────────────────────────
data:session/<session-id>
  a devkg:Session ;
  devkg:hasSourcePlatform  "claude-code" ;
  devkg:hasSourceFile      "/claude-sessions/…/<session-id>.jsonl" ;  # ← disk path
  prov:wasAssociatedWith   data:developer/developer ,
                           data:model/<model-id> .        # ← model provenance
```

Entities also carry direct edges (`data:entity/vector-store devkg:uses
data:entity/hnsw`) for fast traversal, and some carry `owl:sameAs` Wikidata
links.

**Two facts that shape every query:**

1. **Entity labels are lowercase.** `rdfs:label "postgresql"`, not
   `"PostgreSQL"`. Always lowercase your exact-match terms.
2. **The KG stores ideas in its own vocabulary, not the user's phrasing.** A
   question like "using a state machine to control an agent loop" is stored as
   separate short entities (`state machine`, `agent loop`, …) joined by typed
   edges (`agent loop --uses--> state machine`). A query filtering on the
   user's whole sentence returns 0 rows. **Probe the vocabulary first.**

---

## The Query Ladder (non-negotiable workflow)

Never front-load one clever query with many `AND`s and exact wordings. It is
slow AND it usually returns 0 rows. Climb instead:

```text
Step 0  VOCABULARY PROBE   where are the concepts? what tokens does the graph use?
Step 1  TYPED-EDGE NARROW  which typed relationships connect those tokens?
Step 2  PROVENANCE ATTACH  which message + session (+ file) asserted them?
        → snippets answer the question?  YES: answer.  NO: Step 3.
Step 3  DRILL DOWN         exact message id → its line in the JSONL → full turn
                           with the user prompt before it and the reply after it
```

Each step is one bounded query. Stop as soon as you can answer. Snippets are
capped at ~2000 characters, so whenever the answer needs the whole context
(the reasoning, the exact wording, what was asked), drill down.

### Step 0 — Vocabulary probe

Decompose the user's question into 3–6 **concept tokens** (include synonyms and
abbreviations: `fsm`/`state machine`, `k8s`/`kubernetes`). OR them — never AND.
Rank by graph degree so you learn which surface forms are real:

```sparql
PREFIX devkg: <http://devkg.local/ontology#>
PREFIX rdfs:  <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?label (COUNT(?kt) AS ?deg) WHERE {
  ?e a devkg:Entity ; rdfs:label ?label .
  FILTER(LANG(?label) = "")
  BIND(LCASE(STR(?label)) AS ?l)
  FILTER( CONTAINS(?l,"state machine") || CONTAINS(?l,"fsm")
       || CONTAINS(?l,"harness")       || CONTAINS(?l,"agent loop") )
  { ?kt devkg:tripleSubject ?e } UNION { ?kt devkg:tripleObject ?e }
}
GROUP BY ?label ORDER BY DESC(?deg) LIMIT 30
```

This is the ONLY step where `CONTAINS` over labels is appropriate — it scans
~93k entity labels once (sub-second) and tells you the graph's real tokens
(e.g. `state machine` 273, `agent harness` 30, `fsm` 12).

### Step 1 — Typed-edge narrowing

Test the user's *idea* as a graph edge: pair concept-group A with concept-group
B through KnowledgeTriples. Still no message content, no provenance joins:

```sparql
PREFIX devkg: <http://devkg.local/ontology#>
PREFIX rdfs:  <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?subj ?pred ?obj (COUNT(*) AS ?n) WHERE {
  ?kt a devkg:KnowledgeTriple ;
      devkg:tripleSubject ?s ; devkg:triplePredicateLabel ?pred ;
      devkg:tripleObject ?o .
  ?s rdfs:label ?subj . ?o rdfs:label ?obj .
  FILTER(LANG(?subj)="" && LANG(?obj)="")
  BIND(LCASE(STR(?subj)) AS ?ls) BIND(LCASE(STR(?obj)) AS ?lo)
  BIND(CONTAINS(?ls,"state machine")||CONTAINS(?ls,"fsm") AS ?sA)
  BIND(CONTAINS(?lo,"state machine")||CONTAINS(?lo,"fsm") AS ?oA)
  BIND(CONTAINS(?ls,"harness")||CONTAINS(?ls,"agent") AS ?sB)
  BIND(CONTAINS(?lo,"harness")||CONTAINS(?lo,"agent") AS ?oB)
  FILTER( (?sA && ?oB) || (?oA && ?sB) )
}
GROUP BY ?subj ?pred ?obj ORDER BY DESC(?n) LIMIT 25
```

Real output for the example above:
`harness core --provides--> workflow state machine` and
`state machines --enables--> ai agent systems`. **The predicate is the
payload** — `provides`/`enables` is what grep can never return.

If Step 0 identified a single unambiguous label (e.g. `qdrant`), skip the
CONTAINS entirely and use the exact form — this is a direct index hit:

```sparql
?s rdfs:label "qdrant" .
{ ?kt devkg:tripleSubject ?s } UNION { ?kt devkg:tripleObject ?s }
```

**Decision rule at this step — do NOT hand-write N-hop SPARQL:**

| Step 1 result | Do this |
|---|---|
| **Rich** — direct typed edge(s) between the concepts (e.g. `qdrant uses ngrok`) | Stay on the ladder → Step 2. Cheap, sub-second. |
| **Empty** — concepts are real but not linked in 1st degree (e.g. `qdrant` ↔ `graphrag`) | **Escalate to graph algorithms** (see "Graph Algorithms beyond SPARQL"). Do NOT write 2-hop/3-hop SPARQL by hand — it is slow and error-prone. |

Writing a manual 2-hop join in SPARQL enumerates the ~179k reified nodes on
each side and cross-joins them — it hangs (see Performance anti-example #2).
The in-memory skeleton answers the same multi-hop question in milliseconds and
carries every node's URI back to provenance.

### Step 2 — Provenance attach

Take the winning edge(s) from Step 1 and join provenance — now with exact
labels, so the join is cheap:

```sparql
PREFIX devkg:   <http://devkg.local/ontology#>
PREFIX rdfs:    <http://www.w3.org/2000/01/rdf-schema#>
PREFIX dcterms: <http://purl.org/dc/terms/>
SELECT ?msg ?msgCreated ?platform ?pred ?sourceFile
       (SUBSTR(REPLACE(STR(?content),"\n"," "),1,220) AS ?snippet) WHERE {
  ?s rdfs:label "harness core" .
  ?o rdfs:label "workflow state machine" .
  ?kt devkg:tripleSubject ?s ; devkg:triplePredicateLabel ?pred ;
      devkg:tripleObject ?o ;
      devkg:extractedFrom ?msg ; devkg:extractedInSession ?sess .
  OPTIONAL { ?msg dcterms:created ?msgCreated }
  OPTIONAL { ?msg sioc:content ?content }
  OPTIONAL { ?sess devkg:hasSourceFile ?sourceFile }
  OPTIONAL { ?sess devkg:hasSourcePlatform ?platform }
}
ORDER BY DESC(?msgCreated) LIMIT 15
```

Result: message URI + timestamp + platform + source file + content snippet.
**Group and present by message, not by session** — the message is the
evidence unit. If the snippets answer the question, stop here. Otherwise go
to Step 3 with `?msg` and `?sourceFile`.

### Optional — concrete-URI star expansion

Only when you need graph facts about one node (its `mentionsTopic` set, parent
message, model) and not its text. Expand ONLY concrete URIs:

```sparql
SELECT ?node ?p ?v WHERE {
  VALUES ?node { <http://devkg.local/data/triple/9765a9909a60>
                 <http://devkg.local/data/message/ebb48a7e-…>
                 <http://devkg.local/data/session/74ccfa14-…> }
  ?node ?p ?v .
}
```

Unbound `?p` on a **concrete** subject is one indexed node walk (~0.1s). The
same pattern on an unresolved variable is a graph-wide scan (see Performance
Rules). This gives you: full message content (≤2000 chars), parent message
(the user prompt), `mentionsTopic` set, platform, model, and disk path.

### Step 3 — Drill down to the full context (when snippets are not enough)

Provenance already tells you exactly where the text is. Two facts make this
an exact lookup, not a search:

1. **File:** `?sourceFile` → normalize it to a disk path (next section).
2. **Record:** the last segment of `?msg` IS the JSONL record id:

| Platform | `?msg` = `data:message/<id>`, where `<id>` is |
|---|---|
| claude-code | the record's `uuid` |
| pi | the record's `id` |
| codex | the `response_item` payload's `id` |
| cursor | the record's `id`, or `<session>-L<n>` = line `n` (records often have no id) |

Find that one record, print it in full with the user prompt before it and the
next turn after it. Skip tool calls/results, thinking and system wrappers.
Measured: 0.08s on a 14MB, 5,696-line Claude session (hit near the end);
0.02s on a Codex session.

```bash
python3 ~/.claude/skills/devkg-sparql/scripts/drill.py "$SOURCE_FILE" "$MSG_URI" ["fallback phrase"]
```

`$SOURCE_FILE` is `?sourceFile` as returned (the script resolves the prefixes
below) and `$MSG_URI` is `?msg`. If the id is not found (file rewritten), the
optional third argument, a distinctive phrase from the snippet, is used
instead. If the file is gone, the script prints `PRUNED` (see next section).
Never read whole transcripts, and never grep to "verify" what SPARQL already
returned.

---

## Performance Rules (Fuseki/TDB2 specifics)

Fuseki mostly does **not** reorder triple patterns (ESWC 2023 evaluation) and
evaluates FILTERs late, on large intermediate sets. You are the optimizer.

| Slow (avoid) | Fast (do) |
|---|---|
| `FILTER(LCASE(STR(?l))="qdrant")` — scans every label | `?s rdfs:label "qdrant"` — direct index lookup |
| Unbound `?p` on unresolved variables | Resolve URIs first, then `<concrete> ?p ?v` |
| One mega-join with FILTERs + OPTIONALs + UNIONs | Two bounded steps: resolve → expand |
| `AND`-ing many CONTAINS in the first query | OR-probe vocabulary, then exact labels |
| `?s ?p ?o . ?a ?b ?c` cross patterns | Always share a variable between patterns |
| Unlimited SELECT | `LIMIT` on every query, always |

**Worked anti-example** (this query hung and had to be killed):

```sparql
# BAD: ?msg and ?sess are only bound through a join that itself
# depends on LCASE FILTERs; ?p is unbound on top of that.
?kt devkg:triplePredicateLabel "uses" ; devkg:tripleSubject ?s ;
    devkg:extractedFrom ?msg ; devkg:extractedInSession ?sess .
?s rdfs:label ?sl . FILTER(LCASE(STR(?sl))="qdrant")
{ ?msg ?p ?v } UNION { ?sess ?p ?v }
```

The fix was the ladder: exact-label resolve (0.115s) then `VALUES`-bound
expansion (0.080s). Same answer, ~0.2s total.

**Worked anti-example #2** (manual 2-hop path search — also had to be killed):

```sparql
# BAD: enumerates every KnowledgeTriple on BOTH sides, then cross-joins.
# ?kt1/?kt2 are bound by `a devkg:KnowledgeTriple` BEFORE the endpoints,
# so Fuseki walks ~179k reified nodes twice. Never hand-write N-hop like this.
?kt1 a devkg:KnowledgeTriple ; devkg:triplePredicateLabel ?p1 .
?kt2 a devkg:KnowledgeTriple ; devkg:triplePredicateLabel ?p2 .
{ ?kt1 devkg:tripleSubject ?q ; devkg:tripleObject ?x } UNION { ... }
{ ?kt2 devkg:tripleSubject ?x ; devkg:tripleObject ?r } UNION { ... }
```

The right move for a multi-hop connection question is NOT more SPARQL — it is
to export the entity skeleton once and run a graph algorithm (see next
section). SPARQL is for extraction + provenance; topology belongs in a graph
library.

Order patterns **most-selective-first**: exact labels and known URIs before
type patterns; type patterns before OPTIONALs; FILTERs only where a plain
triple pattern cannot express the constraint.

---

## Graph Algorithms beyond SPARQL

Fuseki/SPARQL cannot do shortest-path (it returns *reachability* via property
paths, not the path itself), PageRank, community detection, betweenness, or
topological sort. Jena has none of these built in. But the entity-relationship
**skeleton** is small (~110k nodes, ~250k edges) and exports in ~3s — load it
into networkx and the whole toolbox is available in-memory, with every node
keyed by its label so results resolve straight back to SPARQL provenance.

**When to escalate here:** only when the Query Ladder's Step 1 returns **no
direct edge** between concepts that both exist in the graph (Step 0 found
them). If Step 1 has a direct edge, stay on the ladder — it is far cheaper.

### Division of labor

```text
SPARQL / Fuseki   →  extraction, exact-label lookup, provenance, JSONL drilling
in-memory graph   →  topology: shortest path, centrality, communities
                     (then hand node labels BACK to SPARQL for provenance)
```

### Step A — export the skeleton (once; cache it)

```bash
curl -s -X POST 'http://localhost:3030/devkg/sparql' \
  -u admin:admin -H 'Accept: text/tab-separated-values' \
  -H 'Content-Type: application/x-www-form-urlencoded' \
  --data-urlencode 'query=PREFIX devkg: <http://devkg.local/ontology#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?sl ?p ?ol WHERE {
  ?kt a devkg:KnowledgeTriple ;
      devkg:tripleSubject ?s ; devkg:triplePredicateLabel ?p ; devkg:tripleObject ?o .
  ?s rdfs:label ?sl . ?o rdfs:label ?ol .
  FILTER(LANG(?sl)="" && LANG(?ol)="")
}' > /tmp/devkg_edges.tsv          # ~3s, ~11MB, ~255k rows incl. header
```

### Step B — run the algorithm (networkx)

Prerequisite: a Python with `networkx` (community detection uses the built-in
`nx.algorithms.community`, no extra package). If `python3 -c "import networkx"`
fails, activate a venv that has it before running (do not pip-install into
system Python).

```python
import csv, networkx as nx
DG = nx.MultiDiGraph()
with open("/tmp/devkg_edges.tsv") as f:
    r = csv.reader(f, delimiter="\t"); next(r, None)
    for row in r:
        if len(row) == 3:
            s, p, o = (c.strip().strip('"') for c in row)
            if s and o and s != o:
                DG.add_edge(s, o, pred=p)
UG = DG.to_undirected()

# shortest path (undirected reachability), with predicate labels per hop
path = nx.shortest_path(UG, "qdrant", "graphrag")
for a, b in zip(path, path[1:]):
    if DG.has_edge(a, b):   print(a, "-"+list(DG[a][b].values())[0]["pred"]+"->", b)
    elif DG.has_edge(b, a): print(a, "<-"+list(DG[b][a].values())[0]["pred"]+"-", b)

# other tools on the SAME graph object:
#   nx.pagerank(nx.DiGraph(DG))                         → true hubs (≠ raw degree)
#   nx.algorithms.community.greedy_modularity_communities(UG)  → topic clusters
#   nx.betweenness_centrality(nx.ego_graph(UG, "qdrant", 2), k=200)  → bridges
```

### Step C — resolve results back to provenance

Every path node / community member is an entity **label** — feed it straight
back into the ladder's Step 2 to get the message, session, platform, and
timestamp that asserted each hop. Topology finds the link; SPARQL proves it.

### Measured performance (plan around it)

| Operation | Cost | Notes |
|---|---|---|
| Export skeleton (Step A) | **~3.2s** | cache it; refresh only when the graph grows |
| Load into networkx (Step B) | **~5s** | 110k nodes / 250k edges |
| `shortest_path`, `pagerank`, `greedy_modularity_communities` | **sub-second** | run freely |
| `betweenness_centrality` full graph | **minutes** | AVOID; use `ego_graph` + small `k` (`k=200` on an 11.8k ego ≈ 80s) |

Default to shortest-path / PageRank / community. Run betweenness only on a
bounded ego-graph with a small `k`, and only when explicitly asked. Never run
an all-pairs or full-graph centrality on the whole skeleton.

### How to read algorithm results

- **Shortest path through a generic hub is a thin link.** A path like
  `A -enables-> rag <-isTypeOf- B` connects A and B only through a broad
  concept (`rag`). It does not mean A uses B; say "connected via `rag`".
- **PageRank ≠ degree.** Raw degree is dominated by mega-hubs (project names,
  generic terms like `agent` or `llm`). PageRank surfaces nodes that are
  structurally central, which degree misses.
- **Different communities = different contexts.** If A clusters with
  infrastructure entities and B with pipeline entities, they were discussed in
  different contexts, even when a path joins them.

Report topology honestly: "connected but in different communities" is a real,
useful finding — do not overstate a thin multi-hop link as a direct usage.

---

## Execution Pattern

```bash
curl -s -X POST 'http://localhost:3030/devkg/sparql' \
  -u admin:admin \
  -H 'Accept: application/sparql-results+json' \
  -H 'Content-Type: application/x-www-form-urlencoded' \
  --data-urlencode "query=YOUR_SPARQL_HERE" \
  | jq -r '.results.bindings[] | [.var1.value, .var2.value] | @tsv'
```

Escape inner double quotes (`\"`) inside the `--data-urlencode` value. Adjust
`jq` to your SELECT variables. Use `@tsv`. Always `LIMIT`.

## Prefixes (copy into every query)

```sparql
PREFIX rdf:     <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs:    <http://www.w3.org/2000/01/rdf-schema#>
PREFIX owl:     <http://www.w3.org/2002/07/owl#>
PREFIX prov:    <http://www.w3.org/ns/prov#>
PREFIX sioc:    <http://rdfs.org/sioc/ns#>
PREFIX skos:    <http://www.w3.org/2004/02/skos/core#>
PREFIX dcterms: <http://purl.org/dc/terms/>
PREFIX devkg:   <http://devkg.local/ontology#>
PREFIX data:    <http://devkg.local/data/>
PREFIX wd:      <http://www.wikidata.org/entity/>
```

---

## Schema Reference

### Classes

| Class | Parent | Description |
|-------|--------|-------------|
| `devkg:Session` | `prov:Activity`, `sioc:Forum` | A working session (conversation) |
| `devkg:Message` | `sioc:Post`, `prov:Entity` | A message in a session |
| `devkg:UserMessage` / `devkg:AssistantMessage` | `devkg:Message` | Human / AI message |
| `devkg:Entity` | `prov:Entity` | Extracted technical concept (label is lowercase) |
| `devkg:KnowledgeTriple` | — | Reified assertion with provenance |
| `devkg:Project` | `prov:Entity` | A development project |
| `devkg:Developer` / `devkg:AIModel` | `prov:Agent` | Who/what produced content |
| `devkg:Topic` | `skos:Concept` | Knowledge topic |
| `devkg:ToolCall` / `devkg:ToolResult` | legacy | May be absent in new ingests — do not rely on them |
| `devkg:CodeArtifact` | `prov:Entity`, `schema:SoftwareSourceCode` | Code file/snippet |

### Structural predicates

| Predicate | Domain → Range | Notes |
|-----------|---------------|-------|
| `devkg:tripleSubject` / `devkg:tripleObject` | KnowledgeTriple → Entity | Reified endpoints |
| `devkg:triplePredicateLabel` | KnowledgeTriple → string | One of the 24 predicates |
| `devkg:extractedFrom` | KnowledgeTriple → Message | **The provenance hook** |
| `devkg:extractedInSession` | KnowledgeTriple → Session | Session provenance |
| `devkg:usedInSession` | Message → Session | Membership |
| `devkg:hasParentMessage` | Message → Message | Thread structure (→ user prompt) |
| `devkg:mentionsTopic` | Message → Entity | Cheap topic index — good for probes |
| `devkg:belongsToProject` | Session → Project | Project membership |
| `prov:wasAssociatedWith` | Session → Developer/AIModel | Includes model provenance |

### Key datatype properties

| Property | On | Value |
|----------|----|-------|
| `rdfs:label` | Entity/Session/Project | Lowercase display name; lang-tagged duplicates exist → `FILTER(LANG(?l)="")` when projecting, or use exact untagged literals |
| `sioc:content` | Message | Text, truncated ~2000 chars at ingest |
| `dcterms:created` | Session/Message | ISO datetime |
| `devkg:hasSourcePlatform` | Session | `claude-code`, `pi-coding-agent`, `codex`, `cursor`, `chatgpt`, `deepseek`, `grok`, `warp` |
| `devkg:hasSourceFile` | Session | Logical path — normalize before Read (below) |
| `devkg:hasWorkingDirectory` | Session | Project directory |
| `owl:sameAs` | Entity | Wikidata URI (e.g. `wd:Q28865`) |

### Knowledge predicates (closed vocabulary, read from the ontology)

The ontology (`ontology/devkg.ttl`) is loaded in the graph, so read the
vocabulary from it instead of a hardcoded list. Before choosing predicates
for Step 1 or a `?pred IN (...)` filter, list them with their meaning and
standard mapping (24 rows, sub-second):

```sparql
PREFIX devkg: <http://devkg.local/ontology#>
PREFIX rdfs:  <http://www.w3.org/2000/01/rdf-schema#>
PREFIX owl:   <http://www.w3.org/2002/07/owl#>
SELECT ?pred ?comment ?super WHERE {
  ?p a owl:ObjectProperty ; rdfs:domain devkg:Entity ; rdfs:range devkg:Entity ;
     rdfs:comment ?comment .
  OPTIONAL { ?p rdfs:subPropertyOf ?super }
  BIND(STRAFTER(STR(?p), "#") AS ?pred)
} ORDER BY ?pred
```

Pick predicates by their `rdfs:comment` (e.g. "X is deployed on platform or
infrastructure Y" → `deployedOn`), not by guessing from the name.

To query by a standard vocabulary, follow `rdfs:subPropertyOf` — e.g. every
SKOS-related edge, whatever its devkg name:

```sparql
?p rdfs:subPropertyOf* skos:related .
?s ?p ?o .
```

Predicates are stored BOTH as direct Entity→Entity edges and as
`triplePredicateLabel` strings on reified nodes. Query the reified form when
you need provenance; the direct form for pure traversal.

---

## Resolving `hasSourceFile` to Disk (and pruned sources)

`hasSourceFile` is NOT always a real absolute path. Normalize before any `Read`:

| `hasSourceFile` prefix | Real on-disk location |
|---|---|
| `/Users/...` | absolute path — use as-is |
| `/claude-sessions/<munged>/<file>` | `~/.claude/projects/<munged>/<file>` |
| `/pi-sessions/<munged>/<file>` | `~/.pi/agent/sessions/<munged>/<file>` |
| `/codex-sessions/<path>` | `~/.codex/sessions/<path>` |
| `/cursor-sessions/projects/<slug>/...` | `~/.cursor/projects/<slug>/...` |

```bash
resolve_session_path() {
  local sf="$1" p=""
  case "$sf" in
    /Users/*)                    p="$sf" ;;
    /claude-sessions/*)          p="$HOME/.claude/projects/${sf#/claude-sessions/}" ;;
    /pi-sessions/*)              p="$HOME/.pi/agent/sessions/${sf#/pi-sessions/}" ;;
    /codex-sessions/*)           p="$HOME/.codex/sessions/${sf#/codex-sessions/}" ;;
    /cursor-sessions/projects/*) p="$HOME/.cursor/projects/${sf#/cursor-sessions/projects/}" ;;
    *)                           p="$sf" ;;
  esac
  local stem="${p%.jsonl}"
  if [ -f "$p" ];              then echo "FILE:$p";                   return; fi
  if [ -f "$stem" ];           then echo "FILE:$stem";                return; fi
  if [ -d "$stem/subagents" ]; then echo "SUBAGENTS:$stem/subagents"; return; fi
  if [ -d "$p/subagents" ];    then echo "SUBAGENTS:$p/subagents";    return; fi
  echo "PRUNED:$p"
}
```

**If `PRUNED`**, do NOT grep the filesystem. Re-query KnowledgeTriples for that
session via `extractedInSession` and reconstruct from labels + remaining
`sioc:content`.

---

## Stop / Continue

Thoroughness is optional — do **not** dig by default after good hits.

| Signal | Action |
|--------|--------|
| Step 1–2 returned usable edges + snippets | **Stop.** Answer with the evidence: triple, timestamp, platform, snippet. |
| Hits noisy or ambiguous | **Dig once** — refine tokens or add one exact-label constraint. |
| Snippets don't answer: need the reasoning, exact wording or the prompt | **Step 3** — exact message id → one record + its neighbors. |

Never run expansions or Wikidata enrichment by default after good provenance
hits. Drill down only when the snippets don't answer.

### Few-shot behavior

**Bad**
> "This was discussed in session `019ec5c4`."

**Good**
> `harness core --provides--> workflow state machine`, asserted on
> `2026-06-09T15:45` in a pi session in `Langgraph/langjun26`. The graph shows
> the harness was modeled as a workflow state machine; the adjacent message
> confirms the FSM abstraction decision. Source: `…/2026-06-09T14-57-21…jsonl`.

**Bad**
> One first query with five `CONTAINS` AND-ed, exact user phrasing, plus
> OPTIONALs and UNIONs — returns 0 rows or hangs.

**Good**
> Step 0 OR-probe finds real tokens → Step 1 exact-label edge query →
> Step 2 provenance → answer. Three sub-second queries.

---

## Specialized Templates (use after the ladder, when the question calls for it)

### T1. Cross-platform overlap — "what entities appear across tools?"

```sparql
SELECT ?label (COUNT(DISTINCT ?platform) AS ?n) WHERE {
  ?kt a devkg:KnowledgeTriple ;
      devkg:tripleSubject ?e ; devkg:extractedInSession ?sess .
  ?e rdfs:label ?label . FILTER(LANG(?label)="")
  ?sess devkg:hasSourcePlatform ?platform .
}
GROUP BY ?label HAVING(COUNT(DISTINCT ?platform) >= 3)
ORDER BY DESC(?n) LIMIT 20
```

### T2. Hub detection — "most connected entities"

```sparql
SELECT ?label (COUNT(?kt) AS ?deg) WHERE {
  { ?kt devkg:tripleSubject ?e } UNION { ?kt devkg:tripleObject ?e }
  ?e rdfs:label ?label . FILTER(LANG(?label)="")
}
GROUP BY ?label ORDER BY DESC(?deg) LIMIT 20
```

### T3. Wikidata enrichment — "what is X?" (federated)

```sparql
SELECT ?localLabel ?desc WHERE {
  ?e a devkg:Entity ; rdfs:label ?localLabel ; owl:sameAs ?wd .
  FILTER(LANG(?localLabel)="")
  SERVICE <https://query.wikidata.org/sparql> {
    ?wd <http://schema.org/description> ?desc .
    FILTER(LANG(?desc) = "en")
  }
} LIMIT 20
```

Bind `?e` via exact label first when enriching one entity. Only federate after
local resolution — never as a discovery step.

### T4. User prompt behind an assertion

```sparql
SELECT ?userContent ?asstCreated WHERE {
  ?s rdfs:label "ENTITY_LABEL" .
  ?kt devkg:tripleSubject ?s ; devkg:extractedFrom ?msg .
  ?msg devkg:hasParentMessage ?parent .
  OPTIONAL { ?parent sioc:content ?userContent }
  OPTIONAL { ?msg dcterms:created ?asstCreated }
} ORDER BY DESC(?asstCreated) LIMIT 10
```

### T5. Session insight pack — "summarize what session S knew"

Only on explicit request. Resolve the session URI first (via `hasSourceFile` or
timestamp), then:

```sparql
SELECT ?subj ?pred ?obj WHERE {
  ?kt devkg:extractedInSession <SESSION_URI> ;
      devkg:tripleSubject ?s ; devkg:triplePredicateLabel ?pred ;
      devkg:tripleObject ?o .
  ?s rdfs:label ?subj . ?o rdfs:label ?obj .
  FILTER(LANG(?subj)="" && LANG(?obj)="")
} LIMIT 100
```

---

## Wikidata Traversal (after local resolution)

Many entities carry `owl:sameAs` links to Wikidata QIDs. Cross into Wikidata's
public endpoint to learn what the local graph does not hold: kinds,
alternatives, categories, disambiguation.

**Endpoint:** `https://query.wikidata.org/sparql` (same pattern as local, plus a
User-Agent header):

```bash
curl -s -X POST 'https://query.wikidata.org/sparql' \
  -H 'Accept: application/sparql-results+json' \
  -H 'User-Agent: DevKG/1.0' \
  --data-urlencode "query=YOUR_SPARQL_HERE" \
  | jq -r '...'
```

**Rate limits:** ~60 requests/minute anonymous. Add a 1-second delay between
queries in batch lookups.

### Workflow: Local → Wikidata → back to Local

1. **Start local:** climb the ladder to the exact entity URI.
2. **Get QID:** read its `owl:sameAs` Wikidata URI (as in T3).
3. **Cross to Wikidata:** use the QID in W1–W6.
4. **Come back:** use what you learned to ask better local queries (e.g. a
   discovered peer → does it exist locally?).

### W1. Entity properties — "what does Wikidata know about QID?"

```sparql
SELECT ?propLabel ?valLabel WHERE {
  wd:QID ?p ?val .
  ?prop wikibase:directClaim ?p .
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en" }
} LIMIT 30
```

Key properties: `instance of` (P31), `subclass of` (P279), `has use` (P366),
`programmed in` (P277), `uses` (P2283), `part of` (P361).

### W2. Peer discovery — "what else is the same kind of thing as X?"

Finds X's `instance of` class, then other instances of it: alternatives and
competitors.

```sparql
SELECT ?peerLabel ?peerDescription WHERE {
  wd:QID wdt:P31 ?class .
  ?peer wdt:P31 ?class .
  FILTER(?peer != wd:QID)
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en" }
} LIMIT 20
```

If the class is too broad (e.g. "type of chemical entity"), use a more specific
property from W1 instead of P31.

### W3. Disambiguation — "is this the right entity?"

Fetch the description before trusting an `owl:sameAs` link on an ambiguous label.

```sparql
SELECT ?label ?description WHERE {
  wd:QID rdfs:label ?label .
  wd:QID schema:description ?description .
  FILTER(LANG(?label) = "en")
  FILTER(LANG(?description) = "en")
}
```

### W4. Broader categories — "what category tree does X belong to?"

```sparql
SELECT ?classLabel ?superClassLabel WHERE {
  wd:QID wdt:P31 ?class .
  ?class wdt:P279* ?superClass .
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en" }
} LIMIT 20
```

### W5. Relationship bridge — "how do X and Y connect in Wikidata?"

For two linked entities with no local connection. Direct link first:

```sparql
SELECT ?propLabel WHERE {
  wd:QID_X ?p wd:QID_Y .
  ?prop wikibase:directClaim ?p .
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en" }
}
```

Then 2-hop:

```sparql
SELECT ?propLabel1 ?midLabel ?propLabel2 WHERE {
  wd:QID_X ?p1 ?mid .
  ?mid ?p2 wd:QID_Y .
  ?prop1 wikibase:directClaim ?p1 .
  ?prop2 wikibase:directClaim ?p2 .
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en" }
} LIMIT 10
```

### W6. Batch QID lookup — "enrich many linked entities at once"

**Step 1 (local):** collect QIDs (bound the set first; never pull all).

```sparql
SELECT ?label (REPLACE(STR(?wikidata), "http://www.wikidata.org/entity/", "") AS ?qid) WHERE {
  ?e a devkg:Entity ; rdfs:label ?label ; owl:sameAs ?wikidata .
  FILTER(LANG(?label) = "")
  FILTER(STRSTARTS(STR(?wikidata), "http://www.wikidata.org"))
} LIMIT 50
```

**Step 2 (Wikidata):** classes for many QIDs in one request:

```sparql
SELECT ?item ?itemLabel ?classLabel WHERE {
  VALUES ?item { wd:QID_1 wd:QID_2 wd:QID_3 }
  ?item wdt:P31 ?class .
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en" }
}
```

### When to use Wikidata

| Question | Local enough? | Wikidata? |
|---|---|---|
| "What does X integrate with?" | Yes (ladder) | No |
| "What kind of thing is X?" | Maybe (`isTypeOf`) | **Yes** (W1, W4) |
| "What are alternatives to X?" | Maybe (`alternativeTo`) | **Yes** (W2) |
| "Is this the right entity?" | No | **Yes** (W3) |
| "How does X relate to Y globally?" | No | **Yes** (W5) |
| "What language is X written in?" | Maybe | **Yes** (W1 → P277) |

---

## Fallback Rule

Grep is a last resort, used only if (a) Fuseki is unreachable, or (b) the full
ladder — including a Step 0 probe with generous synonyms — returned nothing:

```bash
grep -rli "keyword" ~/.claude/projects ~/.pi/agent/sessions ~/.cursor/projects 2>/dev/null | head -20
```

State explicitly that the answer is grep-based, not graph-backed. Never claim
graph provenance without querying the graph.

## Result Formatting

Present SPARQL results as compact markdown tables. Lead with the answer and its
evidence (triple + timestamp + platform), not with file paths. Never dump raw
JSON.
