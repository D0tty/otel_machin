# 1 quick description
I want to poc a otel collector in front of mlfow server to forward traces to it

# 2 specs

## mlflow
- workspaces enabled
- postgres backend uri / storage for mlfow
- s3 storage for objects
- behind a auth proxy (header based with jwt token)

## otel
- forwards traces to the mlfow backend
- receives the same auth header that mlflow needs
- forwards those auth headers to mlflow

# notes
I want you to write a logbook of actions into LOGBOOK.md
I want you to write a summary / tldr into SUMMARY.md
