#!/usr/bin/env bash
# 可试跑的 API 请求示例。先启动服务：docker compose up --build
# 用法：bash examples/demo.sh   （可用 BASE=http://host:port 覆盖地址）
set -euo pipefail
BASE="${BASE:-http://localhost:8000}"

pp() { if command -v jq >/dev/null 2>&1; then jq .; else python3 -m json.tool; fi; }
req() { # method path [json-body]
  local method="$1" path="$2" body="${3:-}"
  echo "==> $method $BASE$path"
  if [ -n "$body" ]; then
    curl -sS -X "$method" -H 'Content-Type: application/json' -d "$body" "$BASE$path" | pp
  else
    curl -sS -X "$method" "$BASE$path" | pp
  fi
  echo
}

req GET /health
req GET /works
req GET /judges

echo '### 评委甲（获派 1,2,3）整份报送'
req PUT /judges/1/scores '{"scores":[{"work_id":1,"score":92},{"work_id":2,"score":85},{"work_id":3,"score":88}]}'

echo '### 评委乙（获派 1,2,4）先只报作品1，允许缺项'
req PUT /judges/2/scores '{"scores":[{"work_id":1,"score":90}]}'

echo '### 评委丙、丁报送'
req PUT /judges/3/scores '{"scores":[{"work_id":3,"score":88},{"work_id":4,"score":91},{"work_id":5,"score":79}]}'
req PUT /judges/4/scores '{"scores":[{"work_id":4,"score":91},{"work_id":5,"score":82},{"work_id":6,"score":86}]}'

echo '### 查询作品 1 vs 2：乙的作品2缺分，结果未定，列出所有可能'
req GET /pairs/1/2

echo '### 评委乙整份换报（补上作品2=95），换报与新汇总一起生效'
req PUT /judges/2/scores '{"scores":[{"work_id":1,"score":90},{"work_id":2,"score":95}]}'

echo '### 再查作品 1 vs 2：唯一可能 1:1 平票，decided=true 可停催'
req GET /pairs/1/2

echo '### 反向查询同一对（视角互换）'
req GET /pairs/2/1

echo '### 作品 1 vs 5：无评委同时获派，单独提示'
req GET /pairs/1/5

echo '### 复核员看板：全部作品对（decided=true 即可停催）'
req GET /pairs
req GET '/pairs?decided=true'
req GET '/pairs?status=no_common_judge'

echo '### 非法报送示例（应 422，且原评分与汇总不变）'
req PUT /judges/1/scores '{"scores":[{"work_id":1,"score":101}]}'
req PUT /judges/1/scores '{"scores":[{"work_id":5,"score":80}]}'
req GET /judges/1/scores
