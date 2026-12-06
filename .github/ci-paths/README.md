# 按改动的文件决定跑哪些检查

每个 `.txt` 是一组检查的路径清单：PR 或合并队列里改到其中任一路径，这组检查才跑。
一行一个 glob（`**` 跨目录，`*` 不跨 `/`），`#` 开头是注释。文件名（去掉 `.txt`）就是组名。
`#@ when: pr` 表示快检查、PR 上就跑；`#@ when: queue`（不写时默认）表示慢检查、只在合并队列里跑一次。
新加一组：加清单文件，再在 pr-checks.yml 里加 changes 的输出、被调用的作业、`passed-<组>` 标记作业，并加进「CI passed」的 needs（tests/test_ci_scope.py 会核对）。

谁读这些清单：
- `.github/workflows/pr-checks.yml` 的 `changes` 作业：用 dorny/paths-filter 判断改没改到，
  再用 `scripts/ci_scope.py` 决定跑不跑（PR 上还是只在队列里、之前是否已经过了）。
- `scripts/ci_scope.py` 判断「已通过」时，用同一份清单比较两个提交在这些路径上是否完全一样。

做法依据见 AGENTS.md §2「How a PR gets into main」。改清单不用改合并规则：规则只要求「CI passed」。
