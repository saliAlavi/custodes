"""Print each result of a SARIF report: where it points, its level, its rule and headline."""

import json
import sys

with open(sys.argv[1], encoding="utf-8") as file:
    sarif = json.load(file)

for result in sarif["runs"][0]["results"]:
    where = result["locations"][0]["physicalLocation"]
    path = where["artifactLocation"]["uri"]
    line = where["region"]["startLine"]
    headline = result["message"]["text"].split(":")[0]
    print(f"{path}:{line}: {result['level']} {result['ruleId']}: {headline}")
