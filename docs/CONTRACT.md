# Extractor contract (v1)

Every extractor (Java, Spring, React, Struts, …) writes **JSON Lines**: one record per line.
The loader (`codegraph.py load`) is the only thing that writes to the database, so extractors
can be written in any language.

## Record types

```json
{"type":"meta","repo":"petclinic","commit":"a1b2c3","extractor":"java-javac","version":"0.1", ...}
{"type":"node","id":"java:method:com.acme.UserService#find(java.lang.Long)","kind":"Method","name":"find",
 "file":"src/main/java/com/acme/UserService.java","line":42,"endLine":48,"framework":"java","props":{...}}
{"type":"edge","from":"<node id>","to":"<node id>","kind":"CALLS","file":"...","line":31,
 "evidence":"resolved","props":{"count":2,"lines":[31,40]}}
{"type":"file","path":"src/main/java/com/acme/UserService.java","sha256":"..."}
```

The first record should be `meta`, and it must name the `repo` and the `extractor`. Loading replaces
only what the same extractor previously loaded for that repo, so a framework pack can be reloaded
without wiping the Java graph and the other way round. A pack must therefore only define nodes in its
own ID namespace (`spring:…`); edges from or to `java:…` nodes are fine.

Edges may point at nodes that no record defines (library classes, another repo's code, unresolved calls,
or nodes another extractor has since removed); the loader creates **external stub nodes** for them, in the
repo whose edges need them (extractor `loader`, recomputed on every load of that repo).

## Node IDs

IDs must be stable across re-indexing, so they are built from names and signatures, never from
line numbers or database keys.

IDs never contain the repo name: a call from service A to a library class must get the same ID as that
class's node when the library repo is indexed too. So several repos can hold the same ID (a stub in the
caller's repo, a real node in the library's, or two repos that each define `com.acme.Config`). The database
keys nodes by **(repo, id)** and edges carry the repo that recorded them. Query tools merge the graph by ID:

- a real (non-external) node wins over stubs with the same ID, whatever the load order, so a stub never
  hides the definition in another repo;
- when several repos define the same non-external ID, `find-symbol` lists each definition with its `repo`,
  and `callers`, `callees`, `source` and `node` return the preferred one, all of them in `definitions`, and a
  warning (packages are exempt: repos sharing a package is normal). `stats` counts such IDs in
  `duplicateDefinitions`;
- `--repo` limits `find-symbol` to symbols defined in that repo and `callers`/`callees` to calls recorded
  in it (the target may live in any repo); for `source` and `node` it picks which definition to show.

| Kind | ID pattern | Example |
|---|---|---|
| Package | `java:package:<name>` | `java:package:com.acme.user` |
| Type | `java:type:<fqn>` | `java:type:com.acme.UserService` |
| Method | `java:method:<fqn>#<name>(<erased param types>)` | `java:method:com.acme.UserService#find(java.lang.Long)` |
| Constructor | `java:method:<fqn>#<init>(<params>)` | `java:method:com.acme.User#<init>()` |
| Field | `java:field:<fqn>#<name>` | `java:field:com.acme.User#email` |
| Unresolved call | `java:unresolved:<receiver fqn or ?>#<name>/<argc>` | `java:unresolved:com.acme.OwnerRepository#findById/1` |

Type IDs with a `?` prefix in the name part (`java:type:?Foo`) were guessed from source text
because the type could not be resolved.

Future packs follow the same `<language-or-framework>:<kind>:<qualified name>` pattern, e.g.
`spring:endpoint:GET /owners/{}`, `react:component:src/pages/Owner.tsx#OwnerPage`.

## Edge kinds (Java core)

| Kind | From → To | Meaning |
|---|---|---|
| `CONTAINS` | package → type, type → member | Structure |
| `EXTENDS` | type → type | Superclass, or interface extending interface |
| `IMPLEMENTS` | class → interface | |
| `OVERRIDES` | method → method | Overrides or implements |
| `CALLS` | method/field → method | Invocation, constructor call (`new`), method reference. `props.receivers`: static receiver types when they differ from the declaring type (`owners.save()` → `OwnerRepository`) |
| `READS` / `WRITES` | method/field → field | Field access; compound assignment emits both |
| `HAS_TYPE` | field → type | Declared field type, including generic arguments |
| `USES_TYPE` | method → type | Parameter, return or local-variable type (`props.role`) |
| `ANNOTATED_BY` | type/method/field → annotation type | `props.args` holds argument source text; `props.param` marks a parameter annotation |

Repeated edges with the same `from`, `to` and `kind` are merged: `props.count` and up to five
`props.lines`.

## Java extractor meta and Lombok

The `java-javac` meta record has `files`, `classpathEntries`, `compilerErrors` (with `compilerErrorKinds`),
`unresolvedCalls`, `lombok` and `warnings` (a list of strings, also printed on stderr as `warning: lombok: …`;
`stats` lists them per run).

`lombok` says whether Lombok ran: `{"ran": true, "version": "1.18.38", "jar": "…/lombok-1.18.38.jar",
"imports": 4, "generatedMembers": 27}`, or `{"ran": false, "imports": N}`. `imports` counts the files that
import `lombok.*`. Lombok runs when a jar holding its annotation processor is on the classpath (or is given
with `--lombok-jar`; `--no-processors` turns it off); no other annotation processor runs, and nothing is
written to disk. Lombok reads `lombok.config` files as in a normal build. A warning is recorded when sources
import `lombok.*` but Lombok did not run (no jar, or `--no-processors`), and when Lombok fails, in which
case the run is repeated without it.

Members Lombok generates are ordinary nodes and edges with the same IDs a hand-written member would have
(`java:method:com.acme.User#getName()`, `java:type:com.acme.Order.OrderBuilder`), plus:

- `props.generated`: `"lombok"`;
- `props.generatedBy`: the annotation's source text (`@Data`, `@Getter(AccessLevel.PROTECTED)`);
- `file`, `line` and `endLine`: those of that annotation, since the member has no source of its own.
  Edges recorded inside generated code keep the line Lombok gave that code: the annotation's, or for some
  accessors the field's.

javac's own implicit members (a default constructor, a record's canonical constructor) are not marked.

## Spring pack (extractor `spring`)

Written by `GraphExtractor.java --spring-out FILE` from the same compiler run, so annotation values are
what `javac` evaluated (constants included). It needs the Spring jars on the classpath.

| Kind | ID pattern | Example |
|---|---|---|
| Endpoint | `spring:endpoint:<HTTP method> <path, variables as {}>` | `spring:endpoint:GET /owners/{}/pets/new` |

Its `meta` record adds `endpoints` and `repositories` (counts), `springImports` (per package, the number of
files importing from `org.springframework.web.bind.annotation` or `org.springframework.stereotype`) and
`warnings`: a list of strings, non-empty when that code is imported but the annotations do not resolve
(incomplete classpath) or no endpoint was found. The extractor also prints them on stderr as
`warning: spring: …`; `stats` lists them per run, and `find-symbol` endpoint queries and `callers` results
repeat them so an agent knows endpoints may be missing.

`props.httpMethod` and `props.path` (the full path with variable names, class prefix included).
The method is `ANY` when the mapping does not restrict it. One node per path × method of a mapping.

| Edge | From → To | Meaning |
|---|---|---|
| `HANDLED_BY` | endpoint → method | The concrete `@Controller` method that serves it; the mapping may be declared on an interface it implements |
| `INVOKES` | endpoint → method | Spring runs the method for this endpoint besides its handler; `props.role`: `model-attribute` (a `@ModelAttribute` method of the controller or a superclass) or `init-binder` (an `@InitBinder` method, which Spring runs for every data binder it creates, or only for binders named in `props.attributes`). `resolved` when an argument of the handler or of a `@ModelAttribute` method creates a matching binder; `heuristic` when only a model entry does, since Spring creates those binders only when a view is rendered, or when a model name added in code is not a constant; no edge when nothing can create a matching binder. Model entries count from `@ModelAttribute` return values, the controller's `@SessionAttributes`, and `addAttribute`/`put`/`addObject` calls in the handler, those methods and anything they call |
| `MANAGES` | repository type → entity type | A Spring Data repository (`extends JpaRepository<Owner, Integer>` or `@RepositoryDefinition`), `props.idType`. `@NoRepositoryBean` bases are skipped |

Not covered yet: servlet context path, `${…}` placeholders (kept as written), handlers inherited
from an abstract base controller, functional (`RouterFunction`) routes, `@ControllerAdvice` methods.

`@InitBinder` limits, each with the direction it errs in:

- **Redirects** (safe: extra link). A handler that redirects renders no view, so no binder is created for
  its model entries, but the extractor cannot tell which return path is taken; those links stay `heuristic`.
- **Library-type arguments** (can miss a link). An unannotated argument whose type comes from a library jar
  is assumed to be resolved without a binder (as `Pageable` or `Principal` are). A form object from a
  library jar would be missed; project types, including other modules of the same build, are handled.

## Evidence

| Value | Meaning |
|---|---|
| `resolved` | The compiler resolved the target symbol |
| `heuristic` | Guessed from names or imports; verify before relying on it |
| `dynamic-unknown` | A target exists at runtime but cannot be determined statically (reserved for packs) |

Query tools add a `via` field when they infer extra results, e.g. `dispatch` for a call to an
interface method that may run the implementation you asked about.
