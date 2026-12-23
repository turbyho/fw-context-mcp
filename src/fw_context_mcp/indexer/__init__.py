"""Indexer package — libclang-powered C/C++ symbol extraction and storage.

This package is the core data pipeline of fw-context.  It transforms
``compile_commands.json`` into a queryable SQLite symbol index through
the following pipeline:

1. **Build** (``build.py``) — generate ``compile_commands.json`` from
   the detected build system (Mbed OS, Zephyr, PlatformIO).
2. **Validate** (``validator.py``) — check completeness, fix Windows
   path separators, detect stale entries.
3. **Prepare** (``_prepare.py``, ``symbols.py``) — parse each changed
   translation unit with libclang and make plain data from it: the
   symbols, the references, the macros and the filtered text of each file.
4. **Store** (``ops.py``, ``db/``) — write the data of one unit at a time
   into the SQLite database.
5. **Post-process** (``_postprocess.py``) — do the work that needs the
   rows of all units: the full-text index, the values of the macros, the
   edges through function pointers and the ranks.
6. **Embeddings** (``_embedding.py``) — generate vector embeddings for
   the definitions with the configured embedding model (optional).
7. **Analyze** (``_llm_analysis.py``) — LLM-generated summaries: what the
   symbol does, its inputs, its outputs (optional).

The runner (``runner.py``) orchestrates these phases and handles
incremental updates: it skips a translation unit whose source file,
headers and flags have the hashes that the manifest recorded at the last
index run.

Design notes:
* The preparation of the units can run in processes (``_unit_workers.py``;
  ``_jobs.py`` gives their count).  WHY not threads: nearly all of the work
  is Python code over the cursors of libclang, and the interpreter runs one
  thread of it at a time.
* The main process gives each file to its owner and stores the units in the
  order of the run.  Thus the index does not depend on the count of
  processes.
* The index supports multiple build configurations (each identified
  by a ``config_hash``) in a single database.

Re-exports are deferred — see ``db/__init__.py`` for canonical imports.
"""
