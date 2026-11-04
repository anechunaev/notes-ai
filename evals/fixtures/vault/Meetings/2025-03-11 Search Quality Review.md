# Search Quality Review 2025-03-11

- Recall on the golden set dropped from 0.91 to 0.84 after the tokenizer change
- Root cause: the new tokenizer splits German compound words differently
- Decision: pin the tokenizer version, re-embed next sprint
- Follow-up: add a German compound-word case to the eval set
