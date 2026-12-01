#!/usr/bin/env python3
"""
Wikidata entity linking for DevKG.

Links extracted entities from the knowledge graph to Wikidata,
creating owl:sameAs triples. Supports SQLite caching, alias
normalization, and batch mode from .ttl files.

Usage:
    # Text file mode (original)
    python -m pipeline.link_entities entities.txt output.ttl

    # Batch mode from .ttl files
    python -m pipeline.link_entities --input output/*.ttl --output output/wikidata_links.ttl

Dependencies:
    pip install qwikidata rdflib requests
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict

import requests
from qwikidata.linked_data_interface import get_entity_dict_from_api
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF, OWL, RDFS, SKOS, DCTERMS

from pipeline.common import DEVKG, DATA, WD, entity_uri, create_graph

# ---------------------------------------------------------------------------
# Agentic linker (lazy import)
# ---------------------------------------------------------------------------

_agentic_initialized = False


def _ensure_agentic_init():
    """Initialize agentic linker (dotenv loaded by agentic_linker_langgraph on import)."""
    global _agentic_initialized
    if not _agentic_initialized:
        import pipeline.agentic_linker_langgraph  # noqa: F401 — triggers dotenv load
        _agentic_initialized = True


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CONFIDENCE_THRESHOLD = 0.7

ALIASES_FILE = Path(__file__).parent / "entity_aliases.json"
_CACHE_DIR = Path(__file__).parent / "cache"
_CACHE_DIR.mkdir(exist_ok=True)
CACHE_DB = _CACHE_DIR / "entity_cache.db"

TECH_KEYWORDS = [
    'software', 'database', 'framework', 'library', 'programming',
    'language', 'tool', 'platform', 'application', 'system',
    'service', 'api', 'protocol', 'standard', 'specification',
    'technology', 'infrastructure', 'container', 'orchestration',
]

HEADERS = {
    'User-Agent': 'DevKG-EntityLinker/1.0 (https://github.com/devkg/research) Python/requests'
}

# ---------------------------------------------------------------------------
# Pre-filter: reject garbage entities before Wikidata linking
# ---------------------------------------------------------------------------

# Known-good short terms that bypass ALL filters
_WHITELIST = frozenset({
    'ai', 'ui', 'db', 'os', 'ip', 'ci', 'cd', 'js', 'ts', 'go', 'ml',
    'api', 'sdk', 'sql', 'css', 'jwt', 'ssh', 'ssl', 'tls', 'dns', 'cdn',
    'gpu', 'cpu', 'ram', 'ssd', 'hdd', 'cli', 'gui', 'ide', 'nlp', 'llm',
    'rag', 'rdf', 'owl', 'uri', 'url', 'xml', 'csv', 'pdf', 'svg', 'png',
    'gif', 'npm', 'pip', 'git', 'aws', 'gcp', 'mcp', 'rpa',
})

# File extensions to reject
_FILE_EXT_RE = re.compile(
    r'^[\w./-]+\.'
    r'(?:ts|tsx|js|jsx|py|json|yaml|yml|css|html|md|sql|sh|env|db|sqlite|txt|'
    r'png|csv|jsonl|xml|toml|lock|cfg|ini|log|ttl|rdf|sparql|ipynb|whl|gz|'
    r'tar|zip|pyc|appimage|dmg|exe|npz|rq)$',
    re.IGNORECASE,
)

# Medical/ICD codes: single letter + 2+ digits, or letter(s)_digits_digits
_MEDICAL_CODE_RE = re.compile(r'^[a-z]\d{2,}', re.IGNORECASE)
_MEDICAL_CODE2_RE = re.compile(r'^[a-z]+_\d{3}_\d{3}$', re.IGNORECASE)

# snake_case with 3+ segments
_SNAKE_3_RE = re.compile(r'^[a-z][a-z0-9]*(_[a-z0-9]+){2,}$')

# Internal protocol codes: word_digits
_PROTO_CODE_RE = re.compile(r'^[a-z]+_\d+$', re.IGNORECASE)

# Starts with special chars
_SPECIAL_START_RE = re.compile(r'^[#@$*!~.:]+')
_CLI_FLAG_RE = re.compile(r'^--')

# Numeric-prefixed phrases
_NUMERIC_PREFIX_RE = re.compile(r'^\d+\s')

# Version/decimal strings starting with digit
_VERSION_RE = re.compile(r'^\d+\.\d')

# Code syntax: brackets
_BRACKET_RE = re.compile(r'[\[\]]')

# Function calls: parentheses
_PAREN_RE = re.compile(r'[()]')

# npm scoped packages
_NPM_SCOPE_RE = re.compile(r'^@.+/')

# CSS dimensions
_CSS_DIM_RE = re.compile(r'\d+(?:px|vh|vw|em|rem|pt|%)\b', re.IGNORECASE)

# Percentage values
_PERCENT_RE = re.compile(r'\d+%')

# Paths with 2+ segments
_PATH_RE = re.compile(r'(?:^|[^a-zA-Z])[a-zA-Z0-9_./-]+/[a-zA-Z0-9_./-]+/[a-zA-Z0-9_./-]+')
_PATH_SIMPLE_RE = re.compile(r'^[a-zA-Z0-9_./-]+/[a-zA-Z0-9_./-]+$')

# Two-char whitelist (others are too ambiguous)
_TWO_CHAR_WHITELIST = frozenset({
    'ai', 'ui', 'db', 'os', 'ip', 'ci', 'cd', 'js', 'ts', 'go', 'ml',
})


def is_linkable_entity(label: str) -> bool:
    """Second-level pre-filter: reject garbage entities before Wikidata linking.

    Returns True if the entity should be sent to the linker, False if it should
    be skipped. Designed to catch entities that slipped past the first-level
    extraction filter (triple_extraction.py).
    """
    s = label.strip()
    low = s.lower()

    # Empty
    if not s:
        return False

    # Whitelist bypass
    if low in _WHITELIST:
        return True

    # 1. Filenames with extensions
    if _FILE_EXT_RE.match(low):
        return False

    # 5. Starts with special chars (before other checks since many patterns start with these)
    if _SPECIAL_START_RE.match(s) or _CLI_FLAG_RE.match(s):
        return False

    # 6. Numeric-prefixed phrases
    if _NUMERIC_PREFIX_RE.match(s):
        return False

    # 7. Version/decimal strings
    if _VERSION_RE.match(s):
        return False

    # 8. Two-char noise
    if len(low) == 2 and low.isalpha() and low not in _TWO_CHAR_WHITELIST:
        return False

    # Single char
    if len(s) == 1:
        return False

    # 9. Code syntax: brackets
    if _BRACKET_RE.search(s):
        return False

    # 10. Function calls: parentheses
    if _PAREN_RE.search(s):
        return False

    # 11. npm scoped packages
    if _NPM_SCOPE_RE.match(s):
        return False

    # 12. CSS dimensions
    if _CSS_DIM_RE.search(s):
        return False

    # 13. Percentage values
    if _PERCENT_RE.search(s):
        return False

    # 14. Paths with 2+ segments
    if _PATH_RE.search(s) or _PATH_SIMPLE_RE.match(s):
        return False

    # 2. Medical/ICD codes (check after whitelist to avoid rejecting 'ai' etc.)
    # Only reject if the ENTIRE string is a code-like pattern
    if len(low) <= 6 and _MEDICAL_CODE_RE.match(low) and not low.isalpha():
        return False
    if _MEDICAL_CODE2_RE.match(low):
        return False

    # 3. snake_case with 3+ segments
    if _SNAKE_3_RE.match(low):
        return False

    # 4. Internal protocol codes: word_digits
    if _PROTO_CODE_RE.match(low):
        return False

    # Dotfiles and dot-prefixed paths
    if low.startswith('.'):
        return False

    # Glob patterns
    if '*' in s:
        return False

    # Pure numeric
    if s.replace('.', '').replace('-', '').isdigit():
        return False

    # Strings with = (config-like: key=value)
    if '=' in s and len(s.split()) <= 2:
        return False

    # Single punctuation char or single flag like -v
    if len(s) <= 2 and not s[0].isalnum():
        return False

    # Quoted strings (starts with quote)
    if s.startswith("'") or s.startswith('"'):
        return False

    # Lone punctuation words: "% character", "& prefix"
    if s[0] in '%&' and len(s.split()) <= 2:
        return False

    # Dimension-like: 1184x864, 768x1344
    if re.match(r'^\d+x\d+', s):
        return False

    return True


# ---------------------------------------------------------------------------
# Alias normalization
# ---------------------------------------------------------------------------

def load_aliases() -> Dict[str, str]:
    """Load alias mappings from entity_aliases.json."""
    if not ALIASES_FILE.exists():
        return {}
    with open(ALIASES_FILE) as f:
        return json.load(f)


def normalize_label(label: str, aliases: Dict[str, str]) -> str:
    """Normalize an entity label through alias mapping.

    Returns the canonical form if found, otherwise the original label
    (lowercased and stripped).
    """
    key = label.strip().lower()
    return aliases.get(key, label.strip())

# ---------------------------------------------------------------------------
# SQLite cache
# ---------------------------------------------------------------------------

def init_cache(db_path: Path = CACHE_DB) -> sqlite3.Connection:
    """Create / open the entity cache database."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS wikidata_cache (
            label TEXT PRIMARY KEY,
            qid TEXT,
            description TEXT,
            confidence REAL,
            last_queried TEXT
        )
    """)
    conn.commit()
    return conn


def cache_get(conn: sqlite3.Connection, label: str) -> Optional[Dict]:
    """Look up a cached Wikidata result. Returns None on miss."""
    row = conn.execute(
        "SELECT qid, description, confidence FROM wikidata_cache WHERE label = ?",
        (label.lower(),),
    ).fetchone()
    if row is None:
        return None
    qid, description, confidence = row
    if qid is None:
        # Previously searched but not found
        return {"qid": None, "description": None, "confidence": 0.0}
    return {"qid": qid, "description": description, "confidence": confidence}


def cache_put(
    conn: sqlite3.Connection,
    label: str,
    qid: Optional[str],
    description: Optional[str],
    confidence: float,
) -> None:
    """Insert or replace a cache entry."""
    conn.execute(
        """INSERT OR REPLACE INTO wikidata_cache
           (label, qid, description, confidence, last_queried)
           VALUES (?, ?, ?, ?, ?)""",
        (label.lower(), qid, description, confidence,
         datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()

# ---------------------------------------------------------------------------
# Wikidata API
# ---------------------------------------------------------------------------

def search_wikidata(entity_name: str, max_results: int = 5) -> List[Dict]:
    """Search Wikidata for entity by name using wbsearchentities API."""
    try:
        url = "https://www.wikidata.org/w/api.php"
        params = {
            'action': 'wbsearchentities',
            'search': entity_name,
            'language': 'en',
            'format': 'json',
            'limit': max_results,
        }

        # Rate limiting: 1 request per second
        time.sleep(1)

        response = requests.get(url, params=params, headers=HEADERS, timeout=10)
        response.raise_for_status()
        data = response.json()

        results = []
        for item in data.get('search', []):
            results.append({
                'id': item['id'],
                'label': item.get('label', ''),
                'description': item.get('description', ''),
                'aliases': item.get('aliases', []),
            })
        return results
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 403:
            print("Rate limit or blocked by Wikidata API. Waiting 5s...", file=sys.stderr)
            time.sleep(5)
        print(f"Error searching {entity_name}: {e}", file=sys.stderr)
        return []
    except Exception as e:
        print(f"Error searching {entity_name}: {e}", file=sys.stderr)
        return []


def select_best_match(entity_name: str, results: List[Dict]) -> Optional[Dict]:
    """Heuristic to select best Wikidata match for a tech entity.

    Priority: exact label match > alias match > tech keyword in description > first result.
    """
    if not results:
        return None

    name_lower = entity_name.lower()

    # Exact label match
    for r in results:
        if r['label'].lower() == name_lower:
            return r

    # Alias match
    for r in results:
        if any(alias.lower() == name_lower for alias in r.get('aliases', [])):
            return r

    # Tech keywords in description
    for r in results:
        desc = r.get('description', '').lower()
        if any(kw in desc for kw in TECH_KEYWORDS):
            return r

    return results[0]

# ---------------------------------------------------------------------------
# Entity extraction from .ttl files
# ---------------------------------------------------------------------------

def extract_entities_from_ttl(ttl_paths: List[str]) -> tuple:
    """Extract unique entity labels from .ttl files.

    Finds all resources with rdf:type devkg:Entity and rdfs:label,
    deduplicates, and returns (sorted_labels, session_counts) where
    session_counts maps each label to the number of distinct .ttl files
    it appears in.
    """
    from collections import defaultdict

    # label -> set of file paths where it appears
    label_sessions: Dict[str, set] = defaultdict(set)

    for path in ttl_paths:
        g = Graph()
        try:
            g.parse(path, format='turtle')
        except Exception as e:
            print(f"Warning: could not parse {path}: {e}", file=sys.stderr)
            continue

        for entity_node in g.subjects(RDF.type, DEVKG.Entity):
            for label_lit in g.objects(entity_node, RDFS.label):
                label = str(label_lit).strip()
                label_sessions[label].add(path)

    labels = sorted(label_sessions.keys())
    session_counts = {label: len(paths) for label, paths in label_sessions.items()}
    return labels, session_counts


def extract_entity_contexts(ttl_paths: List[str]) -> Dict[str, str]:
    """Extract neighboring triple context for each entity from .ttl files.

    For each entity, collects the triples it participates in (as subject or
    object) from reified KnowledgeTriple nodes. Returns a dict mapping
    lowercased entity labels to a context string like:
        'appears in triples: "clinical protocol hasPart condition", ...'

    This context helps the Wikidata linker disambiguate generic labels.
    """
    from collections import defaultdict

    # label -> set of "subject predicate object" strings
    entity_triples: Dict[str, set] = defaultdict(set)

    for path in ttl_paths:
        g = Graph()
        try:
            g.parse(path, format='turtle')
        except Exception as e:
            print(f"Warning: could not parse {path}: {e}", file=sys.stderr)
            continue

        # Walk all KnowledgeTriple nodes and collect (subject_label, pred, object_label)
        for triple_node in g.subjects(RDF.type, DEVKG.KnowledgeTriple):
            pred_label = None
            subj_label = None
            obj_label = None

            for p in g.objects(triple_node, DEVKG.triplePredicateLabel):
                pred_label = str(p)
                break
            for s in g.objects(triple_node, DEVKG.tripleSubject):
                for sl in g.objects(s, RDFS.label):
                    subj_label = str(sl).strip()
                    break
                break
            for o in g.objects(triple_node, DEVKG.tripleObject):
                for ol in g.objects(o, RDFS.label):
                    obj_label = str(ol).strip()
                    break
                break

            if subj_label and pred_label and obj_label:
                triple_str = f"{subj_label} {pred_label} {obj_label}"
                entity_triples[subj_label.lower()].add(triple_str)
                entity_triples[obj_label.lower()].add(triple_str)

    # Build context strings (limit to 5 triples to keep prompt short)
    MAX_CONTEXT_TRIPLES = 5
    contexts = {}
    for label, triples in entity_triples.items():
        sample = sorted(triples)[:MAX_CONTEXT_TRIPLES]
        quoted = ", ".join(f'"{t}"' for t in sample)
        contexts[label] = f"appears in knowledge triples: {quoted}"

    return contexts

# ---------------------------------------------------------------------------
# Core linking logic
# ---------------------------------------------------------------------------

DEFAULT_WORKERS = 8
DEFAULT_MAX_AGENTIC_CALLS = 25


def _entity_contexts_from_graph(g: Graph) -> Dict[str, str]:
    """Build disambiguation context strings from KnowledgeTriple nodes in a graph."""
    from collections import defaultdict

    entity_triples: Dict[str, set] = defaultdict(set)
    for triple_node in g.subjects(RDF.type, DEVKG.KnowledgeTriple):
        pred_label = None
        subj_label = None
        obj_label = None

        for p in g.objects(triple_node, DEVKG.triplePredicateLabel):
            pred_label = str(p)
            break
        for s in g.objects(triple_node, DEVKG.tripleSubject):
            for sl in g.objects(s, RDFS.label):
                subj_label = str(sl).strip()
                break
            break
        for o in g.objects(triple_node, DEVKG.tripleObject):
            for ol in g.objects(o, RDFS.label):
                obj_label = str(ol).strip()
                break
            break

        if subj_label and pred_label and obj_label:
            triple_str = f"{subj_label} {pred_label} {obj_label}"
            entity_triples[subj_label.lower()].add(triple_str)
            entity_triples[obj_label.lower()].add(triple_str)

    contexts = {}
    for label, triples in entity_triples.items():
        sample = sorted(triples)[:5]
        quoted = ", ".join(f'"{t}"' for t in sample)
        contexts[label] = f"appears in knowledge triples: {quoted}"
    return contexts


def link_entities_into_graph(
    graph: Graph,
    *,
    max_workers: int = DEFAULT_WORKERS,
    max_agentic_calls: int = DEFAULT_MAX_AGENTIC_CALLS,
    agentic: bool = True,
    trace_metadata: dict[str, object] | None = None,
) -> dict:
    """Add Wikidata owl:sameAs triples to an in-memory session graph (cache-first).

    Phase 1: SQLite cache lookups — no LLM calls.
    Phase 2: Parallel agentic linker for cache misses (capped per invocation).

    ``trace_metadata`` is attached to every agentic linker run as provenance
    (source_platform, session_id, source_file, project). It is copied per
    entity call with an added ``entity`` field.

    Returns stats dict with cache_hits, linked, negative_cache_hits, agentic_calls, skipped.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    stats = {
        "cache_hits": 0,
        "linked": 0,
        "negative_cache_hits": 0,
        "agentic_calls": 0,
        "skipped": 0,
        "already_linked": 0,
    }

    # Collect entity labels; skip those already linked to Wikidata
    labels: set[str] = set()
    for entity_node in graph.subjects(RDF.type, DEVKG.Entity):
        if any(graph.triples((entity_node, OWL.sameAs, None))):
            stats["already_linked"] += 1
            continue
        for label_lit in graph.objects(entity_node, RDFS.label):
            labels.add(str(label_lit).strip())
            break

    if not labels:
        return stats

    aliases = load_aliases()
    cache_conn = init_cache()
    contexts = _entity_contexts_from_graph(graph) if agentic else {}
    cache_misses: list[tuple[str, URIRef]] = []

    try:
        for raw_label in labels:
            label = normalize_label(raw_label, aliases)
            if not is_linkable_entity(label):
                stats["skipped"] += 1
                continue

            uri = entity_uri(label)
            cached = cache_get(cache_conn, label)
            if cached is not None:
                if cached.get("qid") and cached.get("confidence", 0) >= CONFIDENCE_THRESHOLD:
                    graph.add((uri, OWL.sameAs, WD[cached["qid"]]))
                    stats["cache_hits"] += 1
                    stats["linked"] += 1
                else:
                    stats["negative_cache_hits"] += 1
                continue

            cache_misses.append((label, uri))

        if cache_misses and agentic and max_agentic_calls > 0:
            _ensure_agentic_init()
            to_resolve = cache_misses[:max_agentic_calls]
            if len(cache_misses) > max_agentic_calls:
                stats["skipped"] += len(cache_misses) - max_agentic_calls

            with ThreadPoolExecutor(max_workers=min(max_workers, len(to_resolve))) as executor:
                future_to_info = {
                    executor.submit(
                        _agentic_link_one,
                        label,
                        contexts.get(label.lower(), "developer knowledge graph entity"),
                        trace_metadata,
                    ): (label, uri)
                    for label, uri in to_resolve
                }

                for future in as_completed(future_to_info):
                    label, uri = future_to_info[future]
                    stats["agentic_calls"] += 1
                    try:
                        _, qid, confidence, description, _reasoning, _elapsed = future.result()
                        if qid and qid.lower() not in ("none", "error", ""):
                            cache_put(cache_conn, label, qid, description, confidence)
                            if confidence >= CONFIDENCE_THRESHOLD:
                                graph.add((uri, OWL.sameAs, WD[qid]))
                                stats["linked"] += 1
                        else:
                            cache_put(cache_conn, label, None, None, 0.0)
                            stats["negative_cache_hits"] += 1
                    except Exception:
                        cache_put(cache_conn, label, None, None, 0.0)
                        stats["negative_cache_hits"] += 1
    finally:
        cache_conn.close()

    return stats


def _agentic_link_one(
    label: str,
    context: str = "developer knowledge graph entity",
    trace_metadata: dict[str, object] | None = None,
) -> tuple:
    """Call the agentic linker for a single entity. Thread-safe (no shared state).

    ``trace_metadata`` is forwarded to the linker run as Langfuse provenance.

    Returns (label, qid, confidence, description, reasoning, elapsed) or
    (label, None, 0.0, None, error_msg, 0.0) on failure.
    """
    from pipeline.agentic_linker_langgraph import link_entity as agentic_link_entity
    try:
        match_result, elapsed = agentic_link_entity(
            label, context=context, trace_metadata=trace_metadata
        )
        return (label, match_result.qid, match_result.confidence,
                match_result.description, match_result.reasoning, elapsed)
    except Exception as e:
        return (label, None, 0.0, None, str(e), 0.0)


def _heuristic_link_one(label: str) -> tuple:
    """Call the heuristic linker for a single entity. Thread-safe.

    Returns (label, qid, confidence, description, aliases_list, ambiguous_qids).
    """
    results = search_wikidata(label)
    match = select_best_match(label, results)

    if not match:
        return (label, None, 0.0, None, [], [])

    qid = match['id']
    description = match.get('description', 'N/A')

    if match['label'].lower() == label.lower():
        confidence = 1.0
    elif any(kw in match.get('description', '').lower() for kw in TECH_KEYWORDS):
        confidence = 0.8
    else:
        confidence = 0.5

    alias_labels = match.get('aliases', [])[:5]

    tech_matches = [r for r in results if any(
        kw in r.get('description', '').lower() for kw in TECH_KEYWORDS
    )]
    ambiguous_qids = [r['id'] for r in tech_matches] if len(tech_matches) > 1 else []

    return (label, qid, confidence, description, alias_labels, ambiguous_qids)


def link_entity_list(
    entity_labels: List[str],
    output_file: str,
    aliases: Dict[str, str],
    cache_conn: sqlite3.Connection,
    verbose: bool = True,
    agentic: bool = True,
    max_workers: int = DEFAULT_WORKERS,
    entity_contexts: Optional[Dict[str, str]] = None,
) -> None:
    """Link a list of entity labels to Wikidata and write RDF output.

    When agentic=True (default), uses the LangGraph ReAct agent for
    disambiguation. When False, falls back to heuristic matching.

    Cache misses are resolved in parallel using a thread pool (default 8 workers).
    Cache reads/writes and RDF graph writes remain sequential.

    Args:
        entity_contexts: Optional dict mapping lowercased entity labels to
            context strings derived from neighboring triples. Passed to the
            agentic linker to help disambiguate generic labels.
    """
    from collections import defaultdict
    from concurrent.futures import ThreadPoolExecutor, as_completed

    g = create_graph()
    g.bind("wd", WD)
    g.bind("skos", SKOS)

    linked = 0
    unlinked = 0
    low_confidence = 0
    cached_hits = 0
    filtered_count = 0
    ambiguous = []
    linked_pairs = []  # (uri, qid) for deduplication

    if verbose:
        mode = "agentic (LangGraph)" if agentic else "heuristic"
        print(f"Processing {len(entity_labels)} entities (mode: {mode}, workers: {max_workers})...")

    # --- Phase 0.5: Pre-filter garbage entities ---
    linkable_labels = []
    for raw_label in entity_labels:
        label = normalize_label(raw_label, aliases)
        if not is_linkable_entity(label):
            filtered_count += 1
            if verbose:
                print(f"  [skipped] {label} — filtered (garbage)")
            continue
        linkable_labels.append(raw_label)

    if verbose:
        print(f"Pre-filter: {filtered_count} filtered, {len(linkable_labels)} passed")

    # --- Phase 1: Process cache hits sequentially, collect misses ---
    cache_misses = []  # (raw_label, label, uri)

    for raw_label in linkable_labels:
        label = normalize_label(raw_label, aliases)
        if label != raw_label and verbose:
            print(f"  alias: '{raw_label}' -> '{label}'")

        uri = entity_uri(label)
        g.add((uri, RDF.type, DEVKG.Entity))
        g.add((uri, RDFS.label, Literal(label, lang='en')))

        cached = cache_get(cache_conn, label)
        if cached is not None:
            cached_hits += 1
            if cached["qid"]:
                confidence = cached.get("confidence", 0.5)
                if confidence >= CONFIDENCE_THRESHOLD:
                    wd_uri = WD[cached["qid"]]
                    g.add((uri, OWL.sameAs, wd_uri))
                    g.add((uri, DCTERMS.description, Literal(cached["description"], lang='en')))
                    linked += 1
                    linked_pairs.append((uri, cached["qid"]))
                    if verbose:
                        print(f"  [cache] {label}: {cached['qid']} (conf={confidence:.2f})")
                else:
                    low_confidence += 1
                    if verbose:
                        print(f"  [cache] {label}: {cached['qid']} below threshold (conf={confidence:.2f})", file=sys.stderr)
            else:
                unlinked += 1
                if verbose:
                    print(f"  [cache] {label}: not found")
        else:
            cache_misses.append((raw_label, label, uri))

    if verbose:
        print(f"\nCache: {cached_hits} hits, {len(cache_misses)} misses to resolve")

    if not cache_misses:
        # All from cache, skip to dedup + write
        pass
    elif agentic:
        # --- Phase 2a: Parallel agentic linking ---
        if verbose:
            print(f"Launching {max_workers} parallel agent workers for {len(cache_misses)} entities...\n")

        label_to_uri = {label: uri for _, label, uri in cache_misses}
        labels_to_link = [label for _, label, _ in cache_misses]
        _contexts = entity_contexts or {}

        completed = 0
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_label = {
                executor.submit(
                    _agentic_link_one, label,
                    _contexts.get(label.lower(), "developer knowledge graph entity"),
                ): label
                for label in labels_to_link
            }

            for future in as_completed(future_to_label):
                label = future_to_label[future]
                uri = label_to_uri[label]
                completed += 1

                result_label, qid, confidence, description, reasoning, elapsed = future.result()

                if verbose:
                    status = f"{qid} conf={confidence:.2f}" if qid and qid.lower() not in ("none", "error", "") else "none"
                    reasoning_short = (reasoning or "")[:80]
                    print(f"  [{completed}/{len(cache_misses)}] {label}: {status} ({elapsed:.1f}s) — {reasoning_short}")

                if qid and qid.lower() not in ("none", "error", ""):
                    if confidence >= CONFIDENCE_THRESHOLD:
                        wd_uri = WD[qid]
                        g.add((uri, OWL.sameAs, wd_uri))
                        g.add((uri, DCTERMS.description, Literal(description, lang='en')))
                        linked += 1
                        linked_pairs.append((uri, qid))
                    else:
                        low_confidence += 1
                        print(f"  [low-conf] {label} -> {qid} conf={confidence:.2f}, skipped", file=sys.stderr)

                    cache_put(cache_conn, label, qid, description, confidence)
                else:
                    cache_put(cache_conn, label, None, None, 0.0)
                    unlinked += 1
    else:
        # --- Phase 2b: Parallel heuristic linking ---
        if verbose:
            print(f"Launching {max_workers} parallel heuristic workers for {len(cache_misses)} entities...\n")

        label_to_uri = {label: uri for _, label, uri in cache_misses}
        labels_to_link = [label for _, label, _ in cache_misses]

        completed = 0
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_label = {
                executor.submit(_heuristic_link_one, label): label
                for label in labels_to_link
            }

            for future in as_completed(future_to_label):
                label = future_to_label[future]
                uri = label_to_uri[label]
                completed += 1

                result_label, qid, confidence, description, alias_labels, ambiguous_qids = future.result()

                if qid:
                    if confidence >= CONFIDENCE_THRESHOLD:
                        wd_uri = WD[qid]
                        g.add((uri, OWL.sameAs, wd_uri))
                        g.add((uri, DCTERMS.description, Literal(description, lang='en')))
                        linked += 1
                        linked_pairs.append((uri, qid))

                        for alias in alias_labels:
                            g.add((uri, SKOS.altLabel, Literal(alias, lang='en')))
                    else:
                        low_confidence += 1
                        print(f"  [low-conf] {label} -> {qid} conf={confidence:.2f}, skipped", file=sys.stderr)

                    cache_put(cache_conn, label, qid, description, confidence)

                    if verbose:
                        print(f"  [{completed}/{len(cache_misses)}] {label}: {qid} (conf={confidence:.2f})")

                    if ambiguous_qids:
                        ambiguous.append((label, qid, ambiguous_qids))
                else:
                    cache_put(cache_conn, label, None, None, 0.0)
                    unlinked += 1
                    if verbose:
                        print(f"  [{completed}/{len(cache_misses)}] {label}: not found")

    # --- Phase 3: Entity deduplication (entities sharing the same QID) ---
    qid_to_uris = defaultdict(list)
    for entity_uri_val, qid in linked_pairs:
        qid_to_uris[qid].append(entity_uri_val)

    dedup_count = 0
    for qid, uris in qid_to_uris.items():
        if len(uris) > 1:
            canonical = uris[0]
            for other in uris[1:]:
                g.add((other, OWL.sameAs, canonical))
                dedup_count += 1
                if verbose:
                    print(f"\n  [dedup] {other} == {canonical} (both {qid})")

    # Write output
    with open(output_file, 'w') as f:
        f.write(g.serialize(format='turtle'))

    if verbose:
        total = len(entity_labels)
        linkable = len(linkable_labels)
        print(f"\n{'='*60}")
        print(f"Summary")
        print(f"{'='*60}")
        print(f"Total entities:    {total}")
        print(f"Pre-filtered:      {filtered_count} ({filtered_count/total*100:.1f}%)" if total else "")
        print(f"Linkable:          {linkable} ({linkable/total*100:.1f}%)" if total else "")
        print(f"Linked:            {linked} ({linked/linkable*100:.1f}%)" if linkable else "")
        print(f"Unlinked:          {unlinked} ({unlinked/linkable*100:.1f}%)" if linkable else "")
        print(f"Low confidence:    {low_confidence}")
        print(f"Cache hits:        {cached_hits}")
        print(f"Deduplicated:      {dedup_count}")

        if not agentic and ambiguous:
            print(f"Ambiguous:         {len(ambiguous)}")
            print(f"\n{'='*60}")
            print("Ambiguous matches (manual review recommended):")
            print(f"{'='*60}")
            for entity, selected_qid, all_qids in ambiguous:
                print(f"  {entity}: selected {selected_qid}")
                other = [q for q in all_qids if q != selected_qid]
                if other:
                    print(f"    Other candidates: {', '.join(other[:3])}")

        print(f"\nOutput: {output_file}")

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Link DevKG entities to Wikidata (owl:sameAs triples).",
    )
    parser.add_argument(
        "entity_file", nargs="?", default=None,
        help="Text file with entity names, one per line (legacy mode)",
    )
    parser.add_argument(
        "output_file_pos", nargs="?", default=None,
        help="Output .ttl file path (legacy mode)",
    )
    parser.add_argument(
        "--input", nargs="+", dest="ttl_inputs",
        help="One or more .ttl files to extract entities from (batch mode)",
    )
    parser.add_argument(
        "--output", dest="output_path", default=None,
        help="Output .ttl file path (batch mode)",
    )
    parser.add_argument(
        "--quiet", action="store_true",
        help="Suppress progress output",
    )
    parser.add_argument(
        "--heuristic", action="store_true",
        help="Use heuristic linking instead of agentic (LangGraph) linking",
    )
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS,
        help=f"Number of parallel workers for cache misses (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--min-sessions", type=int, default=2,
        help="Only link entities appearing in at least N sessions/files (default: 2)",
    )
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    verbose = not args.quiet
    agentic = not args.heuristic
    aliases = load_aliases()
    cache_conn = init_cache()

    # Initialize Vertex AI credentials for agentic mode
    if agentic:
        _ensure_agentic_init()

    # Batch mode: --input *.ttl --output out.ttl
    if args.ttl_inputs:
        if not args.output_path:
            parser.error("--output is required when using --input")

        if verbose:
            print(f"Batch mode: reading {len(args.ttl_inputs)} .ttl file(s)...")

        labels, session_counts = extract_entities_from_ttl(args.ttl_inputs)
        if not labels:
            print("No entities with rdf:type devkg:Entity found.", file=sys.stderr)
            sys.exit(1)

        # --- Min-sessions filtering ---
        min_sessions = args.min_sessions
        if min_sessions > 1:
            # Build session counts for normalized labels (aliases may merge counts)
            normalized_session_counts: Dict[str, int] = {}
            for lbl in labels:
                norm = normalize_label(lbl, aliases)
                current = normalized_session_counts.get(norm, 0)
                normalized_session_counts[norm] = max(current, session_counts.get(lbl, 0))

            total_unique = len(set(normalize_label(lbl, aliases) for lbl in labels))
            passing = [lbl for lbl in labels
                       if normalized_session_counts.get(normalize_label(lbl, aliases), 0) >= min_sessions]
            passing_unique = len(set(normalize_label(lbl, aliases) for lbl in passing))
            filtered_out = total_unique - passing_unique

            if verbose:
                print(f"\nMin-sessions filter (threshold: {min_sessions}):")
                print(f"  Total unique entities:  {total_unique}")
                print(f"  Passing (>= {min_sessions} sessions): {passing_unique}")
                print(f"  Filtered out:           {filtered_out} ({filtered_out/total_unique*100:.1f}%)" if total_unique else "")

            labels = passing

        # Extract triple-based context for disambiguation
        if agentic and verbose:
            print("Extracting entity contexts from triples...")
        entity_contexts = extract_entity_contexts(args.ttl_inputs) if agentic else None
        if agentic and verbose:
            print(f"Contexts extracted for {len(entity_contexts)} entities")

        # Normalize through aliases and deduplicate
        normalized = list(dict.fromkeys(
            normalize_label(lbl, aliases) for lbl in labels
        ))
        if verbose:
            print(f"Found {len(labels)} raw entities, {len(normalized)} after alias normalization")

        link_entity_list(normalized, args.output_path, aliases, cache_conn, verbose,
                         agentic=agentic, max_workers=args.workers,
                         entity_contexts=entity_contexts)

    # Legacy mode: positional args entity_file output_file
    elif args.entity_file and args.output_file_pos:
        with open(args.entity_file) as f:
            labels = [line.strip() for line in f if line.strip()]

        link_entity_list(labels, args.output_file_pos, aliases, cache_conn, verbose,
                         agentic=agentic, max_workers=args.workers)

    else:
        parser.print_help()
        sys.exit(1)

    cache_conn.close()


if __name__ == '__main__':
    main()
