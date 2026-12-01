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
field() { # path field —— 取 JSON 顶层字段（追查起点按实际回执号，重跑也适用）
  curl -sS "$BASE$1" | python3 -c "import json,sys; print(json.load(sys.stdin)['$2'])"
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

echo '### 非法报送示例（应 422，且原评分与汇总不变，不发回执）'
req PUT /judges/1/scores '{"scores":[{"work_id":1,"score":101}]}'
req PUT /judges/1/scores '{"scores":[{"work_id":5,"score":80}]}'
req GET /judges/1/scores

echo '### 追查示例：起点取此刻的全场最新回执（新库为乙补报作品2 那一次，重跑时为新报送）'
echo '### 起点本身只是旧状态基线、不列入追查，只列它之后的换报'
START=$(field /pairs/1/2 receipt_id)
echo "起点 since_receipt=$START"
req GET "/pairs/1/2/changes?since_receipt=$START"

echo '### 评委乙把作品2 从 95 改成 60：唯一平票 -> 唯一作品1领先'
req PUT /judges/2/scores '{"scores":[{"work_id":1,"score":90},{"work_id":2,"score":60}]}'
req GET /pairs/1/2
req GET "/pairs/1/2/changes?since_receipt=$START"

echo '### 评委甲换报：作品1 降到 50，作品2 改 88 -> 甲改投作品2，两票打平，结论改为唯一平票'
req PUT /judges/1/scores '{"scores":[{"work_id":1,"score":50},{"work_id":2,"score":88},{"work_id":3,"score":88}]}'
req GET /pairs/1/2
req GET "/pairs/1/2/changes?since_receipt=$START"

echo '### 评委甲改回作品1=92、作品2=85 -> 甲又投作品1，结论改回唯一作品1领先（改了又改回也列全）'
req PUT /judges/1/scores '{"scores":[{"work_id":1,"score":92},{"work_id":2,"score":85},{"work_id":3,"score":88}]}'
req GET /pairs/1/2
req GET "/pairs/1/2/changes?since_receipt=$START"

echo '### 起点 0 = 建库/升级时的评分基线；起点本身不列入，只列起点之后、改变结论的换报'
req GET '/pairs/1/2/changes?since_receipt=0'

echo '### 反向视角：同一段历史按作品 2 vs 1 的视角列出'
req GET "/pairs/2/1/changes?since_receipt=$START"

echo '### 截至指定终点（终点含）：until_receipt 取乙把作品2 改 60 那一次（START+1），其后甲的回执不列入'
UNTIL=$((START + 1))
req GET "/pairs/1/2/changes?since_receipt=$START&until_receipt=$UNTIL"
