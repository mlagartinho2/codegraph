#!/usr/bin/env python3
"""Test codegraph as an LLM agent's tool, against any OpenAI-compatible chat API.

    export OPENAI_BASE_URL=https://your-gateway/v1   OPENAI_API_KEY=...   OPENAI_MODEL=qwen3.6-27b

    # one question
    agent/ask.py --db ~/codegraph-data/codegraph.db "Who calls OwnerRepository.findById?"

    # the whole question set, graph tools vs. plain file tools, saved for comparison
    agent/ask.py --db ~/codegraph-data/codegraph.db --questions agent/questions-petclinic.json --out graph.json
    agent/ask.py --mode files --root ~/projects/spring-petclinic \
                 --questions agent/questions-petclinic.json --out files.json

Modes:
  graph  the model gets only the codegraph tools from agent/tools.json
  files  baseline: the model gets list_files, grep and read_file over the checkout

Standard library only. Set SSL_CERT_FILE if your gateway uses an internal certificate authority.
"""
import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CODEGRAPH = os.path.join(HERE, "..", "codegraph.py")
MAX_TOOL_OUTPUT = 15000

GRAPH_PROMPT = """You answer questions about a Java code base. You cannot open files; you can only use the
code graph tools. Start with find_symbol to get exact ids, then use get_callers, get_callees,
get_node (relationships, annotations and their arguments, field reads and writes) and get_source
(the code of one symbol). Name classes and methods exactly, with file and line where you have them.
If a tool result is truncated, has warnings, or relies on 'heuristic' evidence, say the answer may
be incomplete. Do not guess beyond what the tools show."""

FILES_PROMPT = """You answer questions about a Java code base. Use list_files, grep and read_file to
inspect the source. Name classes and methods exactly, with file and line where you have them. Do not
guess beyond what you have read."""

FILE_TOOLS = [
    {"type": "function", "function": {
        "name": "list_files", "description": "List files in the repository matching a glob, e.g. '**/*.java'.",
        "parameters": {"type": "object", "properties": {"glob": {"type": "string"}}, "required": ["glob"]}}},
    {"type": "function", "function": {
        "name": "grep", "description": "Search file contents with a regular expression. Returns file:line: text.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"},
            "glob": {"type": "string", "description": "Optional file glob, default all source files"}},
            "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "read_file", "description": "Read lines of a file (max 300 lines per call).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
            "required": ["path"]}}},
]

SOURCE_EXT = (".java", ".xml", ".properties", ".yml", ".yaml", ".html", ".jsp", ".js", ".ts", ".tsx", ".sql")


# ---------------------------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------------------------

def graph_tools():
    with open(os.path.join(HERE, "tools.json"), encoding="utf-8") as f:
        tools = json.load(f)
    return [{"type": t["type"], "function": t["function"]} for t in tools]


def run_graph_tool(name, args, db):
    flags = {"kind": "--kind", "limit": "--limit", "depth": "--depth", "context": "--context", "repo": "--repo"}
    commands = {"find_symbol": ("find-symbol", "query"), "get_callers": ("callers", "ref"),
                "get_callees": ("callees", "ref"), "get_source": ("source", "ref"), "get_node": ("node", "ref")}
    if name not in commands:
        return json.dumps({"error": f"unknown tool {name}"})
    cmd, positional = commands[name]
    if positional not in args:
        return json.dumps({"error": f"missing argument '{positional}'"})
    argv = [sys.executable, CODEGRAPH, "--db", db, cmd, str(args[positional])]
    for k, flag in flags.items():
        if args.get(k) is not None:
            argv += [flag, str(args[k])]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    return p.stdout.strip() or p.stderr.strip()


def walk(root):
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in (".git", "target", "node_modules", "build", ".idea")]
        for fn in files:
            yield os.path.relpath(os.path.join(d, fn), root)


def run_file_tool(name, args, root):
    if name == "list_files":
        g = args.get("glob", "**/*")
        hits = [p for p in walk(root) if fnmatch.fnmatch(p, g) or fnmatch.fnmatch(p, g.replace("**/", ""))]
        return "\n".join(hits[:300]) + (f"\n... {len(hits) - 300} more" if len(hits) > 300 else "")
    if name == "grep":
        try:
            rx = re.compile(args["pattern"])
        except (re.error, KeyError) as e:
            return f"error: {e}"
        g, out = args.get("glob"), []
        for p in walk(root):
            if g and not (fnmatch.fnmatch(p, g) or fnmatch.fnmatch(p, g.replace("**/", ""))):
                continue
            if not g and not p.endswith(SOURCE_EXT):
                continue
            try:
                with open(os.path.join(root, p), encoding="utf-8", errors="replace") as f:
                    for i, line in enumerate(f, 1):
                        if rx.search(line):
                            out.append(f"{p}:{i}: {line.rstrip()}")
            except OSError:
                continue
            if len(out) >= 150:
                out.append("... more matches truncated")
                break
        return "\n".join(out) or "no matches"
    if name == "read_file":
        path = os.path.normpath(os.path.join(root, args.get("path", "")))
        if not path.startswith(os.path.abspath(root)):
            return "error: path outside the repository"
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError as e:
            return f"error: {e}"
        s = max(1, int(args.get("start_line") or 1))
        e = min(len(lines), int(args.get("end_line") or s + 299), s + 299)
        return "\n".join(f"{i:5d}  {lines[i - 1]}" for i in range(s, e + 1))
    return f"error: unknown tool {name}"


# ---------------------------------------------------------------------------------------------
# chat loop
# ---------------------------------------------------------------------------------------------

def chat(base_url, api_key, payload):
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        sys.exit(f"API error {e.code}: {e.read().decode('utf-8', 'replace')[:2000]}")


def ask(question, a, log):
    tools = graph_tools() if a.mode == "graph" else FILE_TOOLS
    messages = [{"role": "system", "content": GRAPH_PROMPT if a.mode == "graph" else FILES_PROMPT},
                {"role": "user", "content": question}]
    calls, usage, started = [], {"prompt_tokens": 0, "completion_tokens": 0}, time.time()
    for _ in range(a.max_steps):
        resp = chat(a.base_url, a.api_key, {"model": a.model, "messages": messages, "tools": tools,
                                            "tool_choice": "auto", "temperature": 0})
        for k in usage:
            usage[k] += (resp.get("usage") or {}).get(k, 0) or 0
        msg = resp["choices"][0]["message"]
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            return {"answer": msg.get("content") or "", "toolCalls": calls, "usage": usage,
                    "seconds": round(time.time() - started, 1)}
        messages.append({"role": "assistant", "content": msg.get("content"), "tool_calls": tool_calls})
        for tc in tool_calls:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args, result = {}, "error: arguments were not valid JSON"
            else:
                result = run_graph_tool(name, args, a.db) if a.mode == "graph" else run_file_tool(name, args, a.root)
            if len(result) > MAX_TOOL_OUTPUT:
                result = result[:MAX_TOOL_OUTPUT] + "\n... [output truncated]"
            calls.append({"tool": name, "args": args, "resultChars": len(result)})
            log(f"  -> {name} {json.dumps(args)} ({len(result)} chars)")
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
    return {"answer": "(stopped: step limit reached)", "toolCalls": calls, "usage": usage,
            "seconds": round(time.time() - started, 1)}


def score(answer, groups):
    """Each group lists acceptable spellings of one fact; a group counts if any spelling appears."""
    text = answer.lower()
    found = [any(alt.lower() in text for alt in g) for g in groups]
    return sum(found), [g[0] for g, ok in zip(groups, found) if not ok]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("question", nargs="?")
    p.add_argument("--questions", help="JSON question set")
    p.add_argument("--only", help="comma-separated question ids")
    p.add_argument("--mode", choices=["graph", "files"], default="graph")
    p.add_argument("--db", default=os.environ.get("CODEGRAPH_DB", "codegraph.db"))
    p.add_argument("--root", help="repository checkout (files mode)")
    p.add_argument("--model", default=os.environ.get("OPENAI_MODEL"))
    p.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL"))
    p.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY", "none"))
    p.add_argument("--max-steps", type=int, default=15)
    p.add_argument("--out", help="save full results as JSON")
    p.add_argument("--quiet", action="store_true")
    a = p.parse_args()

    if not a.base_url or not a.model:
        sys.exit("Set OPENAI_BASE_URL and OPENAI_MODEL (or pass --base-url and --model)")
    if a.mode == "files" and not a.root:
        sys.exit("--mode files needs --root <repository checkout>")
    if a.mode == "graph" and not os.path.exists(a.db):
        sys.exit(f"Database not found: {a.db}")
    if a.root:
        a.root = os.path.abspath(os.path.expanduser(a.root))

    if a.questions:
        with open(a.questions, encoding="utf-8") as f:
            cases = json.load(f)
        if a.only:
            keep = set(a.only.split(","))
            cases = [c for c in cases if c["id"] in keep]
    elif a.question:
        cases = [{"id": "q", "question": a.question, "expect": []}]
    else:
        sys.exit("Give a question or --questions FILE")

    log = (lambda s: None) if a.quiet else (lambda s: print(s, file=sys.stderr))
    results = []
    for c in cases:
        log(f"\n[{c['id']}] {c['question']}")
        r = ask(c["question"], a, log)
        hit, missing = score(r["answer"], c.get("expect", []))
        r.update({"id": c["id"], "question": c["question"], "score": f"{hit}/{len(c.get('expect', []))}",
                  "missing": missing})
        results.append(r)
        if len(cases) == 1 or not a.quiet:
            print(f"\n{r['answer']}\n", file=sys.stderr if a.questions else sys.stdout)

    if a.questions:
        print(f"\n{'id':<20} {'score':>6} {'tools':>6} {'tokens':>8} {'secs':>6}  missing")
        for r in results:
            print(f"{r['id']:<20} {r['score']:>6} {len(r['toolCalls']):>6} "
                  f"{r['usage']['prompt_tokens'] + r['usage']['completion_tokens']:>8} {r['seconds']:>6}  "
                  f"{', '.join(r['missing'])}")
        got = sum(int(r["score"].split("/")[0]) for r in results)
        total = sum(int(r["score"].split("/")[1]) for r in results)
        print(f"\nfacts found: {got}/{total}   mode: {a.mode}   model: {a.model}")
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump({"mode": a.mode, "model": a.model, "results": results}, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
