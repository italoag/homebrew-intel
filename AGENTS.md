# Notas para agentes

- Builds que não cabem com folga no limite de 6h do job (`llvm`, `node`) devem
  ser feitos no builder local dedicado (`scripts/pipeline.py local` com
  `PIPELINE_LOCAL_ONLY`/`PIPELINE_LOCAL_REBUILD`) e publicados em
  `manifest-local.json`. Não remova esses membros de `CI_UNBUILDABLE` só porque
  um runner parece rápido.
- CI deve preferir adotar um bottle já publicado quando a fonte embutida, os
  patches e a validação contra runtime atual (`brew test`/`linkage`) provarem
  que ele continua válido; rebuild é fallback, não default.
- Verificação rápida antes de commitar mudanças na esteira:
  `python3 scripts/test_pipeline.py`, `python3 -m py_compile scripts/pipeline.py scripts/test_pipeline.py`
  e `git diff --check`.
