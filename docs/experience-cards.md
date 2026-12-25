# Experience lessons

Stage J independently distills each completed run into 5–20 transferable lessons. It has no access to previous experience memory. The host appends validated cards to `memory/experience_cards.jsonl` by default. Override the file using `--experience-memory PATH` or `TASKFORGE_EXPERIENCE_MEMORY`.

Authoring agents in B, C, F, G, H and the Stage I reviser can use two read-only tools.

- `get_transferable_lessons(query, count)` ranks individual lessons by cosine similarity to the query using the locally hosted `BAAI/bge-small-en-v1.5` model.
- `get_random_transferable_lessons(count)` samples uniformly without replacement from all lesson entries. Cards have no diversity quota, and duplicate text in different cards remains separate entries.

Both return only a `lessons` list of strings. Count must be 1–20, defaults to 5, and is capped by the number of available entries. Judges and solvers receive no memory tools.

Install the project dependencies to obtain PyTorch and Transformers. The first semantic query downloads the public model from Hugging Face to the standard Hugging Face cache. Subsequent queries reuse local weights and cache lesson vectors in process. Random sampling requires no model download. For offline operation, prepopulate the Hugging Face cache and set `HF_HUB_OFFLINE=1`.

Retrieved lessons are optional guidance. Agents should apply them only when supported by the current task's evidence.
