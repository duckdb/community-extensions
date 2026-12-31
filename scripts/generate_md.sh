#!/usr/bin/env bash

# first run scripts/fetch_extensions.md, then invoke this file

set -eo pipefail

if [ $# -lt 1 ]; then
    echo "Usage: ./scripts/generate_md.sh path_to_duckdb_binary [path_to_duckdb_binary...]"
    echo "Pass the same binaries, in the same order (newest DuckDB version first), as to fetch_extensions.sh"
    exit 1
fi

curl -s https://community-extensions.duckdb.org/downloads-last-week.json -o build/downloads-last-week.json
curl -sf https://raw.githubusercontent.com/duckdb/duckdb-web/main/_data/past_releases.csv -o build/duckdb-releases.csv

# Pair every installed extension with the binary of the DuckDB version it was installed for.
# An extension installed for several versions is documented with the first (newest) one.
EXTENSION_DIRS=()
for binary in "$@"; do
    platform=$($binary -init /dev/null -csv -c "PRAGMA platform" | tail -n1)
    version_raw=$($binary -init /dev/null -csv -c "PRAGMA version" | tail -n1)
    version=$(echo "$version_raw-,$version_raw" | cut -d '-' -f 2 | cut -d ',' -f 2)
    EXTENSION_DIRS+=("build/extension_dir/$version/$platform")
done
EXTENSIONS_TO_DOCUMENT=()
# Sorted by name, so the generated extensions list stays alphabetical
for extension_full in $(ls "${EXTENSION_DIRS[@]}" 2>/dev/null | grep '\.duckdb_extension$' | sort -u); do
    for i in "${!EXTENSION_DIRS[@]}"; do
        if [ -e "${EXTENSION_DIRS[$i]}/$extension_full" ]; then
            EXTENSIONS_TO_DOCUMENT+=("${@:$((i + 1)):1}|${EXTENSION_DIRS[$i]}/$extension_full")
            break
        fi
    done
done

DOCS=build/docs

rm -rf $DOCS
mkdir -p $DOCS

EXTENSIONS_CSV=$DOCS/community_extensions.csv
echo "name,repo,ref,description" > $EXTENSIONS_CSV
for entry in "${EXTENSIONS_TO_DOCUMENT[@]}";
do
    DUCKDB_BINARY="${entry%%|*} -init /dev/null"
    extension_file="${entry#*|}"
    extension_full=$(basename -- $extension_file)
    extension="${extension_full%%.*}"
    echo "Generating docs for $extension using ${entry%%|*}"

    {
      EXTENSION_SCREENSHOT=$DOCS/../screenshot/$extension.md
      EXTENSION_README=$DOCS/$extension.md
      things="extensions functions settings types"
      rm -f pre.db
      rm -f post.db
      for thing in $things; do
         $DUCKDB_BINARY -unsigned pre.db -c "SET extension_directory = 'build/extensions'; INSTALL httpfs; LOAD httpfs; CREATE OR REPLACE TABLE $thing AS FROM duckdb_$thing();"
         rm -rf temp
         $DUCKDB_BINARY -unsigned post.db -c "SET extension_directory = 'build/extensions'; LOAD httpfs; FORCE INSTALL $extension FROM 'build/extension_dir'; LOAD $extension; CREATE OR REPLACE TABLE $thing AS FROM duckdb_$thing();"
         rm -rf temp
      done

      mkdir -p $DOCS/$extension
      mkdir -p $DOCS/../screenshot

      # Run before $extension is replaced by an alias' canonical name below, so the matrix
      # reflects the binaries for the name this page tells users to INSTALL
      COMPATIBILITY_MATRIX=$(python3 scripts/compatibility_matrix.py $extension build/duckdb-releases.csv)
      
      $DUCKDB_BINARY post.db -c "CREATE MACRO jekyll_format_function(f) AS f.regexp_replace('({{|}})','{% raw %}\\1{% endraw %}', 'g');"
      $DUCKDB_BINARY post.db -c "ATTACH 'pre.db'; CREATE OR REPLACE TABLE fun_no_overload AS SELECT function_name, function_type, split_part(description, chr(10), 1) as description, comment, CASE WHEN examples = [] THEN '' ELSE '[' || examples.list_transform(lambda x: x.jekyll_format_function()).list_reduce(lambda x, y : x || ', ' || y) || ']' END AS examples FROM (FROM (SELECT function_name, function_type, description, comment, examples FROM functions ORDER BY function_name, function_type) EXCEPT (SELECT function_name, function_type, description, comment, examples FROM pre.functions ORDER BY function_name, function_type)) GROUP BY ALL ORDER BY function_name, function_type;"
      $DUCKDB_BINARY post.db -c "ATTACH 'pre.db'; CREATE OR REPLACE TABLE fun_with_overload AS SELECT function_name, function_type, split_part(description, chr(10), 1) as description, comment, CASE WHEN examples = [] THEN '' ELSE '[' || examples.list_transform(lambda x: x.jekyll_format_function()).list_reduce(lambda x, y : x || ', ' || y) || ']' END AS examples FROM (FROM ( SELECT count(*), function_name, function_type, description, comment, examples FROM functions GROUP BY ALL ORDER BY function_name, function_type) EXCEPT (SELECT count(*), function_name, function_type, description, comment, examples FROM pre.functions GROUP BY ALL ORDER BY function_name, function_type)) GROUP BY ALL ORDER BY function_name, function_type;"
      $DUCKDB_BINARY $DOCS/$extension.db -c "ATTACH 'post.db'; CREATE OR REPLACE TABLE functions AS FROM post.fun_no_overload GROUP BY ALL ORDER BY ALL;"
      $DUCKDB_BINARY $DOCS/$extension.db -c "ATTACH 'post.db'; CREATE OR REPLACE TABLE functions_overloads AS FROM post.fun_with_overload EXCEPT FROM post.fun_no_overload GROUP BY ALL ORDER BY ALL;"
      $DUCKDB_BINARY $DOCS/$extension.db -c "ATTACH 'pre.db'; ATTACH 'post.db'; CREATE OR REPLACE TABLE new_settings AS FROM ( SELECT * EXCLUDE (value) FROM post.settings ORDER BY name) EXCEPT (SELECT * EXCLUDE (value) FROM pre.settings ORDER BY name) ORDER BY name;"
      # Some settings default to a value computed at load time, which would change the page on every docs update.
      # Show a fixed example value for these instead.
      if [ "$extension" = "boilstream" ]; then
         $DUCKDB_BINARY $DOCS/$extension.db -c "UPDATE new_settings SET typed_value = CASE name WHEN 'quack_default_client_id' THEN '7c45914d-0725-462d-84d7-08a5f4282ae0'::VARIANT WHEN 'quack_loaded_at_us' THEN 1796852880210085::BIGINT::VARIANT END WHERE name IN ('quack_default_client_id', 'quack_loaded_at_us');"
      fi
      $DUCKDB_BINARY $DOCS/$extension.db -c "ATTACH 'pre.db'; ATTACH 'post.db'; CREATE OR REPLACE TABLE description AS FROM ( SELECT * EXCLUDE (install_path, loaded, installed) FROM post.extensions ORDER BY extension_name) EXCEPT (SELECT * EXCLUDE (install_path, loaded, installed) FROM pre.extensions ORDER BY extension_name) ORDER BY extension_name;"
      $DUCKDB_BINARY $DOCS/$extension.db -c "ATTACH 'pre.db'; ATTACH 'post.db'; CREATE OR REPLACE TABLE types AS FROM ( SELECT type_name, type_size, logical_type, type_category, internal FROM post.types ORDER BY ALL) EXCEPT (SELECT type_name, type_size, logical_type, type_category, internal FROM pre.types ORDER BY ALL) ORDER BY type_name;"

      if [ -s "extensions/$extension/docs/function_descriptions.csv" ]; then
         cp extensions/$extension/docs/function_descriptions.csv $DOCS/functions.csv
         $DUCKDB_BINARY $DOCS/$extension.db -c "CREATE MACRO jekyll_format_function(f) AS f.regexp_replace('({{|}})', '{% raw %}\\1{% endraw %}', 'g');"
         $DUCKDB_BINARY $DOCS/$extension.db -c "CREATE TABLE tmp AS SELECT function_name, function_type, other.description as description, other.comment as comment, '[' || other.example.jekyll_format_function() || ']' as examples FROM functions LEFT JOIN read_csv('$DOCS/functions.csv') AS other ON function_name == other.function; DROP TABLE functions; CREATE TABLE functions AS FROM tmp; DROP TABLE tmp;"
         $DUCKDB_BINARY $DOCS/$extension.db -c "CREATE TABLE tmp AS SELECT function_name, function_type, other.description as description, other.comment as comment, '[' || other.example.jekyll_format_function() || ']' as examples FROM functions_overloads LEFT JOIN read_csv('$DOCS/functions.csv') AS other ON function_name == other.function; DROP TABLE functions_overloads; CREATE TABLE functions_overloads AS FROM tmp; DROP TABLE tmp;"
         rm $DOCS/functions.csv
      fi

      # A Markdown table row must fit on a single line, but the -markdown output mode does not escape newlines.
      # A newline in a cell (e.g., a multi-line string literal in an example) breaks the rest of the table,
      # which then renders as plain text (and makes the kramdown parser of the website extremely slow).
      $DUCKDB_BINARY $DOCS/$extension.db -c "CREATE OR REPLACE MACRO markdown_cell(s) AS regexp_replace(s, '\r\n|\r|\n', '<br>', 'g');"

      if $DUCKDB_BINARY $DOCS/$extension.db "SELECT CASE WHEN (SELECT count(*) FROM new_settings) == 0 THEN error('table empty') END"; then
         $DUCKDB_BINARY $DOCS/$extension.db -markdown -c "SELECT * REPLACE (markdown_cell(description) AS description) FROM new_settings;" > $DOCS/$extension/settings.md
      else
         echo "This extension does not add any settings." > $DOCS/$extension/settings.md
      fi

      if $DUCKDB_BINARY $DOCS/$extension.db "SELECT CASE WHEN (SELECT count(*) FROM functions) == 0 THEN error('table empty') END"; then
         $DUCKDB_BINARY $DOCS/$extension.db -markdown -c "SELECT * REPLACE (markdown_cell(description) AS description, markdown_cell(comment) AS comment, markdown_cell(examples) AS examples) FROM functions;" > $DOCS/$extension/functions.md
      else
         echo "This extension does not add any functions." > $DOCS/$extension/functions.md
      fi

      if $DUCKDB_BINARY $DOCS/$extension.db "SELECT CASE WHEN (SELECT count(*) FROM functions_overloads) == 0 THEN error('table empty') END"; then
         $DUCKDB_BINARY $DOCS/$extension.db -markdown -c "SELECT * REPLACE (markdown_cell(description) AS description, markdown_cell(comment) AS comment, markdown_cell(examples) AS examples) FROM functions_overloads;" > $DOCS/$extension/functions_overloads.md
      else
         echo "This extension does not add any function overloads." > $DOCS/$extension/functions_overloads.md
      fi

      if $DUCKDB_BINARY $DOCS/$extension.db "SELECT CASE WHEN (SELECT count(*) FROM description) == 0 THEN error('table empty') END"; then
         $DUCKDB_BINARY $DOCS/$extension.db -markdown -c "FROM description;" > $DOCS/$extension/extension.md
      else
         echo "This extension does not have a description." > $DOCS/$extension/extension.md
      fi

      if $DUCKDB_BINARY $DOCS/$extension.db "SELECT CASE WHEN (SELECT count(*) FROM types) == 0 THEN error('table empty') END"; then
         $DUCKDB_BINARY $DOCS/$extension.db -markdown -c "FROM types;" > $DOCS/$extension/types.md
      else
         echo "This extension does not add any types." > $DOCS/$extension/types.md
      fi

      rm -f pre.db
      rm -f post.db

      echo "---" > $EXTENSION_README
      echo "warning: DO NOT CHANGE THIS MANUALLY, THIS IS GENERATED BY https://github.com/duckdb/community-extensions repository, check README there" >> $EXTENSION_README
      echo "title: $extension" >> $EXTENSION_README
      echo "excerpt: |" >> $EXTENSION_README
      echo "  DuckDB Community Extensions" >> $EXTENSION_README
      if [ -s "extensions/$extension/description.yml" ]; then
         # Indent every line of the description by 2 spaces to create valid YAML frontmatter
         cat extensions/$extension/description.yml | yq -r ".extension.description" | sed 's/^/  /' >> $EXTENSION_README

         # The CSV row describes the extension the user installs, so it is built from
         # this extension's own description file. For an alias extension $extension is
         # replaced by the canonical name below; reading the canonical extension's
         # description file here would emit a second, identical row for that canonical
         # extension, listing it twice (e.g. nanoarrow and erpl_odata).
         CSV_DESCRIPTION_FILE="extensions/$extension/description.yml"

         REPOSITORY=$(cat "$CSV_DESCRIPTION_FILE" | yq -r ".repo.github")
         if [[ "${REPOSITORY}" == "duckdb/duckdb-extension-alias" ]]; then
            extension=$(cat "$CSV_DESCRIPTION_FILE" | yq -r ".repo.canonical_name")
         fi
         # Build the CSV row in one shot. The description is flattened to a single
         # line and embedded double quotes are escaped ("" per RFC 4180), otherwise
         # multi-line or quote-containing descriptions emit malformed rows that make
         # DuckDB's CSV sniffer detect a single column and break the final query below.
         CSV_NAME=$(yq -r '.extension.name' "$CSV_DESCRIPTION_FILE")
         CSV_REPO=$(yq -r '.repo.github' "$CSV_DESCRIPTION_FILE")
         CSV_REF=$(yq -r '.repo.ref' "$CSV_DESCRIPTION_FILE")
         CSV_DESC=$(yq -r '.extension.description' "$CSV_DESCRIPTION_FILE" | tr '\n' ' ' | sed 's/  */ /g; s/ *$//; s/"/""/g')
         printf '%s,%s,%s,"%s"\n' "$CSV_NAME" "$CSV_REPO" "$CSV_REF" "$CSV_DESC" >> $EXTENSIONS_CSV
         echo "" >> $EXTENSION_README
         cat extensions/$extension/description.yml >> $EXTENSION_README
         echo "" >> $EXTENSION_README

         STAR_COUNT=$(python3 scripts/get_stars.py extensions/$extension/description.yml $DUCKDB_BINARY)
         STAR_COUNT_PRETTY=$(echo $STAR_COUNT | python3 scripts/pretty_print.py)
         echo "extension_star_count: $STAR_COUNT" >> $EXTENSION_README
         echo "extension_star_count_pretty: $STAR_COUNT_PRETTY" >> $EXTENSION_README

         DOWNLOAD_COUNT=$(cat build/downloads-last-week.json | jq ".${extension}")
         DOWNLOAD_COUNT_PRETTY=$(echo $DOWNLOAD_COUNT | python3 scripts/pretty_print.py)
         echo "extension_download_count: $DOWNLOAD_COUNT" >> $EXTENSION_README
         echo "extension_download_count_pretty: $DOWNLOAD_COUNT_PRETTY" >> $EXTENSION_README
      fi
      echo "image: '/images/community_extensions/social_preview/preview_community_extension_"$extension".png'" >> $EXTENSION_README
      cat $EXTENSION_README > $EXTENSION_SCREENSHOT
      echo "layout: community_extension_sql_screenshot" >> $EXTENSION_SCREENSHOT
      echo "---" >> $EXTENSION_SCREENSHOT
      cat layout/screenshot.md >> $EXTENSION_SCREENSHOT


      echo "layout: community_extension_doc" >> $EXTENSION_README
      echo "---" >> $EXTENSION_README

      echo "### Compatibility Matrix" >> $EXTENSION_README
      echo "" >> $EXTENSION_README
      echo "$COMPATIBILITY_MATRIX" >> $EXTENSION_README
      echo "" >> $EXTENSION_README

      cat layout/default.md >> $EXTENSION_README

      if [ -s "$DOCS/$extension/functions.md" ]; then
         echo "### Added Functions" >> $EXTENSION_README
         echo "" >> $EXTENSION_README
         echo "<div class=\"extension_functions_table\"></div>" >> $EXTENSION_README
         echo "" >> $EXTENSION_README
         cat $DOCS/$extension/functions.md >> $EXTENSION_README
         echo "" >> $EXTENSION_README
      fi
      if [ -s "$DOCS/$extension/functions_overloads.md" ]; then
         echo "### Overloaded Functions" >> $EXTENSION_README
         echo "" >> $EXTENSION_README
         echo "<div class=\"extension_functions_table\"></div>" >> $EXTENSION_README
         echo "" >> $EXTENSION_README
         cat $DOCS/$extension/functions_overloads.md >> $EXTENSION_README
         echo "" >> $EXTENSION_README
      fi
      if [ -s "$DOCS/$extension/types.md" ]; then
         echo "### Added Types" >> $EXTENSION_README
         echo "" >> $EXTENSION_README
         echo "<div class=\"extension_types_table\"></div>" >> $EXTENSION_README
         echo "" >> $EXTENSION_README
         cat $DOCS/$extension/types.md >> $EXTENSION_README
         echo "" >> $EXTENSION_README
      fi
      if [ -s "$DOCS/$extension/settings.md" ]; then
         echo "### Added Settings" >> $EXTENSION_README
         echo "" >> $EXTENSION_README
         echo "<div class=\"extension_settings_table\"></div>" >> $EXTENSION_README
         echo "" >> $EXTENSION_README
         cat $DOCS/$extension/settings.md >> $EXTENSION_README
         echo "" >> $EXTENSION_README
      fi
      echo "" >> $EXTENSION_README

      rm -rf $DOCS/$extension
      rm -rf $DOCS/$extension.db
    } || {
        echo "Failed processing $extension, skipping"
        rm -f $EXTENSION_README
    }
done

rm -f x.db
# Build the extensions index by positional column (#1 name, #2 repo, #4 description).
# This relies on community_extensions.csv being well-formed: a row per extension with
# exactly 4 columns. If a description leaks newlines/quotes into the CSV (see the row
# construction above), DuckDB's CSV sniffer collapses it to a single column and this
# query fails with "Positional reference 2 out of range (total 1 columns)".
$DUCKDB_BINARY $DOCS/x.db -markdown -c "SELECT '['||#1||']({% link community_extensions/extensions/'||#1||'.md %})' as Name, '[<span class=github>GitHub</span>](https://github.com/'||#2||')' as GitHub , #4 as Description FROM read_csv('build/docs/community_extensions.csv');" > $DOCS/extensions_list.md.tmp
rm -f x.db
