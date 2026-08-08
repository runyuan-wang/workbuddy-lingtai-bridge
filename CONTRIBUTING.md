# Contributing

Keep the bridge generic, local and proposal-only. Do not add provider, model, command, URL, credential, result path or target-agent selection to WorkBuddy-facing schemas.

Use only synthetic local tests. Do not commit caches, build debris, private machine paths, secrets or generated live receipts.

Run:

```sh
python -m unittest discover -s tests
python scripts/build_release.py --check-deterministic
```
