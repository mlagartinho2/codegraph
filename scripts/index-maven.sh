#!/usr/bin/env bash
# Index a Maven project (single or multi-module) into the code graph.
#
#   scripts/index-maven.sh <maven-project-dir> <repo-name> [db-file [extractor options...]]
#
# Resolves the full classpath with Maven so library calls resolve exactly, extracts every
# src/main/java plus target/generated-sources (run `mvn compile` first if you use MapStruct,
# OpenAPI generators etc.), then loads the result. Set SKIP_MAVEN=1 to reuse the last classpath.
# The classpath includes every scope, so a `provided` Lombok is found and run; extractor options such
# as --lombok-jar PATH or --no-processors follow the db-file.
set -euo pipefail

if [ $# -lt 2 ]; then
  echo "usage: $0 <maven-project-dir> <repo-name> [db-file [extractor options...]]" >&2
  exit 2
fi

HERE="$(cd "$(dirname "$0")/.." && pwd)"
PROJECT="$(cd "$1" && pwd)"
NAME="$2"
DB="${3:-$PWD/codegraph.db}"
shift $(( $# < 3 ? $# : 3 ))  # what is left goes to the extractor
OUT="$PWD/$NAME.jsonl"
SPRING_OUT="$PWD/$NAME.spring.jsonl"
CP_FILE="$PWD/$NAME.classpath.txt"

if [ "${SKIP_MAVEN:-0}" != "1" ]; then
  echo "Resolving the classpath with Maven..." >&2
  (cd "$PROJECT" && mvn -q -B dependency:build-classpath -Dmdep.outputFile=target/codegraph-classpath.txt)
  find "$PROJECT" -path '*/target/codegraph-classpath.txt' -exec cat {} \; -exec echo \; \
    | tr ':' '\n' | grep -v '^$' | sort -u | paste -sd: - > "$CP_FILE"
fi
[ -f "$CP_FILE" ] || : > "$CP_FILE"

SRC_ARGS=()
while IFS= read -r d; do
  SRC_ARGS+=(--src "$d")
done < <(
  find "$PROJECT" -type d -path '*/src/main/java' -not -path '*/target/*' -not -path '*/node_modules/*'
  find "$PROJECT" -type d -path '*/target/generated-sources' -not -path '*/node_modules/*'
)
if [ ${#SRC_ARGS[@]} -eq 0 ]; then
  echo "No src/main/java directories found under $PROJECT" >&2
  exit 1
fi

java "$HERE/extractor-java/GraphExtractor.java" --repo "$NAME" --root "$PROJECT" \
  "${SRC_ARGS[@]}" --cp-file "$CP_FILE" --out "$OUT" --spring-out "$SPRING_OUT" "$@"
python3 "$HERE/codegraph.py" --db "$DB" load "$OUT"
python3 "$HERE/codegraph.py" --db "$DB" load "$SPRING_OUT"
