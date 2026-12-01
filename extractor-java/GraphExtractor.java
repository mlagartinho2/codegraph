import com.sun.source.tree.*;
import com.sun.source.util.*;

import javax.lang.model.element.*;
import javax.lang.model.type.*;
import javax.lang.model.util.ElementFilter;
import javax.lang.model.util.Elements;
import javax.lang.model.util.Types;
import javax.tools.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.MessageDigest;
import java.util.*;
import java.util.jar.JarFile;
import java.util.stream.Collectors;
import java.util.stream.Stream;

/**
 * Java extractor for the code graph. Uses only the JDK (javax.tools + com.sun.source), so it
 * needs no third-party jars. Run it with the source launcher:
 *
 *   java GraphExtractor.java --repo NAME --root REPO_DIR --src src/main/java \
 *        --cp "$(cat classpath.txt)" --out graph.jsonl [--spring-out spring.jsonl]
 *
 * Without the project's classpath, calls into library code are recorded as heuristic edges.
 * When a Lombok jar is on the classpath (or given with --lombok-jar), Lombok's annotation processor runs
 * during analysis, so the members it generates become nodes; no other processor runs.
 */
public class GraphExtractor {

    static final String VERSION = "0.1";

    // ---------- arguments ----------
    String repo = "repo";
    Path root = Path.of(".").toAbsolutePath().normalize();
    final List<Path> srcRoots = new ArrayList<>();
    String classpath = "";
    Path out = Path.of("graph.jsonl");
    Path springOut;
    Path lombokJar;           // --lombok-jar: overrides detection on the classpath
    boolean noProcessors;     // --no-processors: run no annotation processor, not even Lombok

    // ---------- javac ----------
    Trees trees;
    Elements elements;
    Types types;

    // ---------- output ----------
    final Map<String, Map<String, Object>> nodes = new LinkedHashMap<>();
    final Map<String, Map<String, Object>> edges = new LinkedHashMap<>();
    final List<Map<String, Object>> files = new ArrayList<>();
    final Map<Element, String> declaredMethodIds = new HashMap<>();
    final Map<Element, String> declaredVarTypes = new HashMap<>(); // variable -> guessed fqn of its type
    final Map<String, Set<String>> modelAdds = new HashMap<>(); // method id -> model attribute names it adds ("?" = unknown)
    int unresolvedCalls = 0;
    // files importing org.springframework.web.bind.annotation.* / org.springframework.stereotype.*, by package
    final Map<String, Integer> springImports = new TreeMap<>();
    // ---------- Lombok ----------
    static final String LOMBOK_PROCESSOR = "lombok.launch.AnnotationProcessorHider$AnnotationProcessor";
    final Set<Tree> sourceTrees = Collections.newSetFromMap(new IdentityHashMap<>()); // classes and members as parsed
    final Map<CompilationUnitTree, Map<Long, AnnotationTree>> annotationsAt = new IdentityHashMap<>(); // by start offset
    boolean lombokRan;
    int lombokImports;     // files importing lombok.*
    final List<String> warnings = new ArrayList<>(); // for the java-javac meta record

    public static void main(String[] args) throws Exception {
        GraphExtractor x = new GraphExtractor();
        x.parseArgs(args);
        x.run();
    }

    void parseArgs(String[] a) {
        for (int i = 0; i < a.length; i++) {
            switch (a[i]) {
                case "--repo" -> repo = a[++i];
                case "--root" -> root = Path.of(a[++i]).toAbsolutePath().normalize();
                case "--src" -> srcRoots.add(Path.of(a[++i]));
                case "--cp" -> classpath = a[++i];
                case "--cp-file" -> classpath = readQuietly(Path.of(a[++i])).trim();
                case "--out" -> out = Path.of(a[++i]);
                case "--spring-out" -> springOut = Path.of(a[++i]);
                case "--lombok-jar" -> lombokJar = Path.of(a[++i]).toAbsolutePath().normalize();
                case "--no-processors" -> noProcessors = true;
                default -> die("Unknown argument: " + a[i]
                        + "\nUsage: --repo NAME --root DIR --src DIR [--src DIR ...] [--cp CP | --cp-file FILE] --out FILE"
                        + " [--spring-out FILE] [--lombok-jar JAR | --no-processors]");
            }
        }
        if (lombokJar != null && noProcessors) die("--lombok-jar and --no-processors cannot be combined");
        if (lombokJar != null && !Files.isRegularFile(lombokJar)) die("Lombok jar not found: " + lombokJar);
        if (srcRoots.isEmpty()) srcRoots.add(Path.of("src/main/java"));
    }

    void run() throws Exception {
        List<Path> javaFiles = new ArrayList<>();
        for (Path s : srcRoots) {
            Path abs = s.isAbsolute() ? s : root.resolve(s);
            if (!Files.isDirectory(abs)) die("Source root not found: " + abs);
            try (Stream<Path> w = Files.walk(abs)) {
                w.filter(p -> p.toString().endsWith(".java")).sorted().forEach(javaFiles::add);
            }
        }
        if (javaFiles.isEmpty()) die("No .java files found");

        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        if (compiler == null) die("No system Java compiler: run with a JDK, not a JRE");
        Path lombok = noProcessors ? null : lombokJar != null ? lombokJar : findLombok(classpath);
        String lombokVersion = lombok == null ? null : lombokVersion(lombok);
        DiagnosticCollector<JavaFileObject> diags = null;
        Iterable<? extends CompilationUnitTree> units = null;
        // with Lombok first; if its processor crashes (e.g. a Lombok too old for this JDK), again without it
        for (boolean withLombok : lombok == null ? List.of(false) : List.of(true, false)) {
            diags = new DiagnosticCollector<>();
            StandardJavaFileManager fm = compiler.getStandardFileManager(diags, null, StandardCharsets.UTF_8);
            List<String> opts = new ArrayList<>(List.of("-encoding", "UTF-8", "-Xmaxerrs", "1000000",
                    // keep attributing symbols even when some types are missing from the classpath
                    "-XDshould-stop.ifError=FLOW"));
            String cp = classpath;
            Path scratch = null;
            if (withLombok) {
                // only Lombok's processor; it rewrites the trees in memory. javac still wants output directories
                // for processors, so give it a temporary one that is deleted below; analyze() writes no classes.
                scratch = Files.createTempDirectory("codegraph-javac");
                opts.addAll(List.of("-processorpath", lombok.toString(), "-processor", LOMBOK_PROCESSOR,
                        "-d", Files.createDirectory(scratch.resolve("classes")).toString(),
                        "-s", Files.createDirectory(scratch.resolve("sources")).toString()));
                if (!onClasspath(lombok)) cp = cp.isBlank() ? lombok.toString() : cp + File.pathSeparator + lombok;
            } else {
                opts.add("-proc:none");
            }
            if (!cp.isBlank()) { opts.add("-cp"); opts.add(cp); }

            JavacTask task = (JavacTask) compiler.getTask(null, fm, diags, opts, null,
                    fm.getJavaFileObjectsFromPaths(javaFiles));
            units = task.parse();
            trees = Trees.instance(task);
            sourceTrees.clear();
            annotationsAt.clear();
            for (CompilationUnitTree cu : units) recordSourceTrees(cu); // before Lombok adds members
            try {
                task.analyze();
            } catch (Throwable t) {
                if (withLombok) {
                    warnings.add("Lombok " + lombokVersion + " (" + lombok + ") failed: " + t
                            + "; indexed without it, so the members Lombok generates are missing");
                    continue;
                }
                System.err.println("warning: javac analysis stopped early: " + t);
            } finally {
                deleteTree(scratch);
            }
            lombokRan = withLombok;
            trees = Trees.instance(task);
            elements = task.getElements();
            types = task.getTypes();
            break;
        }
        if (lombokRan) {
            for (Diagnostic<? extends JavaFileObject> d : diags.getDiagnostics()) {
                String msg = d.getMessage(null);  // a problem of the processor itself, not of a source file
                if (d.getSource() == null && d.getKind() != Diagnostic.Kind.NOTE && msg.toLowerCase().contains("lombok"))
                    warnings.add("Lombok: " + msg.lines().findFirst().orElse(msg));
            }
        }

        // Pass 1: IDs for declared methods and types of declared variables, so call sites in
        // other files get the same IDs even when parameter types are missing from the classpath.
        for (CompilationUnitTree cu : units) new Scanner(cu).prepass();
        for (CompilationUnitTree cu : units) countSpringImports(cu);
        if (lombokImports > 0 && !lombokRan && lombok == null)
            warnings.add(lombokImports + " file(s) import lombok.* but " + (noProcessors ? "--no-processors is set"
                    : "no Lombok jar was found on the classpath") + ", so the getters, setters, builders, constructors"
                    + " and log fields Lombok generates are missing and calls to them stay unresolved. "
                    + (noProcessors ? "Drop --no-processors" : "Index with the project's full classpath"
                    + " (scripts/index-maven.sh) or pass --lombok-jar PATH"));
        // Pass 2: nodes and edges.
        for (CompilationUnitTree cu : units) {
            new Scanner(cu).scan(cu, null);
            Path p = Path.of(cu.getSourceFile().toUri());
            files.add(map("type", "file", "path", rel(p), "sha256", sha256(p)));
        }

        long errors = diags.getDiagnostics().stream().filter(d -> d.getKind() == Diagnostic.Kind.ERROR).count();
        Map<String, Long> errorKinds = diags.getDiagnostics().stream()
                .filter(d -> d.getKind() == Diagnostic.Kind.ERROR)
                .collect(Collectors.groupingBy(Diagnostic::getCode, TreeMap::new, Collectors.counting()));

        try (Writer w = Files.newBufferedWriter(out, StandardCharsets.UTF_8)) {
            write(w, map("type", "meta", "repo", repo, "commit", gitCommit(), "root", root.toString(),
                    "extractor", "java-javac", "version", VERSION, "files", javaFiles.size(),
                    "classpathEntries", classpath.isBlank() ? 0 : classpath.split(File.pathSeparator).length,
                    "compilerErrors", errors, "compilerErrorKinds", errorKinds,
                    "unresolvedCalls", unresolvedCalls,
                    "lombok", map("ran", lombokRan, "version", lombokVersion, "jar", lombok == null ? null : lombok.toString(),
                            "imports", lombokImports, "generatedMembers", lombokRan ? generatedMembers() : null),
                    "warnings", warnings));
            for (var f : files) write(w, f);
            for (var n : nodes.values()) write(w, n);
            for (var e : edges.values()) write(w, e);
        }
        System.err.printf("extracted %d files, %d nodes, %d edges (%d compiler errors, %d unresolved calls) -> %s%n",
                javaFiles.size(), nodes.size(), edges.size(), errors, unresolvedCalls, out);
        if (classpath.isBlank())
            System.err.println("note: no --cp given; library calls are recorded as heuristic edges");
        if (lombokRan) System.err.printf("lombok %s: %d generated members%n", lombokVersion, generatedMembers());
        for (String warning : warnings) System.err.println("warning: lombok: " + warning);
        if (springOut != null) writeSpring();
    }

    // =====================================================================================
    // Spring pack: HTTP endpoints (its own JSONL, loaded as extractor "spring")
    // =====================================================================================

    static final String REQUEST_MAPPING = "org.springframework.web.bind.annotation.RequestMapping";
    static final String CONTROLLER = "org.springframework.stereotype.Controller";
    static final String MODEL_ATTRIBUTE = "org.springframework.web.bind.annotation.ModelAttribute";
    static final String INIT_BINDER = "org.springframework.web.bind.annotation.InitBinder";
    static final String RESPONSE_BODY = "org.springframework.web.bind.annotation.ResponseBody";
    static final String SESSION_ATTRIBUTES = "org.springframework.web.bind.annotation.SessionAttributes";
    static final Set<String> BODY_ANNOTATIONS = Set.of("org.springframework.web.bind.annotation.RequestBody",
            "org.springframework.web.bind.annotation.RequestPart");
    static final Set<String> NAMED_VALUE_ANNOTATIONS = Stream.of("RequestParam", "PathVariable", "RequestHeader",
            "CookieValue", "MatrixVariable", "RequestAttribute", "SessionAttribute")
            .map(s -> "org.springframework.web.bind.annotation." + s).collect(Collectors.toSet());
    static final Set<String> MODEL_TYPES = Set.of("org.springframework.ui.Model", "org.springframework.ui.ModelMap",
            "org.springframework.ui.ConcurrentModel", "org.springframework.ui.ExtendedModelMap",
            "org.springframework.web.servlet.ModelAndView", "java.util.Map", "java.util.HashMap",
            "java.util.LinkedHashMap", "java.util.concurrent.ConcurrentHashMap");
    static final Set<String> MODEL_ADDS = Set.of("addAttribute", "put", "addObject");
    static final Set<String> BULK_MODEL_ADDS = Set.of("addAllAttributes", "mergeAttributes", "putAll", "addAllObjects");
    // Spring's BeanUtils.isSimpleValueType plus collections: model entries of these types never get a data binder
    static final List<String> NOT_BINDABLE = List.of("java.lang.CharSequence", "java.lang.Number", "java.lang.Boolean",
            "java.lang.Character", "java.util.Date", "java.time.temporal.Temporal", "java.time.ZoneId",
            "java.util.TimeZone", "java.util.Locale", "java.util.UUID", "java.util.Currency", "java.lang.Class",
            "java.net.URI", "java.net.URL", "java.net.InetAddress", "java.util.regex.Pattern",
            "java.nio.charset.Charset", "java.io.File", "java.nio.file.Path", "java.util.Collection", "java.util.Map");
    static final String REPOSITORY = "org.springframework.data.repository.Repository";
    static final String NO_REPOSITORY_BEAN = "org.springframework.data.repository.NoRepositoryBean";
    static final String REPOSITORY_DEFINITION = "org.springframework.data.repository.RepositoryDefinition";

    void writeSpring() throws IOException {
        // shortcut: needs the Spring jars on the classpath (annotations must resolve); index-maven.sh provides them
        Map<String, Map<String, Object>> out = new TreeMap<>();
        Map<String, Map<String, Object>> handled = new LinkedHashMap<>();
        List<ExecutableElement> methods = declaredMethodIds.keySet().stream().map(ExecutableElement.class::cast)
                .sorted(Comparator.comparing(declaredMethodIds::get)).toList();
        // @ModelAttribute methods (not parameters) run before every handler of their controller; @InitBinder
        // methods whenever Spring creates a data binder (for a named one: a binder with that name).
        // shortcut: @ControllerAdvice methods (applied to all controllers) are not linked yet
        Map<ExecutableElement, Map<String, Object>> loaders = new LinkedHashMap<>();
        for (ExecutableElement m : methods) {
            if (m.getKind() != ElementKind.METHOD || findAnnotation(m, REQUEST_MAPPING) != null) continue;
            AnnotationMirror ib = findAnnotation(m, INIT_BINDER);
            if (findAnnotation(m, MODEL_ATTRIBUTE) != null) loaders.put(m, map("role", "model-attribute"));
            else if (ib != null) {
                Map<String, Object> p = map("role", "init-binder");
                if (!values(ib, "value").isEmpty()) p.put("attributes", values(ib, "value"));
                loaders.put(m, p);
            }
        }
        Map<String, List<String>> callGraph = new HashMap<>();
        for (var e : edges.values()) {
            if ("CALLS".equals(e.get("kind")))
                callGraph.computeIfAbsent((String) e.get("from"), k -> new ArrayList<>()).add((String) e.get("to"));
        }
        for (ExecutableElement m : methods) {
            if (m.getKind() != ElementKind.METHOD || !(m.getEnclosingElement() instanceof TypeElement owner)) continue;
            // Spring only registers handlers of concrete @Controller beans (@RestController is meta-annotated)
            if (owner.getKind() != ElementKind.CLASS || owner.getModifiers().contains(Modifier.ABSTRACT)
                    || findAnnotation(owner, CONTROLLER) == null) continue;
            // the mapping may sit on the method or on an interface method it implements (OpenAPI-generated APIs)
            AnnotationMirror mm = findInHierarchy(owner, dt -> findAnnotation(mappingSource(m, el(dt)), REQUEST_MAPPING));
            if (mm == null) continue;
            AnnotationMirror cm = findInHierarchy(owner, dt -> findAnnotation(el(dt), REQUEST_MAPPING));
            List<String> prefixes = cm == null ? List.of("") : paths(cm);
            List<String> verbs = values(requestMapping(mm), "method");
            if (verbs.isEmpty() && cm != null) verbs = values(requestMapping(cm), "method");
            if (verbs.isEmpty()) verbs = List.of("ANY"); // no method attribute: Spring matches every HTTP method
            String handler = declaredMethodIds.get(m);
            Map<String, Object> hn = nodes.get(handler);
            // loaders declared in this controller or a superclass of it, with the evidence for linking each
            List<ExecutableElement> attrMethods = new ArrayList<>();
            Map<ExecutableElement, String> linked = new LinkedHashMap<>();
            for (ExecutableElement l : loaders.keySet()) {
                if (!types.isSubtype(types.erasure(owner.asType()), types.erasure(l.getEnclosingElement().asType()))) continue;
                if ("model-attribute".equals(loaders.get(l).get("role"))) attrMethods.add(l);
            }
            // binders Spring creates before the handler (its arguments and those of the @ModelAttribute methods),
            // and after it for bindable model entries when a view is rendered
            Set<String> before = new TreeSet<>(binderNames(m));
            Set<String> after = new TreeSet<>();
            attrMethods.forEach(l -> before.addAll(binderNames(l)));
            if (rendersView(m, owner)) {
                attrMethods.forEach(l -> after.addAll(modelAttributeName(l)));
                // @SessionAttributes entries are put back in the model on every request of the controller
                AnnotationMirror sa = findInHierarchy(owner, dt -> findAnnotation(el(dt), SESSION_ATTRIBUTES));
                if (sa != null) {
                    after.addAll(values(sa, "value", "names"));
                    if (!values(sa, "types").isEmpty()) after.add("?"); // stored under whatever name the model used
                }
                List<ExecutableElement> starts = new ArrayList<>(attrMethods);
                starts.add(m);
                after.addAll(reachableModelAdds(starts, callGraph));
            }
            for (ExecutableElement l : loaders.keySet()) {
                if (!types.isSubtype(types.erasure(owner.asType()), types.erasure(l.getEnclosingElement().asType()))) continue;
                @SuppressWarnings("unchecked") List<String> names =
                        (List<String>) loaders.get(l).getOrDefault("attributes", List.of());
                String ev = attrMethods.contains(l) ? "resolved" : binderEvidence(names, before, after);
                if (ev != null) linked.put(l, ev);
            }
            for (String prefix : prefixes) for (String path : paths(mm)) for (String verb : verbs) {
                String full = joinPath(prefix, path);
                String id = "spring:endpoint:" + verb + " " + normalizePath(full);
                out.putIfAbsent(id, map("type", "node", "id", id, "kind", "Endpoint", "name", verb + " " + full,
                        "fqn", verb + " " + full, "file", hn.get("file"), "line", hn.get("line"), "framework", "spring",
                        "props", map("httpMethod", verb, "path", full)));
                handled.putIfAbsent(id + "|" + handler, map("type", "edge", "from", id, "to", handler, "kind", "HANDLED_BY",
                        "file", hn.get("file"), "line", hn.get("line"), "evidence", "resolved", "props", map()));
                for (var l : linked.entrySet()) {
                    String lid = declaredMethodIds.get(l.getKey());
                    Map<String, Object> ln = nodes.get(lid);
                    handled.putIfAbsent(id + "|" + lid, map("type", "edge", "from", id, "to", lid, "kind", "INVOKES",
                            "file", ln.get("file"), "line", ln.get("line"), "evidence", l.getValue(),
                            "props", new LinkedHashMap<>(loaders.get(l.getKey()))));
                }
            }
        }
        // Spring Data repositories: interface X extends JpaRepository<Entity, Id> -> X MANAGES Entity
        int repositories = 0;
        for (var n : new ArrayList<>(nodes.values())) {
            if (!"Interface".equals(n.get("kind"))) continue;
            TypeElement te = elements.getTypeElement((String) n.get("fqn"));
            if (te == null || findAnnotation(te, NO_REPOSITORY_BEAN) != null) continue;
            List<? extends TypeMirror> args; // [entity, id]
            AnnotationMirror def = findAnnotation(te, REPOSITORY_DEFINITION);
            if (def != null) { // @RepositoryDefinition(domainClass = Owner.class, idClass = Integer.class)
                args = Stream.of("domainClass", "idClass").map(k -> classValue(def, k)).toList();
            } else {
                // directSupertypes substitutes type arguments, so generic intermediate interfaces resolve too
                DeclaredType base = findInHierarchy(te, dt -> el(dt).getQualifiedName().contentEquals(REPOSITORY) ? dt : null);
                if (base == null) continue;
                args = base.getTypeArguments();
            }
            if (args.size() != 2 || !(args.get(0) instanceof DeclaredType entity) || args.get(1) == null) continue;
            repositories++;
            handled.put(n.get("id") + "|MANAGES", map("type", "edge", "from", n.get("id"),
                    "to", "java:type:" + el(entity).getQualifiedName(), "kind", "MANAGES", "file", n.get("file"),
                    "line", n.get("line"), "evidence", "resolved",
                    "props", map("idType", types.erasure(args.get(1)).toString())));
        }
        List<String> warnings = springWarnings(out.size());
        try (Writer w = Files.newBufferedWriter(springOut, StandardCharsets.UTF_8)) {
            write(w, map("type", "meta", "repo", repo, "commit", gitCommit(), "root", root.toString(),
                    "extractor", "spring", "version", VERSION, "endpoints", out.size(), "repositories", repositories,
                    "springImports", springImports, "warnings", warnings));
            for (var n : out.values()) write(w, n);
            for (var e : handled.values()) write(w, e);
        }
        System.err.printf("spring: %d endpoints, %d repositories -> %s%n", out.size(), repositories, springOut);
        for (String warning : warnings) System.err.println("warning: spring: " + warning);
    }

    static final Map<String, String> SPRING_IMPORT_PACKAGES = Map.of(
            "org.springframework.web.bind.annotation", REQUEST_MAPPING,
            "org.springframework.stereotype", CONTROLLER);

    /** Counts, per package, the files that import from org.springframework.web.bind.annotation or .stereotype,
     *  and the files that import from lombok. */
    void countSpringImports(CompilationUnitTree cu) {
        Set<String> found = new TreeSet<>();
        if (cu.getImports().stream().anyMatch(imp -> imp.getQualifiedIdentifier().toString().startsWith("lombok.")))
            lombokImports++;
        for (ImportTree imp : cu.getImports()) {
            if (imp.isStatic()) continue;
            String q = imp.getQualifiedIdentifier().toString();
            for (String pkg : SPRING_IMPORT_PACKAGES.keySet()) if (q.startsWith(pkg + ".")) found.add(pkg);
        }
        for (String pkg : found) springImports.merge(pkg, 1, Integer::sum);
    }

    /** Signs that the Spring pass missed endpoints: the code imports Spring's web or stereotype annotations,
     *  but they do not resolve (incomplete classpath) or no endpoint was found. */
    List<String> springWarnings(int endpoints) {
        List<String> warnings = new ArrayList<>();
        if (springImports.isEmpty()) return warnings;
        String importers = springImports.entrySet().stream().map(e -> e.getValue() + " file(s) import " + e.getKey() + ".*")
                .collect(Collectors.joining(", "));
        List<String> missing = springImports.keySet().stream().map(SPRING_IMPORT_PACKAGES::get)
                .filter(fqn -> elements.getTypeElement(fqn) == null).sorted().toList();
        if (!missing.isEmpty())
            warnings.add("Spring annotations do not resolve (" + String.join(", ", missing) + " not on the classpath) but "
                    + importers + "; endpoints are missing. Index with the project's full classpath (scripts/index-maven.sh)");
        else if (endpoints == 0)
            warnings.add("0 endpoints found although " + importers + "; endpoints may be missing because of an incomplete"
                    + " classpath (or the project has no request mappings)");
        return warnings;
    }

    /** resolved: a binder with this name is created before the handler; heuristic: only after it, when a view
     *  is rendered (or a model entry's name is unknown); null: no binder this @InitBinder applies to. */
    static String binderEvidence(List<String> names, Set<String> before, Set<String> after) {
        if (names.isEmpty() ? !before.isEmpty() : names.stream().anyMatch(before::contains)) return "resolved";
        if (names.isEmpty() ? !after.isEmpty() : after.contains("?") || names.stream().anyMatch(after::contains))
            return "heuristic";
        return null;
    }

    /** Names of the data binders Spring creates to resolve m's arguments. */
    Set<String> binderNames(ExecutableElement m) {
        Set<String> r = new TreeSet<>();
        for (VariableElement p : m.getParameters()) {
            TypeMirror t = p.asType();
            String own = p.getSimpleName().toString();
            AnnotationMirror nv = p.getAnnotationMirrors().stream()
                    .filter(a -> NAMED_VALUE_ANNOTATIONS.contains(qname(a))).findFirst().orElse(null);
            AnnotationMirror ma = findAnnotation(p, MODEL_ATTRIBUTE);
            if (nv != null) {
                if (!is(t, "java.util.Map")) r.add(firstOr(values(nv, "value", "name"), own));
            } else if (ma != null) {
                r.add(firstOr(values(ma, "value", "name"), conventionName(t)));
            } else if (p.getAnnotationMirrors().stream().anyMatch(a -> BODY_ANNOTATIONS.contains(qname(a)))) {
                r.add(conventionName(t));
            } else if (p.getAnnotationMirrors().stream().allMatch(a -> validation(qname(a)))) {
                // no resolver annotation: simple values become request params, project types model attributes
                if (t.getKind().isPrimitive() || (t.getKind() == TypeKind.DECLARED && !bindingCandidate(t)
                        && !is(t, "java.util.Collection") && !is(t, "java.util.Map"))) r.add(own);
                else if (t instanceof DeclaredType dt && nodes.containsKey("java:type:" + el(dt).getQualifiedName()))
                    r.add(conventionName(t));
            }
        }
        return r;
    }

    /** The bindable model entry a @ModelAttribute method adds through its return value, if any. */
    List<String> modelAttributeName(ExecutableElement l) {
        TypeMirror rt = l.getReturnType();
        if (!bindingCandidate(rt)) return List.of();
        List<String> v = values(findAnnotation(l, MODEL_ATTRIBUTE), "value", "name");
        return v.isEmpty() ? List.of(conventionName(rt)) : v;
    }

    /** Model entries added in code by these methods or anything they call in the project. */
    Set<String> reachableModelAdds(List<ExecutableElement> starts, Map<String, List<String>> callGraph) {
        Set<String> seen = new HashSet<>(), r = new TreeSet<>();
        Deque<String> todo = new ArrayDeque<>();
        starts.forEach(s -> todo.add(declaredMethodIds.get(s)));
        while (!todo.isEmpty()) {
            String id = todo.pop();
            if (!seen.add(id)) continue;
            r.addAll(modelAdds.getOrDefault(id, Set.of()));
            todo.addAll(callGraph.getOrDefault(id, List.of()));
        }
        return r;
    }

    /** False when the response is written directly (@ResponseBody, @RestController, ResponseEntity): no model. */
    boolean rendersView(ExecutableElement m, TypeElement owner) {
        if (findAnnotation(m, RESPONSE_BODY) != null || findInHierarchy(owner, dt -> findAnnotation(el(dt), RESPONSE_BODY)) != null)
            return false;
        return !is(m.getReturnType(), "org.springframework.http.HttpEntity");
    }

    /** Spring's binding candidates: not simple values, collections, maps or arrays. Unknown types may be. */
    boolean bindingCandidate(TypeMirror t) {
        if (t == null) return true;
        if (t.getKind().isPrimitive() || t.getKind() == TypeKind.ARRAY || t.getKind() == TypeKind.VOID) return false;
        if (!(t instanceof DeclaredType dt) || t.getKind() != TypeKind.DECLARED) return true;
        return el(dt).getKind() != ElementKind.ENUM && NOT_BINDABLE.stream().noneMatch(s -> is(t, s));
    }

    boolean is(TypeMirror t, String fqn) {
        TypeElement te = elements.getTypeElement(fqn);
        return te != null && t != null && t.getKind() == TypeKind.DECLARED
                && types.isAssignable(types.erasure(t), types.erasure(te.asType()));
    }

    /** Spring's Conventions name for a value of this type: Owner -> owner, URLThing -> URLThing. */
    static String conventionName(TypeMirror t) {
        if (!(t instanceof DeclaredType dt)) return "?";
        String s = el(dt).getSimpleName().toString();
        if (s.isEmpty() || (s.length() > 1 && Character.isUpperCase(s.charAt(0)) && Character.isUpperCase(s.charAt(1)))) return s;
        return Character.toLowerCase(s.charAt(0)) + s.substring(1);
    }

    static String qname(AnnotationMirror a) { return el(a.getAnnotationType()).getQualifiedName().toString(); }

    static boolean validation(String q) {
        return q.startsWith("jakarta.validation.") || q.startsWith("javax.validation.")
                || q.equals("org.springframework.validation.annotation.Validated");
    }

    static String firstOr(List<String> v, String dflt) { return v.isEmpty() || v.get(0).isEmpty() ? dflt : v.get(0); }

    /** The method in type t that m is or overrides, or t itself when it is not such a method's owner. */
    Element mappingSource(ExecutableElement m, TypeElement t) {
        if (t.equals(m.getEnclosingElement())) return m;
        for (ExecutableElement sm : ElementFilter.methodsIn(t.getEnclosedElements())) {
            if (elements.overrides(m, sm, (TypeElement) m.getEnclosingElement())) return sm;
        }
        return null;
    }

    static TypeElement el(DeclaredType dt) { return (TypeElement) dt.asElement(); }

    /** First non-null result over t and then its supertypes (as seen from t), breadth first. */
    <T> T findInHierarchy(TypeElement t, java.util.function.Function<DeclaredType, T> f) {
        Deque<TypeMirror> todo = new ArrayDeque<>(List.of(t.asType()));
        Set<Element> seen = new HashSet<>();
        while (!todo.isEmpty()) {
            if (!(todo.pop() instanceof DeclaredType dt) || !seen.add(dt.asElement())) continue;
            T r = f.apply(dt);
            if (r != null) return r;
            todo.addAll(types.directSupertypes(dt));
        }
        return null;
    }

    /** The annotation on e that is the given type or is meta-annotated with it (@GetMapping for @RequestMapping). */
    static AnnotationMirror findAnnotation(Element e, String fqn) {
        if (e == null) return null;
        for (AnnotationMirror am : e.getAnnotationMirrors()) {
            if (metaPath(am, fqn, new HashSet<>()) != null) return am;
        }
        return null;
    }

    /** The @RequestMapping behind am: am itself, or the one on its composed annotation type (method = GET...). */
    static AnnotationMirror requestMapping(AnnotationMirror am) {
        return metaPath(am, REQUEST_MAPPING, new HashSet<>());
    }

    static AnnotationMirror metaPath(AnnotationMirror am, String fqn, Set<Element> seen) {
        Element type = am.getAnnotationType().asElement();
        if (!seen.add(type)) return null;
        if (((TypeElement) type).getQualifiedName().contentEquals(fqn)) return am;
        for (AnnotationMirror meta : type.getAnnotationMirrors()) {
            AnnotationMirror r = metaPath(meta, fqn, seen);
            if (r != null) return r;
        }
        return null;
    }

    static TypeMirror classValue(AnnotationMirror am, String name) {
        for (var en : am.getElementValues().entrySet()) {
            if (en.getKey().getSimpleName().contentEquals(name) && en.getValue().getValue() instanceof TypeMirror t) return t;
        }
        return null;
    }

    /** value/path of a mapping annotation; an unmapped path means "" (the class prefix alone). */
    static List<String> paths(AnnotationMirror am) {
        List<String> p = values(am, "value", "path");
        return p.isEmpty() ? List.of("") : p;
    }

    /** Explicit values of the named attribute, flattened: arrays and single values alike, enums by name. */
    static List<String> values(AnnotationMirror am, String... names) {
        for (var en : am.getElementValues().entrySet()) {
            if (!Arrays.asList(names).contains(en.getKey().getSimpleName().toString())) continue;
            Object v = en.getValue().getValue();
            List<String> r = new ArrayList<>();
            for (Object o : v instanceof List<?> l ? l : List.of(en.getValue())) {
                Object x = ((AnnotationValue) o).getValue();
                r.add(x instanceof VariableElement ve ? ve.getSimpleName().toString() : String.valueOf(x));
            }
            return r;
        }
        return List.of();
    }

    static String joinPath(String prefix, String path) {
        String s = Stream.of(prefix, path).filter(x -> !x.isEmpty()).collect(Collectors.joining("/"));
        return ("/" + s).replaceAll("/{2,}", "/");
    }

    /** Path variables become {} so IDs survive renames: /owners/{ownerId} -> /owners/{}. ${placeholders} stay. */
    static String normalizePath(String path) {
        return path.replaceAll("(?<!\\$)\\{[^}]*}", "{}");
    }

    // =====================================================================================
    // Tree scanner
    // =====================================================================================

    final class Scanner extends TreePathScanner<Void, Void> {
        final CompilationUnitTree cu;
        final SourcePositions pos;
        final String file;
        final CharSequence source;
        final Deque<String> owners = new ArrayDeque<>();   // where code being scanned belongs
        final Deque<String> typeStack = new ArrayDeque<>();
        final Map<String, String> imports = new HashMap<>(); // simple name -> fqn
        final String pkg;
        final Deque<ClassTree> classTrees = new ArrayDeque<>();
        int generatedDepth;  // > 0 inside a member Lombok generated: its trees have no source text of their own

        Scanner(CompilationUnitTree cu) {
            this.cu = cu;
            this.pos = trees.getSourcePositions();
            this.file = rel(Path.of(cu.getSourceFile().toUri()));
            CharSequence src;
            try { src = cu.getSourceFile().getCharContent(true); } catch (IOException e) { src = ""; }
            this.source = src;
            this.pkg = cu.getPackageName() == null ? "" : cu.getPackageName().toString();
            for (ImportTree it : cu.getImports()) {
                if (it.isStatic()) continue;
                String q = it.getQualifiedIdentifier().toString();
                if (!q.endsWith(".*")) imports.put(q.substring(q.lastIndexOf('.') + 1), q);
            }
        }

        void prepass() {
            new TreePathScanner<Void, Void>() {
                @Override
                public Void scan(Tree t, Void v) {
                    boolean gen = startsGenerated(getCurrentPath(), t);
                    if (gen) generatedDepth++;
                    try {
                        return super.scan(t, v);
                    } finally {
                        if (gen) generatedDepth--;
                    }
                }

                @Override
                public Void visitMethod(MethodTree m, Void v) {
                    Element el = trees.getElement(getCurrentPath());
                    if (el instanceof ExecutableElement ee && ee.getEnclosingElement() instanceof TypeElement owner
                            && !owner.getQualifiedName().isEmpty()) {
                        List<String> ps = new ArrayList<>();
                        for (int i = 0; i < ee.getParameters().size(); i++) {
                            TypeMirror t = ee.getParameters().get(i).asType();
                            if (containsError(t)) {
                                String written = text(m.getParameters().get(i).getType()).replaceAll("<.*>", "");
                                String dims = written.endsWith("...") ? "..." : written.replaceAll("^[^\\[]*", "");
                                ps.add(guessFqn(written.replaceAll("\\[\\]|\\.\\.\\.", "")) + dims);
                            } else {
                                ps.add(types.erasure(t).toString());
                            }
                        }
                        String name = ee.getKind() == ElementKind.CONSTRUCTOR ? "<init>" : ee.getSimpleName().toString();
                        declaredMethodIds.put(ee, "java:method:" + owner.getQualifiedName() + "#" + name
                                + "(" + String.join(",", ps) + ")");
                    }
                    return super.visitMethod(m, v);
                }

                @Override
                public Void visitVariable(VariableTree vt, Void v) {
                    recordVarType(getCurrentPath(), vt);
                    return super.visitVariable(vt, v);
                }
            }.scan(cu, null);
        }

        void recordVarType(TreePath path, VariableTree vt) {
            Element el = trees.getElement(path);
            if (el == null || vt.getType() == null) return;
            String written = text(vt.getType()).replaceAll("<.*>", "").trim();
            if (!written.isEmpty() && !written.equals("var")) declaredVarTypes.put(el, guessFqn(written));
        }

        /** Is t, a member of the class at parent, one Lombok added? (javac's default constructor is not.) */
        boolean startsGenerated(TreePath parent, Tree t) {
            if (!lombokRan || generatedDepth > 0 || t == null || parent == null || !(parent.getLeaf() instanceof ClassTree)
                    || sourceTrees.contains(t)) return false;
            Element el = trees.getElement(new TreePath(parent, t));
            return el == null || elements.getOrigin(el) != Elements.Origin.MANDATED;
        }

        @Override
        public Void scan(Tree t, Void v) {
            boolean gen = startsGenerated(getCurrentPath(), t);
            if (gen) generatedDepth++;
            try {
                return super.scan(t, v);
            } finally {
                if (gen) generatedDepth--;
            }
        }

        /** The Lombok annotation that generated a member: the one at the member's position, else (e.g. @Data
         *  getters, which point at their field) one on that field or on the class that could generate it. */
        AnnotationTree generatingAnnotation(long start, String kind, String name) {
            AnnotationTree exact = annotationsAt.get(cu).get(start);
            if (exact != null) return exact;
            ClassTree c = classTrees.stream().filter(sourceTrees::contains).findFirst().orElse(null);
            if (c == null) return null;
            List<AnnotationTree> cands = new ArrayList<>();
            for (Tree m : c.getMembers()) {
                if (sourceTrees.contains(m) && pos.getStartPosition(cu, m) <= start && start < pos.getEndPosition(cu, m)
                        && (m instanceof VariableTree || m instanceof MethodTree)) {
                    cands.addAll(m instanceof VariableTree vt ? vt.getModifiers().getAnnotations()
                            : ((MethodTree) m).getModifiers().getAnnotations());
                }
            }
            cands.addAll(c.getModifiers().getAnnotations());
            cands.removeIf(a -> !LOMBOK_ANNOTATIONS.contains(simpleName(a)));
            for (int step = 0; step < 3; step++) {
                for (AnnotationTree a : cands) {
                    String ann = simpleName(a);
                    boolean ok = switch (step) {
                        case 0 -> lombokHint(ann, kind, name);
                        case 1 -> (ann.equals("Data") || ann.equals("Value")) && !kind.equals("Field");
                        default -> !ann.contains("Builder") && (kind.equals("Method") || !ann.matches("Getter|Setter|With|Wither"));
                    };
                    if (ok) return a;
                }
            }
            return null;
        }

        String simpleName(AnnotationTree a) {
            String t = a.getAnnotationType().toString();
            return t.substring(t.lastIndexOf('.') + 1);
        }

        // ---------- declarations ----------

        @Override
        public Void visitClass(ClassTree node, Void v) {
            Element el = trees.getElement(getCurrentPath());
            if (!(el instanceof TypeElement te) || te.getQualifiedName().isEmpty()) {
                return super.visitClass(node, v); // anonymous/local class: code stays with its owner
            }
            String id = typeId(te);
            Map<String, Object> props = map("modifiers", modifiers(te));
            node(id, typeKind(te), te.getSimpleName().toString(), te.getQualifiedName().toString(), node, props);
            if (typeStack.isEmpty()) {
                String pkgId = "java:package:" + pkg;
                nodes.putIfAbsent(pkgId, map("type", "node", "id", pkgId, "kind", "Package", "name", pkg,
                        "fqn", pkg, "framework", "java"));
                edge(pkgId, id, "CONTAINS", node, "resolved", null);
            } else {
                edge(typeStack.peek(), id, "CONTAINS", node, "resolved", null);
            }

            boolean isInterface = te.getKind() == ElementKind.INTERFACE || te.getKind() == ElementKind.ANNOTATION_TYPE;
            if (node.getExtendsClause() != null) {
                typeRef(node.getExtendsClause(), (tid, ev) -> edge(id, tid, "EXTENDS", node, ev, null));
            }
            for (Tree t : node.getImplementsClause()) {
                typeRef(t, (tid, ev) -> edge(id, tid, isInterface ? "EXTENDS" : "IMPLEMENTS", node, ev, null));
            }

            typeStack.push(id);
            owners.push(id);
            classTrees.push(node);
            try {
                return super.visitClass(node, v);
            } finally {
                classTrees.pop();
                owners.pop();
                typeStack.pop();
            }
        }

        @Override
        public Void visitMethod(MethodTree node, Void v) {
            Element el = trees.getElement(getCurrentPath());
            if (!(el instanceof ExecutableElement ee) || !(ee.getEnclosingElement() instanceof TypeElement owner)
                    || owner.getQualifiedName().isEmpty()) {
                return super.visitMethod(node, v);
            }
            String id = methodId(ee);
            List<Map<String, Object>> params = new ArrayList<>();
            for (VariableTree p : node.getParameters()) {
                params.add(map("name", p.getName().toString(), "type", text(p.getType())));
            }
            Map<String, Object> props = map(
                    "modifiers", modifiers(ee),
                    "signature", signature(node),
                    "returnType", node.getReturnType() == null ? null : text(node.getReturnType()),
                    "params", params);
            boolean ctor = ee.getKind() == ElementKind.CONSTRUCTOR;
            node(id, ctor ? "Constructor" : "Method", ctor ? owner.getSimpleName().toString() : ee.getSimpleName().toString(),
                    owner.getQualifiedName() + "#" + (ctor ? "<init>" : ee.getSimpleName()), node, props);
            edge(typeId(owner), id, "CONTAINS", node, "resolved", null);
            overrides(ee, owner, id, node);

            if (node.getReturnType() != null) {
                typeRefs(node.getReturnType(), (tid, ev) -> edge(id, tid, "USES_TYPE", node, ev, map("role", "return")));
            }
            owners.push(id);
            try {
                return super.visitMethod(node, v);
            } finally {
                owners.pop();
            }
        }

        @Override
        public Void visitVariable(VariableTree node, Void v) {
            Element el = trees.getElement(getCurrentPath());
            if (el instanceof VariableElement ve
                    && (ve.getKind() == ElementKind.FIELD || ve.getKind() == ElementKind.ENUM_CONSTANT)
                    && ve.getEnclosingElement() instanceof TypeElement owner && !owner.getQualifiedName().isEmpty()) {
                String id = fieldId(ve);
                node(id, ve.getKind() == ElementKind.ENUM_CONSTANT ? "EnumConstant" : "Field",
                        ve.getSimpleName().toString(), owner.getQualifiedName() + "#" + ve.getSimpleName(), node,
                        map("modifiers", modifiers(ve), "declaredType", node.getType() == null ? null : text(node.getType())));
                edge(typeId(owner), id, "CONTAINS", node, "resolved", null);
                if (node.getType() != null && ve.getKind() == ElementKind.FIELD) {
                    typeRefs(node.getType(), (tid, ev) -> edge(id, tid, "HAS_TYPE", node, ev, null));
                }
                owners.push(id);
                try {
                    return super.visitVariable(node, v);
                } finally {
                    owners.pop();
                }
            }
            if (el instanceof VariableElement ve && !owners.isEmpty() && node.getType() != null
                    && !(node.getType() instanceof PrimitiveTypeTree)) {
                String role = ve.getKind() == ElementKind.PARAMETER ? "param" : "local";
                String o = owners.peek();
                typeRefs(node.getType(), (tid, ev) -> edge(o, tid, "USES_TYPE", node, ev, map("role", role)));
            }
            return super.visitVariable(node, v);
        }

        @Override
        public Void visitAnnotation(AnnotationTree node, Void v) {
            if (owners.isEmpty()) return super.visitAnnotation(node, v);
            Map<String, Object> args = new LinkedHashMap<>();
            for (ExpressionTree a : node.getArguments()) {
                if (a instanceof AssignmentTree as) args.put(text(as.getVariable()), text(as.getExpression()));
                else args.put("value", text(a));
            }
            Map<String, Object> props = map("args", args);
            // parameter annotation? path: Annotation <- Modifiers <- Variable(parameter)
            TreePath mods = getCurrentPath().getParentPath();
            if (mods != null && mods.getParentPath() != null && mods.getParentPath().getLeaf() instanceof VariableTree vt) {
                Element pe = trees.getElement(mods.getParentPath());
                if (pe != null && pe.getKind() == ElementKind.PARAMETER) props.put("param", vt.getName().toString());
                else if (pe != null && pe.getKind() == ElementKind.LOCAL_VARIABLE) return super.visitAnnotation(node, v);
            }
            String owner = owners.peek();
            typeRef(node.getAnnotationType(), (tid, ev) -> edge(owner, tid, "ANNOTATED_BY", node, ev, props));
            return super.visitAnnotation(node, v);
        }

        // ---------- code ----------

        @Override
        public Void visitMethodInvocation(MethodInvocationTree node, Void v) {
            if (!owners.isEmpty()) {
                Element el = trees.getElement(getCurrentPath());
                if (el instanceof ExecutableElement ee && resolvedOwner(ee)) {
                    edge(owners.peek(), methodId(ee), "CALLS", node, "resolved", receiverProps(node, ee));
                    modelAdd(node, ee);
                } else {
                    ExpressionTree sel = node.getMethodSelect();
                    String name;
                    String receiver = "?";
                    if (sel instanceof MemberSelectTree ms) {
                        name = ms.getIdentifier().toString();
                        TypeMirror rt = trees.getTypeMirror(new TreePath(getCurrentPath(), ms.getExpression()));
                        receiver = typeNameOrGuess(rt, ms.getExpression());
                    } else if (sel instanceof IdentifierTree it) {
                        name = it.getName().toString();
                        receiver = typeStack.isEmpty() ? "?" : typeStack.peek().substring("java:type:".length());
                    } else {
                        name = text(sel);
                    }
                    unresolved(receiver, name, node.getArguments().size(), node);
                }
            }
            return super.visitMethodInvocation(node, v);
        }

        @Override
        public Void visitNewClass(NewClassTree node, Void v) {
            if (!owners.isEmpty()) {
                Element el = trees.getElement(getCurrentPath());
                if (el instanceof ExecutableElement ee && resolvedOwner(ee)
                        && ((TypeElement) ee.getEnclosingElement()).getQualifiedName().length() > 0) {
                    edge(owners.peek(), methodId(ee), "CALLS", node, "resolved", map("via", "new"));
                } else if (node.getClassBody() == null) {
                    String t = guessFqn(text(node.getIdentifier()));
                    unresolved(t, "<init>", node.getArguments().size(), node);
                }
            }
            return super.visitNewClass(node, v);
        }

        @Override
        public Void visitMemberReference(MemberReferenceTree node, Void v) {
            if (!owners.isEmpty()) {
                Element el = trees.getElement(getCurrentPath());
                if (el instanceof ExecutableElement ee && resolvedOwner(ee)) {
                    edge(owners.peek(), methodId(ee), "CALLS", node, "resolved", map("via", "method-ref"));
                } else {
                    unresolved(guessFqn(text(node.getQualifierExpression())), node.getName().toString(), -1, node);
                }
            }
            return super.visitMemberReference(node, v);
        }

        @Override
        public Void visitIdentifier(IdentifierTree node, Void v) {
            fieldAccess(node);
            return super.visitIdentifier(node, v);
        }

        @Override
        public Void visitMemberSelect(MemberSelectTree node, Void v) {
            fieldAccess(node);
            return super.visitMemberSelect(node, v);
        }

        void fieldAccess(ExpressionTree node) {
            if (owners.isEmpty()) return;
            Element el = trees.getElement(getCurrentPath());
            if (!(el instanceof VariableElement ve)) return;
            if (ve.getKind() != ElementKind.FIELD && ve.getKind() != ElementKind.ENUM_CONSTANT) return;
            if (!(ve.getEnclosingElement() instanceof TypeElement te) || te.getQualifiedName().isEmpty()) return;
            String target = fieldId(ve);
            Tree parent = getCurrentPath().getParentPath().getLeaf();
            boolean write = false, read = true;
            if (parent instanceof AssignmentTree a && a.getVariable() == node) { write = true; read = false; }
            else if (parent instanceof CompoundAssignmentTree c && c.getVariable() == node) write = true;
            else if (parent instanceof UnaryTree u && u.getExpression() == node && isIncDec(u)) write = true;
            if (read) edge(owners.peek(), target, "READS", node, "resolved", null);
            if (write) edge(owners.peek(), target, "WRITES", node, "resolved", null);
        }

        // ---------- helpers ----------

        /** Static receiver type when it is not the declaring type: owners.save() -> OwnerRepository, not CrudRepository. */
        Map<String, Object> receiverProps(MethodInvocationTree node, ExecutableElement ee) {
            if (!(node.getMethodSelect() instanceof MemberSelectTree ms)) return null;
            TypeMirror rt = trees.getTypeMirror(new TreePath(getCurrentPath(), ms.getExpression()));
            if (!(rt instanceof DeclaredType dt) || rt.getKind() != TypeKind.DECLARED
                    || dt.asElement().equals(ee.getEnclosingElement())) return null;
            return map("receivers", new ArrayList<>(List.of(((TypeElement) dt.asElement()).getQualifiedName().toString())));
        }

        /** Model attribute names added in code: model.addAttribute("pet", pet), mav.addObject(owner); "?" when unknown. */
        void modelAdd(MethodInvocationTree node, ExecutableElement ee) {
            String name = ee.getSimpleName().toString();
            if (!MODEL_TYPES.contains(((TypeElement) ee.getEnclosingElement()).getQualifiedName().toString())) return;
            List<? extends ExpressionTree> args = node.getArguments();
            String attr;
            if (BULK_MODEL_ADDS.contains(name)) attr = "?";
            else if (!MODEL_ADDS.contains(name)) return;
            else if (args.size() == 2) {
                if (!bindingCandidate(typeOf(args.get(1)))) return; // numbers, strings, lists never get a binder
                attr = constantString(args.get(0));
            } else if (args.size() == 1) {
                TypeMirror t = typeOf(args.get(0));
                if (!bindingCandidate(t)) return;
                attr = conventionName(t);
            } else return;
            modelAdds.computeIfAbsent(owners.peek(), k -> new TreeSet<>()).add(attr);
        }

        TypeMirror typeOf(ExpressionTree e) { return trees.getTypeMirror(new TreePath(getCurrentPath(), e)); }

        String constantString(ExpressionTree e) {
            if (e instanceof LiteralTree lt && lt.getValue() instanceof String s) return s;
            Element el = trees.getElement(new TreePath(getCurrentPath(), e));
            return el instanceof VariableElement ve && ve.getConstantValue() instanceof String s ? s : "?";
        }

        void unresolved(String receiver, String name, int argc, Tree at) {
            unresolvedCalls++;
            String id = "java:unresolved:" + receiver + "#" + name + "/" + (argc < 0 ? "ref" : argc);
            nodes.putIfAbsent(id, map("type", "node", "id", id, "kind", "Unresolved", "name", name,
                    "fqn", receiver + "#" + name, "framework", "java", "external", true,
                    "props", map("receiver", receiver, "argc", argc)));
            edge(owners.peek(), id, "CALLS", at, "heuristic", null);
        }

        /** Emits one edge per referenced type: List<Owner> gives List and Owner. */
        void typeRefs(Tree t, java.util.function.BiConsumer<String, String> sink) {
            if (t == null) return;
            if (t instanceof ParameterizedTypeTree pt) {
                typeRefs(pt.getType(), sink);
                for (Tree a : pt.getTypeArguments()) typeRefs(a, sink);
            } else if (t instanceof ArrayTypeTree at) {
                typeRefs(at.getType(), sink);
            } else if (t instanceof WildcardTree wt) {
                typeRefs(wt.getBound(), sink);
            } else if (t instanceof IdentifierTree || t instanceof MemberSelectTree) {
                typeRef(t, (id, ev) -> { if (!id.startsWith("java:type:java.lang.")) sink.accept(id, ev); });
            }
        }

        void typeRef(Tree t, java.util.function.BiConsumer<String, String> sink) {
            if (t instanceof ParameterizedTypeTree pt) t = pt.getType();
            if (t instanceof AnnotatedTypeTree at) t = at.getUnderlyingType();
            Element el = trees.getElement(new TreePath(getCurrentPath(), t));
            if (el instanceof TypeElement te && te.asType().getKind() != TypeKind.ERROR
                    && !te.getQualifiedName().isEmpty()) {
                sink.accept(typeId(te), "resolved");
            } else if (el instanceof TypeParameterElement) {
                // generic type variable (T): nothing to link
            } else {
                String guess = guessFqn(text(t));
                sink.accept("java:type:" + (guess.contains(".") ? guess : "?" + guess), "heuristic");
            }
        }

        String typeNameOrGuess(TypeMirror rt, ExpressionTree expr) {
            return validName(rawTypeNameOrGuess(rt, expr));
        }

        String validName(String s) {
            return s != null && s.matches("[A-Za-z_$][\\w$]*(\\.[A-Za-z_$][\\w$]*)*") ? s : "?";
        }

        String rawTypeNameOrGuess(TypeMirror rt, ExpressionTree expr) {
            if (rt instanceof DeclaredType dt && rt.getKind() == TypeKind.DECLARED
                    && dt.asElement().asType().getKind() != TypeKind.ERROR) {
                return ((TypeElement) dt.asElement()).getQualifiedName().toString();
            }
            // a variable whose declared type is missing from the classpath: use what the source says
            Element target = trees.getElement(new TreePath(getCurrentPath(), expr));
            if (target != null && declaredVarTypes.containsKey(target)) return declaredVarTypes.get(target);
            if (target instanceof TypeElement te && !te.getQualifiedName().isEmpty()) {
                String q = te.getQualifiedName().toString(); // static call: Foo.bar()
                return te.asType().getKind() == TypeKind.ERROR ? guessFqn(q) : q;
            }
            if (rt != null && rt.getKind() == TypeKind.ERROR) {
                String s = rt.toString();
                int lt = s.indexOf('<');
                if (lt > 0) s = s.substring(0, lt);
                if (s.isEmpty() || s.startsWith(".") || s.contains("<any>")) return "?";
                return guessFqn(s);
            }
            // static call on an unresolved class name, e.g. Foo.bar()
            if (expr instanceof IdentifierTree it && Character.isUpperCase(it.getName().toString().charAt(0))) {
                return guessFqn(it.getName().toString());
            }
            return "?";
        }

        /** Best guess for a type written in source when javac could not resolve it. */
        String guessFqn(String written) {
            String s = written.replaceAll("<.*>", "").replace("@", "").trim();
            if (s.contains(".")) {
                String first = s.substring(0, s.indexOf('.'));
                if (imports.containsKey(first)) return imports.get(first) + s.substring(first.length());
                return s;
            }
            if (imports.containsKey(s)) return imports.get(s);
            return s;
        }

        void node(String id, String kind, String name, String fqn, Tree t, Map<String, Object> props) {
            long start = pos.getStartPosition(cu, t), end = pos.getEndPosition(cu, t);
            long first = line(start), last = line(end);
            if (generatedDepth > 0) {
                // no source of its own: point at the annotation that generates it
                AnnotationTree a = generatingAnnotation(start, kind, name);
                if (props == null) props = new LinkedHashMap<>();
                props.put("generated", "lombok");
                if (a != null) {
                    first = line(pos.getStartPosition(cu, a));
                    last = line(pos.getEndPosition(cu, a));
                    generatedDepth--;  // the annotation is real source
                    props.put("generatedBy", text(a));
                    generatedDepth++;
                } else {
                    last = first;
                }
                if (first < 0 && !typeStack.isEmpty() && nodes.get(typeStack.peek()) != null) {
                    first = last = (Long) nodes.get(typeStack.peek()).get("line");
                }
            }
            Map<String, Object> n = map("type", "node", "id", id, "kind", kind, "name", name, "fqn", fqn,
                    "file", file, "line", first, "endLine", last, "framework", "java");
            if (props != null) {
                props.values().removeIf(Objects::isNull);
                n.put("props", props);
            }
            nodes.put(id, n);
        }

        void edge(String from, String to, String kind, Tree at, String evidence, Map<String, Object> props) {
            if (from == null || to == null) return;
            long ln = at == null ? -1 : line(pos.getStartPosition(cu, at));
            String key = from + "|" + to + "|" + kind;
            Map<String, Object> e = edges.get(key);
            if (e == null) {
                Map<String, Object> p = props == null ? new LinkedHashMap<>() : new LinkedHashMap<>(props);
                p.put("count", 1);
                p.put("lines", new ArrayList<>(List.of(ln)));
                e = map("type", "edge", "from", from, "to", to, "kind", kind, "file", file, "line", ln,
                        "evidence", evidence, "props", p);
                edges.put(key, e);
            } else {
                @SuppressWarnings("unchecked") Map<String, Object> p = (Map<String, Object>) e.get("props");
                p.put("count", (Integer) p.get("count") + 1);
                @SuppressWarnings("unchecked") List<Object> lines = (List<Object>) p.get("lines");
                if (lines.size() < 5 && file.equals(e.get("file"))) lines.add(ln);
                if (props != null && props.get("receivers") instanceof List<?> rs) {
                    @SuppressWarnings("unchecked") List<Object> cur =
                            (List<Object>) p.computeIfAbsent("receivers", k -> new ArrayList<>());
                    for (Object r : rs) if (!cur.contains(r)) cur.add(r);
                }
            }
        }

        void overrides(ExecutableElement m, TypeElement owner, String id, Tree at) {
            if (m.getKind() != ElementKind.METHOD || m.getModifiers().contains(Modifier.STATIC)) return;
            Set<String> seen = new HashSet<>();
            Deque<TypeMirror> todo = new ArrayDeque<>(types.directSupertypes(owner.asType()));
            while (!todo.isEmpty()) {
                TypeMirror t = todo.pop();
                if (!(t instanceof DeclaredType dt) || t.getKind() != TypeKind.DECLARED) continue;
                TypeElement st = (TypeElement) dt.asElement();
                if (!seen.add(st.getQualifiedName().toString())) continue;
                for (ExecutableElement sm : ElementFilter.methodsIn(st.getEnclosedElements())) {
                    if (elements.overrides(m, sm, owner)) edge(id, methodId(sm), "OVERRIDES", at, "resolved", null);
                }
                todo.addAll(types.directSupertypes(t));
            }
        }

        long line(long p) { return p < 0 ? -1 : cu.getLineMap().getLineNumber(p); }

        String text(Tree t) {
            if (t == null) return "";
            if (generatedDepth > 0) return t.toString().replaceAll("\\s+", " "); // positions borrowed from elsewhere
            long s = pos.getStartPosition(cu, t), e = pos.getEndPosition(cu, t);
            if (s < 0 || e < s || e > source.length()) return t.toString();
            return source.subSequence((int) s, (int) e).toString().replaceAll("\\s+", " ");
        }

        String signature(MethodTree m) {
            String params = m.getParameters().stream().map(p -> text(p.getType()) + " " + p.getName())
                    .collect(Collectors.joining(", "));
            String ret = m.getReturnType() == null ? "" : text(m.getReturnType()) + " ";
            return ret + m.getName() + "(" + params + ")";
        }
    }

    // =====================================================================================
    // Lombok
    // =====================================================================================

    /** The first classpath jar that holds Lombok's annotation processor (any scope Maven put there). */
    static Path findLombok(String cp) {
        for (String e : cp.split(File.pathSeparator)) {
            if (e.isBlank() || !e.toLowerCase().contains("lombok") || !e.endsWith(".jar")) continue;
            Path p = Path.of(e.trim()).toAbsolutePath().normalize();
            if (!Files.isRegularFile(p)) continue;
            try (JarFile j = new JarFile(p.toFile())) {
                if (j.getEntry(LOMBOK_PROCESSOR.replace('.', '/') + ".class") != null) return p;
            } catch (IOException ignored) {
                // not a readable jar
            }
        }
        return null;
    }

    boolean onClasspath(Path jar) {
        for (String e : classpath.split(File.pathSeparator)) {
            if (!e.isBlank() && Path.of(e.trim()).toAbsolutePath().normalize().equals(jar)) return true;
        }
        return false;
    }

    /** Lombok-Version from the jar's manifest, else the version in its file name. */
    static String lombokVersion(Path jar) {
        try (JarFile j = new JarFile(jar.toFile())) {
            String v = j.getManifest() == null ? null : j.getManifest().getMainAttributes().getValue("Lombok-Version");
            if (v != null) return v;
        } catch (IOException ignored) {
            // fall back to the name
        }
        var m = java.util.regex.Pattern.compile("lombok-(\\d[\\w.-]*)\\.jar").matcher(jar.getFileName().toString());
        return m.matches() ? m.group(1) : "unknown";
    }

    /** Remembers the classes and members as written, so the ones Lombok adds can be told apart, and each
     *  annotation by its start offset: Lombok gives what it generates the position of the annotation that asked. */
    void recordSourceTrees(CompilationUnitTree cu) {
        SourcePositions sp = trees.getSourcePositions();
        Map<Long, AnnotationTree> at = new HashMap<>();
        new TreeScanner<Void, Void>() {
            @Override
            public Void visitClass(ClassTree c, Void v) {
                sourceTrees.add(c);
                sourceTrees.addAll(c.getMembers());
                return super.visitClass(c, v);
            }

            @Override
            public Void visitAnnotation(AnnotationTree a, Void v) {
                at.put(sp.getStartPosition(cu, a), a);
                return super.visitAnnotation(a, v);
            }
        }.scan(cu, null);
        annotationsAt.put(cu, at);
    }

    /** Lombok annotations that add members (not configuration ones such as @Accessors). */
    static final Set<String> LOMBOK_ANNOTATIONS = Set.of("Getter", "Setter", "Data", "Value", "Builder", "SuperBuilder",
            "ToString", "EqualsAndHashCode", "NoArgsConstructor", "RequiredArgsConstructor", "AllArgsConstructor", "With",
            "Wither", "Delegate", "FieldNameConstants", "StandardException", "UtilityClass", "Slf4j", "XSlf4j", "Log",
            "Log4j", "Log4j2", "CommonsLog", "JBossLog", "Flogger", "CustomLog");

    /** Does the member's name or kind say this annotation made it (getX by @Getter, toString by @ToString...)? */
    static boolean lombokHint(String ann, String kind, String name) {
        return switch (ann) {
            case "Getter" -> kind.equals("Method") && (name.startsWith("get") || name.startsWith("is"));
            case "Setter" -> kind.equals("Method") && name.startsWith("set");
            case "With", "Wither" -> kind.equals("Method") && name.startsWith("with");
            case "ToString" -> name.equals("toString");
            case "EqualsAndHashCode" -> name.equals("equals") || name.equals("hashCode") || name.equals("canEqual");
            case "NoArgsConstructor", "RequiredArgsConstructor", "AllArgsConstructor" -> kind.equals("Constructor");
            case "Slf4j", "XSlf4j", "Log", "Log4j", "Log4j2", "CommonsLog", "JBossLog", "Flogger", "CustomLog" ->
                    kind.equals("Field");
            default -> false;
        };
    }

    long generatedMembers() {
        return nodes.values().stream().filter(n -> n.get("props") instanceof Map<?, ?> p && p.containsKey("generated")).count();
    }

    static void deleteTree(Path dir) {
        if (dir == null) return;
        try (Stream<Path> w = Files.walk(dir)) {
            w.sorted(Comparator.reverseOrder()).forEach(p -> p.toFile().delete());
        } catch (IOException e) {
            System.err.println("warning: could not delete " + dir + ": " + e);
        }
    }

    // =====================================================================================
    // IDs and small helpers
    // =====================================================================================

    boolean resolvedOwner(ExecutableElement ee) {
        if (!(ee.getEnclosingElement() instanceof TypeElement te) || te.asType().getKind() == TypeKind.ERROR) return false;
        // a library method with unresolvable parameter types cannot get a stable ID
        return declaredMethodIds.containsKey(ee) || ee.getParameters().stream().noneMatch(p -> containsError(p.asType()));
    }

    static boolean containsError(TypeMirror t) {
        if (t.getKind() == TypeKind.ERROR) return true;
        if (t instanceof ArrayType at) return containsError(at.getComponentType());
        if (t instanceof DeclaredType dt) return dt.getTypeArguments().stream().anyMatch(GraphExtractor::containsError);
        return false;
    }

    String typeId(TypeElement te) { return "java:type:" + te.getQualifiedName(); }

    String fieldId(VariableElement ve) {
        return "java:field:" + ((TypeElement) ve.getEnclosingElement()).getQualifiedName() + "#" + ve.getSimpleName();
    }

    String methodId(ExecutableElement ee) {
        String declared = declaredMethodIds.get(ee);
        if (declared != null) return declared;
        TypeElement owner = (TypeElement) ee.getEnclosingElement();
        String name = ee.getKind() == ElementKind.CONSTRUCTOR ? "<init>" : ee.getSimpleName().toString();
        String params = ee.getParameters().stream()
                .map(p -> types.erasure(p.asType()).toString())
                .collect(Collectors.joining(","));
        if (ee.isVarArgs()) params = params.replaceAll("\\[\\]$", "...");
        return "java:method:" + owner.getQualifiedName() + "#" + name + "(" + params + ")";
    }

    static String typeKind(TypeElement te) {
        return switch (te.getKind()) {
            case INTERFACE -> "Interface";
            case ENUM -> "Enum";
            case RECORD -> "Record";
            case ANNOTATION_TYPE -> "Annotation";
            default -> "Class";
        };
    }

    static List<String> modifiers(Element e) {
        return e.getModifiers().stream().map(Modifier::toString).toList();
    }

    static boolean isIncDec(UnaryTree u) {
        return switch (u.getKind()) {
            case PREFIX_INCREMENT, PREFIX_DECREMENT, POSTFIX_INCREMENT, POSTFIX_DECREMENT -> true;
            default -> false;
        };
    }

    String rel(Path p) {
        Path a = p.toAbsolutePath().normalize();
        return (a.startsWith(root) ? root.relativize(a) : a).toString().replace('\\', '/');
    }

    String gitCommit() {
        try {
            Process pr = new ProcessBuilder("git", "-C", root.toString(), "rev-parse", "HEAD")
                    .redirectErrorStream(true).start();
            String s = new String(pr.getInputStream().readAllBytes(), StandardCharsets.UTF_8).trim();
            return pr.waitFor() == 0 ? s : null;
        } catch (Exception e) {
            return null;
        }
    }

    static String sha256(Path p) {
        try {
            byte[] d = MessageDigest.getInstance("SHA-256").digest(Files.readAllBytes(p));
            StringBuilder sb = new StringBuilder();
            for (byte b : d) sb.append(String.format("%02x", b));
            return sb.toString();
        } catch (Exception e) {
            return null;
        }
    }

    static String readQuietly(Path p) {
        try { return Files.readString(p); } catch (IOException e) { die("Cannot read " + p); return ""; }
    }

    static void die(String msg) {
        System.err.println(msg);
        System.exit(2);
    }

    static Map<String, Object> map(Object... kv) {
        Map<String, Object> m = new LinkedHashMap<>();
        for (int i = 0; i < kv.length; i += 2) m.put((String) kv[i], kv[i + 1]);
        return m;
    }

    // ---------- minimal JSON writer ----------

    static void write(Writer w, Object o) throws IOException {
        StringBuilder sb = new StringBuilder();
        json(sb, o);
        w.write(sb.append('\n').toString());
    }

    static void json(StringBuilder sb, Object o) {
        if (o == null) sb.append("null");
        else if (o instanceof String s) str(sb, s);
        else if (o instanceof Number || o instanceof Boolean) sb.append(o);
        else if (o instanceof Map<?, ?> m) {
            sb.append('{');
            boolean first = true;
            for (var e : m.entrySet()) {
                if (e.getValue() == null) continue;
                if (!first) sb.append(',');
                first = false;
                str(sb, String.valueOf(e.getKey()));
                sb.append(':');
                json(sb, e.getValue());
            }
            sb.append('}');
        } else if (o instanceof Collection<?> c) {
            sb.append('[');
            boolean first = true;
            for (Object x : c) {
                if (!first) sb.append(',');
                first = false;
                json(sb, x);
            }
            sb.append(']');
        } else str(sb, o.toString());
    }

    static void str(StringBuilder sb, String s) {
        sb.append('"');
        for (char c : s.toCharArray()) {
            switch (c) {
                case '"' -> sb.append("\\\"");
                case '\\' -> sb.append("\\\\");
                case '\n' -> sb.append("\\n");
                case '\r' -> sb.append("\\r");
                case '\t' -> sb.append("\\t");
                default -> {
                    if (c < 0x20) sb.append(String.format("\\u%04x", (int) c));
                    else sb.append(c);
                }
            }
        }
        sb.append('"');
    }
}
