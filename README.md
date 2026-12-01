# codegraph

Turns a code base into a queryable graph so an AI agent can answer structural questions
(who calls this, what does it call, who writes this field) with tool calls instead of reading files.

This is steps 1–4 of the build plan: the extractor contract, SQLite storage, the Java extractor
and the first agent tools. Framework packs (Spring, React, Struts) come next and write into the
same graph.

**No third-party dependencies.** The Java extractor uses only the JDK's compiler API, so symbol
resolution is exactly what `javac` sees. The store and the CLI use only the Python standard library.

## Requirements

- JDK 17+ (a JDK, not a JRE) and Maven for your projects
- Python 3.9+

## Quick start

```bash
# Index a Maven project (multi-module works too); writes ./codegraph.db
scripts/index-maven.sh ~/IdeaProjects/my-service my-service

python3 codegraph.py stats --pretty
python3 codegraph.py find-symbol OrderService
python3 codegraph.py find-symbol /orders --kind Endpoint   # HTTP endpoints (Spring pack)
python3 codegraph.py callers 'OrderService#cancel' --depth 2 --pretty
python3 codegraph.py callees 'OrderController#cancelOrder' --pretty
python3 codegraph.py source  'OrderService#cancel'
python3 codegraph.py node    'Order#status' --pretty     # who READS / WRITES the field
python3 codegraph.py callers 'LibClient#send' --repo my-service   # only calls made in one repo
```

Run `mvn compile` first if the project generates sources (MapStruct, OpenAPI, JAXB), so
`target/generated-sources` is indexed too.

**Lombok** is handled during indexing: when a Lombok jar is on the classpath (any Maven scope,
`provided` included), the extractor runs Lombok's annotation processor, and only that one, so the
getters, setters, builders, constructors and log fields it generates become ordinary nodes and calls
to them resolve. `lombok.config` files are honoured. Nothing is written to disk. Options after the
database file go to the extractor: `--lombok-jar PATH` picks the jar, `--no-processors` turns Lombok off:

```bash
scripts/index-maven.sh ~/IdeaProjects/my-service my-service codegraph.db --lombok-jar ~/lombok.jar
```

Without Maven (or to index any Java source tree):

```bash
java extractor-java/GraphExtractor.java --repo my-service --root ~/code/my-service \
     --src src/main/java --cp-file classpath.txt --out my-service.jsonl --spring-out my-service.spring.jsonl \
     [--lombok-jar lombok.jar | --no-processors]
python3 codegraph.py load my-service.jsonl
python3 codegraph.py load my-service.spring.jsonl
```

## What the graph contains

See [docs/CONTRACT.md](docs/CONTRACT.md) for the record format, ID rules and edge kinds.
In short: packages, types, methods, constructors and fields, with `CONTAINS`, `EXTENDS`,
`IMPLEMENTS`, `OVERRIDES`, `CALLS`, `READS`, `WRITES`, `HAS_TYPE`, `USES_TYPE` and `ANNOTATED_BY`
edges. Annotation arguments are kept (`@GetMapping("/owners/{id}")`, `@Size(max = 50)`), which the
Spring pack and the validation-rule analysis will build on.

Every edge carries **evidence**: `resolved` when the compiler resolved it, `heuristic` when it was
guessed (usually because a library was missing from the classpath). Query results also say when
they are `truncated` and add `warnings` when they may be incomplete.

## Using it from your agent

`agent/tools.json` has OpenAI-compatible function definitions for `find_symbol`, `get_callers`,
`get_callees`, `get_source` and `get_node`. Each entry's `x-cli` shows the command to run; every
command prints JSON. Set `CODEGRAPH_DB` or pass `--db` to point at the database.

Two behaviours worth knowing:

- **Interface dispatch.** `callers` of an implementation also returns calls made through the
  interface or superclass method (`"via": "dispatch"`). `callees` lists `possibleImplementations`
  for interface calls.
- **Types and endpoints.** `callers OwnerRepository` (a type) lists the methods outside it that use
  it, including inherited methods called through it (`"via": "inherited"`, e.g. Spring Data's `save`).
  `callers` of a controller method lists the HTTP endpoints that trigger it (including
  `@ModelAttribute` methods, which run before every handler of their controller, and `@InitBinder`
  methods where a matching data binder is created), so
  `callers OwnerRepository --depth 2` reaches the endpoints that use a repository.
- **Missing endpoints.** If the code imports Spring's web or stereotype annotations but the Spring pass
  finds no endpoint, or the annotations don't resolve (incomplete classpath), the extractor warns on stderr
  and records the warning in the Spring run. `stats` shows it, and `find-symbol` endpoint queries
  (`--kind Endpoint`, `/path` or `GET /path`) and `callers` results include it in `warnings`.
- **Several repos.** Index each repo under its own name into the same database. Node IDs carry no repo
  name, so a call from one service into a library resolves to the library's node once that repo is
  indexed too. Every result names its `repo`. If two repos define the same class, `find-symbol` lists
  both, other commands add `definitions` and a warning, and `--repo` (on `find-symbol`, `callers`,
  `callees`, `source` and `node`) narrows the query to one repo.
- **Lombok.** Generated members carry `"generated": "lombok"` in results and point at the annotation
  that generates them (`@Data`, `@Getter`, `@Builder`...), file and line. `source` of a generated getter
  shows that annotation with a `note` instead of a method body; `callees` and `node` show what the
  generated code calls, reads and writes. If sources import `lombok.*` but no Lombok jar was found, the
  extractor warns and `stats` shows the warning: calls to generated members are then unresolved.
- **Ambiguous names.** If `Class#method` matches several overloads, the command returns the
  candidates with their ids instead of guessing. A bare class name that also matches the class's own
  constructors resolves to the class (`source Visit`).
- **Endpoint handlers.** `find-symbol` results for endpoints include `handler`, the id of the controller
  method that serves them (`HANDLED_BY`), so there is no need to match endpoints to methods by line.

## Benchmark

Write hand-checked questions and run them after every change:

```bash
python3 codegraph.py bench bench/my-service.json --pretty
```

Each case names a tool, its arguments and the node ids you expect; `"exact": true` also fails on
unexpected results. See `bench/petclinic.json` and `tests/fixture/bench.json` for examples.

`python3 -m unittest discover tests` indexes `tests/fixture` and scores `tests/fixture/bench.json` too.
The Lombok tests (`tests/lombok`) need a Lombok jar: set `LOMBOK_JAR`, or they use the newest one in
`~/.m2`, and skip when there is none.

Current results: Spring PetClinic 17/17 (indexed with its Maven classpath: 0 compiler errors, 0 unresolved calls), fixture 6/6.

## Known limitations

- **Without the classpath**, calls to inherited library methods (e.g. `JpaRepository.save`) and
  chained calls on library types are recorded as heuristic `Unresolved` nodes. With the classpath
  from `index-maven.sh` they resolve.
- **Reflection, Spring injection and framework callbacks** are invisible to the call graph. The Spring
  pack links HTTP endpoints to their controller methods (`HANDLED_BY`) and Spring Data repositories
  to their entities (`MANAGES`), but an
  `@Autowired` interface field is not yet linked to the bean that implements it.
- **Lambdas and anonymous classes** are attributed to the enclosing method.
- **Other annotation processors** (MapStruct, Immutables, AutoValue...) do not run during indexing;
  index their output from `target/generated-sources` instead. Code Lombok inserts into hand-written
  methods (`@NonNull` checks, `@SneakyThrows`, `@Cleanup`) is attributed to that method like its own code.
- **Re-indexing** replaces everything one extractor wrote for a repo (other extractors' data, such as a
  framework pack's, is kept); the `files` table stores hashes so incremental
  indexing can be added later.
